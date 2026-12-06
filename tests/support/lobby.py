"""The lobby a route test drives: the real routes over fakes at every port.

Every route test arranges the same instance, so the wiring the host does
stands here once, with the doubles and the accounts a test hands in.
"""

import atexit
import tempfile
from collections.abc import Generator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Final, Self

import pytest
from agents.config import AgentConfig, ChatGateway
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from httpx2 import Request as BrowserRequest
from httpx2 import Response as BrowserResponse
from pydantic import SecretStr
from speech_client import wire
from starlette.types import ASGIApp
from webauth.admission import AdmissionConfig, GroupPath
from webauth.config import WebAuthConfig
from webauth.cookies import issue_session_cookies
from webauth.jwt_verification import KeySetFetch
from webauth.oidc import (
    OidcClientConfig,
    OidcRelyingParty,
    TokenEndpointAnswer,
    TokenEndpointError,
    TokenRequest,
    TokenRequestPost,
)
from webauth.ports import (
    AccountKind,
    SessionRecordStore,
    SignInStores,
    SignInTransaction,
    UserRecord,
)
from webauth.web_auth import IssuerCalls, WebAuth

from presentator.adapters.audit import LoggingAuditSink
from presentator.adapters.builds import PackageJsonThemes
from presentator.adapters.secrets import talk_session_secret
from presentator.agent.mcp import MCP_ENDPOINT_PATH
from presentator.agent.settings import AgentSettings
from presentator.api.auth import (
    PeopleAccess,
    SignInParts,
    content_security_policy,
    lobby_web_auth,
)
from presentator.api.lobby_shell import LobbyShell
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
from presentator.contracts.words import Language
from presentator.host.config import RealmSettings, Settings, WhereBuildsRun
from presentator.host.environment import REALM_PREFIX, variable_of
from presentator.host.oidc import admission_of, oidc_client_config, web_auth_config_for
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
    FakeConnectionChecker,
    FakeDeckFolders,
    FakeDeckStore,
    FakeDeployKeyDrafts,
    FakeInstanceSettingsStore,
    FakePeople,
    FakePersonDirectory,
    FakePersonPreferencesStore,
    FakeSessionRecordStore,
    FakeSourceRunStore,
    FakeSourceStore,
    FakeUserStore,
    FakeWebhookSecrets,
    FrozenClock,
)
from tests.presentator.application.support.refresh_ownership_fake import (
    FakeRefreshOwnership,
)
from tests.support.deck_owners import DeckOwners, DeckPorts, deck_owners_over
from tests.support.postgres import NO_DATABASE_HERE
from tests.support.redis import NOTHING_LISTENS_HERE, in_process_rate_limits


