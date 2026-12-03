"""The talk journey: the test person's talk on both hosts and its open hearing.

The hearing is a socket the talk host's page opens with that host as `Origin`,
sending no audio. The journey never asks or talks, so it reaches no agent.
"""

from collections import Counter
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import BrowserContext, Page

from tests.support.live_rounds import (
    PRECONDITION_MISSING_EXIT,
    load_page,
    read,
    report,
    run_rounds,
)

pytestmark = pytest.mark.live

_READY = "ready"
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


class _Talk:
    """The test person's talk: its addresses on the lobby host and the talk host."""

    def __init__(self, origin: str, slug: str, talk_address: str) -> None:
        self.lobby_page = f"{origin}/deck/{slug}"
        self.lobby_view = f"{origin}/api/decks/{slug}"
        self.page = talk_address
        talk = urlsplit(talk_address)
        talk_origin = f"{talk.scheme}://{talk.netloc}"
        self.who = f"{talk_origin}/copresenter/who?deck={slug}"
        self.hearing = "/copresenter/hear"


def _found_talk(context: BrowserContext, origin: str) -> _Talk:
    """Find the person's first ready deck, or end the run naming the missing deck."""
    listed = context.request.get(origin + "/api/decks")
    ready = (
        [deck for deck in listed.json()["decks"] if deck["state"] == _READY]
        if listed.ok
        else []
    )
    if not ready:
        pytest.exit(
            "the test person owns no ready deck: an admin creates a source it owns",
            returncode=PRECONDITION_MISSING_EXIT,
        )
    slug = ready[0]["slug"]
    view = context.request.get(f"{origin}/api/decks/{slug}")
    if not view.ok:
        pytest.exit(
            f"the test person's deck answers {view.status}",
            returncode=PRECONDITION_MISSING_EXIT,
        )
    return _Talk(origin, slug, view.json()["talk"])


class _Hearing:
    """One open hearing, reopened when a rollout closes it with 1012."""

    def __init__(self, page: Page, path: str) -> None:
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


def _round(context: BrowserContext, talk: _Talk, hearing: _Hearing) -> Counter[str]:
    failures = load_page(context, "deck-lobby", talk.lobby_page)
    failures.update(read(context, "deck", talk.lobby_view))
    failures.update(load_page(context, "deck-talk", talk.page))
    failures.update(read(context, "who", talk.who))
    failures.update(hearing.hold("hear"))
    return failures


def test_talk_holds_round_after_round(
    context: BrowserContext, origin: str, loop_span: int
) -> None:
    talk = _found_talk(context, origin)
    page = context.new_page()
    page.goto(talk.page, wait_until="networkidle")
    hearing = _Hearing(page, talk.hearing)
    opened = hearing.open("hear")
    if opened:
        report(0, opened)
    rounds, failures = run_rounds(lambda: _round(context, talk, hearing), loop_span)
    report(rounds, failures, note=f"reconnected={hearing.reconnects}")
