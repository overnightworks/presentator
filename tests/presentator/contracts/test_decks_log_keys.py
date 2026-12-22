"""The keys a log line names a deck and a source by."""

from collections.abc import Callable

import pytest

from presentator.contracts.decks import deck_id_of, source_key_of


@pytest.mark.parametrize(
    ("key_of", "named", "key"),
    [
        (deck_id_of, "hello-co-presenter", "97ad11b9e143"),
        (source_key_of, "the-source-that-carried-it", "171ca8261d8b"),
    ],
    ids=["a_deck_by_its_slug", "a_source_by_its_id"],
)
def test_a_line_names_it_by_a_short_digest(
    key_of: Callable[[str], str], named: str, key: str
) -> None:
    assert key_of(named) == key


def test_two_sources_are_named_by_two_keys() -> None:
    assert source_key_of("one-source") != source_key_of("another-source")
