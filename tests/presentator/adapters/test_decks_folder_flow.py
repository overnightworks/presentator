"""The deck owners over a real repository, from a folder-naming source to rows."""

import shutil
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine

from presentator.adapters.postgres.deck_store import PostgresDeckStore
from presentator.adapters.postgres.source_runs import PostgresSourceRunStore
from presentator.adapters.postgres.sources import PostgresSourceStore
from presentator.application.build_retention import REMOVED_DECK_KEPT
from presentator.application.source_onboarding import (
    AddedSource,
    NewSourceDraft,
    SourceRefusal,
    hash_webhook_secret,
)
from presentator.contracts.decks import (
    MANIFEST_FILE,
    SLIDES_FILE,
    ConnectionCheckResult,
    SourceRunOutcome,
)
from tests.presentator.application.support.build_runner_fake import (
    FakeBuildRunner,
    FakeToolchainThemes,
)
from tests.presentator.application.support.decks_support import (
    FINGERPRINT_KEY,
    HTTPS_URL,
    READ_ONLY,
    DecksFakes,
    decks_over,
    having,
)
from tests.presentator.application.support.decks_support import (
    OWNER as FAKE_OWNER,
)
from tests.presentator.application.support.fakes import (
    FakeConnectionChecker,
    FakeDeployKeyDrafts,
    FakePersonDirectory,
    FakeWebhookSecrets,
    FrozenClock,
)
from tests.presentator.application.support.refresh_ownership_fake import (
    FakeRefreshOwnership,
)
from tests.support.deck_owners import DeckOwners, DeckPorts, deck_owners_over
from tests.support.deck_source_support import (
    a_source,
    a_source_database,
    a_source_store,
    a_source_write,
    folders_under,
    mirrors_under,
)
from tests.support.deck_text_support import FakeDeckTexts
from tests.support.git_remote import GitRemote
from tests.support.postgres import NO_FENCE

pytestmark = pytest.mark.integration

_PUSHED_AT = datetime(2026, 1, 15, 9, tzinfo=UTC)
_LATER = _PUSHED_AT + timedelta(hours=1)
_A_DECK = "kundenfeedback"
_A_TALK = {
    f"{_A_DECK}/deck.toml": 'title = "Feedback"\n',
    f"{_A_DECK}/slides.md": "# Feedback\n",
}


