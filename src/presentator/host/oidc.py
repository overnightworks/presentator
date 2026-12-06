"""The sign-in client and admission this instance runs, built from settings."""

from dataclasses import dataclass
from typing import Final

from pydantic import SecretStr
from webauth.admission import AdmissionConfig
from webauth.oidc import OidcClientConfig
from webauth.ports import SessionRecordStore, SignInTransaction
from webauth.web_auth import IssuerCalls, WebAuth

from presentator.adapters.secrets import talk_session_secret
from presentator.adapters.shared_redis import RateLimitedHost, SharedRedis
from presentator.agent.mcp import MCP_ENDPOINT_PATH
from presentator.api.auth import (
    RegisteredClient,
    SignInParts,
    lobby_web_auth,
    sign_in_client,
    web_auth_config_for,
)
from presentator.api.lobby_shell import LobbyShell
from presentator.api.talk import talk_web_auth
from presentator.application.preferences import Preferences
from presentator.host.config import Settings, read_secret_file
from presentator.host.environment import REALM_PREFIX, cannot_start, variable_of

# The variables a client configuration is built from; the lobby's and the talk
# host's clients differ only in their origin.
_CLIENT_VARIABLES: Final = (
    variable_of("oidc_issuer"),
    variable_of("client_id", prefix=REALM_PREFIX),
    variable_of("oidc_client_secret_file"),
    variable_of("speech_scope", prefix=REALM_PREFIX),
    variable_of("public_origin"),
    variable_of("talk_origin"),
)


def oidc_client_config(
    settings: Settings, client_secret: SecretStr, *, origin: str
) -> OidcClientConfig:
    """The Keycloak client these settings name, returning to `origin`.

    A configuration webauth refuses stops the start.
    """
    try:
        return sign_in_client(
            RegisteredClient(
                issuer=settings.oidc_issuer,
                client_id=settings.realm.client_id,
                client_secret=client_secret,
                speech_scope=settings.realm.speech_scope,
            ),
            origin=origin,
            lobby_origin=settings.public_origin,
        )
    except ValueError as refused:
        # webauth's reasons name a field, never its value.
        message = f"the sign-in client configuration: {refused}"
        raise cannot_start(message, variables=_CLIENT_VARIABLES) from None


def client_configs_of(settings: Settings) -> tuple[OidcClientConfig, OidcClientConfig]:
    """The lobby's client and the talk host's, from the one secret file read once."""
    secret = read_secret_file(
        settings.oidc_client_secret_file, setting="oidc_client_secret_file"
    )
    return (
        oidc_client_config(settings, secret, origin=settings.public_origin),
        oidc_client_config(settings, secret, origin=settings.talk_origin),
    )


def admission_of(settings: Settings) -> AdmissionConfig:
    """Only members of the app's Keycloak group enter, and its admin group admins."""
    return AdmissionConfig(
        bound_issuer=settings.oidc_issuer,
        login_group=settings.realm.login_group,
        admin_group=settings.realm.admin_group,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthOwners:
    """The owners both hosts' auths are built over."""

    sign_in: SignInTransaction
    sessions: SessionRecordStore
    preferences: Preferences
    shell: LobbyShell
    redis: SharedRedis
    issuer_calls: IssuerCalls | None = None


def built_auths(settings: Settings, owners: AuthOwners) -> tuple[WebAuth, WebAuth]:
    """The lobby's auth and the talk host's, over one identity-writes owner.

    Each host spends its own budgets in the Redis every pod shares.

    Each host has its own relying party and its own signing key, so neither
    accepts the other's cookies or pending logins; both write the one
    `sessions` table, so they enter the one transaction under its one write
    lock, which also reports to the one audit sink.
    """
    lobby_client, talk_client = client_configs_of(settings)
    admission = admission_of(settings)
    redis = owners.redis
    lobby = lobby_web_auth(
        SignInParts(
            config=web_auth_config_for(
                settings.secret_key,
                origin=settings.public_origin,
                rate_limits=redis.rate_limits(RateLimitedHost.LOBBY),
            ),
            client=lobby_client,
            admission=admission,
            sign_in=owners.sign_in,
            sessions=owners.sessions,
            issuer_calls=owners.issuer_calls,
        ),
        preferences=owners.preferences,
        shell=owners.shell,
        own_body_readers=frozenset({MCP_ENDPOINT_PATH}),
    )
    talk = talk_web_auth(
        SignInParts(
            config=web_auth_config_for(
                SecretStr(talk_session_secret(settings.secret_key.get_secret_value())),
                origin=settings.talk_origin,
                rate_limits=redis.rate_limits(RateLimitedHost.TALK),
            ),
            client=talk_client,
            admission=admission,
            sign_in=owners.sign_in,
            sessions=owners.sessions,
            issuer_calls=owners.issuer_calls,
        ),
        lobby_origin=settings.public_origin,
    )
    return lobby, talk
