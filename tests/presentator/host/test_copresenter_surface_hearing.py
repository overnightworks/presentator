"""The hearing route through the real adapter and client, against the fake service."""

from __future__ import annotations

import json
import logging
import threading
from http import HTTPStatus
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import pytest
from speech_client import realtime_wire, wire
from speech_client.relay import HOP_FRAME_BYTES, HopClose
from speech_client.testing import RefusalAnswer, Say, SessionAnswer
from starlette.websockets import WebSocketDisconnect
from webauth.oidc import OidcRefusalReason, TokenRequest

from tests.presentator.adapters.support.serving import (
    RawPeer,
    never_answers,
    nobody_listens,
)
from tests.support.copresenter_hosts import (
    ACCESS,
    ROTATED,
    delete_the_sessions,
    the_refresh_token_is_revoked,
    the_session_ends_at_the_reopening,
    the_session_ends_during_the_grant,
    the_token_endpoint_goes_down,
    the_token_thread_fails,
)
from tests.support.copresenter_support import HEARING
from tests.support.hearing_endings import HEARING_ENDS
from tests.support.leak_support import PLANTED, everything_shown
from tests.support.lobby import A_SPEECH_SCOPE, A_TALK_ADDRESS
from tests.support.log_lines import LoggedText, LogLine, json_lines_among
from tests.support.sign_in_support import (
    CLIENT_CREDENTIALS,
    grant_types,
    workload_scopes,
)
from tests.support.speech_answers import (
    DRAINING,
    MALFORMED_PEERS,
    a_completed,
    a_delta,
    a_failed_item,
    a_raw_answer,
    a_speech_service,
    an_error_event,
    busy_at_the_upgrade,
    sending,
)
from tests.support.speech_drive import (
    FIRST_AUDIO,
    ORIGIN,
    THREAD_WAIT_SECONDS,
    WORKLOAD,
    SpeechInstance,
    SpeechScenario,
    a_speech_instance,
    appended_audio,
    assert_nothing_shows,
    client_events,
    hear_and_record,
    recorded_logs,
    recording_logs,
    stored_session_rows,
    the_session_of,
    wait_for,
    wait_for_client_events,
)
from tests.support.speech_leaks import LEAK_HEARINGS, refusing_every_workload_grant
from tests.support.talk_support import Hosts

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import Callable

    from speech_client.testing import FakeSpeechService
    from starlette.testclient import WebSocketTestSession

    from tests.presentator.adapters.support.serving import Served


_POLICY_VIOLATION = 1008
_SHORT_SECONDS = 0.5
_THE_FIRST_FRAME = FIRST_AUDIO
_SESSION_ENDED = "hearing_session.ended"
_OVER_THE_HELD_LIMIT = (2 * 1024 * 1024) // HOP_FRAME_BYTES + 2


def _warnings(logged: list[logging.LogRecord]) -> list[str]:
    return [
        record.getMessage()
        for record in logged
        if record.levelno >= logging.WARNING and record.name.startswith("presentator")
    ]


def _session_lines(capsys: pytest.CaptureFixture[str]) -> list[LogLine]:
    return [
        one
        for one in json_lines_among(LoggedText(capsys).text)
        if one["event"] == _SESSION_ENDED
    ]


def _the_session_line(capsys: pytest.CaptureFixture[str]) -> LogLine:
    (line,) = _session_lines(capsys)
    return line


def _hearing_lines(capsys: pytest.CaptureFixture[str]) -> str:
    """The hearing's own lines as written, without the request lines."""
    return json.dumps(
        [
            line
            for line in json_lines_among(LoggedText(capsys).text)
            if str(line["event"]).startswith("hearing_")
        ]
    )


def _reading_scenario(service: FakeSpeechService) -> SpeechScenario:
    service.answer_upgrades(SessionAnswer())
    return SpeechScenario(service=service)


def _release_the_recheck(instance: SpeechInstance) -> None:
    assert instance.deadline.started.wait(THREAD_WAIT_SECONDS)
    instance.deadline.release_first()


