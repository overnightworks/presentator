"""How a command line is parsed: a refused one is a value, not argparse's text.

It imports no logging, so a command that writes no line loads none;
`lifecycle.refuse_argument` writes the line of a refusal.
"""

import argparse
from collections.abc import Sequence


class CommandLineError(Exception):
    """A command line the parser does not take."""

    def __init__(self, argument: str | None) -> None:
        """Name the wrong argument; `None` is a word no argument takes."""
        super().__init__(argument)
        self.argument = argument


def parse_command_line(
    parser: argparse.ArgumentParser, arguments: Sequence[str] | None
) -> argparse.Namespace:
    """What `arguments` ask of `parser`, which is built with `exit_on_error=False`."""
    try:
        asked, unknown = parser.parse_known_args(arguments)
    except argparse.ArgumentError as refused:
        raise CommandLineError(refused.argument_name) from None
    if unknown:
        raise CommandLineError(None)
    return asked
