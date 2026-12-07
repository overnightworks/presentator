"""How a fake speech service ends a hearing, and what the browser shows of it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from fastapi import FastAPI, WebSocket
from speech_client import realtime_wire, wire
from speech_client.relay import HopClose
from speech_client.testing import (
    Close,
    Drop,
    SessionAnswer,
    TakeAudio,
)

from tests.presentator.adapters.support.serving import a_loopback_server
from tests.support.leak_support import PLANTED
from tests.support.speech_answers import (
    AN_ITEM,
    AN_UNAVAILABLE_REFUSAL,
    a_speech_service,
)
from tests.support.speech_drive import SpeechScenario, a_good_gateway

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.presentator.adapters.support.serving import Served
    from tests.support.copresenter_hosts import Gateway
    from tests.support.speech_answers import UpgradeAnswer


def _cut_after_the_first_audio(cut: Close | Drop) -> tuple[UpgradeAnswer, ...]:
    """A session cut after its first audio, and an upgrade the service then refuses."""
    return (
        SessionAnswer(TakeAudio(1), cut),
        AN_UNAVAILABLE_REFUSAL,
    )


def _raw_text_frame_service(text: str) -> Served:
    """A service that, after the first audio, sends `text` as one frame and closes.

    The kit's fake says only frames the wire allows; this remnant of the former
    fake says one it does not, until the kit can.
    """
    app = FastAPI()

    async def realtime(socket_to_browser: WebSocket) -> None:
        await socket_to_browser.accept()
        await socket_to_browser.send_text(
            realtime_wire.SessionCreated(
                session=realtime_wire.TranscriptionSession(type="transcription")
            ).model_dump_json()
        )
        await socket_to_browser.receive()
        await socket_to_browser.receive()
        await socket_to_browser.send_text(text)
        await socket_to_browser.close()

    app.add_api_websocket_route(wire.REALTIME_PATH, realtime)
    return lambda: a_loopback_server(app)


def _marked_frames_the_parser_refuses() -> dict[str, Served]:
    return {
        "unknown-event": _raw_text_frame_service(
            json.dumps({"type": "unknown.event", "event_id": PLANTED})
        ),
        "invalid-payload": _raw_text_frame_service(
            json.dumps(
                {
                    "type": "conversation.item.input_audio_transcription.delta",
                    "event_id": PLANTED,
                    "item_id": AN_ITEM,
                    "delta": [PLANTED],
                }
            )
        ),
        "non-json-frame": _raw_text_frame_service(f"not json at all {PLANTED}"),
    }


@dataclass(frozen=True)
class Ending:
    """How a service ends a hearing, and how the browser's hearing closes.

    `answers` are what the kit's fake answers the upgrades with; a `peer` serves
    instead where the kit's fake cannot.
    """

    close: HopClose
    answers: tuple[UpgradeAnswer, ...] = ()
    peer: Served | None = None

    def scenario(
        self, gateway: Callable[[], Gateway] = a_good_gateway
    ) -> SpeechScenario:
        """The scenario that ends the hearing as this ending does."""
        if self.peer is not None:
            return SpeechScenario(gateway=gateway, peer=self.peer)
        return SpeechScenario(gateway=gateway, service=a_speech_service(*self.answers))


HEARING_ENDS: Final[dict[str, Ending]] = {
    "closes-1000": Ending(
        HopClose.NORMAL, (SessionAnswer(TakeAudio(1), Close(reason=PLANTED)),)
    ),
    **{
        f"closes-{code}": Ending(
            HopClose.SERVICE_FAILED,
            _cut_after_the_first_audio(Close(code, PLANTED)),
        )
        for code in (1009, 1011, 1013)
    },
    "peer-crashes-mid-session": Ending(
        HopClose.SERVICE_FAILED, _cut_after_the_first_audio(Drop())
    ),
    **{
        name: Ending(HopClose.SERVICE_FAILED, peer=peer)
        for name, peer in _marked_frames_the_parser_refuses().items()
    },
}
