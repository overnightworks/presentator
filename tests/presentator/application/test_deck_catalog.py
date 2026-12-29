"""What the lobby lists and shows of the decks and sources it holds."""

from datetime import timedelta

import pytest

from presentator.contracts.decks import (
    RECENT_SOURCE_RUNS,
    DeckState,
    SourceDeck,
    SourceRun,
    SourceRunFailure,
    SourceRunOutcome,
    SourceState,
)
from tests.presentator.application.support.build_runner_fake import (
    FakeBuildRunner,
    FakeToolchainThemes,
)
from tests.presentator.application.support.decks_support import (
    ANOTHER_SOURCE,
    COMMIT,
    NOW,
    OWNER,
    SHORT_COMMIT,
    SOURCE,
    DecksFakes,
    a_folder,
    carrying,
    decks_over,
    having,
    listed_states,
    page_of,
    refreshed,
)
from tests.presentator.application.support.fakes import (
    FakeDeckFolders,
    FakeDeckStore,
    FakeSourceRunStore,
)


def test_the_most_recently_changed_deck_is_listed_first_and_equals_by_slug() -> None:
    decks = decks_over(
        a_folder("older", changed_ago=timedelta(days=6)),
        a_folder("b-newer"),
        a_folder("a-newer"),
    )
    listed = refreshed(decks)

    assert [deck.slug for deck in listed] == ["a-newer", "b-newer", "older"]


@pytest.mark.parametrize(
    "name",
    ["..", "a/b"],
    ids=["one folder up", "a nested path"],
)
def test_a_folder_that_is_no_folders_own_name_is_neither_listed_nor_built(
    name: str,
) -> None:
    builder = FakeBuildRunner()
    decks = decks_over(a_folder(name), fakes=DecksFakes(builder=builder))

    decks.refresh.refresh()

    assert decks.catalog.listed(viewer=OWNER) == ()
    assert builder.built == []


def test_the_folder_name_stays_the_address_when_the_title_changes() -> None:
    """DK-2."""
    mirror = carrying(a_folder("knowledge-fabric", title="Fabric"))
    decks = decks_over(mirror=mirror)
    first = refreshed(decks)

    mirror.carried[SOURCE.id] = (a_folder("knowledge-fabric", title="Fabric v2"),)
    renamed = refreshed(decks)

    assert [deck.slug for deck in first] == ["knowledge-fabric"]
    assert [(deck.slug, deck.title) for deck in renamed] == [
        ("knowledge-fabric", "Fabric v2"),
    ]


def test_without_a_configured_source_there_is_no_list_and_no_address() -> None:
    decks = decks_over(a_folder("kundenfeedback"), sources=having())

    assert refreshed(decks) == ()
    assert decks.catalog.source_address(viewer=OWNER) is None


def test_the_empty_list_can_name_the_configured_address() -> None:
    assert decks_over().catalog.source_address(viewer=OWNER) == SOURCE.url


def test_a_deck_page_names_the_title_the_source_and_the_short_commit() -> None:
    decks = decks_over(a_folder("kundenfeedback", title="Kundenfeedback Q3"))
    decks.refresh.refresh()

    page = page_of(decks, "kundenfeedback")

    assert (page.slug, page.title) == ("kundenfeedback", "Kundenfeedback Q3")
    assert page.source == SOURCE.url
    assert page.commit == SHORT_COMMIT


def test_a_deck_page_names_the_themes_the_toolchain_carries() -> None:
    themes = ("apple-basic", "default", "seriph")
    decks = decks_over(
        a_folder("kundenfeedback"),
        fakes=DecksFakes(toolchain_themes=FakeToolchainThemes(names_to_return=themes)),
    )
    decks.refresh.refresh()

    page = page_of(decks, "kundenfeedback")

    assert page.themes == themes


def test_a_deck_page_names_no_themes_while_the_toolchain_cannot_be_read() -> None:
    decks = decks_over(
        a_folder("kundenfeedback"),
        fakes=DecksFakes(toolchain_themes=FakeToolchainThemes(names_to_return=None)),
    )
    decks.refresh.refresh()

    page = page_of(decks, "kundenfeedback")

    assert page.themes is None


def test_a_slug_no_folder_carries_has_no_page_no_talk_and_no_pdf() -> None:
    decks = decks_over(a_folder("kundenfeedback"))
    decks.refresh.refresh()

    assert decks.catalog.page("never-pushed", viewer=OWNER) is None
    assert decks.catalog.built_talk("never-pushed", viewer=OWNER) is None
    assert decks.catalog.exported_pdf("never-pushed", viewer=OWNER) is None


