"""The composition root, from the environment to a lobby that answers."""

import asyncio
import shutil
import signal
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import uvicorn
from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic import SecretStr
from sqlalchemy import Engine, text
from starlette.types import ASGIApp
from webauth.config import installed_web_auth_config
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME

from presentator.adapters.build_runs import ARRIVING_PREFIX
from presentator.adapters.postgres.deck_store import PostgresDeckStore
from presentator.adapters.postgres.sessions import PostgresSessions
from presentator.api.hooks import hook_address
from presentator.application.identity import SESSION_LIFETIME
from presentator.contracts.decks import OUTPUT_DIRECTORY, PDF_FILE
from presentator.contracts.models import Role, User
from presentator.host import main
from presentator.host.config import SECRET_LENGTH, WhereBuildsRun, load_settings
from presentator.host.environment import ConfigurationError
from presentator.host.main import Instance
from tests.support.copresenter_support import QUESTION
from tests.support.git_remote import (
    EXAMPLE_SLUG,
    EXAMPLE_TITLE,
    GitRemote,
)
from tests.support.instance_settings import configure_secret_key
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_BROWSERS_HEADERS,
    A_TALK_ADDRESS,
    INSTANCE_KEY,
    hand_over_session_cookies,
)
from tests.support.lobby_reads import deck_list, listed_titles, signed_in_username
from tests.support.people import a_session_id, seed_user
from tests.support.polled_source_support import (
    PolledSource,
    add_a_polled_source,
    sources_over,
)
from tests.support.postgres import NO_FENCE

_PERSON = "felix"
_ADMIN = User(id="id-of-felix", username=_PERSON, role=Role.ADMIN)
_PUSHED_AT = datetime(2026, 1, 15, 9, tzinfo=UTC)
_DELETED_AT = datetime(2026, 1, 16, 9, tzinfo=UTC)
_PUSHED_AGAIN_AT = datetime(2026, 2, 1, 9, tzinfo=UTC)
_ANOTHER_SLUG = "kundenfeedback"
_SOURCE_NAME = "talks"
_ANOTHER_SOURCE_NAME = "more-talks"
_WHAT_THE_HOST_CARRIES = "the words only this source's host was given"
_WHAT_THE_GIT_HOST_EXPECTS = "the read-only words only this test made up"
_CREDENTIAL_VARIABLE = "A_READ_ONLY_TOKEN"
_ANOTHER_INSTANCE_KEY = "the key another instance carries"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("redis_environment", "served_database"),
]


def a_real_instance() -> Instance:
    """The whole stack the composition root builds, on the configured database."""
    return main.build_instance(load_settings())


def signed_in(
    engine: Engine,
    instance: Instance,
    *,
    base_url: str = A_BROWSERS_ADDRESS,
    peer: str = "testclient",
    app: ASGIApp | None = None,
) -> TestClient:
    """A browser at that stack as the host serves it, signed in as the admin."""
    seed_user(engine, _ADMIN)
    now = datetime.now(UTC)
    session = PostgresSessions(engine).create(
        _ADMIN.id,
        session_id=a_session_id(),
        now=now,
        expires_at=now + SESSION_LIFETIME,
        refresh_token=None,
        id_token=SecretStr("an-id-token"),
        account_language=None,
    )
    client = TestClient(
        main.served_by_host(instance, load_settings()) if app is None else app,
        base_url=base_url,
        follow_redirects=False,
        client=(peer, 50000),
        headers=A_BROWSERS_HEADERS,
    )
    hand_over_session_cookies(
        client,
        session.id,
        installed_web_auth_config(instance.lobby if app is None else instance.talk),
    )
    return client


