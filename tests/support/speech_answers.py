"""What the speech service answers in the scenarios, on the wire and off it.

An answer the wire allows is a value of `speech_client.testing`; one it does not
allow is the bytes of a `RawPeer`, which answers every request with them.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from speech_client import realtime_wire, wire
from speech_client.testing import (
    AudioAnswer,
    BareAnswer,
    Close,
    FakeSpeechService,
    RefusalAnswer,
    Say,
    Sentence,
    SessionAnswer,
    TakeAudio,
    health_offering,
    transcript_completed,
)

from presentator.contracts.copresenter import HeardVoice, VoiceChanged
from tests.presentator.adapters.support.serving import RawPeer, a_served_origin
from tests.support.instance_settings import the_speech_voices
from tests.support.leak_support import PLANTED

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

type UpgradeAnswer = SessionAnswer | RefusalAnswer | BareAnswer
type SpeakAnswer = AudioAnswer | RefusalAnswer | RawPeer
type HealthAnswer = wire.Health | RawPeer

AN_ITEM: Final = "item-1"
A_WAV: Final = b"".join(AudioAnswer().parts)
SECONDS_TO_RETRY: Final = 3
_MARKED_HEADERS: Final = (("X-Marker", PLANTED),)
_PAST_THE_SPEAK_CAP: Final = 9 * 1024 * 1024
_PAST_THE_HEALTH_CAP: Final = 70_000
_JSON: Final = ("Content-Type", wire.JSON_MEDIA_TYPE)


def a_speech_service(*upgrades: UpgradeAnswer) -> FakeSpeechService:
    """The kit's fake; its upgrades answer `upgrades`, else close in order at once."""
    service = FakeSpeechService()
    first, *rest = upgrades or (SessionAnswer(Close()),)
    service.answer_upgrades(first, *rest)
    return service


DRAINING: Final = SessionAnswer(Close(wire.DRAIN_CLOSE_CODE))


def sending(*events: realtime_wire.ServerEvent) -> SessionAnswer:
    """A session that takes `session.update`, says `events`, then closes in order."""
    return SessionAnswer(Say(*events), Close())


def sending_after_the_first_audio(*events: realtime_wire.ServerEvent) -> SessionAnswer:
    """A session that waits for the first audio, says `events`, then closes in order."""
    return SessionAnswer(TakeAudio(1), Say(*events), Close())


def a_service_speaking(answer: SpeakAnswer) -> FakeSpeechService | RawPeer:
    """The service whose speak answers `answer`."""
    if isinstance(answer, RawPeer):
        return answer
    service = a_speech_service()
    service.answer_speech(answer)
    return service


def a_service_with_health(answer: HealthAnswer) -> FakeSpeechService | RawPeer:
    """The service whose health answers `answer`."""
    if isinstance(answer, RawPeer):
        return answer
    service = a_speech_service()
    service.answer_health(answer)
    return service


def a_raw_answer(status: HTTPStatus, body: bytes, *headers: tuple[str, str]) -> RawPeer:
    """An HTTP/1.1 answer of `status` with `body` and `headers`, as it is."""
    lines = [
        f"HTTP/1.1 {status.value} {status.phrase}",
        f"Content-Length: {len(body)}",
        *(f"{name}: {value}" for name, value in headers),
        "",
        "",
    ]
    return RawPeer("\r\n".join(lines).encode() + body)


def a_marked_stream(*events: bytes) -> RawPeer:
    """A whole chunked 200 that answers a speak with these events, as they are."""
    media_type = wire.answer_media_type(wire.ResponseFormat.WAV, wire.StreamFormat.SSE)
    head = (
        f"HTTP/1.1 200 OK\r\nContent-Type: {media_type}\r\n"
        "Transfer-Encoding: chunked\r\n\r\n"
    )
    chunks = b"".join(b"%x\r\n%b\r\n" % (len(event), event) for event in events)
    return RawPeer(head.encode() + chunks + b"0\r\n\r\n")


def _an_unreadable_mark() -> RawPeer:
    """Sound, then a marks event whose time the wire does not allow, then `done`."""
    return a_marked_stream(
        wire.audio_delta_event(A_WAV),
        wire.audio_event(
            wire.AudioEventType.MARKS,
            words=[
                {
                    "text": PLANTED,
                    "start_char": 0,
                    "end_char": 1,
                    "start": -1.0,
                    "end": 0.0,
                }
            ],
        ),
        wire.audio_event(wire.AudioEventType.DONE),
    )


def a_voice_the_instance_does_not_speak() -> wire.VoiceId:
    """A voice of the catalogue that no language of an instance is spoken in."""
    return next(
        voice for voice in wire.VoiceId if voice not in the_speech_voices().values()
    )


