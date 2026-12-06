"""Composition root: builds the adapters, wires the application, serves the API.

Imports every other layer, because it is the one place that decides which
adapter satisfies which port.
"""

import asyncio
import copy
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.routing import Host, Route, Router
from starlette.types import ASGIApp
from webauth.proxies import TrustedProxies
from webauth.web_auth import IssuerCalls, WebAuth, web_auth_front

from presentator.adapters.identity import SystemClock
from presentator.adapters.postgres.migrate import (
    MIGRATIONS_DIRECTORY,
    DatabaseRefusedError,
    StoreFault,
    cap_alembic_logging,
    store_refusal,
)
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.adapters.shared_redis import SharedRedis
from presentator.api.auth import BACKCHANNEL_LOGOUT_PATH, AgentFront
from presentator.api.copresenter import CoPresenterSurface, OpenTalks
from presentator.api.health import Stopping
from presentator.api.lobby_shell import LobbyShell
from presentator.api.talk import TalkParts, create_talk
from presentator.application.deck_catalog import DeckCatalog
from presentator.application.identity import SESSION_SWEEP_INTERVAL
from presentator.application.preferences import Preferences
from presentator.contracts.decks import ToolchainIdentity
from presentator.host.command_line import (
    MIGRATE_COMMAND,
    UNPIN_HOST_COMMAND,
    migrate_the_database,
    read_the_command_line,
    unpin_the_host,
)
from presentator.host.config import Settings, load_settings
from presentator.host.copresenter_surface import (
    BuiltCoPresenter,
    SurfaceOwners,
    copresenter_surface,
)
from presentator.host.deck_toolchain import identity_of_the_toolchain
from presentator.host.deck_uses import DeckUses, built_deck_uses
from presentator.host.environment import ConfigurationError
from presentator.host.lifecycle import (
    ServerReason,
    StopLine,
    end_failed,
    signals_end_as_a_stop,
)
from presentator.host.lobby_surface import (
    LobbyOwners,
    agent_front,
    built_lobby,
    lobby_shell,
)
from presentator.host.oidc import AuthOwners, built_auths
from presentator.host.polling import ChoreCode, Schedule
from presentator.host.stopping_server import (
    StoppingServer,
    configure_logging,
    served_config,
)
from presentator.host.store_connection import reach_redis
from presentator.host.stores import Stores, open_stores

_log = logging.getLogger(__name__)

SERVICE_NAME = "presentator"


def _nothing_to_close() -> None:
    """What an instance built without stores holds open: nothing."""


