"""The talk host: an origin that signs people in by itself and serves their talks.

A deck is code, so its talk runs on a site of its own where the lobby's cookies
never reach. The talk host answers no lobby route: it starts the sign-in at the
same issuer, completes it at its own callback, and serves the signed-in
owner's built talk and, to any signed-in person, the co-presenter that talk
speaks to. It has no page of its own, so a refused sign-in is answered by a
redirect to the lobby's refusal route.
"""

from contextlib import nullcontext
from dataclasses import dataclass
from http import HTTPStatus
from typing import Final

from fastapi import FastAPI, Request, Response
from starlette.middleware import Middleware
from webauth.middleware.session_gate import SessionGate
from webauth.policies import (
    BodySizePolicy,
    CacheControlRule,
    CspDirective,
    CsrfPolicy,
    PathRules,
    PublicRule,
    SecurityHeadersPolicy,
    default_content_security_policy,
)
from webauth.ports import SessionRecordStore
from webauth.sign_in_routes import SignInRefusal
from webauth.web_auth import (
    OidcSignIn,
    ServedBehind,
    SignInPages,
    WebAuth,
    WebAuthSettings,
    WebAuthStores,
)

from presentator.api.admission import signed_in_connection
from presentator.api.auth import (
    DEFAULT_BODY_BYTES,
    TALK_RATE_LIMIT,
    TALK_SIGN_IN,
    SignInParts,
    talk_sign_in_refusal_path,
)
from presentator.api.copresenter import CoPresenterSurface, add_copresenter_routes
from presentator.api.copresenter_talk import add_copresenter_talk_route
from presentator.api.decks import add_talk_mount
from presentator.api.health import (
    HEALTH_IS_PUBLIC,
    Readiness,
    add_health_route,
    always_ready,
)
from presentator.api.json_bodies import StorableJsonBodies
from presentator.api.problems import install_error_answers
from presentator.api.session_api import language_of
from presentator.application.deck_catalog import DeckCatalog

TALK_PERMISSIONS_POLICY: Final = "camera=(), microphone=(self), geolocation=()"
_ROOT: Final = "/"


def talk_content_security_policy() -> str:
    """The one policy every answer of the talk host carries.

    A built Slidev talk inlines its styles and loads everything else from its
    own build directory, so no other host is named: no font host, no form
    target, no frame.
    """
    return default_content_security_policy(
        [],
        added_sources={CspDirective.STYLE_SRC: ["'unsafe-inline'"]},
    )


def _talk_security_headers() -> SecurityHeadersPolicy:
    """The headers every answer of the talk host carries."""
    return SecurityHeadersPolicy(
        content_security_policy=talk_content_security_policy(),
        permissions_policy=TALK_PERMISSIONS_POLICY,
        cache_control_rules=(
            CacheControlRule(PathRules(prefixes=(_ROOT,)), "no-store"),
        ),
    )


def talk_web_auth(parts: SignInParts, *, lobby_origin: str) -> WebAuth:
    """The talk host's auth, built before its routes and installed after the last one.

    The talk host has no page of its own, so a refused sign-in is answered by a
    redirect to the lobby's refusal route.
    """

    def refused(_request: Request, refusal: SignInRefusal) -> Response:
        answer = Response(status_code=HTTPStatus.SEE_OTHER)
        answer.headers["location"] = (
            f"{lobby_origin}{talk_sign_in_refusal_path(refusal.page)}"
        )
        return answer

    return WebAuth.build(
        WebAuthSettings(
            config=parts.config,
            max_sessions=None,
            security_headers=_talk_security_headers(),
            csrf_origin=CsrfPolicy(),
            body_size=BodySizePolicy(default_max_bytes=DEFAULT_BODY_BYTES),
            rate_limit=TALK_RATE_LIMIT,
        ),
        stores=WebAuthStores(
            sign_in=parts.sign_in, sessions=lambda: nullcontext(parts.sessions)
        ),
        oidc=OidcSignIn(
            client=parts.client,
            sign_in_paths=TALK_SIGN_IN,
            keeps_id_token=False,
            groups=parts.admission,
            pages=SignInPages(
                refused=refused,
                logout_page_text=None,
                ui_language=lambda request: language_of(request, parts.sessions),
            ),
            issuer_calls=parts.issuer_calls,
        ),
        front=ServedBehind.SHARED_FRONT,
        gate=SessionGate(
            login_redirect=TALK_SIGN_IN.login_redirect,
            public=(
                PublicRule(PathRules(exact=frozenset({_ROOT}))),
                HEALTH_IS_PUBLIC,
            ),
        ),
        # Added inside the gate, so a body is read once the person is known.
        inside=(Middleware(StorableJsonBodies),),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class TalkParts:
    """What the composition root hands the talk host: each owner it is built around."""

    sessions: SessionRecordStore
    catalog: DeckCatalog
    web_auth: WebAuth
    lobby_origin: str
    copresenter: CoPresenterSurface | None = None
    readiness: Readiness = always_ready


def create_talk(parts: TalkParts) -> FastAPI:
    """Build the talk host around the same stores and use cases as the lobby."""
    sessions = parts.sessions
    copresenter = parts.copresenter

    def to_the_lobby() -> Response:
        answer = Response(status_code=HTTPStatus.SEE_OTHER)
        answer.headers["location"] = parts.lobby_origin
        return answer

    talk = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install_error_answers(talk)
    add_health_route(talk, parts.readiness)
    talk.add_api_route(_ROOT, to_the_lobby, methods=["GET"])
    add_talk_mount(talk, catalog=parts.catalog)
    if copresenter is not None:
        add_copresenter_routes(
            talk,
            surface=copresenter,
            admission=lambda connection: signed_in_connection(connection, sessions),
            sessions=sessions,
        )
        add_copresenter_talk_route(
            talk,
            surface=copresenter,
            admission=lambda connection: signed_in_connection(connection, sessions),
            sessions=sessions,
        )
    parts.web_auth.install(talk, bearer=None)
    return talk
