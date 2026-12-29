"""Provider-neutral values carried by the authenticated co-presenter path."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum, StrEnum, auto
from typing import Final, assert_never

from presentator.contracts.decks import Deck, Source
from presentator.contracts.models import Role
from presentator.contracts.words import Language


class CoPresenterUnavailableError(RuntimeError):
    """The private service or the gateway refused or could not satisfy an operation."""

    def __str__(self) -> str:
        """Keep the expected failure provider-neutral."""
        return "co-presenter unavailable"


class NotEnabledError(CoPresenterUnavailableError):
    """The gateway does not answer this person: they are not enabled for it."""


class GatewayBusyError(CoPresenterUnavailableError):
    """The gateway is busy now, and may name the seconds to wait before asking again."""

    def __init__(self, retry_after_s: int | None) -> None:
        """Carry the wait the gateway named, or none."""
        super().__init__()
        self.retry_after_s = retry_after_s


class BudgetSpentError(CoPresenterUnavailableError):
    """The person's gateway budget is spent; no outage."""


class SessionEndedError(CoPresenterUnavailableError):
    """The person's session ended while the co-presenter read its tokens; no outage."""


class SignInAgainError(CoPresenterUnavailableError):
    """The issuer refused the person's refresh: they sign in again; no outage."""


class SoundRefusedError(Exception):
    """The browser could not play a sound; the answer ends and the talk goes on."""


class UnreadableTalkMessageError(ValueError):
    """A text frame of the talk socket is none the route reads; the talk ends."""


class AnswerStopReason(StrEnum):
    """The reason an `error` event or frame names, as the overlay reads it."""

    NOT_ENABLED = "not-enabled"
    BUSY = "busy"
    BUDGET_SPENT = "budget-spent"
    SESSION_ENDED = "session-ended"
    SIGN_IN_AGAIN = "sign-in-again"


class AccessRefusal(Enum):
    """Why a session yields no groups to answer a question for."""

    SIGN_IN_AGAIN = auto()
    SESSION_ENDED = auto()
    ISSUER_UNAVAILABLE = auto()


def access_error(refusal: AccessRefusal) -> CoPresenterUnavailableError:
    """The error that tells this refusal of the person's tokens or groups."""
    match refusal:
        case AccessRefusal.SIGN_IN_AGAIN:
            return SignInAgainError()
        case AccessRefusal.SESSION_ENDED:
            return SessionEndedError()
        case AccessRefusal.ISSUER_UNAVAILABLE:
            return CoPresenterUnavailableError()
        case _:
            assert_never(refusal)


def stop_reason_of(unavailable: CoPresenterUnavailableError) -> AnswerStopReason | None:
    """The reason an unreadable token or group names; none for an outage."""
    match unavailable:
        case SignInAgainError():
            return AnswerStopReason.SIGN_IN_AGAIN
        case SessionEndedError():
            return AnswerStopReason.SESSION_ENDED
        case _:
            return None


