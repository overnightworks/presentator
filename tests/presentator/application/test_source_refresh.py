"""Taking sources in, building their decks, and removing a source with them."""

from datetime import timedelta
from threading import Thread

import pytest

from presentator.application.source_removal import (
    SourceRemovalRefused,
    SourceRemovalStale,
)
from presentator.contracts.decks import (
    DRAFT_MAX_AGE,
    MANIFEST_FILE,
    BuildFailure,
    DeckFolder,
    DeckPage,
    DeckState,
    SourceRemoval,
    SourceRunFailure,
    SourceRunOutcome,
)
from tests.presentator.application.support.build_runner_fake import (
    BUILDS_ROOT,
    FakeBuildRunner,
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
    a_store_that_was_left_building,
    carrying,
    confirmed,
    decks_over,
    having,
    listed_states,
    page_of,
    refreshed,
)
from tests.presentator.application.support.fakes import (
    PATIENCE,
    FakeDeckFolders,
    FakeDeckStore,
    FakeSourceRunStore,
    FrozenClock,
    HeldDeckFolders,
)
from tests.support.deck_owners import DeckOwners
from tests.support.log_lines import events_of, json_logged

_A_LATER_COMMIT = "b7c1d9e0f1a2b3c4d5e6f708192a3b4c5d6e7f80"


_SHORT_LATER_COMMIT = "b7c1d9e"


_WHAT_THE_TOOLCHAIN_SAID = "slides.md:41:3 Unexpected token in frontmatter"


@pytest.mark.parametrize(
    "folder",
    [
        a_folder("without-slides", file_names=frozenset({MANIFEST_FILE})),
        a_folder("without-a-manifest", title=None),
    ],
    ids=["no slides", "no manifest"],
)
def test_a_folder_without_both_files_is_no_deck(folder: DeckFolder) -> None:
    """DK-1."""
    assert refreshed(decks_over(folder)) == ()


def test_a_deck_belongs_to_the_owner_of_the_source_it_came_from() -> None:
    store = FakeDeckStore()

    decks_over(
        a_folder("kundenfeedback"), fakes=DecksFakes(store=store)
    ).refresh.refresh()

    assert [deck.owner_id for deck in store.all()] == [OWNER]


def test_a_deck_whose_commit_was_never_built_is_built_and_then_delivered() -> None:
    clock = FrozenClock(instant=NOW)
    decks = decks_over(a_folder("kundenfeedback"), fakes=DecksFakes(clock=clock))

    decks.refresh.refresh()
    clock.advance(by=timedelta(minutes=12))

    assert page_of(decks, "kundenfeedback").built_at == NOW
    talk = decks.catalog.built_talk("kundenfeedback", viewer=OWNER)
    export = decks.catalog.exported_pdf("kundenfeedback", viewer=OWNER)
    assert talk is not None
    assert export is not None
    assert talk.is_relative_to(BUILDS_ROOT)
    assert export.is_relative_to(BUILDS_ROOT)


def test_a_deck_already_built_at_its_commit_is_not_built_again() -> None:
    builder = FakeBuildRunner()
    decks = decks_over(a_folder("kundenfeedback"), fakes=DecksFakes(builder=builder))

    decks.refresh.refresh()
    decks.refresh.refresh()

    assert builder.built == ["kundenfeedback"]


def test_a_push_builds_the_deck_it_changed_and_leaves_the_others_alone() -> None:
    builder = FakeBuildRunner()
    mirror = carrying(a_folder("kundenfeedback"), a_folder("knowledge-fabric"))
    decks = decks_over(mirror=mirror, fakes=DecksFakes(builder=builder))
    decks.refresh.refresh()

    mirror.carried[SOURCE.id] = (
        a_folder("kundenfeedback", commit=_A_LATER_COMMIT),
        a_folder("knowledge-fabric"),
    )
    decks.refresh.refresh()

    assert builder.built == ["kundenfeedback", "knowledge-fabric", "kundenfeedback"]


