"""The talk as the voice loop reads it."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from agents.backend import TurnStopKind
from agents.member import PartialSpeech, PlaceEntry
from agents.turn import FailureCode
from agents.voice import (
    DecisionEnded,
    DecisionFailed,
    Held,
    HoldEnded,
    HoldEnding,
    PartialsChanged,
    ReplyUnreadable,
    SentenceRefused,
    SentenceStarted,
    StayedSilent,
    VoiceRefused,
    Woke,
)

from presentator.agent.voice_loop import TalkLease, TalkVoice, lines_of, told
from presentator.contracts.copresenter import (
    DecisionBegan,
    DecisionEnd,
    HeardInTalk,
    HearingTranscript,
    HoldBegan,
    ShownSlide,
    SignInAgainError,
    SoundHeld,
    SoundPlayedOut,
    SpokenSentence,
    SpokenSound,
    SpokenWord,
)
from presentator.contracts.copresenter import DecisionEnded as ContractDecisionEnded
from presentator.contracts.copresenter import HoldEnded as ContractHoldEnded
from presentator.contracts.copresenter import HoldEnding as ContractHoldEnding
from tests.presentator.agent.support.driving import on_an_event_loop
from tests.support.speech_answers import voices_heard

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from agents.voice import HearingEvent, VoiceEvent

    from presentator.contracts.copresenter import RetryAfter, SoundPause, TalkEvent


_FAILED = DecisionFailed(
    TurnStopKind.FAILED, FailureCode.PROVIDER_UNAVAILABLE, detail=None
)


def _final(text: str, *, voice_item: str | None = None) -> HearingTranscript:
    return HearingTranscript(
        text=text,
        final=True,
        language="de",
        traceparent=f"00-{'1' * 32}-{'2' * 16}-01",
        voice_item=voice_item,
    )


async def _heard(*items: HeardInTalk) -> AsyncGenerator[HeardInTalk]:
    for item in items:
        yield item


async def _events(*items: HeardInTalk) -> list[HearingEvent]:
    return [event async for event in lines_of(_heard(*items))]


async def _entries(*items: HeardInTalk) -> list[PlaceEntry]:
    return [event for event in await _events(*items) if isinstance(event, PlaceEntry)]


@on_an_event_loop
async def test_each_final_is_one_spoken_line_in_its_language_and_trace() -> None:
    first, second = await _entries(_final("Eins."), _final("Zwei."))

    assert (first.seq, second.seq) == (1, 2)
    assert (first.text, first.spoken, first.act, first.own) == (
        "Eins.",
        True,
        False,
        False,
    )
    assert (first.language, first.traceparent) == ("de", _final("").traceparent)


@on_an_event_loop
async def test_a_slide_that_changed_is_one_act_line_without_a_language() -> None:
    (act,) = await _entries(ShownSlide(number=3))

    assert (act.act, act.spoken, act.language, act.traceparent) == (
        True,
        False,
        None,
        None,
    )
    assert "3" in act.text


@on_an_event_loop
async def test_the_same_slide_again_adds_no_line_and_the_next_slide_adds_one() -> None:
    entries = await _entries(
        ShownSlide(number=2), ShownSlide(number=2), ShownSlide(number=4)
    )

    assert [entry.seq for entry in entries] == [1, 2]


@on_an_event_loop
async def test_the_names_of_a_line_are_the_loops_own_and_a_persons_never() -> None:
    (line,) = await _entries(_final("Eins."))

    assert (line.kind, line.name) == ("talk", "speaker")


@on_an_event_loop
async def test_a_voice_that_changes_is_the_speakers_partial_and_takes_no_line() -> None:
    changed, gone, line = await _events(
        voices_heard({"one": "Warte"}), voices_heard({}), _final("Eins.")
    )

    assert changed == PartialsChanged((PartialSpeech(name="speaker", text="Warte"),))
    assert gone == PartialsChanged(())
    assert isinstance(line, PlaceEntry)
    assert line.seq == 1


def _names_in(event: HearingEvent) -> str | list[str]:
    """A line's name, or the names of the voices a change lists."""
    if isinstance(event, PartialsChanged):
        return [partial.name for partial in event.speech]
    return event.name


