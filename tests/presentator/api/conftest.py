"""The lobbies every route test starts from."""

import pytest
from sqlalchemy import Engine

from tests.presentator.api.support.source_api_support import HAL
from tests.support.lobby import Lobby
from tests.support.lobby_app import a_lobby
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
def scene(engine: Engine) -> Scene:
    """A lobby that accepts bearer tokens issued to the hal client."""
    return a_scene(engine, SceneWiring(token_clients=frozenset({HAL})))


@pytest.fixture
def hosts(engine: Engine) -> Hosts:
    """Both hosts of one instance over real identity tables."""
    return two_hosts(engine)
