"""The relying party is built from settings; an instance without them cannot start."""

from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine
from webauth.admission import AppRole, GroupPath, app_role

from presentator.adapters.audit import LoggingAuditSink
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.postgres.sign_in import PostgresIdentityWrites
from presentator.adapters.shared_redis import SharedRedis
from presentator.host import main
from presentator.host.config import load_settings, read_secret_file
from presentator.host.environment import ConfigurationError
from presentator.host.oidc import (
    AuthOwners,
    admission_of,
    built_auths,
    client_configs_of,
    oidc_client_config,
)
from tests.support.instance_settings import A_REALM, a_settings
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_CLIENT_CREDENTIAL,
    A_CLIENT_ID,
    A_SPEECH_SCOPE,
    A_TALK_ADDRESS,
    AN_ISSUER,
    LOBBY_SHELL,
    a_preferences,
)

pytestmark = pytest.mark.integration

_UNDECODABLE: bytes = b"fake-secret-bytes-\xff\xfe"


def test_the_client_is_derived_from_the_issuer_and_the_public_origin() -> None:
    config = oidc_client_config(
        a_settings(), SecretStr(A_CLIENT_CREDENTIAL), origin=A_BROWSERS_ADDRESS
    )

    realm = f"{AN_ISSUER}/protocol/openid-connect"
    assert config.issuer == AN_ISSUER
    assert config.authorization_endpoint == f"{realm}/auth"
    assert config.token_endpoint == f"{realm}/token"
    assert config.jwks_url == f"{realm}/certs"
    assert config.end_session_endpoint == f"{realm}/logout"
    assert config.client_id == A_CLIENT_ID
    assert config.redirect_uri == "https://testserver/auth/callback"
    assert config.post_logout_redirect_uri == "https://testserver/login"
    assert "groups" in config.scopes


def test_admission_takes_the_login_and_admin_groups_of_the_realm_it_is_given() -> None:
    realm = A_REALM.model_copy(
        update={
            "login_group": GroupPath("/apps/other"),
            "admin_group": GroupPath("/apps/other/admin"),
        }
    )
    admission = admission_of(a_settings().model_copy(update={"realm": realm}))

    assert app_role(["/apps/other"], admission) is AppRole.USER
    assert app_role(["/apps/other", "/apps/other/admin"], admission) is AppRole.ADMIN
    assert app_role([str(A_REALM.login_group)], admission) is None


@pytest.mark.parametrize("scope", [A_SPEECH_SCOPE, "another-speech-scope"])
@pytest.mark.parametrize("origin", [A_BROWSERS_ADDRESS, A_TALK_ADDRESS])
def test_the_sign_in_asks_exactly_for_the_person_scopes_and_the_speech_scope(
    scope: str, origin: str
) -> None:
    """The speech audience is the only audience the sign-in asks for."""
    settings = a_settings().model_copy(
        update={"realm": A_REALM.model_copy(update={"speech_scope": scope})}
    )

    config = oidc_client_config(settings, SecretStr(A_CLIENT_CREDENTIAL), origin=origin)

    assert set(config.scopes) == {"openid", "profile", "groups", scope}


