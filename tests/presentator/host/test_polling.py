"""The background poll: it keeps ticking, and never twice at once."""

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from logline.testing import captured

from presentator.host.polling import ChoreCode, Schedule
from tests.presentator.application.support.fakes import PATIENCE, HeldGate

pytestmark = pytest.mark.integration

_TIGHT = timedelta(0)


@dataclass
class HeldRefresh(HeldGate):
    """A refresh a test opens and closes, so overlapping calls are visible."""

    finished: threading.Semaphore = field(
        default_factory=lambda: threading.Semaphore(0),
    )

    def __call__(self) -> None:
        self.pass_through()
        self.finished.release()

    def wait_for(self, calls: int) -> bool:
        """Whether that many calls finished before the test ran out of patience."""
        return all(
            self.finished.acquire(timeout=PATIENCE.total_seconds())
            for _ in range(calls)
        )


def a_schedule(refresh: HeldRefresh) -> Schedule:
    return Schedule(chore=refresh, chore_code=ChoreCode.SOURCE_POLL, interval=_TIGHT)


def test_the_poll_refreshes_again_and_again_while_it_runs() -> None:
    refresh = HeldRefresh()
    refresh.release.set()

    async def poll_twice() -> bool:
        async with a_schedule(refresh).polling():
            return await asyncio.to_thread(refresh.wait_for, 2)

    assert asyncio.run(poll_twice())
    assert refresh.at_once == 1


def test_a_refresh_that_outlives_its_interval_neither_doubles_nor_stops_the_next() -> (
    None
):
    refresh = HeldRefresh()

    async def poll_through_a_slow_one() -> tuple[bool, int]:
        async with a_schedule(refresh).polling():
            started = await asyncio.to_thread(
                refresh.entered.wait,
                PATIENCE.total_seconds(),
            )
            calls_while_the_slow_one_ran = refresh.calls
            refresh.release.set()
            finished = await asyncio.to_thread(refresh.wait_for, 2)
            return started and finished, calls_while_the_slow_one_ran

    polled, calls_while_the_slow_one_ran = asyncio.run(poll_through_a_slow_one())

    assert polled
    assert calls_while_the_slow_one_ran == 1
    assert refresh.at_once == 1


class ChoreBrokeError(RuntimeError):
    """What the chore raises."""


@dataclass
class ChoreThatFailsTwiceThenWorks:
    """Fails its first calls, and releases a semaphore once per call."""

    calls: threading.Semaphore = field(
        default_factory=lambda: threading.Semaphore(0),
    )
    made: int = 0

    def __call__(self) -> None:
        logging.getLogger(__name__).warning("chore.ran")
        self.made += 1
        self.calls.release()
        if self.made <= 2:  # noqa: PLR2004 - two failures, then a recovery
            raise ChoreBrokeError

    def wait_for_calls(self, calls: int) -> bool:
        return all(
            self.calls.acquire(timeout=PATIENCE.total_seconds()) for _ in range(calls)
        )


def test_a_failing_chore_writes_its_first_failure_and_its_recovery_with_the_count() -> (
    None
):
    chore = ChoreThatFailsTwiceThenWorks()

    async def run_through_the_failures() -> bool:
        async with Schedule(
            chore=chore, chore_code=ChoreCode.SESSION_SWEEP, interval=_TIGHT
        ).polling():
            # The fourth call begins after the third one's recovery line.
            return await asyncio.to_thread(chore.wait_for_calls, 4)

    with captured("test") as logged:
        assert asyncio.run(run_through_the_failures())

    # One line for the first failure, none for the second, one for the recovery.
    failed, recovered = [
        line
        for line in logged.all()
        if line.get("chore") == ChoreCode.SESSION_SWEEP.value
    ]
    assert (failed["level"], failed["outcome"], "failed_run_count" in failed) == (
        "warning",
        "failed",
        False,
    )
    assert isinstance(failed["reason"], str)
    assert (
        recovered["level"],
        recovered["outcome"],
        recovered["failed_run_count"],
    ) == (
        "info",
        "ok",
        2,
    )


def test_each_run_has_its_own_trace_which_its_chore_lines_and_its_line_share() -> None:
    chore = ChoreThatFailsTwiceThenWorks()

    async def run_through_the_failures() -> bool:
        async with Schedule(
            chore=chore, chore_code=ChoreCode.SESSION_SWEEP, interval=_TIGHT
        ).polling():
            return await asyncio.to_thread(chore.wait_for_calls, 4)

    with captured("test") as logged:
        assert asyncio.run(run_through_the_failures())

    first, second, third = [line["trace_id"] for line in logged.events("chore.ran")][:3]
    assert None not in (first, second, third)
    assert len({first, second, third}) == 3  # noqa: PLR2004 - one per run
    assert [line["trace_id"] for line in logged.events("scheduled_run.ended")] == [
        first,
        third,
    ]


def test_a_chore_that_works_writes_no_line() -> None:
    refresh = HeldRefresh()
    refresh.release.set()

    async def poll_twice() -> bool:
        async with a_schedule(refresh).polling():
            # The second run begins after the first one's end.
            return await asyncio.to_thread(refresh.wait_for, 2)

    with captured("test") as logged:
        assert asyncio.run(poll_twice())

    assert [line for line in logged.all() if "chore" in line] == []


def test_a_failed_run_names_its_error_type_and_carries_no_traceback() -> None:
    chore = ChoreThatFailsTwiceThenWorks()

    async def run_into_the_first_failure() -> bool:
        async with Schedule(
            chore=chore, chore_code=ChoreCode.SESSION_SWEEP, interval=_TIGHT
        ).polling():
            # The second call begins after the first one's failure line.
            return await asyncio.to_thread(chore.wait_for_calls, 2)

    with captured("test") as logged:
        assert asyncio.run(run_into_the_first_failure())

    # The loop may already have run on to the recovery line.
    (failed,) = [
        line
        for line in logged.all()
        if line.get("chore") == ChoreCode.SESSION_SWEEP.value
        and line.get("outcome") == "failed"
    ]
    assert failed["error_type"] == ChoreBrokeError.__name__
    assert "exception" not in failed
    assert "Traceback" not in logged.text()


def test_a_schedule_leaves_no_task_running_after_its_block() -> None:
    async def run_and_leave() -> int:
        async with Schedule(
            chore=lambda: None, chore_code=ChoreCode.SOURCE_POLL, interval=_TIGHT
        ).polling():
            pass
        return len(asyncio.all_tasks())

    assert asyncio.run(run_and_leave()) == 1


def test_leaving_the_block_waits_for_the_run_in_flight() -> None:
    refresh = HeldRefresh()
    # More turns of the loop than a block that does not wait needs to be left.
    loop_turns = 10

    async def leave_while_a_run_is_in_flight() -> tuple[bool, int]:
        leave = asyncio.Event()

        async def poll_until_left() -> None:
            async with a_schedule(refresh).polling():
                await leave.wait()

        block = asyncio.create_task(poll_until_left())
        await asyncio.to_thread(refresh.entered.wait, PATIENCE.total_seconds())
        leave.set()
        for _ in range(loop_turns):
            await asyncio.sleep(0)
        left_before_the_run_returned = block.done()
        refresh.release.set()
        await block
        return left_before_the_run_returned, refresh.inside

    assert asyncio.run(leave_while_a_run_is_in_flight()) == (False, 0)
