"""A member signs in through the issuer's return; every refusal shows its page.

The issuer is a fake that signs with a key the test generated; the accounts and
the sessions are the real Postgres stores on a database of its own.
"""

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from http import HTTPStatus
from types import SimpleNamespace
from typing import override
from urllib.parse import parse_qs

import pytest
from fastapi import FastAPI
from httpx2 import Response as BrowserAnswer
from pydantic import SecretStr
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME
from webauth.ports import (
    AccountEvent,
    AccountEventKind,
    AccountKind,
    AuditSink,
    SessionRecord,
    SessionRecordStore,
    SessionSummary,
)

from presentator.adapters.audit import LoggingAuditSink
from presentator.api.auth import LOGOUT_PATH
from presentator.application.identity import SESSION_LIFETIME
from presentator.host import main
from tests.support.lobby import (
    AN_ISSUER,
    a_settings,
)
from tests.support.lobby_reads import signed_in_username
from tests.support.log_lines import json_lines, json_logged
from tests.support.sign_in_support import (
    ADMIN,
    MEMBER,
    Scene,
    SceneWiring,
    TransactionDouble,
    a_scene,
    cookie_names,
    the_query_of_signing_in,
)

_TOO_LONG_FOR_A_COOKIE = 4000
_COOKIES_OF_A_SIGN_IN = 2


@pytest.fixture
def scene(engine: Engine) -> Scene:
    return a_scene(engine)


def _cookie(answer: BrowserAnswer, name_part: str) -> str:
    (cookie,) = (
        cookie
        for cookie in answer.headers.get_list("set-cookie")
        if name_part in cookie.split("=", 1)[0]
    )
    return cookie


def test_a_member_signs_in_and_the_303_carries_every_cookie_the_sign_in_needs(
    scene: Scene,
) -> None:
    answer = scene.sign_in()

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert answer.headers["location"] == "/"
    lifetime = f"Max-Age={int(SESSION_LIFETIME.total_seconds())}"
    session = _cookie(answer, DEFAULT_SESSION_COOKIE_NAME)
    assert lifetime in session
    assert "Secure" in session
    assert "HttpOnly" in session
    assert "SameSite=lax" in session
    (pending,) = (
        cookie
        for cookie in answer.headers.get_list("set-cookie")
        if "Max-Age=0" in cookie
    )
    assert pending.startswith("__Host-")
    assert len(cookie_names(answer)) == _COOKIES_OF_A_SIGN_IN
    assert not [name for name in cookie_names(answer) if "id_token" in name]


def _claims_of(token: str | None) -> dict[str, object]:
    assert token is not None
    payload = token.split(".")[1]
    document: dict[str, object] = json.loads(base64.urlsafe_b64decode(payload + "=="))
    return document


def test_a_stale_csrf_cookie_of_the_removed_token_layer_does_not_block_a_sign_in(
    scene: Scene,
) -> None:
    """The removed second cookie is ignored at sign-in."""
    scene.lobby.client.cookies.set("__Host-csrf_token", "stale")

    answer = scene.sign_in()

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert scene.count("sessions") == 1


def test_the_session_row_holds_the_id_token_the_sign_in_returned(
    scene: Scene,
) -> None:
    """SI-7: the row holds the ID token the issuer returned."""
    scene.sign_in(username="felix")

    (stored,) = scene.stored_id_tokens()
    claims = _claims_of(stored)
    assert (claims["sub"], claims["preferred_username"]) == ("subject-1", "felix")


def test_an_id_token_longer_than_a_cookie_could_hold_is_stored_whole(
    scene: Scene,
) -> None:
    """An ID token past the old cookie bound is stored whole."""
    answer = scene.sign_in(username="x" * _TOO_LONG_FOR_A_COOKIE)

    assert answer.status_code == HTTPStatus.SEE_OTHER
    (stored,) = scene.stored_id_tokens()
    assert _claims_of(stored)["preferred_username"] == "x" * _TOO_LONG_FOR_A_COOKIE


@pytest.mark.parametrize(
    ("groups", "role"),
    [
        pytest.param(MEMBER, "user", id="member"),
        pytest.param(ADMIN, "admin", id="admin group member"),
        pytest.param(["/apps/presentator/admin"], "admin", id="admin group alone"),
    ],
)
def test_the_groups_the_issuer_names_decide_the_role_the_account_gets(
    scene: Scene, groups: list[str], role: str
) -> None:
    """SI-1: the groups the issuer names decide the role the account gets."""
    scene.sign_in(groups=groups)

    account = scene.users.get("subject-1")
    assert account is not None
    assert account.role == role


