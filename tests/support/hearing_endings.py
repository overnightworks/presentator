"""How a fake speech service ends a hearing, and what the browser shows of it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from speech_client.relay import HopClose
from speech_client.testing import (
    Close,
    Drop,
    SayText,
    SessionAnswer,
    TakeAudio,
)

from tests.support.leak_support import PLANTED
from tests.support.speech_answers import (
    AN_ITEM,
    AN_UNAVAILABLE_REFUSAL,
    a_speech_service,
)
from tests.support.speech_drive import SpeechScenario, a_good_gateway

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.support.copresenter_hosts import Gateway
    from tests.support.speech_answers import UpgradeAnswer


def _cut_after_the_first_audio(cut: Close | Drop) -> tuple[UpgradeAnswer, ...]:
    """A session cut after its first audio, and an upgrade the service then refuses."""
    return (
        SessionAnswer(TakeAudio(1), cut),
        AN_UNAVAILABLE_REFUSAL,
    )


def _says_text_then_closes(text: str) -> tuple[UpgradeAnswer, ...]:
    """A session that, after the first audio, says `text` as one frame and closes."""
    return (SessionAnswer(TakeAudio(1), SayText(text), Close()),)


def _marked_frames_the_parser_refuses() -> dict[str, tuple[UpgradeAnswer, ...]]:
    return {
        "unknown-event": _says_text_then_closes(
            json.dumps({"type": "unknown.event", "event_id": PLANTED})
        ),
        "invalid-payload": _says_text_then_closes(
            json.dumps(
                {
                    "type": "conversation.item.input_audio_transcription.delta",
                    "event_id": PLANTED,
                    "item_id": AN_ITEM,
                    "delta": [PLANTED],
                }
            )
        ),
        "non-json-frame": _says_text_then_closes(f"not json at all {PLANTED}"),
    }


@dataclass(frozen=True)
class Ending:
    """How a service ends a hearing, and how the browser's hearing closes.

    `answers` are what the kit's fake answers the upgrades with.
    """

    close: HopClose
    answers: tuple[UpgradeAnswer, ...] = ()

    def scenario(
        self, gateway: Callable[[], Gateway] = a_good_gateway
    ) -> SpeechScenario:
        """The scenario that ends the hearing as this ending does."""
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
        name: Ending(HopClose.SERVICE_FAILED, answers)
        for name, answers in _marked_frames_the_parser_refuses().items()
    },
}
