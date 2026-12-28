"""Speaking one sentence at the shared speech service, through the client."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

import pytest
from logline.testing import LogStream, captured
from speech_client import wire
from speech_client.outcomes import OverCap, PastDeadline
from speech_client.speak import SpeakingBounds, Spoken, speak
from speech_client.testing import AudioAnswer, Sentence
from speech_client.wav_head import wav_header
from speech_client.wire import CallerTokens, SentenceMarks, Speech, Word

from presentator.adapters.speech import SpeechSpeaking
from presentator.contracts.copresenter import (
    CoPresenterUnavailableError,
    SpeechTokens,
    SpokenSound,
    SpokenWord,
)
from presentator.contracts.words import LANGUAGES, Language
from tests.presentator.adapters.support.serving import RawPeer, a_closed_port_origin
from tests.support.instance_settings import the_speech_voices
from tests.support.leak_support import PLANTED
from tests.support.speech_answers import (
    A_WAV,
    MALFORMED_PEERS,
    SPEAK_FAILURES,
    a_marked_stream,
    a_service_speaking,
    a_speech_service,
    an_origin_of,
)

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from speech_client.testing import FakeSpeechService

TOKENS = SpeechTokens(person="person-token-MARKER", workload="workload-token-MARKER")
SENTENCE = "Ein Satz, bitte."


def speak_against(
    service: FakeSpeechService | RawPeer,
    language: Language = "de",
    voices: Mapping[Language, wire.VoiceId] | None = None,
) -> SpokenSound:
    with an_origin_of(service) as origin:
        speaking = SpeechSpeaking(origin, voices=voices or the_speech_voices())
        return asyncio.run(speaking.speak(SENTENCE, language, TOKENS))


_SAMPLE_RATE: Final = 1_000


def _samples(count: int) -> bytes:
    return b"\x01\x00" * count


def _marked(*words: tuple[str, int, int, float, float]) -> SentenceMarks:
    return SentenceMarks(
        words=tuple(
            Word(text=text, start_char=first, end_char=last, start=start, end=end)
            for text, first, last, start, end in words
        )
    )


_TWO_VOICE_SENTENCES: Final = AudioAnswer(
    Sentence(
        (wav_header(_SAMPLE_RATE), _samples(500)),
        _marked(("Ein", 0, 3, 0.1, 0.25), ("Satz", 4, 8, 0.3, 0.45)),
    ),
    Sentence((_samples(250),), _marked(("bitte", 10, 15, 0.5, 0.75))),
)


def test_the_sound_is_byte_for_byte_what_the_plain_speak_answers() -> None:
    fake = a_speech_service()
    fake.answer_speech(_TWO_VOICE_SENTENCES)

    with fake:
        speaking = SpeechSpeaking(fake.origin, voices=the_speech_voices())
        spoken = asyncio.run(speaking.speak(SENTENCE, "de", TOKENS))
        plain = speak(
            SpeakingBounds(fake.origin, 10.0, 1024 * 1024),
            Speech(SENTENCE, the_speech_voices()["de"], language=wire.Language.DE),
            CallerTokens(workload_token=TOKENS.workload, person_token=TOKENS.person),
            response_format=wire.ResponseFormat.WAV,
        )

    assert plain == Spoken(spoken.wav)


_FIRST_WORD: Final = SpokenWord(
    start_char=0, end_char=3, start_seconds=0.1, end_seconds=0.25
)


@pytest.mark.parametrize(
    ("answer", "words", "proven"),
    [
        pytest.param(
            _TWO_VOICE_SENTENCES,
            (
                _FIRST_WORD,
                SpokenWord(
                    start_char=4, end_char=8, start_seconds=0.3, end_seconds=0.45
                ),
                SpokenWord(
                    start_char=10, end_char=15, start_seconds=0.5, end_seconds=0.75
                ),
            ),
            True,
            id="every voice sentence with words",
        ),
        pytest.param(
            AudioAnswer(
                Sentence(
                    (wav_header(_SAMPLE_RATE), _samples(500)),
                    _marked(("Ein", 0, 3, 0.1, 0.25)),
                ),
                Sentence((_samples(250),)),
            ),
            (_FIRST_WORD,),
            False,
            id="one voice sentence without proven words",
        ),
    ],
)
def test_the_sound_says_how_long_it_plays_and_hands_its_words_on(
    answer: AudioAnswer, words: tuple[SpokenWord, ...], *, proven: bool
) -> None:
    spoken = speak_against(a_service_speaking(answer))

    assert spoken.seconds == 750 / _SAMPLE_RATE
    assert spoken.words == words
    assert spoken.words_proven is proven


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(AudioAnswer(), id="a voice that marks nothing"),
        pytest.param(
            a_marked_stream(
                wire.audio_delta_event(A_WAV),
                wire.audio_event(wire.AudioEventType.DONE),
            ),
            id="a stream with no marks at all",
        ),
    ],
)
def test_a_voice_without_word_times_speaks_and_has_no_words(
    answer: AudioAnswer | RawPeer,
) -> None:
    spoken = speak_against(a_service_speaking(answer))

    assert spoken.wav.startswith(A_WAV)
    assert (spoken.words, spoken.words_proven) == (None, False)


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

    assert speak_against(fake, language, voices).wav == A_WAV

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


def _speak_ended(logged: LogStream) -> tuple[object, object, object]:
    """The `(outcome, reason, level)` of the one `speak.ended` line."""
    (line,) = logged.events("speak.ended")
    return (line["outcome"], line["reason"], line["level"])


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
    "unreadable-mark": _MALFORMED,
}


def test_the_table_of_speak_failure_lines_names_every_failure() -> None:
    assert _SPEAK_FAILURE_LINES.keys() == SPEAK_FAILURES.keys()


@pytest.mark.parametrize(("case", "expected"), _SPEAK_FAILURE_LINES.items())
def test_every_refusal_or_broken_answer_is_unavailable(
    case: str, expected: tuple[str, str, str]
) -> None:
    service = a_service_speaking(SPEAK_FAILURES[case])

    with captured("test") as logged, pytest.raises(CoPresenterUnavailableError):
        speak_against(service)

    assert _speak_ended(logged) == expected
    assert TOKENS.person not in logged.text()
    assert TOKENS.workload not in logged.text()
    assert SENTENCE not in logged.text()
    assert PLANTED not in logged.text()


def test_a_refused_connection_is_unavailable() -> None:
    speaking = SpeechSpeaking(a_closed_port_origin(), voices=the_speech_voices())

    running = speaking.speak(SENTENCE, "de", TOKENS)
    with captured("test") as logged, pytest.raises(CoPresenterUnavailableError):
        asyncio.run(running)

    assert _speak_ended(logged) == ("failed", "unreachable", "error")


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


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        pytest.param(PastDeadline(), "past_deadline", id="late"),
        pytest.param(OverCap(), "over_cap", id="past the cap"),
    ],
)
def test_a_speak_the_client_ended_at_its_own_bound_is_unavailable(
    outcome: PastDeadline | OverCap, reason: str
) -> None:
    def bounded_speak(
        *_args: object, **_kwargs: object
    ) -> Generator[PastDeadline | OverCap]:
        yield outcome

    speaking = SpeechSpeaking(
        "http://speech.test", voices=the_speech_voices(), bounded_speak=bounded_speak
    )

    running = speaking.speak(SENTENCE, "de", TOKENS)
    with captured("test") as logged, pytest.raises(CoPresenterUnavailableError):
        asyncio.run(running)

    assert _speak_ended(logged) == ("failed", reason, "error")


def test_a_sentence_the_wire_cannot_carry_is_one_chain_free_unavailable_error() -> None:
    fake = a_speech_service()

    with fake, captured("test") as logged:
        speaking = SpeechSpeaking(fake.origin, voices=the_speech_voices())
        running = speaking.speak("…", "de", TOKENS)
        with pytest.raises(CoPresenterUnavailableError) as refused:
            asyncio.run(running)

    assert (refused.value.__cause__, refused.value.__context__) == (None, None)
    assert not fake.speech_requests
    (line,) = logged.events("speak.ended")
    assert (line["event"], line["reason"]) == ("speak.ended", "sentence_unsendable")
    assert "…" not in logged.text()
