"""The co-presenter the talk host speaks to: its answers, hearing, speech and ask lease.

Composition only: it names the adapter behind each port, as the composition root does.
"""

from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from typing import Final, Protocol

from webauth.ports import SessionRecordStore
from webauth.web_auth import WebAuth

from presentator.adapters.sentences import split_sentences
from presentator.adapters.session_access import SessionAccess
from presentator.adapters.speech import SpeechHearing, SpeechSpeaking
from presentator.agent.backend import (
    GatewayAnswerer,
    GatewayTransport,
    copresenter_gateway,
)
from presentator.agent.voice_loop import VoiceLoopTalks
from presentator.api.copresenter import CoPresenterSurface, Delay
from presentator.api.health import Stopping
from presentator.application.copresenter import CoPresenterUse
from presentator.host.config import Settings
from presentator.ports.copresenter import AskLimiter, DeckTexts
from presentator.ports.decks import DeckStore, SourceStore

# The wait between taking the lease and the answer's clock starting, so the lease
# outlives the whole answer. It feeds the hold's `lasts`.
ASK_LEASE_MARGIN_SECONDS: Final = 30


class AskLeases(Protocol):
    """Where the ask lease is held, across every pod."""

    def ask_limiter(self, *, lasts: timedelta) -> AskLimiter:
        """The lease of one answer per session, lapsing after `lasts`."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class SurfaceOwners:
    """The owners the composition root hands the co-presenter surface."""

    sessions: SessionRecordStore
    decks: DeckStore
    sources: SourceStore
    web_auth: WebAuth
    texts: DeckTexts
    ask_leases: AskLeases
    stopping: Stopping


@dataclass(frozen=True, slots=True)
class BuiltCoPresenter:
    """The co-presenter surface, and the close of the gateway backends it holds."""

    surface: CoPresenterSurface
    aclose: Callable[[], Awaitable[None]]


def copresenter_surface(
    settings: Settings,
    owners: SurfaceOwners,
    *,
    delay: Delay,
    gateway_transport: GatewayTransport | None = None,
) -> BuiltCoPresenter:
    """What only a signed-in admin may reach at the talk host: the gateway's answers.

    The surface holds two gateway backends, one for answers and one for talks;
    `aclose` closes each once, after the last turn has ended. `delay` is the clock
    the session re-check and the answer's deadline wait on; no transport means the
    gateway client's own.
    """
    sessions = owners.sessions
    decks = owners.decks
    web_auth = owners.web_auth
    texts = owners.texts
    ask_leases = owners.ask_leases
    stopping = owners.stopping
    agent = settings.agent.configured(settings.realm.ai_group)
    answering_backend = copresenter_gateway(agent, transport=gateway_transport)
    talking_backend = copresenter_gateway(agent, transport=gateway_transport)
    answers = GatewayAnswerer(answering_backend, web_auth.relying_party)

    async def aclose() -> None:
        async with AsyncExitStack() as closing:
            closing.push_async_callback(answering_backend.aclose)
            closing.push_async_callback(talking_backend.aclose)

    surface = CoPresenterSurface(
        use=CoPresenterUse(
            answers=answers,
            speech=SpeechHearing(
                settings.speech_service, voices=settings.speech_voices
            ),
            decks=decks,
            sources=owners.sources,
            texts=texts,
            boundaries=split_sentences,
            speaking=SpeechSpeaking(
                settings.speech_service, voices=settings.speech_voices
            ),
            talks=VoiceLoopTalks(talking_backend, web_auth.relying_party),
            person_access=SessionAccess(
                web_auth.relying_party,
                sessions,
                web_auth.config,
                speech_scope=settings.realm.speech_scope,
            ),
        ),
        limiter=ask_limiter_of(ask_leases, deadline_seconds=answers.deadline_seconds),
        browser_origin=settings.talk_origin,
        deadline_seconds=answers.deadline_seconds,
        delay=delay,
        stopping=stopping,
        drain_seconds=settings.talk_drain_seconds,
    )
    return BuiltCoPresenter(surface=surface, aclose=aclose)


def ask_limiter_of(leases: AskLeases, *, deadline_seconds: float) -> AskLimiter:
    """The ask lease: the answer's deadline plus a margin, never renewed."""
    return leases.ask_limiter(
        lasts=timedelta(seconds=deadline_seconds + ASK_LEASE_MARGIN_SECONDS)
    )
