"""The answerer over the gateway: the request it builds and how every stop ends."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from contextlib import aclosing
from typing import TYPE_CHECKING

import httpx2
import pytest
from agents.agent_file import load_agent
from agents.backend import TurnStopKind, TurnStopped
from agents.backend.fake_gateway import (
    FakeGateway,
    Reply,
    completion,
    tool_call,
    tool_round,
)
from agents.turn import (
    FailureCode,
    Principal,
    RejectionCode,
    StopOutcome,
    TurnMessage,
    TurnRole,
    person_fingerprint,
)
from agents.turn_events import (
    AssistantTextEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from logline import unit_trace

from presentator.agent.backend import (
    COPRESENTER_AGENT_FILE,
    SHOW_SLIDE,
    GatewayAnswerer,
    GatewayBackend,
    copresenter_gateway,
    turn_person,
)
from presentator.agent.voice_loop import LeasedBackend, TalkLease
from presentator.contracts.copresenter import (
    AskingPerson,
    BudgetSpentError,
    CoPresenterUnavailableError,
    GatewayBusyError,
    NotEnabledError,
    ShowSlide,
)
from presentator.contracts.models import Role
from tests.presentator.agent.support.driving import on_an_event_loop
from tests.presentator.agent.support.transports import RefusingTransport
from tests.presentator.application.support.ask_leases import FakeAskLimiter
from tests.presentator.application.support.fakes import FrozenClock
from tests.support.instance_settings import (
    A_GATEWAY_KEY,
    A_GATEWAY_KEY_FILE,
    an_agent_config,
)
from tests.support.leak_support import everything_shown
from tests.support.lobby import AN_API_GROUP, AN_ISSUER, NOW, a_relying_party
from tests.support.log_lines import LoggedText, LogLine, events_of, json_logged

pytestmark = pytest.mark.integration

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from agents.agent_file import TurnRequest
    from agents.backend import TurnEvent, TurnPerson
    from agents.tools import JsonObject

    from presentator.contracts.copresenter import Audio

LOGGER = "presentator.agent.backend"
# The fixed vector of agents' docs/wire.md for this issuer and subject.
WIRE_VECTOR = "fp-2db44d96ffdef38f9e1cbfe73e9cf248fb66955b894846b34843a2d3a849d764"
AN_ISSUER_OF_THE_VECTOR = "https://issuer.example"
THE_QUESTION = "Was steht auf Folie zwei?"
A_TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def a_person(*, groups: frozenset[str] = frozenset({AN_API_GROUP})) -> AskingPerson:
    return AskingPerson(subject="subject-1", role=Role.ADMIN, groups=groups)


def answerer_over(
    transport: httpx2.AsyncBaseTransport, *, issuer: str = AN_ISSUER
) -> GatewayAnswerer:
    relying_party = a_relying_party(FrozenClock(instant=NOW), issuer=issuer)
    return GatewayAnswerer(
        copresenter_gateway(an_agent_config(), transport=transport), relying_party
    )


def answerer_on_a_ticking_clock(
    transport: httpx2.AsyncBaseTransport,
) -> GatewayAnswerer:
    """An answerer whose run clock reads one second more at every look."""
    seconds = itertools.count()
    return GatewayAnswerer(
        GatewayBackend(an_agent_config(), tools=[SHOW_SLIDE], transport=transport),
        a_relying_party(FrozenClock(instant=NOW), issuer=AN_ISSUER),
        monotonic=lambda: float(next(seconds)),
    )


async def answered(
    answerer: GatewayAnswerer, person: AskingPerson | None = None
) -> list[str | ShowSlide]:
    async with answerer.answer(
        message=THE_QUESTION, person=person or a_person()
    ) as events:
        return [event async for event in events]


async def spoken_to(
    answerer: GatewayAnswerer, message: str, person: AskingPerson | None = None
) -> str:
    async with answerer.answer(message=message, person=person or a_person()) as texts:
        return "".join([text async for text in texts if isinstance(text, str)])


async def spoken(answerer: GatewayAnswerer, person: AskingPerson | None = None) -> str:
    return await spoken_to(answerer, THE_QUESTION, person)


def body_of(gateway: FakeGateway) -> dict[str, object]:
    (request,) = gateway.requests
    return json.loads(request.content)


@on_an_event_loop
async def test_the_request_names_the_agent_files_model_the_words_and_the_key() -> None:
    """CP-1, CP-5: model, bearer, messages and the one tool; no issuer or subject."""
    gateway = FakeGateway(completion("Eine Antwort."))

    answered = await spoken(answerer_over(gateway))

    (request,) = gateway.requests
    body = body_of(gateway)
    tools = json.loads(request.content)["tools"]
    agent = load_agent(COPRESENTER_AGENT_FILE, [SHOW_SLIDE.declaration])
    assert answered == "Eine Antwort."
    assert body["model"] == agent.model
    assert [tool["function"]["name"] for tool in tools] == ["show_slide"]
    assert THE_QUESTION in json.dumps(body["messages"], ensure_ascii=False)
    assert request.headers["authorization"] == (
        f"Bearer {A_GATEWAY_KEY_FILE.read_text(encoding='utf-8').strip()}"
    )
    assert body["user"] == person_fingerprint(Principal(iss=AN_ISSUER, sub="subject-1"))
    for identity in (AN_ISSUER, "subject-1"):
        assert identity not in json.dumps(body, ensure_ascii=False)


def test_the_answers_deadline_is_the_agent_files_duration() -> None:
    agent = load_agent(COPRESENTER_AGENT_FILE, [SHOW_SLIDE.declaration])

    assert answerer_over(FakeGateway(completion("Ja."))).deadline_seconds == (
        agent.max_duration_seconds
    )


@on_an_event_loop
async def test_the_person_goes_out_as_the_wire_vector_with_the_issuer_as_held() -> None:
    """The vector of docs/wire.md, and another one for a trailing slash."""
    plain = FakeGateway(completion("Ja."))
    slashed = FakeGateway(completion("Ja."))

    await spoken(answerer_over(plain, issuer=AN_ISSUER_OF_THE_VECTOR))
    await spoken(answerer_over(slashed, issuer=f"{AN_ISSUER_OF_THE_VECTOR}/"))

    assert body_of(plain)["user"] == WIRE_VECTOR
    assert body_of(slashed)["user"] != WIRE_VECTOR


@on_an_event_loop
async def test_a_person_outside_the_api_group_is_not_enabled_and_no_call_is_made() -> (
    None
):
    """CP-3: the client admits only a member of the API group."""
    gateway = FakeGateway(completion("Nie."))

    answerer = answerer_over(gateway)
    outsider = a_person(groups=frozenset({"/other"}))

    with pytest.raises(NotEnabledError):
        await spoken(answerer, outsider)

    assert gateway.requests == []


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(Reply(401), id="401"),
        pytest.param(Reply(403), id="403"),
        pytest.param(Reply(422), id="422-without-a-budget-error"),
        pytest.param(Reply(500), id="500"),
        pytest.param(Reply(200, body=b"not json"), id="malformed-reply"),
        pytest.param(completion(""), id="no-words"),
    ],
)
@on_an_event_loop
async def test_every_other_gateway_refusal_ends_as_the_plain_unavailable_error(
    reply: Reply,
) -> None:
    """No reason reaches the overlay beyond a busy gateway and a spent budget."""
    answerer = answerer_over(FakeGateway(reply))

    with pytest.raises(CoPresenterUnavailableError) as stopped:
        await spoken(answerer)

    assert type(stopped.value) is CoPresenterUnavailableError
    assert (stopped.value.__cause__, stopped.value.__context__) == (None, None)


@on_an_event_loop
async def test_a_refused_connection_ends_as_the_plain_unavailable_error() -> None:
    """The refusing transport."""
    refusing = RefusingTransport()

    answerer = answerer_over(refusing)

    with pytest.raises(CoPresenterUnavailableError):
        await spoken(answerer)

    assert len(refusing.requests) == 1


class EchoingTransport(httpx2.MockTransport):
    """Fails every request with an error text that repeats these words."""

    def __init__(self, words: str) -> None:
        """Remember `words` for the error text."""
        super().__init__(self._fail)
        self._words = words

    async def _fail(self, request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(self._words, request=request)


@pytest.mark.parametrize("through", ["reply", "transport-error"])
@on_an_event_loop
async def test_what_the_gateway_echoes_reaches_no_exception_text_or_log_record(
    through: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The key, token, subject, groups and question stay out of errors."""
    caplog.set_level(logging.DEBUG)
    persons_bearer_marker = "person-token-MARKER"
    person = AskingPerson(
        subject="subject-MARKER",
        role=Role.ADMIN,
        groups=frozenset({AN_API_GROUP, "/group-MARKER"}),
    )
    echoed = (
        f"{A_GATEWAY_KEY} {persons_bearer_marker} {person.subject} /group-MARKER "
        f"{THE_QUESTION}"
    )
    transport: httpx2.AsyncBaseTransport = (
        FakeGateway(Reply(500, body=echoed.encode()))
        if through == "reply"
        else EchoingTransport(echoed)
    )

    answerer = answerer_over(transport)

    with pytest.raises(CoPresenterUnavailableError) as stopped:
        await spoken(answerer, person)

    shown = everything_shown(caplog.records, errors=[stopped.value])
    for marker in (
        A_GATEWAY_KEY,
        persons_bearer_marker,
        person.subject,
        "/group-MARKER",
        THE_QUESTION,
    ):
        assert marker not in shown


