"""The source api tests that reach the lobby by a bearer token over a scene."""

from collections.abc import Callable
from typing import Final

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.presentator.api.support.source_api_support import (
    BEARER_PERSON,
    HAL,
    SAME_ORIGIN,
    Instance,
    World,
    an_admin_cookie_instance,
    decks_that_must_not_run,
)
from tests.presentator.application.support.fakes import FakeSourceStore
from tests.support.deck_owners import DeckOwners
from tests.support.lobby import A_BROWSERS_ADDRESS
from tests.support.sign_in_scene import Scene, SceneWiring, a_bearer
from tests.support.sign_in_support import ADMIN as ADMIN_GROUPS
from tests.support.sign_in_support import MEMBER


def an_admin_bearer_instance(
    decks: DeckOwners, store: FakeSourceStore, engine: Engine
) -> Instance:
    """An admin reaching the lobby by a bearer alone, with no cookie."""
    scene = a_postgres_scene(
        engine, SceneWiring(token_clients=frozenset({HAL}), decks=decks)
    )
    return Instance(
        a_client_with_no_header_of_its_own(scene),
        store,
        an_admins_bearer(scene),
        BEARER_PERSON,
    )


def a_scene_that_must_not_run(engine: Engine) -> Scene:
    """A lobby with a bearer client whose every deck port fails the test."""
    return a_postgres_scene(
        engine,
        SceneWiring(token_clients=frozenset({HAL}), decks=decks_that_must_not_run()),
    )


def a_client_with_no_header_of_its_own(scene: Scene) -> TestClient:
    """Reaches the scene's lobby with nothing but what the test adds per request."""
    return TestClient(
        scene.lobby.served, base_url=A_BROWSERS_ADDRESS, follow_redirects=False
    )


def an_admins_bearer(scene: Scene) -> dict[str, str]:
    """The headers of an admin's access token for the hal token client."""
    return a_bearer(
        scene, subject=BEARER_PERSON, groups=ADMIN_GROUPS, authorized_party=HAL
    )


def a_members_bearer(scene: Scene) -> dict[str, str]:
    """The headers of a plain member's access token for the hal token client."""
    return a_bearer(scene, subject=BEARER_PERSON, groups=MEMBER, authorized_party=HAL)


def a_members_bearer_beside_an_admin_cookie(
    scene: Scene,
) -> tuple[TestClient, dict[str, str]]:
    """An admin's cookie session and the headers of a member's bearer beside it."""
    browser = scene.browser()
    scene.sign_in(browser, groups=ADMIN_GROUPS)
    return browser, {**a_members_bearer(scene), **SAME_ORIGIN}


def _cookie(world: World, _engine: Engine) -> Instance:
    return an_admin_cookie_instance(world.decks, world.store)


def _bearer(world: World, engine: Engine) -> Instance:
    return an_admin_bearer_instance(world.decks, world.store, engine)


type AdminReach = Callable[[World, Engine], Instance]


AN_ADMIN_BY_COOKIE_AND_BEARER: Final = pytest.mark.parametrize(
    "reach", [_cookie, _bearer], ids=["cookie", "bearer"]
)
