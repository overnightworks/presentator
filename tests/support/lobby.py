"""The lobby a route test drives: the real routes over fakes at every port.

Every route test arranges the same instance, so the wiring the host does
stands here once, with the doubles and the accounts a test hands in.
"""

import re
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Self

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.types import ASGIApp
from webauth.admission import AdmissionConfig, GroupPath
from webauth.config import WebAuthConfig
from webauth.jwt_verification import KeySetFetch
from webauth.middleware.bearer_gate import ProtectedResource
from webauth.oidc import (
    OidcClientConfig,
    OidcRelyingParty,
    TokenEndpointAnswer,
    TokenEndpointError,
    TokenRequest,
    TokenRequestPost,
)
from webauth.page_shell import PageShell
from webauth.policies import AuthorizedParties
from webauth.ports import (
    AccountKind,
    SessionRecordStore,
    SignInStores,
    SignInTransaction,
    UserRecord,
)
from webauth.testing import SignedInSession, signed_in_session
from webauth.web_auth import IssuerCalls, WebAuth

from presentator.api.auth import (
    AgentFront,
    PeopleAccess,
    RegisteredClient,
    SignInParts,
    content_security_policy,
    lobby_page_shell,
    lobby_web_auth,
    sign_in_client,
    web_auth_config_for,
)
from presentator.api.person_holdings import PresentatorHoldings
from presentator.api.talk import talk_web_auth
from presentator.application.people import People
from presentator.application.preferences import Preferences
from presentator.contracts.decks import (
    Artefacts,
    Build,
    BuildRun,
    ConnectionCheckResult,
    Deck,
    DeckFolder,
    Source,
    SourceRun,
    SourceRunFailure,
)
from presentator.contracts.models import Role, User
from presentator.ports.copresenter import DeckTexts
from presentator.ports.decks import BuildRunner
from presentator.ports.preferences import PersonPreferencesStore
from tests.presentator.application.support.build_runner_fake import (
    DEFAULT_THEME_SET,
    FakeBuildRunner,
    FakeToolchainThemes,
)
from tests.presentator.application.support.fakes import (
    A_REACHABLE_CHECK,
    CountedSessions,
    FakeAccounts,
    FakeConnectionChecker,
    FakeDeckFolders,
    FakeDeckStore,
    FakeDeployKeyDrafts,
    FakeInstanceSettingsStore,
    FakePeople,
    FakePersonDirectory,
    FakePersonPreferencesStore,
    FakeSourceRunStore,
    FakeSourceStore,
    FakeUserStore,
    FakeWebhookSecrets,
    FrozenClock,
    RecordingAudit,
)
from tests.presentator.application.support.refresh_ownership_fake import (
    FakeRefreshOwnership,
)
from tests.support.deck_owners import DeckOwners, DeckPorts, deck_owners_over
from tests.support.deck_text_support import FakeDeckTexts
from tests.support.redis import in_process_rate_limits

NOW: Final = datetime(2026, 1, 15, 9, tzinfo=UTC)
_FIXTURES: Final = Path(__file__).parents[1] / "presentator" / "api" / "fixtures"
# The files of a built `docs/examples/hello-deck` that the tests read.
BUILT_TALK: Final = _FIXTURES / "built_talk"
AN_ASSET: Final = "assets/index-mRcVgIkQ.js"
EXPORTED_PDF: Final = _FIXTURES / "exported_deck.pdf"
# The run every built deck of a lobby names unless a test lays down its own.
THE_EXAMPLE_RUN: Final = BuildRun("the-example-talk")
THE_EXAMPLE_ARTEFACTS: Final = Artefacts(directory=BUILT_TALK, pdf=EXPORTED_PDF)
# A lobby build in the shape `pnpm build` leaves: one shell, one bootstrap,
# one asset under `_app/` that holds the route announcer's template.
LOBBY_BUILD: Final = _FIXTURES / "lobby_build"
A_LOBBY_ASSET: Final = "/_app/immutable/entry/start.js"
_BUILT_DECK_COMMIT: Final = "a3f19c2b8d4e5f60718293a4b5c6d7e8f9012345"
# What this lobby signs a Check connection fingerprint with; no test reads
# this value, only the fingerprint a real Check response carries.
_FINGERPRINT_KEY: Final = b"what only this test's lobby signs a fingerprint with"
USERNAME: Final = "felix"
NEIGHBOUR: Final = "anna"