@on_an_event_loop
async def test_voices_heard_at_once_and_their_lines_never_share_a_name() -> None:
    events = await _events(
        voices_heard({"older": ""}),
        _final("Mhm."),
        voices_heard({"older": "", "fresh": "Halt"}),
        _final("Ja.", voice_item="older"),
        voices_heard({"fresh": "Halt"}),
        _final("Nein."),
        _final("Halt.", voice_item="fresh"),
        voices_heard({}),
        _final("Weiter."),
    )

    assert [_names_in(event) for event in events] == [
        ["speaker"],
        "speaker 2",
        ["speaker", "speaker 2"],
        "speaker",
        ["speaker 2"],
        "speaker",
        "speaker 2",
        [],
        "speaker",
    ]


@on_an_event_loop
async def test_a_slides_line_is_never_the_speakers_own() -> None:
    act, line = await _entries(ShownSlide(number=3), _final("Eins."))

    assert act.name != line.name


class _SlowTicket:
    """A ticket whose release ends only when the test lets it."""

    session_id = "session"

    def __init__(self) -> None:
        self.may_end = asyncio.Event()
        self.released = False

    async def release(self) -> None:
        await self.may_end.wait()
        self.released = True


class _OneTicketLimiter:
    def __init__(self, ticket: _SlowTicket) -> None:
        self._ticket = ticket
        self.admitted: list[str] = []

    async def admit(self, session_id: str) -> _SlowTicket | RetryAfter:
        self.admitted.append(session_id)
        return self._ticket


@on_an_event_loop
async def test_a_second_turn_of_the_same_decision_takes_no_second_lease() -> None:
    ticket = _SlowTicket()
    ticket.may_end.set()
    limiter = _OneTicketLimiter(ticket)
    lease = TalkLease(limiter, ticket.session_id)

    await lease.take()
    await lease.take()

    assert limiter.admitted == [ticket.session_id]
    lease.end_span()
    await lease.take()
    assert limiter.admitted == [ticket.session_id] * 2
    await lease.close()


@on_an_event_loop
async def test_a_cancelled_take_leaves_the_release_before_it_running() -> None:
    ticket = _SlowTicket()
    lease = TalkLease(_OneTicketLimiter(ticket), ticket.session_id)
    await lease.take()
    lease.end_span()

    taking = asyncio.create_task(lease.take())
    await asyncio.sleep(0)
    taking.cancel()
    await asyncio.wait({taking})
    closing = asyncio.create_task(lease.close())
    await asyncio.sleep(0)
    assert not closing.done()
    ticket.may_end.set()
    await closing

    assert ticket.released


@pytest.mark.parametrize(
    ("events", "how"),
    [
        pytest.param((StayedSilent(),), DecisionEnd.SILENT, id="silent"),
        pytest.param(
            (SentenceStarted("Eins."), StayedSilent()),
            DecisionEnd.SPOKE,
            id="spoke-then-silent",
        ),
        pytest.param((SentenceStarted("Eins."),), DecisionEnd.SPOKE, id="spoke"),
        pytest.param(
            (SentenceStarted("Eins."), SentenceRefused("Zwei.")),
            DecisionEnd.UNSPOKEN,
            id="a-later-sentence-refused",
        ),
        pytest.param(
            (SentenceRefused("Eins."),), DecisionEnd.UNSPOKEN, id="first-refused"
        ),
        pytest.param((ReplyUnreadable(),), DecisionEnd.NOTHING, id="unreadable"),
        pytest.param(
            (StayedSilent(), _FAILED), DecisionEnd.NOTHING, id="silent-but-failed"
        ),
    ],
)
def test_a_decision_ends_as_what_it_told_of_its_sound(
    events: tuple[VoiceEvent, ...], how: DecisionEnd
) -> None:
    reported: list[TalkEvent] = []
    tell = told(reported.append, lambda: None)

    for event in (*events, DecisionEnded()):
        tell(event)

    assert reported[-1] == ContractDecisionEnded(how)


