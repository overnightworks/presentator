"""The build worker's serving loop: accept, verify the hello, hand over, sweep."""

import logging
import os
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Final, Protocol

from logline import StepTimer, unit_trace

from presentator.adapters import build_wire
from presentator.adapters.worker_children import ChildSurroundings
from presentator.contracts.decks import DECK_DIRECTORY
from presentator.host.worker_termination import (
    SWEEP_SECONDS,
    WATCHDOG_SECONDS,
    Watchdog,
)
from presentator.host.worker_wire import (
    ReplyPlan,
    WireExit,
    WireRole,
)

logger = logging.getLogger(__name__)

CONNECTION_EVENT: Final = "connection.ended"
_PHASE_EVENT: Final = "wire_phase.ended"

# Inside HEADER_SECONDS: the hello ends first, so the web's step still has time.
HELLO_SECONDS = 1.0
HEADER_SECONDS = 2.0
UPLOAD_SECONDS = 60.0
GATE_SECONDS = 5.0
QUIESCE_SECONDS = 5.0
REPLY_SECONDS = 70.0
# How long a stalled controller is given past the end of the last phase.
CONTROLLER_STALL_GRACE_SECONDS = 5.0


def life_deadline(accepted_at: float, build_timeout_seconds: float) -> float:
    """The monotonic time by which every phase of an accepted life has ended."""
    phases = (
        HEADER_SECONDS,
        UPLOAD_SECONDS,
        GATE_SECONDS,
        QUIESCE_SECONDS,
        REPLY_SECONDS,
        build_timeout_seconds,
    )
    return accepted_at + sum(phases)


def emergency_end(accepted_at: float, build_timeout_seconds: float) -> float:
    """The monotonic time past which only the watchdog acts."""
    return (
        life_deadline(accepted_at, build_timeout_seconds)
        + CONTROLLER_STALL_GRACE_SECONDS
    )


def _phase_end(serving: Serving, budget: float, life_ends_at: float) -> float:
    """A phase starting now ends after its budget, never past the life's deadline."""
    return min(serving.clock() + budget, life_ends_at)


class LifeEnd(StrEnum):
    """What ended a serving life: the closed set of its `reason` codes."""

    SPAWN = "spawn"
    GATE = "gate"
    CONSUMED = "consumed"
    WIRE_EXIT = "wire_exit"
    SWEEP = "sweep"
    ACCEPT = "accept"
    SEAL_FAILED = "seal_failed"
    UPLOAD_EXPIRED = "upload_expired"
    REPLY_EXPIRED = "reply_expired"
    DECK_FAILED = "deck_failed"
    CANCELLED = "cancelled"


class PhaseFailure(StrEnum):
    """Why a phase's child never reached an exit and no life end names it."""

    DEADLINE = "deadline"


class CleanupStep(StrEnum):
    """The cleanups whose failure is logged: the closed set of their codes."""

    KILL_CHILD = "kill_child"
    CLOSE_DECK = "close_deck"


class WireChild(Protocol):
    """A spawned wire child that waits at its gate."""

    def status_text(self) -> str:
        """Read the kernel's account of the child."""
        ...

    def release(self) -> None:
        """Let the child's program run."""
        ...

    def kill(self) -> None:
        """Kill the child."""
        ...

    def wait(self) -> int:
        """Wait for the child and return its exit status."""
        ...

    def wait_within(self, seconds: float) -> int | None:
        """Wait at most the seconds; None when the child is still running."""
        ...

    @property
    def exit_descriptor(self) -> int:
        """A descriptor that becomes readable when the child has exited."""
        ...

    def close(self) -> None:
        """Close the controller's end of the gate."""
        ...


class Spawn(Protocol):
    """Starts a command behind a gate with the given descriptors kept open."""

    def __call__(
        self,
        command: Sequence[str],
        *,
        environment: Mapping[str, str],
        pass_fds: Sequence[int],
    ) -> WireChild:
        """Return the gated child."""
        ...


class StepSpawn(Protocol):
    """Starts the step launcher behind a gate, in the project, with its own streams."""

    def __call__(
        self,
        command: Sequence[str],
        *,
        environment: Mapping[str, str],
        pass_fds: Sequence[int],
        surroundings: ChildSurroundings,
    ) -> WireChild:
        """Return the gated step."""
        ...