def theme_on_the_page(page: str) -> str | None:
    """The `data-theme` of a served page's `<html>`, or None when it names none."""
    named = re.search(r'<html\b[^>]*?\sdata-theme="([^"]*)"', page)
    return None if named is None else named.group(1)


def account_id_of(username: str) -> str:
    """The id `Browser.sign_in` gives the account this username signs in as."""
    return f"id-of-{username}"


ADMIN: Final = account_id_of(USERNAME)
SOURCE_ID: Final = "the-source-the-instance-carries"
# A real browser always sends both: navigation prefers text/html, and a
# same-site request carries Sec-Fetch-Site since Chrome 76 and Firefox 90. A
# test proving what an absent or a foreign claim does overrides these
# explicitly (issue #105).
A_BROWSERS_HEADERS: Final = {"accept": "text/html", "sec-fetch-site": "same-origin"}
INSTANCE_KEY: Final = "an instance key of at least thirty-two bytes"
# The lobby's cookies carry `Secure`, and a browser sends a `Secure` cookie back
# only over https, so every browser a test drives reaches the lobby over https.
A_BROWSERS_ADDRESS: Final = "https://testserver"
# Starlette's test client opens a socket at its own `ws://` address unless it
# is given a whole one, so a socket test names this one.
A_BROWSERS_SOCKET_ADDRESS: Final = "wss://testserver"
# The talk host is a second hostname of the same instance.
A_TALK_ADDRESS: Final = "https://talk.testserver"
A_TALK_SOCKET_ADDRESS: Final = "wss://talk.testserver"
A_SPEECH_SCOPE: Final = "speech-scope-of-this-test"
AN_API_GROUP: Final = "/services/agent-service/api"
# The login and admin groups are the live realm's, which the tokens of the tests carry.
A_LOGIN_GROUP: Final = GroupPath("/apps/presentator")
A_ADMIN_GROUP: Final = GroupPath("/apps/presentator/admin")
# A front that installs no route and marks none, for a lobby no agent reaches; a
# test whose subject is the real front drives it through `an_agent_front`.
A_PLAIN_AGENT_FRONT: Final = AgentFront(
    install_resource=lambda _lobby: ProtectedResource(
        url=f"{A_BROWSERS_ADDRESS}/no-agent-endpoint-test",
        scope="a-scope-no-agent-asks-for",
        required_group=GroupPath("/no-agents-test"),
        agent_group=GroupPath("/no-agent-accounts-test"),
        authorized_parties=AuthorizedParties(frozenset({"no-agents-client"})),
    ),
    own_body_readers=frozenset(),
)
AN_ISSUER: Final = "https://auth.example.test/realms/test"
A_CLIENT_ID: Final = "presentator-test"
A_CLIENT_CREDENTIAL: Final = "the-secret-only-this-test-has"


@dataclass(frozen=True, slots=True)
class Lobby:
    """A running lobby, the clock its session hangs on, and the people it knows."""

    app: FastAPI
    served: ASGIApp
    client: TestClient
    clock: FrozenClock
    people: FakePeople
    config: WebAuthConfig

    def sign_in(
        self,
        *,
        username: str = USERNAME,
        role: Role | None = None,
        account_language: str | None = None,
    ) -> None:
        """Seed the person and a live session, and give the client its cookies.

        `USERNAME` is the instance's admin; anyone else is an ordinary user
        unless the test names the role. The session holds the account language
        the issuer gave at sign-in, or none.
        """
        person = User(
            id=account_id_of(username),
            username=username,
            role=role or (Role.ADMIN if username == USERNAME else Role.USER),
        )
        self.people.users.add(person)
        session = a_signed_in_session(
            self.people.sessions,
            self.config,
            person.id,
            account_language=account_language,
        )
        hand_cookies_to(self.client, session.cookies)

    def another_browser(self) -> Self:
        """A second browser with its own cookie jar over the same instance."""
        return replace(
            self,
            client=TestClient(
                self.served,
                base_url=str(self.client.base_url),
                follow_redirects=False,
                headers=dict(self.client.headers),
            ),
        )

    def own_origin(self) -> str:
        return str(self.client.base_url).rstrip("/")


# What the talk host of this lobby signs its cookies with, not the lobby's key.
A_TALK_KEY: Final = SecretStr("u" * 32)