def test_a_build_that_failed_leaves_the_talk_that_stands_standing() -> None:
    builder = FakeBuildRunner()
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(mirror=mirror, fakes=DecksFakes(builder=builder))
    decks.refresh.refresh()
    standing = decks.catalog.built_talk("kundenfeedback", viewer=OWNER)
    exported = decks.catalog.exported_pdf("kundenfeedback", viewer=OWNER)
    built_when = page_of(decks, "kundenfeedback").built_at

    builder.fails = True
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback", commit=_A_LATER_COMMIT),)
    decks.refresh.refresh()

    assert decks.catalog.built_talk("kundenfeedback", viewer=OWNER) == standing
    assert decks.catalog.exported_pdf("kundenfeedback", viewer=OWNER) == exported
    standing_page = page_of(decks, "kundenfeedback")
    assert standing_page.built_at == built_when
    assert standing_page.commit == SHORT_COMMIT


@pytest.mark.parametrize(
    "builder",
    [FakeBuildRunner(fails=True), FakeBuildRunner(writes_outside_the_root=True)],
    ids=["the toolchain failed", "the build wrote outside the builds root"],
)
def test_a_deck_nothing_could_build_or_hold_delivers_nothing_and_says_so(
    builder: FakeBuildRunner,
) -> None:
    decks = decks_over(a_folder("kundenfeedback"), fakes=DecksFakes(builder=builder))

    decks.refresh.refresh()

    assert builder.built == ["kundenfeedback"]
    page = page_of(decks, "kundenfeedback")
    assert page.built_at is None
    assert page.state is DeckState.FAILED
    assert page.attempt is not None
    assert page.attempt.failure == BuildFailure.without_words()
    assert decks.catalog.built_talk("kundenfeedback", viewer=OWNER) is None
    assert decks.catalog.exported_pdf("kundenfeedback", viewer=OWNER) is None


def test_a_deck_being_built_says_so_with_the_commit_and_how_long_it_has_run() -> None:
    clock = FrozenClock(instant=NOW)
    builder = FakeBuildRunner()
    decks = decks_over(
        a_folder("kundenfeedback"),
        fakes=DecksFakes(builder=builder, clock=clock),
    )
    seen: list[DeckPage] = []
    builder.while_building = lambda deck: seen.append(
        _after_it_has_run(decks, deck.slug, clock, timedelta(seconds=40)),
    )

    decks.refresh.refresh()

    building = seen[0]
    assert building.state is DeckState.BUILDING
    assert building.attempt is not None
    assert building.attempt.commit == SHORT_COMMIT
    assert building.attempt.started_at == NOW
    assert building.attempt.failure is None


def _after_it_has_run(
    decks: DeckOwners,
    slug: str,
    clock: FrozenClock,
    so_far: timedelta,
) -> DeckPage:
    """That deck's page as a person opens it while the build is under way."""
    clock.advance(by=so_far)
    return page_of(decks, slug)


def test_a_build_that_failed_names_its_commit_and_what_the_toolchain_said() -> None:
    builder = FakeBuildRunner(fails=True, says=_WHAT_THE_TOOLCHAIN_SAID)
    clock = FrozenClock(instant=NOW)
    decks = decks_over(
        a_folder("kundenfeedback"),
        fakes=DecksFakes(builder=builder, clock=clock),
    )

    decks.refresh.refresh()
    clock.advance(by=timedelta(minutes=26))

    page = page_of(decks, "kundenfeedback")
    assert page.state is DeckState.FAILED
    assert page.attempt is not None
    assert page.attempt.commit == SHORT_COMMIT
    assert page.attempt.started_at == NOW
    assert page.attempt.failure == BuildFailure.said(_WHAT_THE_TOOLCHAIN_SAID)
    assert listed_states(decks) == [DeckState.FAILED]


