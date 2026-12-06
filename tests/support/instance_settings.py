"""The settings of an instance at the test origin, and what they are read from.

The lobby of `tests.support.lobby` holds the realm's plain values; the host and
agent tests that read configuration take it from here.
"""

import atexit
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import pytest
from agents.config import AgentConfig, ChatGateway
from pydantic import SecretStr
from speech_client import wire
from webauth.admission import GroupPath
from webauth.proxies import TrustedProxies

from presentator.agent.settings import AgentSettings
from presentator.api.auth import AgentFront
from presentator.contracts.words import Language
from presentator.host.config import RealmSettings, Settings, WhereBuildsRun
from presentator.host.environment import REALM_PREFIX, variable_of
from presentator.host.lobby_surface import agent_front
from tests.support.lobby import (
    A_ADMIN_GROUP,
    A_BROWSERS_ADDRESS,
    A_CLIENT_CREDENTIAL,
    A_CLIENT_ID,
    A_LOGIN_GROUP,
    A_SPEECH_SCOPE,
    A_TALK_ADDRESS,
    AN_API_GROUP,
    AN_ISSUER,
    LOBBY_BUILD,
)
from tests.support.postgres import NO_DATABASE_HERE
from tests.support.redis import NOTHING_LISTENS_HERE


def _write_throwaway_file(content: str) -> Path:
    """Write a file only a test reads, removed at exit."""
    with tempfile.NamedTemporaryFile(
        "w", prefix="presentator-test-", encoding="utf-8", delete=False
    ) as written:
        written.write(content)
    atexit.register(Path(written.name).unlink, missing_ok=True)
    return Path(written.name)


_KEY_FILE: Final = _write_throwaway_file("k3Tq9xVb2LmZ7wRc5NdH8sYa4PfJ6uEg\n")
A_GATEWAY_KEY: Final = "gateway-key-MARKER"
A_GATEWAY_KEY_FILE: Final = _write_throwaway_file(f"{A_GATEWAY_KEY}\n")
A_GATEWAY_ORIGIN: Final = "http://gateway.test:4000"
A_SPEECH_SERVICE: Final = "http://speech.test:8080"
# The login and admin groups are the live realm's, which the tokens of the tests
# carry; the MCP scope, the two MCP groups and the MCP client differ from the
# live ones, so a name still fixed in the code fails a test.
A_REALM: Final = RealmSettings(
    client_id=A_CLIENT_ID,
    login_group=A_LOGIN_GROUP,
    admin_group=A_ADMIN_GROUP,
    mcp_group=GroupPath("/apps/presentator/mcp-test"),
    mcp_scope="mcp-presentator-test",
    agent_group=GroupPath("/agents-test"),
    mcp_client_id="agents-test",
    ai_group=GroupPath(AN_API_GROUP),
    speech_scope=A_SPEECH_SCOPE,
)


def configure_oidc(monkeypatch: pytest.MonkeyPatch, directory: Path) -> Path:
    """Name the issuer, the client, a secret file of a test's own and the talk host.

    The talk host signs in through the same client, so a run that names the
    sign-in names its origin too.
    """
    secret_file = directory / "oidc-client-secret"
    secret_file.write_text(f"{A_CLIENT_CREDENTIAL}\n", encoding="utf-8")
    monkeypatch.setenv("PRESENTATOR_TALK_ORIGIN", A_TALK_ADDRESS)
    monkeypatch.setenv("PRESENTATOR_OIDC_ISSUER", AN_ISSUER)
    for field_name in RealmSettings.model_fields:
        value = str(getattr(A_REALM, field_name))
        monkeypatch.setenv(variable_of(field_name, prefix=REALM_PREFIX), value)
    monkeypatch.setenv("PRESENTATOR_OIDC_CLIENT_SECRET_FILE", str(secret_file))
    return secret_file


def configure_secret_key(
    monkeypatch: pytest.MonkeyPatch, directory: Path, key: str
) -> Path:
    """Name a key file of a test's own, holding `key` and the newline an editor adds."""
    key_file = directory / "secret-key"
    key_file.write_text(f"{key}\n", encoding="utf-8")
    monkeypatch.setenv("PRESENTATOR_SECRET_KEY_FILE", str(key_file))
    return key_file


def an_agent_settings() -> AgentSettings:
    """The `agent` section of an instance whose gateway key is a throwaway file."""
    return AgentSettings(
        gateway=ChatGateway(origin=A_GATEWAY_ORIGIN, key_file=A_GATEWAY_KEY_FILE)
    )


def an_agent_config() -> AgentConfig:
    """What the backend is built from: the gateway and the realm's AI group."""
    return an_agent_settings().configured(A_REALM.ai_group)


def a_settings() -> Settings:
    """The settings of an instance at the test origin, signing in at a fake issuer."""
    return Settings(
        secret_key_file=_KEY_FILE,
        database_url=NO_DATABASE_HERE,
        database_password_file=Path("/run/database-password"),
        redis_url=SecretStr(NOTHING_LISTENS_HERE),
        s3_bucket="presentator",
        public_origin=A_BROWSERS_ADDRESS,
        talk_origin=A_TALK_ADDRESS,
        agent=an_agent_settings(),
        oidc_issuer=AN_ISSUER,
        realm=A_REALM,
        oidc_client_secret_file=Path("/run/oidc-client-secret"),
        speech_service=A_SPEECH_SERVICE,
        lobby_build=LOBBY_BUILD,
        build_runner=WhereBuildsRun.HOST,
    )


def the_speech_voices() -> Mapping[Language, wire.VoiceId]:
    """The voices an instance speaks in when no setting names them."""
    return a_settings().speech_voices


def an_agent_front() -> AgentFront:
    """The agent's front as the host composes it, at the test origin."""
    return agent_front(
        origin=A_BROWSERS_ADDRESS,
        issuer=AN_ISSUER,
        trusted_proxies=TrustedProxies.parse(""),
        realm=A_REALM,
    )
