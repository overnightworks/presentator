"""A built instance whose issuer is the fake one, and a browser signing in to it."""

from fastapi.testclient import TestClient
from httpx2 import Response
from starlette.types import ASGIApp
from webauth.web_auth import IssuerCalls
from webauth_testing import FakeIssuer

from presentator.api.auth import START_SIGN_IN_PATH
from presentator.host import main
from presentator.host.config import Settings
from presentator.host.main import Instance
from tests.support.lobby import A_BROWSERS_HEADERS
from tests.support.sign_in_support import the_query_of_signing_in


def a_fake_issuer_instance(settings: Settings) -> tuple[Instance, FakeIssuer]:
    issuer = FakeIssuer(issuer=settings.oidc_issuer, client_id=settings.realm.client_id)
    instance = main.build_instance(
        settings,
        IssuerCalls(
            post_token_request=issuer.post_token_request,
            fetch_key_set=issuer.fetch_key_set,
        ),
    )
    return instance, issuer


def an_instance_with_a_fake_issuer(settings: Settings) -> tuple[ASGIApp, FakeIssuer]:
    instance, issuer = a_fake_issuer_instance(settings)
    return main.served_by_host(instance, settings), issuer


def signed_in_at(
    router: ASGIApp, issuer: FakeIssuer, origin: str, username: str
) -> Response:
    """Return the answer to the sign-in callback at `origin`."""
    browser = TestClient(
        router, base_url=origin, follow_redirects=False, headers=A_BROWSERS_HEADERS
    )
    started = browser.get(START_SIGN_IN_PATH).headers["location"]
    query = the_query_of_signing_in(
        issuer,
        started,
        subject="subject-1",
        groups=["/apps/presentator"],
        username=username,
    )
    return browser.get(f"/auth/callback?{query}")