def test_a_failed_build_leaves_the_standing_talk_where_it_is_and_says_failed() -> None:
    builder = FakeBuildRunner()
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(mirror=mirror, fakes=DecksFakes(builder=builder))
    decks.refresh.refresh()
    standing = decks.catalog.built_talk("kundenfeedback", viewer=OWNER)

    builder.fails = True
    builder.says = _WHAT_THE_TOOLCHAIN_SAID
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback", commit=_A_LATER_COMMIT),)
    decks.refresh.refresh()

    page = page_of(decks, "kundenfeedback")
    assert page.state is DeckState.FAILED
    assert page.commit == SHORT_COMMIT
    assert page.attempt is not None
    assert page.attempt.commit == _SHORT_LATER_COMMIT
    assert decks.catalog.built_talk("kundenfeedback", viewer=OWNER) == standing


def test_a_commit_that_failed_is_not_built_again_until_the_folder_moves() -> None:
    builder = FakeBuildRunner(fails=True, says=_WHAT_THE_TOOLCHAIN_SAID)
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(mirror=mirror, fakes=DecksFakes(builder=builder))

    decks.refresh.refresh()
    decks.refresh.refresh()
    tried_while_nothing_moved = list(builder.built)
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback", commit=_A_LATER_COMMIT),)
    decks.refresh.refresh()

    assert tried_while_nothing_moved == ["kundenfeedback"]
    assert builder.built == ["kundenfeedback", "kundenfeedback"]


def test_a_build_that_works_again_leaves_no_failure_behind() -> None:
    builder = FakeBuildRunner(fails=True, says=_WHAT_THE_TOOLCHAIN_SAID)
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(mirror=mirror, fakes=DecksFakes(builder=builder))
    decks.refresh.refresh()

    builder.fails = False
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback", commit=_A_LATER_COMMIT),)
    decks.refresh.refresh()

    page = page_of(decks, "kundenfeedback")
    assert page.state is DeckState.READY
    assert page.attempt is None
    assert listed_states(decks) == [DeckState.READY]


def test_a_revert_to_the_talk_that_stands_is_ready_again_without_building() -> None:
    builder = FakeBuildRunner()
    clock = FrozenClock(instant=NOW)
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(
        mirror=mirror,
        fakes=DecksFakes(builder=builder, clock=clock),
    )
    decks.refresh.refresh()
    standing = decks.catalog.built_talk("kundenfeedback", viewer=OWNER)

    clock.advance(by=timedelta(minutes=10))
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback", commit=_A_LATER_COMMIT),)
    builder.fails = True
    builder.says = _WHAT_THE_TOOLCHAIN_SAID
    decks.refresh.refresh()
    while_the_push_was_broken = page_of(decks, "kundenfeedback")
    tried_before_the_revert = list(builder.built)

    clock.advance(by=timedelta(minutes=5))
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback"),)
    decks.refresh.refresh()

    reverted = page_of(decks, "kundenfeedback")
    assert while_the_push_was_broken.state is DeckState.FAILED
    assert reverted.state is DeckState.READY
    assert reverted.attempt is None
    assert reverted.commit == SHORT_COMMIT
    # The talk that stands is the one that was built before the broken push:
    # its own build time, and no second run of the toolchain.
    assert reverted.built_at == NOW
    assert decks.catalog.built_talk("kundenfeedback", viewer=OWNER) == standing
    assert builder.built == tried_before_the_revert
    assert listed_states(decks) == [DeckState.READY]


@pytest.mark.parametrize(
    "started_ago",
    [timedelta(hours=1), timedelta(seconds=1)],
    ids=["long ago", "a moment ago"],
)
def test_a_build_found_running_is_built_again(started_ago: timedelta) -> None:
    """DK-19: a build found running is interrupted and built again."""
    builder = FakeBuildRunner()
    decks = decks_over(
        a_folder("kundenfeedback"),
        fakes=DecksFakes(
            store=a_store_that_was_left_building(started_ago=started_ago),
            builder=builder,
        ),
    )

    decks.refresh.refresh()

    page = page_of(decks, "kundenfeedback")
    assert page.state is DeckState.READY
    assert page.attempt is None
    assert builder.built == ["kundenfeedback"]


