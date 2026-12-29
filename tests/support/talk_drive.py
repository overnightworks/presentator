"""Drives the talk socket through the fake speech service and the fake gateway."""

from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, NoReturn, cast

import pytest
from agents.backend.fake_gateway import FakeGateway, Reply, completion
from logline import StepTimer
from speech_client import wire
from speech_client.testing import Say, SessionAnswer
from starlette.websockets import WebSocketDisconnect

from presentator.contracts.copresenter import (
    BUSY_RETRY_SECONDS,
    CoPresenterUnavailableError,
    RetryAfter,
)
from tests.presentator.application.support.ask_leases import FakeAskTicket
from tests.support.copresenter_hosts import (
    THE_ASKED_DECK,
    RecordingLimiter,
    nothing_happens,
)
from tests.support.deck_text_support import FakeDeckTexts
from tests.support.lobby import A_TALK_SOCKET_ADDRESS
from tests.support.speech_answers import (
    a_completed,
    a_delta,
    a_lasting,
    a_speech_service,
    a_started,
)
from tests.support.speech_drive import (
    FIRST_AUDIO,
    ORIGIN,
    THREAD_WAIT_SECONDS,
    SpeechScenario,
    a_speech_instance,
    client_events,
    the_session_of,
    wait_for,
    wait_for_client_events,
)
from tests.support.talk_support import A_DECK

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from speech_client.testing import ServedSession
    from starlette.testclient import WebSocketTestSession

    from tests.support.speech_drive import SpeechInstance
    from tests.support.talk_support import Hosts

TALK: Final = f"{A_TALK_SOCKET_ADDRESS}/copresenter/talk"
A_LINE: Final = "Hallo zusammen."
SENTENCES: Final = ("Erster Satz.", "Zweiter Satz.")
TWO_SENTENCES: Final = " ".join(SENTENCES)
THE_TALK_OVER: Final = "talk-over"


class UnavailableLimiter(RecordingLimiter):
    """The ask lease whose store does not answer."""

    async def admit(self, session_id: str) -> RetryAfter:
        """Raise: the store is down."""
        raise CoPresenterUnavailableError


class BrokenLimiter(RecordingLimiter):
    """The ask lease that fails in a way nothing expects."""

    async def admit(self, session_id: str) -> RetryAfter:
        """Raise: the lease is broken."""
        message = f"the lease of {session_id} is broken"
        raise RuntimeError(message)


class _FreedSessions(list[str]):
    """The sessions whose lease was freed; adding one tells the test thread."""

    def __init__(self, told: threading.Event) -> None:
        super().__init__()
        self._told = told

    def append(self, session_id: str, /) -> None:
        super().append(session_id)
        self._told.set()


class SignalledLimiter(RecordingLimiter):
    """The ask lease that tells the test thread when a ticket was freed."""

    def __init__(self) -> None:
        """Start with nothing freed."""
        super().__init__()
        self.freed_once = threading.Event()
        self.freed = _FreedSessions(self.freed_once)


class HeldByAnotherPod(RecordingLimiter):
    """The ask lease whose first session is held by a ticket of another pod."""

    async def admit(self, session_id: str) -> FakeAskTicket | RetryAfter:
        """Take the session's ticket for the other pod, and refuse the caller."""
        admitted = await super().admit(session_id)
        if isinstance(admitted, RetryAfter):
            return admitted
        return RetryAfter(BUSY_RETRY_SECONDS)


_LEASE_LOG: Final = logging.getLogger("tandem.test")


class _TracedTicket:
    """A ticket whose release writes a line, as the shared lease's does."""

    def __init__(self, inner: FakeAskTicket) -> None:
        self._inner = inner

    async def release(self) -> None:
        """Write the release line, then free the session."""
        StepTimer("slot_release.ended", _LEASE_LOG).end()
        await self._inner.release()


class TracedLimiter(SignalledLimiter):
    """The ask lease that writes a line at each take and each release."""

    async def admit(self, session_id: str) -> FakeAskTicket | RetryAfter:
        """Write the take line, then take the session."""
        StepTimer("slot_take.ended", _LEASE_LOG).end()
        admitted = await super().admit(session_id)
        if isinstance(admitted, RetryAfter):
            return admitted
        # The lease asks its ticket only to release.
        return cast("FakeAskTicket", _TracedTicket(admitted))