def test_a_deck_being_built_is_building_in_the_list() -> None:
    builder = FakeBuildRunner()
    decks = decks_over(
        a_folder("kundenfeedback", changed_ago=timedelta(minutes=2)),
        a_folder("knowledge-fabric", changed_ago=timedelta(days=1)),
        fakes=DecksFakes(builder=builder),
    )
    seen: list[list[DeckState]] = []
    builder.while_building = lambda _: seen.append(listed_states(decks))

    decks.refresh.refresh()

    assert seen[0] == [DeckState.BUILDING, DeckState.NEVER_BUILT]


def test_a_deck_page_names_no_source_while_none_is_configured() -> None:
    store = FakeDeckStore()
    decks_over(
        a_folder("kundenfeedback"), fakes=DecksFakes(store=store)
    ).refresh.refresh()

    page = page_of(
        decks_over(sources=having(), fakes=DecksFakes(store=store)),
        "kundenfeedback",
    )

    assert page.source is None
    assert page.commit == SHORT_COMMIT


def test_the_list_shows_the_last_refresh_and_reads_no_source() -> None:
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(mirror=mirror)

    before_any_refresh = decks.catalog.listed(viewer=OWNER)
    decks.refresh.refresh()
    mirror.carried[SOURCE.id] = (a_folder("pushed-after-the-refresh"),)

    assert before_any_refresh == ()
    assert [deck.slug for deck in decks.catalog.listed(viewer=OWNER)] == [
        "kundenfeedback"
    ]


def test_a_folder_the_source_no_longer_carries_leaves_the_list() -> None:
    mirror = carrying(a_folder("alter-vortrag"), a_folder("kundenfeedback"))
    decks = decks_over(mirror=mirror)
    refreshed(decks)

    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback"),)
    after_the_delete = refreshed(decks)

    assert [deck.slug for deck in after_the_delete] == ["kundenfeedback"]


def test_a_source_that_cannot_be_read_leaves_every_deck_listed() -> None:
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(mirror=mirror)
    refreshed(decks)

    mirror.carried[SOURCE.id] = None
    while_the_source_was_unreadable = refreshed(decks)

    assert [deck.slug for deck in while_the_source_was_unreadable] == ["kundenfeedback"]


def test_two_sources_each_list_their_own_decks() -> None:
    store = FakeDeckStore()
    decks = decks_over(
        sources=having(SOURCE, ANOTHER_SOURCE),
        mirror=FakeDeckFolders(
            carried={
                SOURCE.id: (a_folder("kundenfeedback"),),
                ANOTHER_SOURCE.id: (a_folder("knowledge-fabric"),),
            },
        ),
        fakes=DecksFakes(store=store),
    )

    listed = refreshed(decks)

    assert sorted(deck.slug for deck in listed) == [
        "knowledge-fabric",
        "kundenfeedback",
    ]
    assert {deck.slug: deck.source_id for deck in store.all()} == {
        "kundenfeedback": SOURCE.id,
        "knowledge-fabric": ANOTHER_SOURCE.id,
    }


def test_a_folder_deleted_in_one_source_leaves_the_other_sources_decks_listed() -> None:
    mirror = FakeDeckFolders(
        carried={
            SOURCE.id: (a_folder("kundenfeedback"),),
            ANOTHER_SOURCE.id: (a_folder("knowledge-fabric"),),
        },
    )
    decks = decks_over(sources=having(SOURCE, ANOTHER_SOURCE), mirror=mirror)
    refreshed(decks)

    mirror.carried[SOURCE.id] = ()
    after_the_delete = refreshed(decks)

    assert [deck.slug for deck in after_the_delete] == ["knowledge-fabric"]


def test_a_deck_page_names_the_address_of_the_source_that_carried_it() -> None:
    decks = decks_over(
        sources=having(SOURCE, ANOTHER_SOURCE),
        mirror=FakeDeckFolders(
            carried={
                SOURCE.id: (a_folder("kundenfeedback"),),
                ANOTHER_SOURCE.id: (a_folder("knowledge-fabric"),),
            },
        ),
    )
    decks.refresh.refresh()

    assert page_of(decks, "kundenfeedback").source == SOURCE.url
    assert page_of(decks, "knowledge-fabric").source == ANOTHER_SOURCE.url


def test_an_empty_list_names_no_address_while_two_sources_could_carry_a_deck() -> None:
    decks = decks_over(sources=having(SOURCE, ANOTHER_SOURCE))

    assert refreshed(decks) == ()
    assert decks.catalog.source_address(viewer=OWNER) is None


def test_a_source_nobody_has_polled_lists_as_never_fetched() -> None:
    (row,) = decks_over().catalog.listed_sources(viewer=OWNER)

    assert (row.state, row.fetched_at) == (SourceState.NEVER_FETCHED, None)


