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

_RUN_FAILED: Final = "scheduled_run.failed"
_RUN_RECOVERED: Final = "scheduled_run.recovered"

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
        failed_run_count = 0
        while await self._interval_passed(stopped):
            # Awaiting the whole tick is what keeps two of them from running at
            # once, and the chore's own bounds are what end the one that hangs.
            (outcome,) = await asyncio.gather(self.tick(), return_exceptions=True)
            if isinstance(outcome, Exception):
                # The next interval is the retry; ending the loop would stop
                # the chore for good without a word. Only the first failure of a
                # row of them is written, so a chore that stays broken is one
                # line, not one per interval.
                failed_run_count += 1
                if failed_run_count == 1:
                    _logger.warning(
                        _RUN_FAILED,
                        extra={
                            "chore": self.chore_code,
                            "error_type": type(outcome).__name__,
                            "failed_run_count": failed_run_count,
                        },
                    )
            elif isinstance(outcome, BaseException):
                raise outcome
            else:
                if failed_run_count:
                    _logger.info(
                        _RUN_RECOVERED,
                        extra={
                            "chore": self.chore_code,
                            "failed_run_count": failed_run_count,
                        },
                    )
                failed_run_count = 0

    async def _interval_passed(self, stopped: asyncio.Event) -> bool:
        """Whether a whole interval passed without the schedule being stopped."""
        with suppress(TimeoutError):
            async with asyncio.timeout(self.interval.total_seconds()):
                await stopped.wait()
        return not stopped.is_set()
