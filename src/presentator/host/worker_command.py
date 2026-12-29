"""The build worker's command line, and its answer to `--ready`.

Kubernetes runs `--ready` every few seconds in each pod, so this module imports
only what that answer needs; the program that serves, and the logging that
writes a refusal, are imported when they are used.
"""

import argparse
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, NoReturn

from presentator.host.command_parsing import CommandLineError, parse_command_line

_PORT: Final = "--port"
_LOWEST_PORT: Final = 1
_HIGHEST_PORT: Final = 65535
_KEY_FILE: Final = "--key-file"
NOT_READY_EXIT_STATUS: Final = 1
SOCKET_TABLE: Final = Path("/proc/net/tcp")
LISTENING: Final = "0A"
ESTABLISHED: Final = "01"


def is_ready(port: int, socket_table: str) -> bool:
    """Whether the worker listens on the port and no connection is open on it.

    A worker that holds a connection serves its life, so it is not ready; the
    table is the kernel's, read without connecting, which would spend the life.
    """
    states = [
        fields[3]
        for fields in map(str.split, socket_table.splitlines()[1:])
        if int(fields[1].rpartition(":")[2], 16) == port
    ]
    return LISTENING in states and ESTABLISHED not in states


def _tcp_port(word: str) -> int:
    """The TCP port `word` names; 0, which binds any free port, is refused too."""
    port = int(word)
    if not _LOWEST_PORT <= port <= _HIGHEST_PORT:
        raise ValueError(port)
    return port


def _refuse(argument: str | None) -> NoReturn:
    """End the process in the worker's line naming the refused argument."""
    import logline

    from presentator.host.lifecycle import refuse_argument
    from presentator.host.worker_wire import SERVICE_NAME

    logline.configure(SERVICE_NAME)
    refuse_argument(argument)


def read_worker_command(argv: Sequence[str] | None) -> argparse.Namespace:
    """What `argv` asks of the worker; a refused one ends the process."""
    parser = argparse.ArgumentParser(
        description=(
            "The build worker: it refuses to start outside the sealed container, "
            "then serves."
        ),
        exit_on_error=False,
    )
    parser.add_argument(
        "--check", action="store_true", help="exit after the self-check"
    )
    parser.add_argument(
        "--ready",
        action="store_true",
        help="exit 0 when the worker listens on --port and serves no life",
    )
    parser.add_argument(_PORT, type=_tcp_port, help="the TCP port the worker serves")
    parser.add_argument(_KEY_FILE, type=Path, help="the file holding the hello key")
    try:
        asked = parse_command_line(parser, argv)
    except CommandLineError as refused:
        _refuse(refused.argument)
    if asked.ready:
        needed = {_PORT: asked.port}
    elif asked.check:
        needed = {}
    else:
        needed = {_PORT: asked.port, _KEY_FILE: asked.key_file}
    missing = [name for name, value in needed.items() if value is None]
    if missing:
        _refuse(",".join(missing))
    return asked


def main(
    argv: Sequence[str] | None = None,
    read_socket_table: Callable[[], str] = SOCKET_TABLE.read_text,
) -> int:
    """Answer `--ready`, or run the worker's start-up steps; the exit status."""
    asked = read_worker_command(argv)
    if not asked.ready:
        from presentator.host import worker

        return worker.main(argv)
    try:
        ready = is_ready(asked.port, read_socket_table())
    except OSError, ValueError, IndexError:
        ready = False
    return 0 if ready else NOT_READY_EXIT_STATUS
