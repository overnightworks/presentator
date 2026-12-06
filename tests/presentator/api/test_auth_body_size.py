"""The lobby's one body budget: 32 KiB, cut where a body streams in without a length."""

import asyncio
import json
from dataclasses import dataclass, field
from http import HTTPStatus
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from starlette.types import ASGIApp, Message

from presentator.api.auth import (
    BACKCHANNEL_LOGOUT_PATH,
    DEFAULT_BODY_BYTES,
    HOOK_BODY_BYTES,
)
from presentator.api.copresenter import MAX_SAID_LENGTH
from presentator.api.hooks import hook_address
from presentator.contracts.models import Role
from tests.support.copresenter_support import QUESTION, a_copresenter_talk_host
from tests.support.lobby import (
    A_BROWSERS_ADDRESS,
    A_TALK_ADDRESS,
    a_content_security_policy,
)
from tests.support.lobby_app import a_lobby
from tests.support.sign_in_scene import Scene, a_scene

pytestmark = pytest.mark.imports_adapter

_FORM = "application/x-www-form-urlencoded"
_JSON = "application/json"
_CHUNK = 4096
_BODY_SIZE = 16 * _CHUNK
_CAP = 32 * 1024
_FIRST_CHUNK_PASSING_THE_CAP = _CAP // _CHUNK + 1
_A_NAME = "kleiner-fisch"
_SETTINGS = "/api/settings"
_ASK = "/copresenter/ask"


@dataclass
class Streamed:
    """What came back from a body streamed in without a `Content-Length`."""

    status: int = 0
    headers: dict[str, str] = field(default_factory=dict[str, str])
    chunks_taken: int = 0


@dataclass(frozen=True)
class Upload:
    """A body sent without a `Content-Length`.

    One cut short promises more after its last chunk, then disconnects.
    """

    path: str
    headers: dict[str, str]
    body: bytes
    method: str = "POST"
    cut_short: bool = False


def stream_to(app: ASGIApp, upload: Upload) -> Streamed:
    """Send the body to the app in 4 KiB chunks and count the chunks it takes."""
    streamed = Streamed()
    body = upload.body
    parts = [body[start : start + _CHUNK] for start in range(0, len(body), _CHUNK)]
    chunks = iter(range(len(parts)))

    async def receive() -> Message:
        index = next(chunks, None)
        if index is None:
            return {"type": "http.disconnect"}
        streamed.chunks_taken += 1
        return {
            "type": "http.request",
            "body": parts[index],
            "more_body": upload.cut_short or index < len(parts) - 1,
        }

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            streamed.status = message["status"]
            streamed.headers = {
                name.decode(): value.decode() for name, value in message["headers"]
            }

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": upload.method,
        "scheme": "https",
        "path": upload.path,
        "raw_path": upload.path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"testserver")]
        + [(name.encode(), value.encode()) for name, value in upload.headers.items()],
        "server": ("testserver", 443),
        "client": ("127.0.0.1", 50000),
    }

    async def drive() -> None:
        await app(scope, receive, send)

    asyncio.run(drive())
    return streamed


def a_browsers_headers(
    client: TestClient, content_type: str, *, origin: str = A_BROWSERS_ADDRESS
) -> dict[str, str]:
    cookies = "; ".join(
        f"{cookie.name}={cookie.value}" for cookie in client.cookies.jar
    )
    return {
        "cookie": cookies,
        "content-type": content_type,
        "origin": origin,
        "sec-fetch-site": "same-origin",
        "accept": "text/html",
    }


def a_settings_write(padding: int) -> str:
    return json.dumps({"name": _A_NAME + "x" * padding})


def padded_to_the_stream_size(body: str) -> bytes:
    """The body followed by `&padding=aaa…`, so it is still the same form."""
    filler = "&padding=" + "a" * (_BODY_SIZE - len(body) - len("&padding="))
    return (body + filler).encode()


def test_a_streamed_body_over_the_cap_on_the_back_channel_gets_413(
    engine: Engine,
) -> None:
    scene: Scene = a_scene(engine)
    scene.sign_in()
    token = scene.issuer.logout_token("subject-1")
    body = padded_to_the_stream_size(urlencode({"logout_token": token}))

    streamed = stream_to(
        scene.lobby.served,
        Upload(BACKCHANNEL_LOGOUT_PATH, {"content-type": _FORM}, body),
    )

    assert streamed.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert streamed.headers["cache-control"] == "no-store"
    assert streamed.chunks_taken <= _FIRST_CHUNK_PASSING_THE_CAP
    assert scene.count("sessions") == 1