# An exit status, the life end a cancelled child is killed for, or None at the end.
WaitForExit = Callable[[WireChild, float], int | LifeEnd | None]


@dataclass(frozen=True)
class StepEffects:
    """What the build step runs through: spawn, gate, paths, environment, place.

    `open_error` opens the step's error output for whoever reads it afterwards.
    """

    spawn: StepSpawn
    gate_admits: Callable[[str], bool]
    prepare: Callable[[Path], int]
    open_error: Callable[[Path], int]
    environment: Mapping[str, str]
    project: Path


@dataclass(frozen=True)
class Serving:
    """The effects a serving life runs through."""

    spawn: Spawn
    gate_admits: Callable[[str], bool]
    sweep: Callable[[float], bool]
    create_record: Callable[[], int]
    seal: Callable[[int], None]
    open_deck: Callable[[Path], None]
    close_deck: Callable[[Path], None]
    work: Path
    step: StepEffects
    watchdog: Watchdog
    clock: Callable[[], float]
    readable: Callable[[Sequence[int], float], frozenset[int]]
    build_timeout_seconds: float
    build_output_megabytes: int


def _admitted_at_gate(child: WireChild, gate_admits: Callable[[str], bool]) -> bool:
    try:
        return gate_admits(child.status_text())
    except OSError:
        return False


def _released(child: WireChild) -> bool:
    try:
        child.release()
    except OSError:
        return False
    return True


def _killed(child: WireChild, life_end: LifeEnd | None) -> LifeEnd | None:
    try:
        child.kill()
    finally:
        child.wait()
    return life_end


def _log_failure(event: str, error: BaseException, **fields: object) -> None:
    """Log the failure as a code and its type, never its traceback.

    The traceback carries paths and failure words.
    """
    logger.error(event, extra={**fields, "error_type": type(error).__name__})


def _noting_cleanup_failure(
    cleanup: Callable[[], object], original: BaseException, step: CleanupStep
) -> None:
    try:
        cleanup()
    except (OSError, KeyboardInterrupt) as cleanup_failure:
        _log_failure("cleanup.failed", cleanup_failure, step=step)
        original.add_note(f"{step} failed: {cleanup_failure!r}")


def _killed_noting_failure(child: WireChild, original: BaseException) -> None:
    _noting_cleanup_failure(
        partial(_killed, child, None), original, CleanupStep.KILL_CHILD
    )


@dataclass(frozen=True)
class _ChildRun:
    """How a gated child's run ended: its exit status, else the life end to take."""

    exit_status: int | None
    life_end: LifeEnd | None = None


def _command(
    role: WireRole,
    descriptors: tuple[int, int],
    serving: Serving,
    plan: ReplyPlan | None = None,
    step_error: int | None = None,
) -> list[str]:
    connection, record = descriptors
    return [
        sys.executable,
        "-I",
        "-m",
        "presentator.host.worker_wire",
        "--role",
        role,
        "--connection-fd",
        str(connection),
        "--record-fd",
        str(record),
        "--work",
        str(serving.work),
        "--megabytes",
        str(serving.build_output_megabytes),
        *(["--step-error-fd", str(step_error)] if step_error is not None else []),
        *(["--plan", plan] if plan is not None else []),
    ]


@dataclass(frozen=True)
class _Launch:
    """A gated child's name, its spawn and the gate that judges it."""

    name: str
    spawn: Callable[[], WireChild | None]
    gate_admits: Callable[[str], bool]


@dataclass(frozen=True)
class _Phase:
    """One gated child's phase: how it starts, ends and is waited on.

    `cancelled_by` is the descriptor whose readiness, at the last check before
    the release, cancels the phase.
    """

    launch: _Launch
    ends_at: float
    expired: LifeEnd | None
    wait: WaitForExit
    cancelled_by: int | None = None


def _spawn_wire(
    serving: Serving,
    role: WireRole,
    descriptors: tuple[int, int],
    plan: ReplyPlan | None = None,
    step_error: int | None = None,
) -> WireChild:
    handed = descriptors if step_error is None else (*descriptors, step_error)
    return serving.spawn(
        _command(role, descriptors, serving, plan, step_error),
        environment={"PATH": os.environ["PATH"]},
        pass_fds=handed,
    )