@pytest.fixture(autouse=True)
def every_tick_polls_every_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick takes in each source, however shortly after its last run."""
    monkeypatch.setenv("PRESENTATOR_SOURCE_POLL_SECONDS", "0")


def test_a_sigterm_turns_the_built_instance_unready_and_refuses_asks(
    engine: Engine,
    environment: pytest.MonkeyPatch,
) -> None:
    del environment
    instance = a_real_instance()
    settings = load_settings()
    server = main.StoppingServer(
        uvicorn.Config(main.served_by_host(instance, settings)),
        instance.stopping,
        main.StopLine(),
        instance.open_talks.closed,
    )
    talk = signed_in(
        engine,
        instance,
        base_url=A_TALK_ADDRESS,
        app=main.served_by_host(instance, settings),
    )
    assert talk.get("/health").status_code == HTTPStatus.OK
    assert talk.post("/copresenter/ask", json=QUESTION).status_code != (
        HTTPStatus.SERVICE_UNAVAILABLE
    )

    server.handle_exit(signal.SIGTERM, None)

    assert instance.stopping()
    assert server.should_exit
    assert talk.get("/health").status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert talk.post("/copresenter/ask", json=QUESTION).status_code == (
        HTTPStatus.SERVICE_UNAVAILABLE
    )


def test_a_trusted_proxy_list_that_is_not_addresses_refuses_to_start(
    environment: pytest.MonkeyPatch,
) -> None:
    environment.setenv("PRESENTATOR_TRUSTED_PROXIES", "not-an-address")

    with pytest.raises(ConfigurationError, match="trusted_proxies"):
        load_settings()


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "http://presentator.test",
        "https://user@presentator.test",
        "https://presentator.test/",
        "https://presentator.test/path",
        "https://presentator.test?query=yes",
        "https://presentator.test#fragment",
        "https://presentator.test:not-a-port",
    ],
)
def test_the_public_origin_must_be_one_canonical_https_origin(
    environment: pytest.MonkeyPatch,
    origin: str,
) -> None:
    environment.setenv("PRESENTATOR_PUBLIC_ORIGIN", origin)

    with pytest.raises(ConfigurationError, match="public_origin"):
        load_settings()


def a_worker_to_reach(environment: pytest.MonkeyPatch, tmp_path: Path) -> None:
    environment.setenv("PRESENTATOR_BUILD_WORKER_ADDRESS", "build-worker:7100")
    environment.setenv("PRESENTATOR_BUILD_WORKER_KEY_FILE", str(tmp_path / "key"))


def test_an_instance_that_says_nothing_about_where_builds_run_builds_in_the_worker(
    environment: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cell B26: an unset runner builds in the worker."""
    environment.delenv("PRESENTATOR_BUILD_RUNNER")
    a_worker_to_reach(environment, tmp_path)

    assert load_settings().build_runner is WhereBuildsRun.WORKER


@pytest.mark.parametrize(
    ("given", "runs"),
    [("worker", WhereBuildsRun.WORKER), ("host", WhereBuildsRun.HOST)],
)
def test_a_runner_an_instance_names_is_the_one_it_builds_with(
    environment: pytest.MonkeyPatch,
    tmp_path: Path,
    given: str,
    runs: WhereBuildsRun,
) -> None:
    """Cell B26: the worker and the host are the runners an instance may name."""
    a_worker_to_reach(environment, tmp_path)
    environment.setenv("PRESENTATOR_BUILD_RUNNER", given)

    assert load_settings().build_runner is runs


def test_a_runner_that_is_no_longer_one_refuses_to_start(
    environment: pytest.MonkeyPatch,
) -> None:
    """Cell B26: the removed `container` runner is refused at start."""
    environment.setenv("PRESENTATOR_BUILD_RUNNER", "container")

    with pytest.raises(ConfigurationError, match="build_runner"):
        load_settings()


def test_a_removed_build_key_in_the_process_environment_is_ignored(
    environment: pytest.MonkeyPatch,
) -> None:
    """Cell B18: a removed build key in the process environment is ignored."""
    environment.setenv("PRESENTATOR_BUILD_IMAGE", "left-over-from-the-container-runner")

    assert load_settings().build_runner is WhereBuildsRun.HOST


