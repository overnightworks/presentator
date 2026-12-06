"""The pages that sign a person in and out, and the session gate on everything else.

webauth's `SessionGate` decides every request: a gated address
answers the redirect to the start of the sign-in (or 401 to a JSON caller) while
nobody is signed in, the public and optional addresses below are the
exceptions, a form another site submitted is refused, and no answer may be
replayed from the browser cache (issue #8, lines 11 to 15).
"""

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from http import HTTPMethod, HTTPStatus
from typing import Final
from urllib.parse import urlsplit

from agents.tools import not_an_agent_tool
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from logline import set_route
from pydantic import SecretStr
from starlette.middleware import Middleware
from starlette.responses import RedirectResponse
from starlette.types import Receive, Scope, Send
from webauth.admission import AdmissionConfig
from webauth.config import SessionLifetime, WebAuthConfig
from webauth.middleware.bearer_gate import (
    BearerGate,
    MachinePaths,
    PersonPaths,
    ProtectedResource,
)
from webauth.middleware.session_gate import SessionGate
from webauth.oidc import OidcClientConfig
from webauth.people import PEOPLE_PATH_PREFIX, install_people_routes
from webauth.policies import (
    AuthorizedParties,
    BodySizePolicy,
    BodySizeRule,
    CacheControlRule,
    CspDirective,
    CsrfPolicy,
    PathRules,
    PublicRule,
    RateLimitBudget,
    RateLimitPolicy,
    RateLimitRule,
    SecurityHeadersPolicy,
    default_content_security_policy,
)
from webauth.ports import (
    PersonHoldings,
    RateLimitBackend,
    SessionRecordStore,
    SignInTransaction,
)
from webauth.sign_in_routes import LogoutPageText, RefusalPage, SignInPaths
from webauth.web_auth import (
    IssuerCalls,
    OidcSignIn,
    ServedBehind,
    SignInPages,
    WebAuth,
    WebAuthSettings,
    WebAuthStores,
)

from presentator.api.deck_list_api import deck_list_routes
from presentator.api.deck_text_api import deck_text_routes
from presentator.api.decks import add_deck_pages
from presentator.api.health import (
    HEALTH_IS_PUBLIC,
    HEALTH_PATH,
    Readiness,
    add_health_route,
    always_ready,
)
from presentator.api.hooks import HOOK_CALLS, fetch_hook
from presentator.api.json_bodies import StorableJsonBodies
from presentator.api.lobby_shell import LobbyShell
from presentator.api.preference_api import preference_api_routes
from presentator.api.problems import install_error_answers
from presentator.api.session_api import (
    SESSION_PATH,
    SessionAddresses,
    appearance_of,
    language_of,
    session_routes,
)
from presentator.api.source_api import source_api_routes
from presentator.application.deck_catalog import DeckCatalog
from presentator.application.identity import SESSION_LIFETIME
from presentator.application.own_decks import OwnDecks
from presentator.application.preferences import Preferences
from presentator.application.source_onboarding import SourceOnboarding
from presentator.application.source_refresh import SourceRefresh
from presentator.contracts.decks import DECK_PATH
from presentator.contracts.words import text

_APP_ASSETS: Final = "/_app"
_INSIDE_APP_ASSETS: Final = f"{_APP_ASSETS}/"
_HTML: Final = "text/html"
_PAGE_LOADS: Final = frozenset({HTTPMethod.GET, HTTPMethod.HEAD})
LOGIN_PATH: Final = "/login"
START_SIGN_IN_PATH: Final = "/login/oidc"
_INSIDE_AUTH: Final = "/auth/"
SIGN_IN_CALLBACK_PATH: Final = f"{_INSIDE_AUTH}callback"
BACKCHANNEL_LOGOUT_PATH: Final = f"{_INSIDE_AUTH}backchannel-logout"
LOGOUT_PATH: Final = "/logout"
LOBBY_SIGN_IN: Final = SignInPaths(
    start=START_SIGN_IN_PATH,
    callback=SIGN_IN_CALLBACK_PATH,
    logout=LOGOUT_PATH,
    backchannel_logout=BACKCHANNEL_LOGOUT_PATH,
)
TALK_SIGN_IN: Final = SignInPaths(
    start=START_SIGN_IN_PATH, callback=SIGN_IN_CALLBACK_PATH
)
_SETUP: Final = "/setup"
_PROTOCOL_PATH: Final = "protocol/openid-connect"
_PERSON_SCOPES: Final = ("openid", "profile", "groups")
_CLOCK_LEEWAY_SECONDS: Final = 30