def test_a_browser_sign_in_creates_its_account_as_a_person(scene: Scene) -> None:
    scene.sign_in(groups=MEMBER)

    account = scene.users.get("subject-1")
    assert account is not None
    assert account.kind is AccountKind.PERSON


def test_a_changed_membership_changes_the_role_at_the_next_sign_in_and_is_audited(
    scene: Scene,
) -> None:
    scene.sign_in(groups=ADMIN)
    scene.sign_in(groups=ADMIN)
    scene.sign_in(groups=MEMBER)

    account = scene.users.get("subject-1")
    assert account is not None
    assert account.role == "user"
    assert [
        (event.kind, event.role, event.previous_role) for event in scene.audit.events
    ] == [
        (AccountEventKind.USER_CREATED, "admin", None),
        (AccountEventKind.ROLE_CHANGED, "user", "admin"),
    ]


def test_the_request_after_sign_in_is_signed_in_through_the_session_decider(
    scene: Scene,
) -> None:
    scene.sign_in(username="anna")

    assert signed_in_username(scene.lobby.client) == "anna"
    assert scene.count("sessions") == 1


def test_an_ordinary_answer_refreshes_no_cookie_and_a_later_sign_in_issues_fresh_ones(
    scene: Scene,
) -> None:
    first = scene.sign_in()

    assert scene.lobby.client.get("/").headers.get_list("set-cookie") == []
    scene.lobby.client.post(LOGOUT_PATH)
    second = scene.sign_in()

    assert _cookie(second, DEFAULT_SESSION_COOKIE_NAME) != _cookie(
        first, DEFAULT_SESSION_COOKIE_NAME
    )


@pytest.mark.parametrize(
    ("next_path", "landing"),
    [
        pytest.param("//evil.example", "/", id="scheme-relative"),
        pytest.param("https://evil.example/", "/", id="absolute"),
        pytest.param("/\\evil", "/", id="backslash"),
        pytest.param("/decks/x?y=1", "/decks/x?y=1", id="a path of the app"),
    ],
)
def test_the_sign_in_lands_on_a_path_of_the_app_and_on_nothing_foreign(
    scene: Scene, next_path: str, landing: str
) -> None:
    answer = scene.sign_in(next_path=next_path)

    assert answer.headers["location"] == landing


def _state_mismatch(scene: Scene) -> BrowserAnswer:
    scene.begin(scene.lobby.client)
    return scene.lobby.client.get("/auth/callback?code=a-code&state=not-the-state")


def _expired_pending_login(scene: Scene) -> BrowserAnswer:
    authorization = scene.begin(scene.lobby.client)
    query = the_query_of_signing_in(
        scene.issuer,
        authorization,
        subject="subject-1",
        groups=MEMBER,
        username="felix",
    )
    scene.lobby.clock.advance(timedelta(hours=1))
    return scene.lobby.client.get(f"/auth/callback?{query}")


def _token_endpoint_down(scene: Scene) -> BrowserAnswer:
    scene.issuer.token_endpoint_down = True
    return scene.sign_in()


def _key_set_down(scene: Scene) -> BrowserAnswer:
    scene.issuer.key_set_down = True
    return scene.sign_in()


def _the_person_declined(scene: Scene) -> BrowserAnswer:
    authorization = scene.begin(scene.lobby.client)
    query = the_query_of_signing_in(
        scene.issuer,
        authorization,
        subject="subject-1",
        groups=MEMBER,
        username="felix",
    )
    state = parse_qs(query)["state"][0]
    return scene.lobby.client.get(f"/auth/callback?error=access_denied&state={state}")


def _in_another_group(scene: Scene) -> BrowserAnswer:
    return scene.sign_in(groups=["/apps/another"])


def _in_no_group(scene: Scene) -> BrowserAnswer:
    return scene.sign_in(groups=[])


def _in_groups_named_without_a_path(scene: Scene) -> BrowserAnswer:
    return scene.sign_in(groups=["presentator", "admin"])


def _a_username_another_subject_holds(scene: Scene) -> BrowserAnswer:
    scene.users.create_for_subject("subject-0", "felix", "user", AccountKind.PERSON)
    return scene.sign_in(subject="subject-1", username="felix")


