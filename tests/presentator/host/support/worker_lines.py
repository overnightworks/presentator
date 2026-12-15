"""What the worker's process lines say, read from the JSON lines it wrote."""

from logline.testing import LogStream

from presentator.host.lifecycle import ServerEvent


def refusal_reasons(logged: LogStream) -> list[str]:
    """The `reason` of every `process.failed` line written so far."""
    return [str(line["reason"]) for line in logged.events(ServerEvent.PROCESS_FAILED)]