async def _nothing_to_aclose() -> None:
    """What an instance built without Redis holds open on the event loop: nothing."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Instance:
    """What a running instance is: the addresses, and the schedules beside them."""

    lobby: FastAPI
    talk: FastAPI
    trusted_proxies: TrustedProxies
    poller: Schedule
    session_sweep: Schedule
    close: Callable[[], None] = _nothing_to_close
    aclose: Callable[[], Awaitable[None]] = _nothing_to_aclose
    stopping: Stopping = field(default_factory=Stopping)
    open_talks: OpenTalks


def build_instance(
    settings: Settings,
    issuer_calls: IssuerCalls | None = None,
    migrations_directory: Path = MIGRATIONS_DIRECTORY,
) -> Instance:
    """Choose the adapter behind every port and hand the routes their use cases.

    A Postgres database is served only at the head of the history in
    `migrations_directory` or newer.
    """
    shell = lobby_shell(settings)
    redis = SharedRedis(settings.redis_url.get_secret_value(), settings.redis_password)
    reach_redis(redis)
    toolchain = identity_of_the_toolchain(settings)
    stopping = Stopping()
    stores = open_stores(settings, migrations_directory, toolchain, redis)
    stores = copy.replace(stores, readiness=stopping.unready(stores.readiness))
    # A refusal after the stores opened releases their connections, which
    # nothing else holds.
    try:
        return _instance_over(
            settings,
            stores,
            _InstanceInputs(
                redis=redis,
                shell=shell,
                toolchain=toolchain,
                stopping=stopping,
                issuer_calls=issuer_calls,
            ),
        )
    except BaseException:
        stores.close()
        raise


@dataclass(frozen=True, slots=True, kw_only=True)
class _InstanceInputs:
    """What the instance is built with beside the settings and the opened stores."""

    redis: SharedRedis
    shell: LobbyShell
    toolchain: ToolchainIdentity
    stopping: Stopping
    issuer_calls: IssuerCalls | None


def _instance_over(
    settings: Settings, stores: Stores, inputs: _InstanceInputs
) -> Instance:
    """The two hosts and the schedules beside them, over the opened stores."""
    redis = inputs.redis
    shell = inputs.shell
    deck_uses = built_deck_uses(settings, stores, toolchain=inputs.toolchain)
    preferences = _preferences(stores)
    trusted_proxies = TrustedProxies.parse(settings.trusted_proxies)
    agent = agent_front(
        origin=settings.public_origin,
        issuer=settings.oidc_issuer,
        trusted_proxies=trusted_proxies,
        realm=settings.realm,
    )
    lobby_auth, talk_auth = built_auths(
        settings,
        AuthOwners(
            sign_in=stores.identity_writes,
            sessions=stores.sessions,
            preferences=preferences,
            shell=shell,
            redis=redis,
            own_body_readers=agent.own_body_readers,
            issuer_calls=inputs.issuer_calls,
        ),
    )
    owners = _LobbyBase(
        web_auth=lobby_auth,
        agent=agent,
        preferences=preferences,
        shell=shell,
    )
    built_copresenter = _copresenter(settings, stores, deck_uses, talk_auth, inputs)
    copresenter = built_copresenter.surface

    async def aclose() -> None:
        try:
            await built_copresenter.aclose()
        finally:
            await redis.aclose()

    return Instance(
        lobby=_lobby(settings, stores, deck_uses, owners),
        talk=_talk(
            settings, stores, deck_uses.catalog, talk_auth, copresenter=copresenter
        ),
        trusted_proxies=trusted_proxies,
        poller=deck_uses.poller,
        session_sweep=_session_sweep(stores.sessions, SystemClock()),
        close=stores.close,
        aclose=aclose,
        stopping=inputs.stopping,
        open_talks=copresenter.open_talks,
    )


def _copresenter(
    settings: Settings,
    stores: Stores,
    deck_uses: DeckUses,
    web_auth: WebAuth,
    inputs: _InstanceInputs,
) -> BuiltCoPresenter:
    """The co-presenter the talk host speaks to, over the opened stores."""
    return copresenter_surface(
        settings,
        SurfaceOwners(
            sessions=stores.sessions,
            decks=stores.deck_store,
            sources=stores.sources,
            web_auth=web_auth,
            texts=deck_uses.texts,
            redis=inputs.redis,
            stopping=inputs.stopping,
        ),
    )


@dataclass(frozen=True)
class _LobbyBase:
    """The lobby's owners that the deck uses do not supply."""

    web_auth: WebAuth
    agent: AgentFront
    preferences: Preferences
    shell: LobbyShell


def _lobby(
    settings: Settings, stores: Stores, deck_uses: DeckUses, base: _LobbyBase
) -> FastAPI:
    return built_lobby(
        settings,
        stores,
        LobbyOwners(
            catalog=deck_uses.catalog,
            refresh=deck_uses.refresh,
            onboarding=deck_uses.onboarding,
            web_auth=base.web_auth,
            agent=base.agent,
            preferences=base.preferences,
            own_decks=deck_uses.own_decks,
            shell=base.shell,
        ),
    )


def _talk(
    settings: Settings,
    stores: Stores,
    catalog: DeckCatalog,
    web_auth: WebAuth,
    *,
    copresenter: CoPresenterSurface,
) -> FastAPI:
    """The talk host, with the co-presenter it speaks to."""
    return create_talk(
        TalkParts(
            sessions=stores.sessions,
            catalog=catalog,
            web_auth=web_auth,
            lobby_origin=settings.public_origin,
            copresenter=copresenter,
            readiness=stores.readiness,
        )
    )


