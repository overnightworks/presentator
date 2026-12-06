"""The three deck owners composed the way the host composes them, over any ports."""

from dataclasses import dataclass, field, replace
from datetime import timedelta
from threading import RLock

from presentator.application.deck_catalog import DeckCatalog
from presentator.application.own_decks import OwnDecks
from presentator.application.source_onboarding import SourceOnboarding
from presentator.application.source_refresh import SourceRefresh
from presentator.ports.clock import Clock
from presentator.ports.copresenter import DeckTexts
from presentator.ports.decks import (
    BuildRunner,
    ConnectionChecker,
    DeckFolders,
    DeckStore,
    DeployKeyDrafts,
    RefreshOwnership,
    SourceRuns,
    SourceStore,
    ToolchainThemes,
    WebhookSecrets,
)
from presentator.ports.identity import PersonDirectory


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckOwners:
    """What a scenario holds of the deck use cases: each owner once."""

    refresh: SourceRefresh
    catalog: DeckCatalog
    own_decks: OwnDecks
    onboarding: SourceOnboarding
    ports: DeckPorts

    def with_ports(self, **changes: object) -> DeckOwners:
        """The owners composed again over these ports, so each still shares one lock."""
        return deck_owners_over(replace(self.ports, **changes))


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckPorts:
    """The ports the three owners are composed over."""

    sources: SourceStore
    key_drafts: DeployKeyDrafts
    members: PersonDirectory
    folders: DeckFolders
    store: DeckStore
    texts: DeckTexts
    builder: BuildRunner
    source_runs: SourceRuns
    checker: ConnectionChecker
    toolchain_themes: ToolchainThemes
    clock: Clock
    webhook_secrets: WebhookSecrets
    ownership: RefreshOwnership
    poll_interval: timedelta
    fingerprint_key: bytes
    one_at_a_time: RLock = field(default_factory=RLock)


def deck_owners_over(ports: DeckPorts) -> DeckOwners:
    """One refresh with its one lock, and the catalog and onboarding beside it."""
    refresh = SourceRefresh(
        sources=ports.sources,
        key_drafts=ports.key_drafts,
        folders=ports.folders,
        store=ports.store,
        builder=ports.builder,
        source_runs=ports.source_runs,
        clock=ports.clock,
        ownership=ports.ownership,
        poll_interval=ports.poll_interval,
        one_at_a_time=ports.one_at_a_time,
    )
    own_decks = OwnDecks(decks=ports.store, sources=ports.sources, texts=ports.texts)
    return DeckOwners(
        refresh=refresh,
        catalog=DeckCatalog(
            sources=ports.sources,
            store=ports.store,
            builder=ports.builder,
            source_runs=ports.source_runs,
            own_decks=own_decks,
            toolchain_themes=ports.toolchain_themes,
        ),
        own_decks=own_decks,
        onboarding=SourceOnboarding(
            sources=ports.sources,
            key_drafts=ports.key_drafts,
            members=ports.members,
            checker=ports.checker,
            clock=ports.clock,
            webhook_secrets=ports.webhook_secrets,
            refresh=refresh,
            fingerprint_key=ports.fingerprint_key,
        ),
        ports=ports,
    )