def sign_in_refusal_path(refusal: RefusalPage) -> str:
    """The lobby's address that shows a refused lobby sign-in."""
    return f"{LOGIN_PATH}/{refusal.value}"


def talk_sign_in_refusal_path(refusal: RefusalPage) -> str:
    """The lobby's address that shows a talk sign-in refusal."""
    return f"{LOGIN_PATH}/talk/{refusal.value}"


_PERSON_API: Final = "/api/"

_REFUSAL_PATHS: Final = frozenset(
    path
    for refusal in RefusalPage
    for path in (sign_in_refusal_path(refusal), talk_sign_in_refusal_path(refusal))
)

# The sign-in addresses are public through the sign-in paths the middleware is
# given; only the back-channel logout among them is exempt from the origin
# check. The lobby app's built assets have to render the open pages themselves,
# so they are public too, and so is the address another server posts to: a
# source host's POST under the hook prefix.
# `/setup` is a retired address: it answers 404 to everyone, so a signed-out
# reader is not sent to a login for a page that does not exist.
_SERVER_CALLS: Final = PathRules(prefixes=(HOOK_CALLS,))
_PUBLIC_RULES: Final = (
    PublicRule(
        PathRules(
            exact=frozenset(
                {
                    LOGIN_PATH,
                    _SETUP,
                    *_REFUSAL_PATHS,
                }
            )
        )
    ),
    PublicRule(PathRules(prefixes=(_INSIDE_APP_ASSETS,))),
    HEALTH_IS_PUBLIC,
    PublicRule(_SERVER_CALLS, methods=frozenset({HTTPMethod.POST})),
)
# The lobby app's shell answers a page load on any lobby address no route
# claims, but never on these: a missing asset, API or server route stays the
# framework's 404 instead of becoming the app.
_NEVER_THE_SHELL: Final = PathRules(
    exact=frozenset({START_SIGN_IN_PATH, LOGOUT_PATH, HEALTH_PATH, _SETUP}),
    prefixes=(
        _PERSON_API,
        _INSIDE_APP_ASSETS,
        HOOK_CALLS,
        _INSIDE_AUTH,
    ),
)
PERMISSIONS_POLICY: Final = "camera=(), microphone=(), geolocation=()"
_CSRF_POLICY: Final = CsrfPolicy(exempt=_SERVER_CALLS)
DEFAULT_BODY_BYTES: Final = 32 * 1024
# Every route has this budget, forms and the ask included; the hook keeps a git
# host's push budget, since GitHub documents payloads of up to 25 MB.
HOOK_BODY_BYTES: Final = 25 * 1024 * 1024
LOBBY_BODY_SIZE: Final = BodySizePolicy(
    default_max_bytes=DEFAULT_BODY_BYTES,
    rules=(
        BodySizeRule(
            PathRules(prefixes=(HOOK_CALLS,)),
            max_bytes=HOOK_BODY_BYTES,
            methods=frozenset({HTTPMethod.POST}),
        ),
    ),
)

# The talk host serves a deck's files `no-store`, so one load fetches every file
# of the talk again, a presenter view and an audience window each; its files have
# a budget of their own. The readiness probe is never counted. WebSockets are not
# counted, the co-presenter checks the session on every connection.
TALK_FILES_BUDGET: Final = RateLimitBudget(
    "talk-files", max_requests=3000, window_seconds=60
)
_NOT_COUNTED: Final = PathRules(exact=frozenset({HEALTH_PATH}))
LOBBY_RATE_LIMIT: Final = RateLimitPolicy(exempt=_NOT_COUNTED)
TALK_RATE_LIMIT: Final = RateLimitPolicy(
    # With the slash, so `/deckX` is not a deck file.
    rules=(RateLimitRule(PathRules(prefixes=(f"{DECK_PATH}/",)), TALK_FILES_BUDGET),),
    exempt=_NOT_COUNTED,
)
LOGIN_REDIRECT: Final = LOBBY_SIGN_IN.login_redirect