def test_a_successful_newest_run_lists_as_reachable_with_that_runs_stored_instant() -> (
    None
):
    runs = FakeSourceRunStore()
    runs.record(
        SourceRun(
            source_id=SOURCE.id,
            at=NOW - timedelta(minutes=3),
            outcome=SourceRunOutcome.SUCCESS,
            commit=COMMIT,
            reason=None,
        ),
    )

    listed = decks_over(fakes=DecksFakes(source_runs=runs)).catalog.listed_sources(
        viewer=OWNER
    )

    assert listed[0].state is SourceState.REACHABLE
    assert listed[0].fetched_at == NOW - timedelta(minutes=3)


@pytest.mark.parametrize(
    ("reason", "state", "age"),
    [
        pytest.param(
            SourceRunFailure.CREDENTIAL_UNRESOLVABLE,
            SourceState.ERROR,
            timedelta(hours=2),
            id="an unresolvable credential lists as error",
        ),
        pytest.param(
            SourceRunFailure.REFUSED,
            SourceState.REFUSED,
            timedelta(minutes=5),
            id="a refused login lists as refused rather than error",
        ),
        pytest.param(
            SourceRunFailure.FAILED,
            SourceState.FAILED,
            timedelta(minutes=7),
            id="a host that answered with something else lists as failed",
        ),
    ],
)
def test_a_failed_newest_run_lists_as_the_state_of_its_reason(
    reason: SourceRunFailure, state: SourceState, age: timedelta
) -> None:
    runs = FakeSourceRunStore()
    runs.record(
        SourceRun(
            source_id=SOURCE.id,
            at=NOW - age,
            outcome=SourceRunOutcome.FAILURE,
            commit=None,
            reason=reason,
        ),
    )

    listed = decks_over(fakes=DecksFakes(source_runs=runs)).catalog.listed_sources(
        viewer=OWNER
    )

    assert listed[0].state is state
    assert listed[0].fetched_at == NOW - age


def test_the_list_reads_the_newest_run_only() -> None:
    runs = FakeSourceRunStore()
    runs.record(
        SourceRun(
            source_id=SOURCE.id,
            at=NOW - timedelta(hours=1),
            outcome=SourceRunOutcome.SUCCESS,
            commit=COMMIT,
            reason=None,
        ),
    )
    runs.record(
        SourceRun(
            source_id=SOURCE.id,
            at=NOW - timedelta(minutes=2),
            outcome=SourceRunOutcome.FAILURE,
            commit=None,
            reason=SourceRunFailure.UNREACHABLE,
        ),
    )

    listed = decks_over(fakes=DecksFakes(source_runs=runs)).catalog.listed_sources(
        viewer=OWNER
    )

    assert listed[0].state is SourceState.ERROR
    assert listed[0].fetched_at == NOW - timedelta(minutes=2)


def test_the_source_page_names_state_newest_runs_and_the_decks_from_here() -> None:
    run_store = FakeSourceRunStore()
    decks = decks_over(
        a_folder("knowledge-fabric", title="Knowledge Fabric"),
        a_folder("kundenfeedback", title="Kundenfeedback"),
        fakes=DecksFakes(source_runs=run_store),
    )
    run_store.record(
        SourceRun(
            source_id=SOURCE.id,
            at=NOW - timedelta(minutes=13),
            outcome=SourceRunOutcome.FAILURE,
            commit=None,
            reason=SourceRunFailure.UNREACHABLE,
        ),
    )
    run_store.record(
        SourceRun(
            source_id=SOURCE.id,
            at=NOW - timedelta(minutes=8),
            outcome=SourceRunOutcome.SUCCESS,
            commit="c40b7e1aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            reason=None,
        ),
    )
    decks.refresh.refresh()

    page = decks.catalog.shown_source(SOURCE.name, viewer=OWNER)

    assert page is not None
    assert page.name == SOURCE.name
    assert page.url == SOURCE.url
    assert page.state is SourceState.REACHABLE
    assert page.runs[0].commit == SHORT_COMMIT
    assert page.runs[-1].reason is SourceRunFailure.UNREACHABLE
    assert len(page.runs) == RECENT_SOURCE_RUNS
    assert page.decks == (
        SourceDeck(slug="knowledge-fabric", title="Knowledge Fabric"),
        SourceDeck(slug="kundenfeedback", title="Kundenfeedback"),
    )


def test_a_name_this_instance_does_not_have_has_no_source_page() -> None:
    assert decks_over().catalog.shown_source("no-such-source", viewer=OWNER) is None
