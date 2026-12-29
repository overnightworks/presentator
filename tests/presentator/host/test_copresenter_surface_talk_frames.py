"""The loop route's frames: what the browser sends up and what goes down."""

from __future__ import annotations

import asyncio
import base64
import json
import runpy
import sys
from contextlib import suppress
from typing import Any, Final, cast

import pytest
from agents.backend.fake_gateway import completion, tool_call, tool_round
from logline.testing import captured
from speech_client import wire
from speech_client.testing import Say

from presentator.api.copresenter_talk_frames import (
    DownFrame,
    PausedFrame,
    PauseFrame,
    PlayedFrame,
    ResumeFrame,
    ShownFrame,
    SlideFrame,
    SoundEnd,
    StopFrame,
    read_up_frame,
)
from presentator.api.copresenter_talk_sounds import (
    PAUSE_REPORT_BOUND_SECONDS,
    TalkSounds,
)
from presentator.contracts.copresenter import (
    SoundHeld,
    SoundPlayedOut,
    SoundRefusedError,
    SpokenSentence,
    SpokenSound,
    UnreadableTalkMessageError,
)
from tests.support.copresenter_support import ManualDeadline
from tests.support.speech_answers import a_delta
from tests.support.speech_drive import appended_audio
from tests.support.talk_drive import (
    A_LINE,
    SENTENCES,
    a_talk,
    last_lines_of,
    lines_in,
    requests_of,
)

pytestmark = pytest.mark.integration


_POLICY_VIOLATION: Final = 1008
_THREE_SENTENCES: Final = ("Eins.", "Zwei.", "Drei.")


@pytest.mark.parametrize(
    ("text", "frame"),
    [
        pytest.param(
            '{"kind":"played","id":3,"end":"ended"}',
            PlayedFrame(kind="played", id=3, end=SoundEnd.ENDED),
            id="a sound that ended",
        ),
        pytest.param(
            '{"kind":"played","id":1,"end":"refused"}',
            PlayedFrame(kind="played", id=1, end=SoundEnd.REFUSED),
            id="a sound the browser refused",
        ),
        pytest.param(
            '{"kind":"played","id":1,"end":"failed"}',
            PlayedFrame(kind="played", id=1, end=SoundEnd.FAILED),
            id="a sound that failed",
        ),
        pytest.param(
            '{"kind":"shown","slide":4}',
            ShownFrame(kind="shown", slide=4),
            id="a shown slide",
        ),
        pytest.param(
            '{"kind":"paused","id":2,"at_ms":0}',
            PausedFrame(kind="paused", id=2, at_ms=0),
            id="a held sound",
        ),
    ],
)
def test_a_readable_up_frame_is_read_as_the_frame_it_names(
    text: str, frame: PlayedFrame | ShownFrame | PausedFrame
) -> None:
    assert read_up_frame(text) == frame


_UNREADABLE: Final = {
    "a list": "[1]",
    "no JSON": "nope",
    "a number": "7",
    "null": "null",
    "a string": '"played"',
    "an unknown kind": '{"kind":"pause"}',
    "a paused without a place": '{"kind":"paused","id":1}',
    "a paused before the start": '{"kind":"paused","id":1,"at_ms":-1}',
    "a paused at a fraction": '{"kind":"paused","id":1,"at_ms":1.5}',
    "a paused without end": '{"kind":"paused","id":1,"at_ms":Infinity}',
    "a paused at no number": '{"kind":"paused","id":1,"at_ms":NaN}',
    "no kind": '{"id":1,"end":"ended"}',
    "an extra field": '{"kind":"shown","slide":1,"extra":true}',
    "a missing field": '{"kind":"played","id":1}',
    "an id that is text": '{"kind":"played","id":"1","end":"ended"}',
    "an id that is a boolean": '{"kind":"played","id":true,"end":"ended"}',
    "an end of no one's": '{"kind":"played","id":1,"end":"stopped"}',
    "a slide below one": '{"kind":"shown","slide":0}',
    "a slide that is text": '{"kind":"shown","slide":"2"}',
    "a slide that is a fraction": '{"kind":"shown","slide":1.5}',
}


@pytest.mark.parametrize("text", _UNREADABLE.values(), ids=_UNREADABLE.keys())
def test_an_up_frame_that_is_no_frame_of_the_protocol_is_an_unreadable_message(
    text: str,
) -> None:
    with pytest.raises(UnreadableTalkMessageError):
        read_up_frame(text)


_ONE_OF_EACH_KIND: Final = (
    "no JSON",
    "an unknown kind",
    "an extra field",
    "an id that is text",
    "an end of no one's",
)