def test_each_decision_is_told_apart_from_the_one_before() -> None:
    reported: list[TalkEvent] = []
    tell = told(reported.append, lambda: None)

    for event in (SentenceStarted("Eins."), DecisionEnded(), StayedSilent()):
        tell(event)
    tell(DecisionEnded())

    assert [
        event.how for event in reported if isinstance(event, ContractDecisionEnded)
    ] == [
        DecisionEnd.SPOKE,
        DecisionEnd.SILENT,
    ]


def _told_of(*events: VoiceEvent) -> list[TalkEvent]:
    reported: list[TalkEvent] = []
    tell = told(reported.append, lambda: None)
    for event in events:
        tell(event)
    return reported


def test_a_wake_inside_an_open_span_is_a_hold_decision_and_begins_nothing() -> None:
    reported = _told_of(Woke(), Held(), Woke(), DecisionEnded(), Woke())

    assert [type(event) for event in reported] == [
        DecisionBegan,
        HoldBegan,
        ContractDecisionEnded,
        DecisionBegan,
    ]


def test_a_hold_that_stands_again_after_a_voided_choice_begins_no_second_hold() -> None:
    reported = _told_of(
        Woke(), Held(), Woke(), Held(), HoldEnded(HoldEnding.WENT_ON), Held()
    )

    assert [type(event) for event in reported] == [
        DecisionBegan,
        HoldBegan,
        ContractHoldEnded,
        HoldBegan,
    ]


@pytest.mark.parametrize("ending", list(HoldEnding))
def test_each_way_a_hold_ends_is_told_by_its_name(ending: HoldEnding) -> None:
    reported = _told_of(Woke(), Held(), HoldEnded(ending))

    assert reported[-1] == ContractHoldEnded(ContractHoldEnding(ending.value))


_HELD_SENTENCE = "Erster Satz hier"
_WORDS = (
    SpokenWord(end_char=6, end_seconds=0.5),
    SpokenWord(end_char=11, end_seconds=1.2),
    SpokenWord(end_char=16, end_seconds=2.5),
)


def _sentence(
    words: tuple[SpokenWord, ...] | None = _WORDS, *, proven: bool = True
) -> SpokenSentence:
    sound = SpokenSound(wav=b"RIFF", seconds=3.0, words=words, words_proven=proven)
    return SpokenSentence(text=_HELD_SENTENCE, sound=sound)


class _HoldingBrowser:
    """A browser whose sound plays on until the test ends, held as the test says."""

    def __init__(self, paused: SoundPause) -> None:
        self._paused = paused
        self.asked_to_hold: list[tuple[tuple[int, ...], int | None]] = []
        self.resumed_from_start: list[bool] = []

    async def play(self, sentence: SpokenSentence) -> None:
        del sentence
        await asyncio.Future()

    async def pause(
        self, *, stops_ms: tuple[int, ...], plays_out_from_ms: int | None
    ) -> SoundPause:
        self.asked_to_hold.append((stops_ms, plays_out_from_ms))
        return self._paused

    def resume(self, *, from_start: bool) -> None:
        self.resumed_from_start.append(from_start)

    def show_slide(self, number: int) -> None:
        raise AssertionError(number)


async def _held(
    browser: _HoldingBrowser, sentence: SpokenSentence
) -> tuple[int | None, TalkVoice]:
    async def speak(text: str, language: str) -> SpokenSound:
        raise AssertionError((text, language))

    voice = TalkVoice(speak, browser, "de")
    playing = asyncio.create_task(voice.play(sentence))
    await asyncio.sleep(0)
    heard = await voice.pause()
    playing.cancel()
    await asyncio.wait({playing})
    return heard, voice