def a_web_auth(clock: FrozenClock) -> WebAuthConfig:
    """The host's library configuration, as the test origin reaches it.

    The library reads its now from the test's clock, the one the session
    fake is seeded from.
    """
    host_config = web_auth_config_for(
        SecretStr("t" * 32),
        origin=A_BROWSERS_ADDRESS,
        rate_limits=in_process_rate_limits(),
    )
    return replace(host_config, wall_clock=lambda: clock.now().timestamp())


def a_talk_web_auth(clock: FrozenClock) -> WebAuthConfig:
    """The talk host's library configuration, signing under a key of its own."""
    host_config = web_auth_config_for(
        A_TALK_KEY,
        origin=A_TALK_ADDRESS,
        rate_limits=in_process_rate_limits(),
    )
    return replace(host_config, wall_clock=lambda: clock.now().timestamp())


def _no_token_endpoint(request: TokenRequest) -> TokenEndpointAnswer:
    message = f"no issuer answers a test: {request.url}"
    raise TokenEndpointError(message)


def _no_key_set(url: str) -> bytes:
    raise AssertionError(url)


def a_content_security_policy() -> str:
    """The policy every answer of an instance carries but the logout page."""
    return content_security_policy(LOBBY_SHELL)


def a_client(
    *,
    origin: str = A_BROWSERS_ADDRESS,
    issuer: str = AN_ISSUER,
    speech_scope: str = A_SPEECH_SCOPE,
) -> OidcClientConfig:
    """The issuer's client of the instance, returning to `origin`."""
    return sign_in_client(
        RegisteredClient(
            issuer=issuer,
            client_id=A_CLIENT_ID,
            client_secret=SecretStr(A_CLIENT_CREDENTIAL),
            speech_scope=speech_scope,
        ),
        origin=origin,
        lobby_origin=A_BROWSERS_ADDRESS,
    )


def an_issuer_calls(
    *,
    post_token_request: TokenRequestPost = _no_token_endpoint,
    fetch_key_set: KeySetFetch = _no_key_set,
) -> IssuerCalls:
    """The issuer's transports, which reach nobody unless a test gives some."""
    return IssuerCalls(
        post_token_request=post_token_request,
        fetch_key_set=fetch_key_set,
        monotonic_clock=lambda: 0.0,
    )


def a_relying_party(
    clock: FrozenClock,
    *,
    post_token_request: TokenRequestPost = _no_token_endpoint,
    fetch_key_set: KeySetFetch = _no_key_set,
    origin: str = A_BROWSERS_ADDRESS,
    issuer: str = AN_ISSUER,
) -> OidcRelyingParty:
    """A relying party on its own, for a test that proves what only it decides."""
    calls = an_issuer_calls(
        post_token_request=post_token_request, fetch_key_set=fetch_key_set
    )
    return OidcRelyingParty(
        a_client(origin=origin, issuer=issuer),
        post_token_request=calls.post_token_request,
        fetch_key_set=calls.fetch_key_set,
        wall_clock=lambda: clock.now().timestamp(),
        monotonic_clock=calls.monotonic_clock,
    )


class NobodySignsIn:
    """The accounts of a lobby no test signs in to: any use is the test's mistake."""

    def get(self, user_id: str) -> UserRecord | None:
        raise AssertionError(user_id)

    def create_for_subject(
        self, subject: str, username: str, role: str, kind: AccountKind
    ) -> UserRecord:
        raise AssertionError((subject, username, role, kind))

    def set_role(self, user_id: str, role: str) -> UserRecord:
        raise AssertionError((user_id, role))

    def set_kind(self, user_id: str, kind: AccountKind) -> UserRecord:
        raise AssertionError((user_id, kind))


class NoSignInTransaction:
    """The transaction of a lobby whose test enters none: entering it is a mistake."""

    def __call__(self) -> AbstractContextManager[SignInStores]:
        message = "a sign-in transaction was entered"
        raise AssertionError(message)


@dataclass(frozen=True, slots=True)
class SessionsOnly:
    """A transaction over the sessions a test arranged, for a lobby nobody signs in to.

    A logout reads and deletes the session it names, and nothing else.
    """

    sessions: SessionRecordStore

    @contextmanager
    def __call__(self) -> Generator[SignInStores]:
        yield SignInStores(
            accounts=NobodySignsIn(), sessions=self.sessions, audit=RecordingAudit()
        )


def hand_cookies_to(client: TestClient, cookies: Mapping[str, str]) -> None:
    """Put a session's cookies into the browser, replacing any of the same name."""
    for name, value in cookies.items():
        client.cookies.delete(name)
        client.cookies.set(name, value)