def test_a_removed_build_key_in_the_env_file_of_a_direct_run_refuses_to_start(
    environment: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Cell B18: a removed build key in the `.env` file refuses to start."""
    (tmp_path / ".env").write_text(
        "PRESENTATOR_BUILD_IMAGE=left-over-from-the-container-runner\n",
        encoding="utf-8",
    )
    environment.chdir(tmp_path)

    with pytest.raises(ConfigurationError) as refused:
        load_settings()

    assert refused.value.variables == ("PRESENTATOR_BUILD_IMAGE",)


@pytest.mark.usefixtures("environment")
def test_the_real_stack_keeps_a_seeded_person_in_until_they_sign_out(
    engine: Engine,
) -> None:
    real_lobby = signed_in(engine, a_real_instance())
    assert signed_in_username(real_lobby) == _PERSON

    signed_in_cookie = real_lobby.cookies[DEFAULT_SESSION_COOKIE_NAME]
    assert real_lobby.post("/logout").status_code == HTTPStatus.OK

    real_lobby.cookies.set(DEFAULT_SESSION_COOKIE_NAME, signed_in_cookie)
    assert real_lobby.get("/").status_code == HTTPStatus.FOUND


@pytest.mark.usefixtures("environment")
def test_the_real_stack_issues_no_cookie_with_an_ordinary_answer(
    engine: Engine,
) -> None:
    answered = signed_in(engine, a_real_instance()).get("/")

    assert answered.is_success
    assert answered.headers.get_list("set-cookie") == []


@pytest.mark.parametrize(
    ("trusted_proxies", "hook_scheme"),
    [("127.0.0.1", "https"), ("", "http")],
    ids=["trusted-peer", "no-trusted-peer"],
)
def test_the_hook_address_names_https_only_behind_a_trusted_proxy(
    environment: pytest.MonkeyPatch,
    remote: GitRemote,
    engine: Engine,
    *,
    trusted_proxies: str,
    hook_scheme: str,
) -> None:
    environment.setenv("PRESENTATOR_TRUSTED_PROXIES", trusted_proxies)
    instance = a_polled_source(engine, remote)
    browser = signed_in(engine, instance, peer="127.0.0.1")
    # A browser sends a Secure cookie over https only, so the cookie rides as a
    # header to reach the lobby the way a proxy that terminated TLS would.
    cookie = "; ".join(f"{name}={value}" for name, value in browser.cookies.items())

    lobby_host = urlsplit(A_BROWSERS_ADDRESS).hostname
    source = browser.get(
        f"http://{lobby_host}/api/sources/{_SOURCE_NAME}",
        headers={
            "accept": "application/json",
            "x-forwarded-proto": "https",
            "cookie": cookie,
        },
    )

    assert (
        source.json()["hook_url"]
        == f"{hook_scheme}://{lobby_host}{hook_address(_SOURCE_NAME)}"
    )


@pytest.mark.usefixtures("environment")
def test_the_real_stack_offers_no_password_login_and_no_first_start(
    engine: Engine,
) -> None:
    real_lobby = signed_in(engine, a_real_instance())

    password_posted = real_lobby.post(
        "/login",
        data={"username": _PERSON, "password": "the words only this test types"},
    )

    assert password_posted.status_code == HTTPStatus.NOT_FOUND
    assert real_lobby.get("/setup").status_code == HTTPStatus.NOT_FOUND
    assert 'type="password"' not in real_lobby.get("/login").text


@pytest.mark.usefixtures("environment")
def test_a_copy_a_dead_process_left_half_fetched_is_gone_after_the_start() -> None:
    left_behind = load_settings().builds / f"{ARRIVING_PREFIX}x" / OUTPUT_DIRECTORY
    left_behind.mkdir(parents=True)
    (left_behind / PDF_FILE).write_bytes(b"half a talk")

    a_real_instance()

    assert not left_behind.parent.exists()


def test_an_instance_without_a_lobby_build_refuses_to_start(
    environment: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    environment.setenv("PRESENTATOR_LOBBY_BUILD", str(tmp_path / "no-build-here"))

    with pytest.raises(ConfigurationError, match="no built lobby"):
        a_real_instance()


@pytest.mark.usefixtures("bare_environment")
def test_an_instance_without_a_key_file_refuses_to_start() -> None:
    with pytest.raises(ConfigurationError, match="secret_key_file"):
        load_settings()


def test_the_old_key_variable_alone_no_longer_starts_an_instance(
    bare_environment: pytest.MonkeyPatch,
) -> None:
    """#509 matrix: the old environment variable alone no longer starts the web."""
    bare_environment.setenv("PRESENTATOR_SECRET_KEY", INSTANCE_KEY)

    with pytest.raises(ConfigurationError, match="secret_key_file"):
        load_settings()


def test_a_relative_key_file_refuses_to_start(
    bare_environment: pytest.MonkeyPatch,
) -> None:
    """#509 acceptance 1: a relative key file path refuses by secret_key_file."""
    bare_environment.setenv("PRESENTATOR_SECRET_KEY_FILE", "secret-key")

    with pytest.raises(ConfigurationError, match="secret_key_file"):
        load_settings()


@pytest.mark.parametrize(
    ("content", "is_directory"),
    [
        (None, False),
        (None, True),
        (b"", False),
        (b"\n", False),
        (b"the words only this test types", False),
        (b"k" * (SECRET_LENGTH - 1), False),
    ],
    ids=["missing", "a directory", "empty", "a newline", "too short", "one short"],
)
def test_a_key_file_nobody_can_use_refuses_naming_the_setting_and_not_its_content(
    bare_environment: pytest.MonkeyPatch,
    tmp_path: Path,
    content: bytes | None,
    *,
    is_directory: bool,
) -> None:
    """#509 acceptance 1: an unusable key file refuses and never shows its content."""
    key_file = tmp_path / "unusable-key"
    if is_directory:
        key_file.mkdir()
    elif content is not None:
        key_file.write_bytes(content)
    bare_environment.setenv("PRESENTATOR_SECRET_KEY_FILE", str(key_file))

    with pytest.raises(ConfigurationError, match="secret_key_file") as refused:
        load_settings()

    assert not content or content.decode() not in str(refused.value)
    assert str(key_file) not in str(refused.value)


@pytest.mark.parametrize("trailing", ["", "\n"], ids=["none", "one newline"])
def test_a_key_file_of_thirty_two_characters_starts_with_or_without_a_newline(
    bare_environment: pytest.MonkeyPatch, tmp_path: Path, trailing: str
) -> None:
    """#509 acceptance 1: a 32-character key file starts, newline or not."""
    key = "k" * SECRET_LENGTH
    (tmp_path / "key").write_text(key + trailing, encoding="utf-8")
    bare_environment.setenv("PRESENTATOR_SECRET_KEY_FILE", str(tmp_path / "key"))

    assert load_settings().secret_key.get_secret_value() == key


@pytest.mark.usefixtures("environment")
def test_the_instance_key_is_never_shown() -> None:
    settings = load_settings()

    assert INSTANCE_KEY not in repr(settings)
    assert settings.secret_key.get_secret_value() == INSTANCE_KEY


def test_the_key_file_is_read_once_at_start(
    bare_environment: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#509 Change: the key is read from its file once, at start."""
    key_file = configure_secret_key(bare_environment, tmp_path, INSTANCE_KEY)
    settings = load_settings()
    key_file.unlink()

    assert settings.secret_key.get_secret_value() == INSTANCE_KEY


def a_signed_in_instance(engine: Engine) -> TestClient:
    """The real stack with its admin created and its session open."""
    return signed_in(engine, a_real_instance())


def a_polled_source(
    engine: Engine,
    remote: GitRemote,
    *,
    armed: bool = True,
    name: str = _SOURCE_NAME,
) -> Instance:
    """A real stack with that remote stored as a source after first start."""
    instance = a_real_instance()
    signed_in(engine, instance)
    add_a_polled_source(
        engine,
        remote,
        PolledSource(
            name=name,
            owner_id=_ADMIN.id,
            access_secret=_WHAT_THE_GIT_HOST_EXPECTS,
            hook_secret=_WHAT_THE_HOST_CARRIES,
        ),
    )
    if not armed:
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE sources SET hook_secret_hash = NULL WHERE name = :name"),
                {"name": name},
            )
    return instance


def listed_slugs(lobby: TestClient) -> list[str]:
    """The slug of each deck the list answers, in the order they stand."""
    return [deck.slug for deck in deck_list(lobby).decks]


def owner_of(engine: Engine, slug: str) -> str:
    """Who the stored deck belongs to, read straight from the real table."""
    kept = _deck_store(engine).all()
    return next(deck.owner_id for deck in kept if deck.slug == slug)


def _deck_store(engine: Engine) -> PostgresDeckStore:
    return PostgresDeckStore(engine=engine, fence=NO_FENCE)


def call_the_hook(lobby: TestClient, *, carrying: str) -> Response:
    return lobby.post(
        hook_address(_SOURCE_NAME),
        headers={"authorization": f"Bearer {carrying}"},
    )


@pytest.mark.usefixtures("environment")
def test_the_real_stack_pulls_with_the_secret_its_own_key_can_open(
    remote: GitRemote,
    engine: Engine,
) -> None:
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    asyncio.run(instance.poller.tick())
    stored = sources_over(engine).all()[0]
    remote.commit_example_deck(at=_PUSHED_AT)

    sources_over(engine, instance_key=_ANOTHER_INSTANCE_KEY).put_credential(
        stored.id,
        _WHAT_THE_GIT_HOST_EXPECTS,
    )
    asyncio.run(instance.poller.tick())
    while_the_row_held_what_this_key_cannot_open = listed_titles(lobby)

    sources_over(engine).put_credential(stored.id, _WHAT_THE_GIT_HOST_EXPECTS)
    asyncio.run(instance.poller.tick())
    after_this_instance_wrote_it = listed_titles(lobby)

    assert EXAMPLE_TITLE not in while_the_row_held_what_this_key_cannot_open
    assert EXAMPLE_TITLE in after_this_instance_wrote_it


@pytest.mark.usefixtures("environment")
def test_a_deck_pushed_after_the_start_is_listed_after_one_tick_and_no_request(
    remote: GitRemote,
    engine: Engine,
) -> None:
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    remote.commit_example_deck(at=_PUSHED_AT)

    before_the_tick = listed_titles(lobby)
    asyncio.run(instance.poller.tick())
    after_the_tick = listed_titles(lobby)

    assert EXAMPLE_TITLE not in before_the_tick
    assert EXAMPLE_TITLE in after_the_tick


@pytest.mark.usefixtures("environment")
def test_the_hook_with_the_sources_secret_lists_a_push_at_once(
    remote: GitRemote,
    engine: Engine,
) -> None:
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    asyncio.run(instance.poller.tick())
    remote.commit_example_deck(at=_PUSHED_AT)

    called = call_the_hook(lobby, carrying=_WHAT_THE_HOST_CARRIES)

    assert called.status_code == HTTPStatus.NO_CONTENT
    assert EXAMPLE_TITLE in listed_titles(lobby)


@pytest.mark.usefixtures("environment")
def test_a_hook_call_with_a_wrong_secret_leaves_the_list_as_it_was(
    remote: GitRemote,
    engine: Engine,
) -> None:
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    asyncio.run(instance.poller.tick())
    remote.commit_example_deck(at=_PUSHED_AT)

    refused = call_the_hook(lobby, carrying="guessed")

    assert (refused.status_code, refused.content) == (HTTPStatus.NOT_FOUND, b"")
    assert EXAMPLE_TITLE not in listed_titles(lobby)


@pytest.mark.usefixtures("environment")
def test_a_source_without_a_webhook_hash_is_refused_alike_not_sent_to_login(
    remote: GitRemote,
    engine: Engine,
) -> None:
    lobby = signed_in(engine, a_polled_source(engine, remote, armed=False))
    remote.commit_example_deck(at=_PUSHED_AT)
    lobby.cookies.clear()

    called = call_the_hook(lobby, carrying=_WHAT_THE_HOST_CARRIES)

    assert (called.status_code, called.content) == (HTTPStatus.NOT_FOUND, b"")
    assert called.headers.get("location") is None
    assert EXAMPLE_TITLE not in listed_titles(signed_in(engine, a_real_instance()))


@pytest.mark.usefixtures("environment")
def test_a_deck_the_real_stack_took_in_belongs_to_the_instance_admin(
    remote: GitRemote,
    engine: Engine,
) -> None:
    instance = a_polled_source(engine, remote)
    remote.commit_example_deck(at=_PUSHED_AT)

    asyncio.run(instance.poller.tick())

    kept = _deck_store(engine).all()
    assert [(deck.slug, deck.owner_id) for deck in kept] == [(EXAMPLE_SLUG, _ADMIN.id)]


def test_a_deck_the_real_stack_cannot_build_keeps_its_page_and_offers_no_view(
    engine: Engine,
    environment: pytest.MonkeyPatch,
    remote: GitRemote,
    tmp_path: Path,
) -> None:
    empty_project = tmp_path / "an-empty-toolchain-project"
    empty_project.mkdir()
    environment.setenv("PRESENTATOR_TOOLCHAIN", str(empty_project))
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    remote.commit_example_deck(at=_PUSHED_AT)

    asyncio.run(instance.poller.tick())
    deck = lobby.get(f"/api/decks/{EXAMPLE_SLUG}")

    assert deck.status_code == HTTPStatus.OK
    assert deck.json()["title"] == EXAMPLE_TITLE
    assert deck.json()["views_open"] is False


def test_a_tick_whose_fetch_exceeds_its_bound_leaves_the_list_answering(
    environment: pytest.MonkeyPatch,
    remote: GitRemote,
    engine: Engine,
) -> None:
    environment.setenv("PRESENTATOR_SOURCE_TIMEOUT_SECONDS", "0")
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    remote.commit_example_deck(at=_PUSHED_AT)

    asyncio.run(instance.poller.tick())
    assert EXAMPLE_TITLE not in listed_titles(lobby)


@pytest.mark.usefixtures("environment")
def test_a_source_that_has_gone_away_still_leaves_its_decks_listed(
    remote: GitRemote,
    engine: Engine,
) -> None:
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    remote.commit_example_deck(at=_PUSHED_AT)
    asyncio.run(instance.poller.tick())

    shutil.rmtree(remote.bare)
    assert EXAMPLE_TITLE in listed_titles(lobby)


@pytest.mark.usefixtures("environment")
def test_an_instance_without_a_source_shows_the_empty_list(
    engine: Engine,
) -> None:
    assert deck_list(a_signed_in_instance(engine)).decks == []


def test_a_configured_source_url_in_the_environment_changes_nothing(
    engine: Engine,
    environment: pytest.MonkeyPatch,
    remote: GitRemote,
) -> None:
    environment.setenv("PRESENTATOR_SOURCE_URL", remote.url)
    environment.setenv("PRESENTATOR_SOURCE_NAME", _SOURCE_NAME)
    environment.setenv("PRESENTATOR_SOURCE_CREDENTIAL", _CREDENTIAL_VARIABLE)
    environment.setenv(_CREDENTIAL_VARIABLE, _WHAT_THE_GIT_HOST_EXPECTS)
    lobby = a_signed_in_instance(engine)

    sources = lobby.get("/api/sources", headers={"accept": "application/json"})

    assert deck_list(lobby).decks == []
    assert sources.json() == {"sources": []}


@pytest.mark.usefixtures("environment")
def test_a_deck_deleted_in_git_leaves_the_lobby_and_returns_as_the_same_deck(
    remote: GitRemote,
    engine: Engine,
) -> None:
    instance = a_polled_source(engine, remote)
    lobby = signed_in(engine, instance)
    remote.commit_example_deck(at=_PUSHED_AT)
    remote.commit_example_deck(at=_PUSHED_AT, into=_ANOTHER_SLUG)
    asyncio.run(instance.poller.tick())
    both_pushed = listed_slugs(lobby)
    owner_before_the_delete = owner_of(engine, EXAMPLE_SLUG)

    remote.remove(EXAMPLE_SLUG, at=_DELETED_AT)
    asyncio.run(instance.poller.tick())
    after_the_delete = listed_slugs(lobby)

    remote.commit_example_deck(at=_PUSHED_AGAIN_AT)
    asyncio.run(instance.poller.tick())
    after_it_came_back = listed_slugs(lobby)

    assert sorted(both_pushed) == sorted([EXAMPLE_SLUG, _ANOTHER_SLUG])
    assert after_the_delete == [_ANOTHER_SLUG]
    assert after_it_came_back == [EXAMPLE_SLUG, _ANOTHER_SLUG]
    assert owner_of(engine, EXAMPLE_SLUG) == owner_before_the_delete


@pytest.mark.usefixtures("environment")
def test_two_sources_each_list_their_own_decks_and_reconcile_alone(
    remote: GitRemote,
    another_remote: GitRemote,
    engine: Engine,
) -> None:
    first = a_polled_source(engine, remote)
    lobby = signed_in(engine, first)
    remote.commit_example_deck(at=_PUSHED_AT)
    asyncio.run(first.poller.tick())
    another_remote.commit_example_deck(at=_PUSHED_AT, into=_ANOTHER_SLUG)
    add_a_polled_source(
        engine,
        another_remote,
        PolledSource(
            name=_ANOTHER_SOURCE_NAME,
            owner_id=_ADMIN.id,
            access_secret=_WHAT_THE_GIT_HOST_EXPECTS,
            hook_secret=_WHAT_THE_HOST_CARRIES,
        ),
    )
    both = a_real_instance()

    asyncio.run(both.poller.tick())
    listed_together = listed_slugs(lobby)

    remote.remove(EXAMPLE_SLUG, at=_DELETED_AT)
    asyncio.run(both.poller.tick())
    after_the_delete = listed_slugs(lobby)

    assert sorted(listed_together) == sorted([EXAMPLE_SLUG, _ANOTHER_SLUG])
    assert after_the_delete == [_ANOTHER_SLUG]