def test_a_streamed_settings_write_over_the_cap_gets_413_and_saves_nothing() -> None:
    admin = a_lobby()
    admin.sign_in()
    before = admin.client.get(_SETTINGS).text
    body = a_settings_write(_BODY_SIZE - len(a_settings_write(0))).encode()

    streamed = stream_to(
        admin.served,
        Upload(_SETTINGS, a_browsers_headers(admin.client, _JSON), body, method="PUT"),
    )

    assert streamed.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert streamed.chunks_taken <= _FIRST_CHUNK_PASSING_THE_CAP
    assert admin.client.get(_SETTINGS).text == before


def test_a_settings_write_the_client_cuts_short_saves_nothing() -> None:
    admin = a_lobby()
    admin.sign_in()
    before = admin.client.get(_SETTINGS).text

    stream_to(
        admin.served,
        Upload(
            _SETTINGS,
            a_browsers_headers(admin.client, _JSON),
            a_settings_write(padding=0).encode(),
            method="PUT",
            cut_short=True,
        ),
    )

    assert admin.client.get(_SETTINGS).text == before


def test_a_streamed_ask_over_the_cap_gets_413_and_reaches_no_private_service() -> None:
    talk, private, _clock = a_copresenter_talk_host()
    talk.sign_in()
    asked = json.dumps(QUESTION)
    body = (asked + " " * (_BODY_SIZE - len(asked))).encode()

    streamed = stream_to(
        talk.served,
        Upload(
            _ASK, a_browsers_headers(talk.client, _JSON, origin=A_TALK_ADDRESS), body
        ),
    )

    assert streamed.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert streamed.chunks_taken <= _FIRST_CHUNK_PASSING_THE_CAP
    assert private.answers.messages == []


def test_the_longest_ask_in_the_widest_json_spelling_still_fits_the_cap() -> None:
    talk, private, _clock = a_copresenter_talk_host()
    talk.sign_in()
    escaped_surrogate_pair = "\\ud83d\\ude00"
    body = json.dumps({**QUESTION, "said": "SAID"}).replace(
        "SAID", escaped_surrogate_pair * MAX_SAID_LENGTH
    )
    headers = a_browsers_headers(talk.client, _JSON, origin=A_TALK_ADDRESS)

    answer = talk.client.post(_ASK, content=body, headers=headers)

    assert len(body) > _CAP // 2
    assert answer.status_code == HTTPStatus.OK
    (message,) = private.answers.messages
    assert "The person said: " + "\N{GRINNING FACE}" * MAX_SAID_LENGTH + "\n" in message


def test_a_33_kib_settings_write_gets_413_with_the_security_headers() -> None:
    admin = a_lobby()
    admin.sign_in(role=Role.ADMIN)

    answer = admin.client.put(
        _SETTINGS,
        content=a_settings_write(33 * 1024),
        headers={"content-type": _JSON},
    )

    assert answer.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert answer.headers["content-security-policy"] == a_content_security_policy()
    assert answer.headers["cache-control"] == "no-store"
    assert _A_NAME not in admin.client.get(_SETTINGS).text


@pytest.mark.parametrize(
    ("over_the_cap", "status"),
    [
        pytest.param(0, HTTPStatus.NOT_FOUND, id="at-the-cap"),
        pytest.param(1, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, id="one-byte-over"),
    ],
)
def test_a_signed_in_hook_call_without_the_origin_proof_is_held_to_the_hooks_cap(
    over_the_cap: int, status: HTTPStatus
) -> None:
    admin = a_lobby()
    admin.sign_in()
    del admin.client.headers["sec-fetch-site"]
    hook = hook_address("a-source")

    called = admin.client.post(
        hook,
        headers={"content-length": str(HOOK_BODY_BYTES + over_the_cap)},
        content=b"",
    )
    refused = admin.client.post(_SETTINGS)

    assert HOOK_BODY_BYTES > DEFAULT_BODY_BYTES
    assert called.status_code == status
    assert refused.status_code == HTTPStatus.FORBIDDEN