@dataclass(frozen=True, slots=True, kw_only=True)
class AskingPerson:
    """The signed-in person who asks: their account, their role and their groups now."""

    subject: str
    role: Role
    groups: frozenset[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class SpeechTokens:
    """The two tokens one use of the speech service carries; never shown."""

    person: str = field(repr=False)
    workload: str = field(repr=False)


type SpeechTokenSource = Callable[[], Awaitable[SpeechTokens]]
"""Reads the tokens one opening of the speech service presents, fresh each call.

Raises CoPresenterUnavailableError when they cannot be had.
"""


type TokenReadFailed = Callable[[CoPresenterUnavailableError], None]
"""Told why a hearing's tokens could not be read, before the hearing ends on it.

A later read of a hearing runs under the service's opening bound, so it must not wait.
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class AskedDeck:
    """A built deck its asker owns, with the source that carries it."""

    deck: Deck
    source: Source


@dataclass(frozen=True, slots=True, kw_only=True)
class Question:
    """What a person asked while showing one slide, and the language to answer in."""

    said: str
    slide: int
    language: Language


BUSY_RETRY_SECONDS: Final = 1
# How long a stopping pod lets a decision on the talk socket run before it cuts
# it, when no setting names another. The pod's grace period ends the process, so
# the limit stays below it.
TALK_DRAIN_SECONDS: Final = 20.0


@dataclass(frozen=True, slots=True)
class RetryAfter:
    """A refused question and the whole seconds until it may be asked again."""

    seconds: int


@dataclass(frozen=True, slots=True, kw_only=True)
class CoPresenterReadiness:
    """The readiness facts the repository overlay consumes."""

    local_hearing_ready: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class AnswerText:
    """One incremental answer fragment."""

    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Sentence:
    """One complete answer sentence."""

    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SpokenWord:
    """Where a word of a spoken sentence ends.

    `end_char` counts the sentence's code points, exclusive; `end_seconds` count
    from the sound's first sample.
    """

    end_char: int
    end_seconds: float

    @property
    def end_ms(self) -> int:
        """Where the word ends, to the nearest millisecond."""
        return round(self.end_seconds * 1000)


@dataclass(frozen=True, slots=True, kw_only=True)
class SpokenSound:
    """One sentence as speech gave it: the whole WAV and how long it plays.

    `words` are the voice's word marks as they came, or None where it gives
    none; text no word covers has no proven time. `words_proven` says that
    marks came and every voice sentence had its words, so a list that covers
    only part of the sound never reads as a complete one.
    """

    wav: bytes
    seconds: float
    words: tuple[SpokenWord, ...] | None
    words_proven: bool

    @property
    def length_ms(self) -> int:
        """How long the sound plays, to the nearest millisecond."""
        return round(self.seconds * 1000)


@dataclass(frozen=True, slots=True, kw_only=True)
class SpokenSentence:
    """One answer sentence as the talk's voice plays it."""

    text: str
    sound: SpokenSound


@dataclass(frozen=True, slots=True)
class SoundHeld:
    """The browser holds the sound this many milliseconds from its first sample."""

    at_ms: int


@dataclass(frozen=True, slots=True)
class SoundPlayedOut:
    """The sound to hold ran to its end instead."""


type SoundPause = SoundHeld | SoundPlayedOut | None
"""How a sound's pause came out; None where the browser cannot tell."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Audio:
    """The spoken WAV for one answer sentence."""

    text: str
    wav: bytes


@dataclass(frozen=True, slots=True, kw_only=True)
class Done:
    """The complete answer text."""

    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ShowSlide:
    """The model moved the shown deck to this 1-based slide."""

    number: int


type AnswerEvent = AnswerText | Sentence | Audio | Done | ShowSlide


@dataclass(frozen=True, slots=True, kw_only=True)
class HearingTranscript:
    """One interim or final transcript from private hearing.

    A final one carries the language its utterance was heard in, and the W3C
    `traceparent` of its turn when the service sent one: the browser asks under
    that trace, so the hearing's and the answer's lines share one `trace_id`.
    `voice_item` is the service's item id of the lasting voice a final one ends,
    and None for a voice too short to last.
    """

    text: str
    final: bool
    language: Language | None = None
    traceparent: str | None = None
    voice_item: str | None = None

    def __post_init__(self) -> None:
        """Refuse a final transcript that names no language."""
        if self.final and self.language is None:
            message = "a final transcript names its language"
            raise ValueError(message)


@dataclass(frozen=True, slots=True, kw_only=True)
class ShownSlide:
    """The browser shows this 1-based slide of the deck."""

    number: int


@dataclass(frozen=True, slots=True, kw_only=True)
class HeardVoice:
    """One voice that has lasted, by the service's item id, and its words so far."""

    item_id: str
    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class VoiceChanged:
    """The voices heard now, those that have lasted, in the order they did.

    A voice's `text` is empty while it has said no word yet; no voice once
    nobody speaks.
    """

    voices: tuple[HeardVoice, ...]


type HeardInTalk = HearingTranscript | ShownSlide | VoiceChanged
"""What a talk hears: a person's finished line, the slide the deck shows now, or
a change of the voice heard."""


@dataclass(frozen=True, slots=True)
class DecisionBegan:
    """A heard line woke the model; the answer's span begins."""


@dataclass(frozen=True, slots=True, kw_only=True)
class DecisionStopped:
    """The decision's turn ended short; `reason` is none when no reason is named."""

    reason: AnswerStopReason | None
    retry_after_s: int | None


class DecisionEnd(StrEnum):
    """How a decision ended, as far as sound goes."""

    SPOKE = "spoke"
    SILENT = "silent"
    UNSPOKEN = "unspoken"
    NOTHING = "nothing"


@dataclass(frozen=True, slots=True)
class DecisionEnded:
    """The decision is over: its sound ended and its turn ended.

    `SILENT` is a decision the model kept silent; `UNSPOKEN` one whose answer
    the speech service or the browser refused; `NOTHING` neither of these and
    no sound either. `reason` names why an unspoken answer's speech tokens were
    refused; it is none for every other end.
    """

    how: DecisionEnd
    reason: AnswerStopReason | None = None


@dataclass(frozen=True, slots=True)
class EchoDropped:
    """A heard line repeated the answer just played; it woke nothing and is not kept."""


class HoldEnding(StrEnum):
    """How a hold on the answer ended: the `ending` code of `hold.ended`."""

    WENT_ON = "went_on"
    CONTINUED = "continued"
    FINISHED = "finished"
    SAID_THEN_CONTINUED = "said_then_continued"
    STOPPED = "stopped"
    ANSWERED = "answered"
    DROPPED = "dropped"
    CUT = "cut"
    """The talk or the model's loop ended while the hold stood."""


@dataclass(frozen=True, slots=True)
class HoldBegan:
    """A person talked over the answer: its sound stops and waits."""


@dataclass(frozen=True, slots=True)
class HoldEnded:
    """The hold is over; the answer goes on, stops or is replaced as `ending` says."""

    ending: HoldEnding


type TalkEvent = (
    DecisionBegan
    | DecisionStopped
    | DecisionEnded
    | EchoDropped
    | HoldBegan
    | HoldEnded
)
"""What a talk tells its route about the model's decisions, for the log."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SlideText:
    """One slide's words as its deck carries them."""

    number: int
    title: str
    body: str
    notes: str


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckText:
    """The words of one deck at its built commit; no language means unnamed."""

    title: str
    language: str | None
    slides: tuple[SlideText, ...]

    def at(self, number: int) -> SlideText | None:
        """The slide with this 1-based number, or nothing."""
        return next((slide for slide in self.slides if slide.number == number), None)