def a_deck_tree(under: str, slug: str, *, words: str = "one") -> dict[str, str]:
    """The files of one deck folder that a source takes in."""
    prefix = f"{under}/{slug}" if under else slug
    return {
        f"{prefix}/{MANIFEST_FILE}": f'title = "Deck {slug}"\n',
        f"{prefix}/{SLIDES_FILE}": f"# {words}\n",
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class Wired:
    """The use cases and the real stores and mirror they run over."""

    decks: DeckOwners
    sources: PostgresSourceStore
    store: PostgresDeckStore
    runs: PostgresSourceRunStore
    builder: FakeBuildRunner
    clock: FrozenClock
    mirrors: Path


def wired(tmp_path: Path, engine: Engine) -> Wired:
    """The deck use cases over a real database and mirror, building nothing."""
    database = a_source_database(engine)
    sources = a_source_store(database)
    store = PostgresDeckStore(engine=database, fence=NO_FENCE)
    runs = PostgresSourceRunStore(engine=database, fence=NO_FENCE)
    builder = FakeBuildRunner()
    clock = FrozenClock(instant=_LATER)
    decks = deck_owners_over(
        DeckPorts(
            sources=sources,
            key_drafts=FakeDeployKeyDrafts(),
            members=FakePersonDirectory(),
            folders=folders_under(tmp_path),
            store=store,
            builder=builder,
            source_runs=runs,
            checker=FakeConnectionChecker(),
            texts=FakeDeckTexts(),
            toolchain_themes=FakeToolchainThemes(),
            clock=clock,
            webhook_secrets=FakeWebhookSecrets(),
            ownership=FakeRefreshOwnership(),
            poll_interval=timedelta(0),
            fingerprint_key=FINGERPRINT_KEY,
        )
    )
    return Wired(
        decks=decks,
        sources=sources,
        store=store,
        runs=runs,
        builder=builder,
        clock=clock,
        mirrors=tmp_path / "mirrors",
    )


def slugs(world: Wired) -> list[str]:
    return sorted(deck.slug for deck in world.store.all())


def added_with_folder(
    decks: DeckOwners, url: str, folder: str, *, owner_id: str, secret: str = ""
) -> AddedSource | SourceRefusal:
    """Check the address without a folder, then create the source with one."""
    checked = decks.onboarding.check_connection(
        url=url, secret=secret, prover_id=owner_id, key_draft_id=""
    )
    assert isinstance(checked, ConnectionCheckResult)
    return decks.onboarding.add_source(
        NewSourceDraft(
            name="talks",
            url=url,
            secret=secret,
            fingerprint=checked.fingerprint or "",
            folder=folder,
        ),
        owner_id=owner_id,
        prover_id=owner_id,
    )


def test_a_push_outside_the_folder_rebuilds_no_deck(
    remote: GitRemote, tmp_path: Path, engine: Engine
) -> None:
    world = wired(tmp_path, engine)
    remote.commit(a_deck_tree("examples", "a"), at=_PUSHED_AT)
    world.sources.add(a_source_write(remote.url, folder="examples"))
    world.decks.refresh.refresh()
    remote.commit(a_deck_tree("", "elsewhere"), at=_LATER)

    world.decks.refresh.refresh()

    assert world.builder.built == ["a"]
    assert slugs(world) == ["a"]


def test_a_push_inside_one_deck_rebuilds_only_that_deck(
    remote: GitRemote, tmp_path: Path, engine: Engine
) -> None:
    world = wired(tmp_path, engine)
    remote.commit(
        a_deck_tree("examples", "a") | a_deck_tree("examples", "b"), at=_PUSHED_AT
    )
    world.sources.add(a_source_write(remote.url, folder="examples"))
    world.decks.refresh.refresh()
    world.builder.built.clear()

    remote.commit(a_deck_tree("examples", "a", words="two"), at=_LATER)
    world.decks.refresh.refresh()

    assert world.builder.built == ["a"]


@pytest.mark.parametrize(
    "replacement", [{}, {"examples": "a file now\n"}], ids=["missing", "a file"]
)
def test_a_folder_that_goes_missing_ends_its_decks_and_they_return_when_it_does(
    remote: GitRemote, tmp_path: Path, engine: Engine, replacement: dict[str, str]
) -> None:
    world = wired(tmp_path, engine)
    remote.commit(a_deck_tree("examples", "a"), at=_PUSHED_AT)
    stored = world.sources.add(a_source_write(remote.url, folder="examples"))
    assert stored is not None
    world.decks.refresh.refresh()

    remote.remove("examples", at=_LATER)
    if replacement:
        remote.commit(replacement, at=_LATER)
    world.decks.refresh.refresh()
    newest = world.runs.newest(stored.id)

    assert slugs(world) == []
    assert newest is not None
    assert newest.outcome is SourceRunOutcome.SUCCESS

    if replacement:
        (remote.work / "examples").unlink()
    remote.commit(a_deck_tree("examples", "a"), at=_LATER)
    world.decks.refresh.refresh()

    assert slugs(world) == ["a"]


def test_a_decks_row_is_deleted_only_once_its_folder_was_missing_past_the_expiry(
    remote: GitRemote, tmp_path: Path, engine: Engine
) -> None:
    world = wired(tmp_path, engine)
    remote.commit(a_deck_tree("examples", "a"), at=_PUSHED_AT)
    stored = world.sources.add(a_source_write(remote.url, folder="examples"))
    assert stored is not None
    world.decks.refresh.refresh()
    remote.remove("examples", at=_LATER)

    world.decks.refresh.refresh()
    kept = world.store.for_source(stored.id)
    world.clock.advance(REMOVED_DECK_KEPT + timedelta(days=1))
    world.decks.refresh.refresh()

    assert [deck.slug for deck in kept] == ["a"]
    assert world.store.for_source(stored.id) == ()


def test_the_first_source_keeps_a_deck_name_a_second_one_also_carries(
    remote: GitRemote, another_remote: GitRemote, tmp_path: Path, engine: Engine
) -> None:
    world = wired(tmp_path, engine)
    remote.commit(a_deck_tree("examples", "a"), at=_PUSHED_AT)
    another_remote.commit(a_deck_tree("", "a"), at=_PUSHED_AT)
    first = world.sources.add(
        a_source_write(remote.url, name="first", folder="examples")
    )
    world.sources.add(a_source_write(another_remote.url, name="second"))
    assert first is not None

    world.decks.refresh.refresh()

    kept = world.store.get("a")
    assert kept is not None
    assert kept.source_id == first.id


def test_removing_a_source_with_a_folder_takes_its_mirror_and_decks_away(
    remote: GitRemote, tmp_path: Path, engine: Engine
) -> None:
    world = wired(tmp_path, engine)
    remote.commit(a_deck_tree("examples", "a"), at=_PUSHED_AT)
    stored = world.sources.add(a_source_write(remote.url, folder="examples"))
    assert stored is not None
    world.decks.refresh.refresh()
    assert any(world.mirrors.iterdir())

    removed = world.decks.refresh.remove_source(
        stored.name, expected_deck_count=1, expected_run_count=1
    )

    assert removed is not None
    assert (world.sources.all(), world.store.for_source(stored.id)) == ((), ())
    assert not any(world.mirrors.iterdir())


def test_a_webhook_refresh_takes_in_the_decks_of_a_source_with_a_folder(
    remote: GitRemote, tmp_path: Path, engine: Engine
) -> None:
    world = wired(tmp_path, engine)
    offered = "what-the-hook-offers"
    remote.commit(a_deck_tree("examples", "a"), at=_PUSHED_AT)
    written = replace(
        a_source_write(remote.url, folder="examples"),
        hook_secret_hash=hash_webhook_secret(offered),
    )
    stored = world.sources.add(written)
    assert stored is not None
    world.decks.refresh.refresh()
    remote.commit(a_deck_tree("examples", "b"), at=_LATER)

    accepted = world.decks.onboarding.accept_hook(stored.name, offered)

    assert accepted
    assert slugs(world) == ["a", "b"]


@pytest.mark.parametrize("typed", ["examples/", " examples ", "examples"])
def test_a_typed_folder_is_stored_without_surrounding_space_or_a_trailing_slash(
    typed: str,
) -> None:
    store = having()
    decks = decks_over(sources=store)

    added = added_with_folder(
        decks, HTTPS_URL, typed, owner_id=FAKE_OWNER, secret=READ_ONLY
    )

    assert isinstance(added, AddedSource)
    assert [source.folder for source in store.all()] == ["examples"]


@pytest.mark.parametrize("typed", ["/", "a//b", "..", "/x"])
def test_a_malformed_folder_is_refused_and_nothing_is_stored(typed: str) -> None:
    store = having()
    decks = decks_over(sources=store)

    refused = added_with_folder(
        decks, HTTPS_URL, typed, owner_id=FAKE_OWNER, secret=READ_ONLY
    )

    assert refused is SourceRefusal.MALFORMED_FOLDER
    assert store.all() == ()


def test_a_create_with_a_folder_stores_it_on_a_check_made_without_one() -> None:
    store = having()
    decks = decks_over(sources=store)

    added = added_with_folder(
        decks, HTTPS_URL, "examples", owner_id=FAKE_OWNER, secret=READ_ONLY
    )

    assert isinstance(added, AddedSource)
    assert added.source.folder == "examples"


def test_a_source_whose_mirror_is_gone_is_cloned_again_at_its_next_take_in(
    remote: GitRemote, tmp_path: Path
) -> None:
    source = a_source(remote.url)
    remote.commit(_A_TALK, at=_PUSHED_AT)
    fakes = DecksFakes()
    decks = decks_over(
        sources=having(source),
        mirror=folders_under(tmp_path),
        fakes=fakes,
    )
    decks.refresh.refresh()
    mirror = mirrors_under(tmp_path).of(source)
    assert mirror is not None
    shutil.rmtree(mirror.directory)

    decks.refresh.refresh()

    newest = fakes.source_runs.newest(source.id)
    assert newest is not None
    assert newest.outcome is SourceRunOutcome.SUCCESS
    assert mirror.directory.is_dir()
