"""The talk socket's sounds, and the frames the browser sends up about them.

A sound goes down with an id, and the browser reports how it ended; it also says
which slide its deck shows.
"""

from __future__ import annotations

import asyncio
from base64 import b64encode
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Final, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from presentator.contracts.copresenter import (
    SoundRefusedError,
    UnreadableTalkMessageError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from presentator.contracts.copresenter import Audio


class SoundEnd(StrEnum):
    """How the browser reports a sound it was sent."""

    ENDED = "ended"
    REFUSED = "refused"
    FAILED = "failed"


class PlayedFrame(BaseModel, extra="forbid", strict=True):
    """The browser says how a sound it was sent ended."""

    kind: Literal["played"]
    id: int
    end: SoundEnd


class ShownFrame(BaseModel, extra="forbid", strict=True):
    """The browser says which slide its deck shows."""

    kind: Literal["shown"]
    slide: int = Field(ge=1)


_UpFrame: Final[TypeAdapter[PlayedFrame | ShownFrame]] = TypeAdapter(
    Annotated[PlayedFrame | ShownFrame, Field(discriminator="kind")],
    config={"strict": True},
)


def read_up_frame(text: str) -> PlayedFrame | ShownFrame:
    """The browser's message as a frame; anything else is an unreadable message."""
    try:
        return _UpFrame.validate_json(text)
    except ValidationError:
        raise UnreadableTalkMessageError from None


class TalkSounds:
    """The sounds sent down and the slide moves; the browser's reports end a play."""

    def __init__(
        self,
        send: Callable[[dict[str, object]], None],
        first_output: Callable[[], None],
    ) -> None:
        """Send frames down with this function; report each sound's start."""
        self._send = send
        self._first_output = first_output
        self._last_id = 0
        self._playing: tuple[int, asyncio.Future[SoundEnd]] | None = None

    async def play(self, audio: Audio) -> None:
        """Send the sound down and return when the browser says it ended."""
        self._last_id += 1
        sound = self._last_id
        ended = asyncio.get_running_loop().create_future()
        self._playing = (sound, ended)
        self._first_output()
        self._send(
            {
                "kind": "audio",
                "id": sound,
                "text": audio.text,
                "wav_b64": b64encode(audio.wav).decode("ascii"),
                "ai_generated": True,
            }
        )
        try:
            end = await ended
        except asyncio.CancelledError:
            self._send({"kind": "stop", "id": sound})
            raise
        finally:
            self._playing = None
        if end is not SoundEnd.ENDED:
            raise SoundRefusedError

    def show_slide(self, number: int) -> None:
        """Send the slide the model moved the deck to."""
        self._send({"kind": "slide", "number": number})

    def played(self, sound: int, end: SoundEnd) -> None:
        """The browser reports a sound; one no play waits on is ignored."""
        if self._playing is None:
            return
        waiting, ended = self._playing
        if waiting == sound and not ended.done():
            ended.set_result(end)