def _held_at_the_workload_grant(
    hosts: Hosts, *, then: Callable[[], None] = lambda: None
) -> tuple[threading.Event, threading.Event]:
    """Park the grant's thread at the issuer; return (entered, release)."""
    entered = threading.Event()
    release = threading.Event()

    def hold(request: TokenRequest) -> None:
        if request.form["grant_type"] == CLIENT_CREDENTIALS:
            entered.set()
            then()
            release.wait(THREAD_WAIT_SECONDS)

    hosts.issuer.before_exchange = hold
    return entered, release


def _closed_with(socket: WebSocketTestSession) -> WebSocketDisconnect:
    with pytest.raises(WebSocketDisconnect) as closed:
        socket.receive_json()
    return closed.value


@pytest.mark.parametrize("case", HEARING_ENDS)
def test_the_browser_gets_no_frame_and_the_close_the_service_ended_with(
    case: str,
) -> None:
    ending = HEARING_ENDS[case]
    scenario = (
        SpeechScenario(service=ending.service())
        if ending.peer is None
        else SpeechScenario(peer=ending.peer)
    )
    with a_speech_instance(scenario) as instance:
        heard = hear_and_record(instance)

    assert heard.frames == []
    assert heard.closed_with == ending.close
    if ending.close == HopClose.NORMAL:
        assert _warnings(heard.logged) == []


def test_a_final_transcript_carries_the_trace_of_the_turn_the_service_heard() -> None:
    turn = f"00-{'1' * 32}-{'2' * 16}-01"
    service = a_speech_service(
        sending(a_delta("Ha"), a_completed("Hallo.", traceparent=turn))
    )
    with a_speech_instance(SpeechScenario(service=service)) as instance:
        heard = hear_and_record(instance)

    assert [frame["traceparent"] for frame in heard.frames] == [None, turn]


