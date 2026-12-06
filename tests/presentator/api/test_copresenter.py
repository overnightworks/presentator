"""The browser co-presenter path uses the existing login and narrow inputs."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, override

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from speech_client.relay import HopClose
from starlette.websockets import WebSocketDisconnect
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME
from webauth.single_process_stores import StoredSession

from presentator.api.copresenter import (
    CoPresenterSurface,
    add_copresenter_routes,
)
from presentator.api.health import Stopping
from presentator.application.identity import SESSION_LIFETIME
from presentator.contracts.copresenter import (
    CoPresenterUnavailableError,
    HearingTranscript,
)
from presentator.contracts.models import Role
from presentator.contracts.words import SOURCE_LANGUAGE
from tests.presentator.application.support.ask_leases import (
    FakeAskLimiter,
)
from tests.presentator.application.support.fakes import (
    CountedSessions,
    FakeDeckStore,
    FakeUserStore,
)
from tests.support.copresenter_support import (
    AN_ANSWER_DEADLINE_SECONDS,
    HEARING,
    INTERNAL_ERROR,
    POLICY_VIOLATION,
    QUESTION,
    SERVICE_RESTART,
    TALK_ORIGIN,
    ManualDeadline,
    PrivateFakes,
    a_copresenter_talk_host,
    a_use,
    ask,
    receive_then_wait_forever,
    who,
)
from tests.support.lobby import USERNAME, Lobby, account_id_of
from tests.support.log_lines import events_of, json_logged

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection
    from starlette.types import Message, Scope


def test_signed_out_and_forged_sessions_never_reach_the_private_service() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client

    signed_out = client.get("/copresenter/who", headers={"accept": "application/json"})
    client.cookies.set(DEFAULT_SESSION_COOKIE_NAME, "forged")
    forged = client.get("/copresenter/who", headers={"accept": "application/json"})

    assert signed_out.status_code == HTTPStatus.UNAUTHORIZED
    assert forged.status_code == HTTPStatus.UNAUTHORIZED
    assert private.speech.readiness_calls == 0

    for cookie in (None, "forged"):
        if cookie is None:
            client.cookies.clear()
        else:
            client.cookies.set(DEFAULT_SESSION_COOKIE_NAME, cookie)
        with (
            pytest.raises(WebSocketDisconnect) as refused,
            client.websocket_connect(
                HEARING,
                headers={"origin": TALK_ORIGIN},
            ),
        ):
            pass
        assert refused.value.code == POLICY_VIOLATION
    assert private.speech.hearing_opens == 0


def test_copresenter_routes_refuse_unauthenticated_http_before_private_use() -> None:
    private = PrivateFakes()
    app = FastAPI()

    def no_session(_connection: HTTPConnection) -> None:
        return None

    add_copresenter_routes(
        app,
        surface=CoPresenterSurface(
            use=a_use(private, FakeDeckStore()),
            limiter=FakeAskLimiter(),
            browser_origin=TALK_ORIGIN,
            deadline_seconds=AN_ANSWER_DEADLINE_SECONDS,
        ),
        admission=no_session,
    )
    client = TestClient(app)

    who = client.get("/copresenter/who")
    answer = client.post("/copresenter/ask", json=QUESTION)

    assert who.status_code == HTTPStatus.UNAUTHORIZED
    assert answer.status_code == HTTPStatus.UNAUTHORIZED
    assert private.speech.readiness_calls == 0
    assert private.answers.messages == []


def test_the_admin_receives_the_decks_language_and_speech_readiness() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    lobby.sign_in(role=Role.ADMIN)
    response = who(lobby.client)

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "language": "de",
        "interface_language": SOURCE_LANGUAGE,
        "speech": {"hearing": {"ready": True}},
    }
    assert private.speech.readiness_calls == 1


def test_a_signed_in_user_is_answered_on_every_copresenter_route() -> None:
    """A signed-in user is answered by who, ask and hear."""
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in(role=Role.USER)

    whose = who(client)
    answer = ask(client)
    with client.websocket_connect(HEARING, headers={"origin": TALK_ORIGIN}) as socket:
        socket.send_bytes(b"a user speaks")
        assert socket.receive_json() == {
            "text": "gehört",
            "final": True,
            "language": "de",
            "traceparent": None,
        }

    assert whose.status_code == HTTPStatus.OK
    assert answer.status_code == HTTPStatus.OK
    assert private.speech.readiness_calls == 1
    assert len(private.answers.messages) == 1
    assert private.speech.hearing_opens == 1


def test_a_running_hearing_keeps_going_when_its_person_changes_role() -> None:
    """CP-4: a role change does not end a running hearing."""
    deadline = ManualDeadline()
    lobby, private, _clock = a_copresenter_talk_host(delay=deadline.wait)
    lobby.sign_in(role=Role.ADMIN)

    with lobby.client.websocket_connect(
        HEARING,
        headers={"origin": TALK_ORIGIN},
    ) as socket:
        assert deadline.started.wait(timeout=1)
        _demote(lobby.people.users)
        deadline.release_first()
        socket.send_bytes(b"after the role change")
        assert socket.receive_json() == {
            "text": "gehört",
            "final": True,
            "language": "de",
            "traceparent": None,
        }

    assert private.speech.hearing.frames == [b"after the role change"]


def _demote(users: FakeUserStore) -> None:
    (admin,) = users.held().values()
    users.add(replace(admin, role=Role.USER))


def test_an_answer_in_flight_finishes_when_its_person_changes_role() -> None:
    """CP-4: a role change does not end an answer in flight."""
    deadline = ManualDeadline()
    event_count = 40
    change_after = 2

    def demote_mid_answer(index: int) -> None:
        if index == change_after:
            _demote(lobby.people.users)
            deadline.release_first()

    lobby, private, _clock = a_copresenter_talk_host(delay=deadline.wait)
    private.answers.busy_events = event_count
    private.answers.event_hook = demote_mid_answer
    lobby.sign_in(role=Role.ADMIN)

    response = ask(lobby.client)

    assert response.status_code == HTTPStatus.OK
    assert private.answers.generated_events == event_count
    assert private.answers.exits == 1


def test_ask_needs_the_browsers_provenance_and_streams_only_public_events() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    lobby.sign_in()
    cross_site = {"sec-fetch-site": "cross-site"}

    refused = lobby.client.post("/copresenter/ask", json=QUESTION, headers=cross_site)
    response = ask(lobby.client)

    assert refused.status_code == HTTPStatus.FORBIDDEN
    assert response.status_code == HTTPStatus.OK
    assert "event: text" in response.text
    assert "event: audio" in response.text
    assert "UklGRg==" in response.text
    (message,) = private.answers.messages
    assert "The person said: Was ist wichtig?" in message
    assert "You are on slide 2." in message


def test_private_answer_events_preserve_the_public_stream_contract() -> None:
    """CP-12: the private answer ends with a done event marked AI generated."""
    lobby, private, _clock = a_copresenter_talk_host()
    private.answers.deltas = ["Der Anfang. ", "Der Satz."]
    lobby.sign_in()

    response = ask(lobby.client)

    assert re.findall(r"^event: (\w+)$", response.text, re.MULTILINE) == [
        "text",
        "text",
        "sentence",
        "audio",
        "sentence",
        "audio",
        "done",
    ]
    assert response.text.endswith(
        'event: done\ndata: {"text": "Der Anfang. Der Satz.", "ai_generated": true}\n\n'
    )
    assert private.answers.exits == 1


def test_private_answer_refusal_and_clean_end_do_not_invent_an_answer() -> None:
    """CP-12: a refusal or a clean end never invents a done answer."""
    lobby, private, _clock = a_copresenter_talk_host()
    lobby.sign_in()

    private.answers.unavailable = CoPresenterUnavailableError()
    refused = ask(lobby.client)
    private.answers.unavailable = None
    private.answers.deltas = []
    ended = ask(lobby.client)

    assert refused.text == (
        'event: error\ndata: {"message": "the answer could not be spoken"}\n\n'
    )
    assert ended.text == 'event: done\ndata: {"text": "", "ai_generated": true}\n\n'
    assert private.answers.exits == 1


def test_foreign_origin_and_a_stray_query_open_no_private_hearing() -> None:
    lobby, private, clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()
    clock.advance(timedelta(minutes=5))

    for headers in ({"origin": "https://foreign.test"}, {}):
        with (
            pytest.raises(WebSocketDisconnect) as foreign,
            client.websocket_connect(HEARING, headers=headers),
        ):
            pass
        assert foreign.value.code == POLICY_VIOLATION
    assert lobby.people.sessions.loads == 0

    for stray in ("&credential=must-not-travel", "&language=en"):
        with (
            pytest.raises(WebSocketDisconnect) as extra_query,
            client.websocket_connect(
                f"{HEARING}{stray}", headers={"origin": TALK_ORIGIN}
            ),
        ):
            pass
        assert extra_query.value.code == POLICY_VIOLATION
    assert private.speech.hearing_opens == 0


def test_a_browser_that_sends_nothing_opens_the_hearing_at_accept_with_no_audio() -> (
    None
):
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()

    with client.websocket_connect(HEARING, headers={"origin": TALK_ORIGIN}):
        pass

    assert private.speech.hearing_opens == 1
    assert private.speech.hearing.frames == []


def test_an_active_session_keeps_hearing_after_an_authoritative_recheck() -> None:
    deadline = ManualDeadline()
    lobby, private, _clock = a_copresenter_talk_host(delay=deadline.wait)
    client = lobby.client
    lobby.sign_in()

    with client.websocket_connect(
        HEARING,
        headers={"origin": TALK_ORIGIN},
    ) as socket:
        assert deadline.started.wait(timeout=1)
        deadline.release_first()
        socket.send_bytes(b"pcm after the session check")
        assert socket.receive_json() == {
            "text": "gehört",
            "final": True,
            "language": "de",
            "traceparent": None,
        }

    assert private.speech.hearing.frames == [b"pcm after the session check"]
    assert private.speech.hearing.closed == 1


def test_binary_hearing_forwards_pcm_and_returns_only_typed_transcripts() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    private.speech.hearing.events = [
        HearingTranscript(text="erste Antwort", final=False),
        HearingTranscript(text="second answer", final=True, language="en"),
        HearingTranscript(text="zweite Antwort", final=True, language="de"),
        HearingTranscript(text="leere Antwort", final=False),
    ]
    lobby.sign_in()

    with client.websocket_connect(
        HEARING,
        headers={"origin": TALK_ORIGIN},
    ) as socket:
        socket.send_bytes(b"erstes pcm")
        assert socket.receive_json() == {
            "text": "erste Antwort",
            "final": False,
            "language": None,
            "traceparent": None,
        }
        socket.send_bytes(b"zweites pcm")
        assert socket.receive_json() == {
            "text": "second answer",
            "final": True,
            "language": "en",
            "traceparent": None,
        }
        socket.send_bytes(b"drittes pcm")
        assert socket.receive_json() == {
            "text": "zweite Antwort",
            "final": True,
            "language": "de",
            "traceparent": None,
        }
        socket.send_bytes(b"")
        assert socket.receive_json() == {
            "text": "leere Antwort",
            "final": False,
            "language": None,
            "traceparent": None,
        }

    assert private.speech.hearing.frames == [
        b"erstes pcm",
        b"zweites pcm",
        b"drittes pcm",
        b"",
    ]
    assert private.speech.hearing.closed == 1


def test_a_hearing_without_a_language_is_heard_in_the_source_language() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    lobby.sign_in()
    without_language = HEARING.partition("?")[0]

    with lobby.client.websocket_connect(
        without_language, headers={"origin": TALK_ORIGIN}
    ) as socket:
        socket.send_bytes(b"pcm")
        heard = socket.receive_json()

    assert heard["text"] == "gehört"
    assert private.speech.hearing.frames == [b"pcm"]


def test_a_browser_that_leaves_while_a_transcript_is_sent_ends_the_hearing() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()

    asyncio.run(_send_hearing_event_to_a_disconnected_browser(client))

    assert private.speech.hearing.frames == [b"pcm"]
    assert private.speech.hearing.closed == 1


async def _send_hearing_event_to_a_disconnected_browser(client: TestClient) -> None:
    messages: list[Message] = [
        {"type": "websocket.connect"},
        {"type": "websocket.receive", "bytes": b"pcm"},
    ]
    browser_send_attempted = False

    receive = receive_then_wait_forever(messages)

    async def send(message: Message) -> None:
        nonlocal browser_send_attempted
        if message["type"] == "websocket.send":
            browser_send_attempted = True
            raise OSError

    scope: Scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.5"},
        "http_version": "1.1",
        "scheme": "wss",
        "path": "/copresenter/hear",
        "raw_path": b"/copresenter/hear",
        "query_string": b"language=de",
        "headers": [
            (b"host", b"testserver"),
            (b"origin", TALK_ORIGIN.encode()),
            (
                b"cookie",
                f"{DEFAULT_SESSION_COOKIE_NAME}={client.cookies[DEFAULT_SESSION_COOKIE_NAME]}".encode(),
            ),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 443),
        "subprotocols": [],
        "state": {},
    }

    await client.app(scope, receive, send)

    assert browser_send_attempted
    assert asyncio.all_tasks() == {asyncio.current_task()}


def test_unexpected_private_hearing_failure_closes_the_public_connection(
    capsys: pytest.CaptureFixture[str],
) -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    private_message = "no route to https://objects.example/decks at /srv/decks/a.pdf"
    private.speech.hearing.events = [RuntimeError(private_message)]
    lobby.sign_in()

    with (
        json_logged(capsys) as logged,
        client.websocket_connect(
            HEARING,
            headers={"origin": TALK_ORIGIN},
        ) as socket,
    ):
        socket.send_bytes(b"pcm")
        with pytest.raises(WebSocketDisconnect) as refused:
            socket.receive_json()

    (failure,) = events_of(logged, "hearing.failed")
    assert failure["error_type"] == "RuntimeError"
    assert "RuntimeError" in str(failure["frames"])
    assert private_message not in logged.text
    assert refused.value.code == INTERNAL_ERROR
    assert private.speech.hearing.frames == [b"pcm"]
    assert private.speech.hearing.closed == 1


def test_private_failures_expose_only_public_failure_shapes() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()
    private.speech.readiness_unavailable = True

    whose = who(client)
    private.speech.readiness_unavailable = False
    private.answers.unavailable = CoPresenterUnavailableError()
    answer = ask(client)
    private.person_access.unavailable = True
    with (
        client.websocket_connect(
            HEARING,
            headers={"origin": TALK_ORIGIN},
        ) as socket,
        pytest.raises(WebSocketDisconnect) as hearing,
    ):
        socket.receive_json()

    assert whose.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert whose.json() == {"detail": "Co-presenter unavailable"}
    assert answer.text == (
        'event: error\ndata: {"message": "the answer could not be spoken"}\n\n'
    )
    assert hearing.value.code == HopClose.SERVICE_FAILED
    assert private.speech.refusals == 1
    assert private.speech.hearing_opens == 0


def test_local_allowlist_refuses_extra_fields_methods_and_paths() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()

    unknown_field = ask(client, {**QUESTION, "cookie": "must not travel"})
    wrong_method = client.put("/copresenter/who")
    unknown_path = client.get("/copresenter/private")

    assert unknown_field.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert wrong_method.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert unknown_path.status_code == HTTPStatus.NOT_FOUND
    assert private.answers.messages == []


def test_a_session_in_use_is_refused_a_page_past_the_cap() -> None:
    lobby, private, clock = a_copresenter_talk_host()
    lobby.sign_in()
    for _ in range(2):
        clock.advance(SESSION_LIFETIME / 2)
        assert who(lobby.client).status_code == HTTPStatus.OK
    clock.advance(timedelta(seconds=1))
    calls_before = private.speech.readiness_calls

    assert lobby.client.get("/copresenter/who").status_code == HTTPStatus.FOUND
    assert private.speech.readiness_calls == calls_before


def test_a_session_in_use_is_refused_the_hearing_past_the_cap() -> None:
    lobby, private, clock = a_copresenter_talk_host()
    lobby.sign_in()
    for _ in range(2):
        clock.advance(SESSION_LIFETIME / 2)
        assert who(lobby.client).status_code == HTTPStatus.OK
    clock.advance(timedelta(seconds=1))
    touches_before = lobby.people.sessions.touches

    with (
        pytest.raises(WebSocketDisconnect) as refused,
        lobby.client.websocket_connect(HEARING, headers={"origin": TALK_ORIGIN}),
    ):
        pass

    assert refused.value.code == POLICY_VIOLATION
    assert private.speech.hearing_opens == 0
    assert lobby.people.sessions.touches == touches_before


@pytest.mark.parametrize(
    ("after_the_check", "closed"),
    [
        pytest.param(timedelta(seconds=30), False, id="recheck-exactly-at-the-cap"),
        pytest.param(timedelta(seconds=31), True, id="recheck-one-second-past-the-cap"),
    ],
)
def test_a_running_hearing_ends_at_the_cap_on_its_recheck(
    after_the_check: timedelta,
    *,
    closed: bool,
) -> None:
    deadline = ManualDeadline()
    lobby, private, clock = a_copresenter_talk_host(delay=deadline.wait)
    lobby.sign_in()
    clock.advance(SESSION_LIFETIME - timedelta(seconds=30))

    with lobby.client.websocket_connect(
        HEARING,
        headers={"origin": TALK_ORIGIN},
    ) as socket:
        assert deadline.started.wait(timeout=1)
        assert private.speech.relaying.wait(timeout=1)
        touches_before = lobby.people.sessions.touches
        clock.advance(after_the_check)
        deadline.release_first()
        if closed:
            with pytest.raises(WebSocketDisconnect) as ended:
                socket.receive_json()
            assert ended.value.code == HopClose.NORMAL
        else:
            socket.send_bytes(b"pcm after the check")
            assert socket.receive_json() == {
                "text": "gehört",
                "final": True,
                "language": "de",
                "traceparent": None,
            }

    if closed:
        assert private.speech.hearing.frames == []
        assert lobby.people.sessions.touches == touches_before
    else:
        assert private.speech.hearing.frames == [b"pcm after the check"]


def test_expired_and_logged_out_sessions_are_refused_before_private_use() -> None:
    expired_lobby, expired_private, clock = a_copresenter_talk_host()
    expired = expired_lobby.client
    expired_lobby.sign_in()
    clock.advance(SESSION_LIFETIME + timedelta(seconds=1))

    assert expired.get("/copresenter/who").status_code == HTTPStatus.FOUND
    assert expired_private.speech.readiness_calls == 0

    logged_out_lobby, logged_out_private, _clock = a_copresenter_talk_host()
    logged_out = logged_out_lobby.client
    logged_out_lobby.sign_in()
    logged_out_lobby.people.sessions.delete_for_user(account_id_of(USERNAME))

    assert logged_out.get("/copresenter/who").status_code == HTTPStatus.FOUND
    assert logged_out_private.speech.readiness_calls == 0


class FailingSessions(CountedSessions):
    """A session store that can fail its read boundary."""

    fail_reads: bool = False

    @override
    def load(self, session_id: str) -> StoredSession | None:
        if self.fail_reads:
            message = "session store unavailable"
            raise RuntimeError(message)
        return super().load(session_id)


def _failing(lobby: Lobby) -> FailingSessions:
    sessions = lobby.people.sessions
    assert isinstance(sessions, FailingSessions)
    return sessions


@pytest.mark.parametrize("failure", ["account-gone", "store-error"])
def test_identity_loss_fails_closed_before_private_use(failure: str) -> None:
    lobby, private, _clock = a_copresenter_talk_host(sessions=FailingSessions)
    client = lobby.client
    lobby.sign_in(role=Role.ADMIN)

    if failure == "account-gone":
        lobby.people.users.delete_account(account_id_of(USERNAME))
    else:
        _failing(lobby).fail_reads = True
    if failure == "store-error":
        with pytest.raises(RuntimeError, match="session store unavailable"):
            client.get("/copresenter/who")
    else:
        assert client.get("/copresenter/who").status_code == HTTPStatus.FOUND

    assert private.speech.readiness_calls == 0


def test_session_store_failure_refuses_websocket_admission_before_private_use() -> None:
    lobby, private, _clock = a_copresenter_talk_host(sessions=FailingSessions)
    client = lobby.client
    lobby.sign_in()
    _failing(lobby).fail_reads = True

    with (
        pytest.raises(RuntimeError, match="session store unavailable"),
        client.websocket_connect(
            HEARING,
            headers={"origin": TALK_ORIGIN},
        ),
    ):
        pass

    assert private.speech.hearing_opens == 0


def test_session_store_loss_cancels_an_accepted_answer_at_its_deadline() -> None:
    async def lose_store(_seconds: float) -> None:
        for _turn in range(5):
            await asyncio.sleep(0)
        _failing(lobby).fail_reads = True

    lobby, private, _clock = a_copresenter_talk_host(
        sessions=FailingSessions, delay=lose_store
    )
    client = lobby.client
    private.answers.hold = True
    lobby.sign_in()

    response = ask(client)

    assert response.status_code == HTTPStatus.OK
    assert "event: text" in response.text
    assert "event: audio" not in response.text
    assert "event: done" not in response.text
    assert len(private.answers.messages) == 1
    assert private.answers.exits == 1
    assert private.answers.reader_closed_before_context_exit


def test_busy_answer_stops_at_its_persistent_authorization_deadline() -> None:
    """CP-14."""
    deadline = ManualDeadline()
    event_count = 40
    refuse_after = 2

    def end_session(index: int) -> None:
        if index == refuse_after:
            lobby.people.users.delete_account(account_id_of(USERNAME))
            deadline.release_first()

    lobby, private, _clock = a_copresenter_talk_host(delay=deadline.wait)
    client = lobby.client
    private.answers.busy_events = event_count
    private.answers.event_hook = end_session
    lobby.sign_in()

    response = ask(client)

    assert response.status_code == HTTPStatus.OK
    assert response.text.count("event: text") < event_count
    assert private.answers.generated_events < event_count
    assert private.answers.exits == 1


@pytest.mark.parametrize("loss", ["account-gone", "store-error"])
def test_busy_local_hearing_stops_before_more_pcm_after_authoritative_loss(
    loss: str,
) -> None:
    """CP-14."""
    deadline = ManualDeadline()
    lobby, private, _clock = a_copresenter_talk_host(
        sessions=FailingSessions, delay=deadline.wait
    )
    client = lobby.client
    private.speech.hearing.events = [
        HearingTranscript(text="eins", final=True, language="de"),
        HearingTranscript(text="zwei", final=True, language="de"),
    ]
    lobby.sign_in()

    with client.websocket_connect(
        HEARING,
        headers={"origin": TALK_ORIGIN},
    ) as socket:
        assert deadline.started.wait(timeout=1)
        socket.send_bytes(b"before loss")
        assert socket.receive_json()["text"] == "eins"
        frames_before_loss = list(private.speech.hearing.frames)
        if loss == "account-gone":
            lobby.people.users.delete_account(account_id_of(USERNAME))
        else:
            _failing(lobby).fail_reads = True
        deadline.release_first()
        socket.send_bytes(b"after loss")
        with pytest.raises(WebSocketDisconnect) as ended:
            socket.receive_json()

    assert ended.value.code == HopClose.NORMAL
    assert private.speech.hearing.frames == frames_before_loss
    assert private.speech.hearing.closed == 1


def test_a_stopping_instance_takes_no_new_ask_and_closes_a_hearing_with_1012() -> None:
    stopping = Stopping()
    lobby, private, _clock = a_copresenter_talk_host(stopping=stopping)
    lobby.sign_in(role=Role.ADMIN)
    stopping.begin()

    answer = ask(lobby.client)
    with (
        lobby.client.websocket_connect(
            HEARING, headers={"origin": TALK_ORIGIN}
        ) as socket,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        socket.receive_text()

    assert answer.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert private.answers.messages == []
    assert closed.value.code == SERVICE_RESTART
    assert private.speech.hearing_opens == 0
