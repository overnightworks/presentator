"""Live rounds stay within the lobby's request budget; a run reports its counts."""

from collections import Counter

import pytest
from webauth.policies import RateLimitBudget

from tests.support.live_rounds import RequestTally, pause_seconds, report

_BUDGET = RateLimitBudget("lobby", max_requests=600, window_seconds=60)


@pytest.mark.parametrize(
    ("round_requests", "round_seconds", "pause"),
    [
        pytest.param(30, 1.0, 5.0, id="a-fast-round-waits-out-its-share"),
        pytest.param(30, 20.0, 0.0, id="a-slow-round-needs-no-wait"),
        pytest.param(0, 0.0, 0.0, id="a-round-without-requests-needs-no-wait"),
    ],
)
def test_a_round_waits_until_its_requests_fit_the_budget(
    round_requests: int, round_seconds: float, pause: float
) -> None:
    assert pause_seconds(round_requests, round_seconds, _BUDGET) == pytest.approx(pause)


@pytest.mark.parametrize("round_requests", [1, 7, 30, 200])
def test_paced_rounds_stay_below_the_whole_budget(round_requests: int) -> None:
    round_seconds = 0.5
    cycle = round_seconds + pause_seconds(round_requests, round_seconds, _BUDGET)
    per_window = round_requests * _BUDGET.window_seconds / cycle
    assert per_window < _BUDGET.max_requests


def _tally(requests: int) -> RequestTally:
    tally = RequestTally()
    for _ in range(requests):
        tally.add()
    return tally


def test_a_run_that_holds_writes_its_counts_into_the_report() -> None:
    recorded: dict[str, object] = {}

    def record(name: str, value: object) -> None:
        recorded[name] = value

    report(3, Counter(), _tally(17), 1, record)
    assert recorded == {"rounds": 3, "requests": 17, "reconnected": 1}


def test_a_failed_run_carries_its_counts_in_the_failure_message() -> None:
    failures = Counter({"talk-session=429": 1, "decks=429": 2})
    tally = _tally(17)
    with pytest.raises(pytest.fail.Exception) as failure:
        report(3, failures, tally, 1, lambda _name, _value: None)
    assert str(failure.value) == (
        "rounds=3 failed=1 reconnected=1 decks=429 x2, talk-session=429 x1"
    )
