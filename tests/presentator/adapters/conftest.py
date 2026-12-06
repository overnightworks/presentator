"""The adapters' shared fixtures."""

import pytest
from sqlalchemy import Engine

from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.support.sign_in_scene import Scene


@pytest.fixture
def scene(engine: Engine) -> Scene:
    return a_postgres_scene(engine)
