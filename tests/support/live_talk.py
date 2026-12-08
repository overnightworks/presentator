"""The test person's talk, found for the talk journey from the lobby's deck list."""

from collections import Counter
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import APIResponse, BrowserContext
from webauth.sign_in_routes import SignInPaths

from presentator.contracts.decks import DeckState
from tests.support.live_rounds import UNANSWERED, RequestTally, answer, fail_run

PRECONDITION_MISSING_EXIT = 3


class PreconditionMissing(pytest.fail.Exception):
    """The test person lacks what the journey needs; the run ends with its exit code."""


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


def deck_counts(decks: list[dict[str, str]]) -> str:
    """The person's decks as codes and counts: the total, then each state present."""
    states = Counter(deck["state"] for deck in decks)
    present = [f"{state.value}={states[state]}" for state in DeckState if states[state]]
    return " ".join([f"decks={len(decks)}", *present])


def found_talk(context: BrowserContext, tally: RequestTally, origin: str) -> Talk:
    """Find the person's first ready deck; fail the run, exit 3, naming the decks.

    An address that answers no success fails the run with its step and status.
    """
    listed = _succeeded(context, tally, "decks", origin + "/api/decks")
    decks = listed.json()["decks"]
    ready = [deck for deck in decks if deck["state"] == DeckState.READY]
    if not ready:
        message = (
            f"{deck_counts(decks)} the test person owns no ready deck: "
            "an admin creates a source it owns"
        )
        raise PreconditionMissing(message, pytrace=False)
    slug = ready[0]["slug"]
    view = _succeeded(context, tally, "deck", f"{origin}/api/decks/{slug}")
    return Talk(origin, slug, view.json()["talk"])