@pytest.mark.parametrize(
    ("peer", "reason"),
    [
        pytest.param(
            RawPeer(MALFORMED_PEERS["status-line-not-http"]).serving,
            "malformed",
            id="status-line-not-http",
        ),
        pytest.param(
            RawPeer(MALFORMED_PEERS["cut-header-block"]).serving,
            "cut",
            id="cut-header-block",
        ),
        pytest.param(
            RawPeer(MALFORMED_PEERS["marked-status-reason"]).serving,
            "malformed",
            id="marked-status-reason",
        ),
        pytest.param(
            RawPeer(b"HTTP/1.1 204 No Content\r\n\r\n").serving,
            "malformed",
            id="no-upgrade-204",
        ),
        pytest.param(nobody_listens, "unreachable", id="nobody-listens"),
    ],
)
def test_a_service_that_answers_the_upgrade_off_the_wire_closes_the_browser_4502(
    peer: Served, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with a_speech_instance(SpeechScenario(peer=peer)) as instance:
        heard = hear_and_record(instance)

    assert heard.frames == []
    assert heard.closed_with == HopClose.SERVICE_FAILED
    session = _the_session_line(capsys)
    assert (session["outcome"], session["reason"]) == ("failed", reason)


@pytest.mark.parametrize(
    "code", [wire.RefusalCode.FORBIDDEN, wire.RefusalCode.NOT_FOUND], ids=str
)
def test_a_refused_upgrade_logs_one_session_line_naming_its_refusal_status_and_code(
    code: wire.RefusalCode, capsys: pytest.CaptureFixture[str]
) -> None:
    service = a_speech_service(RefusalAnswer(wire.refusal(code)))
    with a_speech_instance(SpeechScenario(service=service)) as instance:
        heard = hear_and_record(instance)

    session = _the_session_line(capsys)
    assert (session["reason"], session["status"], session.get("code")) == (
        "refused",
        wire.REFUSAL_STATUS[code],
        code.value,
    )
    assert heard.closed_with == HopClose.SERVICE_FAILED


def test_a_redirect_from_the_service_is_not_followed() -> None:
    elsewhere = a_speech_service()
    with elsewhere:
        redirecting = a_raw_answer(
            HTTPStatus.TEMPORARY_REDIRECT,
            b"",
            ("Location", f"{elsewhere.origin}{wire.REALTIME_PATH}"),
        )
        with a_speech_instance(SpeechScenario(peer=redirecting.serving)) as instance:
            heard = hear_and_record(instance)

    assert heard.closed_with == HopClose.SERVICE_FAILED
    assert not elsewhere.upgrades


@pytest.mark.parametrize(
    "event", [a_failed_item(), an_error_event()], ids=lambda e: type(e).__name__
)
def test_a_failed_item_or_error_event_closes_the_browser_4502_and_the_service_socket(
    event: realtime_wire.ServerEvent, capsys: pytest.CaptureFixture[str]
) -> None:
    service = a_speech_service(SessionAnswer(Say(event)))
    with a_speech_instance(SpeechScenario(service=service)) as instance:
        heard = hear_and_record(instance)
        wait_for(lambda: the_session_of(service).closed)

    session = _the_session_line(capsys)
    assert (session["reason"], session["code"]) == (
        "service_failed",
        wire.RefusalCode.UNAVAILABLE.value,
    )
    assert heard.closed_with == HopClose.SERVICE_FAILED


@pytest.mark.parametrize("language", ["de", "en"])
def test_the_upgrade_carries_the_issued_tokens_and_names_the_language_before_audio(
    language: str,
) -> None:
    service = a_speech_service()
    with (
        a_speech_instance(_reading_scenario(service)) as instance,
        instance.talk.websocket_connect(
            HEARING.replace("language=de", f"language={language}"), headers=ORIGIN
        ) as socket,
    ):
        socket.send_bytes(_THE_FIRST_FRAME)
        wait_for_client_events(service, 2)

    (upgrade,) = service.upgrades
    issued = wire.token_headers(workload_token=WORKLOAD, person_token=ACCESS)
    for name, value in issued.items():
        assert upgrade.headers[name.lower()] == value
    assert [urlsplit(upgrade.target).query for upgrade in service.upgrades] == [
        f"{wire.REALTIME_INTENT_PARAM}={wire.REALTIME_INTENT}"
    ]
    setup, append = client_events(service)
    assert setup["type"] == "session.update"
    update = cast(
        "dict[str, dict[str, dict[str, dict[str, dict[str, list[str]]]]]]", setup
    )
    languages = update["session"]["audio"]["input"]["transcription"]["languages"]
    assert languages[0] == language
    assert set(languages) == set(wire.Language)
    assert append["type"] == "input_audio_buffer.append"


def test_a_language_the_wire_does_not_name_closes_4502_with_no_upgrade_and_a_refusal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = a_speech_service()
    with a_speech_instance(_reading_scenario(service)) as instance:
        heard = hear_and_record(instance, url=HEARING.replace("=de", "=fr"))

    assert heard.closed_with == HopClose.SERVICE_FAILED
    session = _the_session_line(capsys)
    assert (session["outcome"], session["reason"]) == ("refused", "unknown_language")
    assert "language" not in session
    assert not service.upgrades


def test_frames_sent_during_the_token_read_reach_the_service_in_order_on_open() -> None:
    service = a_speech_service()
    with a_speech_instance(_reading_scenario(service)) as instance:
        entered, release = _held_at_the_workload_grant(instance.hosts)
        with instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket:
            assert entered.wait(THREAD_WAIT_SECONDS)
            for frame in (b"first.", b"second", b"third."):
                socket.send_bytes(frame)
            release.set()
            wait_for_client_events(service, 4)

    assert appended_audio(service) == [b"first.", b"second", b"third."]


def test_a_logout_during_the_token_read_closes_1008_with_no_upgrade_and_no_audio() -> (
    None
):
    service = a_speech_service()
    with a_speech_instance(_reading_scenario(service)) as instance:
        entered, release = _held_at_the_workload_grant(instance.hosts)
        with instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket:
            socket.send_bytes(_THE_FIRST_FRAME)
            assert entered.wait(THREAD_WAIT_SECONDS)
            delete_the_sessions(instance.hosts)
            _release_the_recheck(instance)
            closed = _closed_with(socket)
            release.set()

    assert closed.code == _POLICY_VIOLATION
    assert not service.upgrades


def _ended_as(session: LogLine) -> tuple[object, object]:
    return session["outcome"], session.get("ending")


def test_a_sign_out_during_a_hearing_closes_the_browser_1000_and_the_service_socket(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = a_speech_service()
    with (
        a_speech_instance(_reading_scenario(service)) as instance,
        recording_logs() as logs,
        instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket,
    ):
        socket.send_bytes(_THE_FIRST_FRAME)
        the_session_of(service)
        delete_the_sessions(instance.hosts)
        _release_the_recheck(instance)
        closed = _closed_with(socket)
        wait_for(lambda: the_session_of(service).closed)
        socket.send_bytes(b"after the close.")
        sent_before_the_close = len(client_events(service))
        assert logs.wait_for(_SESSION_ENDED, THREAD_WAIT_SECONDS)

    assert closed.code == HopClose.NORMAL
    assert the_session_of(service).closed
    assert b"after the close." not in appended_audio(service)
    assert len(client_events(service)) == sent_before_the_close
    assert _ended_as(_the_session_line(capsys)) == ("ok", "app_ended")


@pytest.mark.parametrize("error", ["invalid_scope", "invalid_client"])
def test_a_refused_workload_grant_closes_4502_with_no_upgrade_and_logs_its_reason(
    error: str, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario = SpeechScenario(arrange=refusing_every_workload_grant(error))
    with a_speech_instance(scenario) as instance:
        heard = hear_and_record(instance)
    written = LoggedText(capsys).text

    assert heard.frames == []
    assert heard.closed_with == HopClose.SERVICE_FAILED
    assert not instance.service.upgrades
    shown = everything_shown(heard.logged)
    assert OidcRefusalReason.TOKEN_REQUEST_REFUSED.value in shown
    assert error not in shown
    assert error not in written
    assert OidcRefusalReason.TOKEN_REQUEST_REFUSED.value in written


@pytest.mark.parametrize(
    "arrange",
    [
        the_refresh_token_is_revoked,
        the_token_endpoint_goes_down,
        the_token_thread_fails,
    ],
    ids=["revoked", "issuer-down", "thread-raises"],
)
def test_any_refused_token_read_closes_4502_with_no_upgrade(
    arrange: Callable[[Hosts], None],
) -> None:
    with a_speech_instance(SpeechScenario(arrange=arrange)) as instance:
        heard = hear_and_record(instance)

    assert heard.frames == []
    assert heard.closed_with == HopClose.SERVICE_FAILED
    assert not instance.service.upgrades


@pytest.mark.parametrize(
    ("arrange", "upgrades", "endings"),
    [
        (the_session_ends_during_the_grant, 0, []),
        (the_session_ends_at_the_reopening, 1, [("ok", "app_ended")]),
    ],
    ids=["first-read", "reopening"],
)
def test_a_session_that_ends_as_the_hearing_reads_its_tokens_closes_1000(
    arrange: Callable[[Hosts], None],
    upgrades: int,
    endings: list[tuple[str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = a_speech_service(DRAINING, sending(a_completed("Wieder da.")))
    scenario = SpeechScenario(service=service, arrange=arrange)
    with a_speech_instance(scenario) as instance:
        heard = hear_and_record(instance)

    assert heard.closed_with == HopClose.NORMAL
    assert len(service.upgrades) == upgrades
    assert [_ended_as(line) for line in _session_lines(capsys)] == endings


def test_a_hearings_lines_share_one_trace(capsys: pytest.CaptureFixture[str]) -> None:
    service = a_speech_service(DRAINING, sending(a_completed("Wieder da.")))
    with a_speech_instance(SpeechScenario(service=service)) as instance:
        hear_and_record(instance)

    lines = json.loads(_hearing_lines(capsys))
    traces = {line.get("trace_id") for line in lines}
    assert len(lines) > 1
    assert len(traces) == 1
    assert None not in traces


def test_one_hearing_makes_one_refresh_grant_and_one_workload_grant() -> None:
    with a_speech_instance() as instance:
        before = len(grant_types(instance.hosts.issuer))
        hear_and_record(instance)
        grants = grant_types(instance.hosts.issuer)[before:]

    assert grants == ["refresh_token", "client_credentials"]
    assert workload_scopes(instance.hosts.issuer) == [A_SPEECH_SCOPE]


def test_a_hearing_the_service_drained_reopens_on_tokens_granted_again() -> None:
    service = a_speech_service(DRAINING, sending(a_completed("Wieder da.")))
    with a_speech_instance(SpeechScenario(service=service)) as instance:
        before = len(grant_types(instance.hosts.issuer))
        heard = hear_and_record(instance)
        grants = grant_types(instance.hosts.issuer)[before:]

    assert heard.closed_with == HopClose.NORMAL
    assert len(service.upgrades) > 1
    assert grants == ["refresh_token", "client_credentials"] * len(service.upgrades)


def test_a_second_hearing_the_service_finds_busy_closes_4429_on_the_second_only() -> (
    None
):
    service = a_speech_service(SessionAnswer(), busy_at_the_upgrade())
    with a_speech_instance(SpeechScenario(service=service)) as instance:
        second_browser = instance.hosts.browser_with_the_cookies_of(
            instance.talk, A_TALK_ADDRESS
        )
        with instance.talk.websocket_connect(HEARING, headers=ORIGIN) as one:
            one.send_bytes(_THE_FIRST_FRAME)
            wait_for_client_events(service, 2)
            with second_browser.websocket_connect(HEARING, headers=ORIGIN) as two:
                two.send_bytes(b"second")
                second = _closed_with(two)
            one.send_bytes(b"still hearing.")
            wait_for_client_events(service, 3)

    assert second.code == HopClose.BUSY
    assert appended_audio(service) == [_THE_FIRST_FRAME, b"still hearing."]


def test_a_text_frame_closes_4400_and_no_more_audio_reaches_the_service() -> None:
    service = a_speech_service()
    with (
        a_speech_instance(_reading_scenario(service)) as instance,
        instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket,
    ):
        socket.send_bytes(_THE_FIRST_FRAME)
        wait_for_client_events(service, 2)
        socket.send_text("not pcm")
        socket.send_bytes(b"after the text")
        closed = _closed_with(socket)
        wait_for(lambda: the_session_of(service).closed)

    assert closed.code == HopClose.TEXT_FRAME
    assert appended_audio(service) == [_THE_FIRST_FRAME]


def test_a_frame_over_the_hop_limit_closes_4413_and_one_at_the_limit_is_forwarded() -> (
    None
):
    service = a_speech_service()
    at_the_limit = b"\0" * HOP_FRAME_BYTES
    with (
        a_speech_instance(_reading_scenario(service)) as instance,
        instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket,
    ):
        socket.send_bytes(at_the_limit)
        wait_for_client_events(service, 2)
        socket.send_bytes(at_the_limit + b"\0")
        closed = _closed_with(socket)
        wait_for(lambda: the_session_of(service).closed)

    assert closed.code == HopClose.FRAME_TOO_LARGE
    assert appended_audio(service) == [at_the_limit]


def test_audio_held_past_the_limit_before_the_service_opens_closes_4507() -> None:
    scenario = SpeechScenario(peer=never_answers)
    with (
        a_speech_instance(scenario) as instance,
        instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket,
    ):
        for _ in range(_OVER_THE_HELD_LIMIT):
            socket.send_bytes(b"\0" * HOP_FRAME_BYTES)
        closed = _closed_with(socket)

    assert closed.code == HopClose.OVER_CAP


def test_a_hearing_reaching_its_deadline_closes_4504() -> None:
    service = a_speech_service(SessionAnswer())
    scenario = SpeechScenario(
        service=service, hearing_seconds=(_SHORT_SECONDS, THREAD_WAIT_SECONDS)
    )
    with a_speech_instance(scenario) as instance:
        heard = hear_and_record(instance)

    assert heard.closed_with == HopClose.PAST_DEADLINE


@pytest.mark.parametrize(
    "silence",
    [
        pytest.param(never_answers, id="no-upgrade-answer"),
        pytest.param(None, id="no-first-event"),
    ],
)
def test_a_service_that_does_not_open_within_the_opening_bound_closes_4502(
    silence: Served | None, capsys: pytest.CaptureFixture[str]
) -> None:
    service = a_speech_service(SessionAnswer(opens=False))
    scenario = SpeechScenario(
        service=service,
        peer=silence,
        hearing_seconds=(THREAD_WAIT_SECONDS, _SHORT_SECONDS),
    )
    with a_speech_instance(scenario) as instance:
        heard = hear_and_record(instance)

    assert heard.closed_with == HopClose.SERVICE_FAILED
    assert _the_session_line(capsys)["reason"] == "unreachable"


def test_a_browser_that_sends_nothing_opens_one_upgrade_and_one_session_update() -> (
    None
):
    service = a_speech_service()
    with (
        a_speech_instance(_reading_scenario(service)) as instance,
        instance.talk.websocket_connect(HEARING, headers=ORIGIN),
    ):
        wait_for_client_events(service, 1)

    (setup,) = client_events(service)
    assert setup["type"] == "session.update"
    assert len(service.upgrades) == 1


def test_a_browser_that_leaves_mid_hearing_closes_the_service_socket_quietly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = a_speech_service(SessionAnswer())
    with (
        a_speech_instance(SpeechScenario(service=service)) as instance,
        recording_logs() as logs,
        instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket,
    ):
        socket.send_bytes(_THE_FIRST_FRAME)
        the_session_of(service)
        # A browser's close reaches the server as a disconnect; leaving the
        # block alone would cancel the app's task, which no server does.
        socket.close()
        wait_for(lambda: the_session_of(service).closed)
        assert logs.wait_for(_SESSION_ENDED, THREAD_WAIT_SECONDS)

    assert _warnings(logs.records) == []
    assert not [record for record in logs.records if record.levelno >= logging.ERROR]
    assert _ended_as(_the_session_line(capsys)) == ("ok", "browser_left")


def test_a_browser_leaving_during_the_token_read_sends_no_audio_and_logs_no_error() -> (
    None
):
    service = a_speech_service()
    with a_speech_instance(_reading_scenario(service)) as instance:
        entered, release = _held_at_the_workload_grant(instance.hosts)
        with (
            recorded_logs() as logged,
            instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket,
        ):
            socket.send_bytes(_THE_FIRST_FRAME)
            assert entered.wait(THREAD_WAIT_SECONDS)
        release.set()
        (stored,) = stored_session_rows(instance.hosts)
        if service.upgrades:
            wait_for(lambda: the_session_of(service).closed)

    assert ROTATED in stored.values()
    assert appended_audio(service) == []
    assert not [record for record in logged if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("case", LEAK_HEARINGS)
def test_a_hearing_shows_no_marker_in_any_log_frame_close_or_stored_row(
    case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    leak = LEAK_HEARINGS[case]
    with a_speech_instance(leak.scenario()) as instance:
        heard = hear_and_record(instance)
        assert heard.closed_with == leak.close
        assert_nothing_shows(
            instance,
            heard.logged,
            frames=heard.frames,
            texts=[heard.reason, _hearing_lines(capsys)],
        )


def test_a_stalled_token_read_ended_by_logout_shows_no_marker(
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = SpeechScenario(arrange=refusing_every_workload_grant(PLANTED))
    with a_speech_instance(scenario) as instance:
        entered, release = _held_at_the_workload_grant(instance.hosts)
        with (
            recorded_logs() as logged,
            instance.talk.websocket_connect(HEARING, headers=ORIGIN) as socket,
        ):
            assert entered.wait(THREAD_WAIT_SECONDS)
            delete_the_sessions(instance.hosts)
            _release_the_recheck(instance)
            closed = _closed_with(socket)
            release.set()
        assert_nothing_shows(
            instance,
            list(logged),
            texts=[closed.reason, _hearing_lines(capsys)],
        )
