"""The lobbies every route test starts from."""

import pytest
from sqlalchemy import Engine

from tests.presentator.api.support.source_api_support import HAL
from tests.support.lobby import Lobby
from tests.support.lobby_app import a_lobby
from tests.support.scene_stores import StoresBuild, in_memory_stores
from tests.support.sign_in_scene import Scene, SceneWiring, a_scene
from tests.support.talk_support import Hosts, two_hosts


@pytest.fixture
def lobby() -> Lobby:
    return a_lobby()


@pytest.fixture
def signed_in_lobby(lobby: Lobby) -> Lobby:
    lobby.sign_in()
    return lobby


@pytest.fixture
def scene_stores() -> StoresBuild:
    """The stores the scene runs over: the process's own unless a module says so."""
    return in_memory_stores


@pytest.fixture
def scene(scene_stores: StoresBuild) -> Scene:
    """A lobby that accepts bearer tokens issued to the hal client."""
    return a_scene(SceneWiring(token_clients=frozenset({HAL})), stores=scene_stores)


@pytest.fixture
def hosts(engine: Engine) -> Hosts:
    """Both hosts of one instance over real identity tables."""
    return two_hosts(engine)
