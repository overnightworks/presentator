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
from tests.support.live_talk import Hearing, Talk, found_talk, open_hearing

pytestmark = pytest.mark.live

_STEP_SESSION = "session"
_STEP_TALK_SESSION = "talk-session"
_STEP_DECKS = "decks"
_STEP_HEARING = "hear"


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
    context: BrowserContext, tally: RequestTally, talk: Talk, hearing: Hearing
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
    hearing = open_hearing(context, tally, talk, _STEP_HEARING)

    def run_round() -> Counter[str]:
        failures = _lobby_steps(context, tally, origin)
        failures.update(_talk_steps(context, tally, talk, hearing))
        return failures

    rounds, failures = run_rounds(run_round, loop_span, tally)
    report(rounds, failures, tally, hearing.reconnects, record_testsuite_property)
