"""Every frame of the talk socket, up and down.

The overlay's `talk-frames.ts` is generated from these models, their docstrings
included; a changed frame regenerates it. Run as a module, this prints the
OpenAPI document `openapi-typescript` turns into that file. Times on the frames
of a sound are whole milliseconds from its first sample.
"""

from __future__ import annotations

import json
import sys
from enum import StrEnum
from typing import Annotated, Final, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from pydantic.config import JsonDict
from pydantic.json_schema import SkipJsonSchema

from presentator.api.copresenter import GENERIC_ANSWER_FAILURE
from presentator.contracts.copresenter import (
    AnswerStopReason,
    UnreadableTalkMessageError,
)
from presentator.contracts.words import Language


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


type UpFrame = Annotated[
    PlayedFrame | PausedFrame | ShownFrame, Field(discriminator="kind")
]

_UP_FRAME: Final[TypeAdapter[UpFrame]] = TypeAdapter(UpFrame, config={"strict": True})


def read_up_frame(text: str) -> UpFrame:
    """The browser's message as a frame; anything else is an unreadable message."""
    try:
        return _UP_FRAME.validate_json(text)
    except ValidationError:
        raise UnreadableTalkMessageError from None


class HeardFrame(BaseModel, extra="forbid", frozen=True):
    """Down: what the hearing heard; only a final line names its language."""

    kind: Literal["heard"] = "heard"
    text: str
    final: bool
    language: Language | None


class AudioFrame(BaseModel, extra="forbid", frozen=True):
    """Down: the sound `id` of one sentence of the answer."""

    kind: Literal["audio"] = "audio"
    id: int
    text: str
    wav_b64: str
    ai_generated: Literal[True] = True


class StopFrame(BaseModel, extra="forbid", frozen=True):
    """Down: the sound `id` is cut; it is not played on."""

    kind: Literal["stop"] = "stop"
    id: int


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
    - While a sound is held it sends no `played`, unless decoding it fails then:
      that is the held sound's one `played`, `failed`. After a `stop` of a held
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


class SlideFrame(BaseModel, extra="forbid", frozen=True):
    """Down: show this slide."""

    kind: Literal["slide"] = "slide"
    number: int


def _absent(value: object) -> bool:
    return value is None


def _without_default(schema: JsonDict) -> None:
    del schema["default"]


class ErrorFrame(BaseModel, extra="forbid", frozen=True):
    """Down: the answer stopped or failed.

    A `reason` or a `retry_after_s` there is none of is left out, never null.
    """

    kind: Literal["error"] = "error"
    message: str = GENERIC_ANSWER_FAILURE
    reason: AnswerStopReason | SkipJsonSchema[None] = Field(
        default=None, exclude_if=_absent, json_schema_extra=_without_default
    )
    retry_after_s: int | SkipJsonSchema[None] = Field(
        default=None, exclude_if=_absent, json_schema_extra=_without_default
    )


type DownFrame = Annotated[
    HeardFrame
    | AudioFrame
    | StopFrame
    | PauseFrame
    | ResumeFrame
    | SlideFrame
    | ErrorFrame,
    Field(discriminator="kind"),
]


def _print_document() -> None:
    _, schemas = TypeAdapter.json_schemas(
        [
            ("up", "validation", _UP_FRAME),
            ("down", "serialization", TypeAdapter(DownFrame)),
        ],
        ref_template="#/components/schemas/{model}",
    )
    document = {
        "openapi": "3.1.0",
        "info": {"title": "The talk socket's frames", "version": "1"},
        "paths": {},
        "components": {"schemas": schemas["$defs"]},
    }
    sys.stdout.write(json.dumps(document))


if __name__ == "__main__":
    _print_document()