@pytest.mark.parametrize(
    "slug",
    [
        "deck/with-a-separator",
        "deck\\with-a-separator",
        'deck"with-a-quote',
        "deck\nwith-a-line-break",
        "..",
        "",
    ],
    ids=["separator", "backslash", "quote", "line break", "one folder up", "nothing"],
)
def test_a_slug_that_is_no_folders_own_name_hands_over_no_pdf(slug: str) -> None:
    decks = decks_over(a_folder(slug))
    decks.refresh.refresh()

    assert decks.catalog.exported_pdf(slug, viewer=OWNER) is None


def test_taking_a_pushed_deck_in_again_leaves_what_it_delivers_standing() -> None:
    decks = decks_over(a_folder("kundenfeedback"))
    decks.refresh.refresh()
    standing = decks.catalog.built_talk("kundenfeedback", viewer=OWNER)
    exported = decks.catalog.exported_pdf("kundenfeedback", viewer=OWNER)

    decks.refresh.refresh()

    assert decks.catalog.built_talk("kundenfeedback", viewer=OWNER) == standing
    assert decks.catalog.exported_pdf("kundenfeedback", viewer=OWNER) == exported


def test_a_flood_of_refreshes_takes_the_source_in_once_at_a_time() -> None:
    held = HeldDeckFolders(found=(a_folder("kundenfeedback"),))
    decks = decks_over(mirror=held)
    first = Thread(target=decks.refresh.refresh)
    flood = [Thread(target=decks.refresh.refresh) for _ in range(4)]

    first.start()
    assert held.entered.wait(PATIENCE.total_seconds())
    for asking_again in flood:
        asking_again.start()
    for asking_again in flood:
        asking_again.join(PATIENCE.total_seconds())
    reads_while_one_ran = held.reads

    held.release.set()
    first.join(PATIENCE.total_seconds())
    decks.refresh.refresh()

    assert reads_while_one_ran == 1
    assert held.at_once == 1
    assert held.reads == reads_while_one_ran + 1
    assert [deck.slug for deck in decks.catalog.listed(viewer=OWNER)] == [
        "kundenfeedback"
    ]


def test_a_folder_pushed_again_is_the_same_deck_with_the_same_owner() -> None:
    mirror = carrying(a_folder("kundenfeedback", title="Feedback"))
    store = FakeDeckStore()
    decks = decks_over(mirror=mirror, fakes=DecksFakes(store=store))
    refreshed(decks)

    mirror.carried[SOURCE.id] = ()
    while_it_was_gone = refreshed(decks)
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback", title="Feedback"),)
    after_it_came_back = refreshed(decks)

    assert while_it_was_gone == ()
    assert [deck.slug for deck in after_it_came_back] == ["kundenfeedback"]
    assert [deck.owner_id for deck in store.all()] == [OWNER]


def test_a_folder_name_another_source_carries_stays_with_the_source_that_had_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """DK-12."""
    store = FakeDeckStore()
    decks = decks_over(
        sources=having(SOURCE, ANOTHER_SOURCE),
        mirror=FakeDeckFolders(
            carried={
                SOURCE.id: (a_folder("kundenfeedback", title="The first"),),
                ANOTHER_SOURCE.id: (a_folder("kundenfeedback", title="The second"),),
            },
        ),
        fakes=DecksFakes(store=store),
    )

    with json_logged(capsys) as logged:
        listed = refreshed(decks)

    assert {deck.slug: deck.title for deck in listed} == {"kundenfeedback": "The first"}
    assert [deck.source_id for deck in store.all()] == [SOURCE.id]
    [refusal] = events_of(logged, "take_in.refused")
    assert refusal["source_id"] == ANOTHER_SOURCE.id
    assert refusal["reason"] == "name_held_by_another_source"
    assert "kundenfeedback" not in logged.text


def test_a_deck_is_built_out_of_the_source_that_carried_it() -> None:
    builder = FakeBuildRunner()
    decks = decks_over(
        sources=having(SOURCE, ANOTHER_SOURCE),
        mirror=FakeDeckFolders(
            carried={
                SOURCE.id: (a_folder("kundenfeedback"),),
                ANOTHER_SOURCE.id: (a_folder("knowledge-fabric"),),
            },
        ),
        fakes=DecksFakes(builder=builder),
    )

    decks.refresh.refresh()

    assert builder.from_source == {
        "kundenfeedback": SOURCE.id,
        "knowledge-fabric": ANOTHER_SOURCE.id,
    }


