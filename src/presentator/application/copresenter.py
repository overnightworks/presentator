"""Lifetime ownership for private co-presenter operations."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial

from presentator.application.copresenter_prompt import deck_context, user_message
from presentator.application.own_decks import OwnDecks
from presentator.application.preferences import offered_language
from presentator.application.spoken_answer import spoken_events
from presentator.contracts.copresenter import (
    AccessRefusal,
    AnswerEvent,
    AskedDeck,
    AskingPerson,
    CoPresenterReadiness,
    CoPresenterUnavailableError,
    HeardInTalk,
    Question,
    SpeechTokens,
    SpeechTokenSource,
    SpokenSound,
    TalkEvent,
    TokenReadFailed,
    access_error,
)
from presentator.contracts.models import Role
from presentator.contracts.words import Language
from presentator.ports.copresenter import (
    AgentAnswers,
    AskLimiter,
    AskTicket,
    CoPresenterTalks,
    DeckTexts,
    Hearing,
    HearingSocket,
    PersonAccess,
    SentenceBoundaries,
    Speaking,
    SpeechHearing,
    Talk,
    TalkBrowser,
)
from presentator.ports.decks import DeckStore, SourceStore

# The routes name the ask lease and the hearing record through this module,
# never a port.
__all__ = ["AskLimiter", "AskTicket", "CoPresenterUse", "Hearing", "PreparedAsk"]


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedAsk:
    """An ask whose person's groups and speech tokens are in hand."""

    asked: AskedDeck
    person: AskingPerson
    speech: SpeechTokens


@dataclass(frozen=True, slots=True, kw_only=True)
class TalkStart:
    """What a talk is given: its deck, its person and where it hears and speaks."""

    asked: AskedDeck
    session_id: str
    subject: str
    role: Role
    controls_language: Language
    limiter: AskLimiter
    browser: TalkBrowser
    hearing: AsyncIterator[HeardInTalk]
    report: Callable[[TalkEvent], None]


@dataclass(frozen=True, slots=True, kw_only=True)
class CoPresenterUse:
    """Use at most one private operation and close every operation it opens."""

    answers: AgentAnswers
    speech: SpeechHearing
    decks: DeckStore
    sources: SourceStore
    texts: DeckTexts
    boundaries: SentenceBoundaries
    speaking: Speaking
    person_access: PersonAccess
    talks: CoPresenterTalks
    token_read_failed: TokenReadFailed | None = None
    refused_on: HearingSocket | None = None
    """What a refused first read closes, where that is not the route's own socket."""

    def asked_deck(self, slug: str, *, viewer: str) -> AskedDeck | None:
        """The viewer's own built deck and its source, or nothing for any other."""
        return OwnDecks(
            decks=self.decks, sources=self.sources, texts=self.texts
        ).asked_deck(slug, viewer=viewer)

    async def deck_language(self, asked: AskedDeck) -> Language:
        """The offered language the deck's manifest names, else the fallback.

        Raises CoPresenterUnavailableError when its words cannot be read.
        """
        deck_text = await asyncio.to_thread(
            self.texts.text_of, asked.deck, asked.source
        )
        if deck_text is None:
            raise CoPresenterUnavailableError
        return offered_language(deck_text.language)

    async def readiness(self) -> CoPresenterReadiness:
        """Return speech's narrow readiness report."""
        return await self.speech.readiness()

    async def prepare(
        self, asked: AskedDeck, *, session_id: str, subject: str, role: Role
    ) -> PreparedAsk | AccessRefusal:
        """Read the asking person's groups and speech tokens before anything streams.

        Raises CoPresenterUnavailableError when either cannot be read.
        """
        groups = await self.person_access.groups_of(session_id)
        if isinstance(groups, AccessRefusal):
            return groups
        speech = await self.person_access.speech_tokens_of(session_id)
        if isinstance(speech, AccessRefusal):
            return speech
        person = AskingPerson(subject=subject, role=role, groups=groups)
        return PreparedAsk(asked=asked, person=person, speech=speech)

    @asynccontextmanager
    async def answer(
        self, prepared: PreparedAsk, question: Question
    ) -> AsyncGenerator[AsyncIterator[AnswerEvent]]:
        """Stream the spoken answer for as long as its caller reads it."""
        deck_text = await asyncio.to_thread(
            self.texts.text_of, prepared.asked.deck, prepared.asked.source
        )
        if deck_text is None:
            raise CoPresenterUnavailableError
        async with self.answers.answer(
            message=user_message(question, deck_text), person=prepared.person
        ) as texts:
            events = spoken_events(
                texts,
                self.boundaries,
                self.speaking,
                question.language,
                prepared.speech,
            )
            yield events

    async def hearing_tokens(self, session_id: str) -> SpeechTokenSource:
        """The session's speech tokens, read now, for the route to hold while it hears.

        The source gives these for the first opening of the service and tokens read
        afresh for each later one. Raises SessionEndedError when the session has
        ended, and CoPresenterUnavailableError when they cannot be had otherwise;
        `token_read_failed` is told first, at this read and at each later one.
        """

        async def read() -> SpeechTokens:
            try:
                return await self._read_tokens(session_id)
            except CoPresenterUnavailableError as unavailable:
                if self.token_read_failed is not None:
                    self.token_read_failed(unavailable)
                raise

        return _OpeningTokens(await read(), read)

    async def _read_tokens(self, session_id: str) -> SpeechTokens:
        tokens = await self.person_access.speech_tokens_of(session_id)
        if isinstance(tokens, AccessRefusal):
            raise access_error(tokens)
        return tokens

    async def relay_hearing(self, hearing: Hearing) -> None:
        """Hear for the person whose tokens these are until the hearing ends."""
        await self.speech.relay(hearing)

    async def talk(self, start: TalkStart) -> None:
        """Let the model hear the talk about the asked deck until its hearing ends.

        Raises CoPresenterUnavailableError when the deck's words cannot be read.
        """
        deck_text = await asyncio.to_thread(
            self.texts.text_of, start.asked.deck, start.asked.source
        )
        if deck_text is None:
            raise CoPresenterUnavailableError

        async def speak(sentence: str, language: str) -> SpokenSound:
            tokens = await self._read_tokens(start.session_id)
            return await self.speaking.speak(sentence, language, tokens)

        await self.talks.run(
            Talk(
                session_id=start.session_id,
                subject=start.subject,
                role=start.role,
                groups=partial(self.person_access.groups_of, start.session_id),
                context=deck_context(deck_text),
                speak=speak,
                controls_language=start.controls_language,
                limiter=start.limiter,
                browser=start.browser,
                hearing=start.hearing,
                report=start.report,
            )
        )

    async def refuse_hearing(
        self, browser: HearingSocket, unavailable: CoPresenterUnavailableError
    ) -> None:
        """Close the browser on a hearing its tokens could not be read for."""
        await self.speech.refuse(self.refused_on or browser, unavailable)


@dataclass(slots=True)
class _OpeningTokens:
    """The tokens of each opening of a hearing: the one in hand, then fresh ones."""

    first: SpeechTokens | None
    read_fresh: Callable[[], Awaitable[SpeechTokens]]

    async def __call__(self) -> SpeechTokens:
        if self.first is None:
            return await self.read_fresh()
        tokens, self.first = self.first, None
        return tokens
