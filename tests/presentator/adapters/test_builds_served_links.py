"""A link laid into a built talk after it was adopted delivers nothing of its target."""

import shutil
from http import HTTPStatus
from pathlib import Path
from typing import Final

import pytest

from tests.support.deck_page_support import SLUG, assert_the_app_under_not_found
from tests.support.lobby import A_BROWSERS_ADDRESS, A_TALK_ADDRESS
from tests.support.swapped_build import a_swapped_build
from tests.support.talk_support import ONLY_THIS_TEST_WROTE_IT, two_hosts

pytestmark = pytest.mark.integration

_PROJECTOR: Final = f"/deck/{SLUG}/"
_PRESENTER: Final = f"/deck/{SLUG}/presenter/"
_PDF: Final = f"/deck/{SLUG}/pdf"
_PDF_TYPE: Final = "application/pdf"


def a_secret_a_link_may_point_at(tmp_path: Path) -> Path:
    """A directory holding the secret under every name a build file has."""
    secret = tmp_path / "secret"
    secret.mkdir()
    for name in ("deck.pdf", "app.js", "index.html"):
        (secret / name).write_text(ONLY_THIS_TEST_WROTE_IT, encoding="utf-8")
    return secret


@pytest.mark.parametrize(
    ("replaced", "host", "address"),
    [
        ("deck.pdf", A_BROWSERS_ADDRESS, _PDF),
        ("talk/assets/app.js", A_TALK_ADDRESS, f"{_PROJECTOR}assets/app.js"),
        ("talk/assets", A_TALK_ADDRESS, f"{_PROJECTOR}assets/app.js"),
        ("talk", A_TALK_ADDRESS, f"{_PROJECTOR}assets/app.js"),
        ("talk/index.html", A_TALK_ADDRESS, _PRESENTER),
    ],
    ids=["the pdf", "an asset", "a directory on the way", "the talk", "the page"],
)
def test_a_link_laid_after_the_build_was_adopted_delivers_no_byte_of_its_target(
    tmp_path: Path,
    replaced: str,
    host: str,
    address: str,
) -> None:
    given, run = a_swapped_build(tmp_path, slug=SLUG)
    signed_in = two_hosts(given=given).signed_in_at(host)
    secret = a_secret_a_link_may_point_at(tmp_path)
    target = run / replaced
    if target.is_dir():
        shutil.rmtree(target)
        target.symlink_to(secret)
    else:
        target.unlink()
        target.symlink_to(secret / target.name)

    refused = signed_in.get(address)

    assert ONLY_THIS_TEST_WROTE_IT not in refused.text
    assert refused.headers["content-type"] != _PDF_TYPE
    if replaced.startswith("talk/assets"):
        assert refused.status_code == HTTPStatus.NOT_FOUND
        assert refused.json() == {"detail": HTTPStatus.NOT_FOUND.phrase}


def test_a_pdf_replaced_by_a_link_answers_as_if_it_were_missing(
    tmp_path: Path,
) -> None:
    given, run = a_swapped_build(tmp_path, slug=SLUG)
    signed_in = two_hosts(given=given).signed_in_at(A_BROWSERS_ADDRESS)
    (run / "deck.pdf").unlink()
    (run / "deck.pdf").symlink_to(a_secret_a_link_may_point_at(tmp_path) / "deck.pdf")

    refused = signed_in.get(_PDF)

    assert_the_app_under_not_found(signed_in, refused)
