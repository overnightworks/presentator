"""What the live journey needs before its first round, and how a run lacking it ends."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from playwright.sync_api import BrowserContext, Error

from presentator.contracts.decks import DeckState
from tests.e2e.live import test_live_journey as journey
from tests.support.live_rounds import RequestTally
from tests.support.live_talk import PreconditionMissing, deck_counts, found_talk

_OK = 200


class _Context:
    def __init__(self, replies: list[SimpleNamespace | Error]) -> None:
        self._replies = replies
        self.request = self

    def get(self, _url: str) -> SimpleNamespace:
        reply = self._replies.pop(0)
        if isinstance(reply, Error):
            raise reply
        return reply

    def new_page(self) -> SimpleNamespace:
        """A page whose host does not answer; the error names the address."""

        def goto(url: str, **_waits: object) -> None:
            message = f"Page.goto: net::ERR_CONNECTION_REFUSED at {url}"
            raise Error(message)

        return SimpleNamespace(goto=goto)

    def as_browser_context(self) -> BrowserContext:
        """This stand-in where the journey expects a context."""
        return cast("BrowserContext", self)


def _reply(status: int, body: object = None) -> SimpleNamespace:
    return SimpleNamespace(ok=status == _OK, status=status, json=lambda: body)


@pytest.mark.parametrize(
    ("replies", "printed_count"),
    [
        pytest.param([_reply(401)], "decks=401", id="signed-out-list-fails-loud"),
        pytest.param([_reply(502)], "decks=502", id="outage-list-fails-loud"),
        pytest.param(
            [Error("connect ECONNREFUSED")],
            "decks=0",
            id="unanswered-list-counts-no-answer",
        ),
        pytest.param(
            [_reply(200, {"decks": [{"state": "ready", "slug": "a"}]}), _reply(500)],
            "deck=500",
            id="failing-deck-view-fails-loud",
        ),
        pytest.param(
            [
                _reply(200, {"decks": [{"state": "ready", "slug": "a"}]}),
                Error("connect ECONNREFUSED"),
            ],
            "deck=0",
            id="unanswered-deck-view-counts-no-answer",
        ),
    ],
)
def test_a_failing_answer_fails_the_run_not_the_precondition(
    replies: list[SimpleNamespace | Error],
    printed_count: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    browser_context = _Context(replies).as_browser_context()
    with pytest.raises(pytest.fail.Exception):
        found_talk(browser_context, RequestTally(), "https://lobby.example")
    assert printed_count in capsys.readouterr().out


@pytest.mark.parametrize(
    ("decks", "counts"),
    [
        pytest.param([], "decks=0", id="no-deck"),
        pytest.param(
            [{"state": DeckState.BUILDING}], "decks=1 building=1", id="building"
        ),
        pytest.param(
            [
                {"state": DeckState.FAILED},
                {"state": DeckState.NEVER_BUILT},
                {"state": DeckState.FAILED},
            ],
            "decks=3 failed=2 never-built=1",
            id="failed-and-never-built",
        ),
    ],
)
def test_the_counts_name_the_states_of_the_decks(
    decks: list[dict[str, str]], counts: str
) -> None:
    assert deck_counts(decks) == counts


def test_a_list_without_a_ready_deck_fails_with_its_counts_for_exit_3() -> None:
    context = _Context([_reply(200, {"decks": [{"state": "building", "slug": "a"}]})])
    browser_context = context.as_browser_context()
    with pytest.raises(PreconditionMissing, match="decks=1 building=1"):
        found_talk(browser_context, RequestTally(), "https://lobby.example")


def test_an_unreached_talk_page_fails_with_its_counts_alone() -> None:
    context = _Context(
        [
            _reply(200, {"decks": [{"state": "ready", "slug": "a"}]}),
            _reply(200, {"talk": "https://talk.example/deck/a/"}),
        ]
    )
    with pytest.raises(pytest.fail.Exception) as failure:
        journey.test_lobby_and_talk_hold_round_after_round(
            context.as_browser_context(),
            "https://lobby.example",
            0,
            lambda _name, _value: None,
        )
    assert str(failure.value) == "rounds=0 failed=1 deck-talk-page=0 x1"
    assert failure.value.__context__ is None


def test_a_run_without_its_storage_state_ends_with_exit_4(
    pytestconfig: pytest.Config, tmp_path: Path
) -> None:
    run = subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "tests/e2e/live", "-m", "live"),
            *("-p", "no:cacheprovider", "-p", "no:randomly"),
            *("--origin", "https://lobby.example"),
            *("--storage-state", str(tmp_path / "missing.json")),
        ],
        cwd=pytestconfig.rootpath,
        capture_output=True,
        text=True,
        check=False,
    )
    output = run.stdout + run.stderr
    assert run.returncode == pytest.ExitCode.USAGE_ERROR, output
    assert "--storage-state names no readable file" in output