_REFUSALS = [
    pytest.param(_state_mismatch, id="state mismatch"),
    pytest.param(_expired_pending_login, id="expired pending login"),
    pytest.param(_token_endpoint_down, id="token endpoint down"),
    pytest.param(_key_set_down, id="key set down"),
    pytest.param(_the_person_declined, id="the person declined"),
    pytest.param(_a_username_another_subject_holds, id="username taken"),
]
_NO_ACCESS = [
    pytest.param(_in_another_group, id="another group"),
    pytest.param(_in_no_group, id="no group"),
    pytest.param(_in_groups_named_without_a_path, id="bare group names"),
]
_ALL_REFUSALS = [*_REFUSALS, *_NO_ACCESS]


@pytest.mark.parametrize("drive", _REFUSALS)
def test_every_refusal_redirects_to_the_login_failed_page(
    scene: Scene, drive: Callable[[Scene], BrowserAnswer]
) -> None:
    answer = drive(scene)

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert answer.headers["location"] == "/login/login-failed"
    assert answer.content == b""


@pytest.mark.parametrize("drive", _NO_ACCESS)
def test_a_person_outside_the_group_is_redirected_to_the_no_access_page(
    scene: Scene, drive: Callable[[Scene], BrowserAnswer]
) -> None:
    """SI-1: a person outside the group is redirected to the no access page."""
    answer = drive(scene)

    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert answer.headers["location"] == "/login/no-access"
    assert answer.content == b""


def test_log_out_on_the_no_access_page_asks_the_issuer_without_a_hint(
    scene: Scene,
) -> None:
    """The no-access page logs out without a hint."""
    _in_another_group(scene)

    answer = scene.lobby.client.post(
        LOGOUT_PATH, headers={"content-type": "application/x-www-form-urlencoded"}
    )

    assert answer.status_code == HTTPStatus.OK
    assert 'name="post_logout_redirect_uri"' in answer.text
    assert "id_token_hint" not in answer.text
    assert scene.count("sessions") == 0
    assert "Max-Age=0" in _cookie(answer, DEFAULT_SESSION_COOKIE_NAME)


def test_a_member_who_left_the_group_is_refused_and_returns_to_the_same_account(
    scene: Scene,
) -> None:
    scene.sign_in()
    account = scene.users.get("subject-1")

    refused = scene.sign_in(groups=["/apps/another"])

    assert refused.headers["location"] == "/login/no-access"
    assert (scene.count("users"), scene.count("sessions")) == (1, 1)
    assert [event.kind for event in scene.audit.events] == [
        AccountEventKind.USER_CREATED
    ]
    assert scene.sign_in().status_code == HTTPStatus.SEE_OTHER
    assert scene.count("users") == 1
    assert scene.users.get("subject-1") == account


@pytest.mark.parametrize("drive", _ALL_REFUSALS)
def test_a_refusal_sets_no_session_cookie_and_keeps_only_what_the_library_cleared(
    scene: Scene, drive: Callable[[Scene], BrowserAnswer]
) -> None:
    page = drive(scene)

    (cleared,) = page.headers.get_list("set-cookie")
    assert cleared.startswith("__Host-")
    assert "Max-Age=0" in cleared


@pytest.mark.parametrize("drive", _ALL_REFUSALS)
def test_a_refusal_writes_no_session_and_no_account(
    scene: Scene, drive: Callable[[Scene], BrowserAnswer]
) -> None:
    accounts_before = scene.count("users")

    drive(scene)

    assert scene.count("sessions") == 0
    assert scene.count("users") == accounts_before + (
        1 if drive is _a_username_another_subject_holds else 0
    )


def test_an_issuer_that_differs_in_case_from_the_bound_one_is_a_foreign_issuer(
    engine: Engine,
) -> None:
    scene = a_scene(engine, SceneWiring(realm=AN_ISSUER.replace("auth.", "AUTH.")))

    page = scene.sign_in()

    assert page.headers["location"] == "/login/login-failed"
    assert (scene.count("users"), scene.count("sessions")) == (0, 0)


def test_a_signed_in_person_stays_signed_in_while_the_issuer_is_down(
    scene: Scene,
) -> None:
    scene.sign_in()
    scene.issuer.token_endpoint_down = True
    scene.issuer.key_set_down = True

    assert scene.lobby.client.get("/").status_code == HTTPStatus.OK


def test_one_callback_enters_the_transaction_once_on_a_worker_thread(
    engine: Engine,
) -> None:
    double = TransactionDouble()
    scene = a_scene(engine, SceneWiring(transaction=double.around))

    scene.sign_in()

    assert [step for step, _ in double.log] == ["entered", "left"]
    assert double.log[0] == ("entered", False)