@on_an_event_loop
async def test_a_request_over_the_clients_bound_ends_unavailable() -> None:
    """The client sends nothing it judges too large."""
    gateway = FakeGateway(completion("Nie."))

    answering = answerer_over(gateway).answer(
        message="x" * 5_000_000, person=a_person()
    )

    with pytest.raises(CoPresenterUnavailableError):
        async with answering as texts:
            _ = [text async for text in texts]

    assert gateway.requests == []


def the_stop_line(logged: LoggedText) -> LogLine:
    """The one `gateway_turn.stopped` line, the only line of the backend's logger."""
    (line,) = [one for one in logged.lines if one["logger"] == LOGGER]
    assert line["event"] == "gateway_turn.stopped"
    return line


@on_an_event_loop
async def test_a_question_that_is_not_valid_unicode_ends_unavailable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The request is refused before it is built, and logged as a failed stop."""
    gateway = FakeGateway(completion("Nie."))

    answering = answerer_over(gateway).answer(message="\ud800", person=a_person())

    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        async with answering as texts:
            _ = [text async for text in texts]

    assert gateway.requests == []
    line = the_stop_line(logged)
    assert (line["outcome"], line["reason"], line["stop_outcome"]) == (
        "failed",
        "request_invalid",
        "unavailable",
    )


class ScriptedBackend:
    """A backend that streams these events and then ends the turn with its stop."""

    def __init__(
        self, events: tuple[TurnEvent, ...] = (), stop: Exception | None = None
    ) -> None:
        """Stream `events`, then raise `stop` unless there is none."""
        self._events = events
        self._stop = stop

    async def run(
        self, request: TurnRequest, person: TurnPerson
    ) -> AsyncGenerator[TurnEvent]:
        del request, person
        for event in self._events:
            yield event
        if self._stop is not None:
            raise self._stop


ALL_STOPS = [
    *((TurnStopKind.REFUSED, code) for code in RejectionCode),
    *((TurnStopKind.FAILED, code) for code in FailureCode),
]


WORDED_BY_OUTCOME = {
    StopOutcome.NOT_ENABLED: NotEnabledError,
    StopOutcome.BUSY: GatewayBusyError,
    StopOutcome.BUDGET_SPENT: BudgetSpentError,
    StopOutcome.UNAVAILABLE: CoPresenterUnavailableError,
}


@pytest.mark.parametrize(("kind", "code"), ALL_STOPS)
@on_an_event_loop
async def test_a_stop_is_worded_by_its_outcome_alone(
    kind: TurnStopKind,
    code: RejectionCode | FailureCode,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every kind and code of a stop ends in the wording of its outcome, logged."""
    stop = TurnStopped(kind, code, retry_after_s=7, detail="closed")
    answerer = GatewayAnswerer(
        ScriptedBackend(stop=stop), a_relying_party(FrozenClock(instant=NOW))
    )

    with (
        json_logged(capsys) as logged,
        pytest.raises(CoPresenterUnavailableError) as stopped,
    ):
        await spoken(answerer)

    assert type(stopped.value) is WORDED_BY_OUTCOME[stop.outcome]
    line = the_stop_line(logged)
    assert (
        line["outcome"],
        line["reason"],
        line["stop_outcome"],
        line["detail"],
        line["retry_after_s"],
    ) == (kind.value, code.value, stop.outcome.value, stop.detail, stop.retry_after_s)


