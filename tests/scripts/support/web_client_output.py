"""What the web probe's client prints, built from the probe's own outcome types."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

    from scripts.probe_build_worker_web import Outcome


def failed_outcome(web_module: ModuleType, failure: dict[str, str] | None) -> Outcome:
    """The outcome of a client whose build ended with this failure."""
    step = web_module.StepOutcome("build", failed=True, failure=failure)
    return web_module.Outcome(steps=(step,), out=(), talk_page=False, pdf=False)


def outage_outcome(web_module: ModuleType) -> Outcome:
    """The outcome of a client whose first step found no worker."""
    return failed_outcome(web_module, None)


def delivered_outcome(web_module: ModuleType) -> Outcome:
    """The outcome of a client whose build and export delivered the talk and PDF."""
    steps = tuple(
        web_module.StepOutcome(step, failed=False, failure=None)
        for step in web_module.HELLO_STEPS
    )
    return web_module.Outcome(
        steps=steps, out=("deck.pdf", "talk"), talk_page=True, pdf=True
    )


def failed_deck_outcome(web_module: ModuleType) -> Outcome:
    """The outcome of a client whose build of the failing deck named its theme."""
    failure = {
        "reason": "toolchain",
        "text": f'The theme "{web_module.MISSING_THEME}" was not found',
    }
    return failed_outcome(web_module, failure)


def client_output(outcome: Outcome) -> str:
    """What the web's client prints: its outcome."""
    steps = [
        {
            "step": step.step,
            "failed": step.failed,
            "failure": step.failure,
        }
        for step in outcome.steps
    ]
    said = {
        "steps": steps,
        "out": list(outcome.out),
        "talk_page": outcome.talk_page,
        "pdf": outcome.pdf,
    }
    return f"{json.dumps(said)}\n"
