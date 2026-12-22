"""The live journey: the lobby and the test person's talk, round on round.

Each round reads the lobby and then the talk on both hosts, while one hearing
stays open for the whole span. Both session probes must answer the signed-in
test person.

The hearing is a socket the talk host's page opens with that host as `Origin`,
sending no audio. The journey never asks or talks, so it reaches no agent.
"""

from collections import Counter
from collections.abc import Callable

import pytest
from playwright.sync_api import BrowserContext, Error, Page

from tests.support.live_rounds import (
    SIGNED_OUT,
    UNANSWERED,
    RequestTally,
    answer,
    fail_run,
    load_page,
    read,
    report,
    run_rounds,
)
from tests.support.live_talk import Talk, found_talk

pytestmark = pytest.mark.live

_STEP_SESSION = "session"
_STEP_TALK_SESSION = "talk-session"
_STEP_DECKS = "decks"
_STEP_HEARING = "hear"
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


def _session(context: BrowserContext, tally: RequestTally, origin: str) -> Counter[str]:
    reply = answer(context, tally, origin + "/api/session")
    if reply is None:
        return Counter([f"{_STEP_SESSION}={UNANSWERED}"])
    if not reply.ok:
        return Counter([f"{_STEP_SESSION}={reply.status}"])
    if reply.json()["person"] is None:
        return Counter([f"{_STEP_SESSION}={SIGNED_OUT}"])
    return Counter()


def _lobby_steps(
    context: BrowserContext, tally: RequestTally, origin: str
) -> Counter[str]:
    failures = load_page(context, tally, "lobby", origin + "/")
    failures.update(_session(context, tally, origin))
    failures.update(read(context, tally, _STEP_DECKS, origin + "/api/decks"))
    return failures


def _talk_steps(
    context: BrowserContext, tally: RequestTally, talk: Talk, hearing: _Hearing
) -> Counter[str]:
    failures = load_page(context, tally, "deck-lobby", talk.lobby_page)
    failures.update(read(context, tally, "deck", talk.lobby_view))
    failures.update(load_page(context, tally, "deck-talk", talk.page))
    failures.update(read(context, tally, _STEP_TALK_SESSION, talk.session))
    failures.update(read(context, tally, "who", talk.who))
    failures.update(hearing.hold(_STEP_HEARING))
    return failures


def test_lobby_and_talk_hold_round_after_round(
    context: BrowserContext,
    origin: str,
    loop_span: int,
    record_testsuite_property: Callable[[str, object], None],
) -> None:
    tally = RequestTally()
    talk = found_talk(context, tally, origin)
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
    hearing = _Hearing(page, talk.hearing)
    opened = hearing.open(_STEP_HEARING)
    if opened:
        fail_run(0, opened)

    def run_round() -> Counter[str]:
        failures = _lobby_steps(context, tally, origin)
        failures.update(_talk_steps(context, tally, talk, hearing))
        return failures

    rounds, failures = run_rounds(run_round, loop_span, tally)
    report(rounds, failures, tally, hearing.reconnects, record_testsuite_property)
