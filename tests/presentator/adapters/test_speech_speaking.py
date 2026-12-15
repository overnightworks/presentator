"""Speaking one sentence at the shared speech service, through the client."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

import pytest
from speech_client import wire
from speech_client.outcomes import OverCap, PastDeadline
from speech_client.wire import CallerTokens

from presentator.adapters.speech import SpeechSpeaking
from presentator.contracts.copresenter import (
    CoPresenterUnavailableError,
    SpeechTokens,
)
from presentator.contracts.words import LANGUAGES, Language
from tests.presentator.adapters.support.serving import RawPeer, a_closed_port_origin
from tests.support.instance_settings import the_speech_voices
from tests.support.leak_support import PLANTED
from tests.support.log_lines import json_logged
from tests.support.speech_answers import (
    A_WAV,
    MALFORMED_PEERS,
    SPEAK_FAILURES,
    a_service_speaking,
    a_speech_service,
    an_origin_of,
)

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import Mapping

    from speech_client.speak import SpeakOutcome
    from speech_client.testing import FakeSpeechService

TOKENS = SpeechTokens(person="person-token-MARKER", workload="workload-token-MARKER")
SENTENCE = "Ein Satz, bitte."


def speak_against(
    service: FakeSpeechService | RawPeer,
    language: Language = "de",
    voices: Mapping[Language, wire.VoiceId] | None = None,
) -> bytes:
    with an_origin_of(service) as origin:
        speaking = SpeechSpeaking(origin, voices=voices or the_speech_voices())
        return asyncio.run(speaking.speak(SENTENCE, language, TOKENS))


def test_the_audio_passes_through_unchanged() -> None:
    assert speak_against(a_speech_service()) == A_WAV


def test_the_request_names_the_format_and_exactly_the_sentence() -> None:
    fake = a_speech_service()

    speak_against(fake)

    (asked,) = fake.speech_requests
    assert asked.request.response_format is wire.ResponseFormat.WAV
    assert asked.request.input == SENTENCE


@pytest.mark.parametrize("language", list(LANGUAGES))
@pytest.mark.parametrize(
    "voices",
    [
        pytest.param(None, id="a voice per language"),
        pytest.param(
            dict.fromkeys(LANGUAGES, wire.VoiceId.RYAN),
            id="one voice of several languages",
        ),
    ],
)
def test_the_request_names_the_voice_of_the_answers_language_and_that_language(
    language: Language, voices: Mapping[Language, wire.VoiceId] | None
) -> None:
    fake = a_speech_service()

    assert speak_against(fake, language, voices) == A_WAV

    (asked,) = fake.speech_requests
    assert asked.request.voice == (voices or the_speech_voices())[language]
    assert asked.request.language == language


def test_the_request_carries_both_tokens_in_the_clients_headers() -> None:
    fake = a_speech_service()

    speak_against(fake)

    (asked,) = fake.speech_requests
    sent = wire.token_headers(
        CallerTokens(workload_token=TOKENS.workload, person_token=TOKENS.person)
    )
    for name, value in sent.items():
        assert asked.headers[name.lower()] == value


_REFUSED: Final = ("failed", "refused", "error")
_MALFORMED: Final = ("failed", "malformed", "error")

# The `(outcome, reason, level)` of the `speak.ended` line of every failure.
_SPEAK_FAILURE_LINES: Final[dict[str, tuple[str, str, str]]] = {
    "unsupported_version": _REFUSED,
    "not_found": _REFUSED,
    "unauthorized": _REFUSED,
    "forbidden": _REFUSED,
    "invalid_request": _REFUSED,
    "too_large": _REFUSED,
    "unavailable": _REFUSED,
    "unavailable-voice": _REFUSED,
    "busy-with-a-wait": ("refused", "busy", "info"),
    "marked-refusal": _MALFORMED,
    "non-json-500": _MALFORMED,
    "empty-body": _MALFORMED,
    "cut-body": ("failed", "cut", "error"),
    "past-the-cap": ("failed", "over_cap", "error"),
}


def test_the_table_of_speak_failure_lines_names_every_failure() -> None:
    assert _SPEAK_FAILURE_LINES.keys() == SPEAK_FAILURES.keys()


@pytest.mark.parametrize(("case", "expected"), _SPEAK_FAILURE_LINES.items())
def test_every_refusal_or_broken_answer_is_unavailable(
    case: str, expected: tuple[str, str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    service = a_service_speaking(SPEAK_FAILURES[case])

    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        speak_against(service)

    (line,) = [one for one in logged.lines if one["event"] == "speak.ended"]
    actual = (line["outcome"], line["reason"], line["level"])
    assert actual == expected
    assert TOKENS.person not in logged.text
    assert TOKENS.workload not in logged.text
    assert SENTENCE not in logged.text
    assert PLANTED not in logged.text


def test_a_refused_connection_is_unavailable() -> None:
    speaking = SpeechSpeaking(a_closed_port_origin(), voices=the_speech_voices())

    running = speaking.speak(SENTENCE, "de", TOKENS)
    with pytest.raises(CoPresenterUnavailableError):
        asyncio.run(running)


@pytest.mark.parametrize(
    ("origin", "language", "fault"),
    [
        pytest.param(
            "http://speech.test",
            "xx",
            "no offered language",
            id="a language outside the offered ones is a fault of its sender",
        ),
        pytest.param(
            "https://not-plain-http.test",
            "de",
            "http",
            id="a startup defect is not mapped",
        ),
    ],
)
def test_a_defect_of_the_sender_or_the_startup_is_raised_not_mapped(
    origin: str, language: str, fault: str
) -> None:
    speaking = SpeechSpeaking(origin, voices=the_speech_voices())

    running = speaking.speak(SENTENCE, language, TOKENS)
    with pytest.raises(ValueError, match=fault):
        asyncio.run(running)


@pytest.mark.parametrize("case", MALFORMED_PEERS)
def test_a_malformed_answer_is_unavailable(case: str) -> None:
    with pytest.raises(CoPresenterUnavailableError):
        speak_against(RawPeer(MALFORMED_PEERS[case]))


@pytest.mark.parametrize("outcome", [PastDeadline(), OverCap()], ids=repr)
def test_a_speak_the_client_ended_at_its_own_bound_is_unavailable(
    outcome: SpeakOutcome,
) -> None:
    def bounded_speak(*_args: object, **_kwargs: object) -> SpeakOutcome:
        return outcome

    speaking = SpeechSpeaking(
        "http://speech.test", voices=the_speech_voices(), bounded_speak=bounded_speak
    )

    running = speaking.speak(SENTENCE, "de", TOKENS)
    with pytest.raises(CoPresenterUnavailableError):
        asyncio.run(running)


def test_a_sentence_the_wire_cannot_carry_is_one_chain_free_unavailable_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = a_speech_service()

    with fake, json_logged(capsys) as logged:
        speaking = SpeechSpeaking(fake.origin, voices=the_speech_voices())
        running = speaking.speak("…", "de", TOKENS)
        with pytest.raises(CoPresenterUnavailableError) as refused:
            asyncio.run(running)

    assert (refused.value.__cause__, refused.value.__context__) == (None, None)
    assert not fake.speech_requests
    (line,) = [one for one in logged.lines if one["event"] == "speak.ended"]
    assert (line["event"], line["reason"]) == ("speak.ended", "sentence_unsendable")
    assert "…" not in logged.text