def _spawn_sender(
    serving: Serving, descriptors: tuple[int, int], plan: ReplyPlan
) -> WireChild:
    """Start the sender; only the reply with a failed step's text reads step.err.

    The controller's own descriptor of it is closed once the sender holds one.
    """
    if plan is not ReplyPlan.FAILED_TEXT:
        return _spawn_wire(serving, WireRole.SEND, descriptors, plan)
    step_error = serving.step.open_error(serving.work)
    try:
        return _spawn_wire(serving, WireRole.SEND, descriptors, plan, step_error)
    finally:
        os.close(step_error)


def _wire_launch(
    serving: Serving, role: WireRole, descriptors: tuple[int, int]
) -> _Launch:
    spawn = partial(_spawn_wire, serving, role, descriptors)
    return _Launch(role, spawn, serving.gate_admits)


def _expired_run(phase: _Phase) -> _ChildRun:
    return _ChildRun(None, phase.expired)


def _run_gated(serving: Serving, phase: _Phase) -> _ChildRun:
    """One timed phase: its child spawned, released and waited on, each in turn.

    The phase's line is a warning when the child reached no exit, because the
    connection's line is the fault's one error line.
    """
    with StepTimer(_PHASE_EVENT, logger, phase=phase.launch.name) as line:
        line.handled()
        run = _run_child(serving, phase)
        if run.exit_status is None:
            line.fail(run.life_end or PhaseFailure.DEADLINE)
        else:
            line.add(exit_code=run.exit_status)
        return run


def _run_child(serving: Serving, phase: _Phase) -> _ChildRun:
    """Spawn behind the gate, release and wait until the phase ends; kill on expiry.

    A phase whose end has already come spawns nothing, before or during its launch.
    """
    if serving.clock() >= phase.ends_at:
        return _expired_run(phase)
    try:
        child = phase.launch.spawn()
    except OSError:
        return _ChildRun(None, LifeEnd.SPAWN)
    if child is None:
        return _expired_run(phase)
    try:
        return _released_run(child, serving, phase)
    except BaseException as original:
        _killed_noting_failure(child, original)
        raise
    finally:
        child.close()


def _refused_before_release(
    child: WireChild, serving: Serving, phase: _Phase
) -> _ChildRun | None:
    """Kill the child when its gate, the phase's end or a cancellation says so."""
    if not _admitted_at_gate(child, phase.launch.gate_admits):
        return _ChildRun(None, _killed(child, LifeEnd.GATE))
    if serving.clock() >= phase.ends_at:
        return _ChildRun(None, _killed(child, phase.expired))
    if phase.cancelled_by is not None and serving.readable((phase.cancelled_by,), 0.0):
        return _ChildRun(None, _killed(child, LifeEnd.CANCELLED))
    return None


def _released_run(child: WireChild, serving: Serving, phase: _Phase) -> _ChildRun:
    if (refused := _refused_before_release(child, serving, phase)) is not None:
        return refused
    if not _released(child):
        return _ChildRun(None, _killed(child, LifeEnd.GATE))
    outcome = phase.wait(child, phase.ends_at)
    if outcome is None:
        return _ChildRun(None, _killed(child, phase.expired))
    if isinstance(outcome, LifeEnd):
        return _ChildRun(None, _killed(child, outcome))
    return _ChildRun(outcome)


def _waited_within(serving: Serving, child: WireChild, ends_at: float) -> int | None:
    remaining = ends_at - serving.clock()
    return child.wait_within(remaining) if remaining > 0 else None


def _side_connection_closed(listener: socket.socket) -> bool:
    """Accept and close one waiting connection; False when accepting failed."""
    listener.settimeout(0.0)
    try:
        side_connection, _address = listener.accept()
    except BlockingIOError:
        return True
    except OSError as error:
        _log_failure("side_connection.failed", error)
        return False
    else:
        with side_connection:
            return True
    finally:
        listener.settimeout(None)


def _watched_exit(
    serving: Serving,
    listener: socket.socket,
    child: WireChild,
    ends_at: float,
    cancelled_by: int | None = None,
) -> int | LifeEnd | None:
    """Wait for the child's exit until ends_at, closing side connections at accept.

    A readable `cancelled_by` ends the wait with the life end CANCELLED.
    """
    listening = True
    while (remaining := ends_at - serving.clock()) > 0:
        watched = [child.exit_descriptor]
        if listening:
            watched.append(listener.fileno())
        if cancelled_by is not None:
            watched.append(cancelled_by)
        ready = serving.readable(watched, remaining)
        if cancelled_by in ready:
            return LifeEnd.CANCELLED
        if child.exit_descriptor in ready:
            return child.wait()
        if listening and listener.fileno() in ready:
            listening = _side_connection_closed(listener)
    return None