async def stop_line_fields(
    message: str, stop: TurnStopped | None, capsys: pytest.CaptureFixture[str]
) -> set[str]:
    """The field names of the stop line one spoken message ends in."""
    answerer = GatewayAnswerer(
        ScriptedBackend(stop=stop), a_relying_party(FrozenClock(instant=NOW))
    )
    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        await spoken_to(answerer, message)
    return set(the_stop_line(logged).keys())


@pytest.mark.parametrize(("kind", "code"), ALL_STOPS)
@on_an_event_loop
async def test_every_stop_line_carries_the_fields_of_a_refused_request(
    kind: TurnStopKind,
    code: RejectionCode | FailureCode,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A stop by any reason writes exactly the fields a request_invalid stop writes."""
    refused_request = await stop_line_fields("\ud800", None, capsys)

    stopped = await stop_line_fields(THE_QUESTION, TurnStopped(kind, code), capsys)

    assert stopped == refused_request


@pytest.mark.parametrize(
    ("reply", "wait"),
    [
        pytest.param(Reply(429, {"retry-after": "7"}), 7, id="429-with-a-wait"),
        pytest.param(Reply(429), None, id="429-without-a-wait"),
    ],
)
@on_an_event_loop
async def test_a_busy_gateway_stop_carries_the_wait_it_names(
    reply: Reply, wait: int | None
) -> None:
    """The wait the gateway names, or none, travels with the busy stop."""
    answerer = answerer_over(FakeGateway(reply))

    with pytest.raises(GatewayBusyError) as stopped:
        await spoken(answerer)

    assert stopped.value.retry_after_s == wait
    assert (stopped.value.__cause__, stopped.value.__context__) == (None, None)


@on_an_event_loop
async def test_a_refusal_logs_its_closed_values_and_no_run_summary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The gateway's busy refusal is one stop line with its wait, and nothing else."""
    answerer = answerer_over(FakeGateway(Reply(429, {"retry-after": "7"})))

    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        await spoken(answerer)

    line = the_stop_line(logged)
    assert (line["outcome"], line["stop_outcome"], line["retry_after_s"]) == (
        "refused",
        "busy",
        7,
    )


def the_run_line(logged: LoggedText) -> LogLine:
    (line,) = [one for one in logged.lines if one["event"] == "gateway_run.ended"]
    return line


@on_an_event_loop
async def test_a_run_logs_one_literal_event_counting_its_event_types_and_no_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The summary counts what happened in fields, never what was said."""
    with json_logged(capsys) as logged:
        await spoken(answerer_over(FakeGateway(completion("Geheime Worte."))))

    line = the_run_line(logged)
    assert (
        line["assistant_text_events"],
        line["tool_call_events"],
        line["tool_result_events"],
        line["final_events"],
        line["move_ms"],
    ) == (1, 0, 0, 1, None)
    assert isinstance(line["duration_ms"], int | float)
    assert "end_ms" not in line
    assert "Geheime" not in logged.text
    assert THE_QUESTION not in logged.text


@on_an_event_loop
async def test_a_run_line_is_the_span_of_the_run_in_its_trace_and_ends_ok(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The line names the run's own span under the span it ran in."""
    with json_logged(capsys) as logged, unit_trace(A_TRACEPARENT):
        await spoken(answerer_over(FakeGateway(completion("Hallo."))))

    line = the_run_line(logged)
    assert line["outcome"] == "ok"
    assert line["trace_id"] == A_TRACEPARENT.split("-")[1]
    assert line["parent_span_id"] == A_TRACEPARENT.split("-")[2]
    assert line["span_id"] not in (None, line["parent_span_id"])


@pytest.mark.parametrize(("kind", "code"), ALL_STOPS)
@on_an_event_loop
async def test_a_run_a_stop_ended_after_an_event_says_the_stops_outcome_and_reason(
    kind: TurnStopKind,
    code: RejectionCode | FailureCode,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The run line matches the stop line and is never a second error."""
    answerer = GatewayAnswerer(
        ScriptedBackend((AssistantTextEvent(text="Hallo."),), TurnStopped(kind, code)),
        a_relying_party(FrozenClock(instant=NOW)),
    )

    with json_logged(capsys) as logged, pytest.raises(CoPresenterUnavailableError):
        await spoken(answerer)

    run = the_run_line(logged)
    (stop,) = events_of(logged, "gateway_turn.stopped")
    assert (run["outcome"], run["reason"]) == (stop["outcome"], stop["reason"])
    assert run["level"] != "error"
    assert run["assistant_text_events"] == 1


class _SilentBrowser:
    """A talk's browser that plays nothing and shows nothing."""

    async def play(self, audio: Audio) -> None:
        del audio

    def show_slide(self, number: int) -> None:
        del number


async def _talked_through(backend: ScriptedBackend) -> None:
    lease = TalkLease(FakeAskLimiter(), "a-session")
    leased = LeasedBackend(backend, lease, _SilentBrowser())
    request = load_agent(COPRESENTER_AGENT_FILE, [SHOW_SLIDE.declaration]).request(
        [TurnMessage(role=TurnRole.USER, text=THE_QUESTION)]
    )
    person = turn_person(
        a_relying_party(FrozenClock(instant=NOW)),
        subject="subject-1",
        role=Role.USER,
        groups=_no_groups,
    )
    async with aclosing(leased.run(request, person)) as events:
        _ = [event async for event in events]


async def _no_groups() -> frozenset[str]:
    return frozenset()


@pytest.mark.parametrize(("kind", "code"), ALL_STOPS)
@on_an_event_loop
async def test_a_talk_run_a_stop_ended_after_an_event_matches_the_stop_line(
    kind: TurnStopKind,
    code: RejectionCode | FailureCode,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The talk loop's run line matches its stop line."""
    backend = ScriptedBackend(
        (AssistantTextEvent(text="Hallo."),), TurnStopped(kind, code)
    )

    with json_logged(capsys) as logged, pytest.raises(TurnStopped):
        await _talked_through(backend)

    run = the_run_line(logged)
    (stop,) = events_of(logged, "gateway_turn.stopped")
    assert (run["outcome"], run["reason"]) == (stop["outcome"], stop["reason"])
    assert run["assistant_text_events"] == 1


async def _answered_through(backend: ScriptedBackend) -> None:
    await spoken(GatewayAnswerer(backend, a_relying_party(FrozenClock(instant=NOW))))


@pytest.mark.parametrize(
    "drive", [_answered_through, _talked_through], ids=["answer", "talk"]
)
@on_an_event_loop
async def test_a_run_ended_by_an_unexpected_exception_is_failed_with_its_class(
    drive: Callable[[ScriptedBackend], Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Neither the answer nor the talk loop calls such a run cancelled."""
    backend = ScriptedBackend((AssistantTextEvent(text="Hallo."),), KeyError("Geheim"))

    with json_logged(capsys) as logged, pytest.raises(KeyError):
        await drive(backend)

    run = the_run_line(logged)
    assert (run["outcome"], run["error_type"]) == ("failed", "KeyError")
    assert "Geheim" not in logged.text


@on_an_event_loop
async def test_a_run_closed_before_its_stream_ended_is_cancelled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Leaving the answer early still writes one line, as cancelled."""
    answerer = GatewayAnswerer(
        ScriptedBackend(
            (AssistantTextEvent(text="Eins."), AssistantTextEvent(text="Zwei."))
        ),
        a_relying_party(FrozenClock(instant=NOW)),
    )

    with json_logged(capsys) as logged:
        async with answerer.answer(message=THE_QUESTION, person=a_person()) as texts:
            await anext(texts)

    line = the_run_line(logged)
    assert (line["outcome"], line["assistant_text_events"]) == ("cancelled", 1)


@on_an_event_loop
async def test_a_stream_that_ends_without_a_final_event_ends_the_answer() -> None:
    """What was streamed is the answer; the stream's end ends it."""
    answerer = GatewayAnswerer(
        ScriptedBackend((AssistantTextEvent(text="Hallo."),)),
        a_relying_party(FrozenClock(instant=NOW)),
    )

    assert await spoken(answerer) == "Hallo."


@on_an_event_loop
async def test_a_tool_step_in_the_stream_is_not_spoken() -> None:
    """Only the assistant's words are the answer."""
    answerer = GatewayAnswerer(
        ScriptedBackend(
            (
                ToolCallEvent(tool_use_id="t", name="look"),
                ToolResultEvent(tool_use_id="t", content="secret"),
                AssistantTextEvent(text="Hallo."),
            )
        ),
        a_relying_party(FrozenClock(instant=NOW)),
    )

    assert await answered(answerer) == ["Hallo."]


@on_an_event_loop
async def test_one_asks_end_leaves_another_intact() -> None:
    """Closing one ask cancels only its own call, not an overlapping ask's."""
    first_left = asyncio.Event()
    first_arrived = asyncio.Event()
    first_cancelled = False

    async def reply_for(request: httpx2.Request) -> httpx2.Response:
        nonlocal first_cancelled
        if b"first-question" in request.content:
            first_arrived.set()
            try:
                await asyncio.get_running_loop().create_future()
            except asyncio.CancelledError:
                first_cancelled = True
                raise
        await first_left.wait()
        return httpx2.Response(200, content=completion("Zweite Antwort.").body)

    answerer = GatewayAnswerer(
        copresenter_gateway(
            an_agent_config(), transport=httpx2.MockTransport(reply_for)
        ),
        a_relying_party(FrozenClock(instant=NOW)),
    )

    async def ask(message: str) -> str:
        return await spoken_to(answerer, message)

    second = asyncio.create_task(ask("second-question"))
    first = asyncio.create_task(ask("first-question"))
    await first_arrived.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    first_left.set()

    assert await second == "Zweite Antwort."
    assert first_cancelled


def a_slide_round(arguments: JsonObject) -> list[Reply]:
    return [
        tool_round(tool_call("call-1", "show_slide", arguments)),
        completion("Gut."),
    ]


@on_an_event_loop
async def test_a_slide_move_comes_before_the_words_that_follow_it() -> None:
    """CP-1, CP-6: a show_slide round followed by text yields the move, then text."""
    gateway = FakeGateway(*a_slide_round({"number": 3}))

    events = await answered(answerer_over(gateway))

    assert events == [ShowSlide(number=3), "Gut."]


@on_an_event_loop
async def test_a_round_streamed_in_pieces_reaches_the_caller_as_those_pieces() -> None:
    """The pieces keep their order and are not joined into the round's text."""
    gateway = FakeGateway(completion("Erster ", "Zweiter ", "Dritter."))

    events = await answered(answerer_over(gateway))

    assert events == ["Erster ", "Zweiter ", "Dritter."]


@on_an_event_loop
async def test_a_tool_rounds_pieces_come_before_its_slide_move() -> None:
    """The words a tool round streams are out before the move it ends in."""
    gateway = FakeGateway(
        tool_round(
            tool_call("call-1", "show_slide", {"number": 3}), content="Schau ein"
        ),
        completion("Gut."),
    )

    events = await answered(answerer_over(gateway))

    assert events == ["Schau ein", ShowSlide(number=3), "Gut."]


@on_an_event_loop
async def test_every_slide_move_of_a_run_reaches_the_window_in_order(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A second move in one run is not dropped, and the move time stays the first's."""
    gateway = FakeGateway(
        tool_round(tool_call("call-1", "show_slide", {"number": 2})),
        tool_round(tool_call("call-2", "show_slide", {"number": 5})),
        completion("Gut."),
    )

    with json_logged(capsys) as logged:
        events = await answered(answerer_on_a_ticking_clock(gateway))

    first_look_after_the_start_ms = 1000
    assert events == [ShowSlide(number=2), ShowSlide(number=5), "Gut."]
    assert the_run_line(logged)["move_ms"] == first_look_after_the_start_ms


@pytest.mark.parametrize(
    "arguments", [{"number": 0}, {"number": -2}, {"number": 1.5}, {"number": True}, {}]
)
@on_an_event_loop
async def test_a_bad_slide_number_is_an_error_result_and_moves_nothing(
    arguments: JsonObject,
) -> None:
    """The model is told on round two; the window is not."""
    gateway = FakeGateway(*a_slide_round(arguments))

    events = await answered(answerer_over(gateway))

    second = json.dumps(json.loads(gateway.requests[1].content)["messages"])
    assert events == ["Gut."]
    assert "at least 1" in second
