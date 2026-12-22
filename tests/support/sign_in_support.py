"""Shared arrangement for the sign-in tests: a lobby, a fake issuer, real stores."""

import asyncio
import json
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from http import HTTPStatus
from typing import override

from httpx2 import Response as BrowserAnswer
from pydantic import SecretStr
from webauth.oidc import (
    TokenEndpointAnswer,
    TokenRequest,
)
from webauth.ports import (
    AccountTheme,
    SessionRecord,
    SessionRecordStore,
    SessionSummary,
    SignInStores,
    SignInTransaction,
)
from webauth.testing import ABSENT, FakeIssuer

from tests.presentator.application.support.fakes import (
    FrozenClock,
)
from tests.support.lobby import (
    A_CLIENT_ID,
    AN_ISSUER,
    NoSignInTransaction,
)

MEMBER = ["/apps/presentator"]
ADMIN = ["/apps/presentator", "/apps/presentator/admin"]
_ACCESS_TOKEN_LIFETIME_SECONDS = 300
CLIENT_CREDENTIALS = "client_credentials"


class WorkloadRefusals:
    """The token endpoint of a scene: the package issuer and refusals it cannot give.

    A workload grant the package refuses itself (`service_accounts_enabled` off)
    needs nothing here; a refusal of another kind, with a description of the
    test's own, is set with `refuse`.
    """

    def __init__(self, issuer: FakeIssuer) -> None:
        """Wrap `issuer`; no workload grant is refused until a test says so."""
        self._issuer = issuer
        self._refusal: tuple[str, str] | None = None

    def refuse(self, error: str, description: str) -> None:
        """Answer every later workload grant with 400, `error` and `description`."""
        self._refusal = (error, description)

    def post_token_request(self, request: TokenRequest) -> TokenEndpointAnswer:
        answer = self._issuer.post_token_request(request)
        if self._refusal is None or request.form["grant_type"] != CLIENT_CREDENTIALS:
            return answer
        error, description = self._refusal
        document = {"error": error, "error_description": description}
        return TokenEndpointAnswer(
            HTTPStatus.BAD_REQUEST, json.dumps(document).encode()
        )


def refusing_workload_grants_as_the_package_does(issuer: FakeIssuer) -> None:
    """Make the issuer refuse every later workload grant as the realm does."""
    issuer.service_accounts_enabled = False


@cache
def the_package_refusal_description() -> str:
    """The `error_description` the package's issuer gives a refused workload grant."""
    issuer = FakeIssuer(issuer=AN_ISSUER, client_id=A_CLIENT_ID, clock=lambda: 0.0)
    refusing_workload_grants_as_the_package_does(issuer)
    request = TokenRequest(
        url=AN_ISSUER,
        form={"grant_type": CLIENT_CREDENTIALS},
        authorization=SecretStr(""),
    )
    document = json.loads(issuer.post_token_request(request).body)
    return str(document["error_description"])


def an_issuer(clock: FrozenClock) -> FakeIssuer:
    """The issuer of the lobby's realm, issuing at the instant `clock` reads."""
    issuer = FakeIssuer(
        issuer=AN_ISSUER,
        client_id=A_CLIENT_ID,
        clock=lambda: clock.now().timestamp(),
    )
    # A workload token with no expiry is never reused, so every opening of a
    # hearing asks the issuer again.
    issuer.workload_answer_members["expires_in"] = ABSENT
    return issuer


def the_query_of_signing_in(
    issuer: FakeIssuer,
    authorization_url: str,
    *,
    subject: str,
    groups: list[str],
    username: str | None,
) -> str:
    """What the issuer sends the browser back with, after `subject` signs in.

    A claim the test gave the account at the issuer stays in its ID token.
    """
    return issuer.authorize(
        authorization_url,
        subject=subject,
        claims=issuer.subject_claims[subject]
        | _the_claims_of_signing_in(groups, username),
    )


def knows_the_person_signed_in_elsewhere(
    issuer: FakeIssuer,
    refresh_token: str,
    *,
    subject: str,
    groups: list[str],
    username: str | None,
) -> None:
    """Make the issuer renew `refresh_token` for `subject` as a sign-in would."""
    issuer.refresh_tokens[refresh_token] = subject
    issuer.subject_claims[subject] = _the_claims_of_signing_in(groups, username)


def _the_claims_of_signing_in(
    groups: list[str], username: str | None
) -> dict[str, object]:
    return {
        "groups": groups,
        "preferred_username": ABSENT if username is None else username,
    }


