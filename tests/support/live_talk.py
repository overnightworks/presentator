"""The test person's talk for the live journey: found in the deck list and heard."""

from collections import Counter
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import APIResponse, BrowserContext, Error, Page
from webauth.sign_in_routes import SignInPaths

from presentator.contracts.decks import DeckState
from tests.support.live_rounds import UNANSWERED, RequestTally, answer, fail_run

PRECONDITION_MISSING_EXIT = 3

_SERVICE_RESTART = 1012
_OPEN = "open"

# A close is reported as its code; a socket the host refuses before accepting
# closes with 1006.
_OPEN_HEARING = """(path) => new Promise((resolve) => {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const state = { code: null };
  window.hearing = state;
  const socket = new WebSocket(`${scheme}://${location.host}${path}`);
  socket.onopen = () => resolve('open');
  socket.onclose = (event) => { state.code = event.code; resolve(String(event.code)); };
})"""
_HEARING_CLOSE_CODE = "() => window.hearing.code"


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
        self.hearing = f"/copresenter/talk?deck={slug}"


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


class Hearing:
    """One open hearing, reopened when a rollout closes it with 1012."""

    def __init__(self, page: Page, path: str) -> None:
        """Hear on `page` at `path` of its host; no socket is open yet."""
        self._page = page
        self._path = path
        self.reconnects = 0

    def open(self, name: str) -> Counter[str]:
        """Open the socket and count a failure as `<name>=<close code>`."""
        reply = self._page.evaluate(_OPEN_HEARING, self._path)
        return Counter() if reply == _OPEN else Counter([f"{name}={reply}"])

    def hold(self, name: str) -> Counter[str]:
        """Count a close other than 1012; reopen after a 1012."""
        code = self._page.evaluate(_HEARING_CLOSE_CODE)
        if code is None:
            return Counter()
        if code != _SERVICE_RESTART:
            return Counter([f"{name}={code}"])
        self.reconnects += 1
        return self.open(name)


def open_hearing(
    context: BrowserContext, tally: RequestTally, talk: Talk, name: str
) -> Hearing:
    """Open the talk page and its hearing; fail the run naming what did not open.

    The socket takes the deck's language, which only the talk host's `who` names.
    """
    page = context.new_page()
    unanswered: Counter[str] = Counter()
    try:
        page.goto(talk.page, wait_until="networkidle")
    except Error:
        unanswered[f"deck-talk-page={UNANSWERED}"] += 1
    # Raised outside the handler: a chained Playwright error would put the talk
    # address into the JUnit report.
    if unanswered:
        fail_run(0, unanswered)
    language = _succeeded(context, tally, "who", talk.who).json()["language"]
    hearing = Hearing(page, f"{talk.hearing}&language={language}")
    opened = hearing.open(name)
    if opened:
        fail_run(0, opened)
    return hearing
