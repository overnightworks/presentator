"""Speak and hear through the shared speech service, over its pinned client."""

from __future__ import annotations

import asyncio
import logging
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, assert_never

from logline import StepTimer
from pydantic import ValidationError
from speech_client import wire
from speech_client.health import UnexpectedStatus, fetch_health
from speech_client.hearing import (
    OPENING_SECONDS,
    Closed,
    HearingBounds,
    HearingOpening,
    NoToken,
    ReconnectFailed,
)
from speech_client.origin import check_origin
from speech_client.outcomes import (
    Busy,
    Cut,
    Malformed,
    OverCap,
    PastDeadline,
    Refused,
    Unreachable,
)
from speech_client.relay import AppEnded, BrowserLeft, HopClose, RuleBroken
from speech_client.speak import (
    Finished,
    SentenceMarks,
    SpeakingBounds,
    SpokenChunk,
    speak_stream,
)
from speech_client.utterances import (
    HearingCallbacks,
    Partial,
    ServiceFailed,
    SustainedVoice,
    TurnEnd,
    Utterance,
    UtteranceOutcome,
    hear_utterances,
)
from speech_client.wire import CallerTokens, Speech, VoiceId

from presentator.contracts.copresenter import (
    CoPresenterReadiness,
    CoPresenterUnavailableError,
    HearingTranscript,
    SessionEndedError,
    SpeechTokens,
    SpokenSound,
    SpokenWord,
    UnreadableTalkMessageError,
    VoiceChanged,
)
from presentator.contracts.words import LANGUAGES, Language

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence

    from speech_client.health import HealthOutcome
    from speech_client.hearing import Reconnected
    from speech_client.speak import MarkedStreamItem, StreamFailure

    from presentator.ports.copresenter import Hearing, HearingSocket

_LOGGER = logging.getLogger(__name__)
_HEARING_SESSION_EVENT: Final = "hearing_session.ended"
_HEARING_OPENING_EVENT: Final = "hearing_opening.ended"
_READINESS_FAILED_EVENT: Final = "speech_readiness.failed"

# These bound presentator's own resources and its patience in a live talk: a
# worker thread's life, one sentence's memory. They vary by no deployment.
_SPEAK_DEADLINE_SECONDS: Final = 30.0
_SPEAK_CAP_BYTES: Final = 8 * 1024 * 1024
_HEALTH_DEADLINE_SECONDS: Final = 5.0
_HEALTH_CAP_BYTES: Final = 64 * 1024
# About 43 s of the 24 kHz PCM16 input: what a hearing holds while the service
# opens or stops taking audio.
_HELD_LIMIT_BYTES: Final = 2 * 1024 * 1024
# Past any talk the operator gives.
_HEARING_DEADLINE_SECONDS: Final = 4 * 60 * 60.0


def one_speech_origin(given: str) -> str:
    """The origin, unchanged, once the client says its calls would accept it."""
    check_origin(given)
    return given


def voice_speaks(voice: VoiceId, language: Language) -> bool:
    """Whether the service's catalogue has `voice` speak `language`."""
    return any(spoken.value == language for spoken in wire.VOICES[voice].languages)


def _offered(tag: str) -> Language:
    """The offered language `tag` names; any other tag is a fault of its sender."""
    if tag in LANGUAGES:
        return tag
    message = f"{tag!r} is no offered language"
    raise ValueError(message)


class SpeechSpeaking:
    """Speak one sentence at the shared speech service."""

    def __init__(
        self,
        origin: str,
        *,
        voices: Mapping[Language, VoiceId],
        bounded_speak: Callable[..., Generator[MarkedStreamItem]] = speak_stream,
    ) -> None:
        """Keep the service's origin and the voice of each language."""
        self._origin = origin
        self._voices = voices
        self._bounded_speak = bounded_speak

    async def speak(
        self, text: str, language: str, tokens: SpeechTokens
    ) -> SpokenSound:
        """The sentence as one whole WAV, byte for byte, with the voice's marks."""
        spoken = _offered(language)
        with StepTimer(
            "speak.ended", _LOGGER, language=language, character_count=len(text)
        ) as step:
            try:
                outcome: SpokenSound | StreamFailure | None = await asyncio.to_thread(
                    self._streamed,
                    Speech(text, self._voices[spoken], language=wire.Language(spoken)),
                    CallerTokens(
                        workload_token=tokens.workload, person_token=tokens.person
                    ),
                )
            # Start refuses a voice outside the catalogue, and the origin is
            # checked apart, so what the request can still refuse here is the
            # sentence.
            except ValidationError:
                outcome = None
            sound = _sound_of(outcome, step)
        if sound is None:
            raise CoPresenterUnavailableError
        return sound

    def _streamed(
        self, speech: Speech, tokens: CallerTokens
    ) -> SpokenSound | StreamFailure:
        """Speak and read the event stream to its end; blocks, so off the loop."""
        service = SpeakingBounds(
            self._origin, _SPEAK_DEADLINE_SECONDS, _SPEAK_CAP_BYTES
        )
        return _read_whole(
            self._bounded_speak(
                service, speech, tokens, stream_format=wire.StreamFormat.SSE
            )
        )


