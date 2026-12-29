"""How the hearing adapter turns the service's events into the transcripts shown."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import pytest
from logline.testing import captured
from speech_client import realtime_wire, wire
from speech_client.relay import HOP_FRAME_BYTES, HopClose
from speech_client.testing import (
    Close,
    Say,
    SessionAnswer,
    UpgradeAsked,
    wait_until,
)

from presentator.adapters.speech import SpeechHearing
from presentator.contracts.copresenter import (
    CoPresenterUnavailableError,
    HearingTranscript,
    SpeechTokens,
    VoiceChanged,
)
from presentator.contracts.words import LANGUAGES, Language
from presentator.ports.copresenter import Hearing
from tests.support.instance_settings import the_speech_voices
from tests.support.speech_answers import (
    AN_ITEM,
    DRAINING,
    a_completed,
    a_delta,
    a_failed_item,
    a_lasting,
    a_speech_service,
    a_started,
    an_error_event,
    busy_at_the_upgrade,
    sending,
    voices_heard,
)

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import Mapping

    from speech_client.testing import FakeSpeechService, RefusalAnswer


@dataclass
class MintedTokens:
    """A token source that mints a new pair per call, or fails on one call."""

    failing_call: int | None = None
    fails_with: type[Exception] = CoPresenterUnavailableError
    calls: int = 0

    async def __call__(self) -> SpeechTokens:
        self.calls += 1
        if self.calls == self.failing_call:
            raise self.fails_with
        return self.pair(self.calls)

    @staticmethod
    def pair(call: int) -> SpeechTokens:
        return SpeechTokens(
            person=f"person-token-{call}", workload=f"workload-token-{call}"
        )


@dataclass
class ASilentBrowser:
    """A browser socket that sends its queued frames, then nothing.

    It keeps the code it was closed with.
    """

    closed_with: list[int] = field(default_factory=list[int])
    sends: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    async def receive(self) -> Mapping[str, object]:
        if self.sends:
            return self.sends.pop(0)
        await asyncio.Future()
        raise AssertionError

    async def close(self, code: int) -> None:
        self.closed_with.append(code)


async def _heard_through(
    *answers: SessionAnswer | RefusalAnswer,
    browser: ASilentBrowser | None = None,
    tokens: MintedTokens | None = None,
    fake: FakeSpeechService | None = None,
) -> tuple[list[HearingTranscript], ASilentBrowser]:
    fake = fake or a_speech_service(*answers)
    browser = browser or ASilentBrowser()
    transcripts: list[HearingTranscript] = []

    async def heard(transcript: HearingTranscript) -> None:
        transcripts.append(transcript)

    with fake:
        await SpeechHearing(fake.origin, voices=the_speech_voices()).relay(
            Hearing(
                browser=browser,
                language="de",
                tokens=tokens or MintedTokens(),
                ended=asyncio.Event(),
                heard=heard,
            )
        )
    return transcripts, browser


def _interim(text: str) -> HearingTranscript:
    return HearingTranscript(text=text, final=False)


def _final(
    text: str, language: Language = "de", *, voice_item: str | None = None
) -> HearingTranscript:
    return HearingTranscript(
        text=text, final=True, language=language, voice_item=voice_item
    )


def test_deltas_grow_per_item_and_the_completed_text_replaces_them() -> None:
    events = (
        a_delta("Gu", item="one"),
        a_delta("Ha", item="two"),
        a_delta("ten", item="one"),
        a_delta("llo", item="two"),
        a_completed("Guten Tag.", item="one"),
        a_completed("Hallo.", item="two"),
    )

    transcripts, browser = asyncio.run(_heard_through(sending(*events)))

    assert transcripts == [
        _interim("Gu"),
        _interim("Ha"),
        _interim("Guten"),
        _interim("Hallo"),
        _final("Guten Tag."),
        _final("Hallo."),
    ]
    assert browser.closed_with == [HopClose.NORMAL]


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_a_completed_transcript_carries_the_language_the_hearing_decoded_it_in(
    language: Language,
) -> None:
    events = (
        a_delta("Hello"),
        a_completed("Hello there.", language=wire.Language(language)),
    )

    transcripts, _browser = asyncio.run(_heard_through(sending(*events)))

    assert transcripts == [_interim("Hello"), _final("Hello there.", language)]


def test_an_empty_completed_sends_nothing_and_clears_the_item_for_its_next_delta() -> (
    None
):
    events = (a_delta("Ha"), a_completed(""), a_delta("Neu"), a_completed("Neu."))

    transcripts, _browser = asyncio.run(_heard_through(sending(*events)))

    assert transcripts == [_interim("Ha"), _interim("Neu"), _final("Neu.")]


def test_session_and_turn_events_are_skipped() -> None:
    session = realtime_wire.TranscriptionSession(type="transcription")
    events = (
        realtime_wire.SessionUpdated(session=session),
        realtime_wire.SpeechStarted(audio_start_ms=0, item_id=AN_ITEM),
        realtime_wire.SpeechStopped(audio_end_ms=1, item_id=AN_ITEM),
        realtime_wire.AudioCommitted(item_id=AN_ITEM, previous_item_id=None),
        realtime_wire.ItemCreated(
            previous_item_id=None, item=realtime_wire.UserMessageItem(id=AN_ITEM)
        ),
        a_completed("Ein Wort."),
    )

    transcripts, _browser = asyncio.run(_heard_through(sending(*events)))

    assert transcripts == [_final("Ein Wort.")]


@pytest.mark.parametrize("event", [a_failed_item(), an_error_event()], ids=type)
def test_a_failed_item_or_error_event_ends_the_hearing_as_a_service_failure(
    event: realtime_wire.ServerEvent,
) -> None:
    transcripts, browser = asyncio.run(
        _heard_through(sending(a_delta("Ha"), event, a_delta("never shown")))
    )

    assert transcripts == [_interim("Ha")]
    assert browser.closed_with == [HopClose.SERVICE_FAILED]


@pytest.mark.parametrize(
    ("frame", "close"),
    [
        ({"type": "websocket.receive", "text": "not pcm"}, HopClose.TEXT_FRAME),
        (
            {"type": "websocket.receive", "bytes": b"\0" * (HOP_FRAME_BYTES + 1)},
            HopClose.FRAME_TOO_LARGE,
        ),
    ],
    ids=["text-frame", "oversize-frame"],
)
def test_a_frame_that_breaks_the_hop_rules_closes_the_browser_with_one_warning(
    frame: dict[str, object],
    close: HopClose,
) -> None:
    browser = ASilentBrowser(sends=[frame])

    with captured("test") as logged:
        asyncio.run(_heard_through(browser=browser))

    assert browser.closed_with == [close]
    (session,) = logged.events("hearing_session.ended")
    assert (
        session["outcome"],
        session["reason"],
        session["close"],
        session["language"],
    ) == ("refused", "rule_broken", close.value, "de")


class _CallerFaultError(Exception):
    pass


def test_a_fault_of_the_caller_passes_through_and_closes_the_service_side() -> None:
    fake = a_speech_service(SessionAnswer(Say(a_delta("Ha"))))

    async def scenario() -> list[bool]:
        async def heard(transcript: HearingTranscript) -> None:
            del transcript
            raise _CallerFaultError

        with fake:
            hearing = SpeechHearing(fake.origin, voices=the_speech_voices())
            relaying = hearing.relay(
                Hearing(
                    browser=ASilentBrowser(),
                    language="de",
                    tokens=MintedTokens(),
                    ended=asyncio.Event(),
                    heard=heard,
                )
            )
            with pytest.raises(_CallerFaultError):
                await relaying
            await asyncio.to_thread(
                wait_until,
                lambda: fake.sessions and all(one.closed for one in fake.sessions),
            )
            return [one.closed for one in fake.sessions]

    assert asyncio.run(scenario()) == [True]


def test_a_fault_of_the_token_source_fails_the_pending_opening_and_passes_through() -> (
    None
):
    tokens = MintedTokens(failing_call=1, fails_with=_CallerFaultError)
    hearing = _heard_through(sending(a_completed("Nie gehört.")), tokens=tokens)

    with captured("test") as logged, pytest.raises(_CallerFaultError):
        asyncio.run(hearing)

    (opening,) = logged.events("hearing_opening.ended")
    assert (opening["outcome"], opening["error_type"]) == (
        "failed",
        _CallerFaultError.__name__,
    )
    (session,) = logged.events("hearing_session.ended")
    assert session["outcome"] == "failed"


def _presented(upgrade: UpgradeAsked) -> tuple[str, str]:
    headers = upgrade.headers
    return headers[wire.WORKLOAD_TOKEN_HEADER.lower()], headers[
        wire.AUTHORIZATION_HEADER.lower()
    ].removeprefix("Bearer ")


def test_each_opening_presents_the_tokens_its_source_minted_for_it() -> None:
    fake = a_speech_service(DRAINING, DRAINING, sending(a_completed("Wieder da.")))
    tokens = MintedTokens()

    transcripts, browser = asyncio.run(_heard_through(tokens=tokens, fake=fake))

    assert transcripts == [_final("Wieder da.")]
    assert browser.closed_with == [HopClose.NORMAL]
    assert [_presented(upgrade) for upgrade in fake.upgrades] == [
        (minted.workload, minted.person) for minted in map(MintedTokens.pair, (1, 2, 3))
    ]


def test_a_hearing_writes_one_session_line_and_one_line_per_opening() -> None:
    with captured("test") as logged:
        asyncio.run(_heard_through(DRAINING, sending(a_completed("Wieder da."))))

    (session,) = logged.events("hearing_session.ended")
    assert (
        session["outcome"],
        session["ending"],
        session["openings"],
        session["utterances"],
    ) == ("ok", "closed", 2, 1)
    assert isinstance(session["duration_ms"], int | float)
    openings = logged.events("hearing_opening.ended")
    assert [(line["attempt"], line["outcome"]) for line in openings] == [
        (1, "ok"),
        (2, "ok"),
    ]
    assert (openings[1]["cause"], openings[1]["level"]) == ("drain", "info")
    assert "Wieder da." not in logged.text()


def test_a_hearing_the_service_never_reopens_fails_after_each_attempt_fails() -> None:
    with captured("test") as logged:
        transcripts, browser = asyncio.run(
            _heard_through(DRAINING, busy_at_the_upgrade())
        )

    assert transcripts == []
    assert browser.closed_with == [HopClose.SERVICE_FAILED]
    openings = logged.events("hearing_opening.ended")
    assert openings[0]["outcome"] == "ok"
    assert {(line["reason"], line["level"]) for line in openings[1:-1]} == {
        ("attempt_failed", "warning")
    }
    assert (openings[-1]["reason"], openings[-1]["level"]) == (
        "reconnect_failed",
        "warning",
    )
    (session,) = logged.events("hearing_session.ended")
    assert (
        session["outcome"],
        session["reason"],
        session["level"],
        session["openings"],
    ) == ("failed", "reconnect_failed", "error", len(openings))


@pytest.mark.parametrize("failing_call", [1, 2], ids=["first-opening", "reopening"])
def test_tokens_that_cannot_be_read_end_the_hearing_as_a_service_failure(
    failing_call: int,
) -> None:
    fake = a_speech_service(DRAINING, sending(a_completed("Nie gehört.")))

    with captured("test") as logged:
        transcripts, browser = asyncio.run(
            _heard_through(tokens=MintedTokens(failing_call=failing_call), fake=fake)
        )

    assert transcripts == []
    assert browser.closed_with == [HopClose.SERVICE_FAILED]
    assert len(fake.upgrades) == failing_call - 1
    (session,) = logged.events("hearing_session.ended")
    assert (session["outcome"], session["reason"], session["level"]) == (
        "failed",
        "tokens_unavailable",
        "warning",
    )
    for minted in map(MintedTokens.pair, (1, 2)):
        assert minted.person not in logged.text()
        assert minted.workload not in logged.text()


async def _voices_through(
    *answers: SessionAnswer,
) -> list[VoiceChanged | HearingTranscript]:
    """What a talk's hearing gives, voice changes and finished lines, in order."""
    fake = a_speech_service(*answers)
    given: list[VoiceChanged | HearingTranscript] = []

    async def heard(transcript: HearingTranscript) -> None:
        if transcript.final:
            given.append(transcript)

    with fake:
        await SpeechHearing(fake.origin, voices=the_speech_voices()).relay(
            Hearing(
                browser=ASilentBrowser(),
                language="de",
                tokens=MintedTokens(),
                ended=asyncio.Event(),
                heard=heard,
                voice=given.append,
            )
        )
    return given


