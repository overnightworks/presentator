"""The talk journey: the test person's talk on both hosts and its open hearing.

The talk host's session probe must answer the signed-in test person.

The hearing is a socket the talk host's page opens with that host as `Origin`,
sending no audio. The journey never asks or talks, so it reaches no agent.
"""

from collections import Counter

import pytest
from playwright.sync_api import BrowserContext, Page

from tests.support.live_rounds import RequestTally, load_page, read, report, run_rounds
from tests.support.live_talk import Talk, found_talk

pytestmark = pytest.mark.live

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


def _round(
    context: BrowserContext, tally: RequestTally, talk: Talk, hearing: _Hearing
) -> Counter[str]:
    failures = load_page(context, tally, "deck-lobby", talk.lobby_page)
    failures.update(read(context, tally, "deck", talk.lobby_view))
    failures.update(load_page(context, tally, "deck-talk", talk.page))
    failures.update(read(context, tally, "session", talk.session))
    failures.update(read(context, tally, "who", talk.who))
    failures.update(hearing.hold("hear"))
    return failures


def test_talk_holds_round_after_round(
    context: BrowserContext, origin: str, loop_span: int
) -> None:
    tally = RequestTally()
    talk = found_talk(context, tally, origin)
    page = context.new_page()
    page.goto(talk.page, wait_until="networkidle")
    hearing = _Hearing(page, talk.hearing)
    opened = hearing.open("hear")
    if opened:
        report(0, opened)
    rounds, failures = run_rounds(
        lambda: _round(context, tally, talk, hearing), loop_span, tally
    )
    report(rounds, failures, note=f"reconnected={hearing.reconnects}")
