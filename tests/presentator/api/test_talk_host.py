"""The talk host signs people in by itself, and the lobby shows what it refused."""

from http import HTTPStatus
from typing import cast
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine
from webauth.cookies import DEFAULT_SESSION_COOKIE_NAME
from webauth.middleware.security_headers import (
    CONTENT_TYPE_OPTIONS,
    FRAME_OPTIONS,
    REFERRER_POLICY,
    STRICT_TRANSPORT_SECURITY,
)

from presentator.api.auth import LOBBY_SIGN_IN, START_SIGN_IN_PATH, TALK_SIGN_IN
from presentator.api.talk import TALK_PERMISSIONS_POLICY, talk_content_security_policy
from presentator.contracts.words import SOURCE_LANGUAGE
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_LOBBY_ASSET,
    A_TALK_ADDRESS,
    AN_ASSET,
    AN_ISSUER,
    BUILT_TALK,
    Lobby,
)
from tests.support.people import seed_user
from tests.support.sign_in_support import the_query_of_signing_in
from tests.support.talk_support import (
    A_BROWSER_ASKING_FOR_A_PAGE,
    A_DECK,
    B_DECK,
    MEMBER,
    NO_DECK,
    A,
    Hosts,
    two_hosts,
)

pytestmark = pytest.mark.imports_adapter


@pytest.fixture(params=["signed out", "signed in"])
def either_visitor(request: pytest.FixtureRequest, lobby: Lobby) -> Lobby:
    if request.param == "signed in":
        lobby.sign_in()
    return lobby


@pytest.mark.parametrize(
    "refusal_path",
    [
        "/login/no-access",
        "/login/login-failed",
        "/login/talk/no-access",
        "/login/talk/login-failed",
    ],
)
def test_a_refusal_address_answers_the_app_under_403_with_or_without_a_session(
    either_visitor: Lobby, refusal_path: str
) -> None:
    """SI-12."""
    page = either_visitor.client.get(refusal_path)

    assert page.status_code == HTTPStatus.FORBIDDEN
    assert A_LOBBY_ASSET in page.text


# T9b.
def test_an_unknown_talk_sign_in_refusal_is_no_refusal_but_the_lobby_app(
    signed_in_lobby: Lobby,
) -> None:
    unknown = signed_in_lobby.client.get("/login/talk/other")

    assert unknown.status_code == HTTPStatus.OK
    assert A_LOBBY_ASSET in unknown.text


# ---- the talk host itself ----------------------------------------------------

_SIGNED_OUT = "signed out"
_LOBBY_ONLY_PAGES = [
    "/settings",
    "/settings/sources",
    "/login",
    A_LOBBY_ASSET,
    "/login/talk/no-access",
]
_LOBBY_ONLY_POSTS = [
    "/logout",
    "/auth/backchannel-logout",
    "/api/sources",
    "/sources/decks/fetch",
]
_TALK_ORIGIN_CLAIMS = {"origin": A_TALK_ADDRESS, "sec-fetch-site": "same-origin"}


def _is_the_talk_host(answer: Response) -> bool:
    return answer.headers.get("permissions-policy") == TALK_PERMISSIONS_POLICY


# T5a.
@pytest.mark.parametrize("path", _LOBBY_ONLY_PAGES)
def test_a_lobby_page_is_not_found_on_the_talk_host(hosts: Hosts, path: str) -> None:
    talk = hosts.signed_in_at(A_TALK_ADDRESS)

    answer = talk.get(path)

    assert answer.status_code == HTTPStatus.NOT_FOUND
    assert _is_the_talk_host(answer)


def test_signed_in_the_privacy_text_is_no_route_on_the_talk_host(
    hosts: Hosts,
) -> None:
    answer = hosts.signed_in_at(A_TALK_ADDRESS).get("/datenschutz")

    assert answer.status_code == HTTPStatus.NOT_FOUND


def test_signed_in_the_privacy_text_is_no_route_but_the_lobby_app_on_the_lobby(
    hosts: Hosts,
) -> None:
    answer = hosts.signed_in_at(A_BROWSERS_ADDRESS).get("/datenschutz")

    assert answer.status_code == HTTPStatus.OK
    assert A_LOBBY_ASSET in answer.text