_NOBODY: Final = voices_heard({})


@pytest.mark.parametrize(
    ("events", "given"),
    [
        pytest.param(
            (a_started(), a_delta("Mm"), a_completed("Mm.")),
            [_final("Mm.")],
            id="a voice too short is only its line",
        ),
        pytest.param(
            (a_started(), a_lasting(), a_delta("Gu"), a_completed("Gut.")),
            [
                voices_heard({AN_ITEM: ""}),
                voices_heard({AN_ITEM: "Gu"}),
                _final("Gut.", voice_item=AN_ITEM),
                _NOBODY,
            ],
            id="a lasting voice says what it has said",
        ),
        pytest.param(
            (a_started(), a_delta("Halt"), a_lasting(), a_completed("Halt.")),
            [
                voices_heard({AN_ITEM: "Halt"}),
                _final("Halt.", voice_item=AN_ITEM),
                _NOBODY,
            ],
            id="words heard before the voice lasted",
        ),
        pytest.param(
            (a_started(), a_lasting(), a_completed("")),
            [voices_heard({AN_ITEM: ""}), _NOBODY],
            id="a voice that said nothing",
        ),
        pytest.param(
            (
                a_started("one"),
                a_lasting("one"),
                a_started("two"),
                a_completed("Eins.", item="one"),
                a_completed("Zwei.", item="two"),
            ),
            [
                voices_heard({"one": ""}),
                _final("Eins.", voice_item="one"),
                _NOBODY,
                _final("Zwei."),
            ],
            id="lasting then short",
        ),
        pytest.param(
            (
                a_started("one"),
                a_started("two"),
                a_lasting("two"),
                a_completed("Eins.", item="one"),
                a_completed("Zwei.", item="two"),
            ),
            [
                voices_heard({"two": ""}),
                _final("Eins."),
                _final("Zwei.", voice_item="two"),
                _NOBODY,
            ],
            id="short then lasting",
        ),
        pytest.param(
            (
                a_started("one"),
                a_lasting("one"),
                a_delta("Erst", item="one"),
                a_started("two"),
                a_lasting("two"),
                a_delta("dann", item="two"),
                a_completed("Erst.", item="one"),
                a_completed("Dann.", item="two"),
            ),
            [
                voices_heard({"one": ""}),
                voices_heard({"one": "Erst"}),
                voices_heard({"one": "Erst", "two": ""}),
                voices_heard({"one": "Erst", "two": "dann"}),
                _final("Erst.", voice_item="one"),
                voices_heard({"two": "dann"}),
                _final("Dann.", voice_item="two"),
                _NOBODY,
            ],
            id="both lasting",
        ),
    ],
)
def test_the_voice_stands_until_the_last_lasting_item_ends(
    events: tuple[realtime_wire.ServerEvent, ...],
    given: list[VoiceChanged | HearingTranscript],
) -> None:
    assert asyncio.run(_voices_through(sending(*events))) == given


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            (a_started(), a_lasting()),
            [voices_heard({AN_ITEM: ""}), _NOBODY],
            id="a lasting voice",
        ),
        pytest.param((a_started(),), [], id="a voice too short"),
    ],
)
def test_a_reconnect_ends_the_lasting_voice(
    before: tuple[realtime_wire.ServerEvent, ...], after: list[VoiceChanged]
) -> None:
    drained = SessionAnswer(Say(*before), Close(wire.DRAIN_CLOSE_CODE))

    given = asyncio.run(_voices_through(drained, sending(a_completed("Wieder da."))))

    assert given == [*after, _final("Wieder da.")]


@pytest.mark.parametrize("listens", [False, True], ids=["ask path", "talk"])
def test_only_a_hearing_that_listens_for_voices_asks_for_lasting_speech(
    *, listens: bool
) -> None:
    fake = a_speech_service(sending(a_completed("Ja.")))

    async def hear() -> None:
        async def heard(transcript: HearingTranscript) -> None:
            del transcript

        def voice(change: VoiceChanged) -> None:
            del change

        with fake:
            await SpeechHearing(fake.origin, voices=the_speech_voices()).relay(
                Hearing(
                    browser=ASilentBrowser(),
                    language="de",
                    tokens=MintedTokens(),
                    ended=asyncio.Event(),
                    heard=heard,
                    voice=voice if listens else None,
                )
            )

    asyncio.run(hear())

    (session,) = fake.sessions
    assert ("sustain" in str(session.frames[0])) is listens