def _write_throwaway_file(content: str) -> Path:
    """Write a file only a test reads, removed at exit."""
    with tempfile.NamedTemporaryFile(
        "w", prefix="presentator-test-", encoding="utf-8", delete=False
    ) as written:
        written.write(content)
    atexit.register(Path(written.name).unlink, missing_ok=True)
    return Path(written.name)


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
# one asset under `_app/`.
LOBBY_BUILD: Final = _FIXTURES / "lobby_build"
A_LOBBY_ASSET: Final = "/_app/immutable/entry/start.js"
LOBBY_SHELL: Final = LobbyShell.read(LOBBY_BUILD)
_KEY_FILE: Final = _write_throwaway_file("k3Tq9xVb2LmZ7wRc5NdH8sYa4PfJ6uEg\n")
A_GATEWAY_KEY: Final = "gateway-key-MARKER"
A_GATEWAY_KEY_FILE: Final = _write_throwaway_file(f"{A_GATEWAY_KEY}\n")
_BUILT_DECK_COMMIT: Final = "a3f19c2b8d4e5f60718293a4b5c6d7e8f9012345"
# What this lobby signs a Check connection fingerprint with; no test reads
# this value, only the fingerprint a real Check response carries.
_FINGERPRINT_KEY: Final = b"what only this test's lobby signs a fingerprint with"
USERNAME: Final = "felix"
NEIGHBOUR: Final = "anna"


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
A_GATEWAY_ORIGIN: Final = "http://gateway.test:4000"
A_SPEECH_SERVICE: Final = "http://speech.test:8080"
A_SPEECH_SCOPE: Final = "speech-scope-of-this-test"
AN_API_GROUP: Final = "/services/agent-service/api"
AN_ISSUER: Final = "https://auth.example.test/realms/test"
A_CLIENT_ID: Final = "presentator-test"
A_CLIENT_CREDENTIAL: Final = "the-secret-only-this-test-has"
# The login and admin groups are the live realm's, which the tokens of the tests
# carry; the MCP scope, the two MCP groups and the MCP client differ from the
# live ones, so a name still fixed in the code fails a test.
A_REALM: Final = RealmSettings(
    client_id=A_CLIENT_ID,
    login_group=GroupPath("/apps/presentator"),
    admin_group=GroupPath("/apps/presentator/admin"),
    mcp_group=GroupPath("/apps/presentator/mcp-test"),
    mcp_scope="mcp-presentator-test",
    agent_group=GroupPath("/agents-test"),
    mcp_client_id="agents-test",
    ai_group=GroupPath(AN_API_GROUP),
    speech_scope=A_SPEECH_SCOPE,
)


def hand_over_session_cookies(
    client: TestClient,
    session_id: str,
    config: WebAuthConfig,
) -> None:
    """Put the cookies the library issues for this session into the browser."""
    issued = Response()
    issue_session_cookies(issued, session_id, config)
    client.cookies.extract_cookies(
        BrowserResponse(
            HTTPStatus.OK,
            headers=issued.raw_headers,
            request=BrowserRequest("GET", client.base_url),
        ),
    )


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
        session_id = self.people.open_session_for(
            person, account_language=account_language
        )
        hand_over_session_cookies(self.client, session_id, self.config)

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
    """The talk host's library configuration, signing under its own derived key."""
    host_config = web_auth_config_for(
        SecretStr(talk_session_secret(a_settings().secret_key.get_secret_value())),
        origin=A_TALK_ADDRESS,
        rate_limits=in_process_rate_limits(),
    )
    return replace(host_config, wall_clock=lambda: clock.now().timestamp())


def configure_oidc(monkeypatch: pytest.MonkeyPatch, directory: Path) -> Path:
    """Name the issuer, the client, a secret file of a test's own and the talk host.

    The talk host signs in through the same client, so a run that names the
    sign-in names its origin too.
    """
    secret_file = directory / "oidc-client-secret"
    secret_file.write_text(f"{A_CLIENT_CREDENTIAL}\n", encoding="utf-8")
    monkeypatch.setenv("PRESENTATOR_TALK_ORIGIN", A_TALK_ADDRESS)
    monkeypatch.setenv("PRESENTATOR_OIDC_ISSUER", AN_ISSUER)
    for field_name in RealmSettings.model_fields:
        value = str(getattr(A_REALM, field_name))
        monkeypatch.setenv(variable_of(field_name, prefix=REALM_PREFIX), value)
    monkeypatch.setenv("PRESENTATOR_OIDC_CLIENT_SECRET_FILE", str(secret_file))
    return secret_file


def configure_secret_key(
    monkeypatch: pytest.MonkeyPatch, directory: Path, key: str
) -> Path:
    """Name a key file of a test's own, holding `key` and the newline an editor adds."""
    key_file = directory / "secret-key"
    key_file.write_text(f"{key}\n", encoding="utf-8")
    monkeypatch.setenv("PRESENTATOR_SECRET_KEY_FILE", str(key_file))
    return key_file


def _no_token_endpoint(request: TokenRequest) -> TokenEndpointAnswer:
    message = f"no issuer answers a test: {request.url}"
    raise TokenEndpointError(message)


def _no_key_set(url: str) -> bytes:
    raise AssertionError(url)


