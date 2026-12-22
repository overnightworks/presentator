"""The live journey's counted page load, paced rounds loop and report.

The loop paces its rounds under the lobby's per-address request budget, counting
the requests each round makes. The output is counts of `<step>=<status>` only, so
it carries no cookie, URL or page content. A status of 0 is a request that got no
answer.
"""

# ruff: noqa: T201 - the journey's one output is its round and failure counts

import time
from collections import Counter
from collections.abc import Callable
from typing import NoReturn
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import APIResponse, BrowserContext, Error, Response
from webauth.policies import RateLimitBudget

from presentator.api.auth import LOBBY_RATE_LIMIT

UNANSWERED = 0
SIGNED_OUT = "signed-out"
_FIRST_ERROR_STATUS = 400
# The share of the budget the rounds spend: a fixed window can admit two windows'
# worth around its edge, and the person's own requests need room.
_BUDGET_SHARE = 0.5
_LOBBY_BUDGET = LOBBY_RATE_LIMIT.default


class RequestTally:
    """The requests the journey has made; each counts against the lobby's budget.

    The talk host's deck files have a budget of their own, so counting them here
    only paces a round slower than it needs.
    """

    def __init__(self) -> None:
        """Start with no request made."""
        self.requests = 0

    def add(self) -> None:
        self.requests += 1


def _count_file(failures: Counter[str], name: str, response: Response) -> None:
    if response.status >= _FIRST_ERROR_STATUS:
        failures.update([f"{name}-file={response.status}"])


def load_page(
    context: BrowserContext, tally: RequestTally, name: str, url: str
) -> Counter[str]:
    """Open the page, wait for its files and count what failed under `name`.

    The page fails when it answers no success, or when the person ends on
    another host or on a login path: a signed-out person is sent to sign in.
    """
    failures: Counter[str] = Counter()
    page = context.new_page()
    page.on("request", lambda _request: tally.add())
    page.on("response", lambda response: _count_file(failures, name, response))
    page.on(
        "requestfailed",
        lambda _request: failures.update([f"{name}-file={UNANSWERED}"]),
    )
    try:
        answer = page.goto(url, wait_until="networkidle")
    except Error:
        failures.update([f"{name}-page={UNANSWERED}"])
        return failures
    finally:
        landed = urlsplit(page.url)
        page.close()
    signed_out = landed.netloc != urlsplit(url).netloc or "/login" in landed.path
    if answer is None or not answer.ok or signed_out:
        failures.update(
            [f"{name}-page={UNANSWERED if answer is None else answer.status}"]
        )
    return failures


def answer(
    context: BrowserContext, tally: RequestTally, url: str
) -> APIResponse | None:
    """Get one address with the person's cookies; None when it gets no answer."""
    tally.add()
    try:
        return context.request.get(url)
    except Error:
        return None


def read(
    context: BrowserContext, tally: RequestTally, name: str, url: str
) -> Counter[str]:
    """Read one address with the person's cookies and count its failure."""
    reply = answer(context, tally, url)
    if reply is None:
        return Counter([f"{name}={UNANSWERED}"])
    return Counter() if reply.ok else Counter([f"{name}={reply.status}"])


def pause_seconds(
    round_requests: int, round_seconds: float, budget: RateLimitBudget
) -> float:
    """How long to wait after a round so the rounds keep within their budget share."""
    spendable = budget.max_requests * _BUDGET_SHARE
    shortest_round = round_requests * budget.window_seconds / spendable
    return max(0.0, shortest_round - round_seconds)


def run_rounds(
    run_round: Callable[[], Counter[str]], loop_span: int, tally: RequestTally
) -> tuple[int, Counter[str]]:
    """Run paced rounds until one fails or the span ends; return count and failures."""
    deadline = time.monotonic() + loop_span
    rounds = 0
    failures: Counter[str] = Counter()
    while True:
        rounds += 1
        started = time.monotonic()
        requests_before = tally.requests
        failures.update(run_round())
        finished = time.monotonic()
        if failures or finished >= deadline:
            return rounds, failures
        pause = pause_seconds(
            tally.requests - requests_before, finished - started, _LOBBY_BUDGET
        )
        if finished + pause >= deadline:
            return rounds, failures
        time.sleep(pause)


def _counts(rounds: int, failures: Counter[str], note: str) -> str:
    steps = ", ".join(f"{key} x{count}" for key, count in sorted(failures.items()))
    parts = [f"rounds={rounds} failed={1 if failures else 0}", note, steps]
    return " ".join(part for part in parts if part)


def fail_run(rounds: int, failures: Counter[str], note: str = "") -> NoReturn:
    """Print the run's counts and fail the run with them as its message.

    The message reaches the JUnit report, which a run through live-check keeps
    while it discards the output.
    """
    counts = _counts(rounds, failures, note)
    print(counts)
    pytest.fail(counts, pytrace=False)


def report(
    rounds: int,
    failures: Counter[str],
    tally: RequestTally,
    reconnected: int,
    record_property: Callable[[str, object], None],
) -> None:
    """Fail the run when a round failed; else write and print its counts.

    A run that holds has no message, so its counts go to the report through
    `record_property`.
    """
    note = f"reconnected={reconnected}"
    if failures:
        fail_run(rounds, failures, note)
    record_property("rounds", rounds)
    record_property("requests", tally.requests)
    record_property("reconnected", reconnected)
    print(_counts(rounds, failures, note))
