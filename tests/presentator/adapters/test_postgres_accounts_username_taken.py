"""A username another account holds refuses the sign-in and writes nothing."""

import pytest
from httpx2 import Response as BrowserAnswer
from webauth.ports import AccountKind

from tests.support.refusal_assertions import (
    assert_redirects_to_the_page_that_names_the_refusal,
    assert_sets_no_session_cookie_and_keeps_only_what_the_library_cleared,
)
from tests.support.sign_in_scene import Scene

pytestmark = pytest.mark.integration

_LOGIN_FAILED = "/login/login-failed"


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


def test_a_username_taken_redirects_to_the_login_failed_page(scene: Scene) -> None:
    """SI-12: the username another account holds lands on the login-failed page."""
    assert_redirects_to_the_page_that_names_the_refusal(
        _a_username_another_subject_holds(scene), _LOGIN_FAILED
    )


def test_a_username_taken_sets_no_session_cookie_and_keeps_only_cleared_ones(
    scene: Scene,
) -> None:
    assert_sets_no_session_cookie_and_keeps_only_what_the_library_cleared(
        _a_username_another_subject_holds(scene)
    )


def test_a_username_taken_writes_no_session_and_no_account(scene: Scene) -> None:
    accounts_before = scene.count("users")

    _a_username_another_subject_holds(scene)

    assert scene.count("sessions") == 0
    assert scene.count("users") == accounts_before + 1