# T3.
def test_the_lobby_and_the_talk_host_sign_in_through_one_client_at_their_own_callbacks(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text(f"{A_CLIENT_CREDENTIAL}\n", encoding="utf-8")
    settings = a_settings().model_copy(update={"oidc_client_secret_file": secret_file})

    lobby, talk = client_configs_of(settings)

    assert (talk.client_id, talk.client_secret) == (
        lobby.client_id,
        lobby.client_secret,
    )
    assert lobby.redirect_uri == f"{A_BROWSERS_ADDRESS}/auth/callback"
    assert talk.redirect_uri == f"{A_TALK_ADDRESS}/auth/callback"
    assert talk.post_logout_redirect_uri == lobby.post_logout_redirect_uri
    assert lobby.post_logout_redirect_uri == f"{A_BROWSERS_ADDRESS}/login"


@pytest.mark.parametrize(
    ("content", "secret"),
    [
        ("a-secret\n", "a-secret"),
        ("a-secret", "a-secret"),
        ("a-secret\n\n", "a-secret\n"),
    ],
    ids=["one newline", "none", "only one of two"],
)
def test_the_secret_file_is_read_with_one_trailing_newline_stripped(
    tmp_path: Path,
    content: str,
    secret: str,
) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text(content, encoding="utf-8")

    assert (
        read_secret_file(
            secret_file, setting="oidc_client_secret_file"
        ).get_secret_value()
        == secret
    )


@pytest.mark.parametrize(
    ("content", "is_directory"),
    [
        (None, False),
        (None, True),
        (b"\n", False),
        (b"   \n", False),
        (b"\t", False),
        (b"\n\n", False),
        (_UNDECODABLE, False),
    ],
    ids=[
        "missing",
        "a directory",
        "empty",
        "spaces",
        "a tab",
        "blank lines",
        "undecodable",
    ],
)
def test_a_secret_file_nobody_can_use_refuses_naming_only_the_setting(
    tmp_path: Path,
    content: bytes | None,
    *,
    is_directory: bool,
) -> None:
    secret_file = tmp_path / "secret"
    if is_directory:
        secret_file.mkdir()
    elif content is not None:
        secret_file.write_bytes(content)

    with pytest.raises(ConfigurationError) as refused:
        read_secret_file(secret_file, setting="oidc_client_secret_file")

    assert "oidc_client_secret_file" in str(refused.value)
    assert "fake-secret-bytes" not in str(refused.value)


@pytest.mark.usefixtures("served_database")
def test_an_instance_whose_secret_file_is_gone_refuses_to_start(
    environment: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment.setenv("PRESENTATOR_OIDC_CLIENT_SECRET_FILE", str(tmp_path / "gone"))
    settings = load_settings()

    with pytest.raises(ConfigurationError, match="oidc_client_secret_file"):
        main.build_instance(settings)


@pytest.mark.parametrize(
    ("variable", "value", "setting"),
    [
        (
            "PRESENTATOR_OIDC_ISSUER",
            "http://auth.example.test/realms/test",
            "oidc_issuer",
        ),
        ("PRESENTATOR_OIDC_ISSUER", f"{AN_ISSUER}/", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", f"{AN_ISSUER}?realm=x", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", f"{AN_ISSUER}?", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", f"{AN_ISSUER}#", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", f"{AN_ISSUER}?#", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", f"{AN_ISSUER} x", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", f"{AN_ISSUER}\nx", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", "https://auth.example.test:99999/r", "oidc_issuer"),
        ("PRESENTATOR_OIDC_ISSUER", "https://auth.example.test:bad/r", "oidc_issuer"),
        (
            "PRESENTATOR_OIDC_ISSUER",
            "https://auth.example.test:/realms/t",
            "oidc_issuer",
        ),
        (
            "PRESENTATOR_OIDC_ISSUER",
            "HTTPS://auth.example.test/realms/t",
            "oidc_issuer",
        ),
        (
            "PRESENTATOR_OIDC_ISSUER",
            "https://AUTH.example.test/realms/t",
            "oidc_issuer",
        ),
        ("REALM_CLIENT_ID", "", "client_id"),
        (
            "PRESENTATOR_OIDC_CLIENT_SECRET_FILE",
            "relative/secret",
            "oidc_client_secret_file",
        ),
        ("PRESENTATOR_TRUSTED_PROXIES", "not-an-address", "trusted_proxies"),
        ("PRESENTATOR_PUBLIC_ORIGIN", "*", "public_origin"),
        ("PRESENTATOR_PUBLIC_ORIGIN", "http://presentator.test", "public_origin"),
        (
            "PRESENTATOR_PUBLIC_ORIGIN",
            "https://user@presentator.test",
            "public_origin",
        ),
        ("PRESENTATOR_PUBLIC_ORIGIN", "https://presentator.test/", "public_origin"),
        (
            "PRESENTATOR_PUBLIC_ORIGIN",
            "https://presentator.test/path",
            "public_origin",
        ),
        (
            "PRESENTATOR_PUBLIC_ORIGIN",
            "https://presentator.test?query=yes",
            "public_origin",
        ),
        (
            "PRESENTATOR_PUBLIC_ORIGIN",
            "https://presentator.test#fragment",
            "public_origin",
        ),
        (
            "PRESENTATOR_PUBLIC_ORIGIN",
            "https://presentator.test:not-a-port",
            "public_origin",
        ),
        ("PRESENTATOR_BUILD_RUNNER", "container", "build_runner"),
    ],
    ids=[
        "http issuer",
        "trailing slash",
        "query",
        "empty query",
        "empty fragment",
        "empty query and fragment",
        "space",
        "newline",
        "port too large",
        "port not a number",
        "empty port delimiter",
        "upper-case scheme",
        "upper-case host",
        "no client id",
        "relative file",
        "trusted proxies that are not addresses",
        "public origin that is a wildcard",
        "public origin that is not https",
        "public origin with user info",
        "public origin with a trailing slash",
        "public origin with a path",
        "public origin with a query",
        "public origin with a fragment",
        "public origin with a port that is no number",
        "Cell B26: the removed container build runner",
    ],
)
def test_a_setting_that_is_not_valid_refuses_to_start_naming_it(
    environment: pytest.MonkeyPatch,
    variable: str,
    value: str,
    setting: str,
) -> None:
    environment.setenv(variable, value)

    with pytest.raises(ConfigurationError, match=setting):
        load_settings()


def test_an_explicit_port_stays_part_of_the_issuer_exactly_as_given(
    environment: pytest.MonkeyPatch,
) -> None:
    ported = "https://auth.example.test:8443/realms/test"
    environment.setenv("PRESENTATOR_OIDC_ISSUER", ported)

    assert load_settings().oidc_issuer == ported


def test_a_client_the_library_refuses_refuses_to_start_naming_no_value() -> None:
    settings = a_settings().model_copy(
        update={"realm": A_REALM.model_copy(update={"client_id": ""})}
    )
    secret = SecretStr(A_CLIENT_CREDENTIAL)

    with pytest.raises(ConfigurationError, match="client_id") as refused:
        oidc_client_config(settings, secret, origin=A_BROWSERS_ADDRESS)

    assert A_CLIENT_CREDENTIAL not in str(refused.value)


# T1.
@pytest.mark.parametrize(
    "origin",
    [
        None,
        "http://presentator-talk.test",
        "https://presentator-talk.test/path",
        A_BROWSERS_ADDRESS,
        f"{A_BROWSERS_ADDRESS}:8443",
    ],
    ids=["missing", "http", "a path", "the lobby's hostname", "the lobby's other port"],
)
def test_the_talk_origin_must_be_another_canonical_https_hostname(
    environment: pytest.MonkeyPatch,
    origin: str | None,
) -> None:
    """CF-2: the talk origin is configuration, on its own canonical https hostname."""
    if origin is None:
        environment.delenv("PRESENTATOR_TALK_ORIGIN")
    else:
        environment.setenv("PRESENTATOR_TALK_ORIGIN", origin)

    with pytest.raises(ConfigurationError, match="talk_origin") as refused:
        load_settings()

    assert origin is None or origin not in str(refused.value)


# T15.
def test_each_host_signs_its_cookies_under_its_own_key_and_begins_a_login_at_the_issuer(
    environment: pytest.MonkeyPatch, engine: Engine
) -> None:
    del environment

    settings = load_settings()

    lobby, talk = built_auths(
        settings,
        AuthOwners(
            sign_in=PostgresIdentityWrites(engine, LoggingAuditSink()),
            sessions=PostgresSessions(engine),
            preferences=a_preferences(),
            shell=LOBBY_SHELL,
            redis=SharedRedis(settings.redis_url.get_secret_value()),
            own_body_readers=frozenset(),
        ),
    )

    assert talk.config.session_secret != lobby.config.session_secret
    started = lobby.relying_party.begin_login(ui_locales=None)
    assert started.url.startswith(f"{AN_ISSUER}/protocol/openid-connect/auth?")


@pytest.mark.parametrize(
    "variable",
    [
        "PRESENTATOR_OIDC_ISSUER",
        "REALM_CLIENT_ID",
        "PRESENTATOR_OIDC_CLIENT_SECRET_FILE",
    ],
)
def test_an_instance_without_a_sign_in_setting_refuses_to_start(
    environment: pytest.MonkeyPatch,
    variable: str,
) -> None:
    environment.delenv(variable)

    with pytest.raises(
        ConfigurationError,
        match=variable.removeprefix("PRESENTATOR_").removeprefix("REALM_").lower(),
    ):
        load_settings()
