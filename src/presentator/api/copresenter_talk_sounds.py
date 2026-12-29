"""The talk socket's sounds, and the frames about them.

A sound goes down with an id, and the browser reports how it ended; it also says
which slide its deck shows. While a person talks over an answer the server holds
the sound, and the browser reports the place it holds. Times on these frames are
whole milliseconds from the sound's first sample.
"""

from __future__ import annotations

import asyncio
from base64 import b64encode
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Final, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from presentator.api.copresenter import finish_tasks
from presentator.contracts.copresenter import (
    SoundHeld,
    SoundPlayedOut,
    SoundRefusedError,
    UnreadableTalkMessageError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from presentator.api.copresenter import Delay
    from presentator.contracts.copresenter import SoundPause, SpokenSentence

# How long past the latest moment a held sound may still stop the server waits
# for the browser's place.
PAUSE_REPORT_BOUND_SECONDS: Final = 1.0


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


class PausedFrame(BaseModel, extra="forbid", strict=True):
    """The browser holds the sound `id` at `at_ms`, the part of it that played."""

    kind: Literal["paused"]
    id: int
    at_ms: int = Field(ge=0)


class ShownFrame(BaseModel, extra="forbid", strict=True):
    """The browser says which slide its deck shows."""

    kind: Literal["shown"]
    slide: int = Field(ge=1)


class PauseFrame(BaseModel, extra="forbid", frozen=True):
    """Down: hold the sound `id`, so that it can go on or be stopped.

    The browser keeps these rules:

    - A sound that has not started is held at once and reported at `at_ms` 0.
      This wins over playing out.
    - Else, if the place it plays when the pause arrives is `plays_out_from_ms`
      or later, the sound plays to its end and is reported `played`; null means
      it never does.
    - Else it stops at the first of `stops_ms` after the place it plays, or at
      once when there is none, and reports `paused` with the place it holds.
    - While a sound is held it sends no `played`. After a `stop` of a held
      sound, its player is resumed before the next sound plays.
    """

    kind: Literal["pause"] = "pause"
    id: int
    stops_ms: tuple[int, ...]
    plays_out_from_ms: int | None


class ResumeFrame(BaseModel, extra="forbid", frozen=True):
    """Down: go on with the held sound `id`, faded back in.

    It goes on from where it is held, or from the sound's start when
    `from_start`, since no word of it was heard.
    """

    kind: Literal["resume"] = "resume"
    id: int
    from_start: bool


type _UpFrames = PlayedFrame | PausedFrame | ShownFrame

_UpFrame: Final[TypeAdapter[_UpFrames]] = TypeAdapter(
    Annotated[_UpFrames, Field(discriminator="kind")], config={"strict": True}
)


def read_up_frame(text: str) -> _UpFrames:
    """The browser's message as a frame; anything else is an unreadable message."""
    try:
        return _UpFrame.validate_json(text)
    except ValidationError:
        raise UnreadableTalkMessageError from None


@dataclass(slots=True)
class _Sound:
    """The sound sent down last, and what the browser said of it."""

    id: int
    length_ms: int
    ended: asyncio.Future[SoundEnd]
    held: asyncio.Future[int] | None = None
    """The place the pause that waits is told; none while no pause waits."""


class TalkSounds:
    """The sounds sent down and the slide moves; the browser's reports end a play."""

    def __init__(
        self,
        send: Callable[[dict[str, object]], None],
        first_output: Callable[[], None],
        *,
        delay: Delay,
        moved: Callable[[int], None],
    ) -> None:
        """Send frames down with `send`; report each sound's start and slide move."""
        self._send = send
        self._first_output = first_output
        self._delay = delay
        self._moved = moved
        self._last_id = 0
        self._playing: _Sound | None = None

    async def play(self, sentence: SpokenSentence) -> None:
        """Send the sound down and return when the browser says it ended."""
        self._last_id += 1
        sound = _Sound(
            id=self._last_id,
            length_ms=sentence.sound.length_ms,
            ended=asyncio.get_running_loop().create_future(),
        )
        self._playing = sound
        self._first_output()
        self._send(
            {
                "kind": "audio",
                "id": sound.id,
                "text": sentence.text,
                "wav_b64": b64encode(sentence.sound.wav).decode("ascii"),
                "ai_generated": True,
            }
        )
        try:
            end = await sound.ended
        except asyncio.CancelledError:
            self._send({"kind": "stop", "id": sound.id})
            raise
        finally:
            self._playing = None
        if end is not SoundEnd.ENDED:
            raise SoundRefusedError

    async def pause(
        self, *, stops_ms: tuple[int, ...], plays_out_from_ms: int | None
    ) -> SoundPause:
        """Send the pause and return how it came out, bounded by the latest stop."""
        sound = self._playing
        if sound is None:
            return SoundPlayedOut()
        if sound.ended.done():
            return _after_its_end(sound.ended)
        held = sound.held = asyncio.get_running_loop().create_future()
        self._send(
            PauseFrame(
                id=sound.id, stops_ms=stops_ms, plays_out_from_ms=plays_out_from_ms
            ).model_dump(mode="json")
        )
        due_ms = _latest_due_ms(sound.length_ms, stops_ms, plays_out_from_ms)
        bound = asyncio.ensure_future(
            self._delay(due_ms / 1000 + PAUSE_REPORT_BOUND_SECONDS)
        )
        try:
            await asyncio.wait(
                {held, sound.ended, bound}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            sound.held = None
            await finish_tasks((bound,))
        if held.done():
            return SoundHeld(held.result())
        return _after_its_end(sound.ended) if sound.ended.done() else None

    def resume(self, *, from_start: bool) -> None:
        """Send the resume of the held sound; one that ended stays ended."""
        sound = self._playing
        if sound is not None and not sound.ended.done():
            frame = ResumeFrame(id=sound.id, from_start=from_start)
            self._send(frame.model_dump(mode="json"))

    def show_slide(self, number: int) -> None:
        """Send the slide the model moved the deck to, and tell the talk of it.

        The talk hears the move without waiting for the browser to show it, so
        the next decision does not move the deck again for the same wish.
        """
        self._send({"kind": "slide", "number": number})
        self._moved(number)

    def played(self, sound: int, end: SoundEnd) -> None:
        """The browser reports a sound; one no play waits on is ignored."""
        playing = self._playing
        if playing is not None and playing.id == sound and not playing.ended.done():
            playing.ended.set_result(end)

    def paused(self, sound: int, at_ms: int) -> None:
        """The browser reports a held sound; one no pause waits on is ignored."""
        playing = self._playing
        if (
            playing is not None
            and playing.id == sound
            and playing.held is not None
            and not playing.held.done()
        ):
            playing.held.set_result(at_ms)


def _after_its_end(ended: asyncio.Future[SoundEnd]) -> SoundPause:
    """What a pause of a sound that ended tells: only one that played out is known."""
    if ended.cancelled() or ended.result() is not SoundEnd.ENDED:
        return None
    return SoundPlayedOut()


def _latest_due_ms(
    length_ms: int, stops_ms: tuple[int, ...], plays_out_from_ms: int | None
) -> int:
    """The longest a sound may still run after its pause, wherever it plays.

    It runs to the next stop, at most the widest gap between two, or plays out
    what is left from `plays_out_from_ms` on.
    """
    gaps = (later - earlier for earlier, later in pairwise((0, *stops_ms)))
    play_out_ms = 0 if plays_out_from_ms is None else length_ms - plays_out_from_ms
    return max(play_out_ms, 0, *gaps)
