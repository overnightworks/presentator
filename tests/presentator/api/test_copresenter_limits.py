"""The ask limits of the co-presenter: size, language, rate, one answer."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from presentator.api.copresenter import MAX_SAID_LENGTH
from presentator.contracts.copresenter import DeckText
from tests.presentator.application.support.ask_leases import UnavailableAskLimiter
from tests.support.copresenter_support import (
    QUESTION,
    a_copresenter_talk_host,
    ask,
)

if TYPE_CHECKING:
    from httpx2 import Response


@pytest.mark.parametrize(
    "invalid",
    [
        {"said": "x" * (MAX_SAID_LENGTH + 1)},
        {"language": "fr"},
        {"language": "DE"},
    ],
    ids=["too-long", "foreign-language", "upper-case-language"],
)
def test_ask_refuses_an_overlong_or_foreign_language_question_without_a_turn(
    invalid: dict[str, object],
) -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()

    response = ask(client, {**QUESTION, **invalid})

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert private.answers.messages == []


@pytest.mark.parametrize(
    ("allowed", "language_handed_on"),
    [
        ({"said": "x" * MAX_SAID_LENGTH}, "de"),
        ({"language": "en"}, "en"),
        ({"language": None}, "de"),
        ({"language": ""}, "de"),
    ],
    ids=[
        "longest-said",
        "english",
        "no-language-means-the-default",
        "empty-language-means-the-default-never-an-empty-string",
    ],
)
def test_ask_accepts_the_limit_and_the_offered_languages(
    allowed: dict[str, object], language_handed_on: str
) -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()

    response = ask(client, {**QUESTION, **allowed})

    assert response.status_code == HTTPStatus.OK
    assert [language for _text, language in private.speaking.spoken] == [
        language_handed_on
    ]


@pytest.mark.parametrize(
    ("deck_language", "heard_language", "reads_in", "answer_language"),
    [
        ("de", "de", "en", "de"),
        ("de", "en", "de", "en"),
        ("en", "de", "en", "de"),
        ("en", "en", "de", "en"),
        ("de", None, "en", "en"),
        ("en", None, "de", "de"),
    ],
)
def test_answer_text_and_voice_follow_the_heard_language_else_the_persons_not_the_decks(
    deck_language: str,
    heard_language: str | None,
    reads_in: str,
    answer_language: str,
) -> None:
    """CP-12: heard, else the person's language of the controls, never the deck's."""
    lobby, private, _clock = a_copresenter_talk_host()
    private.texts.text = DeckText(title="t", language=deck_language, slides=())
    lobby.sign_in()

    response = lobby.client.post(
        "/copresenter/ask",
        json={**QUESTION, "language": heard_language},
        headers={"accept-language": reads_in},
    )

    assert response.status_code == HTTPStatus.OK
    (message,) = private.answers.messages
    assert message.endswith(f"BCP 47 tag is {answer_language}.")
    assert [language for _text, language in private.speaking.spoken] == [
        answer_language
    ]


def test_a_question_whose_lease_cannot_be_told_gets_503_and_no_turn() -> None:
    lobby, private, _clock = a_copresenter_talk_host(limiter=UnavailableAskLimiter())
    lobby.sign_in()

    response = ask(lobby.client)

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert private.answers.messages == []


def test_a_second_question_while_the_first_streams_gets_429_and_no_turn() -> None:
    lobby, private, _clock = a_copresenter_talk_host()
    client = lobby.client
    lobby.sign_in()
    second: list[Response] = []

    def ask_again_mid_answer(index: int) -> None:
        if index == 0 and not second:
            second.append(ask(client))

    private.answers.busy_events = 3
    private.answers.event_hook = ask_again_mid_answer

    first = ask(client)
    after = ask(client)

    assert first.status_code == HTTPStatus.OK
    assert [response.status_code for response in second] == [
        HTTPStatus.TOO_MANY_REQUESTS
    ]
    assert second[0].headers["retry-after"] == "1"
    assert after.status_code == HTTPStatus.OK
    assert len(private.answers.messages) == len([first, after])