@dataclass(kw_only=True)
class Talking:
    """One open talk socket and the service's session with it."""

    socket: WebSocketTestSession
    session: ServedSession
    instance: SpeechInstance

    def say(
        self,
        text: str = A_LINE,
        *,
        language: wire.Language = wire.Language.DE,
        traceparent: str | None = None,
    ) -> None:
        """The person finishes a line; the service tells the hearing."""
        self.session.play(
            Say(a_completed(text, language=language, traceparent=traceparent))
        )

    def talks_over(self, item: str = THE_TALK_OVER) -> None:
        """A person's voice starts and lasts: the item `item`."""
        self.session.play(Say(a_started(item), a_lasting(item)))

    def says_over(self, text: str, item: str = THE_TALK_OVER) -> None:
        """The voice of `item` says `text` and ends; with none, it said nothing."""
        heard = (a_delta(text, item),) if text else ()
        self.session.play(Say(*heard, a_completed(text, item)))

    def paused(self, sound: object, at_ms: int) -> None:
        """The browser holds this sound at this place."""
        self.up({"kind": "paused", "id": sound, "at_ms": at_ms})

    def frame(self) -> dict[str, object]:
        """The next frame down."""
        return self.socket.receive_json()

    def until(self, kind: str) -> list[dict[str, object]]:
        """The frames down up to and including the first of this kind."""
        frames = [self.frame()]
        while frames[-1]["kind"] != kind:
            frames.append(self.frame())
        return frames

    def next_sound(self) -> dict[str, object]:
        """The next sound sent down."""
        return self.until("audio")[-1]

    def played(self, sound: object, end: str = "ended") -> None:
        """The browser says how a sound ended."""
        self.up({"kind": "played", "id": sound, "end": end})

    def play_through(self) -> dict[str, object]:
        """Take the next sound and play it to its end."""
        sound = self.next_sound()
        self.played(sound["id"])
        return sound

    def shown(self, slide: int) -> None:
        """The browser shows this slide."""
        self.up({"kind": "shown", "slide": slide})

    @property
    def session_id(self) -> str:
        """The session this talk is signed in by, as the lease saw it."""
        return self.instance.limiter.session_ids[0]

    def until_closed(self) -> int:
        """Take the frames down until the socket closes; the code it closed with."""
        return self.frames_until_closed()[1]

    def frames_until_closed(self) -> tuple[list[dict[str, object]], int]:
        """The frames down until the socket closes, and the code it closed with."""
        frames: list[dict[str, object]] = []
        with pytest.raises(WebSocketDisconnect) as closed:
            self._frames_forever(frames)
        return frames, closed.value.code

    def _frames_forever(self, frames: list[dict[str, object]]) -> NoReturn:
        while True:
            frames.append(self.frame())

    def stop(self) -> None:
        """The pod begins to stop; the talk notices at its next poll."""
        self.instance.stopping.begin()
        self.instance.deadline.release_check()

    def past_the_drain_limit(self) -> None:
        """The drain's limit passes on the instance's clock."""
        self.instance.deadline.release(self.instance.drain_seconds)

    def until_freed(self) -> None:
        """Return once the talk freed the session's lease.

        The test client cancels a route that is still running when its socket is
        left, so what a talk does after a decision or a leave is seen by waiting here.
        """
        limiter = self.instance.limiter
        assert isinstance(limiter, SignalledLimiter)
        assert limiter.freed_once.wait(THREAD_WAIT_SECONDS), (
            "the talk never freed its lease"
        )

    def leave(self) -> None:
        """The browser leaves in order; the call returns once the lease is free."""
        self.socket.close()
        self.until_freed()

    def ask(self) -> int:
        """The status of a question this person's browser asks over HTTP."""
        return self.instance.talk.post(
            "/copresenter/ask", json=THE_ASKED_DECK
        ).status_code

    def up(self, frame: object) -> None:
        """Send a message up, as written."""
        self.up_text(json.dumps(frame))

    def up_text(self, text: str) -> None:
        """Send this text up as the browser's message."""
        self.socket.send_text(text)

    def microphone(self, sound: bytes = b"sound!") -> None:
        """Send a binary frame up; the messages before it are read once this returns."""
        service = self.instance.service
        before = len(client_events(service))
        self.socket.send_bytes(sound)
        wait_for(lambda: len(client_events(service)) > before)


@contextmanager
def a_talk(
    *replies: Reply,
    deck: str = A_DECK,
    limiter: Callable[[], RecordingLimiter] = SignalledLimiter,
    arrange: Callable[[Hosts], None] = nothing_happens,
    hearing_fails_on_line: int | None = None,
    hearing_seconds: tuple[float, float] | None = None,
) -> Generator[Talking]:
    """A signed-in person's open talk about a deck, the service connected.

    The gateway gives these replies, the last one repeating.
    """
    service = a_speech_service(SessionAnswer())
    scenario = SpeechScenario(
        service=service,
        gateway=lambda: FakeGateway(*(replies or (completion(TWO_SENTENCES),))),
        limiter=limiter,
        arrange=arrange,
        hearing_fails_on_line=hearing_fails_on_line,
        hearing_seconds=hearing_seconds,
    )
    with (
        a_speech_instance(scenario) as instance,
        instance.talk.websocket_connect(
            f"{TALK}?deck={deck}&language=de", headers=ORIGIN
        ) as socket,
    ):
        socket.send_bytes(FIRST_AUDIO)
        wait_for_client_events(service, 2)
        yield Talking(socket=socket, session=the_session_of(service), instance=instance)


def last_lines_of(talking: Talking) -> list[str]:
    """The last line each request the gateway got carries, in order."""
    return [lines_in(request)[-1]["text"] for request in requests_of(talking)]


def requests_of(talking: Talking) -> list[dict[str, Any]]:
    """The bodies of the requests the gateway got, in order."""
    gateway = cast("FakeGateway", talking.instance.gateway)
    return [json.loads(request.content) for request in gateway.requests]


def system_text_of(body: dict[str, Any]) -> str:
    """What the model is told before the talk: its prompt, the protocol and the deck."""
    return body["messages"][0]["content"]


def lines_in(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The lines of the request's last user message, as the model reads them."""
    return [json.loads(line) for line in body["messages"][-1]["content"].splitlines()]


def closed_at_open(url: str, *, texts: FakeDeckTexts | None = None) -> tuple[int, int]:
    """The close code of a talk refused at open, and the gateway's request count.

    The hearing stays open, so only the route's own refusal can end the talk.
    """
    service = a_speech_service(SessionAnswer(opens=False))
    scenario = SpeechScenario(
        service=service,
        gateway=lambda: FakeGateway(completion(TWO_SENTENCES)),
        texts=texts or FakeDeckTexts(),
    )
    with (
        a_speech_instance(scenario) as instance,
        pytest.raises(WebSocketDisconnect) as closed,
        instance.talk.websocket_connect(url, headers=ORIGIN) as socket,
    ):
        socket.receive_json()
    return closed.value.code, len(cast("FakeGateway", instance.gateway).requests)
