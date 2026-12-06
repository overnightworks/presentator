"""Markers and wiring that track a sign-in's tokens through pages, errors and logs."""

import json
import logging
from collections.abc import Callable

import pytest
from webauth.oidc import TokenEndpointAnswer, TokenRequest, TokenRequestPost

A_MARKER = "rt-MARKER"
_LOGGERS = ("uvicorn.error", "webauth", "presentator")


def recording_the_id_tokens(
    issued: list[str],
) -> Callable[[TokenRequestPost], TokenRequestPost]:
    """The wiring of a scene that notes each ID token the token endpoint hands out."""

    def recording(answer_the_request: TokenRequestPost) -> TokenRequestPost:
        def record(request: TokenRequest) -> TokenEndpointAnswer:
            answer = answer_the_request(request)
            id_token = json.loads(answer.body).get("id_token")
            if id_token is not None:
                issued.append(id_token)
            return answer

        return record

    return recording


def logging_everything(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Every record of the loggers a sign-in can reach, at DEBUG."""
    caplog.set_level(logging.DEBUG)
    for name in _LOGGERS:
        caplog.set_level(logging.DEBUG, logger=name)
    return caplog


def the_id_tokens_and_their_claims(tokens: list[str]) -> list[str]:
    assert tokens
    return [*tokens, *(token.split(".")[1] for token in tokens)]