@pytest.mark.parametrize(
    "text",
    [_UNREADABLE[kind] for kind in _ONE_OF_EACH_KIND],
    ids=_ONE_OF_EACH_KIND,
)
def test_an_unreadable_up_frame_closes_1008_and_ends_the_hearing_refused(
    text: str,
) -> None:
    with captured("test") as logged, a_talk() as talk:
        talk.say(A_LINE)
        talk.next_sound()
        talk.up_text(text)

        closed_with = talk.until_closed()

    (ended,) = logged.events("hearing_session.ended")
    assert closed_with == _POLICY_VIOLATION
    assert (ended["outcome"], ended["reason"], "error_type" in ended) == (
        "refused",
        "unreadable_message",
        False,
    )
    assert talk.instance.limiter.freed == [talk.session_id]


def test_binary_frames_reach_the_service_unchanged_with_text_frames_between_them() -> (
    None
):
    with a_talk() as talk:
        talk.microphone(b"one!")
        talk.shown(2)
        talk.microphone(b"two!")

        audio = appended_audio(talk.instance.service)

    assert audio[-2:] == [b"one!", b"two!"]


def test_each_transcript_goes_down_as_one_heard_frame() -> None:
    with a_talk() as talk:
        talk.session.play(Say(a_delta("Hallo zu")))
        talk.say(A_LINE, language=wire.Language.EN)

        interim, final = talk.frame(), talk.frame()

    assert interim == {
        "kind": "heard",
        "text": "Hallo zu",
        "final": False,
        "language": None,
    }
    assert final == {"kind": "heard", "text": A_LINE, "final": True, "language": "en"}