def a_health(
    *,
    hearing_ready: bool = True,
    voice_ready: bool = True,
    speaking_ready: bool = True,
    voices_offered: dict[wire.VoiceId, bool] | None = None,
    another_ready_voice: wire.VoiceId | None = None,
) -> wire.Health:
    """A `/health` body; the service offers `voices_offered` or else both configured."""
    if voices_offered is None:
        voices_offered = dict.fromkeys(the_speech_voices().values(), voice_ready)
    offered = health_offering(
        [
            *(voice for voice, ready in voices_offered.items() if ready),
            *([another_ready_voice] if another_ready_voice else []),
        ],
        unready=[voice for voice, ready in voices_offered.items() if not ready],
    )
    return offered.model_copy(
        update={
            "speaking": offered.speaking.model_copy(update={"ready": speaking_ready}),
            "hearing": offered.hearing.model_copy(update={"ready": hearing_ready}),
        }
    )


@contextmanager
def an_origin_of(service: FakeSpeechService | RawPeer) -> Generator[str]:
    """Serve `service` for the block; yield the origin a client reaches it at."""
    if isinstance(service, RawPeer):
        with a_served_origin(service.serving) as origin:
            yield origin
    else:
        with service:
            yield service.origin


def _a_health_body(**changes: object) -> RawPeer:
    document = {**a_health().model_dump(mode="json"), **changes}
    return a_raw_answer(HTTPStatus.OK, json.dumps(document).encode(), _JSON)


def _a_health_body_with_a_voice(**entry_changes: object) -> RawPeer:
    document = a_health().model_dump(mode="json")
    voices = document["speaking"]["voices"]
    for entry in voices.values():
        entry.update(entry_changes)
    return a_raw_answer(HTTPStatus.OK, json.dumps(document).encode(), _JSON)


def _a_cut_health_body() -> RawPeer:
    head = f"HTTP/1.1 200 OK\r\n{_JSON[0]}: {_JSON[1]}\r\nTransfer-Encoding: chunked"
    return RawPeer(f'{head}\r\n\r\nc\r\n{{"speaking":'.encode())


def _past_the_health_cap() -> RawPeer:
    document = a_health().model_dump(mode="json")
    (entry, *_) = document["speaking"]["voices"].values()
    document["speaking"]["voices"]["v" * _PAST_THE_HEALTH_CAP] = entry
    return a_raw_answer(HTTPStatus.OK, json.dumps(document).encode(), _JSON)


def _the_v0_1_shape() -> RawPeer:
    document = {
        "speaking": {"model": "m", "ready": True, "sample_rate": 22050},
        "hearing": {"model": "m", "ready": True},
        "sample_rate": 16000,
        "card_memory_mb": 1,
    }
    return a_raw_answer(HTTPStatus.OK, json.dumps(document).encode(), _JSON)


def a_service_in_its_start_load() -> wire.Health:
    """The service while it loads: no configured voice ready, one other voice ready."""
    return a_health(
        voice_ready=False,
        speaking_ready=False,
        another_ready_voice=a_voice_the_instance_does_not_speak(),
    )


def a_marked_refusal(code: wire.RefusalCode) -> RawPeer:
    """A refusal with the marker as its `message` and in a response header."""
    refusal = wire.refusal(code)
    body = refusal.model_dump(mode="json")
    body["error"]["message"] = PLANTED
    return a_raw_answer(
        refusal.status, json.dumps(body).encode(), _JSON, *_MARKED_HEADERS
    )


def _a_marked_non_json_500() -> RawPeer:
    return a_raw_answer(
        HTTPStatus.INTERNAL_SERVER_ERROR, PLANTED.encode(), *_MARKED_HEADERS
    )


def _past_the_speak_cap() -> AudioAnswer:
    return AudioAnswer(Sentence((*AudioAnswer().parts, bytes(_PAST_THE_SPEAK_CAP))))


AN_UNAVAILABLE_REFUSAL: Final = RefusalAnswer(
    wire.refusal(wire.RefusalCode.UNAVAILABLE)
)
A_CUT_WAV: Final = AudioAnswer(cut=True)
AN_UNAVAILABLE_VOICE: Final = RefusalAnswer(
    wire.refusal(wire.RefusalCode.UNAVAILABLE, "voice")
)

SPEAK_FAILURES: Final[dict[str, SpeakAnswer]] = {
    **{
        code.value: RefusalAnswer(wire.refusal(code))
        for code in wire.RefusalCode
        if code is not wire.RefusalCode.BUSY
    },
    "unavailable-voice": AN_UNAVAILABLE_VOICE,
    "busy-with-a-wait": RefusalAnswer(
        wire.refusal(wire.RefusalCode.BUSY), retry_after_seconds=SECONDS_TO_RETRY
    ),
    "marked-refusal": a_marked_refusal(wire.RefusalCode.FORBIDDEN),
    "non-json-500": _a_marked_non_json_500(),
    "empty-body": AudioAnswer(Sentence(())),
    "cut-body": A_CUT_WAV,
    "past-the-cap": _past_the_speak_cap(),
    "unreadable-mark": _an_unreadable_mark(),
}

UNEXPECTED_HEALTH_STATUS: Final = HTTPStatus.SERVICE_UNAVAILABLE
"""The status the marked non-200 health answer carries."""

