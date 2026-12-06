"""A username another account holds refuses the sign-in and writes nothing."""

from collections.abc import Callable
from http import HTTPStatus

import pytest
from httpx2 import Response as BrowserAnswer
from sqlalchemy import Engine
from webauth.ports import AccountKind

from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.support.sign_in_scene import Scene

pytestmark = pytest.mark.integration

_LOGIN_FAILED = "/login/login-failed"


@pytest.fixture
def scene(engine: Engine) -> Scene:
    return a_postgres_scene(engine)


def _a_username_another_subject_holds(scene: Scene) -> BrowserAnswer:
    scene.users.create_for_subject("subject-0", "felix", "user", AccountKind.PERSON)
    return scene.sign_in(subject="subject-1", username="felix")


def test_a_username_another_account_holds_writes_nothing_and_closes_the_transaction(
    scene: Scene,
) -> None:
    refused = _a_username_another_subject_holds(scene)

    assert refused.headers["location"] == _LOGIN_FAILED
    assert (scene.count("users"), scene.count("sessions")) == (1, 0)
    assert scene.audit.events == []
    scene.users.create_for_subject("subject-2", "anna", "user", AccountKind.PERSON)
    assert scene.users.get("subject-2") is not None


_USERNAME_TAKEN = [
    pytest.param(_a_username_another_subject_holds, id="username taken"),
]


@pytest.mark.parametrize(
    ("drive", "location"),
    [
        pytest.param(
            _a_username_another_subject_holds, _LOGIN_FAILED, id="username taken"
        )
    ],
)
def test_every_refusal_redirects_to_the_page_that_names_it(
    scene: Scene, drive: Callable[[Scene], BrowserAnswer], location: str
) -> None:
    """SI-1, SI-12: each refusal lands on its own page, the no access ids prove SI-1."""
    answer = drive(scene)

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert answer.headers["location"] == location
    assert answer.content == b""


@pytest.mark.parametrize("drive", _USERNAME_TAKEN)
def test_a_refusal_sets_no_session_cookie_and_keeps_only_what_the_library_cleared(
    scene: Scene, drive: Callable[[Scene], BrowserAnswer]
) -> None:
    page = drive(scene)

    (cleared,) = page.headers.get_list("set-cookie")
    assert cleared.startswith("__Host-")
    assert "Max-Age=0" in cleared


@pytest.mark.parametrize("drive", _USERNAME_TAKEN)
def test_a_refusal_writes_no_session_and_no_account(
    scene: Scene, drive: Callable[[Scene], BrowserAnswer]
) -> None:
    accounts_before = scene.count("users")

    drive(scene)

    assert scene.count("sessions") == 0
    assert scene.count("users") == accounts_before + 1
