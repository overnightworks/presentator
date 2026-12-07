"""An ordinary file of a built talk, as a browser asks for it and is answered."""

from http import HTTPStatus
from pathlib import Path
from typing import Final

import pytest

from presentator.contracts.words import SOURCE_LANGUAGE, text
from tests.support.deck_page_support import a_build, a_builder_serving, a_deck_store
from tests.support.lobby import (
    BUILT_TALK,
    EXPORTED_PDF,
    GivenDecks,
    a_configured_source,
)
from tests.support.talk_support import ONLY_THIS_TEST_WROTE_IT, a_talk_host

_SLUG: Final = "hello-deck"
_PROJECTOR: Final = f"/deck/{_SLUG}/"
_PRESENTER: Final = f"/deck/{_SLUG}/presenter/"
_ADDRESS: Final = "git@heimserver:decks.git"


def a_build_next_to_a_secret(tmp_path: Path) -> Path:
    """A build directory with something worth stealing outside and beside it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text(ONLY_THIS_TEST_WROTE_IT, encoding="utf-8")
    build = tmp_path / "build"
    build.mkdir()
    (build / "index.html").write_text("<h1>a talk</h1>", encoding="utf-8")
    (build / "out").symlink_to(outside)
    return build


def _a_built_deck() -> GivenDecks:
    return GivenDecks(
        store=a_deck_store(built=a_build()),
        source=a_configured_source(_ADDRESS),
    )


@pytest.mark.parametrize(
    "crafted",
    [
        "/deck/hello-deck/%2e%2e/outside/secret.txt",
        "/deck/hello-deck/..%2foutside%2fsecret.txt",
        "/deck/hello-deck/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
        "/deck/hello-deck/out/secret.txt",
    ],
    ids=["encoded dots", "encoded separator", "out of the tree", "symlink"],
)
def test_a_path_that_would_leave_the_build_directory_is_refused(
    tmp_path: Path,
    crafted: str,
) -> None:
    signed_in = a_talk_host(
        GivenDecks(
            store=a_deck_store(built=a_build()),
            source=a_configured_source(_ADDRESS),
            builder=a_builder_serving(
                talk=a_build_next_to_a_secret(tmp_path), pdf=EXPORTED_PDF
            ),
        ),
    )

    refused = signed_in.get(crafted)

    assert refused.status_code == HTTPStatus.NOT_FOUND
    assert ONLY_THIS_TEST_WROTE_IT not in refused.text


def test_the_talk_itself_is_still_served_from_inside_that_directory(
    tmp_path: Path,
) -> None:
    signed_in = a_talk_host(
        GivenDecks(
            store=a_deck_store(built=a_build()),
            source=a_configured_source(_ADDRESS),
            builder=a_builder_serving(
                talk=a_build_next_to_a_secret(tmp_path), pdf=EXPORTED_PDF
            ),
        ),
    )

    assert "a talk" in signed_in.get(_PROJECTOR).text


def test_a_nonsense_address_under_a_built_talk_is_the_application() -> None:
    talk_host = a_talk_host(_a_built_deck())
    application = (BUILT_TALK / "index.html").read_bytes()
    nonsense = talk_host.get(f"{_PROJECTOR}this-slide-was-never-written")

    assert nonsense.status_code == HTTPStatus.OK
    assert nonsense.content == application
    assert text(SOURCE_LANGUAGE, "deck.unknownTitle") not in nonsense.text


def test_a_talk_refuses_a_method_that_is_not_a_read() -> None:
    talk_host = a_talk_host(_a_built_deck())

    refused = talk_host.put(_PRESENTER, headers={"sec-fetch-site": "same-origin"})

    assert refused.status_code == HTTPStatus.METHOD_NOT_ALLOWED


def test_a_missing_path_under_a_talk_with_no_application_answers_nothing(
    tmp_path: Path,
) -> None:
    talk = tmp_path / "talk"
    talk.mkdir()
    (talk / "notes.txt").write_text("not an application", encoding="utf-8")
    signed_in = a_talk_host(
        GivenDecks(
            store=a_deck_store(built=a_build()),
            source=a_configured_source(_ADDRESS),
            builder=a_builder_serving(talk=talk, pdf=EXPORTED_PDF),
        ),
    )

    missing = signed_in.get(_PRESENTER)

    assert missing.status_code == HTTPStatus.NOT_FOUND
    assert "not an application" not in missing.text
