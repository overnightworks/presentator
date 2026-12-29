"""A talk over the answer holds it: the sound stops, and a decision or none ends it."""

from __future__ import annotations

import asyncio
import json
import threading
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

import pytest
from agents.backend.fake_gateway import Reply, completion, tool_call, tool_round
from logline.testing import LogStream, captured
from speech_client import wire
from speech_client.testing import AudioAnswer, Close, Say, Sentence, wait_until
from speech_client.wav_head import wav_header
from speech_client.wire import SentenceMarks, Word

from presentator.api.copresenter_talk_sounds import PAUSE_REPORT_BOUND_SECONDS
from tests.support.copresenter_hosts import a_gateway_error, delete_the_sessions
from tests.support.speech_answers import a_completed, a_delta, a_lasting, a_started
from tests.support.talk_drive import (
    A_LINE,
    SENTENCES,
    THE_TALK_OVER,
    a_talk,
    lines_in,
    requests_of,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import httpx2
    from agents.backend.fake_gateway import FakeGateway
    from speech_client import realtime_wire

    from tests.support.talk_drive import Talking

pytestmark = pytest.mark.integration


_NORMAL_CLOSURE: Final = 1000
_SERVICE_RESTART: Final = 1012
_INTERNAL_ERROR: Final = 1011
_A_TRACE: Final = "1" * 32
_A_TURN: Final = f"00-{_A_TRACE}-{'2' * 16}-01"
_WORDS_OVER: Final = "Halt mal."
# The answer's turn and the one hold decision's.
_ANSWER_AND_ITS_HOLD: Final = 2
# The first hold decision is thrown away and decided again.
_ANSWER_AND_TWO_HOLD_DECISIONS: Final = 3
# The answer's turn, the hold turn's slide move and the choice that follows it.
_UP_TO_THE_CHOICE_AFTER_THE_MOVE: Final = 3
_RELEASE_WITHIN_S: Final = 5.0
# The talk's own admission and the refused ask's.
_THE_TALK_AND_AN_ASK: Final = 2
_RATE: Final = 1_000
_SENTENCE_SECONDS: Final = 3.0
_STOPS_MS: Final = [1500, 2500]
_PLAYS_OUT_FROM_MS: Final = 1500
# The latest a held sentence stops: what plays out from there on, which is
# longer than the widest gap between two stops.
_LATEST_STOP_S: Final = _SENTENCE_SECONDS - _PLAYS_OUT_FROM_MS / 1000


def _marked_sound(*words: tuple[str, int, float]) -> AudioAnswer:
    """A sound of three seconds whose words start where the sentence says."""
    marks = SentenceMarks(
        words=tuple(
            Word(
                text=text,
                start_char=first,
                end_char=first + len(text),
                start=end - 0.4,
                end=end,
            )
            for text, first, end in words
        )
    )
    samples = b"\x01\x00" * round(_SENTENCE_SECONDS * _RATE)
    return AudioAnswer(Sentence((wav_header(_RATE), samples), marks))


_MARKED: Final = (
    _marked_sound(("Erster", 0, 1.5), ("Satz", 7, 2.5)),
    _marked_sound(("Zweiter", 0, 1.5), ("Satz", 8, 2.5)),
)


def _speaks_with_marks(talk: Talking) -> None:
    talk.instance.service.answer_speech(*_MARKED)


def _the_answer_starts(talk: Talking) -> dict[str, object]:
    """The person asks and the first sentence's sound goes down."""
    talk.say(A_LINE, traceparent=_A_TURN)
    return talk.next_sound()


def _held_by(talk: Talking) -> dict[str, object]:
    """A voice lasts over the sound: the pause that goes down."""
    talk.talks_over()
    return talk.until("pause")[-1]


def _words_heard(talk: Talking, text: str = _WORDS_OVER) -> None:
    """The talk-over says `text` and ends, and the talk has heard it."""
    talk.says_over(text)
    while not talk.until("heard")[-1]["final"]:
        pass


def _the_held_line(request: dict[str, Any]) -> dict[str, Any]:
    (held,) = [line["held"] for line in lines_in(request) if "held" in line]
    return held


def _frames_of(talk: Talking) -> Generator[dict[str, object]]:
    """The frames down that move the answer, as they come."""
    while True:
        frame = talk.frame()
        if frame["kind"] != "heard":
            yield frame


def _play_out_the_answer(talk: Talking, held: object, frames: list[str]) -> list[str]:
    """Take `frames` many moves, playing each sound to its end; what came.

    A resume plays the held sound `held` to its end.
    """
    came: list[str] = []
    moves = _frames_of(talk)
    for _ in frames:
        frame = next(moves)
        came.append(
            f"audio {frame['text']}" if frame["kind"] == "audio" else str(frame["kind"])
        )
        match frame["kind"]:
            case "resume":
                talk.played(held)
            case "audio":
                talk.played(frame["id"])
            case _:
                pass
    return came


def _nothing_more(talk: Talking) -> list[str]:
    """Close the hearing and take what still comes down, once the talk ended."""
    talk.session.play(Close())
    frames, code = talk.frames_until_closed()
    assert code == _NORMAL_CLOSURE
    return [str(frame["kind"]) for frame in frames if frame["kind"] != "heard"]


def _holds(logged: LogStream) -> list[tuple[object, object]]:
    return [(line["ending"], line["trace_id"]) for line in logged.events("hold.ended")]


@pytest.mark.parametrize(
    "heard", ["", "Mhm."], ids=["without a word", "with a short word"]
)
def test_a_voice_too_short_to_last_holds_nothing_and_arrives_as_a_line(
    heard: str,
) -> None:
    with captured("test") as logged, a_talk() as talk:
        first = _the_answer_starts(talk)
        talk.session.play(
            Say(a_started(THE_TALK_OVER), a_completed(heard, THE_TALK_OVER))
        )
        talk.say("Noch eine Zeile.")
        talk.played(first["id"])
        kinds = [frame["kind"] for frame in talk.until("audio")]

    assert "pause" not in kinds
    assert _holds(logged) == []


@pytest.mark.parametrize(
    ("at_ms", "held"),
    [
        pytest.param(
            1500,
            {"heard": "part", "said": "Erster", "rest": " Satz."},
            id="at a word end",
        ),
        pytest.param(0, {"heard": "none", "rest": SENTENCES[0]}, id="not started"),
        pytest.param(
            2900,
            {"heard": "part", "said": "Erster Satz", "rest": "."},
            id="after the last word",
        ),
    ],
)
def test_a_lasting_voice_holds_the_sound_and_the_model_is_told_how_far_it_was_heard(
    at_ms: int, held: dict[str, str]
) -> None:
    with a_talk(completion(" ".join(SENTENCES)), completion("[silent]")) as talk:
        _speaks_with_marks(talk)
        first = _the_answer_starts(talk)

        pause = _held_by(talk)
        _words_heard(talk)
        talk.paused(first["id"], at_ms)
        stop = next(_frames_of(talk))

        assert pause == {
            "kind": "pause",
            "id": first["id"],
            "stops_ms": _STOPS_MS,
            "plays_out_from_ms": _PLAYS_OUT_FROM_MS,
        }
        assert stop == {"kind": "stop", "id": first["id"]}
        told = _the_held_line(requests_of(talk)[1])
        assert told == {**held, "unsaid": [SENTENCES[1]]}


def test_a_sentence_without_word_marks_is_held_without_saying_how_far() -> None:
    with a_talk(completion(SENTENCES[0]), completion("[silent]")) as talk:
        first = _the_answer_starts(talk)

        pause = _held_by(talk)
        _words_heard(talk)
        talk.paused(first["id"], 1)
        talk.until("stop")

        assert pause["stops_ms"] == []
        told = _the_held_line(requests_of(talk)[1])
        assert (told["heard"], told["sentence"]) == ("unknown", SENTENCES[0])


def test_a_sound_that_ends_instead_of_pausing_holds_the_answer_between_sentences() -> (
    None
):
    with a_talk(completion(" ".join(SENTENCES)), completion("[silent]")) as talk:
        first = _the_answer_starts(talk)

        _held_by(talk)
        _words_heard(talk)
        talk.played(first["id"])
        talk.until_freed()

        told = _the_held_line(requests_of(talk)[1])
        assert told == {"unsaid": [SENTENCES[1]]}


def test_a_browser_that_never_reports_its_place_is_waited_for_and_no_longer() -> None:
    with a_talk(completion(" ".join(SENTENCES)), completion("[silent]")) as talk:
        _speaks_with_marks(talk)
        first = _the_answer_starts(talk)

        _held_by(talk)
        _words_heard(talk)
        talk.instance.deadline.release(_LATEST_STOP_S + PAUSE_REPORT_BOUND_SECONDS)
        stop = next(_frames_of(talk))

        assert stop == {"kind": "stop", "id": first["id"]}
        assert _the_held_line(requests_of(talk)[1])["heard"] == "unknown"


@pytest.mark.parametrize(
    "slide_shown", [False, True], ids=["quiet", "a slide shown meanwhile"]
)
@pytest.mark.parametrize(
    ("at_ms", "from_start"),
    [
        pytest.param(1500, False, id="after a word"),
        pytest.param(0, True, id="before it started"),
    ],
)
def test_a_talk_over_without_a_word_goes_on_by_itself_without_a_decision(
    at_ms: int, *, from_start: bool, slide_shown: bool
) -> None:
    with captured("test") as logged, a_talk() as talk:
        _speaks_with_marks(talk)
        first = _the_answer_starts(talk)

        _held_by(talk)
        refused_meanwhile = talk.ask()
        if slide_shown:
            talk.shown(4)
            talk.microphone()
        talk.paused(first["id"], at_ms)
        talk.says_over("")
        resume = next(_frames_of(talk))
        talk.played(first["id"])
        came = _play_out_the_answer(talk, first["id"], ["audio"])
        talk.until_freed()

        assert resume == {
            "kind": "resume",
            "id": first["id"],
            "from_start": from_start,
        }
        assert came == [f"audio {SENTENCES[1]}"]
        assert len(requests_of(talk)) == 1
        assert len(talk.instance.limiter.session_ids) == _THE_TALK_AND_AN_ASK
        assert refused_meanwhile == HTTPStatus.TOO_MANY_REQUESTS
    assert _holds(logged) == [("went_on", _A_TRACE)]
    # The refused ask writes its own line under its own trace.
    (answer,) = [
        line for line in logged.events("answer.ended") if line["trace_id"] == _A_TRACE
    ]
    assert answer["outcome"] == "ok"
    (hold,) = logged.events("hold.ended")
    assert isinstance(hold["duration_ms"], int | float)


_OK: Final = ("ok", None)
_HOLD_DECISIONS: Final[
    dict[str, tuple[Reply, str, tuple[str, str | None], list[str]]]
] = {
    "continue": (completion("[continue]"), "continued", _OK, ["resume", "second"]),
    "continue and words": (
        completion("[continue] Gern."),
        "said_then_continued",
        _OK,
        ["stop", "audio Gern.", "second"],
    ),
    "finish": (completion("[finish]"), "finished", _OK, ["resume"]),
    "silent": (completion("[silent]"), "stopped", _OK, ["stop"]),
    "speech": (completion("Neu."), "answered", _OK, ["stop", "audio Neu."]),
    "unreadable": (completion("[weiter]"), "dropped", _OK, ["stop"]),
    "gateway fails": (
        Reply(500),
        "dropped",
        ("failed", "unavailable"),
        ["error", "stop"],
    ),
    "busy": (Reply(429), "dropped", ("refused", "busy"), ["error", "stop"]),
    "budget spent": (
        Reply(422, body=a_gateway_error("budget_exceeded")),
        "dropped",
        ("refused", "budget_spent"),
        ["error", "stop"],
    ),
}


@pytest.mark.parametrize("case", _HOLD_DECISIONS)
def test_the_decision_on_a_hold_says_how_the_answer_goes_on(case: str) -> None:
    reply, ending, answered, moves = _HOLD_DECISIONS[case]
    expected = [f"audio {SENTENCES[1]}" if move == "second" else move for move in moves]
    with (
        captured("test") as logged,
        a_talk(completion(" ".join(SENTENCES)), reply) as talk,
    ):
        _speaks_with_marks(talk)
        first = _the_answer_starts(talk)

        _held_by(talk)
        _words_heard(talk)
        talk.paused(first["id"], 1500)
        came = _play_out_the_answer(talk, first["id"], expected)
        talk.until_freed()

        assert came == expected
        assert len(requests_of(talk)) == _ANSWER_AND_ITS_HOLD
        assert len(talk.instance.limiter.session_ids) == 1
        assert _nothing_more(talk) == []
    assert _holds(logged) == [(ending, _A_TRACE)]
    # The answer's one line keeps what its first sound marked before the hold.
    (answer,) = logged.events("answer.ended")
    outcome, reason = answered
    assert answer["outcome"] == outcome
    assert answer.get("reason") == reason
    assert isinstance(answer["first_output_ms"], float | int)
    assert _WORDS_OVER not in json.dumps(logged.events("hold.ended"))


def test_a_voice_that_goes_on_while_its_choice_waits_is_one_hold() -> None:
    replies = (
        completion(" ".join(SENTENCES)),
        completion("[continue]"),
        completion("[continue]"),
    )
    with captured("test") as logged, a_talk(*replies) as talk:
        first = _the_answer_starts(talk)
        _held_by(talk)
        talk.session.play(Say(a_delta("Halt", THE_TALK_OVER)))
        talk.until("heard")
        talk.paused(first["id"], 1500)
        wait_until(
            lambda: len(logged.events("gateway_run.ended")) == _ANSWER_AND_ITS_HOLD
        )
        talk.session.play(
            Say(
                a_delta(" warte", THE_TALK_OVER),
                a_completed("Halt warte.", THE_TALK_OVER),
            )
        )
        came = _play_out_the_answer(talk, first["id"], ["resume", "audio"])
        talk.until_freed()

        assert came == ["resume", f"audio {SENTENCES[1]}"]
        assert len(requests_of(talk)) == _ANSWER_AND_TWO_HOLD_DECISIONS
    assert [line["ending"] for line in logged.events("hold.ended")] == ["continued"]


def test_a_thrown_away_decision_that_moved_the_deck_is_not_carried_out_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = (
        completion(" ".join(SENTENCES)),
        tool_round(tool_call("call-1", "show_slide", {"number": 3})),
        completion("[continue]"),
        completion("[continue]"),
    )
    release = threading.Event()
    with captured("test") as logged, a_talk(*replies) as talk:
        gateway = cast("FakeGateway", talk.instance.gateway)
        answered = gateway.handle_async_request

        async def holds_the_choice(request: httpx2.Request) -> httpx2.Response:
            response = await answered(request)
            if len(gateway.requests) == _UP_TO_THE_CHOICE_AFTER_THE_MOVE:
                await asyncio.to_thread(release.wait, _RELEASE_WITHIN_S)
            return response

        monkeypatch.setattr(gateway, "handle_async_request", holds_the_choice)
        first = _the_answer_starts(talk)
        _held_by(talk)
        talk.paused(first["id"], 1500)
        _words_heard(talk)
        moved = next(_frames_of(talk))
        wait_until(lambda: len(gateway.requests) == _UP_TO_THE_CHOICE_AFTER_THE_MOVE)
        talk.talks_over("again")
        talk.session.play(Say(a_delta("Halt", "again")))
        talk.until("heard")
        release.set()
        talk.says_over("Halt warte.", "again")
        came = _play_out_the_answer(talk, first["id"], ["resume", "audio"])
        talk.until_freed()

        assert moved == {"kind": "slide", "number": 3}
        assert came == ["resume", f"audio {SENTENCES[1]}"]
        # The turn that decides again is told of the move as the deck's own line.
        decided_again = requests_of(talk)[-1]
        assert [line.get("name") for line in lines_in(decided_again)].count("deck") == 1
    assert [line["ending"] for line in logged.events("hold.ended")] == ["continued"]


def test_a_second_talk_over_is_a_second_hold_in_the_same_answer() -> None:
    with captured("test") as logged, a_talk() as talk:
        first = _the_answer_starts(talk)
        for item in ("one", "two"):
            talk.talks_over(item)
            talk.until("pause")
            talk.paused(first["id"], 1)
            talk.says_over("", item)
            talk.until("resume")
        talk.played(first["id"])
        talk.play_through()
        talk.until_freed()

    assert [line["ending"] for line in logged.events("hold.ended")] == [
        "went_on",
        "went_on",
    ]
    assert len(logged.events("answer.ended")) == 1


def _an_answer_woken_beside_an_older_voice(
    talk: Talking, *the_waking_voice: realtime_wire.ServerEvent
) -> dict[str, object]:
    """The voice `two` lasts, then the line of `one` wakes the answer."""
    talk.session.play(
        Say(
            a_started("one"),
            *the_waking_voice,
            a_started("two"),
            a_lasting("two"),
            a_completed(A_LINE, "one"),
        )
    )
    return talk.next_sound()


def _the_move_once_heard(talk: Talking, sound: object, heard: str) -> object:
    """The first pause or next sound, once `heard` came down.

    A held answer sends no next sound, so `sound` is played out only while no
    pause has come.
    """
    frames: list[dict[str, object]] = []
    while not frames or frames[-1].get("text") != heard:
        frames.append(talk.frame())
    moves = ("pause", "audio")
    if not any(frame["kind"] in moves for frame in frames):
        talk.played(sound)
    while not any(frame["kind"] in moves for frame in frames):
        frames.append(talk.frame())
    return next(frame["kind"] for frame in frames if frame["kind"] in moves)


@pytest.mark.parametrize(
    "the_waking_voice",
    [(a_lasting("one"),), ()],
    ids=["the waking voice lasted", "the waking voice was too short"],
)
@pytest.mark.parametrize(
    ("events", "heard"),
    [
        pytest.param(
            (a_delta("Und noch", "two"),), "Und noch", id="the older voice speaks on"
        ),
        pytest.param(
            (a_started("short"), a_completed("Mhm.", "short")),
            "Mhm.",
            id="a short line beside it",
        ),
        pytest.param(
            (
                a_delta("Holunder", "two"),
                a_started("short"),
                a_completed("Ja.", "short"),
            ),
            "Ja.",
            id="a short line after it spoke",
        ),
    ],
)
def test_a_voice_still_heard_when_its_line_woke_the_answer_holds_nothing(
    the_waking_voice: tuple[realtime_wire.ServerEvent, ...],
    events: tuple[realtime_wire.ServerEvent, ...],
    heard: str,
) -> None:
    with captured("test") as logged, a_talk() as talk:
        first = _an_answer_woken_beside_an_older_voice(talk, *the_waking_voice)
        talk.session.play(Say(*events))
        moved = _the_move_once_heard(talk, first["id"], heard)

    assert moved == "audio"
    assert _holds(logged) == []


@pytest.mark.parametrize(
    "the_older_voice_ends",
    [(), (a_completed("", "two"),)],
    ids=["while the older one stands", "and the older one ends without a word"],
)
def test_a_fresh_lasting_voice_holds_beside_an_older_one_and_is_the_talk_over(
    the_older_voice_ends: tuple[realtime_wire.ServerEvent, ...],
) -> None:
    with a_talk(completion(" ".join(SENTENCES)), completion("[silent]")) as talk:
        first = _an_answer_woken_beside_an_older_voice(talk)
        talk.session.play(
            Say(
                a_delta("Holunder", "two"),
                a_started("three"),
                a_lasting("three"),
                *the_older_voice_ends,
                a_delta("Stopp", "three"),
            )
        )
        assert _the_move_once_heard(talk, first["id"], "Stopp") == "pause"
        talk.paused(first["id"], 1)
        wait_until(lambda: len(requests_of(talk)) == _ANSWER_AND_ITS_HOLD)

        told = _the_held_line(requests_of(talk)[1])

    assert [speech["text"] for speech in told["talked_over"]] == ["Stopp"]


@pytest.mark.parametrize(
    "heard", ["", _WORDS_OVER], ids=["without a word", "with words"]
)
def test_a_reconnect_ends_the_voice_so_the_hold_ends(heard: str) -> None:
    with (
        captured("test") as logged,
        a_talk(completion(" ".join(SENTENCES)), completion("[continue]")) as talk,
    ):
        first = _the_answer_starts(talk)
        _held_by(talk)
        if heard:
            talk.session.play(Say(a_delta(heard, THE_TALK_OVER)))
            talk.until("heard")
        talk.paused(first["id"], 1)
        talk.session.play(Close(wire.DRAIN_CLOSE_CODE))
        came = _play_out_the_answer(talk, first["id"], ["resume", "audio"])
        talk.until_freed()

        assert came == ["resume", f"audio {SENTENCES[1]}"]
    assert [line["ending"] for line in logged.events("hold.ended")] == [
        "continued" if heard else "went_on"
    ]


def test_a_stopping_pod_ends_the_voice_so_the_held_answer_finishes_and_closes() -> None:
    with captured("test") as logged, a_talk() as talk:
        first = _the_answer_starts(talk)
        _held_by(talk)
        talk.paused(first["id"], 1)
        talk.stop()
        came = _play_out_the_answer(talk, first["id"], ["resume", "audio"])
        closed_with = talk.until_closed()

    assert came == ["resume", f"audio {SENTENCES[1]}"]
    assert closed_with == _SERVICE_RESTART
    assert [line["ending"] for line in logged.events("hold.ended")] == ["went_on"]


def _the_browser_leaves(talk: Talking) -> None:
    talk.leave()


def _the_session_ends(talk: Talking) -> None:
    delete_the_sessions(talk.instance.hosts)
    talk.instance.deadline.release_check()
    assert talk.until_closed() == _NORMAL_CLOSURE


def _the_hearing_closes(talk: Talking) -> None:
    talk.session.play(Close())
    assert talk.until_closed() == _NORMAL_CLOSURE


def _the_drain_limit_passes(talk: Talking) -> None:
    talk.stop()
    talk.past_the_drain_limit()
    assert talk.until_closed() == _SERVICE_RESTART


@pytest.mark.parametrize(
    "end",
    [
        _the_browser_leaves,
        _the_session_ends,
        _the_hearing_closes,
        _the_drain_limit_passes,
    ],
)
def test_a_hold_the_talk_ends_under_writes_its_line_as_cut(
    end: Callable[[Talking], None],
) -> None:
    with captured("test") as logged, a_talk() as talk:
        _the_answer_starts(talk)
        _held_by(talk)
        # Words the pod's stop does not end, and a browser that reports no place.
        talk.session.play(Say(a_delta(_WORDS_OVER, THE_TALK_OVER)))
        talk.until("heard")
        end(talk)
        talk.until_freed()

        assert talk.instance.limiter.freed == [talk.session_id]
    assert _holds(logged) == [("cut", _A_TRACE)]
    assert len(logged.events("answer.ended")) == 1
    assert len(requests_of(talk)) == 1


async def _breaks(_request: object) -> object:
    """A gateway transport that fails in a way nothing expects."""
    message = "the gateway transport is broken"
    raise RuntimeError(message)


def test_a_loop_that_fails_under_a_hold_writes_its_line_as_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with captured("test") as logged, a_talk() as talk:
        first = _the_answer_starts(talk)
        _held_by(talk)
        monkeypatch.setattr(talk.instance.gateway, "handle_async_request", _breaks)
        _words_heard(talk)
        talk.paused(first["id"], 1)
        closed_with = talk.until_closed()
        talk.until_freed()

        assert talk.instance.limiter.freed == [talk.session_id]
    assert closed_with == _INTERNAL_ERROR
    assert _holds(logged) == [("cut", _A_TRACE)]
    (answer,) = logged.events("answer.ended")
    assert (answer["outcome"], answer["reason"]) == ("failed", "unexpected")
