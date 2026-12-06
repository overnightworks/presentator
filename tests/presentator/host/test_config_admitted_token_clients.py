"""The settings that name the clients admitted to the people route."""

from pathlib import Path

import pytest

from presentator.host.config import load_settings
from presentator.host.environment import ConfigurationError

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("redis_environment")]


@pytest.mark.parametrize(
    ("given", "admitted"),
    [
        ("", frozenset[str]()),
        ("hal", frozenset({"hal"})),
        ("hal, second-hal", frozenset({"hal", "second-hal"})),
    ],
)
def test_the_admitted_token_clients_are_the_comma_separated_ids(
    environment: pytest.MonkeyPatch, given: str, admitted: frozenset[str]
) -> None:
    """The setting is read as comma-separated client ids."""
    environment.setenv("PRESENTATOR_TOKEN_CLIENTS", given)

    assert load_settings().admitted_token_clients() == admitted


@pytest.mark.parametrize("given", [" ", "hal,", ",hal", "hal,,second-hal"])
def test_an_empty_entry_among_the_admitted_token_clients_refuses_to_start(
    environment: pytest.MonkeyPatch, given: str
) -> None:
    """A list with an empty entry refuses to start."""
    environment.setenv("PRESENTATOR_TOKEN_CLIENTS", given)

    with pytest.raises(ConfigurationError, match="token_clients"):
        load_settings()


@pytest.mark.usefixtures("environment")
@pytest.mark.parametrize("entry", ["hal", ""], ids=["a filled entry", "an empty entry"])
def test_the_retired_setting_in_an_env_file_refuses_to_start_and_is_named(
    tmp_path: Path, entry: str
) -> None:
    """A missed rename in the application's `.env` is loud."""
    (tmp_path / ".env").write_text(f"PRESENTATOR_ADMIN_TOKEN_CLIENTS={entry}\n")

    with pytest.raises(ConfigurationError, match="admin_token_clients"):
        load_settings()


def test_the_retired_setting_in_the_process_environment_is_ignored(
    environment: pytest.MonkeyPatch,
) -> None:
    """The silent case the release's migration step exists for."""
    environment.setenv("PRESENTATOR_ADMIN_TOKEN_CLIENTS", "hal")

    assert load_settings().admitted_token_clients() == frozenset()
