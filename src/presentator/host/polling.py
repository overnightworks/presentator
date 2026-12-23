"""Chores that run on a schedule, so no page view has to.

Polling the deck sources is the guarantee that a push arrives; the fetch hook
only makes it faster. The use cases know nothing of it: a schedule is
handed a chore to call, and the server owns when it runs.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Final

from logline import FailedRuns, StepTimer, unit_trace

_RUN_ENDED: Final = "scheduled_run.ended"
_RUN_FAILED_REASON: Final = "chore_raised"

_logger = logging.getLogger(__name__)


class ChoreCode(StrEnum):
    """The chores the server schedules: the closed set of `chore` codes in a line."""

    SOURCE_POLL = "source_poll"
    SESSION_SWEEP = "session_sweep"


@dataclass(frozen=True, slots=True, kw_only=True)
class Schedule:
    """Runs a chore once every interval, on a task beside the routes."""

    chore: Callable[[], object]
    chore_code: ChoreCode
    interval: timedelta

    @asynccontextmanager
    async def polling(self) -> AsyncGenerator[None]:
        """Run the chore for as long as the block it wraps runs.

        Leaving the block ends the wait for the next run at once, but waits for
        a run in flight: whatever the chore uses may be closed after the block.
        """
        stopped = asyncio.Event()
        ticking = asyncio.create_task(self._every_interval(stopped))
        try:
            yield
        finally:
            stopped.set()
            # A cancelled run would go on in its thread and use what the caller
            # closes next. A signal's stop waits here too, so the chore's own
            # bounds are what keep it finite: the fetch's timeout, and the
            # statement timeout of every Postgres session served.
            await ticking

    async def tick(self) -> None:
        """One run of the chore, in a thread, so a slow one holds up no answer."""
        await asyncio.to_thread(self.chore)

    async def _every_interval(self, stopped: asyncio.Event) -> None:
        failed_runs = FailedRuns()
        while await self._interval_passed(stopped):
            with unit_trace(None):
                step = StepTimer(_RUN_ENDED, _logger, chore=self.chore_code)
                # Awaiting the whole tick is what keeps two of them from running at
                # once, and the chore's own bounds are what end the one that hangs.
                try:
                    await self.tick()
                except Exception as failure:  # noqa: BLE001 - any failure waits for the next interval
                    # The next interval is the retry; ending the loop would stop
                    # the chore for good without a word. Only the first failure of a
                    # row of them is written, so a chore that stays broken is one
                    # line, not one per interval.
                    if failed_runs.fail(step, _RUN_FAILED_REASON):
                        step.end_failed(failure)
                else:
                    if failed_runs.recover(step):
                        step.end()

    async def _interval_passed(self, stopped: asyncio.Event) -> bool:
        """Whether a whole interval passed without the schedule being stopped."""
        with suppress(TimeoutError):
            async with asyncio.timeout(self.interval.total_seconds()):
                await stopped.wait()
        return not stopped.is_set()
