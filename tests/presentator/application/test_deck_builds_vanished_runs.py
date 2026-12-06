"""A deck whose built talk vanished from disk is built again."""

from presentator.contracts.decks import BuildOutcome, DeckState
from tests.presentator.application.support.decks_support import (
    OWNER,
    DecksFakes,
    a_folder,
    decks_over,
)
from tests.support.deck_owners import DeckOwners

_A_DECK = "kundenfeedback"


def a_built_deck() -> tuple[DeckOwners, DecksFakes]:
    fakes = DecksFakes()
    decks = decks_over(a_folder(_A_DECK), fakes=fakes)
    decks.refresh.refresh()
    assert fakes.builder.built == [_A_DECK]
    return decks, fakes


def its_run_vanishes(fakes: DecksFakes) -> None:
    fakes.builder.on_disk.clear()


def the_standing_run_is_on_disk(fakes: DecksFakes) -> bool:
    standing = fakes.store.kept[_A_DECK].build
    assert standing is not None
    return standing.run in fakes.builder.on_disk


def test_a_deck_whose_run_vanished_reads_ready_once_the_next_refresh_rebuilt_it() -> (
    None
):
    decks, fakes = a_built_deck()
    its_run_vanishes(fakes)

    decks.refresh.refresh()

    assert fakes.builder.built == [_A_DECK, _A_DECK]
    assert the_standing_run_is_on_disk(fakes)
    page = decks.catalog.page(_A_DECK, viewer=OWNER)
    assert page is not None
    assert page.state is DeckState.READY
    assert [deck.state for deck in decks.catalog.listed(viewer=OWNER)] == [
        DeckState.READY
    ]


def test_a_deck_whose_run_is_on_disk_is_not_built_again() -> None:
    decks, fakes = a_built_deck()

    decks.refresh.refresh()

    assert fakes.builder.built == [_A_DECK]


def test_a_listing_that_did_not_finish_builds_nothing() -> None:
    decks, fakes = a_built_deck()
    its_run_vanishes(fakes)
    fakes.builder.listing_fails = True

    decks.refresh.refresh()

    assert fakes.builder.built == [_A_DECK]


def test_a_vanished_run_whose_rebuild_fails_is_not_built_again_per_refresh() -> None:
    decks, fakes = a_built_deck()
    its_run_vanishes(fakes)
    fakes.builder.fails = True
    decks.refresh.refresh()

    decks.refresh.refresh()
    decks.refresh.refresh()

    assert fakes.builder.built == [_A_DECK, _A_DECK]
    attempt = fakes.store.kept[_A_DECK].attempt
    assert attempt is not None
    assert attempt.outcome is BuildOutcome.FAILED
