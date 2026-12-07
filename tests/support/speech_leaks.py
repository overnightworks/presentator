"""The scenarios that look for a marker leaking out of a failing speech hop."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from agents.backend.fake_gateway import FakeGateway, completion
from speech_client.relay import HopClose

from tests.presentator.adapters.support.serving import RawPeer, nobody_listens
from tests.support.copresenter_hosts import (
    Gateway,
    the_refresh_token_is_revoked,
    the_session_ends_at_the_reopening,
    the_session_ends_during_the_grant,
    the_token_thread_fails,
)
from tests.support.hearing_endings import HEARING_ENDS, Ending
from tests.support.leak_support import PLANTED
from tests.support.sign_in_support import refusing_workload_grants_as_the_package_does
from tests.support.speech_answers import (
    DRAINING,
    HEALTH_FAILURES,
    MALFORMED_PEERS,
    SPEAK_FAILURES,
    HealthAnswer,
    SpeakAnswer,
    a_completed,
    a_delta,
    a_marked_busy_at_the_upgrade,
    a_marked_denial,
    a_marked_error_event,
    a_marked_failed_item,
    a_service_speaking,
    a_service_with_health,
    a_speech_service,
    sending_after_the_first_audio,
)
from tests.support.speech_drive import (
    ANSWER_SENTENCES,
    HEARD_WORDS,
    SpeechScenario,
    scenario_over,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from speech_client.testing import FakeSpeechService

    from tests.presentator.adapters.support.serving import Served
    from tests.support.speech_answers import UpgradeAnswer
    from tests.support.talk_support import Hosts


def the_marked_answer() -> Gateway:
    return FakeGateway(completion(" ".join(ANSWER_SENTENCES)))


def refusing_every_workload_grant(error: str) -> Callable[[Hosts], None]:
    def arrange(hosts: Hosts) -> None:
        hosts.workload_refusals.refuse(error, PLANTED)

    return arrange


def refusing_as_the_package_does(hosts: Hosts) -> None:
    refusing_workload_grants_as_the_package_does(hosts.issuer)


def _hearing_the_words() -> UpgradeAnswer:
    first, second = HEARD_WORDS
    return sending_after_the_first_audio(
        a_delta(first), a_delta(second), a_completed(f"{first} {second}")
    )


def _with_service(
    service: Callable[[], FakeSpeechService | RawPeer],
) -> Callable[[], SpeechScenario]:
    return lambda: scenario_over(service(), the_marked_answer)


def _with_speak_answer(answer: SpeakAnswer) -> Callable[[], SpeechScenario]:
    return _with_service(lambda: a_service_speaking(answer))


def _with_upgrades(*answers: UpgradeAnswer) -> Callable[[], SpeechScenario]:
    return _with_service(lambda: a_speech_service(*answers))


def _with_health_answer(answer: HealthAnswer) -> Callable[[], SpeechScenario]:
    return _with_service(lambda: a_service_with_health(answer))


def _with_peer(peer: Served) -> Callable[[], SpeechScenario]:
    return lambda: SpeechScenario(gateway=the_marked_answer, peer=peer)


def _with_ending(ending: Ending) -> Callable[[], SpeechScenario]:
    if ending.peer is not None:
        return _with_peer(ending.peer)
    return _with_service(ending.service)


def _arranged(arrange: Callable[[Hosts], None]) -> Callable[[], SpeechScenario]:
    return lambda: SpeechScenario(gateway=the_marked_answer, arrange=arrange)


def _stalled() -> SpeechScenario:
    return SpeechScenario(gateway=the_marked_answer, bounded_calls_stall=True)


def _malformed_peer_cases() -> dict[str, Callable[[], SpeechScenario]]:
    return {
        f"peer-{name}": _with_peer(RawPeer(answer).serving)
        for name, answer in MALFORMED_PEERS.items()
    }


def _refused_before_any_service_is_asked() -> dict[str, Callable[[], SpeechScenario]]:
    return {
        "marked-issuer-refusal": _arranged(refusing_every_workload_grant(PLANTED)),
        "workload-scope-refused": _arranged(
            refusing_every_workload_grant("invalid_scope")
        ),
        "package-refusal": _arranged(refusing_as_the_package_does),
        "thread-raises-the-token": _arranged(the_token_thread_fails),
        "revoked-refresh-token": _arranged(the_refresh_token_is_revoked),
    }


_SESSION_ENDS_DURING_THE_GRANT: Final = "session-ends-during-the-grant"


LEAK_ASKS: Final[dict[str, Callable[[], SpeechScenario]]] = {
    "good": lambda: SpeechScenario(gateway=the_marked_answer),
    **{
        f"speak-{name}": _with_speak_answer(answer)
        for name, answer in SPEAK_FAILURES.items()
    },
    **_malformed_peer_cases(),
    "nobody-listens": _with_peer(nobody_listens),
    "stalled": _stalled,
    "unspeakable-remainder": lambda: SpeechScenario(
        gateway=lambda: FakeGateway(completion(f"{ANSWER_SENTENCES[0]} …"))
    ),
    **_refused_before_any_service_is_asked(),
    _SESSION_ENDS_DURING_THE_GRANT: _arranged(the_session_ends_during_the_grant),
}


@dataclass(frozen=True)
class LeakHearing:
    """A hearing that might leak a marker, and the close it must reach."""

    scenario: Callable[[], SpeechScenario]
    close: HopClose


def _failing(
    cases: dict[str, Callable[[], SpeechScenario]],
) -> dict[str, LeakHearing]:
    return {
        name: LeakHearing(scenario, HopClose.SERVICE_FAILED)
        for name, scenario in cases.items()
    }


LEAK_HEARINGS: Final[dict[str, LeakHearing]] = {
    "good": LeakHearing(_with_upgrades(_hearing_the_words()), HopClose.NORMAL),
    **_failing(
        {
            "marked-error-event": _with_upgrades(
                sending_after_the_first_audio(a_marked_error_event())
            ),
            "marked-failed-then-error": _with_upgrades(
                sending_after_the_first_audio(
                    a_marked_failed_item(), a_marked_error_event()
                )
            ),
        }
    ),
    **{
        name: LeakHearing(_with_ending(end), end.close)
        for name, end in HEARING_ENDS.items()
    },
    "busy-marked": LeakHearing(
        _with_service(a_marked_busy_at_the_upgrade), HopClose.BUSY
    ),
    **_failing(
        {
            f"denied-{status.value}": _with_service(
                lambda status=status: a_marked_denial(status)
            )
            for status in (
                HTTPStatus.UNAUTHORIZED,
                HTTPStatus.FORBIDDEN,
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        }
    ),
    **_failing(_malformed_peer_cases()),
    **_failing({"nobody-listens": _with_peer(nobody_listens)}),
    **_failing(_refused_before_any_service_is_asked()),
    _SESSION_ENDS_DURING_THE_GRANT: LeakHearing(
        _arranged(the_session_ends_during_the_grant), HopClose.NORMAL
    ),
    "session-ends-at-the-reopening": LeakHearing(
        lambda: SpeechScenario(
            gateway=the_marked_answer,
            service=a_speech_service(DRAINING, _hearing_the_words()),
            arrange=the_session_ends_at_the_reopening,
        ),
        HopClose.NORMAL,
    ),
}

LEAK_HEALTH: Final[dict[str, Callable[[], SpeechScenario]]] = {
    **{
        f"health-{name}": _with_health_answer(answer)
        for name, answer in HEALTH_FAILURES.items()
    },
    **_malformed_peer_cases(),
    "nobody-listens": _with_peer(nobody_listens),
    "stalled": _stalled,
}