@pytest.mark.parametrize("address", [A_BROWSERS_ADDRESS, A_TALK_ADDRESS])
def test_signed_out_the_privacy_text_is_sent_to_sign_in_like_any_other_path(
    hosts: Hosts, address: str
) -> None:
    browser = hosts.browser(address)

    privacy = browser.get("/datenschutz")
    other = browser.get("/nothing-here")

    assert privacy.status_code == other.status_code == HTTPStatus.FOUND
    assert (
        privacy.headers["location"].split("?")[0]
        == other.headers["location"].split("?")[0]
    )


# T5a.
@pytest.mark.parametrize("path", _LOBBY_ONLY_POSTS)
def test_a_lobby_form_is_not_found_on_the_talk_host(hosts: Hosts, path: str) -> None:
    talk = hosts.signed_in_at(A_TALK_ADDRESS)

    answer = talk.post(path, headers=_TALK_ORIGIN_CLAIMS)

    assert answer.status_code == HTTPStatus.NOT_FOUND


# T5a.
def test_the_deck_page_address_is_only_the_mounts_slash_redirect_on_the_talk_host(
    hosts: Hosts,
) -> None:
    answer = hosts.signed_in_at(A_TALK_ADDRESS).get(f"/deck/{A_DECK}")

    assert answer.status_code == HTTPStatus.TEMPORARY_REDIRECT
    assert answer.headers["location"].endswith(f"/deck/{A_DECK}/")


# T5b.
@pytest.mark.parametrize("path", [*_LOBBY_ONLY_PAGES, f"/deck/{A_DECK}"])
def test_signed_out_the_talk_host_sends_every_page_to_its_own_sign_in(
    hosts: Hosts, path: str
) -> None:
    answer = hosts.browser(A_TALK_ADDRESS).get(path)

    assert answer.status_code == HTTPStatus.FOUND
    assert answer.headers["location"].startswith(f"{START_SIGN_IN_PATH}?next=")


# T5b.
@pytest.mark.parametrize("path", _LOBBY_ONLY_POSTS)
def test_signed_out_a_form_to_the_talk_host_is_sent_to_its_sign_in_too(
    hosts: Hosts, path: str
) -> None:
    answer = hosts.browser(A_TALK_ADDRESS).post(path, headers=_TALK_ORIGIN_CLAIMS)

    assert answer.status_code == HTTPStatus.FOUND
    assert answer.headers["location"].startswith(f"{START_SIGN_IN_PATH}?next=")


_SESSION_PROBES = [
    pytest.param(A_BROWSERS_ADDRESS, cast("str", LOBBY_SIGN_IN.session), id="lobby"),
    pytest.param(A_TALK_ADDRESS, cast("str", TALK_SIGN_IN.session), id="talk host"),
]


@pytest.mark.parametrize(("address", "probe"), _SESSION_PROBES)
def test_the_session_probe_answers_a_signed_in_browser_without_a_body(
    hosts: Hosts, address: str, probe: str
) -> None:
    answer = hosts.signed_in_at(address).get(probe)

    assert answer.status_code == HTTPStatus.NO_CONTENT
    assert not answer.content


@pytest.mark.parametrize(("address", "probe"), _SESSION_PROBES)
def test_the_session_probe_refuses_a_signed_out_browser_without_a_redirect(
    hosts: Hosts, address: str, probe: str
) -> None:
    answer = hosts.browser(address).get(probe)

    assert answer.status_code == HTTPStatus.UNAUTHORIZED
    assert "location" not in answer.headers


# T5b.
def test_signed_out_a_caller_that_asks_for_json_gets_a_401_from_the_talk_host(
    hosts: Hosts,
) -> None:
    browser = hosts.browser(A_TALK_ADDRESS, headers={"accept": "application/json"})

    assert browser.get("/settings").status_code == HTTPStatus.UNAUTHORIZED


# T5c.
@pytest.mark.parametrize("signed_in", [True, False], ids=["signed in", _SIGNED_OUT])
def test_the_talk_hosts_root_sends_the_browser_to_the_lobby(
    hosts: Hosts,
    *,
    signed_in: bool,
) -> None:
    browser = (
        hosts.signed_in_at(A_TALK_ADDRESS)
        if signed_in
        else hosts.browser(A_TALK_ADDRESS)
    )

    root = browser.get("/")

    assert root.status_code == HTTPStatus.SEE_OTHER
    assert root.headers["location"] == A_BROWSERS_ADDRESS


# ---- signing in at the talk host ---------------------------------------------


