"""The router that picks the app by the `Host` header."""

from dataclasses import dataclass

from starlette.routing import Host, Route, Router
from starlette.types import ASGIApp, Lifespan
from webauth.proxies import TrustedProxies
from webauth.web_auth import web_auth_front

from presentator.api.auth import BACKCHANNEL_LOGOUT_PATH


@dataclass(frozen=True, slots=True)
class HostedApp:
    """An app and the hostname that reaches it."""

    hostname: str
    app: ASGIApp


def routed_by_host(
    *,
    lobby: HostedApp,
    talk: HostedApp,
    trusted_proxies: TrustedProxies,
    lifespan: Lifespan[Router],
) -> ASGIApp:
    """The app that answers each hostname, and one route for any other.

    The `Host` header alone chooses: a request for a hostname this instance does
    not serve, with a port or without, or with none, gets the router's 404 and a
    socket is refused, so neither app ever answers under the other's name. The
    one exception is the lobby's back-channel logout path: the identity provider
    reaches it under the name of the network it shares with the instance, and
    the signed Logout Token is its only control. Other methods on that path
    answer 405. The talk hostname stays the talk app's alone, so the path is a
    404 there. Nothing the caller sent builds a redirect.

    webauth's front wraps the router, so the stacks behind it and the router's
    own 404 and 405 name the client the trusted proxies resolve.
    """
    return web_auth_front(
        Router(
            routes=[
                Host(lobby.hostname, lobby.app),
                Host(talk.hostname, talk.app),
                Route(BACKCHANNEL_LOGOUT_PATH, lobby.app, methods=["POST"]),
            ],
            redirect_slashes=False,
            lifespan=lifespan,
        ),
        trusted_proxies=trusted_proxies,
    )
