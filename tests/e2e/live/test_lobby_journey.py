"""The lobby journey: the lobby page, the session and the deck list, round on round."""

from collections import Counter

import pytest
from playwright.sync_api import BrowserContext, Error

from tests.support.live_rounds import (
    SIGNED_OUT,
    UNANSWERED,
    load_page,
    read,
    report,
    run_rounds,
)

pytestmark = pytest.mark.live

_STEP_SESSION = "session"
_STEP_DECKS = "decks"


def _session(context: BrowserContext, origin: str) -> Counter[str]:
    try:
        reply = context.request.get(origin + "/api/session")
    except Error:
        return Counter([f"{_STEP_SESSION}={UNANSWERED}"])
    if not reply.ok:
        return Counter([f"{_STEP_SESSION}={reply.status}"])
    if reply.json()["person"] is None:
        return Counter([f"{_STEP_SESSION}={SIGNED_OUT}"])
    return Counter()


def _round(context: BrowserContext, origin: str) -> Counter[str]:
    failures = load_page(context, "lobby", origin + "/")
    failures.update(_session(context, origin))
    failures.update(read(context, _STEP_DECKS, origin + "/api/decks"))
    return failures


def test_lobby_holds_round_after_round(
    context: BrowserContext, origin: str, loop_span: int
) -> None:
    rounds, failures = run_rounds(lambda: _round(context, origin), loop_span)
    report(rounds, failures)
