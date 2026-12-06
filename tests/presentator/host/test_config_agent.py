"""The `agent` section: own settings, a stale variable refused, no MCP setting."""

import os
import re
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path

import pytest
from agents.mcp_wire import MCP_ENDPOINT_PATH
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from webauth_testing import FakeIssuer

from presentator.contracts.models import Role, User
from presentator.host import main
from presentator.host.config import load_settings
from presentator.host.environment import ConfigurationError
from tests.presentator.host.support.config_refusals import assert_refusal_names
from tests.support.instance_settings import A_GATEWAY_ORIGIN
from tests.support.lobby import A_BROWSERS_ADDRESS, A_BROWSERS_HEADERS, an_issuer_calls
from tests.support.people import seed_user
from tests.support.sign_in_support import MEMBER, AccessTokenClaims, an_access_token

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("redis_environment")]

_FIELD_OF = {
    "PRESENTATOR_AGENT__GATEWAY__ORIGIN": "agent.gateway.origin",
    "PRESENTATOR_AGENT__GATEWAY__KEY_FILE": "agent.gateway.key_file",
}
_THE_SETTINGS = tuple(_FIELD_OF)
_A_PERSON = User(id="subject-of-felix", username="felix", role=Role.USER)


def test_the_gateway_values_start_the_instance_and_read_no_key(
    environment: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The key file is read per question, so an absent one starts."""
    environment.setenv(
        "PRESENTATOR_AGENT__GATEWAY__KEY_FILE", str(tmp_path / "not-written-yet")
    )

    settings = load_settings()

    assert settings.agent.gateway.origin == A_GATEWAY_ORIGIN


@pytest.mark.parametrize(("variable", "field"), _FIELD_OF.items())
def test_a_missing_agent_value_refuses_the_start_naming_the_field(
    environment: pytest.MonkeyPatch, variable: str, field: str
) -> None:
    """CF-5: none of them has a default."""
    environment.delenv(variable)

    assert_refusal_names(load_settings, field)


@pytest.mark.parametrize(
    ("variable", "value", "field"),
    [
        pytest.param(
            "PRESENTATOR_AGENT__GATEWAY__ORIGIN",
            "http://gateway.test:4000/v1?token=secret-MARKER",
            "agent.gateway.origin",
            id="origin-with-a-path",
        ),
        pytest.param(
            "PRESENTATOR_AGENT__GATEWAY__ORIGIN",
            "https://gateway.test",
            "agent.gateway",
            id="https-without-a-ca-file",
        ),
        pytest.param(
            "PRESENTATOR_AGENT__GATEWAY__KEY_FILE",
            "relative-MARKER/key",
            "agent.gateway.key_file",
            id="relative-key-file",
        ),
        pytest.param(
            "PRESENTATOR_AGENT",
            '["a-list-MARKER"]',
            "agent",
            id="section-not-an-object",
        ),
    ],
)
def test_a_bad_agent_value_refuses_the_start_without_echoing_it(
    environment: pytest.MonkeyPatch, variable: str, value: str, field: str
) -> None:
    """CF-5: a bad agent value names the field, not the value."""
    environment.setenv(variable, value)

    with pytest.raises(ConfigurationError, match=re.escape(field)) as refused:
        load_settings()

    assert "MARKER" not in str(refused.value)


def test_a_dot_env_with_the_gateway_keys_starts_the_instance(
    environment: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The keys come from the file, not from the environment."""
    lines = [f"{variable}={os.environ[variable]}" for variable in _THE_SETTINGS]
    for variable in _THE_SETTINGS:
        environment.delenv(variable)
    (tmp_path / ".env").write_text("\n".join(lines), encoding="utf-8")

    assert load_settings().agent.gateway.origin == A_GATEWAY_ORIGIN


@pytest.mark.parametrize(
    ("line", "field"),
    [
        pytest.param(
            "PRESENTATOR_UNKNOWN_KEY_FOR_TEST=1",
            "unknown_key_for_test",
            id="unknown-key",
        ),
        pytest.param(
            "PRESENTATOR_AGENT__API_GROUP=a-stale-MARKER",
            "agent.api_group",
            id="retired-agent-group",
        ),
    ],
)
@pytest.mark.usefixtures("environment")
def test_a_stale_presentator_key_in_a_dot_env_refuses_the_start_naming_the_key(
    tmp_path: Path, line: str, field: str
) -> None:
    """A `PRESENTATOR_` key no setting owns is refused, not ignored."""
    (tmp_path / ".env").write_text(f"{line}\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match=re.escape(field)) as refused:
        load_settings()

    assert "MARKER" not in str(refused.value)


@pytest.mark.usefixtures("environment", "served_database")
def test_the_lobby_starts_with_no_mcp_setting_and_serves_the_front() -> None:
    settings = load_settings()
    instance = main.build_instance(settings)

    metadata = TestClient(
        main.served_by_host(instance, settings),
        base_url=A_BROWSERS_ADDRESS,
        headers=A_BROWSERS_HEADERS,
    ).get(f"/.well-known/oauth-protected-resource{MCP_ENDPOINT_PATH}")

    assert metadata.status_code == HTTPStatus.OK


@pytest.mark.usefixtures("environment", "served_database")
def test_the_front_answers_a_body_the_lobby_would_refuse_on_its_own_path(
    engine: Engine,
) -> None:
    seed_user(engine, _A_PERSON)
    settings = load_settings()
    issuer = FakeIssuer(issuer=settings.oidc_issuer, client_id=settings.realm.client_id)
    instance = main.build_instance(
        settings,
        an_issuer_calls(
            post_token_request=issuer.post_token_request,
            fetch_key_set=issuer.fetch_key_set,
        ),
    )
    token = an_access_token(
        issuer,
        datetime.now(UTC),
        AccessTokenClaims(
            subject=_A_PERSON.id,
            groups=[*MEMBER, str(settings.realm.mcp_group)],
            authorized_party=settings.realm.mcp_client_id,
            realm=settings.oidc_issuer,
            client_id=settings.realm.client_id,
            audience=f"{settings.public_origin}{MCP_ENDPOINT_PATH}",
            scope=settings.realm.mcp_scope,
        ),
    )
    unstorable_body = b'{"jsonrpc": "2.0", "method": "\\u0000"}'

    with TestClient(
        main.served_by_host(instance, settings),
        base_url=A_BROWSERS_ADDRESS,
        headers=A_BROWSERS_HEADERS,
    ) as client:
        answered = client.post(
            MCP_ENDPOINT_PATH,
            content=unstorable_body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )

    assert answered.json()["jsonrpc"] == "2.0"
    assert "error" in answered.json()


@pytest.mark.parametrize(
    ("variable", "field"),
    [
        pytest.param("PRESENTATOR_AGENT__MCP__GROUP", "agent.mcp", id="mcp"),
        pytest.param("PRESENTATOR_AGENT__BACKENDS", "agent.backends", id="other"),
        pytest.param("PRESENTATOR_AGENT__BACKEND", "agent.backend", id="backend"),
        pytest.param("PRESENTATOR_AGENT__API_GROUPS", "agent.api_groups", id="groups"),
        pytest.param(
            "PRESENTATOR_AGENT__API_GROUP", "agent.api_group", id="retired-group"
        ),
    ],
)
def test_a_stale_agent_variable_refuses_the_start_naming_the_key_not_the_value(
    environment: pytest.MonkeyPatch, variable: str, field: str
) -> None:
    environment.setenv(variable, "a-stale-MARKER")

    with pytest.raises(ConfigurationError, match=re.escape(field)) as refused:
        load_settings()

    assert "MARKER" not in str(refused.value)
