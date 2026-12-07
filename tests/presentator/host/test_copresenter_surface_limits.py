"""The co-presenter ask over the real answerer: disconnect, deadline, leave."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from presentator.api.copresenter import (
    CoPresenterSurface,
    add_copresenter_routes,
)
from presentator.application.copresenter import CoPresenterUse
from presentator.contracts.models import Role, User
from tests.presentator.agent.support.transports import HeldTransport
from tests.presentator.application.support.ask_leases import (
    FakeAskLimiter,
    FakeAskTicket,
)
from tests.presentator.application.support.fakes import (
    FakeDeckStore,
    FrozenClock,
    RecordingAudit,
)
from tests.support.copresenter_hosts import (
    RecordingLimiter,
    SurfaceFakes,
    a_surface_factory,
)
from tests.support.copresenter_support import (
    A_DECK,
    AN_ANSWER_DEADLINE_SECONDS,
    ASK,
    QUESTION,
    SPOKEN_QUESTION,
    TALK_ORIGIN,
    FakePersonAccess,
    PrivateFakes,
    a_copresenter_talk_host,
    a_use,
    ask,
    drop_every_message,
    receive_then_wait_forever,
    the_admins_decks,
)
from tests.support.instance_settings import a_settings
from tests.support.lobby import A_TALK_ADDRESS, ADMIN, NOW, a_talk_auth
from tests.support.scene_stores import held_in_memory

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Message, Scope

    from presentator.contracts.decks import Deck
    from presentator.ports.copresenter import AskLimiter


_A_SHORT_DEADLINE_SECONDS = 0.05


@dataclass(frozen=True)
class FixedSession:
    """The admitted session of a browser."""

    session_id: str = "session"
    user_id: str = ADMIN
    person: User = field(
        default_factory=lambda: User(id=ADMIN, username="admin", role=Role.ADMIN)
    )


def test_a_disconnect_before_the_answer_streams_still_frees_the_session() -> None:
    limiter = FakeAskLimiter()
    private = PrivateFakes()
    app = FastAPI()
    add_copresenter_routes(
        app,
        surface=CoPresenterSurface(
            use=a_use(private, the_admins_decks()),
            limiter=limiter,
            browser_origin=TALK_ORIGIN,
            deadline_seconds=AN_ANSWER_DEADLINE_SECONDS,
        ),
        admission=lambda _connection: FixedSession(),
    )

    asyncio.run(_ask_and_disconnect_before_the_body_is_sent(app))

    assert private.answers.messages == []
    assert limiter.freed == [FixedSession().session_id]
    assert isinstance(
        asyncio.run(limiter.admit(FixedSession().session_id)), FakeAskTicket
    )


async def _ask_and_disconnect_before_the_body_is_sent(app: ASGIApp) -> None:
    messages: list[Message] = [
        {"type": "http.request", "body": json.dumps(QUESTION).encode()},
        {"type": "http.disconnect"},
    ]

    receive = receive_then_wait_forever(messages)

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            await asyncio.Future()

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/copresenter/ask",
        "raw_path": b"/copresenter/ask",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 443),
        "state": {},
    }

    await app(scope, receive, send)


def _with_the_admission_answering_for_the_session(
    use: CoPresenterUse,
) -> CoPresenterUse:
    """The routes' admission is a fixed session, which holds no stored session."""
    return replace(use, person_access=FakePersonAccess())


def _a_hanging_app(
    gateway: HeldTransport,
    limiter: AskLimiter,
    admission: Callable[[object], FixedSession | None],
    decks: FakeDeckStore | None = None,
) -> FastAPI:
    app = FastAPI()
    sessions = held_in_memory(RecordingAudit()).stores.sessions
    surface = a_surface_factory(
        SurfaceFakes(
            settings=a_settings(),
            gateway=gateway,
            limiter=limiter,
            delay=asyncio.sleep,
            errors=[],
            stand_in=_with_the_admission_answering_for_the_session,
        )
    )
    add_copresenter_routes(
        app,
        surface=surface(
            decks or the_admins_decks(),
            sessions,
            a_talk_auth(FrozenClock(instant=NOW), sessions=sessions),
        ),
        admission=admission,
    )
    return app


def test_a_browser_that_leaves_mid_answer_closes_the_backend_and_calls_no_more() -> (
    None
):
    """C9: the held gateway call is cancelled, none follows, and the ticket is freed."""
    gateway = HeldTransport()
    limiter = FakeAskLimiter()
    app = _a_hanging_app(gateway, limiter, lambda _connection: FixedSession())

    asyncio.run(_ask_and_leave_while_the_gateway_holds(app, gateway))

    assert gateway.cancelled
    assert len(gateway.requests) == 1
    assert limiter.freed == [FixedSession().session_id]
    assert isinstance(
        asyncio.run(limiter.admit(FixedSession().session_id)), FakeAskTicket
    )


@dataclass
class _DecksReadOnThreads(FakeDeckStore):
    """The admin's decks, noting the thread each deck is read on."""

    read_on: list[int] = field(default_factory=list[int])

    def get(self, slug: str) -> Deck | None:
        self.read_on.append(threading.get_ident())
        return super().get(slug)