def a_signed_in_session(
    sessions: SessionRecordStore,
    config: WebAuthConfig,
    account_id: str,
    *,
    account_language: str | None = None,
) -> SignedInSession:
    """A live session of an account the store knows, as sign-in opens one."""
    return signed_in_session(
        SessionsOnly(sessions),
        config,
        account_id,
        id_token=SecretStr("an-id-token"),
        account_language=account_language,
    )


def _admission_of(client: OidcClientConfig) -> AdmissionConfig:
    """Admission bound to the realm the client signs in at."""
    return AdmissionConfig(
        bound_issuer=client.issuer,
        login_group=A_LOGIN_GROUP,
        admin_group=A_ADMIN_GROUP,
    )


def a_lobby_auth(
    clock: FrozenClock, signing_in: SigningIn, *, shell: PageShell
) -> WebAuth:
    """The host's lobby auth, each part replaceable by the test that proves it.

    A handle installs on one app, so each lobby app gets its own.
    """
    client = a_client() if signing_in.client is None else signing_in.client
    config = a_web_auth(clock) if signing_in.config is None else signing_in.config
    return lobby_web_auth(
        SignInParts(
            config=config,
            client=client,
            admission=_admission_of(client),
            sign_in=signing_in.transaction,
            sessions=signing_in.sessions,
            issuer_calls=an_issuer_calls()
            if signing_in.issuer_calls is None
            else signing_in.issuer_calls,
        ),
        shell=shell,
        own_body_readers=signing_in.agent.own_body_readers,
    )


def a_talk_auth(
    clock: FrozenClock,
    *,
    sessions: SessionRecordStore,
    transaction: SignInTransaction | None = None,
    issuer_calls: IssuerCalls | None = None,
    client: OidcClientConfig | None = None,
) -> WebAuth:
    """The host's talk host auth, signing under a key of its own."""
    the_client = a_client(origin=A_TALK_ADDRESS) if client is None else client
    return talk_web_auth(
        SignInParts(
            config=a_talk_web_auth(clock),
            client=the_client,
            admission=_admission_of(the_client),
            sign_in=NoSignInTransaction() if transaction is None else transaction,
            sessions=sessions,
            issuer_calls=an_issuer_calls() if issuer_calls is None else issuer_calls,
        ),
        lobby_origin=A_BROWSERS_ADDRESS,
    )