def _read_whole(
    items: Generator[MarkedStreamItem],
) -> SpokenSound | StreamFailure:
    """The stream as one sound, or the failure that ended it."""
    audio = bytearray()
    marks: list[SentenceMarks] = []
    seconds = 0.0
    failure: StreamFailure | None = None
    with closing(items):
        for item in items:
            match item:
                case SpokenChunk():
                    audio += item.wav
                case SentenceMarks():
                    marks.append(item)
                case Finished():
                    seconds = item.seconds
                case _:
                    failure = item
    if failure is not None:
        return failure
    return SpokenSound(
        wav=bytes(audio),
        seconds=seconds,
        words=_words_of(marks),
        words_proven=bool(marks) and all(one.words is not None for one in marks),
    )


def _words_of(marks: Sequence[SentenceMarks]) -> tuple[SpokenWord, ...] | None:
    """The words the voice sentences carried, in order, or None where none did."""
    words = tuple(
        SpokenWord(end_char=word.end_char, end_seconds=word.end)
        for sentence in marks
        for word in sentence.words or ()
    )
    return words or None


class SpeakFailure(StrEnum):
    """Why a `speak.ended` line is not `ok`: the closed set of its `reason` codes."""

    SENTENCE_UNSENDABLE = "sentence_unsendable"
    REFUSED = "refused"
    BUSY = "busy"
    CUT = "cut"
    PAST_DEADLINE = "past_deadline"
    OVER_CAP = "over_cap"
    MALFORMED = "malformed"
    UNREACHABLE = "unreachable"


def _sound_of(
    outcome: SpokenSound | StreamFailure | None, step: StepTimer
) -> SpokenSound | None:
    """The sound, or nothing after the step has recorded why there is none."""
    match outcome:
        case None:
            step.fail(SpeakFailure.SENTENCE_UNSENDABLE)
        case SpokenSound():
            step.add(audio_bytes=len(outcome.wav))
            return outcome
        case Refused():
            step.add(status=outcome.status, code=outcome.code.value)
            step.fail(SpeakFailure.REFUSED)
        case Busy():
            step.add(retry_after_s=outcome.wait.retry_after_seconds)
            step.refuse(SpeakFailure.BUSY)
        case Cut():
            step.fail(SpeakFailure.CUT)
        case PastDeadline():
            step.fail(SpeakFailure.PAST_DEADLINE)
        case OverCap():
            step.fail(SpeakFailure.OVER_CAP)
        case Malformed():
            step.fail(SpeakFailure.MALFORMED)
        case Unreachable():
            step.fail(SpeakFailure.UNREACHABLE)
        case _:
            assert_never(outcome)
    return None