def test_asking_for_a_talk_signed_out_signs_in_at_the_talk_host_and_lands_on_it(
    hosts: Hosts,
) -> None:
    """SI-8."""
    browser = hosts.browser(A_TALK_ADDRESS)
    presenter = f"/deck/{A_DECK}/presenter/"

    gated = browser.get(presenter)
    returned = hosts.sign_in(browser, A_TALK_ADDRESS, next_path=presenter)
    hosts.give_a_deck_to(A.username)
    opened = browser.get(presenter)

    assert (
        gated.headers["location"]
        == f"{START_SIGN_IN_PATH}?next={quote(presenter, safe='')}"
    )
    assert returned.status_code == HTTPStatus.SEE_OTHER
    assert returned.headers["location"] == presenter
    assert opened.status_code == HTTPStatus.OK


# T6.
def test_the_talk_host_sends_the_issuer_the_talk_callback_and_a_pkce_challenge(
    hosts: Hosts,
) -> None:
    started = hosts.browser(A_TALK_ADDRESS).get(START_SIGN_IN_PATH)

    query = parse_qs(urlsplit(started.headers["location"]).query)
    assert started.status_code == HTTPStatus.SEE_OTHER
    assert query["redirect_uri"] == [f"{A_TALK_ADDRESS}/auth/callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"]


@pytest.mark.parametrize("started_at", [A_BROWSERS_ADDRESS, A_TALK_ADDRESS])
@pytest.mark.parametrize(
    ("browser", "asked"),
    [("en", "en"), (None, SOURCE_LANGUAGE)],
    ids=["a browser in English", "a browser naming no language"],
)
def test_both_hosts_ask_the_issuer_for_the_language_the_browser_reads(
    hosts: Hosts, started_at: str, browser: str | None, asked: str
) -> None:
    headers = {
        **A_BROWSER_ASKING_FOR_A_PAGE,
        **({} if browser is None else {"accept-language": browser}),
    }

    started = hosts.browser(started_at, headers=headers).get(START_SIGN_IN_PATH)

    assert parse_qs(urlsplit(started.headers["location"]).query)["ui_locales"] == [
        asked
    ]


# T6.
def test_a_hostile_next_lands_on_the_talk_hosts_root(hosts: Hosts) -> None:
    returned = hosts.sign_in(
        hosts.browser(A_TALK_ADDRESS),
        A_TALK_ADDRESS,
        next_path="https://evil.example.test/",
    )

    assert returned.headers["location"] == "/"


# T7d.
def test_each_host_sends_the_issuer_its_own_callback_when_it_exchanges_the_code(
    hosts: Hosts,
) -> None:
    hosts.sign_in(hosts.browser(A_BROWSERS_ADDRESS), A_BROWSERS_ADDRESS)
    hosts.sign_in(hosts.browser(A_TALK_ADDRESS), A_TALK_ADDRESS)

    assert [
        request.form["redirect_uri"]
        for request in hosts.issuer.requests
        if request.form["grant_type"] == "authorization_code"
    ] == [
        f"{A_BROWSERS_ADDRESS}/auth/callback",
        f"{A_TALK_ADDRESS}/auth/callback",
    ]


# T8.
def test_the_talk_hosts_cookies_are_host_only_secure_and_its_session_is_lax(
    hosts: Hosts,
) -> None:
    returned = hosts.sign_in(hosts.browser(A_TALK_ADDRESS), A_TALK_ADDRESS)

    cookies = returned.headers.get_list("set-cookie")
    session = [c for c in cookies if c.startswith(f"{DEFAULT_SESSION_COOKIE_NAME}=")]
    assert len(session) == 1
    assert "path=/;" in session[0].lower()
    assert "samesite=lax" in session[0].lower()
    for cookie in cookies:
        assert cookie.startswith(("__Host-", "__Secure-"))
        assert "secure" in cookie.lower()
        assert "domain" not in cookie.lower()


# T7a.
@pytest.mark.parametrize("started_at", [A_BROWSERS_ADDRESS, A_TALK_ADDRESS])
def test_a_session_cookie_of_one_host_is_no_session_at_the_other(
    hosts: Hosts, started_at: str
) -> None:
    """DK-13."""
    other = A_TALK_ADDRESS if started_at == A_BROWSERS_ADDRESS else A_BROWSERS_ADDRESS
    signed_in = hosts.signed_in_at(started_at)
    carried = hosts.browser_with_the_cookies_of(signed_in, other)

    answer = carried.get(f"/deck/{A_DECK}/presenter/")

    assert answer.status_code == HTTPStatus.FOUND
    assert answer.headers["location"].startswith(f"{START_SIGN_IN_PATH}?next=")


