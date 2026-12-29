"""Runs a talk through the client's voice loop: the model hears and answers."""

from __future__ import annotations

import asyncio
import contextvars
import time
from contextlib import aclosing
from dataclasses import dataclass
from functools import partial
from itertools import count
from typing import TYPE_CHECKING, Final, assert_never

import agents.voice as agents_voice
from agents.agent_file import load_agent
from agents.backend import TurnStopKind, TurnStopped
from agents.member import (
    PartialSpeech,
    PlaceEntry,
    SentenceTiming,
    WordEnd,
    code_points_heard,
    stop_times,
)
from agents.turn import FailureCode, RejectionCode, StopOutcome
from agents.voice.loop import run_voice_loop

from presentator.agent.backend import (
    COPRESENTER_AGENT_FILE,
    SHOW_SLIDE,
    RunSummary,
    SlideMoves,
    log_stopped,
    turn_person,
)
from presentator.contracts.copresenter import (
    AccessRefusal,
    AnswerStopReason,
    CoPresenterUnavailableError,
    DecisionBegan,
    DecisionEnd,
    DecisionEnded,
    DecisionStopped,
    EchoDropped,
    HeardInTalk,
    HearingTranscript,
    HoldBegan,
    HoldEnded,
    HoldEnding,
    RetryAfter,
    SessionEndedError,
    ShownSlide,
    SignInAgainError,
    SoundHeld,
    SoundPlayedOut,
    SoundRefusedError,
    SpokenSentence,
    SpokenSound,
    VoiceChanged,
)

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Collection,
        Mapping,
    )

    from agents.agent_file import TurnRequest
    from agents.backend import AgentBackend, TurnEvent, TurnPerson
    from agents.member import SpokenLanguage
    from agents.voice import HearingEvent
    from webauth.oidc import OidcRelyingParty

    from presentator.contracts.copresenter import TalkEvent
    from presentator.contracts.words import Language
    from presentator.ports.copresenter import (
        AskLimiter,
        AskTicket,
        Talk,
        TalkBrowser,
    )

# The lines' labels are the model's own view of the talk, never a person's name.
_PLACE_KIND: Final = "talk"
_SPEAKER: Final = "speaker"
# A slide's line is no one's words, so it never carries the speaker's name.
_DECK: Final = "deck"
_LEASE_DETAIL: Final = "ask_lease"
_ACCESS_DETAIL: Final = "person_access"
_SIGN_IN_DETAIL: Final = "sign_in_again"
_SESSION_DETAIL: Final = "session_ended"
# The stops of the person's groups that name their reason, by their log label.
_ACCESS_REASONS: Final[Mapping[str | None, AnswerStopReason]] = {
    _SIGN_IN_DETAIL: AnswerStopReason.SIGN_IN_AGAIN,
    _SESSION_DETAIL: AnswerStopReason.SESSION_ENDED,
}
# A held sentence with less than this left plays to its end.
_PLAY_OUT_BOUND_MS: Final = 1000
_REASONS: Final = {
    StopOutcome.NOT_ENABLED: AnswerStopReason.NOT_ENABLED,
    StopOutcome.BUSY: AnswerStopReason.BUSY,
    StopOutcome.BUDGET_SPENT: AnswerStopReason.BUDGET_SPENT,
    StopOutcome.UNAVAILABLE: None,
}


