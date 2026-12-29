"""The loop route: a heard line wakes the model, which answers by sound frames."""

from __future__ import annotations

import json
from functools import partial
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final

import anyio
import pytest
from agents.agent_file import load_agent
from agents.backend.fake_gateway import Reply, completion, tool_call, tool_round
from logline.testing import captured
from speech_client import wire
from speech_client.relay import HopClose
from speech_client.testing import AudioAnswer, Close
from starlette.websockets import WebSocket, WebSocketDisconnect

from presentator.agent.backend import COPRESENTER_AGENT_FILE, SHOW_SLIDE
from presentator.api.copresenter import GENERIC_ANSWER_FAILURE, AnswerFailure
from presentator.api.health import Stopping
from presentator.contracts.models import Role
from tests.support.copresenter_hosts import (
    ACCESS,
    REFRESH,
    ROTATED,
    a_gateway_error,
    at_the_refresh,
    delete_the_sessions,
    the_refresh_token_is_revoked,
    the_session_ends_during_the_grant,
    the_token_endpoint_goes_down,
    the_token_thread_fails,
)
from tests.support.copresenter_support import TALK_ORIGIN, a_copresenter_talk_host
from tests.support.deck_text_support import A_DECK_TEXT, FakeDeckTexts
from tests.support.failing_hearing import HearingFaultError
from tests.support.speech_answers import AN_UNAVAILABLE_REFUSAL
from tests.support.speech_drive import (
    THREAD_WAIT_SECONDS,
    WORKLOAD,
    SpeechScenario,
    a_speech_instance,
    hear_and_record,
    talk_and_leave_during_the_first_read,
    wait_for,
)
from tests.support.talk_drive import (
    A_LINE,
    SENTENCES,
    TALK,
    TWO_SENTENCES,
    BrokenLimiter,
    HeldByAnotherPod,
    UnavailableLimiter,
    a_talk,
    closed_at_open,
    last_lines_of,
    lines_in,
    requests_of,
    system_text_of,
)
from tests.support.talk_support import A_DECK, B_DECK, A

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import Callable

    from logline.testing import LogStream

    from tests.support.talk_drive import Talking
    from tests.support.talk_support import Hosts

_POLICY_VIOLATION: Final = 1008
_NORMAL_CLOSURE: Final = 1000
_SERVICE_RESTART: Final = 1012
_INTERNAL_ERROR: Final = 1011
_API_LESS_GROUPS: Final = ["/apps/presentator"]
_A_TRACE: Final = "1" * 32
_A_TURN: Final = f"00-{_A_TRACE}-{'2' * 16}-01"
# The refresh grants a talk spends, counted from its socket's opening: the
# hearing's tokens, then the decision's groups, then each sentence's tokens.
_GROUPS_READ: Final = 2
_FIRST_SENTENCE_READ: Final = 3
_SECOND_SENTENCE_READ: Final = 4
_SIGN_IN_AGAIN: Final = {"reason": "sign-in-again"}
_SESSION_ENDED: Final = {"reason": "session-ended"}
_OUTAGE: Final[dict[str, str]] = {}
# The `outcome` and `reason` of the `answer.ended` line of each of these.
_LOGGED_SIGN_IN_AGAIN: Final = ("refused", "sign_in_again")
_LOGGED_SESSION_ENDED: Final = ("refused", "session_ended")
_LOGGED_GROUPS_OUTAGE: Final = ("failed", AnswerFailure.UNAVAILABLE)
_LOGGED_SPEECH_OUTAGE: Final = ("failed", AnswerFailure.UNSPOKEN)
_outcome_and_reason: Final = itemgetter("outcome", "reason")


def test_a_heard_final_wakes_one_decision_and_each_sentence_waits_for_the_last() -> (
    None
):
    with a_talk() as talk:
        talk.say(A_LINE)
        heard, first = talk.until("audio")

        assert heard["kind"] == "heard"
        assert (heard["text"], heard["final"], heard["language"]) == (
            A_LINE,
            True,
            "de",
        )
        talk.played(first["id"])
        second = talk.next_sound()
        talk.played(second["id"])
        (request,) = requests_of(talk)
        assert lines_in(request)[-1]["text"] == A_LINE
        assert first["text"] == SENTENCES[0]
        assert second["text"] == SENTENCES[1]