# T7b.
@pytest.mark.parametrize("started_at", [A_BROWSERS_ADDRESS, A_TALK_ADDRESS])
def test_a_pending_login_of_one_host_cannot_be_completed_at_the_other(
    hosts: Hosts, started_at: str
) -> None:
    other = A_TALK_ADDRESS if started_at == A_BROWSERS_ADDRESS else A_BROWSERS_ADDRESS
    browser = hosts.browser(started_at)
    query = the_query_of_signing_in(
        hosts.issuer,
        browser.get(f"{started_at}{START_SIGN_IN_PATH}").headers["location"],
        subject="subject-1",
        groups=MEMBER,
        username=A.username,
    )
    carried = hosts.browser_with_the_cookies_of(browser, other)

    answer = carried.get(f"{other}/auth/callback?{query}")

    assert hosts.session_count() == 0
    if other == A_TALK_ADDRESS:
        assert answer.status_code == HTTPStatus.SEE_OTHER
        assert answer.headers["location"] == (
            f"{A_BROWSERS_ADDRESS}/login/talk/login-failed"
        )
    else:
        assert answer.status_code == HTTPStatus.SEE_OTHER
        assert answer.headers["location"] == "/login/login-failed"


# T7c.
@pytest.mark.parametrize(
    "lobby_first", [True, False], ids=["lobby first", "talk first"]
)
def test_two_sign_ins_in_one_browser_complete_each_on_its_own_host(
    hosts: Hosts,
    *,
    lobby_first: bool,
) -> None:
    browser = hosts.browser(A_BROWSERS_ADDRESS)
    queries: dict[str, str] = {}
    for address in (A_BROWSERS_ADDRESS, A_TALK_ADDRESS):
        queries[address] = the_query_of_signing_in(
            hosts.issuer,
            browser.get(f"{address}{START_SIGN_IN_PATH}").headers["location"],
            subject="subject-1",
            groups=MEMBER,
            username=A.username,
        )
    order = (
        [A_BROWSERS_ADDRESS, A_TALK_ADDRESS]
        if lobby_first
        else [A_TALK_ADDRESS, A_BROWSERS_ADDRESS]
    )

    answers = [
        browser.get(f"{address}/auth/callback?{queries[address]}") for address in order
    ]

    assert [answer.status_code for answer in answers] == [HTTPStatus.SEE_OTHER] * 2
    hosts.give_a_deck_to(A.username)
    assert (
        browser.get(f"{A_TALK_ADDRESS}/deck/{A_DECK}/presenter/").status_code
        == HTTPStatus.OK
    )
    assert browser.get(f"{A_BROWSERS_ADDRESS}/").status_code == HTTPStatus.OK


# ---- a refused sign-in at the talk host --------------------------------------


def _refused(engine: Engine, reason: str) -> tuple[Hosts, TestClient, Response]:
    """A talk sign-in that fails for this reason, and the answer it got."""
    realm = (
        "https://another-issuer.example.test/realms/test"
        if reason == "foreign"
        else AN_ISSUER
    )
    hosts = two_hosts(engine, realm=realm)
    browser = hosts.browser(A_TALK_ADDRESS)
    groups = [] if reason == "not a member" else MEMBER
    if reason == "no issuer":
        hosts.issuer.token_endpoint_down = True
    if reason == "username taken":
        seed_user(hosts.database, A)
    return hosts, browser, hosts.sign_in(browser, A_TALK_ADDRESS, groups=groups)


_REFUSALS = [
    ("not a member", "no-access"),
    ("no issuer", "login-failed"),
    ("foreign", "login-failed"),
    ("username taken", "login-failed"),
]


# T9a.
@pytest.mark.parametrize(("reason", "state"), _REFUSALS)
def test_a_refused_talk_sign_in_goes_to_the_lobbys_refusal_route_with_no_session(
    engine: Engine, reason: str, state: str
) -> None:
    hosts, _browser, answer = _refused(engine, reason)

    cookies = answer.headers.get_list("set-cookie")
    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert answer.headers["location"] == f"{A_BROWSERS_ADDRESS}/login/talk/{state}"
    assert not any(c.startswith(f"{DEFAULT_SESSION_COOKIE_NAME}=") for c in cookies)
    assert hosts.session_count() == 0


