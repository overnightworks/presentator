"""The talk socket's sounds, and what it does with them.

A sound goes down with an id, and the browser reports how it ended; it also says
which slide its deck shows. While a person talks over an answer the server holds
the sound, and the browser reports the place it holds. Times on these frames are
whole milliseconds from the sound's first sample.
"""

from __future__ import annotations

import asyncio
from base64 import b64encode
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Final

from presentator.api.copresenter import finish_tasks
from presentator.api.copresenter_talk_frames import (
    AudioFrame,
    PauseFrame,
    ResumeFrame,
    SlideFrame,
    SoundEnd,
    StopFrame,
)
from presentator.contracts.copresenter import (
    SoundHeld,
    SoundPlayedOut,
    SoundRefusedError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from presentator.api.copresenter import Delay
    from presentator.api.copresenter_talk_frames import DownFrame
    from presentator.contracts.copresenter import SoundPause, SpokenSentence

# How long past the latest moment a held sound may still stop the server waits
# for the browser's place.
PAUSE_REPORT_BOUND_SECONDS: Final = 1.0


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
        send: Callable[[DownFrame], None],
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
            AudioFrame(
                id=sound.id,
                text=sentence.text,
                wav_b64=b64encode(sentence.sound.wav).decode("ascii"),
            )
        )
        try:
            end = await sound.ended
        except asyncio.CancelledError:
            self._send(StopFrame(id=sound.id))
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
            )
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
            self._send(ResumeFrame(id=sound.id, from_start=from_start))

    def show_slide(self, number: int) -> None:
        """Send the slide the model moved the deck to, and tell the talk of it.

        The talk hears the move without waiting for the browser to show it, so
        the next decision does not move the deck again for the same wish.
        """
        self._send(SlideFrame(number=number))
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
