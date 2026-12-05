"""The lobbies every route test starts from."""

import pytest
from sqlalchemy import Engine

from tests.presentator.api.support.source_api_support import HAL
from tests.support.lobby import Lobby
from tests.support.lobby_app import a_lobby
from tests.support.sign_in_support import Scene, SceneWiring, a_scene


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
