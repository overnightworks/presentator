"""The deck use cases this instance runs: its mirrors, build cache, decks and poller.

Composition only: it names the adapter behind each port, as the composition root does.
"""

from dataclasses import dataclass
from datetime import timedelta
from threading import RLock
from typing import Final

from botocore.exceptions import ConfigParseError

from presentator.adapters.build_cache import BuildCache
from presentator.adapters.builds import (
    PackageJsonThemes,
    SlidevBuilds,
)
from presentator.adapters.deck_texts import BuiltDeckTexts
from presentator.adapters.decks import (
    MirroredConnectionChecker,
    MirroredDeckFolders,
    SourceMirrors,
)
from presentator.adapters.identity import SystemClock
from presentator.adapters.run_store import StoredRuns, object_store_client
from presentator.adapters.secrets import (
    TokenWebhookSecrets,
    connection_fingerprint_key,
)
from presentator.application.deck_catalog import DeckCatalog
from presentator.application.own_decks import OwnDecks
from presentator.application.source_onboarding import SourceOnboarding
from presentator.application.source_refresh import SourceRefresh
from presentator.contracts.decks import ToolchainIdentity
from presentator.host.config import Settings
from presentator.host.deck_toolchain import build_bound_of, what_builds_a_deck
from presentator.host.environment import cannot_start
from presentator.host.polling import ChoreCode, Schedule
from presentator.host.stores import Stores

# The files boto3 reads the object store's key and configuration from.
_OBJECT_STORE_FILES: Final = ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE")


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckUses:
    """The deck use cases, the schedule that refreshes them and the texts they build."""

    catalog: DeckCatalog
    own_decks: OwnDecks
    refresh: SourceRefresh
    onboarding: SourceOnboarding
    poller: Schedule
    texts: BuiltDeckTexts


def built_deck_uses(
    settings: Settings, stores: Stores, *, toolchain: ToolchainIdentity
) -> DeckUses:
    """The source mirrors, the build cache, then the use cases over them."""
    mirrors = _source_mirrors(settings, stores)
    cache = _build_cache(settings)
    builder = SlidevBuilds(
        cache=cache,
        identity=toolchain,
        toolchain=what_builds_a_deck(settings, bound=build_bound_of(settings)),
        mirrors=mirrors,
        output_megabytes=settings.build_output_megabytes,
    )
    refresh = _source_refresh(settings, stores, mirrors=mirrors, builder=builder)
    texts = BuiltDeckTexts(cache=cache)
    own_decks = OwnDecks(decks=stores.deck_store, sources=stores.sources, texts=texts)
    return DeckUses(
        catalog=DeckCatalog(
            sources=stores.sources,
            store=stores.deck_store,
            builder=builder,
            source_runs=stores.source_runs,
            own_decks=own_decks,
            toolchain_themes=PackageJsonThemes(project=settings.toolchain),
        ),
        refresh=refresh,
        onboarding=_onboarding(settings, stores, mirrors=mirrors, refresh=refresh),
        poller=_poller(settings, refresh),
        own_decks=own_decks,
        texts=texts,
    )


def _source_mirrors(settings: Settings, stores: Stores) -> SourceMirrors:
    """This process's mirrors, trusting the host keys the database pins."""
    return SourceMirrors(
        directory=settings.mirrors,
        credentials=stores.credentials,
        pull_timeout=_source_timeout(settings),
        host_keys=stores.host_keys,
    )


def _poller(settings: Settings, refresh: SourceRefresh) -> Schedule:
    """The schedule that takes in what every source carries now."""
    return Schedule(
        chore=refresh.refresh,
        chore_code=ChoreCode.SOURCE_POLL,
        interval=timedelta(seconds=settings.source_poll_seconds),
    )


def _build_cache(settings: Settings) -> BuildCache:
    """The runs on this disk, kept in the store through this process's one client.

    The client reads the platform's key and configuration files as it is made,
    so one that does not parse refuses the start. A copy a fetch left half
    written when an earlier process died goes before any request is served.
    """
    try:
        client = object_store_client()
    except ConfigParseError:
        unparsable = "the object store's key or configuration file does not parse"
        raise cannot_start(unparsable, variables=_OBJECT_STORE_FILES) from None
    cache = BuildCache(
        root=settings.builds,
        store=StoredRuns(client=client, bucket=settings.s3_bucket),
        bound_bytes=settings.build_cache_bytes,
    )
    cache.drop_unfinished_fetches()
    return cache


def _source_timeout(settings: Settings) -> timedelta:
    """The one bound a pull and a connection check both take."""
    return timedelta(seconds=settings.source_timeout_seconds)


def _source_refresh(
    settings: Settings,
    stores: Stores,
    *,
    mirrors: SourceMirrors,
    builder: SlidevBuilds,
) -> SourceRefresh:
    """The one refresh over the instance's ownership, holding its one lock."""
    return SourceRefresh(
        sources=stores.sources,
        key_drafts=stores.key_drafts,
        folders=MirroredDeckFolders(mirrors=mirrors),
        store=stores.deck_store,
        builder=builder,
        source_runs=stores.source_runs,
        clock=SystemClock(),
        ownership=stores.refresh_ownership,
        poll_interval=timedelta(seconds=settings.source_poll_seconds),
        one_at_a_time=RLock(),
    )


def _onboarding(
    settings: Settings,
    stores: Stores,
    *,
    mirrors: SourceMirrors,
    refresh: SourceRefresh,
) -> SourceOnboarding:
    """The onboarding of sources over the adapters the instance chose."""
    return SourceOnboarding(
        sources=stores.sources,
        key_drafts=stores.key_drafts,
        members=stores.identity_writes,
        # The same bound a scheduled pull takes: Check connection asks the
        # same remote for the same one thing, just without writing it down.
        checker=MirroredConnectionChecker(
            check_timeout=_source_timeout(settings),
            known_hosts=mirrors.known_hosts,
        ),
        clock=SystemClock(),
        webhook_secrets=TokenWebhookSecrets(),
        refresh=refresh,
        fingerprint_key=connection_fingerprint_key(
            settings.secret_key.get_secret_value(),
        ),
    )