def content_security_policy(shell: LobbyShell) -> str:
    """The one policy every answer of the lobby carries, except the logout page.

    Nothing in the lobby needs an external host or a frame: every asset ships
    under `/_app`, served from this origin. The one inline script
    is the app's bootstrap, admitted by its hash, and the one inline style
    attribute is SvelteKit's announcer, admitted by the hash the build states
    under 'unsafe-hashes', since hiding it by a build step would patch the
    framework. It goes when SvelteKit writes the announcer without an inline
    style (sveltejs/kit#11747). The logout page brings its own policy, which
    webauth's security headers leave in place.
    """
    return default_content_security_policy(
        [shell.bootstrap_hash],
        added_sources={
            CspDirective.STYLE_SRC: [
                "'unsafe-hashes'",
                f"'{shell.announcer_style_hash}'",
            ]
        },
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class PeopleAccess:
    """What the people routes answer from and the clients whose tokens may call them.

    The bearer gate and the mount take both, so neither stands without the other.
    """

    holdings: PersonHoldings
    admitted_clients: frozenset[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class LobbyPrivate:
    """Private capabilities the authenticated lobby may expose to an admin."""

    # Absent: no token client is named, so the people routes do not exist.
    admin_people: PeopleAccess | None = None


type ResourceInstaller = Callable[[FastAPI], ProtectedResource]


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentFront:
    """What the host hands the lobby for the agent of a signed-in person.

    The installer runs once every route that carries a schema is registered and
    answers the resource the bearer gate admits tokens for. The paths in
    `own_body_readers` are the routes the installer adds that read their request
    bodies themselves.
    """

    install_resource: ResourceInstaller
    own_body_readers: frozenset[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Surfaces:
    """The lobby's HTML answers, each one asking the use cases what is true."""

    preferences: Preferences
    sessions: SessionRecordStore
    shell: LobbyShell

    def lobby_app(
        self, request: Request, *, status: HTTPStatus = HTTPStatus.OK
    ) -> Response:
        """The lobby app's shell, in the reader's language and theme."""
        return HTMLResponse(
            self.shell.filled(appearance_of(request, self.preferences, self.sessions)),
            status_code=status,
        )

    def not_found_page(self, request: Request) -> Response:
        """The app's shell under 404; the router shows the not-found board."""
        return self.lobby_app(request, status=HTTPStatus.NOT_FOUND)

    def refusal_page(self, request: Request) -> Response:
        """The app's shell under 403; the router shows why from the address."""
        return self.lobby_app(request, status=HTTPStatus.FORBIDDEN)


def _loads_the_lobby_app(request: Request) -> bool:
    """A browser's page load on an address the app's router decides."""
    return (
        request.method in _PAGE_LOADS
        and _HTML in request.headers.get("accept", "")
        and not _NEVER_THE_SHELL.matches(request.url.path)
    )


class _AppAssets(StaticFiles):
    """The app's built files, named by their mount so no file path reaches a log."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Name the route, then serve the file."""
        set_route(scope, _APP_ASSETS)
        await super().__call__(scope, receive, send)


def _install_lobby_app(lobby: FastAPI, surfaces: _Surfaces) -> None:
    """Answer a page load no route claims with the app's shell.

    The app's built assets are served under `/_app`. The shell takes the
    router's not-found place rather than a catch-all route, so a route's own
    404 and a wrong method's 405 stay the framework's, and everything that is
    no page load still gets the framework's 404.
    """
    lobby.mount(
        _APP_ASSETS, _AppAssets(directory=surfaces.shell.assets), name="lobby_app"
    )
    not_found = lobby.router.default

    async def lobby_app_or_not_found(
        scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] == "http":
            request = Request(scope, receive)
            if _loads_the_lobby_app(request):
                answer = await run_in_threadpool(surfaces.lobby_app, request)
                await answer(scope, receive, send)
                return
        await not_found(scope, receive, send)

    lobby.router.default = lobby_app_or_not_found


def _logout_page_text(
    request: Request, preferences: Preferences, sessions: SessionRecordStore
) -> LogoutPageText:
    language = appearance_of(request, preferences, sessions).language
    return LogoutPageText(
        language=language, button_label=text(language, "logout.button")
    )


def _sign_in_pages(
    preferences: Preferences, sessions: SessionRecordStore
) -> SignInPages:
    return SignInPages(
        refused=lambda _request, refusal: RedirectResponse(
            sign_in_refusal_path(refusal.page), status_code=HTTPStatus.SEE_OTHER
        ),
        logout_page_text=lambda request: _logout_page_text(
            request, preferences, sessions
        ),
        ui_language=lambda request: language_of(request, sessions),
    )


def web_auth_config_for(
    secret: SecretStr,
    *,
    origin: str,
    rate_limits: RateLimitBackend,
) -> WebAuthConfig:
    """The library configuration one origin of this host runs: a 12 hour cap.

    The cookies carry `Secure`, and the library's `__Host-` names: the origin
    is https, and a browser would not send a `Secure` cookie back over plain
    http. The only host this configuration answers to is the one people reach
    that origin under, and `secret` signs its cookies alone.
    """
    lifetime_seconds = int(SESSION_LIFETIME.total_seconds())
    return WebAuthConfig(
        session_secret=secret,
        rate_limits=rate_limits,
        allowed_hosts_exact=frozenset({str(urlsplit(origin).hostname)}),
        session_lifetime=SessionLifetime(
            idle_seconds=lifetime_seconds,
            absolute_max_age_seconds=lifetime_seconds,
        ),
        cookie_samesite="lax",
        cookie_secure=True,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredClient:
    """The client an issuer registered for this app, as plain values."""

    issuer: str
    client_id: str
    client_secret: SecretStr
    speech_scope: str


def sign_in_client(
    registered: RegisteredClient, *, origin: str, lobby_origin: str
) -> OidcClientConfig:
    """The Keycloak client `registered` names, returning to `origin`.

    The lobby and the talk host sign in through the one client, each as its own
    relying party with its own redirect URI; signing out returns to the lobby.
    webauth's `ValueError` names a field, never its value, and passes through.
    """
    realm = f"{registered.issuer}/{_PROTOCOL_PATH}"
    return OidcClientConfig(
        issuer=registered.issuer,
        authorization_endpoint=f"{realm}/auth",
        token_endpoint=f"{realm}/token",
        jwks_url=f"{realm}/certs",
        end_session_endpoint=f"{realm}/logout",
        client_id=registered.client_id,
        client_secret=registered.client_secret,
        redirect_uri=f"{origin}{SIGN_IN_CALLBACK_PATH}",
        post_logout_redirect_uri=f"{lobby_origin}{LOGIN_PATH}",
        scopes=(*_PERSON_SCOPES, registered.speech_scope),
        leeway_seconds=_CLOCK_LEEWAY_SECONDS,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class SignInParts:
    """What either host's auth is built from: its configuration, client and stores."""

    config: WebAuthConfig
    client: OidcClientConfig
    admission: AdmissionConfig
    sign_in: SignInTransaction
    sessions: SessionRecordStore
    issuer_calls: IssuerCalls | None = None


def lobby_web_auth(
    parts: SignInParts,
    *,
    preferences: Preferences,
    shell: LobbyShell,
    own_body_readers: frozenset[str],
) -> WebAuth:
    """The lobby's auth, built before its routes and installed after the last one.

    The paths in `own_body_readers` read their request bodies themselves.

    Every answer, including the gate's redirect and a refusal, carries the
    security headers. The gate's store calls commit on their own and `touch` is
    one update-only statement, so the gate's admission takes no lock.
    """
    return WebAuth.build(
        WebAuthSettings(
            config=parts.config,
            max_sessions=None,
            security_headers=SecurityHeadersPolicy(
                content_security_policy=content_security_policy(shell),
                permissions_policy=PERMISSIONS_POLICY,
                cache_control_rules=(
                    CacheControlRule(PathRules(prefixes=("/",)), "no-store"),
                ),
            ),
            csrf_origin=_CSRF_POLICY,
            body_size=LOBBY_BODY_SIZE,
            rate_limit=LOBBY_RATE_LIMIT,
        ),
        stores=WebAuthStores(
            sign_in=parts.sign_in, sessions=lambda: nullcontext(parts.sessions)
        ),
        oidc=OidcSignIn(
            client=parts.client,
            sign_in_paths=LOBBY_SIGN_IN,
            keeps_id_token=True,
            groups=parts.admission,
            pages=_sign_in_pages(preferences, parts.sessions),
            issuer_calls=parts.issuer_calls,
        ),
        front=ServedBehind.SHARED_FRONT,
        gate=SessionGate(
            login_redirect=LOGIN_REDIRECT,
            public=_PUBLIC_RULES,
            optional=PathRules(exact=frozenset({SESSION_PATH})),
        ),
        # Added inside the gates, so a body is read once the person is known.
        inside=(Middleware(StorableJsonBodies, own_readers=own_body_readers),),
    )


def _add_refusal_pages(lobby: FastAPI, surfaces: _Surfaces) -> None:
    """The 403 shell at every refusal address."""
    for path in _REFUSAL_PATHS:
        lobby.add_api_route(
            path,
            surfaces.refusal_page,
            methods=["GET"],
            openapi_extra=not_an_agent_tool(reason="An HTML page."),
        )


def _bearer_gate(admin: PeopleAccess | None, resource: ProtectedResource) -> BearerGate:
    """The gate: the resource's token always, the people's only with token clients.

    The people prefix, when it is served, takes a bearer token and no cookie.
    While the people prefix is served, `/api/` takes a person's token as that
    person; a request without a token is decided by the session cookie. The
    resource takes the agents client's token at `/mcp` and on the routes marked
    as tools; its discovery document is public.
    """
    if admin is None:
        return BearerGate(resource=resource)
    parties = AuthorizedParties(admin.admitted_clients)
    return BearerGate(
        machine_paths=MachinePaths(PathRules(prefixes=(PEOPLE_PATH_PREFIX,)), parties),
        person_paths=PersonPaths(PathRules(prefixes=(_PERSON_API,)), parties),
        resource=resource,
    )


def _session_routes(
    preferences: Preferences,
    sessions: SessionRecordStore,
    web_auth: WebAuth,
    talk_origin: str,
) -> APIRouter:
    return session_routes(
        preferences=preferences,
        sessions=sessions,
        addresses=SessionAddresses(
            start=START_SIGN_IN_PATH,
            logout=LOGOUT_PATH,
            talk_start=f"{talk_origin}{START_SIGN_IN_PATH}",
            account_console_url=f"{web_auth.relying_party.issuer}/account",
        ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class LobbyParts:
    """What the composition root hands the lobby: each owner it is built around."""

    sessions: SessionRecordStore
    catalog: DeckCatalog
    refresh: SourceRefresh
    onboarding: SourceOnboarding
    preferences: Preferences
    web_auth: WebAuth
    talk_origin: str
    private: LobbyPrivate
    agent: AgentFront
    own_decks: OwnDecks
    shell: LobbyShell
    readiness: Readiness = always_ready


def create_lobby(parts: LobbyParts) -> FastAPI:
    """Build the lobby around the use cases and the adapters the host chose.

    The fetch hook always stands under `/sources/`; a call that cannot name a
    stored source and its secret is answered alike, and GET stays behind the
    session. The app's shell answers what no route claims, and the refusal
    addresses under 403. The talk host signs in through its own auth; the
    lobby sends a refused talk sign-in's retry there.
    """
    sessions = parts.sessions
    catalog = parts.catalog
    preferences = parts.preferences
    web_auth = parts.web_auth
    talk_origin = parts.talk_origin
    private = parts.private
    surfaces = _Surfaces(preferences=preferences, sessions=sessions, shell=parts.shell)
    lobby = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install_error_answers(lobby)
    _add_refusal_pages(lobby, surfaces)
    add_health_route(lobby, parts.readiness)
    lobby.include_router(_session_routes(preferences, sessions, web_auth, talk_origin))
    lobby.include_router(deck_list_routes(catalog=catalog))
    lobby.include_router(deck_text_routes(own_decks=parts.own_decks))
    lobby.include_router(preference_api_routes(preferences=preferences))
    lobby.include_router(
        source_api_routes(
            catalog=catalog, refresh=parts.refresh, onboarding=parts.onboarding
        )
    )
    add_deck_pages(
        lobby,
        catalog=catalog,
        talk_origin=talk_origin,
        not_found=surfaces.not_found_page,
    )
    lobby.include_router(fetch_hook(onboarding=parts.onboarding))
    _install_lobby_app(lobby, surfaces)
    resource = parts.agent.install_resource(lobby)
    web_auth.install(lobby, bearer=_bearer_gate(private.admin_people, resource))
    if private.admin_people is not None:
        install_people_routes(lobby, holdings=private.admin_people.holdings)
    return lobby
