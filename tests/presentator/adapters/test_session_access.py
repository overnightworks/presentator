"""The groups read: one refresh grant, its rotation, its refusals and cancellation."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import Engine
from webauth.oidc_login import AccessTokenRefusal, AccessTokenRefusalReason

from presentator.adapters import session_access
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.session_access import SessionAccess
from presentator.contracts.copresenter import AccessRefusal, CoPresenterUnavailableError
from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.presentator.agent.support.driving import on_an_event_loop
from tests.support.lobby import A_SPEECH_SCOPE
from tests.support.log_lines import json_logged
from tests.support.sign_in_scene import Scene
from tests.support.sign_in_support import grant_types, hands_out_the_refresh_token

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from webauth.oidc import TokenRequest
    from webauth.ports import SessionRecord

REFRESH = "refresh-MARKER"
ROTATED = "rotated-MARKER"
THREAD_ERROR = "thread-error-MARKER"
GROUPS = ["/apps/presentator", "/other"]
ACCESS_LINE = "access_token.ended"
_THREAD_WAIT_SECONDS = 10


class Arranged:
    """A signed-in session over a fake issuer, and the groups reader on it."""

    def __init__(self, scene: Scene, engine: Engine) -> None:
        """Sign a person in; their one session row is the one asked about."""
        hands_out_the_refresh_token(scene.issuer, REFRESH)
        scene.sign_in(groups=GROUPS)
        self.session_id = scene.session_id_of()
        self.scene = scene
        self.engine = engine
        self.reader = SessionAccess(
            scene.relying_party,
            scene.sessions,
            scene.config,
            speech_scope=A_SPEECH_SCOPE,
        )
        self.read: Callable[[str], Coroutine[object, object, object]] = (
            self.reader.groups_of
        )


@pytest.fixture
def arranged(engine: Engine) -> Arranged:
    return Arranged(a_postgres_scene(engine), engine)


@pytest.fixture(params=["groups", "speech-tokens"])
def arranged_read(request: pytest.FixtureRequest, arranged: Arranged) -> Arranged:
    """Either read of the session, for the behaviour both share."""
    arranged.read = (
        arranged.reader.groups_of
        if request.param == "groups"
        else arranged.reader.speech_tokens_of
    )
    return arranged


def test_a_signed_in_session_gets_the_groups_the_issuer_holds_now(
    arranged: Arranged,
) -> None:
    """CP-3: the groups of the refresh grant, not those of the sign-in."""
    arranged.scene.issuer.subject_claims["subject-1"]["groups"] = ["/changed"]

    groups = asyncio.run(arranged.reader.groups_of(arranged.session_id))

    assert groups == frozenset({"/changed"})


def test_a_rotated_refresh_token_is_stored(arranged: Arranged) -> None:
    """The library stores the rotation, and the reader asks the issuer once."""
    arranged.scene.issuer.refresh_answer_members["refresh_token"] = ROTATED
    before = len(grant_types(arranged.scene.issuer))

    asyncio.run(arranged.reader.groups_of(arranged.session_id))

    assert arranged.scene.stored_tokens() == [ROTATED]
    assert len(grant_types(arranged.scene.issuer)) - before == 1


def test_a_revoked_refresh_token_asks_the_person_to_sign_in_again(
    arranged: Arranged,
) -> None:
    """A revoked refresh token is a sign-in-again refusal."""
    del arranged.scene.issuer.refresh_tokens[REFRESH]

    refusal = asyncio.run(arranged.reader.groups_of(arranged.session_id))

    assert refusal is AccessRefusal.SIGN_IN_AGAIN


def test_a_session_row_deleted_between_the_two_transactions_ends_the_session(
    arranged: Arranged,
) -> None:
    """A row deleted mid-rotation ends the session."""
    arranged.scene.issuer.refresh_answer_members["refresh_token"] = ROTATED
    arranged.scene.issuer.before_exchange = lambda _request: (
        arranged.scene.sessions.delete(arranged.session_id)
    )

    refusal = asyncio.run(arranged.reader.groups_of(arranged.session_id))

    assert refusal is AccessRefusal.SESSION_ENDED
    assert arranged.scene.stored_tokens() == []


def _the_token_endpoint_is_down(arranged: Arranged, _: pytest.MonkeyPatch) -> None:
    arranged.scene.issuer.token_endpoint_down = True


def _a_refusal_without_an_issuer_cause(
    *_args: object, **_kwargs: object
) -> AccessTokenRefusal:
    return AccessTokenRefusal(AccessTokenRefusalReason.ISSUER_UNAVAILABLE)


def _the_refusal_names_no_issuer_cause(
    _: Arranged, patching: pytest.MonkeyPatch
) -> None:
    patching.setattr(
        session_access, "current_groups", _a_refusal_without_an_issuer_cause
    )


@pytest.mark.parametrize(
    ("arrange", "issuer_reason"),
    [
        (_the_token_endpoint_is_down, "token-endpoint-failed"),
        (_the_refusal_names_no_issuer_cause, None),
    ],
    ids=["issuer down", "no issuer cause"],
)
def test_an_issuer_that_is_down_is_one_failed_line_naming_the_reason(
    arranged: Arranged,
    arrange: Callable[[Arranged, pytest.MonkeyPatch], None],
    issuer_reason: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unavailable issuer is one failed line, with closed reasons."""
    arrange(arranged, monkeypatch)

    with json_logged(capsys) as logged:
        refusal = asyncio.run(arranged.reader.groups_of(arranged.session_id))

    assert refusal is AccessRefusal.ISSUER_UNAVAILABLE
    (line,) = [one for one in logged.lines if one["event"] == ACCESS_LINE]
    assert line["outcome"] == "failed"
    assert line["reason"] == "issuer_unavailable"
    assert line["issuer_reason"] == issuer_reason
    assert line["purpose"] == "groups"