def _sealed(serving: Serving, record: int) -> bool:
    try:
        serving.seal(record)
    except OSError:
        return False
    return True


def _opened_deck(serving: Serving) -> bool:
    try:
        serving.open_deck(serving.work / DECK_DIRECTORY)
    except OSError:
        return False
    return True


def _run_upload_with_deck(serving: Serving, phase: _Phase) -> _ChildRun:
    deck = serving.work / DECK_DIRECTORY
    try:
        upload = _run_gated(serving, phase)
    except BaseException as original:
        _noting_cleanup_failure(
            partial(serving.close_deck, deck), original, CleanupStep.CLOSE_DECK
        )
        raise
    serving.close_deck(deck)
    return upload


def _reply_plan(step: _ChildRun, *, quiet: bool) -> ReplyPlan:
    """What the sender answers, from how the step ended and whether it left quiet."""
    if step.exit_status is None:
        return ReplyPlan.FAILED_NULL
    if step.exit_status != 0:
        return ReplyPlan.FAILED_TEXT
    return ReplyPlan.WALK if quiet else ReplyPlan.FAILED_NULL


def _hand_over_reply(
    connection: int,
    serving: Serving,
    launch: _Launch,
    wait: WaitForExit,
    life_ends_at: float,
) -> LifeEnd | None:
    phase = _Phase(
        launch,
        _phase_end(serving, REPLY_SECONDS, life_ends_at),
        LifeEnd.REPLY_EXPIRED,
        wait,
        cancelled_by=connection,
    )
    reply = _run_gated(serving, phase)
    if reply.exit_status is None:
        return reply.life_end
    if reply.exit_status == WireExit.SENT:
        return LifeEnd.CONSUMED
    return LifeEnd.WIRE_EXIT


def _step_command(record: int, serving: Serving) -> list[str]:
    return [
        sys.executable,
        "-I",
        "-m",
        "presentator.host.worker_step",
        "--record-fd",
        str(record),
        "--work",
        str(serving.work),
    ]


def _spawn_step(serving: Serving, record: int, ends_at: float) -> WireChild | None:
    """Make the step's paths, then start it with its stderr in the prepared file.

    Preparation that outlasts the phase starts nothing.
    """
    stderr = serving.step.prepare(serving.work)
    try:
        if serving.clock() >= ends_at:
            return None
        return serving.step.spawn(
            _step_command(record, serving),
            environment=serving.step.environment,
            pass_fds=(record,),
            surroundings=ChildSurroundings(
                cwd=serving.step.project, discard_stdout=True, stderr=stderr
            ),
        )
    finally:
        os.close(stderr)


def _bounded_step_exit(
    serving: Serving,
    listener: socket.socket,
    connection: int,
    life_ends_at: float,
    child: WireChild,
    _gate_ends_at: float,
) -> int | LifeEnd | None:
    """Wait for the step from its release until build_timeout_seconds have passed."""
    ends_at = _phase_end(serving, serving.build_timeout_seconds, life_ends_at)
    return _watched_exit(serving, listener, child, ends_at, connection)


def _hand_over_step(
    connection: int,
    serving: Serving,
    record: int,
    listener: socket.socket,
    life_ends_at: float,
) -> LifeEnd | None:
    """Run the step, then quiesce; only a cancellation ends the life, else the reply."""
    gate_ends_at = _phase_end(serving, GATE_SECONDS, life_ends_at)
    launch = _Launch(
        "step",
        partial(_spawn_step, serving, record, gate_ends_at),
        serving.step.gate_admits,
    )
    phase = _Phase(
        launch,
        gate_ends_at,
        None,
        partial(_bounded_step_exit, serving, listener, connection, life_ends_at),
    )
    step = _run_gated(serving, phase)
    if step.life_end is LifeEnd.CANCELLED:
        return LifeEnd.CANCELLED
    quiet = serving.sweep(_phase_end(serving, QUIESCE_SECONDS, life_ends_at))
    plan = _reply_plan(step, quiet=quiet)
    return _hand_over_reply(
        connection,
        serving,
        _Launch(
            WireRole.SEND,
            partial(_spawn_sender, serving, (connection, record), plan),
            serving.gate_admits,
        ),
        partial(_watched_exit, serving, listener),
        life_ends_at,
    )