class SpeechHearing:
    """Read the shared speech service's readiness and hear through it."""

    def __init__(
        self,
        origin: str,
        *,
        voices: Mapping[Language, VoiceId],
        bounded_health_fetch: Callable[..., HealthOutcome] = fetch_health,
        hearing_deadline_seconds: float = _HEARING_DEADLINE_SECONDS,
        opening_seconds: float = OPENING_SECONDS,
    ) -> None:
        """Keep the service's origin, the voices readiness asks after and the bounds."""
        self._origin = origin
        self._voices = voices
        self._bounded_health_fetch = bounded_health_fetch
        self._hearing_deadline_seconds = hearing_deadline_seconds
        self._opening_seconds = opening_seconds

    async def readiness(self) -> CoPresenterReadiness:
        """Say whether the service hears, or that a configured voice cannot speak."""
        outcome = await asyncio.to_thread(
            self._bounded_health_fetch,
            self._origin,
            deadline_seconds=_HEALTH_DEADLINE_SECONDS,
            cap_bytes=_HEALTH_CAP_BYTES,
        )
        health = _health_of(outcome)
        if health.hearing.ready and not all(
            _speaks(health, voice) for voice in self._voices.values()
        ):
            _LOGGER.warning(
                _READINESS_FAILED_EVENT,
                extra={"reason": ReadinessFailure.VOICE_UNREADY},
            )
            raise CoPresenterUnavailableError
        return CoPresenterReadiness(
            local_hearing_ready=health.hearing.ready,
        )

    async def relay(self, hearing: Hearing) -> None:
        """Relay the browser's audio to the service and its transcripts back."""
        unreadable: UnreadableTalkMessageError | None = None
        with StepTimer(_HEARING_SESSION_EVENT, _LOGGER) as session:
            try:
                hears = wire.Language(hearing.language)
            except ValueError:
                session.refuse(HearingFailure.UNKNOWN_LANGUAGE)
                await hearing.browser.close(HopClose.SERVICE_FAILED)
                return
            session.add(language=hears.value)
            openings = _Openings()
            try:
                outcome = await self._hear(hearing, hears, openings)
            # The caller's text handler broke a rule of the browser's messages; the
            # line is an info line like the hop's own rule breaks, and the caller
            # gets the error after the line is written.
            except UnreadableTalkMessageError as error:
                openings.end(
                    lambda opening: opening.refuse(HearingFailure.UNREADABLE_MESSAGE)
                )
                session.refuse(HearingFailure.UNREADABLE_MESSAGE)
                unreadable = error
            # The client leaves the browser socket to the app when the token source
            # raises, so the hearing ends here. The token read wrote its own line.
            except CoPresenterUnavailableError as unavailable:
                await _end_on_token_read(
                    hearing.browser, unavailable, openings, session
                )
                return
            except Exception as error:
                openings.end_raised(error)
                raise
            else:
                openings.end(lambda opening: _mark_ending(outcome, opening))
                _mark_ending(outcome, session)
            finally:
                openings.end_cancelled()
                session.add(openings=openings.count, utterances=openings.utterances)
        if unreadable is not None:
            raise unreadable

    async def _hear(
        self, hearing: Hearing, hears: wire.Language, openings: _Openings
    ) -> UtteranceOutcome:
        async def opening_tokens() -> CallerTokens:
            openings.begin()
            read = await hearing.tokens()
            return CallerTokens(workload_token=read.workload, person_token=read.person)

        return await hear_utterances(
            hearing.browser,
            HearingBounds(
                self._origin,
                self._hearing_deadline_seconds,
                _HELD_LIMIT_BYTES,
                opening_seconds=self._opening_seconds,
            ),
            HearingOpening(opening_tokens, _hearing_languages(hears)),
            _hearing_callbacks(openings, hearing),
        )

    async def refuse(
        self, browser: HearingSocket, unavailable: CoPresenterUnavailableError
    ) -> None:
        """Close the browser on a hearing its tokens could not be read for.

        A session that ended closes in order, as a sign-out does, so the overlay
        shows no fault word; anything else is a hearing the service cannot give.
        """
        await browser.close(_token_read_end(unavailable).close)


async def _end_on_token_read(
    browser: HearingSocket,
    unavailable: CoPresenterUnavailableError,
    openings: _Openings,
    session: StepTimer,
) -> None:
    """End the hearing whose tokens could not be read, and close the browser."""
    read_end = _token_read_end(unavailable)
    openings.end(read_end.mark)
    session.handled()
    read_end.mark(session)
    await browser.close(read_end.close)


class ReadinessFailure(StrEnum):
    """Why a `speech_readiness.failed` line was written: its `reason` codes."""

    VOICE_UNREADY = "voice_unready"
    UNEXPECTED_STATUS = "unexpected_status"
    MALFORMED = "malformed"
    OVER_CAP = "over_cap"
    PAST_DEADLINE = "past_deadline"
    CUT = "cut"
    UNREACHABLE = "unreachable"


_PLAIN_READINESS_FAILURES: Final = {
    Malformed: ReadinessFailure.MALFORMED,
    OverCap: ReadinessFailure.OVER_CAP,
    PastDeadline: ReadinessFailure.PAST_DEADLINE,
    Cut: ReadinessFailure.CUT,
    Unreachable: ReadinessFailure.UNREACHABLE,
}


def _health_of(outcome: HealthOutcome) -> wire.Health:
    match outcome:
        case wire.Health():
            return outcome
        case UnexpectedStatus():
            _LOGGER.warning(
                _READINESS_FAILED_EVENT,
                extra={
                    "reason": ReadinessFailure.UNEXPECTED_STATUS,
                    "status": outcome.status,
                },
            )
        case Malformed() | OverCap() | PastDeadline() | Cut() | Unreachable():
            _LOGGER.warning(
                _READINESS_FAILED_EVENT,
                extra={"reason": _PLAIN_READINESS_FAILURES[type(outcome)]},
            )
        case _:
            assert_never(outcome)
    raise CoPresenterUnavailableError