def test_the_auth_and_deck_lookup_of_the_admission_run_off_the_event_loop_thread() -> (
    None
):
    """The session and deck reads block on their stores, so they belong to the hop."""
    admitted_on: list[int] = []

    def admission(_connection: object) -> FixedSession:
        admitted_on.append(threading.get_ident())
        return FixedSession()

    gateway = HeldTransport()
    decks = _DecksReadOnThreads(kept=the_admins_decks().kept)
    app = _a_hanging_app(gateway, FakeAskLimiter(), admission, decks)

    asyncio.run(_ask_and_leave_while_the_gateway_holds(app, gateway))

    assert admitted_on
    assert decks.read_on
    assert threading.get_ident() not in [*admitted_on, *decks.read_on]


@pytest.mark.parametrize(
    ("session", "deck", "status"),
    [
        (None, A_DECK, HTTPStatus.UNAUTHORIZED),
        (FixedSession(), "not-a-deck", HTTPStatus.NOT_FOUND),
    ],
    ids=["not-signed-in", "unknown-deck"],
)
def test_a_refused_auth_or_deck_never_asks_the_limiter(
    session: FixedSession | None, deck: str, status: HTTPStatus
) -> None:
    limiter = RecordingLimiter()
    app = _a_hanging_app(HeldTransport(), limiter, lambda _connection: session)

    response = TestClient(app).post(ASK, json={**QUESTION, "deck": deck})

    assert response.status_code == status
    assert limiter.session_ids == []


def test_an_answer_that_outruns_the_deadline_ends_visibly_and_frees_the_lease() -> None:
    limiter = FakeAskLimiter()
    lobby, private, _clock = a_copresenter_talk_host(
        limiter=limiter, deadline_seconds=_A_SHORT_DEADLINE_SECONDS
    )
    lobby.sign_in()
    private.answers.hold = True

    outrun = ask(lobby.client)
    private.answers.hold = False
    next_answer = ask(lobby.client)

    assert outrun.status_code == HTTPStatus.OK
    assert "event: error" in outrun.text
    assert "event: done" in next_answer.text
    assert len(limiter.freed) == len([outrun, next_answer])


async def _ask_and_leave_while_the_gateway_holds(
    app: ASGIApp, gateway: HeldTransport
) -> None:
    messages: list[Message] = [
        {
            "type": "http.request",
            "body": json.dumps({**SPOKEN_QUESTION, "deck": A_DECK}).encode(),
        }
    ]

    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        await gateway.arrived.wait()
        return {"type": "http.disconnect"}

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": ASK,
        "raw_path": ASK.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"talk.testserver"),
            (b"content-type", b"application/json"),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 443),
        "state": {},
    }
    await asyncio.wait_for(app(scope, receive, drop_every_message), timeout=5)


class _SteppedLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock moves only when a test moves it."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 1000.0

    def time(self) -> float:
        return self.now


@pytest.mark.parametrize("deltas", [["Eins ", "Zwei "], ["Eins "]])
def test_a_send_that_stalls_past_the_deadline_ends_with_the_failure_and_frees_lease(
    deltas: list[str],
) -> None:
    """The next event is already available when the stalled send resumes."""
    limiter = FakeAskLimiter()
    private = PrivateFakes()
    private.answers.deltas = deltas
    app = FastAPI()
    add_copresenter_routes(
        app,
        surface=CoPresenterSurface(
            use=a_use(private, the_admins_decks()),
            limiter=limiter,
            browser_origin=A_TALK_ADDRESS,
            deadline_seconds=AN_ANSWER_DEADLINE_SECONDS,
        ),
        admission=lambda _connection: FixedSession(),
    )

    with asyncio.Runner(loop_factory=_SteppedLoop) as runner:
        loop = cast("_SteppedLoop", runner.get_loop())
        body = runner.run(_ask_while_the_first_send_outlasts_the_deadline(app, loop))

    assert body.count("event: text") == 1
    assert "Zwei" not in body
    assert "event: done" not in body
    assert body.count("event: error") == 1
    assert private.answers.exits == 1
    assert private.answers.reader_closed
    assert limiter.freed == [FixedSession().session_id]
    assert isinstance(
        asyncio.run(limiter.admit(FixedSession().session_id)), FakeAskTicket
    )


async def _ask_while_the_first_send_outlasts_the_deadline(
    app: ASGIApp, loop: _SteppedLoop
) -> str:
    messages: list[Message] = [
        {
            "type": "http.request",
            "body": json.dumps({**SPOKEN_QUESTION, "deck": A_DECK}).encode(),
        }
    ]
    sent: list[bytes] = []

    receive = receive_then_wait_forever(messages)

    async def send(message: Message) -> None:
        if message["type"] != "http.response.body":
            return
        sent.append(message.get("body", b""))
        if len(sent) == 1:
            loop.now += AN_ANSWER_DEADLINE_SECONDS + 1

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": ASK,
        "raw_path": ASK.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"talk.testserver"),
            (b"content-type", b"application/json"),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 443),
        "state": {},
    }
    await app(scope, receive, send)
    return b"".join(sent).decode()