class TalkLease:
    """The session's ask lease for one talk: held from a decision's turn to its end.

    A hold decision belongs to the answer that holds the lease, so its turn takes
    no second one. It holds at most one ticket. The release of an ended decision's
    ticket runs on its own, so the loop's synchronous report can start it; the
    next take and the close wait for it.
    """

    def __init__(self, limiter: AskLimiter, session_id: str) -> None:
        """Take the session's lease from this limiter."""
        self._limiter = limiter
        self._session_id = session_id
        self._ticket: AskTicket | None = None
        self._taken_in = contextvars.copy_context()
        self._releasing: asyncio.Task[None] | None = None

    async def take(self) -> None:
        """Hold the lease for a decision's turn.

        Raises TurnStopped when another holder has it or the store does not answer.
        """
        await self._released()
        if self._ticket is not None:
            return
        try:
            admitted = await self._limiter.admit(self._session_id)
        except CoPresenterUnavailableError:
            raise TurnStopped(
                TurnStopKind.FAILED,
                FailureCode.PROVIDER_UNAVAILABLE,
                detail=_LEASE_DETAIL,
            ) from None
        if isinstance(admitted, RetryAfter):
            raise TurnStopped(
                TurnStopKind.REFUSED,
                RejectionCode.BUSY,
                retry_after_s=admitted.seconds,
                detail=_LEASE_DETAIL,
            )
        self._ticket = admitted
        self._taken_in = contextvars.copy_context()

    def end_span(self) -> None:
        """Free the lease a decision held; one it was refused holds nothing."""
        ticket, self._ticket = self._ticket, None
        if ticket is not None:
            # The release logs in the trace the lease was taken in, not the one
            # of whatever reported the decision's end.
            self._releasing = asyncio.create_task(
                ticket.release(), context=self._taken_in
            )

    async def close(self) -> None:
        """Free the lease whatever ended the talk; a cancelled caller still frees it."""
        self.end_span()
        await self._released()

    async def _released(self) -> None:
        """Wait for the release; a cancelled waiter leaves it running."""
        if self._releasing is not None:
            await asyncio.shield(self._releasing)
            self._releasing = None


