"""The host served over the people route's prefix, with and without a named client."""

from http import HTTPStatus

import pytest
from fastapi.testclient import TestClient
from webauth.people import PEOPLE_PATH_PREFIX

from presentator.host import main
from presentator.host.config import load_settings
from tests.support.lobby import A_BROWSERS_ADDRESS

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("redis_environment")]


@pytest.mark.usefixtures("served_database")
def test_without_a_named_client_the_admin_prefix_falls_to_the_session_gate(
    environment: pytest.MonkeyPatch,
) -> None:
    """PE-28: the prefix answers like any unknown path until a client is named."""
    path = f"{PEOPLE_PATH_PREFIX}someone"
    settings = load_settings()
    browser = TestClient(
        main.served_by_host(main.build_instance(settings), settings),
        base_url=A_BROWSERS_ADDRESS,
        follow_redirects=False,
    )
    without = browser.delete(path)
    elsewhere = browser.delete("/api/other/people/someone")
    environment.setenv("PRESENTATOR_TOKEN_CLIENTS", "hal")
    settings = load_settings()
    gated = TestClient(
        main.served_by_host(main.build_instance(settings), settings),
        base_url=A_BROWSERS_ADDRESS,
        follow_redirects=False,
    ).delete(path)

    assert without.status_code == elsewhere.status_code
    assert "www-authenticate" not in without.headers
    assert gated.status_code == HTTPStatus.UNAUTHORIZED
    assert gated.headers["www-authenticate"].startswith("Bearer")