def test_a_silent_reply_sends_no_sound_and_the_next_line_still_wakes_a_decision() -> (
    None
):
    with a_talk(completion("[silent]"), completion(TWO_SENTENCES)) as talk:
        talk.say(A_LINE)
        talk.say("Noch eine Zeile.")

        frames = talk.until("audio")

        assert [frame["kind"] for frame in frames] == ["heard", "heard", "audio"]


def test_the_model_gets_only_the_opened_decks_words_and_one_tool() -> None:
    with a_talk() as talk:
        talk.say(A_LINE)
        talk.next_sound()
        (request,) = requests_of(talk)

        loops = load_agent(COPRESENTER_AGENT_FILE, [SHOW_SLIDE.declaration])
        assert system_text_of(request).startswith(loops.prompt)
        assert A_DECK_TEXT.title in system_text_of(request)
        assert [tool["function"]["name"] for tool in request["tools"]] == ["show_slide"]


@pytest.mark.parametrize("deck", ["no-such-deck", B_DECK])
def test_a_deck_the_person_does_not_own_closes_1008_and_asks_nothing(deck: str) -> None:
    code, requests = closed_at_open(f"{TALK}?deck={deck}&language=de")

    assert (code, requests) == (_POLICY_VIOLATION, 0)


@pytest.mark.parametrize(
    "query",
    [
        pytest.param(f"deck={A_DECK}&language=de&other=1", id="a key of no one's"),
        pytest.param(f"deck={A_DECK}&deck={A_DECK}", id="a key twice"),
        pytest.param("language=de&language=en", id="the language twice"),
        pytest.param(f"deck={A_DECK}", id="the language missing"),
        pytest.param("language=de", id="the deck missing"),
        pytest.param("", id="neither"),
    ],
)
def test_a_query_without_the_deck_and_the_language_once_each_closes_1008(
    query: str,
) -> None:
    code, _requests = closed_at_open(f"{TALK}?{query}")

    assert code == _POLICY_VIOLATION


def _outside_the_api_group(hosts: Hosts) -> None:
    hosts.issuer.subject_claims[A.id]["groups"] = _API_LESS_GROUPS


def test_a_person_outside_the_api_group_gets_not_enabled_and_no_gateway_request() -> (
    None
):
    with a_talk(arrange=_outside_the_api_group) as talk:
        talk.say(A_LINE)

        (error,) = talk.until("error")[-1:]

        assert error["reason"] == "not-enabled"
        assert requests_of(talk) == []


def test_a_person_leaving_the_api_group_mid_talk_is_refused_at_the_next_decision() -> (
    None
):
    with a_talk() as talk:
        talk.say(A_LINE)
        talk.play_through()
        talk.play_through()
        talk.instance.hosts.issuer.subject_claims[A.id]["groups"] = _API_LESS_GROUPS
        talk.say("Noch eine Zeile.")

        error = talk.until("error")[-1]

        assert error["reason"] == "not-enabled"
        assert len(requests_of(talk)) == 1


def test_an_admin_demoted_mid_talk_is_still_answered() -> None:
    with a_talk() as talk:
        talk.instance.hosts.stores.users.set_role(A.id, Role.USER.value)
        talk.say(A_LINE)

        assert talk.next_sound()["ai_generated"] is True


def test_the_model_sees_the_lines_fixed_label_and_not_the_name_or_the_subject() -> None:
    with a_talk() as talk:
        talk.say(A_LINE)
        talk.next_sound()
        (request,) = requests_of(talk)

        asked = json.dumps(request, ensure_ascii=False)

        assert A.username not in asked
        assert A.id not in asked


