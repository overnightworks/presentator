"""The talk journey's missing-deck exit means only that the test person owns no deck."""

from types import SimpleNamespace

import pytest

from tests.e2e.live.test_talk_journey import PRECONDITION_MISSING_EXIT, found_talk

_OK = 200


class _Context:
    def __init__(self, replies: list[SimpleNamespace]) -> None:
        self._replies = replies
        self.request = self

    def get(self, _url: str) -> SimpleNamespace:
        return self._replies.pop(0)


def _reply(status: int, body: object = None) -> SimpleNamespace:
    return SimpleNamespace(ok=status == _OK, status=status, json=lambda: body)


@pytest.mark.parametrize(
    ("replies", "printed_count"),
    [
        pytest.param([_reply(401)], "decks=401", id="signed-out-list-fails-loud"),
        pytest.param([_reply(502)], "decks=502", id="outage-list-fails-loud"),
        pytest.param(
            [_reply(200, {"decks": [{"state": "ready", "slug": "a"}]}), _reply(500)],
            "deck=500",
            id="failing-deck-view-fails-loud",
        ),
    ],
)
def test_a_failing_answer_fails_the_run_not_the_precondition(
    replies: list[SimpleNamespace],
    printed_count: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(pytest.fail.Exception):
        found_talk(_Context(replies), "https://lobby.example")  # type: ignore[arg-type]
    assert printed_count in capsys.readouterr().out


def test_a_list_without_a_ready_deck_exits_with_the_precondition_code() -> None:
    replies = [_reply(200, {"decks": [{"state": "building", "slug": "a"}]})]
    with pytest.raises(pytest.exit.Exception) as exit_info:
        found_talk(_Context(replies), "https://lobby.example")  # type: ignore[arg-type]
    assert exit_info.value.returncode == PRECONDITION_MISSING_EXIT