@pytest.mark.parametrize(
    ("sentence", "paused", "heard"),
    [
        pytest.param(
            _sentence(), SoundPlayedOut(), len(_HELD_SENTENCE), id="played-to-its-end"
        ),
        pytest.param(_sentence(), SoundHeld(1200), 11, id="held-at-a-word-end"),
        pytest.param(_sentence(), SoundHeld(900), 6, id="held-inside-a-word"),
        pytest.param(_sentence(), SoundHeld(0), 0, id="held-before-it-started"),
        pytest.param(_sentence(), SoundHeld(2600), 11, id="held-past-the-last-word"),
        pytest.param(_sentence(), SoundHeld(9000), 11, id="held-past-the-sound"),
        pytest.param(_sentence(), None, None, id="the-browser-cannot-tell"),
        pytest.param(
            _sentence(None, proven=False), SoundHeld(700), None, id="no-word-marks"
        ),
        pytest.param(
            _sentence(None, proven=False),
            SoundHeld(0),
            0,
            id="no-word-marks-not-started",
        ),
        pytest.param(
            _sentence(_WORDS[:1], proven=False),
            SoundHeld(500),
            6,
            id="within-partial-marks",
        ),
        pytest.param(
            _sentence(_WORDS[:1], proven=False),
            SoundHeld(2000),
            None,
            id="past-partial-marks",
        ),
    ],
)
@on_an_event_loop
async def test_a_held_sentence_says_how_far_it_was_heard(
    sentence: SpokenSentence, paused: SoundPause, heard: int | None
) -> None:
    told_back, _voice = await _held(_HoldingBrowser(paused), sentence)

    assert told_back == heard


@pytest.mark.parametrize(
    ("sentence", "stops_ms", "plays_out_from_ms"),
    [
        pytest.param(_sentence(), (500, 1200, 2500), 1200, id="every-word-proven"),
        pytest.param(
            _sentence(_WORDS[:1], proven=False), (500,), 2001, id="partial-marks"
        ),
        pytest.param(_sentence(None, proven=False), (), 2001, id="no-marks"),
    ],
)
@on_an_event_loop
async def test_the_browser_is_given_each_word_end_and_where_the_sentence_plays_out(
    sentence: SpokenSentence, stops_ms: tuple[int, ...], plays_out_from_ms: int
) -> None:
    browser = _HoldingBrowser(None)

    await _held(browser, sentence)

    assert browser.asked_to_hold == [(stops_ms, plays_out_from_ms)]


@pytest.mark.parametrize(
    ("paused", "from_start"),
    [
        pytest.param(SoundHeld(0), True, id="nothing-heard"),
        pytest.param(SoundHeld(1200), False, id="words-heard"),
        pytest.param(None, False, id="cannot-tell"),
    ],
)
@on_an_event_loop
async def test_a_resume_starts_the_sentence_again_only_when_nothing_was_heard(
    paused: SoundPause, *, from_start: bool
) -> None:
    browser = _HoldingBrowser(paused)
    _heard_part, voice = await _held(browser, _sentence())

    await voice.resume()

    assert browser.resumed_from_start == [from_start]


@on_an_event_loop
async def test_a_refusal_nobody_heard_of_names_no_later_decisions_stop() -> None:
    async def speak(text: str, language: str) -> SpokenSound:
        del text, language
        raise SignInAgainError

    voice = TalkVoice(speak, _HoldingBrowser(None), "de")
    reported: list[TalkEvent] = []
    tell = told(reported.append, voice.take_refusal)
    # A sentence rendered ahead is refused, and its decision ends before its turn.
    with pytest.raises(VoiceRefused):
        await voice.render("Zwei.", language=None)

    for event in (
        SentenceStarted("Eins."),
        DecisionEnded(),
        SentenceRefused("Drei."),
        DecisionEnded(),
    ):
        tell(event)

    assert [
        event for event in reported if isinstance(event, ContractDecisionEnded)
    ] == [
        ContractDecisionEnded(DecisionEnd.SPOKE),
        ContractDecisionEnded(DecisionEnd.UNSPOKEN),
    ]
