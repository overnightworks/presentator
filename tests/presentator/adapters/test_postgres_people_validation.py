"""The people route answers a bad query without the value, over real Postgres."""

from http import HTTPStatus
from typing import Final

import pytest
from sqlalchemy import Engine
from webauth.people import PEOPLE_PATH_PREFIX

from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.support.sign_in_scene import Scene, SceneWiring
from tests.support.sign_in_support import ADMIN, AccessTokenClaims, an_access_token

pytestmark = pytest.mark.integration

_HAL: Final = "hal-client"
_MARKER: Final = "zq-marker-7431"
_JSON: Final = {"accept": "application/json"}
_NO_STORE: Final = "no-store"


def test_the_people_route_answers_a_bad_query_without_the_value(
    engine: Engine,
) -> None:
    scene: Scene = a_postgres_scene(
        engine, SceneWiring(token_clients=frozenset({_HAL}))
    )
    minted = an_access_token(
        scene.issuer,
        scene.clock.now(),
        AccessTokenClaims(
            subject="a-person", groups=ADMIN, authorized_party=_HAL, audience=None
        ),
    )

    answer = scene.lobby.client.delete(
        f"{PEOPLE_PATH_PREFIX}someone?dry_run={_MARKER}",
        headers={"authorization": f"Bearer {minted}", **_JSON},
    )

    assert answer.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert answer.headers["cache-control"] == _NO_STORE
    assert set(answer.json()) == {"detail"}
    assert _MARKER not in answer.text
