"""The lobby journey: the lobby page, the session and the deck list, round on round."""

from collections import Counter

import pytest
from playwright.sync_api import BrowserContext

from tests.support.live_rounds import (
    SIGNED_OUT,
    UNANSWERED,
    RequestTally,
    answer,
    load_page,
    read,
    report,
    run_rounds,
)

pytestmark = pytest.mark.live

_STEP_SESSION = "session"
_STEP_DECKS = "decks"


def _session(context: BrowserContext, tally: RequestTally, origin: str) -> Counter[str]:
    reply = answer(context, tally, origin + "/api/session")
    if reply is None:
        return Counter([f"{_STEP_SESSION}={UNANSWERED}"])
    if not reply.ok:
        return Counter([f"{_STEP_SESSION}={reply.status}"])
    if reply.json()["person"] is None:
        return Counter([f"{_STEP_SESSION}={SIGNED_OUT}"])
    return Counter()


def _round(context: BrowserContext, tally: RequestTally, origin: str) -> Counter[str]:
    failures = load_page(context, tally, "lobby", origin + "/")
    failures.update(_session(context, tally, origin))
    failures.update(read(context, tally, _STEP_DECKS, origin + "/api/decks"))
    return failures


def test_lobby_holds_round_after_round(
    context: BrowserContext, origin: str, loop_span: int
) -> None:
    tally = RequestTally()
    rounds, failures = run_rounds(
        lambda: _round(context, tally, origin), loop_span, tally
    )
    report(rounds, failures)