# T9a.
@pytest.mark.parametrize("reason", [reason for reason, _state in _REFUSALS])
def test_a_refused_talk_sign_in_clears_the_talk_hosts_pending_login(
    engine: Engine, reason: str
) -> None:
    _hosts, _browser, answer = _refused(engine, reason)

    pending = [c for c in answer.headers.get_list("set-cookie") if "oidc_pending" in c]
    assert len(pending) == 1
    assert "max-age=0" in pending[0].lower()


def test_trying_again_after_a_refusal_signs_in_and_the_talk_host_sends_on_to_the_lobby(
    engine: Engine,
) -> None:
    """SI-8."""
    hosts, browser, _refusal = _refused(engine, "not a member")

    retried = hosts.sign_in(browser, A_TALK_ADDRESS)
    landed = browser.get(retried.headers["location"])

    assert retried.status_code == HTTPStatus.SEE_OTHER
    assert hosts.session_count() == 1
    assert landed.headers["location"] == A_BROWSERS_ADDRESS


# ---- ending sessions ---------------------------------------------------------


@pytest.mark.parametrize(
    "logout_address",
    [
        pytest.param(A_BROWSERS_ADDRESS, id="public origin"),
        pytest.param(
            f"http://{urlsplit(A_BROWSERS_ADDRESS).hostname}:8000",
            id="lobby hostname with port 8000",
        ),
    ],
)
def test_a_verified_logout_token_under_a_lobby_address_ends_both_sessions(
    hosts: Hosts,
    logout_address: str,
) -> None:
    """SI-10."""
    lobby = hosts.browser(A_BROWSERS_ADDRESS)
    talk = hosts.browser(A_TALK_ADDRESS)
    hosts.sign_in(lobby, A_BROWSERS_ADDRESS)
    hosts.sign_in(talk, A_TALK_ADDRESS)
    hosts.give_a_deck_to(A.username)
    presenter = f"/deck/{A_DECK}/presenter/"
    assert talk.get(presenter).status_code == HTTPStatus.OK
    assert lobby.get("/").status_code == HTTPStatus.OK

    token = hosts.issuer.logout_token("subject-1")
    ended = hosts.browser(logout_address).post(
        "/auth/backchannel-logout",
        content=urlencode({"logout_token": token}),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )

    assert ended.status_code == HTTPStatus.OK
    assert talk.get(presenter).status_code == HTTPStatus.FOUND
    assert lobby.get("/").status_code == HTTPStatus.FOUND


def test_a_lobby_logout_leaves_the_talk_session_standing(hosts: Hosts) -> None:
    """SI-9."""
    browser = hosts.browser(A_BROWSERS_ADDRESS)
    hosts.sign_in(browser, A_BROWSERS_ADDRESS)
    hosts.sign_in(browser, A_TALK_ADDRESS)
    hosts.give_a_deck_to(A.username)

    ended = browser.post(f"{A_BROWSERS_ADDRESS}/logout", headers=_LOBBY_ORIGIN_CLAIMS)

    assert ended.status_code == HTTPStatus.OK
    assert browser.get(f"{A_BROWSERS_ADDRESS}/").status_code == HTTPStatus.FOUND
    assert (
        browser.get(f"{A_TALK_ADDRESS}/deck/{A_DECK}/presenter/").status_code
        == HTTPStatus.OK
    )


# ---- serving the owner's talk ------------------------------------------------

_INDEX = (BUILT_TALK / "index.html").read_bytes()


def _six_requests(talk: TestClient, slug: str) -> list[Response]:
    base = f"/deck/{slug}"
    asset = talk.get(f"{base}/{AN_ASSET}")
    validator = asset.headers.get("etag")
    return [
        talk.get(f"{base}/presenter/"),
        talk.get(f"{base}/{AN_ASSET}"),
        talk.get(f"{base}/no/such/page/"),
        talk.head(f"{base}/{AN_ASSET}"),
        talk.get(f"{base}/{AN_ASSET}", headers={"range": "bytes=0-9"}),
        talk.get(
            f"{base}/{AN_ASSET}",
            headers={"if-none-match": validator or '"unknown"'},
        ),
    ]


# T12a.
def test_the_owner_gets_the_talk_its_assets_ranges_and_validators(
    hosts: Hosts,
) -> None:
    presenter, asset, fallback, head, ranged, conditional = _six_requests(
        hosts.signed_in_at(A_TALK_ADDRESS), A_DECK
    )

    assert presenter.content == _INDEX
    assert asset.content == (BUILT_TALK / AN_ASSET).read_bytes()
    assert fallback.content == _INDEX
    assert (head.status_code, head.content) == (HTTPStatus.OK, b"")
    assert ranged.status_code == HTTPStatus.PARTIAL_CONTENT
    assert conditional.status_code == HTTPStatus.NOT_MODIFIED