HEALTH_FAILURES: Final[dict[str, HealthAnswer]] = {
    "non-200-marked": a_raw_answer(
        UNEXPECTED_HEALTH_STATUS,
        json.dumps({"message": PLANTED}).encode(),
        _JSON,
        *_MARKED_HEADERS,
    ),
    "garbage-marked": a_raw_answer(
        HTTPStatus.OK, PLANTED.encode(), _JSON, *_MARKED_HEADERS
    ),
    "missing-section": _a_health_body(hearing=None),
    "ready-as-text": _a_health_body(hearing={"model": "m", "ready": "true"}),
    "ready-as-number": _a_health_body(hearing={"model": "m", "ready": 1}),
    "sample-rate-as-text": _a_health_body_with_a_voice(sample_rate="1"),
    "past-the-cap": _past_the_health_cap(),
    "cut-body": _a_cut_health_body(),
    "v0.1-shape": _the_v0_1_shape(),
    "voice-absent": a_health(
        voices_offered={a_voice_the_instance_does_not_speak(): True}
    ),
    "service-in-its-start-load": a_service_in_its_start_load(),
}

MALFORMED_PEERS: Final[dict[str, bytes]] = {
    "status-line-not-http": f"NOT-HTTP {PLANTED}\r\n\r\n".encode(),
    "cut-header-block": f"HTTP/1.1 200 OK\r\nX-Marker: {PLANTED}".encode(),
    "marked-status-reason": (
        f"HTTP/1.1 500 {PLANTED}\r\nX-Marker: {PLANTED}\r\n"
        f"Content-Length: {len(PLANTED)}\r\n\r\n{PLANTED}"
    ).encode(),
}


def a_delta(text: str, item: str = AN_ITEM) -> realtime_wire.TranscriptDelta:
    """One delta of the transcript of `item`."""
    return realtime_wire.TranscriptDelta(item_id=item, delta=text)


def a_started(item: str = AN_ITEM) -> realtime_wire.SpeechStarted:
    """A person starts speaking: the item `item` begins."""
    return realtime_wire.SpeechStarted(audio_start_ms=0, item_id=item)


def a_lasting(item: str = AN_ITEM) -> realtime_wire.SpeechSustained:
    """The voice of `item` has lasted the bound."""
    return realtime_wire.SpeechSustained(audio_end_ms=400, item_id=item)


def voices_heard(words_by_item: Mapping[str, str]) -> VoiceChanged:
    """What the talk hears of these lasting voices: each item's words, in order."""
    voices = [
        HeardVoice(item_id=item, text=words) for item, words in words_by_item.items()
    ]
    return VoiceChanged(voices=tuple(voices))


def a_completed(
    text: str,
    item: str = AN_ITEM,
    language: wire.Language = wire.Language.DE,
    traceparent: str | None = None,
) -> realtime_wire.TranscriptCompleted:
    """The completed transcript of `item`."""
    return transcript_completed(
        text, item_id=item, language=language, traceparent=traceparent
    )


def an_error_event() -> realtime_wire.ErrorEvent:
    """The service's `error` event for an unavailable service."""
    return realtime_wire.error_event(wire.RefusalCode.UNAVAILABLE)


def a_failed_item() -> realtime_wire.TranscriptFailed:
    """The failure of the one item, for an unavailable service."""
    return realtime_wire.TranscriptFailed(
        item_id=AN_ITEM, error=realtime_wire.item_failure(wire.RefusalCode.UNAVAILABLE)
    )


def a_marked_error_event() -> realtime_wire.ErrorEvent:
    """An `error` event with the marker as its message."""
    return realtime_wire.ErrorEvent(
        error=realtime_wire.RealtimeError(
            message=PLANTED,
            type="server_error",
            code=wire.RefusalCode.UNAVAILABLE,
            param=None,
            event_id=None,
        )
    )


def a_marked_failed_item() -> realtime_wire.TranscriptFailed:
    """The failure of the one item, with the marker as its message."""
    return realtime_wire.TranscriptFailed(
        item_id=AN_ITEM,
        error=realtime_wire.ItemFailure(
            message=PLANTED, type="server_error", code=wire.RefusalCode.UNAVAILABLE
        ),
    )


def busy_at_the_upgrade() -> RefusalAnswer:
    """The upgrade refused with the wire's `busy` and a wait."""
    return RefusalAnswer(
        wire.refusal(wire.RefusalCode.BUSY), retry_after_seconds=SECONDS_TO_RETRY
    )


def a_marked_busy_at_the_upgrade() -> RawPeer:
    """The wire's `busy` at the upgrade, with the marker in a header."""
    refusal = wire.refusal(wire.RefusalCode.BUSY)
    return a_raw_answer(
        refusal.status,
        refusal.model_dump_json().encode(),
        _JSON,
        *_MARKED_HEADERS,
        (wire.RETRY_AFTER_HEADER, str(SECONDS_TO_RETRY)),
    )


def a_marked_denial(status: HTTPStatus) -> RawPeer:
    """The upgrade denied with `status`, the marker in its body and a header."""
    return a_raw_answer(status, PLANTED.encode(), *_MARKED_HEADERS)