_REFUSALS: Final = {
    "busy-with-a-wait": ((Reply(429, {"retry-after": "7"}),), None, None),
    "busy-without-a-wait": ((Reply(429),), None, None),
    "budget-spent": (
        (Reply(422, body=a_gateway_error("budget_exceeded")),),
        None,
        None,
    ),
    "gateway-fails": ((Reply(500),), None, None),
    "lease-held-elsewhere": ((), HeldByAnotherPod, None),
    "lease-store-down": ((), UnavailableLimiter, None),
    "not-enabled": ((), None, _outside_the_api_group),
}
_REASONS: Final = {
    "busy-with-a-wait": {"reason": "busy", "retry_after_s": 7},
    "busy-without-a-wait": {"reason": "busy"},
    "budget-spent": {"reason": "budget-spent"},
    "gateway-fails": {},
    "lease-held-elsewhere": {"reason": "busy", "retry_after_s": 1},
    "lease-store-down": {},
    "not-enabled": {"reason": "not-enabled"},
}


@pytest.mark.parametrize("case", _REFUSALS)
def test_a_stopped_decision_sends_one_error_frame_with_its_reason(case: str) -> None:
    replies, limiter, arrange = _REFUSALS[case]
    options: dict[str, Any] = {}
    if limiter is not None:
        options["limiter"] = limiter
    if arrange is not None:
        options["arrange"] = arrange
    with a_talk(*replies, **options) as talk:
        talk.say(A_LINE)

        error = talk.until("error")[-1]

        assert error == {
            "kind": "error",
            "message": GENERIC_ANSWER_FAILURE,
            **_REASONS[case],
        }


def test_a_line_heard_in_english_is_spoken_in_english() -> None:
    with a_talk() as talk:
        talk.say("Hello everyone.", language=wire.Language.EN)
        talk.next_sound()

        (spoken, *_) = talk.instance.service.speech_requests

        assert spoken.request.language == wire.Language.EN


def test_a_session_that_ends_while_a_sound_plays_stops_it_and_closes_in_order() -> None:
    with captured("test") as logged, a_talk() as talk:
        talk.say(A_LINE, traceparent=_A_TURN)
        sound = talk.next_sound()
        delete_the_sessions(talk.instance.hosts)
        talk.instance.deadline.release_first()

        after = talk.until("error")
        closed_with = talk.until_closed()

    assert after[0] == {"kind": "stop", "id": sound["id"]}
    assert after[-1] == {
        "kind": "error",
        "message": GENERIC_ANSWER_FAILURE,
        "reason": "session-ended",
    }
    assert closed_with == _NORMAL_CLOSURE
    assert talk.instance.limiter.freed == [talk.session_id]
    (answer,) = logged.events("answer.ended")
    assert (answer["outcome"], answer["reason"], answer["trace_id"]) == (
        "refused",
        "session_ended",
        _A_TRACE,
    )


def test_a_loop_that_raises_ends_the_hearing_and_closes_the_socket_1011() -> None:
    with captured("test") as logged, a_talk(limiter=BrokenLimiter) as talk:
        talk.say(A_LINE, traceparent=_A_TURN)

        closed_with = talk.until_closed()

    (answer,) = logged.events("answer.ended")
    (failure,) = logged.events("hearing.failed")
    assert closed_with == _INTERNAL_ERROR
    assert (answer["outcome"], answer["reason"], answer["error_type"]) == (
        "failed",
        "unexpected",
        "ExceptionGroup",
    )
    assert failure["error_type"] == "ExceptionGroup"


@pytest.mark.parametrize(
    "texts",
    [
        pytest.param(FakeDeckTexts(unreadable=True), id="unreadable-mirror"),
        pytest.param(FakeDeckTexts(text=None), id="no-slides"),
    ],
)
def test_a_deck_without_readable_words_closes_1011_and_asks_nothing(
    texts: FakeDeckTexts,
) -> None:
    code, requests = closed_at_open(f"{TALK}?deck={A_DECK}&language=de", texts=texts)

    assert (code, requests) == (_INTERNAL_ERROR, 0)


def test_a_talk_whose_hearing_ends_with_nothing_heard_closes_in_order() -> None:
    with a_talk() as talk:
        talk.session.play(Close())

        closed_with = talk.until_closed()

    assert closed_with == _NORMAL_CLOSURE
    assert requests_of(talk) == []


def _error(reason: dict[str, str]) -> dict[str, object]:
    return {"kind": "error", "message": GENERIC_ANSWER_FAILURE, **reason}


