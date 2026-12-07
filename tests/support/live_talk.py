"""The test person's talk, found for the talk journey from the lobby's deck list."""

from collections import Counter
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import APIResponse, BrowserContext
from webauth.sign_in_routes import SignInPaths

from tests.support.live_rounds import UNANSWERED, RequestTally, answer, fail_run

PRECONDITION_MISSING_EXIT = 3
_READY = "ready"


class Talk:
    """The test person's talk: its addresses on the lobby host and the talk host."""

    def __init__(self, origin: str, slug: str, talk_address: str) -> None:
        """Derive the addresses on both hosts from the talk page's address."""
        self.lobby_page = f"{origin}/deck/{slug}"
        self.lobby_view = f"{origin}/api/decks/{slug}"
        self.page = talk_address
        talk = urlsplit(talk_address)
        talk_origin = f"{talk.scheme}://{talk.netloc}"
        self.session = f"{talk_origin}{SignInPaths.session_path}"
        self.who = f"{talk_origin}/copresenter/who?deck={slug}"
        self.hearing = "/copresenter/hear"


def _succeeded(
    context: BrowserContext, tally: RequestTally, name: str, url: str
) -> APIResponse:
    reply = answer(context, tally, url)
    if reply is None or not reply.ok:
        fail_run(
            0, Counter([f"{name}={UNANSWERED if reply is None else reply.status}"])
        )
    return reply


def found_talk(context: BrowserContext, tally: RequestTally, origin: str) -> Talk:
    """Find the person's first ready deck; end the run naming a missing one.

    An address that answers no success fails the run with its step and status.
    """
    listed = _succeeded(context, tally, "decks", origin + "/api/decks")
    ready = [deck for deck in listed.json()["decks"] if deck["state"] == _READY]
    if not ready:
        pytest.exit(
            "the test person owns no ready deck: an admin creates a source it owns",
            returncode=PRECONDITION_MISSING_EXIT,
        )
    slug = ready[0]["slug"]
    view = _succeeded(context, tally, "deck", f"{origin}/api/decks/{slug}")
    return Talk(origin, slug, view.json()["talk"])