class _LoadFails(PostgresSessions):
    def load(self, session_id: str) -> SessionRecord | None:
        error = RuntimeError(THREAD_ERROR)
        error.__context__ = RuntimeError(THREAD_ERROR)
        raise error


@pytest.mark.parametrize(
    ("read", "purpose"),
    [("groups_of", "groups"), ("speech_tokens_of", "speech_tokens")],
    ids=["groups", "speech-tokens"],
)
def test_a_thread_that_raises_is_one_unavailable_error_naming_only_its_type(
    arranged: Arranged, capsys: pytest.CaptureFixture[str], read: str, purpose: str
) -> None:
    """The error is foreign and may hold a token, so only its type is shown."""
    scene = arranged.scene
    reader = SessionAccess(
        scene.relying_party,
        _LoadFails(arranged.engine),
        scene.config,
        speech_scope=A_SPEECH_SCOPE,
    )

    running = getattr(reader, read)(arranged.session_id)

    with (
        json_logged(capsys) as logged,
        pytest.raises(CoPresenterUnavailableError) as failed,
    ):
        asyncio.run(running)

    assert (failed.value.__cause__, failed.value.__context__) == (None, None)
    assert THREAD_ERROR not in logged.text
    (line,) = [one for one in logged.lines if one["event"] == ACCESS_LINE]
    assert (line["outcome"], line["reason"], line["cause"]) == (
        "failed",
        "read_failed",
        "RuntimeError",
    )
    assert (line["level"], line["purpose"]) == ("error", purpose)


class RecordingExecutor(ThreadPoolExecutor):
    """A thread pool that keeps each future it hands out."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        super().__init__()
        self.recorded: list[Future[Any]] = []

    def submit[**Arguments, Result](
        self,
        fn: Callable[Arguments, Result],
        /,
        *args: Arguments.args,
        **kwargs: Arguments.kwargs,
    ) -> Future[Result]:
        future = super().submit(fn, *args, **kwargs)
        self.recorded.append(future)
        return future


def _hold_the_thread(arranged: Arranged) -> tuple[asyncio.Event, threading.Event]:
    """Park the grant's thread at the issuer; return (entered, release)."""
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def hold_the_thread(_request: TokenRequest) -> None:
        loop.call_soon_threadsafe(entered.set)
        release.wait(_THREAD_WAIT_SECONDS)

    arranged.scene.issuer.before_exchange = hold_the_thread
    return entered, release


async def _cancel_while_the_thread_runs(
    arranged: Arranged, executor: RecordingExecutor
) -> asyncio.CancelledError:
    entered, release = _hold_the_thread(arranged)
    task = asyncio.create_task(arranged.read(arranged.session_id))
    await entered.wait()
    task.cancel()
    release.set()
    await asyncio.wrap_future(executor.recorded[0])
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    return caught.value


async def _cancel_as_the_thread_returns(
    arranged: Arranged, executor: RecordingExecutor
) -> asyncio.CancelledError:
    entered, release = _hold_the_thread(arranged)
    task = asyncio.create_task(arranged.read(arranged.session_id))
    await entered.wait()
    release.set()
    # Blocking the loop here keeps the returned thread's result undelivered, so
    # the cancellation reaches a task still waiting on a thread that is done.
    executor.recorded[0].result(_THREAD_WAIT_SECONDS)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    return caught.value


@pytest.mark.parametrize(
    "cancel",
    [_cancel_while_the_thread_runs, _cancel_as_the_thread_returns],
    ids=["inside-the-thread", "after-the-thread-returned"],
)
def test_a_cancelled_read_still_stores_the_rotation_and_leaves_no_chain(
    arranged_read: Arranged,
    cancel: Callable[[Arranged, RecordingExecutor], Awaitable[asyncio.CancelledError]],
) -> None:
    """Cancelling either read leaves no chain; the rotation stands."""
    arranged = arranged_read
    arranged.scene.issuer.refresh_answer_members["refresh_token"] = ROTATED

    @on_an_event_loop
    async def drive() -> None:
        executor = RecordingExecutor()
        asyncio.get_running_loop().set_default_executor(executor)
        try:
            error = await cancel(arranged, executor)
        finally:
            executor.shutdown(wait=True)
        assert (error.__cause__, error.__context__) == (None, None)

    drive()

    assert arranged.scene.stored_tokens() == [ROTATED]


@pytest.mark.parametrize(
    "interruption", [KeyboardInterrupt(), SystemExit(1)], ids=["keyboard", "exit"]
)
def test_process_control_in_the_thread_passes_through_without_a_chain(
    arranged: Arranged, interruption: BaseException
) -> None:
    """An interrupt is the caller's, not one more unavailable error."""
    scene = arranged.scene

    class LoadInterrupts(PostgresSessions):
        def load(self, session_id: str) -> SessionRecord | None:
            raise interruption

    reader = SessionAccess(
        scene.relying_party,
        LoadInterrupts(arranged.engine),
        scene.config,
        speech_scope=A_SPEECH_SCOPE,
    )

    reading = reader.groups_of(arranged.session_id)

    with pytest.raises(type(interruption)) as passed:
        asyncio.run(reading)

    assert passed.value is interruption
    assert (passed.value.__cause__, passed.value.__context__) == (None, None)