def _speaks(health: wire.Health, voice: VoiceId) -> bool:
    offered = health.speaking.voices.get(voice)
    return offered is not None and (offered.ready or health.speaking.ready)


def _hearing_languages(main: wire.Language) -> tuple[wire.Language, ...]:
    """The languages a hearing asks for: the main one first, then the other one."""
    return (main, *(code for code in wire.Language if code is not main))


class HearingFailure(StrEnum):
    """Why a hearing line is not `ok`: the closed set of its `reason` codes."""

    UNKNOWN_LANGUAGE = "unknown_language"
    TOKENS_UNAVAILABLE = "tokens_unavailable"
    ATTEMPT_FAILED = "attempt_failed"
    REFUSED = "refused"
    SERVICE_FAILED = "service_failed"
    RULE_BROKEN = "rule_broken"
    BUSY = "busy"
    OVER_CAP = "over_cap"
    MALFORMED = "malformed"
    PAST_DEADLINE = "past_deadline"
    CUT = "cut"
    UNREACHABLE = "unreachable"
    SOURCE_EMPTY = "source_empty"
    RECONNECT_FAILED = "reconnect_failed"
    UNREADABLE_MESSAGE = "unreadable_message"


class HearingEnding(StrEnum):
    """How a hearing ended in order: the `ending` code of an `ok` line."""

    CLOSED = "closed"
    BROWSER_LEFT = "browser_left"
    APP_ENDED = "app_ended"


class _Openings:
    """The `hearing_opening.ended` line of each opening the hearing tries.

    An opening begins when the client asks for its tokens. The client reports no
    `session.created`, so an opening counts as open at the first thing the hearing
    hands over: a reopening's `Reconnected`, a first opening's first event. The
    client reopens only a session that opened, and announces each reopening that
    opens, so a next token request means the first opening was open and any later
    pending one failed. One still pending when the hearing ends ends as the
    hearing did. The session's line carries the hearing's failure, so an
    opening's is a warning.
    """

    def __init__(self) -> None:
        self.count = 0
        self.utterances = 0
        self._pending: StepTimer | None = None

    def begin(self) -> None:
        if self.count > 1:
            self.end(lambda opening: opening.fail(HearingFailure.ATTEMPT_FAILED))
        self.end(lambda _opening: None)
        self.count += 1
        self._pending = StepTimer(_HEARING_OPENING_EVENT, _LOGGER, attempt=self.count)

    def opened(self, **fields: str | int) -> None:
        if self._pending is not None:
            self._pending.add(**fields)
        self.end(lambda _opening: None)

    def end(self, mark: Callable[[StepTimer], None]) -> None:
        pending, self._pending = self._pending, None
        if pending is not None:
            mark(pending)
            pending.handled()
            pending.end()

    def end_raised(self, error: Exception) -> None:
        pending, self._pending = self._pending, None
        if pending is not None:
            pending.handled()
            pending.__exit__(type(error), error, error.__traceback__)

    def end_cancelled(self) -> None:
        pending, self._pending = self._pending, None
        if pending is not None:
            pending.end_cancelled()


class _LastingVoice:
    """The voice heard now: the items whose speech has lasted, by their id.

    Each unfinished item's text is kept, so a voice that has only just lasted
    says what was already heard of it. The voice stands until the last lasting
    item ends, or until the service reconnects and forgets them. A voice that
    stands is told again after every item that ends, one that never lasted
    included: the loop reads that item's line as the end of the one speaker's
    voice, and would take its next words for a new one.
    """

    def __init__(self, tell: Callable[[VoiceChanged], None]) -> None:
        self._tell = tell
        self._texts: dict[str, str] = {}
        # A dict keeps the order the items lasted in.
        self._lasting: dict[str, None] = {}

    def heard(self, item_id: str, text: str) -> None:
        self._texts[item_id] = text
        if item_id in self._lasting:
            self._changed()

    def lasted(self, item_id: str) -> None:
        self._lasting[item_id] = None
        self._changed()

    def ended(self, item_id: str) -> None:
        self._texts.pop(item_id, None)
        if self._lasting:
            self._lasting.pop(item_id, None)
            self._changed()

    def forget(self) -> None:
        self._texts.clear()
        if self._lasting:
            self._lasting.clear()
            self._changed()

    def _changed(self) -> None:
        if not self._lasting:
            self._tell(VoiceChanged(text=None))
            return
        texts = (self._texts.get(item_id, "") for item_id in self._lasting)
        self._tell(VoiceChanged(text=" ".join(filter(None, texts))))


