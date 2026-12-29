"""A controller process over a fake pnpm, run through one life."""

import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from presentator.adapters.worker_children import spawn_gated
from tests.presentator.host.support.worker_life import (
    PATH,
    end_controller,
    logged_process_ids,
    read_to_end,
)
from tests.support import step_support
from tests.support import worker_support as support
from tests.support.step_support import OWN_IDENTITY
from tests.support.two_processes import HOST_PROCESS_SECONDS

CONSUMING_CONTROLLER = """
import os, sys
from functools import partial
from pathlib import Path
from presentator.adapters.worker_children import (
    ChildIdentity,
    readable_within,
    spawn_gated,
)
from presentator.host import worker, worker_scratch
from presentator.host.lifecycle import StopLine
from presentator.host.worker_serving import Serving, StepEffects
from presentator.host.worker_termination import FaultHandlerWatchdog

log = open(sys.argv[2], "a")
work = Path(sys.argv[3])
real_spawn = partial(
    spawn_gated, identity=ChildIdentity(os.getuid(), os.getgid(), extra_groups=None)
)

def spawn(command, *, environment, pass_fds):
    child = real_spawn(command, environment=environment, pass_fds=pass_fds)
    role = command[command.index("--role") + 1]
    pid = child.status_text().split("Pid:")[1].split()[0]
    print("pid", role, pid, file=log, flush=True)
    return child

def step_spawn(command, *, environment, pass_fds, surroundings):
    child = real_spawn(
        command,
        environment=environment,
        pass_fds=pass_fds,
        surroundings=surroundings,
    )
    pid = child.status_text().split("Pid:")[1].split()[0]
    print("pid step", pid, file=log, flush=True)
    return child

serving = Serving(
    spawn=spawn,
    gate_admits=lambda _status: True,
    sweep=lambda _deadline: True,
    create_record=worker.create_request_record,
    seal=worker.seal_record,
    open_deck=worker_scratch.make_open_directory,
    close_deck=worker_scratch.close_deck,
    work=work,
    step=StepEffects(
        spawn=step_spawn,
        gate_admits=lambda _status: True,
        prepare=worker_scratch.prepare_step_paths,
        open_error=worker_scratch.open_step_error,
        environment={"PATH": os.environ["PATH"], "HOME": str(work / "home")},
        project=work,
    ),
    watchdog=FaultHandlerWatchdog(),
    clock=__import__("time").monotonic,
    readable=readable_within,
    build_timeout_seconds=300.0,
    build_output_megabytes=1,
)
sys.exit(
    worker.serve(
        port=int((Path(sys.argv[1]) / "port").read_text()),
        key=(Path(sys.argv[1]) / "key").read_bytes(),
        serving=serving,
        stop_line=StopLine(),
    )
)
"""


@dataclass(frozen=True)
class ControllerLife:
    """One life of a controller process, as the client and the process showed it."""

    reply: bytes
    exit_status: int | None
    roles: list[str]
    step_pid: int
    announced_pid: int
    present_after_exit: frozenset[int]


def controller_life(volume: Path, workspace: Path, sent: bytes) -> ControllerLife:
    """Run a controller process over a fake pnpm that announces itself and builds."""
    log = workspace / "controller.log"
    log.touch()
    work = workspace / "work"
    work.mkdir()
    with step_support.announcements(workspace) as (fifo, reader):
        bin_directory = step_support.fake_pnpm(
            workspace / "bin",
            step_support.announcing_and_building(fifo, work / "out" / "talk"),
        )
        controller = spawn_gated(
            [
                sys.executable,
                "-I",
                "-c",
                CONSUMING_CONTROLLER,
                str(volume),
                str(log),
                str(work),
            ],
            identity=OWN_IDENTITY,
            environment={"PATH": f"{bin_directory}:{PATH}"},
            pass_fds=(),
        )
        try:
            controller.release()
            with closing(
                support.connect_when_serving(volume, controller, HOST_PROCESS_SECONDS)
            ) as client:
                client.sendall(sent)
                announced_pid = step_support.await_running_step(
                    reader, HOST_PROCESS_SECONDS
                )
                reply = read_to_end(client)
            exit_status = controller.wait_within(HOST_PROCESS_SECONDS)
            logged = log.read_text().splitlines()
            present = support.present_among(logged_process_ids(logged))
        finally:
            lines = end_controller(controller, log)
    pids = {line.split()[1]: int(line.split()[2]) for line in lines}
    return ControllerLife(
        reply,
        exit_status,
        [line.split()[1] for line in lines],
        pids["step"],
        announced_pid,
        present,
    )
