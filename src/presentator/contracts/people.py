"""What exporting or erasing a person reports: the kinds of row they own."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

from presentator.contracts.decks import SourceRunFailure, SourceRunOutcome
from presentator.contracts.models import User
from presentator.contracts.preferences import PersonPreferences


class PersonKind(StrEnum):
    """One kind of thing a person owns, as a census counts it.

    The last three are the secrets an export withholds, each under its own word.
    """

    ACCOUNT = "account"
    PREFERENCES = "preferences"
    KEY_DRAFT = "key-draft"
    SOURCES = "sources"
    DECKS = "decks"
    RUNS = "runs"
    MIRRORS = "mirrors"
    BUILDS = "builds"
    RUNNING_WORK = "running-work"
    SOURCE_CREDENTIAL = "source-credential"
    HOOK_SECRET_HASH = "hook-secret-hash"  # noqa: S105 - the value names a kind of secret and is not one
    KEY_DRAFT_PRIVATE_KEY = "key-draft-private-key"


type KindCounts = Mapping[PersonKind, int]


@dataclass(frozen=True, slots=True, kw_only=True)
class RemainingDirectory:
    """One mirror or build directory an erasure could not take away.

    The path is relative to the data volume and names no person, source
    name, address or deck: only directory names the app chose.
    """

    kind: PersonKind
    path: PurePosixPath


@dataclass(frozen=True, slots=True, kw_only=True)
class PersonRemains:
    """Directories or store runs survived; their sources and the person remain.

    `removed` counts what this attempt took away; a repeat run finishes it.
    `directories` names only what is still on disk; a run the store did not
    delete is no directory and is named by none.
    """

    removed: KindCounts
    directories: tuple[RemainingDirectory, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class KeyDraftExport:
    """The unbound deploy key a person minted; its private half is withheld.

    A draft that no longer opens has no public key and no creation time.
    """

    public_key: str | None
    created_at: datetime | None


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckExport:
    """A talk of the person's: its folder name, title, and what was built."""

    slug: str
    title: str
    changed_at: datetime
    commit: str
    built_commit: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class RunExport:
    """One poll of a source."""

    at: datetime
    outcome: SourceRunOutcome
    commit: str | None
    reason: SourceRunFailure | None


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceExport:
    """A source's address, public key, decks and runs; never its credential."""

    name: str
    url: str
    ref: str
    folder: str
    public_key: str | None
    decks: tuple[DeckExport, ...]
    runs: tuple[RunExport, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class PersonData:
    """Everything shown of a person, by kind; a kind they lack is empty."""

    account: User | None
    preferences: PersonPreferences | None
    key_draft: KeyDraftExport | None
    sources: tuple[SourceExport, ...]

    def as_export_mapping(self) -> dict[str, Any]:
        """The fields by name, nested records as mappings."""
        return asdict(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class PersonExport:
    """A person's data and the secrets left out of it, counted by kind."""

    data: PersonData
    secrets_withheld: KindCounts
