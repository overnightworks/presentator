"""What presentator holds about a person, in the words of webauth's people routes.

`application.people` owns the data; this adapter names its kinds and records for the
frame that webauth writes (`webauth.people`), and nothing more.
"""

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Final, TypeIs

from webauth.ports import (
    ErasureIncomplete,
    ExportValue,
    HeldExport,
    KindCount,
    Leftover,
    PersonCounts,
    Withheld,
    WithheldReason,
)

from presentator.application.people import People
from presentator.contracts.people import (
    KindCounts,
    PersonData,
    PersonRemains,
    RemainingDirectory,
)

_NOTHING_KEPT: Final = PersonData(
    account=None, preferences=None, key_draft=None, sources=()
)


@dataclass(frozen=True, slots=True, kw_only=True)
class PresentatorHoldings:
    """`webauth.ports.PersonHoldings` over presentator's own use case."""

    people: People

    def export(self, subject: str) -> HeldExport:
        """The person's data and the secrets counted, an empty export for no one."""
        exported = self.people.export(subject)
        data = (
            {}
            if exported.data == _NOTHING_KEPT
            else _plain_mapping(exported.data.as_export_mapping())
        )
        return HeldExport(
            data=data,
            withheld=tuple(
                Withheld(kind=kind.value, count=count, reason=WithheldReason.SECRET)
                for kind, count in exported.secrets_withheld.items()
            ),
        )

    def census(self, subject: str) -> PersonCounts:
        """What an erasure would take, running work included."""
        return _counts(self.people.census(subject))

    @contextmanager
    def stop_work(self, subject: str) -> Generator[tuple[KindCount, ...]]:
        """Hold the refresh lock and yield the work still running."""
        with self.people.stop_work(subject) as running:
            yield _kinds(running)

    def erase(self, subject: str) -> PersonCounts | ErasureIncomplete:
        """Take the person away; what stayed on disk when a repeat is needed."""
        outcome = self.people.erase(subject)
        if isinstance(outcome, PersonRemains):
            return ErasureIncomplete(
                counts=_counts(outcome.removed),
                leftover=tuple(_leftover(left) for left in outcome.directories),
            )
        return _counts(outcome)


def _kinds(counts: KindCounts) -> tuple[KindCount, ...]:
    return tuple(
        KindCount(kind=kind.value, count=count) for kind, count in counts.items()
    )


def _counts(counts: KindCounts) -> PersonCounts:
    return PersonCounts(kinds=_kinds(counts), affects_others=())


def _leftover(directory: RemainingDirectory) -> Leftover:
    """One directory that stayed, so it counts one."""
    return Leftover(kind=directory.kind.value, count=1, path=directory.path)


def _plain(value: object) -> ExportValue:
    """The value with every enum written as its value, for `HeldExport`."""
    if isinstance(value, Enum):
        return _plain(value.value)
    if _is_fields(value):
        return _plain_mapping(value)
    if _is_items(value):
        return [_plain(item) for item in value]
    if value is None or isinstance(value, str | int | float | bool | datetime):
        return value
    message = f"{type(value).__name__} is not an export value"
    raise TypeError(message)


def _is_fields(value: object) -> TypeIs[Mapping[str, object]]:
    return isinstance(value, Mapping)


def _is_items(value: object) -> TypeIs[Sequence[object]]:
    return isinstance(value, tuple | list)


def _plain_mapping(mapping: Mapping[str, object]) -> dict[str, ExportValue]:
    return {key: _plain(item) for key, item in mapping.items()}
