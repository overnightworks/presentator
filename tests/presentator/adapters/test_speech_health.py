"""Readiness read from the shared speech service's `/health`."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import pytest
from speech_client import wire
from speech_client.outcomes import PastDeadline

from presentator.adapters.speech import SpeechHearing
from presentator.contracts.copresenter import (
    CoPresenterReadiness,
    CoPresenterUnavailableError,
)
from presentator.contracts.words import LANGUAGES, Language
from tests.presentator.adapters.support.serving import RawPeer, a_closed_port_origin
from tests.support.instance_settings import the_speech_voices
from tests.support.leak_support import PLANTED
from tests.support.log_lines import LoggedText, json_logged
from tests.support.speech_answers import (
    HEALTH_FAILURES,
    MALFORMED_PEERS,
    a_health,
    a_service_with_health,
    a_speech_service,
    an_origin_of,
)

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from speech_client.testing import FakeSpeechService


def readiness_of(service: FakeSpeechService | RawPeer) -> CoPresenterReadiness:
    with an_origin_of(service) as origin:
        hearing = SpeechHearing(origin, voices=the_speech_voices())
        return asyncio.run(hearing.readiness())


def test_a_ready_service_is_ready_to_hear() -> None:
    readiness = readiness_of(a_speech_service())

    assert readiness == CoPresenterReadiness(local_hearing_ready=True)


@pytest.mark.parametrize("voice_ready", [True, False], ids=["voice-ready", "voice-not"])
def test_hearing_still_loading_is_not_ready_whatever_the_voice_says(
    *, voice_ready: bool
) -> None:
    fake = a_service_with_health(a_health(hearing_ready=False, voice_ready=voice_ready))

    assert readiness_of(fake).local_hearing_ready is False


def test_a_listed_voice_not_ready_yet_on_a_ready_service_is_available() -> None:
    fake = a_service_with_health(a_health(voice_ready=False, speaking_ready=True))

    assert readiness_of(fake).local_hearing_ready is True


def test_a_listed_voice_on_a_service_in_its_start_load_is_unavailable() -> None:
    fake = a_service_with_health(a_health(voice_ready=False, speaking_ready=False))

    with pytest.raises(CoPresenterUnavailableError):
        readiness_of(fake)


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_a_service_not_offering_the_voice_of_one_language_is_unavailable(
    language: Language,
) -> None:
    voices = dict(the_speech_voices())
    del voices[language]
    fake = a_service_with_health(
        a_health(voices_offered=dict.fromkeys(voices.values(), True))
    )

    with pytest.raises(CoPresenterUnavailableError):
        readiness_of(fake)


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_one_languages_voice_not_ready_in_the_start_load_is_unavailable(
    language: Language,
) -> None:
    voices_offered = {
        voice: voice != the_speech_voices()[language]
        for voice in the_speech_voices().values()
    }
    fake = a_service_with_health(
        a_health(voices_offered=voices_offered, speaking_ready=False)
    )

    with pytest.raises(CoPresenterUnavailableError):
        readiness_of(fake)


def test_the_health_request_carries_no_credential() -> None:
    fake = a_speech_service()

    readiness_of(fake)

    (request,) = fake.health_requests
    assert not {"cookie", "authorization", wire.WORKLOAD_TOKEN_HEADER.lower()} & (
        request.headers.keys()
    )


def the_readiness_failure(logged: LoggedText) -> tuple[object, object]:
    """The `(reason, status)` of the one readiness failure line; no planted text."""
    (line,) = [one for one in logged.lines if one["event"] == "speech_readiness.failed"]
    assert PLANTED not in logged.text
    return line["reason"], line.get("status")


# The `reason` of the `speech_readiness.failed` line of every failure.
_READINESS_FAILURE_REASONS: Final[dict[str, str]] = {
    "non-200-marked": "unexpected_status",
    "garbage-marked": "malformed",
    "missing-section": "malformed",
    "ready-as-text": "malformed",
    "ready-as-number": "malformed",
    "sample-rate-as-text": "malformed",
    "past-the-cap": "over_cap",
    "cut-body": "cut",
    "v0.1-shape": "malformed",
    "voice-absent": "voice_unready",
    "service-in-its-start-load": "voice_unready",
}


@pytest.mark.parametrize("case", HEALTH_FAILURES)
def test_every_answer_but_a_ready_health_is_unavailable(
    case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    reason = _READINESS_FAILURE_REASONS[case]
    status = HTTPStatus.SERVICE_UNAVAILABLE if reason == "unexpected_status" else None

    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        readiness_of(a_service_with_health(HEALTH_FAILURES[case]))

    assert the_readiness_failure(logged) == (reason, status)


def test_a_health_read_past_its_deadline_is_unavailable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def bounded_health_fetch(*_args: object, **_kwargs: object) -> PastDeadline:
        return PastDeadline()

    hearing = SpeechHearing(
        "http://speech.test",
        voices=the_speech_voices(),
        bounded_health_fetch=bounded_health_fetch,
    )

    running = hearing.readiness()
    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        asyncio.run(running)

    assert the_readiness_failure(logged) == ("past_deadline", None)


def test_a_refused_connection_is_unavailable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hearing = SpeechHearing(a_closed_port_origin(), voices=the_speech_voices())

    running = hearing.readiness()
    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        asyncio.run(running)

    assert the_readiness_failure(logged) == ("unreachable", None)


@pytest.mark.parametrize(
    "answer",
    [
        *MALFORMED_PEERS.values(),
        b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nshort",
    ],
    ids=[*MALFORMED_PEERS, "body-cut-midway"],
)
def test_a_malformed_or_cut_answer_is_unavailable(answer: bytes) -> None:
    with pytest.raises(CoPresenterUnavailableError):
        readiness_of(RawPeer(answer))