def a_configured_source(url: str) -> Source:
    """The one source an installation carries, owned by its admin."""
    return Source(
        id=SOURCE_ID,
        name="decks",
        url=url,
        ref="main",
        owner_id=ADMIN,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class GivenDecks:
    """What the deck side of an instance carries before a test drives it."""

    folders: tuple[DeckFolder, ...] | None = None
    source: Source | None = None
    sources: tuple[Source, ...] = ()
    store: FakeDeckStore | None = None
    source_store: FakeSourceStore | None = None
    runs: tuple[SourceRun, ...] = ()
    carried: dict[str, tuple[DeckFolder, ...] | None] | None = None
    failures: dict[str, SourceRunFailure] | None = None
    # A source whose mirror this instance refuses to let go of, the way a
    # real one left on a filesystem that refuses the delete would.
    stuck_mirror: bool = False
    hook_hashes: dict[str, bytes] = field(default_factory=dict[str, bytes])
    checked: ConnectionCheckResult = A_REACHABLE_CHECK
    # What the deck text routes read; none of the decks has slides unless named.
    texts: DeckTexts | None = None
    themes: tuple[str, ...] | None = DEFAULT_THEME_SET
    key_drafts: FakeDeployKeyDrafts = field(default_factory=FakeDeployKeyDrafts)
    members: FakePersonDirectory = field(default_factory=FakePersonDirectory)
    # Set only by a test proving what the real adapter lets a request read.
    builder: BuildRunner | None = None


NO_DECKS: Final = GivenDecks()


def an_admin_people(people: People, *, clients: frozenset[str]) -> PeopleAccess:
    """The people routes over `people`, called by the token `clients`."""
    return PeopleAccess(
        holdings=PresentatorHoldings(people=people), admitted_clients=clients
    )


def a_crowd(
    users: FakeUserStore | None = None,
    *,
    sessions: Callable[[FakeAccounts], CountedSessions] = CountedSessions,
) -> FakePeople:
    """Nobody signed in yet, on a clock only the test moves."""
    accounts = FakeUserStore() if users is None else users
    return FakePeople(
        users=accounts,
        sessions=sessions(accounts.accounts),
        clock=FrozenClock(instant=NOW),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class SigningIn:
    """The stores and wiring of a lobby a test signs in to through a fake issuer."""

    sessions: SessionRecordStore
    transaction: SignInTransaction
    issuer_calls: IssuerCalls | None = None
    client: OidcClientConfig | None = None
    config: WebAuthConfig | None = None
    decks: DeckOwners | None = None
    lobby_build: Path = LOBBY_BUILD
    agent: AgentFront = A_PLAIN_AGENT_FRONT


def _carried_by(given: GivenDecks) -> dict[str, tuple[DeckFolder, ...] | None]:
    if given.carried is not None:
        return given.carried
    if given.source is not None:
        return {given.source.id: given.folders}
    return {}


def _run_store_of(given: GivenDecks) -> FakeSourceRunStore:
    run_store = FakeSourceRunStore()
    for run in given.runs:
        run_store.record(run)
    return run_store


def _folders_of(given: GivenDecks) -> FakeDeckFolders:
    return FakeDeckFolders(
        carried=_carried_by(given),
        failures={} if given.failures is None else given.failures,
        stuck=(
            frozenset({given.source.id})
            if given.stuck_mirror and given.source is not None
            else frozenset()
        ),
    )


def a_decks(given: GivenDecks, clock: FrozenClock) -> DeckOwners:
    """The deck use cases over fakes at every port, as a test arranged them."""
    stored = (
        list(given.sources)
        if given.sources
        else ([] if given.source is None else [given.source])
    )
    key_drafts = FakeDeployKeyDrafts(
        # Copied rather than shared: `NO_DECKS` is one module-level constant,
        # so every test starting from it must get its own mutable drafts.
        drafts=dict(given.key_drafts.drafts),
        minted=given.key_drafts.minted,
    )
    decks = deck_owners_over(
        DeckPorts(
            sources=given.source_store
            or FakeSourceStore(
                sources=stored,
                hashes=dict(given.hook_hashes),
                key_drafts=key_drafts,
            ),
            key_drafts=key_drafts,
            members=given.members,
            folders=_folders_of(given),
            store=FakeDeckStore() if given.store is None else given.store,
            texts=FakeDeckTexts(text=None) if given.texts is None else given.texts,
            builder=(
                FakeBuildRunner(served={THE_EXAMPLE_RUN: THE_EXAMPLE_ARTEFACTS})
                if given.builder is None
                else given.builder
            ),
            source_runs=_run_store_of(given),
            checker=FakeConnectionChecker(answer=given.checked),
            toolchain_themes=FakeToolchainThemes(names_to_return=given.themes),
            ownership=FakeRefreshOwnership(),
            poll_interval=timedelta(0),
            fingerprint_key=_FINGERPRINT_KEY,
            clock=clock,
            webhook_secrets=FakeWebhookSecrets(),
        )
    )
    # The list and the deck page read the store only; a test arranges what a
    # poll or the hook would already have taken in before anyone opened a page.
    # A test that named folders has that refresh take them in and build them; a
    # test that arranged the store itself has already said what each deck is,
    # and a refresh would reconcile and build rows it never asked about.
    if given.folders is not None:
        decks.refresh.refresh()
    return decks


def a_preferences(
    *,
    people: PersonPreferencesStore | None = None,
) -> Preferences:
    """The language and theme rules over in-memory stores, or the given person store."""
    return Preferences(
        instance=FakeInstanceSettingsStore(),
        people=FakePersonPreferencesStore() if people is None else people,
    )


LOBBY_SHELL: Final = lobby_page_shell(LOBBY_BUILD, a_preferences())


def put_a_built_deck(
    store: FakeDeckStore,
    *,
    slug: str,
    owner_id: str,
    title: str = "Hello Co-Presenter",
    changed_at: datetime = NOW,
) -> None:
    """A deck of this owner whose built talk is the example talk's real build."""
    store.put(
        Deck(
            slug=slug,
            title=title,
            changed_at=changed_at,
            owner_id=owner_id,
            source_id=SOURCE_ID,
            commit=_BUILT_DECK_COMMIT,
            build=None,
            attempt=None,
        ),
    )
    store.put_build(
        slug,
        Build(
            run=THE_EXAMPLE_RUN,
            commit=_BUILT_DECK_COMMIT,
            built_at=NOW,
            toolchain=None,
        ),
    )