def test_a_source_that_cannot_be_read_stops_no_other_sources_refresh() -> None:
    mirror = FakeDeckFolders(
        carried={
            SOURCE.id: (a_folder("kundenfeedback"),),
            ANOTHER_SOURCE.id: (a_folder("knowledge-fabric"),),
        },
    )
    decks = decks_over(sources=having(SOURCE, ANOTHER_SOURCE), mirror=mirror)
    refreshed(decks)

    mirror.carried[SOURCE.id] = None
    mirror.carried[ANOTHER_SOURCE.id] = (
        a_folder("knowledge-fabric"),
        a_folder("pushed-while-the-other-was-unreadable"),
    )
    while_one_source_was_unreadable = refreshed(decks)

    assert sorted(deck.slug for deck in while_one_source_was_unreadable) == [
        "knowledge-fabric",
        "kundenfeedback",
        "pushed-while-the-other-was-unreadable",
    ]


def test_a_poll_that_reaches_a_source_records_a_run_carrying_its_commit() -> None:
    run_store = FakeSourceRunStore()
    mirror = FakeDeckFolders(
        carried={SOURCE.id: (a_folder("kundenfeedback"),)},
        commits={SOURCE.id: COMMIT},
    )
    decks = decks_over(mirror=mirror, fakes=DecksFakes(source_runs=run_store))

    decks.refresh.refresh()

    run = run_store.newest(SOURCE.id)
    assert run is not None
    assert run.source_id == SOURCE.id
    assert run.at == NOW
    assert run.outcome is SourceRunOutcome.SUCCESS
    assert run.commit == COMMIT
    assert run.reason is None


def test_an_unreachable_source_records_a_failed_run_naming_why() -> None:
    run_store = FakeSourceRunStore()
    mirror = FakeDeckFolders(
        carried={SOURCE.id: None},
        failures={SOURCE.id: SourceRunFailure.CREDENTIAL_UNRESOLVABLE},
    )
    decks = decks_over(mirror=mirror, fakes=DecksFakes(source_runs=run_store))

    decks.refresh.refresh()

    run = run_store.newest(SOURCE.id)
    assert run is not None
    assert run.at == NOW
    assert run.outcome is SourceRunOutcome.FAILURE
    assert run.commit is None
    assert run.reason is SourceRunFailure.CREDENTIAL_UNRESOLVABLE


def test_refreshing_one_source_leaves_another_unpolled() -> None:
    run_store = FakeSourceRunStore()
    decks = decks_over(
        sources=having(SOURCE, ANOTHER_SOURCE),
        mirror=FakeDeckFolders(
            carried={
                SOURCE.id: (a_folder("kundenfeedback"),),
                ANOTHER_SOURCE.id: (a_folder("knowledge-fabric"),),
            },
        ),
        fakes=DecksFakes(source_runs=run_store),
    )

    assert decks.refresh.refresh_named(SOURCE.name) is not None
    assert run_store.newest(SOURCE.id) is not None
    assert run_store.newest(ANOTHER_SOURCE.id) is None


def test_refreshing_a_name_this_instance_does_not_have_does_nothing() -> None:
    run_store = FakeSourceRunStore()
    decks = decks_over(fakes=DecksFakes(source_runs=run_store))

    assert decks.refresh.refresh_named("no-such-source") is None
    assert run_store.newest(SOURCE.id) is None


def test_each_sources_run_is_recorded_under_its_own_id() -> None:
    run_store = FakeSourceRunStore()
    mirror = FakeDeckFolders(
        carried={
            SOURCE.id: (a_folder("kundenfeedback"),),
            ANOTHER_SOURCE.id: None,
        },
    )
    decks = decks_over(
        sources=having(SOURCE, ANOTHER_SOURCE),
        mirror=mirror,
        fakes=DecksFakes(source_runs=run_store),
    )

    decks.refresh.refresh()

    first_run = run_store.newest(SOURCE.id)
    second_run = run_store.newest(ANOTHER_SOURCE.id)
    assert first_run is not None
    assert second_run is not None
    assert first_run.outcome is SourceRunOutcome.SUCCESS
    assert second_run.outcome is SourceRunOutcome.FAILURE