def _frames_until_the_hearing_ends(talk: Talking) -> list[dict[str, object]]:
    """End the hearing and take every frame still to come."""
    talk.session.play(Close())
    frames, _code = talk.frames_until_closed()
    return frames


def _errors_in(frames: list[dict[str, object]]) -> list[dict[str, object]]:
    return [frame for frame in frames if frame["kind"] == "error"]


def _assert_no_token_and_no_line_in(logged: LogStream, *later_lines: str) -> None:
    text = logged.text()
    for secret in (ACCESS, REFRESH, ROTATED, WORKLOAD, A_LINE, *later_lines):
        assert secret not in text


@pytest.mark.parametrize(
    ("arrange", "reason", "logged_as", "detail"),
    [
        pytest.param(
            delete_the_sessions,
            _SESSION_ENDED,
            _LOGGED_SESSION_ENDED,
            "session_ended",
            id="session-gone",
        ),
        pytest.param(
            the_token_thread_fails,
            _OUTAGE,
            _LOGGED_GROUPS_OUTAGE,
            "person_access",
            id="store-fails",
        ),
        pytest.param(
            the_refresh_token_is_revoked,
            _SIGN_IN_AGAIN,
            _LOGGED_SIGN_IN_AGAIN,
            "sign_in_again",
            id="refresh-refused",
        ),
        pytest.param(
            the_token_endpoint_goes_down,
            _OUTAGE,
            _LOGGED_GROUPS_OUTAGE,
            "person_access",
            id="issuer-down",
        ),
    ],
)
def test_a_person_whose_groups_cannot_be_read_mid_talk_is_stopped_before_the_gateway(
    arrange: Callable[[Hosts], None],
    reason: dict[str, str],
    logged_as: tuple[str, str],
    detail: str,
) -> None:
    waking_line = "Noch eine Zeile."
    with captured("test") as logged, a_talk() as talk:
        talk.say(A_LINE)
        talk.play_through()
        talk.play_through()
        arrange(talk.instance.hosts)
        talk.say(waking_line)

        error = talk.until("error")[-1]

        assert error == _error(reason)
        assert _errors_in(_frames_until_the_hearing_ends(talk)) == []
        assert len(requests_of(talk)) == 1

    _spoken, stopped = logged.events("answer.ended")
    (stop,) = logged.events("gateway_turn.stopped")
    assert _outcome_and_reason(stopped) == logged_as
    assert stop["detail"] == detail
    _assert_no_token_and_no_line_in(logged, waking_line)


@pytest.mark.parametrize(
    ("act", "reason", "logged_as"),
    [
        pytest.param(
            the_refresh_token_is_revoked,
            _SIGN_IN_AGAIN,
            _LOGGED_SIGN_IN_AGAIN,
            id="refresh-refused",
        ),
        pytest.param(
            delete_the_sessions,
            _SESSION_ENDED,
            _LOGGED_SESSION_ENDED,
            id="session-gone",
        ),
        pytest.param(
            the_token_thread_fails, _OUTAGE, _LOGGED_SPEECH_OUTAGE, id="store-fails"
        ),
        pytest.param(
            the_token_endpoint_goes_down,
            _OUTAGE,
            _LOGGED_SPEECH_OUTAGE,
            id="issuer-down",
        ),
    ],
)
@pytest.mark.parametrize(
    "heard",
    [
        pytest.param(0, id="first-sentence"),
        pytest.param(1, id="second-sentence"),
    ],
)
def test_a_sentences_tokens_that_cannot_be_read_end_the_answer_with_one_error_frame(
    heard: int,
    act: Callable[[Hosts], None],
    reason: dict[str, str],
    logged_as: tuple[str, str],
) -> None:
    read = (_FIRST_SENTENCE_READ, _SECOND_SENTENCE_READ)[heard]
    arrange = partial(at_the_refresh, number=read, act=act)
    with captured("test") as logged, a_talk(arrange=arrange) as talk:
        talk.say(A_LINE)
        for _ in range(heard):
            talk.play_through()
        talk.until_freed()

        frames = _frames_until_the_hearing_ends(talk)

        assert _errors_in(frames) == [_error(reason)]
        assert "audio" not in [frame["kind"] for frame in frames]

    (answer,) = logged.events("answer.ended")
    assert _outcome_and_reason(answer) == logged_as
    _assert_no_token_and_no_line_in(logged)


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(_GROUPS_READ, id="at-the-groups"),
        pytest.param(_FIRST_SENTENCE_READ, id="at-a-sentences-tokens"),
    ],
)
def test_a_session_gone_at_a_read_says_only_that_it_ended_and_closes_in_order(
    read: int,
) -> None:
    arrange = partial(at_the_refresh, number=read, act=delete_the_sessions)
    with a_talk(arrange=arrange) as talk:
        talk.say(A_LINE)
        talk.until_freed()
        talk.instance.deadline.release_check()

        frames, closed_with = talk.frames_until_closed()

    errors = _errors_in(frames)
    assert errors == [_error(_SESSION_ENDED)] * len(errors)
    assert errors
    assert closed_with == _NORMAL_CLOSURE