@dataclass
class DiskFailingSessions(SessionRecordStore):
    """The real session store, whose `create` raises each of `failures` once."""

    real: SessionRecordStore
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
    ) -> SessionRecord:
        if self.failures:
            raise self.failures.pop()
        return self.real.create(
            user_id,
            session_id=session_id,
            now=now,
            expires_at=expires_at,
            refresh_token=refresh_token,
            id_token=id_token,
            account_language=account_language,
        )

    def load(self, session_id: str) -> SessionRecord | None:
        return self.real.load(session_id)

    def touch(self, session_id: str, *, expires_at: datetime) -> bool:
        return self.real.touch(session_id, expires_at=expires_at)

    def replace_refresh_token(
        self, session_id: str, *, refresh_token: SecretStr
    ) -> bool:
        return self.real.replace_refresh_token(session_id, refresh_token=refresh_token)

    def delete(self, session_id: str) -> None:
        self.real.delete(session_id)

    def delete_for_user(self, user_id: str) -> int:
        return self.real.delete_for_user(user_id)

    def prune_overflow(self, user_id: str, keep_newest: int) -> None:
        self.real.prune_overflow(user_id, keep_newest)

    def summaries_for_user(self, user_id: str) -> tuple[SessionSummary, ...]:
        return self.real.summaries_for_user(user_id)


def test_a_store_failure_inside_the_callback_leaves_no_account_no_session_and_no_audit(
    engine: Engine,
) -> None:
    failures: list[Exception] = [OperationalError(None, None, Exception("disk I/O"))]
    double = TransactionDouble(
        through=lambda stores: replace(
            stores, sessions=DiskFailingSessions(stores.sessions, failures)
        )
    )
    scene = a_scene(engine, SceneWiring(transaction=double.around))
    browser = scene.browser(raise_server_exceptions=False)

    failed = scene.sign_in(browser)

    assert failed.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert DEFAULT_SESSION_COOKIE_NAME not in cookie_names(failed)
    assert (scene.count("users"), scene.count("sessions")) == (0, 0)
    assert scene.audit.events == []
    retried = scene.sign_in(browser)
    assert retried.status_code == HTTPStatus.SEE_OTHER
    assert (scene.count("users"), scene.count("sessions")) == (1, 1)
    assert [event.kind for event in scene.audit.events] == [
        AccountEventKind.USER_CREATED
    ]


def test_a_username_another_account_holds_writes_nothing_and_closes_the_transaction(
    scene: Scene,
) -> None:
    refused = _a_username_another_subject_holds(scene)

    assert refused.headers["location"] == "/login/login-failed"
    assert (scene.count("users"), scene.count("sessions")) == (1, 0)
    assert scene.audit.events == []
    scene.users.create_for_subject("subject-2", "anna", "user", AccountKind.PERSON)
    assert scene.users.get("subject-2") is not None


def test_the_audit_sink_logs_the_event_the_person_and_the_roles_at_info(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sink: AuditSink = LoggingAuditSink()

    with json_logged(capsys) as logged:
        sink.account_event(
            AccountEvent(
                kind=AccountEventKind.ROLE_CHANGED,
                actor_id=None,
                subject_id="subject-1",
                role="admin",
                previous_role="user",
            )
        )

    (line,) = logged.lines
    assert line["event"] == "account_event.recorded"
    assert line["level"] == "info"
    assert line["kind"] == AccountEventKind.ROLE_CHANGED.value
    assert line["sub"] == "subject-1"
    assert "subject_id" not in line
    assert (line["role"], line["previous_role"]) == ("admin", "user")


@pytest.mark.usefixtures("json_logging")
def test_an_audit_record_reaches_stdout_as_json_after_the_hosts_logging_setup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(main, "load_settings", a_settings)

    def an_instance_without_a_server(
        settings: object, issuer_calls: object, migrations_directory: object
    ) -> SimpleNamespace:
        del settings, issuer_calls, migrations_directory
        return SimpleNamespace(lobby=FastAPI())

    monkeypatch.setattr(main, "build_instance", an_instance_without_a_server)

    async def without_serving(
        instance: SimpleNamespace, settings: object, stop_line: object
    ) -> None:
        del instance, settings, stop_line

    monkeypatch.setattr(main, "serve", without_serving)

    main.main([])
    LoggingAuditSink().account_event(
        AccountEvent(
            kind=AccountEventKind.USER_CREATED,
            actor_id=None,
            subject_id="subject-9",
            role="user",
        )
    )

    (audit,) = [
        line
        for line in json_lines(capsys.readouterr().out)
        if line["event"] == "account_event.recorded"
    ]
    assert audit["service"] == "presentator"
    assert audit["level"] == "info"