def test_a_refresh_sweeps_drafts_a_day_old() -> None:
    clock = FrozenClock(instant=NOW)
    decks = decks_over(fakes=DecksFakes(clock=clock))
    stale = decks.refresh.key_drafts.mint(OWNER, at=NOW)

    clock.advance(by=DRAFT_MAX_AGE + timedelta(seconds=1))
    decks.refresh.refresh()

    # The row itself is gone, not merely too old for `unconsumed_for`'s own
    # filter: a bind of its exact id, which ignores age, finds nothing either.
    assert decks.refresh.key_drafts.bind(stale.id, owner_id=OWNER) is None


def test_removal_names_the_source_and_its_deck_and_run_counts() -> None:
    run_store = FakeSourceRunStore()
    decks = decks_over(
        a_folder("kundenfeedback"),
        a_folder("knowledge-fabric"),
        fakes=DecksFakes(source_runs=run_store),
    )
    decks.refresh.refresh()

    removal = decks.refresh.removal(SOURCE.name)

    assert removal == SourceRemoval(name=SOURCE.name, deck_count=2, run_count=1)


def test_removal_counts_a_deck_marked_removed_the_same_as_a_listed_one() -> None:
    mirror = carrying(a_folder("kundenfeedback"), a_folder("knowledge-fabric"))
    decks = decks_over(mirror=mirror, sources=having(SOURCE))
    decks.refresh.refresh()
    mirror.carried[SOURCE.id] = (a_folder("kundenfeedback"),)
    decks.refresh.refresh()

    removal = decks.refresh.removal(SOURCE.name)

    assert removal == SourceRemoval(name=SOURCE.name, deck_count=2, run_count=2)
    assert [deck.slug for deck in decks.catalog.listed(viewer=OWNER)] == [
        "kundenfeedback"
    ]


def test_removal_of_a_name_this_instance_does_not_have_is_nothing() -> None:
    assert decks_over().refresh.removal("no-such-source") is None
    assert confirmed(decks_over(), "no-such-source") is None


def test_removal_does_not_change_anything_until_remove_source_is_called() -> None:
    store = having(SOURCE)
    decks = decks_over(a_folder("kundenfeedback"), sources=store)
    decks.refresh.refresh()

    decks.refresh.removal(SOURCE.name)

    assert store.all() == (SOURCE,)
    assert [deck.slug for deck in decks.catalog.listed(viewer=OWNER)] == [
        "kundenfeedback"
    ]


def test_removing_a_source_deletes_its_rows_forgets_its_mirror_and_its_builds() -> None:
    store = having(SOURCE)
    mirror = carrying(a_folder("kundenfeedback"))
    fakes = DecksFakes()
    decks = decks_over(sources=store, mirror=mirror, fakes=fakes)
    decks.refresh.refresh()
    built = fakes.store.get("kundenfeedback")
    assert built is not None
    assert built.build is not None

    removed = confirmed(decks, SOURCE.name)

    assert removed == SourceRemoval(name=SOURCE.name, deck_count=1, run_count=1)
    assert store.all() == ()
    assert fakes.store.all() == ()
    assert fakes.store.get("kundenfeedback") is None
    assert fakes.builder.removed == [built.build.run]
    assert mirror.forgotten == [SOURCE.id]
    assert fakes.source_runs.recent(SOURCE.id) == ()