def an_agent_settings() -> AgentSettings:
    """The `agent` section of an instance whose gateway key is a throwaway file."""
    return AgentSettings(
        gateway=ChatGateway(origin=A_GATEWAY_ORIGIN, key_file=A_GATEWAY_KEY_FILE)
    )


def an_agent_config() -> AgentConfig:
    """What the backend is built from: the gateway and the realm's AI group."""
    return an_agent_settings().configured(A_REALM.ai_group)


def a_settings() -> Settings:
    """The settings of an instance at the test origin, signing in at a fake issuer."""
    return Settings(
        secret_key_file=_KEY_FILE,
        database_url=NO_DATABASE_HERE,
        database_password_file=Path("/run/database-password"),
        redis_url=SecretStr(NOTHING_LISTENS_HERE),
        s3_bucket="presentator",
        public_origin=A_BROWSERS_ADDRESS,
        talk_origin=A_TALK_ADDRESS,
        agent=an_agent_settings(),
        oidc_issuer=AN_ISSUER,
        realm=A_REALM,
        oidc_client_secret_file=Path("/run/oidc-client-secret"),
        speech_service=A_SPEECH_SERVICE,
        lobby_build=LOBBY_BUILD,
        build_runner=WhereBuildsRun.HOST,
    )


def the_speech_voices() -> Mapping[Language, wire.VoiceId]:
    """The voices an instance speaks in when no setting names them."""
    return a_settings().speech_voices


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
    settings = a_settings().model_copy(
        update={
            "oidc_issuer": issuer,
            "realm": A_REALM.model_copy(update={"speech_scope": speech_scope}),
        }
    )
    return oidc_client_config(settings, SecretStr(A_CLIENT_CREDENTIAL), origin=origin)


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
            accounts=NobodySignsIn(), sessions=self.sessions, audit=LoggingAuditSink()
        )


def _admission_of(client: OidcClientConfig) -> AdmissionConfig:
    """Admission bound to the realm the client signs in at."""
    return admission_of(a_settings().model_copy(update={"oidc_issuer": client.issuer}))


def a_lobby_auth(
    clock: FrozenClock, signing_in: SigningIn, *, preferences: Preferences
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
        preferences=preferences,
        shell=signing_in.shell,
        own_body_readers=frozenset({MCP_ENDPOINT_PATH}),
    )


def a_talk_auth(
    clock: FrozenClock,
    *,
    sessions: SessionRecordStore,
    transaction: SignInTransaction | None = None,
    issuer_calls: IssuerCalls | None = None,
    client: OidcClientConfig | None = None,
) -> WebAuth:
    """The host's talk host auth, signing under its own derived key."""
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
    themes: tuple[str, ...] | None = DEFAULT_THEME_SET
    # Set only by a test proving the real reader end to end; every other test
    # names `themes` and gets the fake above instead.
    toolchain_project: Path | None = None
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


def a_crowd(users: FakeUserStore | None = None) -> FakePeople:
    """Nobody signed in yet, on a clock only the test moves."""
    accounts = FakeUserStore() if users is None else users
    return FakePeople(
        users=accounts,
        sessions=FakeSessionRecordStore(users=accounts),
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
    texts: DeckTexts | None = None
    shell: LobbyShell = LOBBY_SHELL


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


def _toolchain_themes_of(given: GivenDecks) -> PackageJsonThemes | FakeToolchainThemes:
    if given.toolchain_project is not None:
        return PackageJsonThemes(project=given.toolchain_project)
    return FakeToolchainThemes(names_to_return=given.themes)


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
            builder=(
                FakeBuildRunner(served={THE_EXAMPLE_RUN: THE_EXAMPLE_ARTEFACTS})
                if given.builder is None
                else given.builder
            ),
            source_runs=_run_store_of(given),
            checker=FakeConnectionChecker(answer=given.checked),
            toolchain_themes=_toolchain_themes_of(given),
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
