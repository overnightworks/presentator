"""The deck scenario builders: a source, its folders and the deck owners over fakes."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from presentator.application.source_removal import (
    SourceRemovalRefused,
    SourceRemovalStale,
)
from presentator.contracts.decks import (
    MANIFEST_FILE,
    SLIDES_FILE,
    BuildAttempt,
    BuildOutcome,
    ConnectionCheckResult,
    Deck,
    DeckFolder,
    DeckPage,
    DeckState,
    ListedDeck,
    Source,
    SourceRemoval,
)
from presentator.ports.decks import DeckFolders
from tests.presentator.application.support.build_runner_fake import (
    THE_TOOLCHAIN,
    FakeBuildRunner,
    FakeToolchainThemes,
)
from tests.presentator.application.support.fakes import (
    FakeConnectionChecker,
    FakeDeckFolders,
    FakeDeckStore,
    FakeDeployKeyDrafts,
    FakePersonDirectory,
    FakeSourceRunStore,
    FakeSourceStore,
    FakeWebhookSecrets,
    FrozenClock,
)
from tests.presentator.application.support.refresh_ownership_fake import (
    FakeRefreshOwnership,
)
from tests.support.deck_owners import DeckOwners, DeckPorts, deck_owners_over
from tests.support.deck_text_support import FakeDeckTexts

NOW = datetime(2026, 1, 15, 9, tzinfo=UTC)
OWNER = "the account that set the instance up"


def a_source(name: str, *, identifier: str) -> Source:
    return Source(
        id=identifier,
        name=name,
        url=f"git@example.invalid:{name}.git",
        ref="main",
        owner_id=OWNER,
    )


SOURCE = a_source("decks", identifier="the-configured-source")
A_DECK = frozenset({MANIFEST_FILE, SLIDES_FILE})
COMMIT = "a3f19c2b8d4e5f60718293a4b5c6d7e8f9012345"
SHORT_COMMIT = "a3f19c2"
FINGERPRINT_KEY = b"what only this test's instance signs a fingerprint with"
READ_ONLY = "a-read-only-token"
HTTPS_URL = "https://git.example.invalid/talks.git"


def a_folder(
    name: str,
    *,
    title: str | None = "A talk",
    file_names: frozenset[str] = A_DECK,
    changed_ago: timedelta = timedelta(minutes=2),
    commit: str = COMMIT,
) -> DeckFolder:
    return DeckFolder(
        name=name,
        file_names=file_names,
        title=title,
        changed_at=NOW - changed_ago,
        commit=commit,
    )


def carrying(*folders: DeckFolder, source: Source = SOURCE) -> FakeDeckFolders:
    """A mirror in which that source carries exactly those folders."""
    return FakeDeckFolders(carried={source.id: folders})


def having(*sources: Source) -> FakeSourceStore:
    """The sources an instance already has."""
    return FakeSourceStore(sources=list(sources))


@dataclass(frozen=True, slots=True, kw_only=True)
class DecksFakes:
    """The fakes a `decks_over` scenario runs against, besides source and mirror.

    Grouped into one value so `decks_over` keeps four parameters; a test names
    only the fake it cares about, and every field it leaves unnamed gets its
    own fresh instance rather than one every other test would share.
    """

    store: FakeDeckStore = field(default_factory=FakeDeckStore)
    builder: FakeBuildRunner = field(default_factory=FakeBuildRunner)
    source_runs: FakeSourceRunStore = field(default_factory=FakeSourceRunStore)
    checker: FakeConnectionChecker = field(default_factory=FakeConnectionChecker)
    toolchain_themes: FakeToolchainThemes = field(default_factory=FakeToolchainThemes)
    clock: FrozenClock = field(default_factory=lambda: FrozenClock(instant=NOW))
    key_drafts: FakeDeployKeyDrafts = field(default_factory=FakeDeployKeyDrafts)
    members: FakePersonDirectory = field(default_factory=FakePersonDirectory)
    webhook_secrets: FakeWebhookSecrets = field(default_factory=FakeWebhookSecrets)
    ownership: FakeRefreshOwnership = field(default_factory=FakeRefreshOwnership)
    # How often the schedule asks for a refresh; none by default, so every
    # refresh polls every source.
    poll_interval: timedelta = timedelta(0)


def decks_over(
    *folders: DeckFolder,
    sources: FakeSourceStore | None = None,
    mirror: DeckFolders | None = None,
    fakes: DecksFakes | None = None,
) -> DeckOwners:
    resolved = DecksFakes() if fakes is None else fakes
    source_store = having(SOURCE) if sources is None else sources
    source_store.key_drafts = resolved.key_drafts
    return deck_owners_over(
        DeckPorts(
            sources=source_store,
            key_drafts=resolved.key_drafts,
            members=resolved.members,
            folders=carrying(*folders) if mirror is None else mirror,
            store=resolved.store,
            builder=resolved.builder,
            source_runs=resolved.source_runs,
            checker=resolved.checker,
            texts=FakeDeckTexts(),
            toolchain_themes=resolved.toolchain_themes,
            ownership=resolved.ownership,
            poll_interval=resolved.poll_interval,
            fingerprint_key=FINGERPRINT_KEY,
            clock=resolved.clock,
            webhook_secrets=resolved.webhook_secrets,
        )
    )


def probed(
    decks: DeckOwners,
    *,
    url: str = HTTPS_URL,
    secret: str = READ_ONLY,
    key_draft_id: str = "",
) -> ConnectionCheckResult:
    found = decks.onboarding.check_connection(
        url=url,
        secret=secret,
        prover_id=OWNER,
        key_draft_id=key_draft_id,
    )
    assert isinstance(found, ConnectionCheckResult)
    return found


def a_store_that_was_left_building(
    *, started_ago: timedelta = timedelta(hours=1)
) -> FakeDeckStore:
    """A deck whose build said it began and never reported back.

    What a server that was restarted mid-build leaves behind.
    """
    store = FakeDeckStore()
    store.put(
        Deck(
            slug="kundenfeedback",
            title="A talk",
            changed_at=NOW - timedelta(minutes=2),
            owner_id=OWNER,
            source_id=SOURCE.id,
            commit=COMMIT,
            build=None,
            attempt=None,
        ),
    )
    store.put_attempt(
        "kundenfeedback",
        BuildAttempt(
            commit=COMMIT,
            started_at=NOW - started_ago,
            outcome=BuildOutcome.RUNNING,
            failure=None,
            toolchain=THE_TOOLCHAIN,
        ),
    )
    return store


ANOTHER_SOURCE = a_source("talks", identifier="a-second-source")


HTTPS_SOURCE = Source(
    id="the-token-source",
    name="tokens",
    url="https://git.example.invalid/tokens.git",
    ref="main",
    owner_id=OWNER,
)


def refreshed(decks: DeckOwners) -> tuple[ListedDeck, ...]:
    """What the list shows once the source has been taken in."""
    decks.refresh.refresh()
    return decks.catalog.listed(viewer=OWNER)


def page_of(decks: DeckOwners, slug: str) -> DeckPage:
    """That deck's page, for a test that already knows the deck is there."""
    page = decks.catalog.page(slug, viewer=OWNER)
    assert page is not None
    return page


def listed_states(decks: DeckOwners) -> list[DeckState]:
    return [deck.state for deck in decks.catalog.listed(viewer=OWNER)]


def confirmed(
    decks: DeckOwners,
    name: str,
) -> SourceRemoval | SourceRemovalRefused | SourceRemovalStale | None:
    """Confirm a removal the way a person who just saw the ask step would.

    The ask step's own counts travel back exactly as the form carries them;
    a name this instance does not have is unaffected by what is passed.
    """
    preview = decks.refresh.removal(name)
    expected = preview or SourceRemoval(name=name, deck_count=0, run_count=0)
    return decks.refresh.remove_source(
        name,
        expected_deck_count=expected.deck_count,
        expected_run_count=expected.run_count,
    )