def test_removing_a_source_leaves_another_sources_decks_and_runs_alone() -> None:
    store = having(SOURCE, ANOTHER_SOURCE)
    carried = FakeDeckFolders(
        carried={
            SOURCE.id: (a_folder("kundenfeedback"),),
            ANOTHER_SOURCE.id: (a_folder("knowledge-fabric"),),
        },
    )
    fakes = DecksFakes()
    decks = decks_over(sources=store, mirror=carried, fakes=fakes)
    decks.refresh.refresh()

    confirmed(decks, SOURCE.name)

    assert store.all() == (ANOTHER_SOURCE,)
    assert [deck.slug for deck in fakes.store.all()] == ["knowledge-fabric"]
    assert fakes.source_runs.recent(ANOTHER_SOURCE.id) != ()
    assert carried.forgotten == [SOURCE.id]


def test_a_stale_confirm_is_refused_and_deletes_nothing() -> None:
    store = having(SOURCE)
    mirror = carrying(a_folder("kundenfeedback"))
    decks = decks_over(sources=store, mirror=mirror)
    decks.refresh.refresh()
    stale = decks.refresh.removal(SOURCE.name)
    assert stale is not None
    mirror.carried[SOURCE.id] = (
        a_folder("kundenfeedback"),
        a_folder("knowledge-fabric"),
    )
    decks.refresh.refresh()

    outcome = decks.refresh.remove_source(
        SOURCE.name,
        expected_deck_count=stale.deck_count,
        expected_run_count=stale.run_count,
    )

    assert outcome == SourceRemovalStale(
        current=SourceRemoval(name=SOURCE.name, deck_count=2, run_count=2),
    )
    assert store.all() == (SOURCE,)
    assert {deck.slug for deck in decks.catalog.listed(viewer=OWNER)} == {
        "knowledge-fabric",
        "kundenfeedback",
    }


@pytest.mark.parametrize(
    ("stuck_mirror", "stuck_build"),
    [
        pytest.param(True, False, id="mirror stuck"),
        pytest.param(False, True, id="build stuck"),
    ],
)
def test_a_stuck_mirror_or_build_refuses_the_removal_and_deletes_nothing(
    *,
    stuck_mirror: bool,
    stuck_build: bool,
) -> None:
    store = having(SOURCE)
    mirror = FakeDeckFolders(
        carried={SOURCE.id: (a_folder("kundenfeedback"),)},
        stuck=frozenset({SOURCE.id}) if stuck_mirror else frozenset(),
    )
    builder = FakeBuildRunner()
    fakes = DecksFakes(builder=builder)
    decks = decks_over(sources=store, mirror=mirror, fakes=fakes)
    decks.refresh.refresh()
    if stuck_build:
        built = fakes.store.get("kundenfeedback")
        assert built is not None
        assert built.build is not None
        builder.stuck = frozenset(builder.on_disk)

    outcome = confirmed(decks, SOURCE.name)

    assert isinstance(outcome, SourceRemovalRefused)
    assert store.all() == (SOURCE,)
    assert fakes.store.all() != ()
    assert mirror.forgotten == [SOURCE.id]


def test_removing_a_source_waits_for_a_refresh_then_checks_the_fresh_count() -> None:
    held = HeldDeckFolders(found=(a_folder("kundenfeedback"),))
    store = having(SOURCE)
    decks = decks_over(mirror=held, sources=store)
    refreshing = Thread(target=decks.refresh.refresh)
    refreshing.start()
    assert held.entered.wait(PATIENCE.total_seconds())

    outcome: list[SourceRemoval | SourceRemovalRefused | SourceRemovalStale | None] = []

    def remove_now() -> None:
        outcome.append(
            decks.refresh.remove_source(
                SOURCE.name,
                expected_deck_count=0,
                expected_run_count=0,
            ),
        )

    removing = Thread(target=remove_now)
    removing.start()
    removing.join(timeout=0.05)
    still_waiting = removing.is_alive()
    untouched = store.all()

    held.release.set()
    refreshing.join(PATIENCE.total_seconds())
    removing.join(PATIENCE.total_seconds())

    assert still_waiting
    assert untouched == (SOURCE,)
    assert outcome == [
        SourceRemovalStale(
            current=SourceRemoval(name=SOURCE.name, deck_count=1, run_count=1),
        ),
    ]
    assert store.all() == (SOURCE,)