def test_a_refresh_refused_on_a_talk_over_drops_the_answer_with_one_error_frame() -> (
    None
):
    with a_talk() as talk:
        talk.say(A_LINE)
        first = talk.next_sound()
        # The sentence rendered ahead holds its tokens before the refresh is refused.
        wait_for(lambda: len(talk.instance.service.speech_requests) == len(SENTENCES))
        the_refresh_token_is_revoked(talk.instance.hosts)
        talk.talks_over()
        talk.until("pause")
        talk.says_over("Halt mal.")
        talk.paused(first["id"], 0)

        frames = talk.until("stop")

        assert _errors_in(frames) == [_error(_SIGN_IN_AGAIN)]
        assert _errors_in(_frames_until_the_hearing_ends(talk)) == []
        assert len(requests_of(talk)) == 1


def test_a_turn_that_failed_after_a_sentence_sends_no_second_frame_for_its_sound() -> (
    None
):
    moving = tool_round(
        tool_call("call-1", "show_slide", {"number": 3}), content=SENTENCES[0]
    )
    with a_talk(moving, Reply(429, {"retry-after": "7"})) as talk:
        talk.say(A_LINE)
        # The sound and the failed second round come in either order.
        frames = [talk.frame()]
        while not {"audio", "error"} <= {frame["kind"] for frame in frames}:
            frames.append(talk.frame())
        (sound,) = [frame for frame in frames if frame["kind"] == "audio"]
        talk.played(sound["id"], "refused")
        talk.until_freed()

        errors = _errors_in(frames + _frames_until_the_hearing_ends(talk))

    assert errors == [_error({"reason": "busy"}) | {"retry_after_s": 7}]


def test_a_speech_outage_ends_the_answer_and_the_next_line_still_wakes_a_decision() -> (
    None
):
    with a_talk() as talk:
        talk.instance.service.answer_speech(AN_UNAVAILABLE_REFUSAL, AudioAnswer())
        talk.say(A_LINE)
        talk.say("Noch eine Zeile.")

        frames = talk.until("audio")

    assert _errors_in(frames) == [_error(_OUTAGE)]
    assert [frame["kind"] for frame in frames if frame["kind"] != "error"] == [
        "heard",
        "heard",
        "audio",
    ]
    assert last_lines_of(talk) == [A_LINE, "Noch eine Zeile."]