def _hand_over_upload(
    descriptors: tuple[int, int],
    serving: Serving,
    listener: socket.socket,
    upload_ends_at: float,
    life_ends_at: float,
) -> LifeEnd | None:
    connection, record = descriptors
    if not _sealed(serving, record):
        return LifeEnd.SEAL_FAILED
    if not _opened_deck(serving):
        return LifeEnd.DECK_FAILED
    phase = _Phase(
        _wire_launch(serving, WireRole.UPLOAD, (connection, record)),
        upload_ends_at,
        LifeEnd.UPLOAD_EXPIRED,
        partial(_watched_exit, serving, listener),
    )
    upload = _run_upload_with_deck(serving, phase)
    if upload.exit_status is None:
        return upload.life_end
    if upload.exit_status == WireExit.UPLOADED:
        return _hand_over_step(connection, serving, record, listener, life_ends_at)
    return LifeEnd.WIRE_EXIT


def _hand_over_with_record(
    connection: int,
    serving: Serving,
    accepted_at: float,
    record: int,
    listener: socket.socket,
) -> LifeEnd | None:
    header_phase = _Phase(
        _wire_launch(serving, WireRole.IDLE, (connection, record)),
        accepted_at + HEADER_SECONDS,
        None,
        partial(_waited_within, serving),
    )
    header = _run_gated(serving, header_phase)
    if header.exit_status is None:
        return header.life_end
    if header.exit_status != WireExit.ACCEPTED:
        return None if header.exit_status == WireExit.CLOSED else LifeEnd.WIRE_EXIT
    life_ends_at = life_deadline(accepted_at, serving.build_timeout_seconds)
    upload_ends_at = _phase_end(serving, UPLOAD_SECONDS, life_ends_at)
    serving.watchdog.arm(
        emergency_end(accepted_at, serving.build_timeout_seconds) - serving.clock()
    )
    return _hand_over_upload(
        (connection, record), serving, listener, upload_ends_at, life_ends_at
    )


def hand_over(
    connection: socket.socket,
    serving: Serving,
    accepted_at: float,
    *,
    listener: socket.socket,
) -> LifeEnd | None:
    """Give the connection to gated wire children; None keeps the life."""
    record = serving.create_record()
    try:
        return _hand_over_with_record(
            connection.fileno(), serving, accepted_at, record, listener
        )
    finally:
        os.close(record)


def _served_connection(
    connection: socket.socket,
    key: bytes,
    serving: Serving,
    accepted_at: float,
    listener: socket.socket,
) -> LifeEnd | None:
    """Serve one accepted connection and sweep after it; None keeps the life.

    The connection's line carries what ended the life, and a refused hello as
    its refusal named by the hello's fault; the consumed end is the line's success.
    """
    with unit_trace(None), StepTimer(CONNECTION_EVENT, logger) as line:
        with connection:
            life_end = None
            try:
                build_wire.verify_hello(connection, key, seconds=HELLO_SECONDS)
            except build_wire.HelloRefusedError as refused:
                line.refuse(refused.fault)
            else:
                life_end = hand_over(
                    connection, serving, accepted_at, listener=listener
                )
        if life_end is None and not serving.sweep(accepted_at + SWEEP_SECONDS):
            life_end = LifeEnd.SWEEP
        if life_end not in (None, LifeEnd.CONSUMED):
            line.fail(life_end)
    return life_end


def accept_connections(
    listener: socket.socket, key: bytes, serving: Serving
) -> LifeEnd:
    """Serve each connection in turn; return what ended the life.

    Only a peer whose hello verifies under the key starts a life; any other
    connection is closed and the accepting goes on.
    """
    while True:
        try:
            connection, _address = listener.accept()
        except OSError as error:
            _log_failure("connection.failed", error)
            return LifeEnd.ACCEPT
        accepted_at = serving.clock()
        serving.watchdog.arm(accepted_at + WATCHDOG_SECONDS - serving.clock())
        life_end = _served_connection(connection, key, serving, accepted_at, listener)
        if life_end is not None:
            return life_end
        serving.watchdog.cancel()
