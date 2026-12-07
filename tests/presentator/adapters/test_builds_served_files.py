"""A built talk's ordinary files, as a browser asks for them over real builds."""

from http import HTTPStatus
from pathlib import Path
from typing import Final
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from tests.support.deck_page_support import a_build, a_deck_store
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_TALK_ADDRESS,
    THE_EXAMPLE_RUN,
    GivenDecks,
    a_configured_source,
)
from tests.support.run_objects import DirectoryRunObjects
from tests.support.swapped_build import a_swapped_build, real_builds_under
from tests.support.talk_support import a_talk_host, two_hosts

pytestmark = pytest.mark.integration

_SLUG: Final = "hello-deck"
_PROJECTOR: Final = f"/deck/{_SLUG}/"
_PRESENTER: Final = f"/deck/{_SLUG}/presenter/"
_ADDRESS: Final = "git@heimserver:decks.git"


def _talk_host_on_a_built_deck(tmp_path: Path) -> tuple[TestClient, Path]:
    """A browser signed in at the talk host of a built deck, and its run directory."""
    given, run = a_swapped_build(tmp_path, slug=_SLUG)
    return two_hosts(given=given).signed_in_at(A_TALK_ADDRESS), run


@pytest.mark.parametrize(
    "slug",
    ["Präsentation", "日本語", "price-€"],
    ids=["latin-1", "outside latin-1", "a currency sign"],
)
def test_the_download_of_a_deck_with_a_unicode_name_is_saved_under_that_name(
    tmp_path: Path,
    slug: str,
) -> None:
    given, _ = a_swapped_build(tmp_path, slug=slug)
    lobby = two_hosts(given=given).signed_in_at(A_BROWSERS_ADDRESS)

    download = lobby.get(f"/deck/{quote(slug)}/pdf")

    assert download.status_code == HTTPStatus.OK
    assert (
        download.headers["content-disposition"]
        == f"attachment; filename*=utf-8''{quote(slug)}.pdf"
    )


def test_a_file_of_no_known_type_is_delivered_as_bytes(tmp_path: Path) -> None:
    signed_in, run = _talk_host_on_a_built_deck(tmp_path)
    (run / "talk" / "assets" / "blob").write_bytes(b"\x00\x01")

    blob = signed_in.get(f"{_PROJECTOR}assets/blob")

    assert blob.headers["content-type"] == "application/octet-stream"


def test_a_range_of_a_file_is_answered_with_only_that_range(tmp_path: Path) -> None:
    signed_in, _ = _talk_host_on_a_built_deck(tmp_path)

    part = signed_in.get(f"{_PROJECTOR}assets/app.js", headers={"range": "bytes=0-6"})

    assert part.status_code == HTTPStatus.PARTIAL_CONTENT
    assert part.content == b"console"
    assert part.headers["content-range"] == "bytes 0-6/14"


def test_a_range_beyond_a_file_is_refused(tmp_path: Path) -> None:
    signed_in, _ = _talk_host_on_a_built_deck(tmp_path)

    refused = signed_in.get(
        f"{_PROJECTOR}assets/app.js",
        headers={"range": "bytes=99-"},
    )

    assert refused.status_code == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE


def test_an_unchanged_file_is_answered_as_not_modified(tmp_path: Path) -> None:
    signed_in, _ = _talk_host_on_a_built_deck(tmp_path)
    address = f"{_PROJECTOR}assets/app.js"
    etag = signed_in.get(address).headers["etag"]

    again = signed_in.get(address, headers={"if-none-match": etag})

    assert again.status_code == HTTPStatus.NOT_MODIFIED
    assert again.content == b""


def test_a_head_request_to_an_asset_answers_its_headers_without_its_body(
    tmp_path: Path,
) -> None:
    address = f"{_PROJECTOR}assets/app.js"
    signed_in, _ = _talk_host_on_a_built_deck(tmp_path)
    full = signed_in.get(address)

    head = signed_in.head(address)

    assert head.status_code == full.status_code
    assert head.headers["content-length"] == full.headers["content-length"]
    assert head.headers["content-type"] == full.headers["content-type"]
    assert head.content == b""


@pytest.mark.parametrize(
    "address",
    [_PROJECTOR, _PRESENTER, f"{_PROJECTOR}a-route-the-build-did-not-write"],
    ids=["projector", "presenter", "a missing route"],
)
def test_a_talk_with_an_application_link_outside_its_build_answers_nothing(
    tmp_path: Path,
    address: str,
) -> None:
    marker = "outside the built talk"
    outside = tmp_path / "outside.html"
    outside.write_text(marker, encoding="utf-8")
    talk = tmp_path / THE_EXAMPLE_RUN.name / "out" / "talk"
    talk.mkdir(parents=True)
    (talk / "index.html").symlink_to(outside)
    signed_in = a_talk_host(
        GivenDecks(
            store=a_deck_store(built=a_build()),
            source=a_configured_source(_ADDRESS),
            builder=real_builds_under(tmp_path),
        ),
    )

    refused = signed_in.get(address)

    assert refused.status_code == HTTPStatus.NOT_FOUND
    assert marker not in refused.text


@pytest.mark.parametrize(
    ("answering", "status"),
    [(True, HTTPStatus.NOT_FOUND), (False, HTTPStatus.SERVICE_UNAVAILABLE)],
    ids=["not in the store", "a store that is down"],
)
def test_a_talk_whose_run_is_not_on_this_disk_answers_what_the_store_says(
    tmp_path: Path,
    *,
    answering: bool,
    status: HTTPStatus,
) -> None:
    builder = real_builds_under(tmp_path)
    store = builder.cache.store
    assert isinstance(store, DirectoryRunObjects)
    store.answering = answering
    hosts = two_hosts(
        given=GivenDecks(
            store=a_deck_store(built=a_build()),
            source=a_configured_source(_ADDRESS),
            builder=builder,
        ),
    )

    talk = hosts.signed_in_at(A_TALK_ADDRESS).get(_PROJECTOR)
    pdf = hosts.signed_in_at(A_BROWSERS_ADDRESS).get(f"/deck/{_SLUG}/pdf")

    assert (talk.status_code, pdf.status_code) == (status, status)