def _preferences(stores: Stores) -> Preferences:
    return Preferences(
        instance=stores.instance_settings, people=stores.person_preferences
    )


def _session_sweep(sessions: PostgresSessions, clock: SystemClock) -> Schedule:
    """Delete expired sessions on a schedule, reading the clock on every run."""
    return Schedule(
        chore=lambda: sessions.delete_expired(clock.now()),
        chore_code=ChoreCode.SESSION_SWEEP,
        interval=SESSION_SWEEP_INTERVAL,
    )


def main(
    arguments: Sequence[str] | None = None,
    issuer_calls: IssuerCalls | None = None,
    migrations_directory: Path = MIGRATIONS_DIRECTORY,
) -> None:
    """Migrate the database or unpin a host when asked to, else serve the lobby.

    Each runs on the configuration the environment carries. A refused command
    line ends the process in one `process.failed` line and exit status 2; a
    refused configuration, or a store fault, in one such line and exit status
    1; a SIGINT or a SIGTERM, at any point, ends it as a stop in one
    `process.stopped` line.
    """
    configure_logging(SERVICE_NAME)
    with signals_end_as_a_stop() as stop_line:
        cap_alembic_logging()
        try:
            asked = read_the_command_line(arguments)
            if asked.command == MIGRATE_COMMAND:
                migrate_the_database()
                return
            if asked.command == UNPIN_HOST_COMMAND:
                unpin_the_host(asked.host)
                return
            _log.info("process.started")
            settings = load_settings()
            try:
                instance = build_instance(settings, issuer_calls, migrations_directory)
            except StoreFault as fault:
                raise store_refusal(fault, settings.postgres.url) from None
        except DatabaseRefusedError as refused:
            driver_error = refused.driver_error
            codes = {} if driver_error is None else {"error_type": driver_error}
            end_failed(refused.reason, **codes)
        except ConfigurationError as refused:
            # The settings by their variables; the message may name a path.
            end_failed(
                ServerReason.CONFIGURATION_REFUSED, setting=",".join(refused.variables)
            )
        asyncio.run(serve(instance, settings, stop_line))


def served_by_host(instance: Instance, settings: Settings) -> ASGIApp:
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

    While the app runs, it polls the sources and sweeps the sessions; its end
    waits for a chore in flight, then closes the instance.
    """

    @asynccontextmanager
    async def lifespan(_: Router) -> AsyncGenerator[None]:
        # uvicorn awaits the lifespan's end on every stop, a signal's included,
        # so the chores stop and the instance closes here, before the server
        # writes its stop line. Starlette runs only this router's lifespan, never
        # a `Host` sub-app's, so the lobby's own is entered here.
        try:
            async with (
                instance.lobby.router.lifespan_context(instance.lobby),
                instance.poller.polling(),
                instance.session_sweep.polling(),
            ):
                yield
        finally:
            try:
                await instance.aclose()
            finally:
                instance.close()

    return web_auth_front(
        Router(
            routes=[
                Host(str(urlsplit(settings.public_origin).hostname), instance.lobby),
                Host(str(urlsplit(settings.talk_origin).hostname), instance.talk),
                Route(BACKCHANNEL_LOGOUT_PATH, instance.lobby, methods=["POST"]),
            ],
            redirect_slashes=False,
            lifespan=lifespan,
        ),
        trusted_proxies=instance.trusted_proxies,
    )


async def serve(instance: Instance, settings: Settings, stop_line: StopLine) -> None:
    """Serve the instance until a signal stops it, then write `stop_line`."""
    served = served_config(
        served_by_host(instance, settings), host=settings.host, port=settings.port
    )
    await StoppingServer(
        served, instance.stopping, stop_line, instance.open_talks.closed
    ).serve()
