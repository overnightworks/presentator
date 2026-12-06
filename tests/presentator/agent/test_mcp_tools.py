"""Every tool the lobby offers an agent is pinned; every operation is decided."""

import re
from collections.abc import Iterator, Sequence

import pytest
from agents.tools import (
    AGENT_TOOL_EXTENSION,
    JsonObject,
    ToolEffect,
    ToolMark,
    read_decision,
)
from fastapi import APIRouter, FastAPI
from sqlalchemy import Engine
from starlette.routing import BaseRoute, Match, Route
from webauth.proxies import TrustedProxies

from presentator.agent.mcp import marked_tools
from tests.presentator.adapters.support.postgres_scene import a_postgres_scene
from tests.presentator.agent.support.mcp_world import World
from tests.support.sign_in_scene import SceneWiring

pytestmark = pytest.mark.integration

_METHODS = frozenset({"get", "put", "post", "delete", "patch"})


def registered_routes(routes: Sequence[BaseRoute]) -> Iterator[Route]:
    """Every route registered on the app, below the routers it includes."""
    for route in routes:
        included: APIRouter | None = getattr(route, "original_router", None)
        if included is not None:
            yield from registered_routes(included.routes)
        elif isinstance(route, Route):
            yield route


def operations_of(app: FastAPI) -> list[tuple[str, str, JsonObject]]:
    return [
        (method.upper(), template, node)
        for template, operations in app.openapi()["paths"].items()
        for method, node in operations.items()
        if method in _METHODS
    ]


def marks_of(app: FastAPI) -> list[tuple[str, str, ToolMark]]:
    """Every operation the lobby marks as a tool, with the mark it carries."""
    return [
        (method, template, decision)
        for method, template, node in operations_of(app)
        if isinstance(decision := read_decision(node[AGENT_TOOL_EXTENSION]), ToolMark)
    ]


def test_the_lobby_offers_exactly_the_pinned_tools(engine: Engine) -> None:
    """D7: a route marked as a tool that is not listed here fails the build."""
    app = a_postgres_scene(engine).lobby.app

    marked = {
        (method, template, mark.name, mark.effect)
        for method, template, mark in marks_of(app)
    }
    offered = marked_tools(app, trusted_proxies=TrustedProxies.parse(""))

    assert marked == {
        ("GET", "/api/decks", "list_decks", ToolEffect.READ_ONLY),
        ("GET", "/api/decks/{slug}", "get_deck", ToolEffect.READ_ONLY),
        ("GET", "/api/decks/{slug}/text", "get_deck_text", ToolEffect.READ_ONLY),
        ("GET", "/api/session", "get_session", ToolEffect.READ_ONLY),
        ("GET", "/api/account", "get_account", ToolEffect.READ_ONLY),
        ("PUT", "/api/account", "set_account_theme", ToolEffect.SIDE_EFFECTING),
    }
    assert {
        (tool.declaration.name, tool.declaration.effect) for tool in offered.tools
    } == {(name, effect) for _, _, name, effect in marked}
    assert {(mark.method, mark.template) for mark in offered.marks} == {
        (method, template) for method, template, *_ in marked
    }


@pytest.mark.parametrize("token_clients", [frozenset[str](), frozenset({World.HAL})])
def test_the_lobby_starts_with_every_operation_decided_with_and_without_token_clients(
    engine: Engine, token_clients: frozenset[str]
) -> None:
    """A forgotten decision stops the start, so a built lobby holds none."""
    app = a_postgres_scene(engine, SceneWiring(token_clients=token_clients)).lobby.app

    operations = operations_of(app)

    assert operations
    assert all(AGENT_TOOL_EXTENSION in node for _, _, node in operations)


def test_no_marked_template_is_met_by_another_route_of_its_method(
    engine: Engine,
) -> None:
    """A marked path is answered by its own route and no other of its method."""
    app = a_postgres_scene(engine).lobby.app
    marked = [(method, template) for method, template, _ in marks_of(app)]

    for method, template in marked:
        concrete = re.sub(r"\{[^}]*\}", "a-value", template)
        scope = {"type": "http", "method": method, "path": concrete, "root_path": ""}
        answering = [
            route.path
            for route in registered_routes(app.router.routes)
            if route.matches(scope)[0] is Match.FULL
        ]
        assert answering == [template], (method, template)
