"""A failing session store answers 503 and leaves the sign-in or logout where it was."""

from dataclasses import dataclass, replace
from datetime import datetime
from http import HTTPStatus
from typing import override

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from webauth.ports import AccountEventKind, AccountTheme, SessionRecord

from presentator.api.auth import LOGOUT_PATH
from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.support.logout_page import A_FORM
from tests.support.sign_in_scene import SceneWiring
from tests.support.sign_in_support import (
    SessionsAround,
    TransactionDouble,
    cookie_names,
)

pytestmark = pytest.mark.integration


@dataclass
class Breakdown:
    """Whether the disk behind the double has failed yet; the sign-in comes first."""

    now: bool = False


@dataclass(frozen=True)
class SessionsThatBreakOnDelete(SessionsAround):
    """The real session store, whose delete raises once the breakdown has begun."""

    breakdown: Breakdown

    @override
    def delete(self, session_id: str) -> None:
        if self.breakdown.now:
            message = "disk I/O error"
            raise OperationalError(None, None, Exception(message))
        super().delete(session_id)


@pytest.fixture
def breakdown() -> Breakdown:
    return Breakdown()


def test_a_store_failure_in_the_logout_answers_503_clears_no_cookie_and_keeps_the_row(
    engine: Engine,
    breakdown: Breakdown,
) -> None:
    double = TransactionDouble(
        through=lambda stores: replace(
            stores, sessions=SessionsThatBreakOnDelete(stores.sessions, breakdown)
        )
    )
    scene = a_postgres_scene(engine, SceneWiring(transaction=double.around))
    browser = scene.browser(raise_server_exceptions=False)
    scene.sign_in(browser)
    breakdown.now = True

    failed = browser.post(LOGOUT_PATH, headers=A_FORM)

    assert failed.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert failed.headers.get_list("set-cookie") == []
    assert scene.count("sessions") == 1
    breakdown.now = False
    assert browser.post(LOGOUT_PATH, headers=A_FORM).status_code == HTTPStatus.OK
    assert scene.count("sessions") == 0


@dataclass(frozen=True)
class DiskFailingSessions(SessionsAround):
    """The real session store, whose `create` raises each of `failures` once."""

    failures: list[Exception]

    @override
    def create(
        self,
        user_id: str,
        *,
        session_id: str,
        now: datetime,
        expires_at: datetime,
        refresh_token: SecretStr | None,
        id_token: SecretStr | None,
        account_language: str | None,
        account_theme: AccountTheme | None,
    ) -> SessionRecord:
        if self.failures:
            raise self.failures.pop()
        return super().create(
            user_id,
            session_id=session_id,
            now=now,
            expires_at=expires_at,
            refresh_token=refresh_token,
            id_token=id_token,
            account_language=account_language,
            account_theme=account_theme,
        )


@pytest.fixture
def failures() -> list[Exception]:
    return [OperationalError(None, None, Exception("disk I/O"))]


def test_a_store_failure_inside_the_callback_leaves_no_account_no_session_and_no_audit(
    engine: Engine,
    failures: list[Exception],
) -> None:
    double = TransactionDouble(
        through=lambda stores: replace(
            stores, sessions=DiskFailingSessions(stores.sessions, failures)
        )
    )
    scene = a_postgres_scene(engine, SceneWiring(transaction=double.around))
    browser = scene.browser(raise_server_exceptions=False)

    failed = scene.sign_in(browser)

    assert failed.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert scene.config.session_cookie_name not in cookie_names(failed)
    assert (scene.count("users"), scene.count("sessions")) == (0, 0)
    assert scene.audit.events == []
    retried = scene.sign_in(browser)
    assert retried.status_code == HTTPStatus.SEE_OTHER
    assert (scene.count("users"), scene.count("sessions")) == (1, 1)
    assert [event.kind for event in scene.audit.events] == [
        AccountEventKind.USER_CREATED
    ]
