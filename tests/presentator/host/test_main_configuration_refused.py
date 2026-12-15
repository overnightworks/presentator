"""A refused configuration ends the start in one JSON line naming the setting."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from logline.testing import LogStream

from presentator.host import main
from presentator.host.lifecycle import ServerEvent
from tests.support.lobby import A_BROWSERS_ADDRESS

pytestmark = pytest.mark.integration

type Arrangement = Callable[[pytest.MonkeyPatch, Path], str]

_AN_HTTP_ORIGIN = "http://presentator.test"
_A_DATABASE_URL = "postgresql://somebody@database.test/presentator"


def _http_public_origin(environment: pytest.MonkeyPatch, directory: Path) -> str:
    del directory
    environment.setenv("PRESENTATOR_PUBLIC_ORIGIN", _AN_HTTP_ORIGIN)
    return _AN_HTTP_ORIGIN


def _talk_on_the_lobby_hostname(
    environment: pytest.MonkeyPatch, directory: Path
) -> str:
    del directory
    environment.setenv("PRESENTATOR_TALK_ORIGIN", A_BROWSERS_ADDRESS)
    return A_BROWSERS_ADDRESS


def _unreadable_password_file(environment: pytest.MonkeyPatch, directory: Path) -> str:
    password_file = str(directory / "no-password-here")
    environment.setenv("PRESENTATOR_DATABASE_URL", _A_DATABASE_URL)
    environment.setenv("PRESENTATOR_DATABASE_PASSWORD_FILE", password_file)
    return password_file


def _an_unknown_agent_setting(environment: pytest.MonkeyPatch, directory: Path) -> str:
    del directory
    unknown = "a-value-no-setting-owns"
    environment.setenv("PRESENTATOR_AGENT__BACKENDS", unknown)
    return unknown


def _an_issuer_the_sign_in_client_refuses(
    environment: pytest.MonkeyPatch, directory: Path
) -> str:
    del directory
    # The settings take the host; the client refuses it as no plain host.
    issuer = "https://sign_in.presentator.test/realms/refused"
    environment.setenv("PRESENTATOR_OIDC_ISSUER", issuer)
    return issuer


def _no_key_file(environment: pytest.MonkeyPatch, directory: Path) -> str:
    environment.delenv("PRESENTATOR_SECRET_KEY_FILE")
    return str(directory)


def _a_port_no_socket_binds(unbindable: str) -> Arrangement:
    def arrange(environment: pytest.MonkeyPatch, directory: Path) -> str:
        del directory
        environment.setenv("PRESENTATOR_PORT", unbindable)
        return unbindable

    return arrange


def _a_log_level_logline_does_not_name(
    environment: pytest.MonkeyPatch, directory: Path
) -> str:
    del directory
    unnamed = "chatty"
    environment.setenv("LOG_LEVEL", unnamed)
    return unnamed


def _a_statement_timeout_of(refused: str) -> Arrangement:
    def arrange(environment: pytest.MonkeyPatch, directory: Path) -> str:
        del directory
        environment.setenv("PRESENTATOR_DATABASE_STATEMENT_TIMEOUT_SECONDS", refused)
        return refused

    return arrange


def _no_database(environment: pytest.MonkeyPatch, directory: Path) -> str:
    environment.delenv("PRESENTATOR_DATABASE_URL")
    environment.delenv("PRESENTATOR_DATABASE_PASSWORD_FILE")
    return str(directory)


def _no_bucket(environment: pytest.MonkeyPatch, directory: Path) -> str:
    environment.delenv("PRESENTATOR_S3_BUCKET")
    return str(directory)


def _a_login_group_without_a_slash(
    environment: pytest.MonkeyPatch, directory: Path
) -> str:
    del directory
    refused = "a-login-group-no-slash-starts"
    environment.setenv("REALM_LOGIN_GROUP", refused)
    return refused


def _an_admin_group_outside_the_login_group(
    environment: pytest.MonkeyPatch, directory: Path
) -> str:
    del directory
    outside = "/outside/the-login-group"
    environment.setenv("REALM_ADMIN_GROUP", outside)
    return outside


def _a_malformed_login_group_and_no_bucket(
    environment: pytest.MonkeyPatch, directory: Path
) -> str:
    _no_bucket(environment, directory)
    return _a_login_group_without_a_slash(environment, directory)


def _unparsable_object_store_key(
    environment: pytest.MonkeyPatch, directory: Path
) -> str:
    key_file = directory / "object-store-key"
    key_file.write_text("aws_access_key_id = no section holds this\n")
    environment.setenv("AWS_SHARED_CREDENTIALS_FILE", str(key_file))
    return str(key_file)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Refusal:
    arguments: list[str]
    arrange: Arrangement
    setting: str


@pytest.mark.parametrize(
    "refusal",
    [
        _Refusal(
            arguments=[],
            arrange=_http_public_origin,
            setting="PRESENTATOR_PUBLIC_ORIGIN",
        ),
        _Refusal(
            arguments=[],
            arrange=_talk_on_the_lobby_hostname,
            setting="PRESENTATOR_TALK_ORIGIN",
        ),
        _Refusal(
            arguments=[],
            arrange=_unreadable_password_file,
            setting="PRESENTATOR_DATABASE_PASSWORD_FILE",
        ),
        _Refusal(
            arguments=[], arrange=_no_key_file, setting="PRESENTATOR_SECRET_KEY_FILE"
        ),
        _Refusal(
            arguments=[],
            arrange=_an_unknown_agent_setting,
            setting="PRESENTATOR_AGENT__BACKENDS",
        ),
        _Refusal(
            arguments=[],
            arrange=_a_port_no_socket_binds("1000000"),
            setting="PRESENTATOR_PORT",
        ),
        _Refusal(
            arguments=[],
            arrange=_a_port_no_socket_binds("-5"),
            setting="PRESENTATOR_PORT",
        ),
        _Refusal(
            arguments=[],
            arrange=_a_log_level_logline_does_not_name,
            setting="LOG_LEVEL",
        ),
        _Refusal(
            arguments=["migrate"],
            arrange=_a_log_level_logline_does_not_name,
            setting="LOG_LEVEL",
        ),
        _Refusal(
            arguments=[],
            arrange=_an_issuer_the_sign_in_client_refuses,
            setting="PRESENTATOR_OIDC_ISSUER,REALM_CLIENT_ID,"
            "PRESENTATOR_OIDC_CLIENT_SECRET_FILE,REALM_SPEECH_SCOPE,"
            "PRESENTATOR_PUBLIC_ORIGIN,PRESENTATOR_TALK_ORIGIN",
        ),
        _Refusal(
            arguments=[],
            arrange=_no_database,
            setting="PRESENTATOR_DATABASE_URL,PRESENTATOR_DATABASE_PASSWORD_FILE",
        ),
        _Refusal(arguments=[], arrange=_no_bucket, setting="PRESENTATOR_S3_BUCKET"),
        _Refusal(
            arguments=[],
            arrange=_a_login_group_without_a_slash,
            setting="REALM_LOGIN_GROUP",
        ),
        _Refusal(
            arguments=[],
            arrange=_an_admin_group_outside_the_login_group,
            setting="REALM_ADMIN_GROUP",
        ),
        _Refusal(
            arguments=[],
            arrange=_a_malformed_login_group_and_no_bucket,
            setting="PRESENTATOR_S3_BUCKET,REALM_LOGIN_GROUP",
        ),
        # Postgres reads zero as no bound at all; written so that the log's own
        # digits never spell it.
        _Refusal(
            arguments=[],
            arrange=_a_statement_timeout_of("0e0"),
            setting="PRESENTATOR_DATABASE_STATEMENT_TIMEOUT_SECONDS",
        ),
        # Postgres holds no timeout past 2**31 - 1 milliseconds, the wait for
        # the refresh's default build bound added.
        *(
            _Refusal(
                arguments=[],
                arrange=_a_statement_timeout_of(past_range),
                setting="PRESENTATOR_DATABASE_STATEMENT_TIMEOUT_SECONDS",
            )
            for past_range in ("2147483", "3000000", "1e9")
        ),
        _Refusal(
            arguments=[],
            arrange=_unparsable_object_store_key,
            setting="AWS_SHARED_CREDENTIALS_FILE,AWS_CONFIG_FILE",
        ),
        _Refusal(
            arguments=["migrate"],
            arrange=_no_database,
            setting="PRESENTATOR_DATABASE_URL,PRESENTATOR_DATABASE_PASSWORD_FILE",
        ),
    ],
)
@pytest.mark.usefixtures("served_database")
def test_a_refused_configuration_ends_in_one_failed_line_naming_the_setting(
    environment: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    refusal: _Refusal,
) -> None:
    never_logged = refusal.arrange(environment, tmp_path)

    with pytest.raises(SystemExit) as ended:
        main.main(refusal.arguments)

    assert ended.value.code == 1
    logged = LogStream(capsys.readouterr().out)
    (failed,) = logged.events(ServerEvent.PROCESS_FAILED)
    assert (failed["level"], failed["reason"]) == ("error", "configuration_refused")
    assert failed["setting"] == refusal.setting
    assert never_logged not in logged.text()
    assert not capsys.readouterr().err