def _act_lines(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [line for line in lines_in(request) if line.get("act")]


def test_a_shown_frame_enters_the_talk_as_one_act_line_and_the_same_slide_none() -> (
    None
):
    with a_talk() as talk:
        talk.shown(2)
        talk.shown(2)
        talk.microphone()
        talk.say(A_LINE)
        talk.play_through()
        talk.play_through()
        talk.shown(2)
        talk.microphone()
        talk.say("Noch eine Zeile.")
        talk.next_sound()

        first, second = requests_of(talk)

    assert len(_act_lines(first)) == 1
    assert _act_lines(second) == []


def test_a_slide_the_model_shows_goes_down_as_a_slide_frame() -> None:
    replies = (
        tool_round(tool_call("call-1", "show_slide", {"number": 3})),
        completion(SENTENCES[0]),
    )
    with a_talk(*replies) as talk:
        talk.say(A_LINE)

        frames = talk.until("audio")

    assert {"kind": "slide", "number": 3} in frames


def test_a_move_reaches_the_next_request_as_one_line_before_the_browser_shows_it() -> (
    None
):
    replies = (
        tool_round(tool_call("call-1", "show_slide", {"number": 3})),
        completion(SENTENCES[0]),
    )
    with a_talk(*replies) as talk:
        talk.say(A_LINE)
        talk.play_through()
        talk.say("Noch eine Zeile.")
        talk.play_through()
        talk.shown(3)
        talk.microphone()
        talk.say("Und noch eine.")
        talk.next_sound()

        *_, second, third = requests_of(talk)

    assert len(_act_lines(second)) == 1
    assert _act_lines(third) == []


def test_a_failed_slide_move_goes_down_as_no_frame() -> None:
    replies = (
        tool_round(tool_call("call-1", "show_slide", {"number": 0})),
        completion(SENTENCES[0]),
    )
    with a_talk(*replies) as talk:
        talk.say(A_LINE)

        frames = talk.until("audio")

    assert "slide" not in [frame["kind"] for frame in frames]


def test_a_refused_sound_ends_the_answer_and_the_next_line_still_wakes_a_decision() -> (
    None
):
    with a_talk() as talk:
        talk.say(A_LINE)
        first = talk.next_sound()
        talk.played(first["id"], "refused")
        talk.say("Noch eine Zeile.")

        second = talk.next_sound()

    assert (first["text"], second["text"]) == (SENTENCES[0], SENTENCES[0])
    assert last_lines_of(talk) == [A_LINE, "Noch eine Zeile."]


def test_a_played_frame_of_a_sound_never_sent_changes_nothing() -> None:
    with a_talk() as talk:
        talk.say(A_LINE)
        first = talk.next_sound()
        talk.played(cast("int", first["id"]) + 41)
        talk.played(first["id"], "refused")
        talk.say("Noch eine Zeile.")

        after = talk.next_sound()

    assert after["text"] == SENTENCES[0]


def test_a_played_frame_of_an_ended_sound_changes_nothing_and_keeps_the_socket() -> (
    None
):
    with a_talk(completion(" ".join(_THREE_SENTENCES))) as talk:
        talk.say(A_LINE)
        first = talk.play_through()
        second = talk.next_sound()
        talk.played(first["id"], "refused")
        talk.played(second["id"])
        talk.say("Noch eine Zeile.")

        third = talk.until("audio")[-1]

    assert (second["text"], third["text"]) == (_THREE_SENTENCES[1], _THREE_SENTENCES[2])


_A_SENTENCE: Final = SpokenSentence(
    text="Satz.",
    sound=SpokenSound(wav=b"", seconds=3.0, words=None, words_proven=False),
)


def _talk_sounds(
    frames: list[DownFrame] | None = None,
    *,
    deadline: ManualDeadline | None = None,
    moved: list[int] | None = None,
) -> TalkSounds:
    return TalkSounds(
        ([] if frames is None else frames).append,
        lambda: None,
        delay=(deadline or ManualDeadline()).wait,
        moved=([] if moved is None else moved).append,
    )


async def _playing(browser: TalkSounds) -> asyncio.Task[None]:
    playing = asyncio.create_task(browser.play(_A_SENTENCE))
    await asyncio.sleep(0)
    return playing


async def _pausing(
    browser: TalkSounds,
    *,
    stops_ms: tuple[int, ...] = (500, 1200, 2500),
    plays_out_from_ms: int | None = 1200,
) -> asyncio.Task[object]:
    pausing = asyncio.create_task(
        browser.pause(stops_ms=stops_ms, plays_out_from_ms=plays_out_from_ms)
    )
    for _ in range(3):
        await asyncio.sleep(0)
    return pausing


async def _cut(*tasks: asyncio.Task[None]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks)


def test_a_pause_sends_the_stops_and_takes_the_browsers_place() -> None:
    async def hold() -> None:
        frames: list[DownFrame] = []
        browser = _talk_sounds(frames)
        playing = await _playing(browser)
        pausing = await _pausing(browser)

        browser.paused(7, 100)
        browser.paused(1, 900)
        browser.paused(1, 1100)

        assert await pausing == SoundHeld(900)
        assert frames[-1] == PauseFrame(
            id=1, stops_ms=(500, 1200, 2500), plays_out_from_ms=1200
        )
        await _cut(playing)

    asyncio.run(hold())


def test_a_paused_report_nothing_waits_for_changes_no_later_pause() -> None:
    async def report_first() -> None:
        browser = _talk_sounds()
        browser.paused(1, 100)
        playing = await _playing(browser)
        browser.paused(1, 100)
        pausing = await _pausing(browser)
        browser.paused(1, 900)

        assert await pausing == SoundHeld(900)
        await _cut(playing)

    asyncio.run(report_first())


@pytest.mark.parametrize(
    ("end", "paused", "plays"),
    [
        pytest.param(SoundEnd.ENDED, SoundPlayedOut(), True, id="ended"),
        pytest.param(SoundEnd.REFUSED, None, False, id="refused"),
        pytest.param(SoundEnd.FAILED, None, False, id="failed"),
    ],
)
def test_a_sound_that_ends_while_its_pause_waits_says_how(
    end: SoundEnd, paused: SoundPlayedOut | None, *, plays: bool
) -> None:
    async def end_instead() -> None:
        browser = _talk_sounds()
        playing = await _playing(browser)
        pausing = await _pausing(browser)

        browser.played(1, end)

        assert await pausing == paused
        if plays:
            await playing
        else:
            with pytest.raises(SoundRefusedError):
                await playing

    asyncio.run(end_instead())


def test_a_sound_that_already_ended_is_told_played_out_and_sends_no_pause() -> None:
    async def pause_late() -> None:
        frames: list[DownFrame] = []
        browser = _talk_sounds(frames)
        playing = await _playing(browser)
        browser.played(1, SoundEnd.ENDED)

        before_it_resumed = await browser.pause(stops_ms=(), plays_out_from_ms=None)
        await playing
        after = await browser.pause(stops_ms=(), plays_out_from_ms=None)
        browser.resume(from_start=False)

        assert (before_it_resumed, after) == (SoundPlayedOut(), SoundPlayedOut())
        assert [frame.kind for frame in frames] == ["audio"]

    asyncio.run(pause_late())


@pytest.mark.parametrize(
    ("stops_ms", "plays_out_from_ms", "latest_due_s"),
    [
        pytest.param((500, 1200, 2500), 1200, 1.8, id="the-play-out-is-the-latest"),
        pytest.param((2500,), 2001, 2.5, id="the-gap-to-a-stop-is-the-latest"),
        pytest.param((), None, 0.0, id="it-stops-at-once"),
    ],
)
def test_a_browser_that_never_reports_is_waited_for_no_longer_than_the_bound(
    stops_ms: tuple[int, ...], plays_out_from_ms: int | None, latest_due_s: float
) -> None:
    async def never_report() -> None:
        deadline = ManualDeadline()
        browser = _talk_sounds(deadline=deadline)
        playing = await _playing(browser)
        pausing = await _pausing(
            browser, stops_ms=stops_ms, plays_out_from_ms=plays_out_from_ms
        )

        deadline.release(latest_due_s + PAUSE_REPORT_BOUND_SECONDS)

        assert await pausing is None
        browser.paused(1, 900)
        await _cut(playing)

    asyncio.run(never_report())


def test_a_cut_sound_ends_the_pause_that_waits_for_it() -> None:
    async def cut_while_holding() -> None:
        frames: list[DownFrame] = []
        browser = _talk_sounds(frames)
        playing = await _playing(browser)
        pausing = await _pausing(browser)

        await _cut(playing)

        assert await pausing is None
        assert frames[-1] == StopFrame(id=1)

    asyncio.run(cut_while_holding())


@pytest.mark.parametrize("from_start", [False, True])
def test_a_resume_names_the_held_sound_and_where_it_goes_on(
    *, from_start: bool
) -> None:
    async def resume() -> None:
        frames: list[DownFrame] = []
        browser = _talk_sounds(frames)
        playing = await _playing(browser)

        browser.resume(from_start=from_start)

        assert frames[-1] == ResumeFrame(id=1, from_start=from_start)
        await _cut(playing)

    asyncio.run(resume())


def test_a_slide_the_model_moves_to_is_given_to_the_talk_as_it_goes_down() -> None:
    frames: list[DownFrame] = []
    moved: list[int] = []

    _talk_sounds(frames, moved=moved).show_slide(4)

    assert (frames, moved) == ([SlideFrame(number=4)], [4])


@pytest.mark.parametrize(
    "cut", [False, True], ids=["after the report", "after the cut"]
)
def test_a_played_report_before_the_play_resumed_is_ignored(*, cut: bool) -> None:
    """Buffered reports reach the route before the play they end has resumed."""

    async def report_twice() -> None:
        browser = _talk_sounds()
        playing = asyncio.create_task(browser.play(_A_SENTENCE))
        await asyncio.sleep(0)
        if cut:
            playing.cancel()
        else:
            browser.played(1, SoundEnd.ENDED)
        browser.played(1, SoundEnd.ENDED)
        with suppress(asyncio.CancelledError):
            await playing

    asyncio.run(report_twice())


def test_a_played_report_while_no_sound_plays_leaves_the_next_sound_waiting() -> None:
    async def report_then_play() -> bool:
        browser = _talk_sounds()
        browser.played(1, SoundEnd.ENDED)
        playing = asyncio.create_task(browser.play(_A_SENTENCE))
        await asyncio.sleep(0)
        waiting = not playing.done()
        browser.played(1, SoundEnd.ENDED)
        await playing
        return waiting

    assert asyncio.run(report_then_play())


def test_an_audio_frame_carries_the_sentence_and_its_sound() -> None:
    with a_talk() as talk:
        talk.say(A_LINE)

        sound = talk.next_sound()

    wav_b64 = cast("str", sound.pop("wav_b64"))
    assert sound == {
        "kind": "audio",
        "id": 1,
        "text": SENTENCES[0],
        "ai_generated": True,
    }
    assert base64.b64decode(wav_b64).startswith(b"RIFF")


def test_the_frames_document_offers_an_errors_extras_as_left_out_never_null(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delitem(sys.modules, "presentator.api.copresenter_talk_frames")

    # pydantic resolves the models' annotations through `sys.modules`, where
    # only `alter_sys` puts the run module.
    runpy.run_module(
        "presentator.api.copresenter_talk_frames",
        run_name="__main__",
        alter_sys=True,
    )

    error = json.loads(capsys.readouterr().out)["components"]["schemas"]["ErrorFrame"]
    for extra in ("reason", "retry_after_s"):
        offered = error["properties"][extra]
        assert extra not in error.get("required", [])
        assert "default" not in offered
        assert "anyOf" not in offered