class LeasedBackend:
    """The gateway backend with the talk's lease and its logs around each turn."""

    def __init__(
        self,
        gateway: AgentBackend,
        lease: TalkLease,
        show_slide: Callable[[int], None],
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Run turns on this gateway, each under the talk's lease."""
        self._gateway = gateway
        self._lease = lease
        self._show_slide = show_slide
        self._monotonic = monotonic

    async def run(
        self, request: TurnRequest, person: TurnPerson
    ) -> AsyncGenerator[TurnEvent]:
        """Stream a turn the lease admits; a refusal is a stopped turn."""
        await self._lease.take()
        summary = RunSummary(self._monotonic)
        moves = SlideMoves()
        try:
            async with aclosing(self._gateway.run(request, person)) as events:
                async for event in events:
                    summary.note(event)
                    if (number := moves.moved(event)) is not None:
                        summary.note_move()
                        self._show_slide(number)
                    yield event
            summary.note_end()
        except TurnStopped as stopped:
            summary.note_stop(stopped)
            log_stopped(stopped)
            raise
        except Exception as failure:
            summary.note_failure(failure)
            raise
        finally:
            summary.log()


def _name_of(item_id: str | None, names: Mapping[str, str]) -> str:
    """The name of the voice of `item_id`: its own, else the first no voice holds."""
    if item_id is not None and item_id in names:
        return names[item_id]
    return _free_name(names.values())


def _free_name(taken: Collection[str]) -> str:
    labels = (_SPEAKER if n == 1 else f"{_SPEAKER} {n}" for n in count(1))
    return next(label for label in labels if label not in taken)


async def lines_of(heard: AsyncIterator[HeardInTalk]) -> AsyncGenerator[HearingEvent]:
    """The talk as the loop reads it.

    Each finished line, an act line for each new slide and the partial speech
    whenever the lasting voices change. The loop keys a voice on its name, and a
    line ends the voice of its name, so voices heard at once never share one.
    """
    shown: int | None = None
    seq = 0
    names: dict[str, str] = {}
    async for item in heard:
        match item:
            case HearingTranscript():
                seq += 1
                yield PlaceEntry(
                    seq=seq,
                    kind=_PLACE_KIND,
                    name=_name_of(item.voice_item, names),
                    text=item.text,
                    own=False,
                    spoken=True,
                    language=item.language,
                    traceparent=item.traceparent,
                )
            case ShownSlide() if item.number != shown:
                seq += 1
                shown = item.number
                yield PlaceEntry(
                    seq=seq,
                    kind=_PLACE_KIND,
                    name=_DECK,
                    text=f"The deck shows slide {item.number}.",
                    own=False,
                    act=True,
                    traceparent=None,
                )
            case ShownSlide():
                continue
            case VoiceChanged():
                # A new voice takes no name one held until now: the loop has not
                # heard that one end.
                held = dict(names)
                for voice in item.voices:
                    held[voice.item_id] = _name_of(voice.item_id, held)
                names = {voice.item_id: held[voice.item_id] for voice in item.voices}
                yield agents_voice.PartialsChanged(
                    tuple(
                        PartialSpeech(name=names[voice.item_id], text=voice.text)
                        for voice in item.voices
                    )
                )
            case _:
                assert_never(item)


class TalkVoice(agents_voice.VoiceOut[SpokenSentence]):
    """The model's voice: the speech service speaks, the browser plays and holds."""

    def __init__(
        self,
        speak: Callable[[str, str], Awaitable[SpokenSound]],
        browser: TalkBrowser,
        controls_language: Language,
    ) -> None:
        """Speak with this function, play on this browser, default to this language."""
        self._speak = speak
        self._browser = browser
        self._controls_language = controls_language
        # The loop pauses only while a play runs, which names its sentence here.
        self._playing: SpokenSentence
        self._heard_nothing = False
        self._refused_for: AnswerStopReason | None = None

    async def render(
        self, sentence: str, *, language: SpokenLanguage | None
    ) -> SpokenSentence:
        """The sentence as sound; a speech outage ends the answer."""
        try:
            sound = await self._speak(sentence, language or self._controls_language)
        except CoPresenterUnavailableError as unavailable:
            self._refused_for = _reason_of(unavailable)
            raise agents_voice.VoiceRefused from None
        return SpokenSentence(text=sentence, sound=sound)

    def take_refusal(self) -> AnswerStopReason | None:
        """Why the person's tokens refused a sentence since the last take, if named."""
        reason, self._refused_for = self._refused_for, None
        return reason

    async def play(self, audio: SpokenSentence) -> None:
        """Play the sound and return when the browser says it ended."""
        self._playing = audio
        try:
            await self._browser.play(audio)
        except SoundRefusedError:
            raise agents_voice.VoiceRefused from None

    async def pause(self) -> int | None:
        """Hold the sound at its next word end; the code points heard by then."""
        sentence = self._playing
        timing = _timing_of(sentence)
        stops = stop_times(timing, bound_ms=_PLAY_OUT_BOUND_MS)
        paused = await self._browser.pause(
            stops_ms=stops.stops_ms, plays_out_from_ms=stops.plays_out_from_ms
        )
        match paused:
            case SoundHeld():
                heard = code_points_heard(timing, paused.at_ms)
            case SoundPlayedOut():
                heard = len(sentence.text)
            case None:
                heard = None
            case _:
                assert_never(paused)
        self._heard_nothing = heard == 0
        return heard

    async def resume(self) -> None:
        """Go on with the held sound; from its start when no word was heard."""
        self._browser.resume(from_start=self._heard_nothing)


def _reason_of(unavailable: CoPresenterUnavailableError) -> AnswerStopReason | None:
    """The reason a sentence that could not be spoken names; none for an outage."""
    match unavailable:
        case SignInAgainError():
            return AnswerStopReason.SIGN_IN_AGAIN
        case SessionEndedError():
            return AnswerStopReason.SESSION_ENDED
        case _:
            return None


def _timing_of(sentence: SpokenSentence) -> SentenceTiming:
    """What the loop's stop rules read of a finished sound."""
    sound = sentence.sound
    return SentenceTiming(
        sentence=sentence.text,
        word_ends=tuple(
            WordEnd(end_char=word.end_char, end_ms=word.end_ms)
            for word in sound.words or ()
        ),
        words_proven=sound.words_proven,
        length_ms=sound.length_ms,
    )


def _every_line(line: PlaceEntry, *, first_after_answer: bool) -> bool:
    """The model decides itself whether a line needs an answer."""
    del line, first_after_answer
    return True


@dataclass(slots=True)
class _Tally:
    """What one decision told of its sound, from the loop's events."""

    silent: bool = False
    spoke: bool = False
    refused: bool = False
    failed: bool = False

    def note(self, event: agents_voice.VoiceEvent) -> None:
        match event:
            case agents_voice.StayedSilent():
                self.silent = True
            case agents_voice.SentenceStarted():
                self.spoke = True
            case agents_voice.SentenceRefused():
                self.refused = True
            case agents_voice.DecisionFailed():
                self.failed = True
            case _:
                return

    def end(self, refusal: AnswerStopReason | None) -> DecisionEnded:
        """How the decision ended, and the tally cleared for the next one."""
        # A decision that spoke and then answered `[silent]` is no silent one.
        if self.refused:
            how = DecisionEnd.UNSPOKEN
        elif self.silent and not self.spoke and not self.failed:
            how = DecisionEnd.SILENT
        elif self.spoke:
            how = DecisionEnd.SPOKE
        else:
            how = DecisionEnd.NOTHING
        self.silent = self.spoke = self.refused = self.failed = False
        return DecisionEnded(how, refusal if how is DecisionEnd.UNSPOKEN else None)


@dataclass(slots=True)
class _Spans:
    """What is open of the loop's run: the answer's span and the hold on it."""

    report: Callable[[TalkEvent], None]
    answering: bool = False
    holding: bool = False

    def woke(self) -> None:
        """A decision inside an open span is a hold decision, not a new answer."""
        if not self.answering:
            self.answering = True
            self.report(DecisionBegan())

    def held(self) -> None:
        """A hold that stands again after a voided choice is the same hold."""
        if not self.holding:
            self.holding = True
            self.report(HoldBegan())

    def hold_ended(self, ending: HoldEnding) -> None:
        self.holding = False
        self.report(HoldEnded(ending))

    def ended(self, decision: DecisionEnded) -> None:
        self.answering = False
        self.report(decision)


def told(
    report: Callable[[TalkEvent], None],
    take_refusal: Callable[[], AnswerStopReason | None],
) -> Callable[[agents_voice.VoiceEvent], None]:
    """The loop's events as the route's records; the others tell it nothing."""
    tally = _Tally()
    spans = _Spans(report)

    def tell(event: agents_voice.VoiceEvent) -> None:
        tally.note(event)
        match event:
            case agents_voice.Woke():
                spans.woke()
            case agents_voice.Held():
                spans.held()
            case agents_voice.HoldEnded():
                spans.hold_ended(HoldEnding(event.ending.value))
            case agents_voice.DecisionFailed():
                report(
                    DecisionStopped(
                        reason=_ACCESS_REASONS.get(
                            event.detail, _REASONS[event.outcome]
                        ),
                        retry_after_s=event.retry_after_s,
                    )
                )
            case agents_voice.DecisionEnded():
                spans.ended(tally.end(take_refusal()))
            case agents_voice.EchoDropped():
                report(EchoDropped())
            case _:
                return

    return tell


class VoiceLoopTalks:
    """Runs each talk through the voice loop over the gateway."""

    def __init__(self, gateway: AgentBackend, relying_party: OidcRelyingParty) -> None:
        """Run turns on this backend, for this relying party's people."""
        self._gateway = gateway
        self._relying_party = relying_party
        self._agent = load_agent(COPRESENTER_AGENT_FILE, [SHOW_SLIDE.declaration])

    async def run(self, talk: Talk) -> None:
        """Hear and answer until the hearing ends; the lease is free when it returns."""
        lease = TalkLease(talk.limiter, talk.session_id)
        voice = TalkVoice(talk.speak, talk.browser, talk.controls_language)
        report = told(talk.report, voice.take_refusal)

        def reported(event: agents_voice.VoiceEvent) -> None:
            if isinstance(event, agents_voice.DecisionEnded):
                lease.end_span()
            report(event)

        try:
            await run_voice_loop(
                self._agent,
                LeasedBackend(self._gateway, lease, talk.browser.show_slide),
                turn_person(
                    self._relying_party,
                    subject=talk.subject,
                    role=talk.role,
                    groups=partial(_groups_of, talk),
                ),
                lines_of(talk.hearing),
                voice,
                wakes=_every_line,
                context=talk.context,
                report=reported,
            )
        finally:
            await lease.close()


async def _groups_of(talk: Talk) -> frozenset[str]:
    """The person's groups now; a refusal or an unreadable store stops the turn."""
    try:
        groups = await talk.groups()
    except CoPresenterUnavailableError:
        raise _person_access_failed(_ACCESS_DETAIL) from None
    match groups:
        case frozenset():
            return groups
        case AccessRefusal.SIGN_IN_AGAIN:
            raise _person_access_failed(_SIGN_IN_DETAIL)
        case AccessRefusal.SESSION_ENDED:
            raise _person_access_failed(_SESSION_DETAIL)
        case AccessRefusal.ISSUER_UNAVAILABLE:
            raise _person_access_failed(_ACCESS_DETAIL)
        case _:
            assert_never(groups)


def _person_access_failed(detail: str) -> TurnStopped:
    return TurnStopped(
        TurnStopKind.FAILED, FailureCode.PROVIDER_UNAVAILABLE, detail=detail
    )
