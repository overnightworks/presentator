"""The speech tokens a session yields: one refresh grant, one workload grant."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import Engine

from presentator.adapters.session_access import SessionAccess
from presentator.contracts.copresenter import AccessRefusal, SpeechTokens
from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.support.lobby import A_SPEECH_SCOPE
from tests.support.log_lines import json_logged
from tests.support.sign_in_scene import Scene
from tests.support.sign_in_support import (
    grant_types,
    hands_out_the_refresh_token,
    refusing_workload_grants_as_the_package_does,
    the_package_refusal_description,
    workload_scopes,
)

pytestmark = pytest.mark.integration

REFRESH = "refresh-MARKER"
ROTATED = "rotated-MARKER"
ACCESS = "access-MARKER"
ACCESS_LINE = "access_token.ended"


class Arranged:
    """A signed-in session over a fake issuer and the access reader on it."""

    def __init__(self, scene: Scene) -> None:
        """Sign a person in; their one session row is the one asked about."""
        hands_out_the_refresh_token(scene.issuer, REFRESH)
        scene.issuer.refresh_answer_members["access_token"] = ACCESS
        scene.sign_in(groups=["/apps/presentator"])
        self.session_id = scene.session_id_of()
        self.scene = scene
        self.reader = SessionAccess(
            scene.relying_party,
            scene.sessions,
            scene.config,
            speech_scope=A_SPEECH_SCOPE,
        )

    def read(self) -> SpeechTokens | AccessRefusal:
        return asyncio.run(self.reader.speech_tokens_of(self.session_id))


@pytest.fixture
def arranged(engine: Engine) -> Arranged:
    return Arranged(a_postgres_scene(engine))


def test_a_session_yields_the_persons_token_and_the_workload_token(
    arranged: Arranged,
) -> None:
    issued = "the-issued-workload-token"
    arranged.scene.issuer.workload_answer_members["access_token"] = issued

    tokens = arranged.read()

    assert tokens == SpeechTokens(person=ACCESS, workload=issued)


@pytest.mark.parametrize("scope", ["a-first-scope", "another-scope"])
def test_the_workload_grant_asks_for_exactly_the_configured_scope(
    arranged: Arranged, scope: str
) -> None:
    scene = arranged.scene
    reader = SessionAccess(
        scene.relying_party, scene.sessions, scene.config, speech_scope=scope
    )

    asyncio.run(reader.speech_tokens_of(arranged.session_id))

    assert workload_scopes(scene.issuer) == [scope]


@pytest.mark.parametrize("error", ["invalid_scope", "invalid_client"])
def test_a_refused_workload_grant_is_unavailable_with_a_closed_reason(
    arranged: Arranged, error: str, capsys: pytest.CaptureFixture[str]
) -> None:
    arranged.scene.workload_refusals.refuse(error, "description-MARKER")

    with json_logged(capsys) as logged:
        assert arranged.read() is AccessRefusal.ISSUER_UNAVAILABLE

    (line,) = [one for one in logged.lines if one["event"] == ACCESS_LINE]
    assert line["issuer_reason"] == "token-request-refused"
    assert line["purpose"] == "speech_tokens"
    assert "description-MARKER" not in logged.text


def test_a_workload_grant_the_realm_refuses_is_unavailable_and_shows_no_description(
    arranged: Arranged, capsys: pytest.CaptureFixture[str]
) -> None:
    refusing_workload_grants_as_the_package_does(arranged.scene.issuer)

    with json_logged(capsys) as logged:
        assert arranged.read() is AccessRefusal.ISSUER_UNAVAILABLE

    (line,) = [one for one in logged.lines if one["event"] == ACCESS_LINE]
    assert line["issuer_reason"] == "token-request-refused"
    assert the_package_refusal_description() not in logged.text


def test_a_refused_refresh_makes_no_workload_grant(arranged: Arranged) -> None:
    del arranged.scene.issuer.refresh_tokens[REFRESH]
    before = len(grant_types(arranged.scene.issuer))

    assert arranged.read() is AccessRefusal.SIGN_IN_AGAIN

    assert grant_types(arranged.scene.issuer)[before:] == ["refresh_token"]
    assert workload_scopes(arranged.scene.issuer) == []
