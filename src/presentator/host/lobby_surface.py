"""The lobby the people reach: its routes, its agent front and the people it admits.

Composition only: it names the adapter behind each port, as the composition root does.
"""

from dataclasses import dataclass
from functools import partial

from fastapi import FastAPI
from webauth.proxies import TrustedProxies
from webauth.web_auth import WebAuth

from presentator.agent.mcp import McpFront, install_mcp_front
from presentator.api.auth import (
    AgentFront,
    LobbyParts,
    LobbyPrivate,
    PeopleAccess,
    create_lobby,
)
from presentator.api.lobby_shell import LobbyBuildError, LobbyShell
from presentator.api.person_holdings import PresentatorHoldings
from presentator.application.deck_catalog import DeckCatalog
from presentator.application.own_decks import OwnDecks
from presentator.application.people import People
from presentator.application.preferences import Preferences
from presentator.application.source_onboarding import SourceOnboarding
from presentator.application.source_refresh import SourceRefresh
from presentator.host.config import RealmSettings, Settings
from presentator.host.environment import cannot_start, variable_of
from presentator.host.stores import Stores
from presentator.ports.copresenter import DeckTexts


@dataclass(frozen=True, slots=True, kw_only=True)
class LobbyOwners:
    """The owners the lobby is built beside the settings and the opened stores."""

    catalog: DeckCatalog
    refresh: SourceRefresh
    onboarding: SourceOnboarding
    web_auth: WebAuth
    preferences: Preferences
    texts: DeckTexts
    shell: LobbyShell
    trusted_proxies: TrustedProxies


def built_lobby(settings: Settings, stores: Stores, owners: LobbyOwners) -> FastAPI:
    """The lobby over the use cases, the sign-in wiring and the agent's front."""
    return create_lobby(
        LobbyParts(
            sessions=stores.sessions,
            catalog=owners.catalog,
            refresh=owners.refresh,
            onboarding=owners.onboarding,
            preferences=owners.preferences,
            web_auth=owners.web_auth,
            talk_origin=settings.talk_origin,
            private=_lobby_private(settings, stores, owners.refresh),
            agent=agent_front(
                origin=settings.public_origin,
                issuer=settings.oidc_issuer,
                trusted_proxies=owners.trusted_proxies,
                realm=settings.realm,
            ),
            own_decks=OwnDecks(
                decks=stores.deck_store,
                sources=stores.sources,
                texts=owners.texts,
            ),
            shell=owners.shell,
            readiness=stores.readiness,
        )
    )


def agent_front(
    *, origin: str, issuer: str, trusted_proxies: TrustedProxies, realm: RealmSettings
) -> AgentFront:
    """The MCP front, installed over the lobby's routes once they are in."""
    return AgentFront(
        install_resource=partial(
            install_mcp_front,
            front=McpFront(
                origin=origin,
                issuer=issuer,
                trusted_proxies=trusted_proxies,
                mcp_scope=realm.mcp_scope,
                mcp_group=realm.mcp_group,
                agent_group=realm.agent_group,
                mcp_client_id=realm.mcp_client_id,
            ),
        ),
    )


def lobby_shell(settings: Settings) -> LobbyShell:
    """The lobby app's build, or a refusal to start without one it can serve."""
    try:
        return LobbyShell.read(settings.lobby_build)
    except LobbyBuildError as refused:
        raise cannot_start(
            str(refused), variables=(variable_of("lobby_build"),)
        ) from None


def _lobby_private(
    settings: Settings, stores: Stores, refresh: SourceRefresh
) -> LobbyPrivate:
    """What only an admin of the lobby may reach: the people routes.

    The people routes exist only while a client is named to call them. Its
    accounts delete over the lock the sign-in holds.
    """
    clients = settings.admitted_token_clients()
    return LobbyPrivate(
        admin_people=PeopleAccess(
            holdings=PresentatorHoldings(
                people=People(
                    refresh=refresh,
                    sources=stores.sources,
                    store=stores.deck_store,
                    source_runs=stores.source_runs,
                    accounts=stores.identity_writes,
                    preferences=stores.person_preferences,
                    key_drafts=stores.key_drafts,
                )
            ),
            admitted_clients=clients,
        )
        if clients
        else None,
    )
