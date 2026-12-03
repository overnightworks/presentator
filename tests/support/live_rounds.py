"""What the live journeys share: a page load counted by its files, and the rounds loop.

The output is counts of `<step>=<status>` only, so it carries no cookie, URL or
page content. A status of 0 is a request that got no answer.
"""

# ruff: noqa: T201 - the journeys' one output is their round and failure counts

import time
from collections import Counter
from collections.abc import Callable
from typing import NoReturn
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import APIResponse, BrowserContext, Error, Response

UNANSWERED = 0
SIGNED_OUT = "signed-out"
_FIRST_ERROR_STATUS = 400


def _count_file(failures: Counter[str], name: str, response: Response) -> None:
    if response.status >= _FIRST_ERROR_STATUS:
        failures.update([f"{name}-file={response.status}"])


def load_page(context: BrowserContext, name: str, url: str) -> Counter[str]:
    """Open the page, wait for its files and count what failed under `name`.

    The page fails when it answers no success, or when the person ends on
    another host or on a login path: a signed-out person is sent to sign in.
    """
    failures: Counter[str] = Counter()
    page = context.new_page()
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


def answer(context: BrowserContext, url: str) -> APIResponse | None:
    """Get one address with the person's cookies; None when it gets no answer."""
    try:
        return context.request.get(url)
    except Error:
        return None


def read(context: BrowserContext, name: str, url: str) -> Counter[str]:
    """Read one address with the person's cookies and count its failure."""
    reply = answer(context, url)
    if reply is None:
        return Counter([f"{name}={UNANSWERED}"])
    return Counter() if reply.ok else Counter([f"{name}={reply.status}"])


def run_rounds(
    run_round: Callable[[], Counter[str]], loop_span: int
) -> tuple[int, Counter[str]]:
    """Run rounds until one fails or the span ends; return their count and failures."""
    deadline = time.monotonic() + loop_span
    rounds = 0
    failures: Counter[str] = Counter()
    while True:
        rounds += 1
        failures.update(run_round())
        if failures or time.monotonic() >= deadline:
            return rounds, failures


def _print_counts(rounds: int, failures: Counter[str], note: str) -> None:
    steps = ", ".join(f"{key} x{count}" for key, count in sorted(failures.items()))
    parts = [f"rounds={rounds} failed={1 if failures else 0}", note, steps]
    print(" ".join(part for part in parts if part))


def fail_run(rounds: int, failures: Counter[str], note: str = "") -> NoReturn:
    """Print the run's counts and fail the run."""
    _print_counts(rounds, failures, note)
    pytest.fail("a round failed", pytrace=False)


def report(rounds: int, failures: Counter[str], note: str = "") -> None:
    """Print the run's counts and fail it when a round failed."""
    if failures:
        fail_run(rounds, failures, note)
    _print_counts(rounds, failures, note)