def hands_out_the_refresh_token(issuer: FakeIssuer, refresh_token: str | None) -> None:
    """Answer every later code exchange with this refresh token, or with none."""
    issuer.code_answer_members["refresh_token"] = (
        ABSENT if refresh_token is None else refresh_token
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class AccessTokenClaims:
    """What an access token states, as a client other than the realm's own holds it.

    It is issued by `realm` to `authorized_party` and names `audience`
    (`client_id` by default). `agent` is the owner's subject and the name an
    own-account agent's token states about itself.
    """

    subject: str
    groups: list[str]
    authorized_party: str
    realm: str = AN_ISSUER
    client_id: str = A_CLIENT_ID
    audience: str | None = None
    scope: str | None = None
    agent: tuple[str, str] | None = None


def an_access_token(issuer: FakeIssuer, now: datetime, token: AccessTokenClaims) -> str:
    """An access token issued at `now` stating `token`."""
    issued_at = int(now.timestamp())
    claims: dict[str, object] = {
        "iss": token.realm,
        "aud": token.client_id if token.audience is None else token.audience,
        "azp": token.authorized_party,
        "sub": token.subject,
        "iat": issued_at,
        "exp": issued_at + _ACCESS_TOKEN_LIFETIME_SECONDS,
        "groups": token.groups,
    }
    if token.scope is not None:
        claims["scope"] = token.scope
    if token.agent is not None:
        claims["agent_owner"], claims["agent_name"] = token.agent
    return issuer.sign(claims, header={"typ": "at+jwt"})


def a_logout_token(
    issuer: FakeIssuer, now: datetime, subject: str, *, seconds_ago: int = 0
) -> str:
    """A Logout Token for `subject` issued `seconds_ago` before `now`."""
    return issuer.logout_token(
        subject, claims={"iat": int(now.timestamp()) - seconds_ago}
    )


def grant_types(issuer: FakeIssuer) -> list[str]:
    """The grant type of every request the token endpoint has answered, in order."""
    return [request.form["grant_type"] for request in issuer.requests]


def workload_scopes(issuer: FakeIssuer) -> list[str]:
    """The scope of every workload grant the token endpoint has answered."""
    return [
        request.form["scope"]
        for request in issuer.requests
        if request.form["grant_type"] == CLIENT_CREDENTIALS
    ]


def on_an_event_loop() -> bool:
    """Whether the caller runs on an asyncio event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@dataclass(frozen=True)
class SessionsAround(SessionRecordStore):
    """The real session store; a subclass overrides the one call a test breaks."""

    real: SessionRecordStore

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
        return self.real.create(
            user_id,
            session_id=session_id,
            now=now,
            expires_at=expires_at,
            refresh_token=refresh_token,
            id_token=id_token,
            account_language=account_language,
            account_theme=account_theme,
        )

    @override
    def load(self, session_id: str) -> SessionRecord | None:
        return self.real.load(session_id)

    @override
    def touch(self, session_id: str, *, expires_at: datetime) -> bool:
        return self.real.touch(session_id, expires_at=expires_at)

    @override
    def replace_refresh_token(
        self, session_id: str, *, refresh_token: SecretStr
    ) -> bool:
        return self.real.replace_refresh_token(session_id, refresh_token=refresh_token)

    @override
    def replace_account_theme(
        self, session_id: str, *, account_theme: AccountTheme | None
    ) -> bool:
        return self.real.replace_account_theme(session_id, account_theme=account_theme)

    @override
    def delete(self, session_id: str) -> None:
        self.real.delete(session_id)

    @override
    def delete_for_user(self, user_id: str) -> int:
        return self.real.delete_for_user(user_id)

    @override
    def summaries_for_user(self, user_id: str) -> tuple[SessionSummary, ...]:
        return self.real.summaries_for_user(user_id)

    @override
    def prune_overflow(self, user_id: str, keep_newest: int) -> None:
        self.real.prune_overflow(user_id, keep_newest)


def cookie_names(answer: BrowserAnswer) -> list[str]:
    return [cookie.split("=", 1)[0] for cookie in answer.headers.get_list("set-cookie")]


@dataclass
class ContentionSignalingLock:
    """A real re-entrant lock that says each time a taker found it held.

    `contended` is set at the first such taker, `held_up` gains one permit for
    every taker, so a test waits for as many takers as it started.
    """

    contended: threading.Event = field(default_factory=threading.Event)
    held_up: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(0))
    _real: threading.RLock = field(default_factory=threading.RLock)

    def __enter__(self) -> bool:
        """Take the lock, announcing first when it was already held."""
        return self.acquire()

    def __exit__(self, *_exception: object) -> None:
        """Let go of the lock."""
        self._real.release()

    def acquire(self, *, blocking: bool = True) -> bool:
        """Take the lock; a taker that finds it held announces itself, then waits."""
        if self._real.acquire(blocking=False):
            return True
        if not blocking:
            return False
        self.contended.set()
        self.held_up.release()
        return self._real.acquire()

    def release(self) -> None:
        """Let go of the lock."""
        self._real.release()


@dataclass
class TransactionDouble:
    """The real transaction, watched: when it is entered and left, what it hands out.

    `around` is what `a_scene` takes, so the test keeps the double it reads.
    """

    real: SignInTransaction = field(default_factory=NoSignInTransaction)
    log: list[tuple[str, object]] = field(default_factory=list[tuple[str, object]])
    inside: Callable[[], None] = lambda: None
    through: Callable[[SignInStores], SignInStores] = lambda stores: stores
    sessions_seen: Callable[[], int] = lambda: 0

    def around(self, real: SignInTransaction) -> TransactionDouble:
        self.real = real
        return self

    @contextmanager
    def __call__(self) -> Generator[SignInStores]:
        self.log.append(("entered", on_an_event_loop()))
        with self.real() as stores:
            self.inside()
            yield self.through(stores)
        self.log.append(("left", self.sessions_seen()))