def test_a_stopping_pod_closes_a_talk_with_1012_at_open() -> None:
    stopping = Stopping()
    lobby, private, _clock = a_copresenter_talk_host(stopping=stopping)
    lobby.sign_in(role=Role.ADMIN)
    stopping.begin()

    with (
        lobby.client.websocket_connect(
            f"{TALK}?deck={A_DECK}&language=de", headers={"origin": TALK_ORIGIN}
        ) as socket,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        socket.receive_text()

    assert closed.value.code == _SERVICE_RESTART
    assert private.speech.hearing_opens == 0


def _read_at_the_opening(
    act: Callable[[Hosts], None],
) -> tuple[list[dict[str, object]], int]:
    """What a talk gets whose first token read comes after `act`."""
    scenario = SpeechScenario(arrange=act)
    with a_speech_instance(scenario) as instance:
        url = f"{TALK}?deck={A_DECK}&language=de"
        heard = hear_and_record(instance, url=url, audio=())
    return heard.frames, heard.closed_with


def _read_at_a_reopening(
    act: Callable[[Hosts], None],
) -> tuple[list[dict[str, object]], int]:
    """What an open talk gets whose drained hearing reads tokens again after `act`."""
    with a_talk() as talk:
        act(talk.instance.hosts)
        talk.session.play(Close(wire.DRAIN_CLOSE_CODE))
        return talk.frames_until_closed()


_AT_EACH_READ: Final = pytest.mark.parametrize(
    "read",
    [
        pytest.param(_read_at_the_opening, id="first-read"),
        pytest.param(_read_at_a_reopening, id="reopening"),
    ],
)


@_AT_EACH_READ
@pytest.mark.parametrize(
    ("act", "sent", "closed_with"),
    [
        pytest.param(
            the_refresh_token_is_revoked,
            [_error(_SIGN_IN_AGAIN)],
            HopClose.SERVICE_FAILED,
            id="refresh-refused",
        ),
        pytest.param(
            the_token_endpoint_goes_down,
            [],
            HopClose.SERVICE_FAILED,
            id="issuer-down",
        ),
        pytest.param(
            the_token_thread_fails,
            [],
            HopClose.SERVICE_FAILED,
            id="store-fails",
        ),
        pytest.param(
            the_session_ends_during_the_grant,
            [],
            _NORMAL_CLOSURE,
            id="session-gone",
        ),
    ],
)
def test_a_talk_whose_hearing_tokens_cannot_be_read_names_only_a_refused_sign_in(
    read: Callable[..., tuple[list[dict[str, object]], int]],
    act: Callable[[Hosts], None],
    sent: list[dict[str, object]],
    closed_with: int,
) -> None:
    assert read(act) == (sent, closed_with)


@pytest.mark.parametrize(
    ("read", "opening_lines"),
    [
        pytest.param(_read_at_the_opening, 0, id="first-read"),
        # The first opening's line, then the refused one's, written before the close.
        pytest.param(_read_at_a_reopening, 2, id="reopening"),
    ],
)
def test_a_slow_browser_gets_one_sign_in_again_before_the_close(
    read: Callable[..., tuple[list[dict[str, object]], int]],
    opening_lines: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The browser takes the frame only once the talk can do nothing without it."""
    send_json = WebSocket.send_json

    with captured("test") as logged:

        async def late(socket: WebSocket, data: object) -> None:
            # A gate that never opens drops the frame: raising here would end the
            # talk's sender and hang the close instead of failing the test.
            with anyio.move_on_after(THREAD_WAIT_SECONDS):
                await logged.await_for("hearing_opening.ended", count=opening_lines)
                await anyio.wait_all_tasks_blocked()
                await send_json(socket, data)

        monkeypatch.setattr(WebSocket, "send_json", late)
        got = read(the_refresh_token_is_revoked)

    assert got == ([_error(_SIGN_IN_AGAIN)], HopClose.SERVICE_FAILED)


def test_a_browser_that_leaves_during_a_refused_first_read_is_no_failed_hearing() -> (
    None
):
    scenario = SpeechScenario(arrange=the_refresh_token_is_revoked)

    with captured("test") as logged, a_speech_instance(scenario) as instance:
        anyio.run(partial(talk_and_leave_during_the_first_read, instance, deck=A_DECK))

    assert logged.events("hearing.failed") == []


def test_a_sign_in_refused_at_a_reopening_frees_the_running_answers_lease() -> None:
    with a_talk() as talk:
        talk.say(A_LINE)
        talk.next_sound()
        # Both sentences hold their tokens before the refresh is refused.
        wait_for(lambda: len(talk.instance.service.speech_requests) == len(SENTENCES))
        the_refresh_token_is_revoked(talk.instance.hosts)
        talk.session.play(Close(wire.DRAIN_CLOSE_CODE))

        frames, closed_with = talk.frames_until_closed()
        talk.until_freed()

    assert _errors_in(frames) == [_error(_SIGN_IN_AGAIN)]
    assert closed_with == HopClose.SERVICE_FAILED


def test_a_decision_writes_one_answer_line_in_the_trace_of_the_line_that_woke_it() -> (
    None
):
    with captured("test") as logged, a_talk() as talk:
        talk.say(A_LINE, traceparent=_A_TURN)
        talk.play_through()
        talk.play_through()
        talk.until_freed()

    (answer,) = logged.events("answer.ended")
    (run,) = logged.events("gateway_run.ended")
    assert (answer["outcome"], answer["trace_id"]) == ("ok", _A_TRACE)
    assert isinstance(answer["first_output_ms"], float | int)
    assert (run["trace_id"], run["outcome"]) == (_A_TRACE, "ok")
    assert logged.events("gateway_turn.stopped") == []


def test_a_refused_decision_names_the_reason_in_its_line_and_reaches_no_gateway() -> (
    None
):
    with (
        captured("test") as logged,
        a_talk(limiter=HeldByAnotherPod) as talk,
    ):
        talk.say(A_LINE, traceparent=_A_TURN)
        talk.until("error")
        # The next decision wakes only after the refused one has ended.
        talk.say("Noch eine Zeile.")
        talk.until("error")

    (answer,) = [
        line for line in logged.events("answer.ended") if line["trace_id"] == _A_TRACE
    ]
    assert (answer["outcome"], answer["reason"]) == ("refused", "busy")
    assert logged.events("gateway_turn.stopped") == []


def test_a_gateway_stop_writes_one_stop_line_and_ends_the_decision_unavailable() -> (
    None
):
    with captured("test") as logged, a_talk(Reply(500)) as talk:
        talk.say(A_LINE, traceparent=_A_TURN)
        talk.until("error")
        talk.leave()

    (answer,) = logged.events("answer.ended")
    assert logged.events("gateway_turn.stopped")
    assert (answer["outcome"], answer["reason"], answer["trace_id"]) == (
        "failed",
        "unavailable",
        _A_TRACE,
    )


def test_a_decision_cut_by_the_browser_leaving_ends_cancelled_in_its_trace() -> None:
    with captured("test") as logged, a_talk() as talk:
        talk.say(A_LINE, traceparent=_A_TURN)
        talk.next_sound()
        talk.leave()

    (answer,) = logged.events("answer.ended")
    assert (answer["outcome"], answer["trace_id"]) == ("cancelled", _A_TRACE)


def _a_talk_whose_hearing_fails() -> None:
    with a_talk(hearing_fails_on_line=2) as talk:
        talk.say(A_LINE, traceparent=_A_TURN)
        talk.next_sound()
        talk.say(A_LINE)
        # The route raises the hearing's fault: the socket ends with no close frame.
        with pytest.raises(anyio.EndOfStream):
            talk.until_closed()


def test_a_decision_cut_by_a_hearing_that_fails_ends_cancelled_in_its_trace() -> None:
    with captured("test") as logged, pytest.raises(HearingFaultError):
        _a_talk_whose_hearing_fails()

    (answer,) = logged.events("answer.ended")
    assert (answer["outcome"], answer["trace_id"]) == ("cancelled", _A_TRACE)


def test_a_line_that_repeats_the_answer_wakes_nothing_and_is_logged_without_text() -> (
    None
):
    with captured("test") as logged, a_talk() as talk:
        talk.say(A_LINE)
        talk.play_through()
        talk.play_through()
        talk.say(SENTENCES[0])
        talk.say("Noch eine Zeile.")
        talk.next_sound()

    hearing = logged.events("websocket.ended")[0]["trace_id"]
    (dropped,) = logged.events("echo.dropped")
    (ended,) = logged.events("hearing_session.ended")
    assert last_lines_of(talk) == [A_LINE, "Noch eine Zeile."]
    assert SENTENCES[0] not in json.dumps(dropped)
    assert dropped["trace_id"] == hearing == ended["trace_id"]
    assert hearing not in [line["trace_id"] for line in logged.events("answer.ended")]