# T12b.
@pytest.mark.parametrize("slug", [B_DECK, NO_DECK])
def test_a_deck_of_someone_else_and_a_deck_that_is_nobodys_answer_alike(
    hosts: Hosts, slug: str
) -> None:
    answers = _six_requests(hosts.signed_in_at(A_TALK_ADDRESS), slug)

    for answer in answers:
        assert answer.status_code == HTTPStatus.NOT_FOUND
        assert answer.content == b""
        assert "etag" not in answer.headers
        assert "last-modified" not in answer.headers


# T13.
@pytest.mark.parametrize(
    "arrange",
    ["gate", "not found", "refusal", "talk"],
)
def test_every_answer_of_the_talk_host_carries_the_talk_policy_headers(
    hosts: Hosts, arrange: str
) -> None:
    signed_in = hosts.signed_in_at(A_TALK_ADDRESS)
    answer = {
        "gate": lambda: hosts.browser(A_TALK_ADDRESS).get(f"/deck/{A_DECK}/"),
        "not found": lambda: signed_in.get("/settings"),
        "refusal": lambda: hosts.browser(A_TALK_ADDRESS).get("/auth/callback"),
        "talk": lambda: signed_in.get(f"/deck/{A_DECK}/presenter/"),
    }[arrange]()

    assert answer.headers["content-security-policy"] == talk_content_security_policy()
    assert "frame-ancestors 'none'" in answer.headers["content-security-policy"]
    assert "frame-src 'none'" in answer.headers["content-security-policy"]
    assert answer.headers["permissions-policy"] == TALK_PERMISSIONS_POLICY
    assert answer.headers["cache-control"] == "no-store"
    assert answer.headers["x-content-type-options"] == CONTENT_TYPE_OPTIONS
    assert answer.headers["x-frame-options"] == FRAME_OPTIONS
    assert answer.headers["referrer-policy"] == REFERRER_POLICY
    assert answer.headers["strict-transport-security"] == STRICT_TRANSPORT_SECURITY


# ---- each host refuses the other's origin ------------------------------------

_LOBBY_ORIGIN_CLAIMS = {"origin": A_BROWSERS_ADDRESS, "sec-fetch-site": "same-site"}
_FROM_THE_LOBBY = [
    pytest.param(_LOBBY_ORIGIN_CLAIMS, id="origin and same-site"),
    pytest.param({"referer": f"{A_BROWSERS_ADDRESS}/page"}, id="referer only"),
    pytest.param({"origin": "https://evil.example.test"}, id="foreign origin"),
]


# T14a.
@pytest.mark.parametrize("claims", _FROM_THE_LOBBY)
def test_the_talk_host_refuses_a_form_that_the_lobby_or_a_stranger_submitted(
    hosts: Hosts, claims: dict[str, str]
) -> None:
    talk = hosts.signed_in_at(A_TALK_ADDRESS)

    answer = talk.post(f"/deck/{A_DECK}/presenter/", headers=claims)

    assert answer.status_code == HTTPStatus.FORBIDDEN


# T14a.
def test_the_talk_host_passes_its_own_origin_to_the_talk_files(hosts: Hosts) -> None:
    talk = hosts.signed_in_at(A_TALK_ADDRESS)

    answer = talk.post(f"/deck/{A_DECK}/presenter/", headers=_TALK_ORIGIN_CLAIMS)

    assert answer.status_code == HTTPStatus.METHOD_NOT_ALLOWED


# T14b.
@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(
            {"origin": A_TALK_ADDRESS, "sec-fetch-site": "same-site"},
            id="origin and same-site",
        ),
        pytest.param({"referer": f"{A_TALK_ADDRESS}/deck"}, id="referer only"),
    ],
)
@pytest.mark.parametrize("path", ["/logout", "/api/sources"])
def test_the_lobby_refuses_a_form_that_the_talk_host_submitted(
    hosts: Hosts, claims: dict[str, str], path: str
) -> None:
    lobby = hosts.signed_in_at(A_BROWSERS_ADDRESS)

    answer = lobby.post(path, headers=claims)

    assert answer.status_code == HTTPStatus.FORBIDDEN
