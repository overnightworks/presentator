"""German sentence boundaries."""

import pytest

from presentator.adapters.sentences import split_sentences
from presentator.application.spoken_answer import SpokenAnswer

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("text", "sentences"),
    [
        ("Das ist Dr. Müller. Er kommt.", ("Das ist Dr. Müller.", "Er kommt.")),
        ("Er kommt z. B. morgen. Ja.", ("Er kommt z. B. morgen.", "Ja.")),
        ("Am 3. Mai kommt er. Ja.", ("Am 3. Mai kommt er.", "Ja.")),
        ("Er wurde 3. Dann kam er.", ("Er wurde 3. Dann kam er.",)),
        ("Gut! Wirklich? Ja.", ("Gut!", "Wirklich?", "Ja.")),
        ("Hallo. Wie geht", ("Hallo.", "Wie geht")),
        ("", ()),
    ],
)
def test_text_splits_into_german_sentences(
    text: str, sentences: tuple[str, ...]
) -> None:
    assert split_sentences(text) == sentences


@pytest.mark.parametrize(
    ("first_chunk", "second_chunk", "released"),
    [
        pytest.param(
            "Am 3. M",
            "ai kommt er. Ja",
            ("Am 3. Mai kommt er.",),
            id="a streamed ordinal is not released as a sentence",
        ),
        pytest.param(
            "Das ist Dr.",
            " Müller. Er",
            ("Das ist Dr. Müller.",),
            id="a streamed abbreviation is not released as a sentence",
        ),
    ],
)
def test_a_streamed_sentence_is_held_until_its_boundary_is_certain(
    first_chunk: str, second_chunk: str, released: tuple[str, ...]
) -> None:
    answer = SpokenAnswer(split_sentences)
    assert answer.feed(first_chunk) == ()
    assert answer.feed(second_chunk) == released


@pytest.mark.parametrize("gap", ["\n", "  ", "\n\n"])
def test_streamed_ordinal_followed_by_any_whitespace_is_released_whole(
    gap: str,
) -> None:
    answer = SpokenAnswer(split_sentences)
    assert answer.feed(f"Am 3.{gap}Mai kommt er. Ja") == (f"Am 3.{gap}Mai kommt er.",)