def _lasting_speech_callback(
    openings: _Openings, voice: _LastingVoice | None
) -> Callable[[SustainedVoice], Awaitable[None]] | None:
    """The callback whose presence asks the service for lasting speech, or none."""
    if voice is None:
        return None

    # The client awaits the callback; it only notes what it is told.
    async def lasted(sustained: SustainedVoice) -> None:  # NOSONAR(S7503)
        openings.opened()
        voice.lasted(sustained.item_id)

    return lasted


def _hearing_callbacks(openings: _Openings, hearing: Hearing) -> HearingCallbacks:
    voice = None if hearing.voice is None else _LastingVoice(hearing.voice)
    heard = hearing.heard

    async def heard_utterance(utterance: Utterance) -> None:
        openings.opened()
        openings.utterances += 1
        await heard(
            HearingTranscript(
                text=utterance.text,
                final=True,
                language=_offered(utterance.language.value),
                traceparent=utterance.traceparent,
            )
        )

    async def heard_partial(partial: Partial) -> None:
        openings.opened()
        await heard(HearingTranscript(text=partial.text, final=False))
        if voice is not None:
            voice.heard(partial.item_id, partial.text)

    # The client awaits each callback; these only note what they are told.
    async def opened(event: object) -> None:  # NOSONAR(S7503)
        del event
        openings.opened()

    async def turn_ended(turn: TurnEnd) -> None:  # NOSONAR(S7503)
        openings.opened()
        if voice is not None:
            voice.ended(turn.item_id)

    async def reconnected(reopened: Reconnected) -> None:  # NOSONAR(S7503)
        openings.opened(
            cause=reopened.cause.value,
            unheard_ms=reopened.unheard_end_ms - reopened.unheard_start_ms,
        )
        if voice is not None:
            voice.forget()

    return HearingCallbacks(
        on_utterance=heard_utterance,
        ended=hearing.ended,
        on_partial=heard_partial,
        on_speech_started=opened,
        on_speech_sustained=_lasting_speech_callback(openings, voice),
        on_turn_ended=turn_ended,
        on_reconnected=reconnected,
        on_text=hearing.text,
    )


@dataclass(frozen=True, slots=True)
class _TokenReadEnd:
    """How a hearing its tokens could not be read for closes and is logged."""

    close: HopClose
    mark: Callable[[StepTimer], None]


def _token_read_end(unavailable: CoPresenterUnavailableError) -> _TokenReadEnd:
    if isinstance(unavailable, SessionEndedError):
        return _TokenReadEnd(HopClose.NORMAL, _ended_by_the_app)
    return _TokenReadEnd(HopClose.SERVICE_FAILED, _tokens_unavailable)


def _ended_by_the_app(step: StepTimer) -> None:
    step.add(ending=HearingEnding.APP_ENDED)


def _tokens_unavailable(step: StepTimer) -> None:
    step.fail(HearingFailure.TOKENS_UNAVAILABLE)


_IN_ORDER: Final = {
    Closed: HearingEnding.CLOSED,
    BrowserLeft: HearingEnding.BROWSER_LEFT,
    AppEnded: HearingEnding.APP_ENDED,
}
_PLAIN_FAILURES: Final = {
    OverCap: HearingFailure.OVER_CAP,
    Malformed: HearingFailure.MALFORMED,
    PastDeadline: HearingFailure.PAST_DEADLINE,
    Cut: HearingFailure.CUT,
    Unreachable: HearingFailure.UNREACHABLE,
    NoToken: HearingFailure.SOURCE_EMPTY,
    ReconnectFailed: HearingFailure.RECONNECT_FAILED,
}


def _mark_ending(outcome: UtteranceOutcome, step: StepTimer) -> None:
    """Record on `step` how the hearing ended: its ending, refusal or failure."""
    match outcome:
        case Closed() | BrowserLeft() | AppEnded():
            step.add(ending=_IN_ORDER[type(outcome)])
        case Refused():
            step.add(status=outcome.status, code=outcome.code.value)
            step.fail(HearingFailure.REFUSED)
        case ServiceFailed():
            step.add(code=outcome.code.value)
            step.fail(HearingFailure.SERVICE_FAILED)
        case RuleBroken():
            step.add(close=outcome.close.value)
            step.refuse(HearingFailure.RULE_BROKEN)
        case Busy():
            step.add(retry_after_s=outcome.wait.retry_after_seconds)
            step.refuse(HearingFailure.BUSY)
        case (
            OverCap()
            | Malformed()
            | PastDeadline()
            | Cut()
            | Unreachable()
            | NoToken()
            | ReconnectFailed()
        ):
            step.fail(_PLAIN_FAILURES[type(outcome)])
        case _:
            assert_never(outcome)
