"""What a deck and its source are, everywhere in this product."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from ipaddress import IPv6Address
from pathlib import Path, PurePosixPath
from typing import Final, assert_never

MANIFEST_FILE: Final = "deck.toml"
SLIDES_FILE: Final = "slides.md"
# The names one run of the build owns: the deck's own tree as the toolchain
# reads it, everything that run writes, and the talk and the PDF inside that.
DECK_DIRECTORY: Final = "deck"
OUTPUT_DIRECTORY: Final = "out"
TALK_DIRECTORY: Final = "talk"
PDF_FILE: Final = "deck.pdf"
# The directory the toolchain writes into the deck it reads.
TOOLCHAIN_SCRATCH_DIRECTORY: Final = "node_modules"
DECK_PATH: Final = "/deck"
# What a failed build may say on a page: the end of what its toolchain printed,
# where the reason stands. A deck's own build can print without limit, and a
# page is read by a person shortly before they speak.
FAILURE_TEXT_LIMIT: Final = 2000
# A page shows the end of what a step printed, so only that much of it is ever
# held: four bytes is the longest one character can be, so decoding and
# stripping still leave the full limit.
FAILURE_TAIL_BYTES: Final = 4 * FAILURE_TEXT_LIMIT
# A folder's name is one path element: it stays one word of a header value and
# never reaches past the directory it is joined under.
_NAMES_NO_FOLDER: Final = frozenset({"", ".", ".."})
_NEVER_IN_A_FOLDER_NAME: Final = frozenset('/\\"')


# Short enough for platform's `logs:count`, which counts a value of at most 40
# characters and every longer one as `other`.
_LOG_KEY_LENGTH: Final = 12


def _log_key(named: str) -> str:
    return sha256(named.encode()).hexdigest()[:_LOG_KEY_LENGTH]


def deck_id_of(slug: str) -> str:
    """The id a line names a deck by: a talk's folder name is its author's text."""
    return _log_key(slug)


def source_key_of(source_id: str) -> str:
    """The key a line names a source by, never the stored id itself."""
    return _log_key(source_id)


class StepKind(StrEnum):
    """The Slidev commands of one build, in the order they are run."""

    BUILD = "build"
    EXPORT = "export"


def bounded_failure(said: str) -> str:
    """The last of what a build said, short enough for a page to carry."""
    return said[-FAILURE_TEXT_LIMIT:]


def failure_text(said: bytes) -> str:
    """What a step printed, decoded and bounded for a page."""
    return bounded_failure(said.decode(errors="replace").strip())


MAXIMUM_NAME_BYTES: Final = 255


def is_a_plain_folder_name(candidate: str) -> bool:
    """Whether the candidate is a folder's own name and nothing besides."""
    return (
        candidate not in _NAMES_NO_FOLDER
        and candidate.isprintable()
        and not _NEVER_IN_A_FOLDER_NAME.intersection(candidate)
    )


def normalized_folder(typed: str) -> str:
    """The folder as it is kept: no surrounding space, no one trailing slash."""
    stripped = typed.strip()
    if len(stripped) > 1 and stripped.endswith("/"):
        return stripped[:-1]
    return stripped


def is_a_folder_path(folder: str) -> bool:
    """Whether the folder is empty, or a `/` path of plain names within their limit."""
    return folder == "" or all(
        is_a_plain_folder_name(element) and len(element.encode()) <= MAXIMUM_NAME_BYTES
        for element in folder.split("/")
    )


def talk_address(slug: str) -> str:
    """Where a deck's built talk stands, and what it is built against.

    A build writes its own asset links against this address, so the string the
    build is given and the address the talk host delivers it at are the one value.
    """
    return f"{DECK_PATH}/{slug}/"


# The Source board draws three runs, and that page is the first reader of the
# log, so the table keeps the same three: older rows have no caller.
RECENT_SOURCE_RUNS: Final = 3


class AccessKind(StrEnum):
    """How a source is read, derived from its URL's scheme and nothing else.

    HTTPS may carry a token; SSH and the scp form are a deploy key. An address
    naming neither is refused rather than stored as a third kind.
    """

    HTTPS = "https-token"
    SSH = "ssh-deploy-key"


# Only these spellings of a remote address are an access. Every other
# spelling, however git or curl would read it, could name a different host than
# the one a person sees, so none of them may carry a secret. The authority is
# checked character by character, because curl, git and ssh each end it at a
# different place. The path of an ssh address holds no bracket, because git
# reads an `@[` anywhere in the address as the start of the host ssh contacts;
# an https path is only ever sent to the one host the authority names.
_HOST: Final = r"(?:[A-Za-z0-9.-]+|\[(?P<ipv6>[0-9A-Fa-f:.]+)\])"
_PORT: Final = r"(?::[0-9]+)?"
_HTTPS_PATH: Final = r"[^\s\\]*"
_SCP_PATH: Final = r"[^\s\\\[\]]*"
_SSH_URL_PATH: Final = r"[^\s\\\[\]%?#]*"
_LOGIN_NAME: Final = r"[A-Za-z0-9._~-]+"
_HTTPS_URL: Final = re.compile(rf"https://{_HOST}{_PORT}/{_HTTPS_PATH}")
_SSH_URL: Final = re.compile(
    rf"ssh://(?:{_LOGIN_NAME}@)?{_HOST}{_PORT}/{_SSH_URL_PATH}"
)
_SCP_ADDRESS: Final = re.compile(rf"{_LOGIN_NAME}@{_HOST}:{_SCP_PATH}")


def _names_a_host(address: re.Match[str] | None) -> bool:
    """Whether the match is an address whose bracketed host, if any, is IPv6.

    git strips the brackets from `[name]` and ssh then resolves `name`, so a
    bracket that does not hold an IPv6 literal names a host the person cannot
    read off the address.
    """
    if address is None:
        return False
    literal = address.group("ipv6")
    if literal is None:
        return True
    try:
        IPv6Address(literal)
    except ValueError:
        return False
    return True


def _remote_access_kind_of(url: str) -> AccessKind | None:
    if _names_a_host(_HTTPS_URL.fullmatch(url)):
        return AccessKind.HTTPS
    if _names_a_host(_SSH_URL.fullmatch(url)) or _names_a_host(
        _SCP_ADDRESS.fullmatch(url)
    ):
        return AccessKind.SSH
    return None


def access_kind_of(url: str) -> AccessKind | None:
    """The access the URL's scheme names, or nothing when it names none.

    HTTPS may carry a token; SSH and the scp form (`git@host:path`) are a
    deploy key. Anything else is not an access this product has, and that
    includes `file://` and bare paths, a remote address whose host could be read
    two ways and any address holding a control character.
    """
    if any(unicodedata.category(character) == "Cc" for character in url):
        return None
    return _remote_access_kind_of(url)


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceWrite:
    """What the store is given to insert: the row, the access value, and the hash."""

    name: str
    url: str
    ref: str
    owner_id: str
    access_secret: str
    hook_secret_hash: bytes
    folder: str = ""
    # The public half of a deploy key, in clear beside the encrypted private
    # half; nothing while the source carries an HTTPS token or no secret.
    public_key: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Source:
    """A git repository decks are mirrored from, holding no secret value."""

    id: str
    name: str
    url: str
    ref: str
    owner_id: str
    public_key: str | None = None
    # The repository-relative folder this source's decks stand directly under;
    # empty means the top of the repository.
    folder: str = ""

    def is_owned_by(self, viewer: str) -> bool:
        """Whether the account owns this source."""
        return self.owner_id == viewer

    def deck_path(self, name: str) -> str:
        """Where the deck folder of that name stands in the repository."""
        return f"{self.folder}/{name}" if self.folder else name


# A draft nobody creates a source from is discarded after this long (operator
# ruling 07.09.2026), and reused on every Add opened before then.
DRAFT_MAX_AGE: Final = timedelta(days=1)


@dataclass(frozen=True, slots=True, kw_only=True)
class DeployKeyDraft:
    """An admin's own unbound SSH keypair: what the Add form shows and binds.

    Server-held, keyed by the admin who owns it rather than by session, so a reload
    still shows the key the operator may already have pasted into the host. It is
    never a source.
    """

    id: str
    owner_id: str
    public_key: str
    private_key: str
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckFolder:
    """A folder of a mirrored source as it stands at one commit."""

    name: str
    file_names: frozenset[str]
    title: str | None
    changed_at: datetime
    commit: str


class SourceRunOutcome(StrEnum):
    """Whether a poll of a source found its newest commit or could not.

    Closed to these two. The third word a board may show — "never fetched" —
    is not a value here: a source nobody has polled yet has no run at all, so
    that case is told apart by the absence of a `SourceRun`, not by a member
    of this enum.
    """

    SUCCESS = "success"
    FAILURE = "failure"


class SourceRunFailure(StrEnum):
    """Why a poll failed, in this product's own words, not `presentator_gitmirror`'s.

    A separate enum from `presentator_gitmirror.model.ConnectionState` keeps that
    package's exact wording from reaching a board by accident; the adapter,
    which already speaks both vocabularies, owns the translation between them.
    """

    CREDENTIAL_UNRESOLVABLE = "credential-unresolvable"
    REFUSED = "refused"
    FAILED = "failed"
    UNREACHABLE = "unreachable"
    HOST_KEY_REFUSED = "host-key-refused"

    @property
    def is_refusal(self) -> bool:
        """Whether the read was refused rather than broken.

        The fetch's log line and the source's listed state both read this one
        answer. A login the host turned down and a host that answers with
        another key than its pinned one are refusals the person mends at the
        source or its host. A stored credential the instance cannot produce
        is a fault of the instance's own state, such as a restore without its
        key file, and warns like a host that never answers.
        """
        match self:
            case SourceRunFailure.REFUSED | SourceRunFailure.HOST_KEY_REFUSED:
                return True
            case (
                SourceRunFailure.CREDENTIAL_UNRESOLVABLE
                | SourceRunFailure.FAILED
                | SourceRunFailure.UNREACHABLE
            ):
                return False
            case _:
                assert_never(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class SourcePoll:
    """What one poll of a source found: its folders and the commit reached.

    A source nobody could read carries no folders and no commit, only the
    reason; a source that answered carries both, even when it carries no
    folder at all.
    """

    folders: tuple[DeckFolder, ...] | None
    commit: str | None
    failure: SourceRunFailure | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ConnectionCheckResult:
    """What a bounded probe of an unsaved source found, without writing anything.

    No failure and a commit is reachable; a failure and no commit is not. A
    probe may carry git's sanitised first line for any failure, and
    `as_answered` keeps it only for `SourceRunFailure.FAILED`. The fingerprint is
    the proof the form later needs to create what this probe found, and
    travels only when the state is reachable.
    """

    failure: SourceRunFailure | None
    commit: str | None
    detail: str | None
    fingerprint: str | None = None

    def as_answered(self) -> ConnectionCheckResult:
        """This result with git's line dropped unless the failure is `failed`."""
        if self.failure is SourceRunFailure.FAILED:
            return self
        return ConnectionCheckResult(
            failure=self.failure,
            commit=self.commit,
            detail=None,
            fingerprint=self.fingerprint,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceRun:
    """One poll of a source, kept so a board can show that it was ever tried.

    The commit and the reason are each the other's absence: a run that reached
    the source carries the commit it found and no reason, one that did not
    carries the reason and no commit.
    """

    source_id: str
    at: datetime
    outcome: SourceRunOutcome
    commit: str | None
    reason: SourceRunFailure | None


# The page a built talk opens on, in the talk's own root: the build checks the
# file the talk host serves, so both name it through this one value.
TALK_PAGE: Final = "index.html"


@dataclass(frozen=True, slots=True, kw_only=True)
class Artefacts:
    """What one run of the build left on disk: a talk to serve, and its PDF."""

    directory: Path
    pdf: Path


class BuildFailureReason(StrEnum):
    """Why a build produced nothing; the codes a page words in its own language."""

    TOOLCHAIN = "toolchain"
    NO_WORDS = "no-words"
    OUTPUT_MEGABYTES = "output-megabytes"
    OUTPUT_ENTRIES = "output-entries"
    OUTPUT_SHAPE = "output-shape"
    DECK_MEGABYTES = "deck-megabytes"
    DECK_PATHS = "deck-paths"
    STORE = "store"
    INTERRUPTED = "interrupted"


# The counts each reason names, and no others.
_COUNTS_NAMED: Final = {
    BuildFailureReason.OUTPUT_MEGABYTES: frozenset(
        {"written_megabytes", "allowed_megabytes"}
    ),
    BuildFailureReason.OUTPUT_ENTRIES: frozenset({"allowed_entries"}),
    BuildFailureReason.DECK_MEGABYTES: frozenset(
        {"allowed_megabytes", "allowed_entries"}
    ),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class BuildFailure:
    """That a build produced nothing, and why, as data and never as a sentence.

    The text is the toolchain's own words, bounded by `bounded_failure`, and
    only a `toolchain` reason carries it. A server refusal carries the counts
    its sentence names; `no-words` is a run given up on, or one that printed
    nothing at all; `store` is a build the object store did not take;
    `interrupted` is a build whose process ended before it reported back. A
    combination a reason does not name is refused on construction.
    """

    reason: BuildFailureReason
    text: str | None = None
    written_megabytes: int | None = None
    allowed_megabytes: int | None = None
    allowed_entries: int | None = None

    def __post_init__(self) -> None:
        """Refuse a text off `toolchain` and a count the reason does not name."""
        counts = {
            "written_megabytes": self.written_megabytes,
            "allowed_megabytes": self.allowed_megabytes,
            "allowed_entries": self.allowed_entries,
        }
        named = _COUNTS_NAMED.get(self.reason, frozenset())
        held = frozenset(name for name, count in counts.items() if count is not None)
        if held != named or (self.text is not None) != (
            self.reason is BuildFailureReason.TOOLCHAIN
        ):
            message = f"a {self.reason} failure cannot carry this text and these counts"
            raise ValueError(message)

    @classmethod
    def without_words(cls) -> BuildFailure:
        """Nothing reached the server."""
        return cls(reason=BuildFailureReason.NO_WORDS)

    @classmethod
    def said(cls, text: str | None) -> BuildFailure:
        """The toolchain's words, or `no-words` where it printed none."""
        if not text:
            return cls.without_words()
        return cls(reason=BuildFailureReason.TOOLCHAIN, text=text)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolchainUnavailable:
    """That a build never reached a step, so it says nothing about the deck.

    A deck whose build ends this way has had no attempt: the toolchain was not
    there to be asked, which is a fault of this instance and not of the commit.
    """


_TOOLCHAIN_DIGEST: Final = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ToolchainIdentity:
    """Which toolchain a build ran under: the SHA-256 of its project, as hex."""

    digest: str

    def __post_init__(self) -> None:
        """Refuse anything but 64 lowercase hex digits."""
        if _TOOLCHAIN_DIGEST.fullmatch(self.digest) is None:
            message = "a toolchain identity is 64 lowercase hex digits"
            raise ValueError(message)


@dataclass(frozen=True, slots=True)
class BuildRun:
    """One run of the build: its name, one segment under the root and in the store."""

    name: str

    def __post_init__(self) -> None:
        """Refuse a name that reaches anywhere but one directory under the root."""
        if self.name in {"", ".", ".."} or Path(self.name).name != self.name:
            message = f"{self.name!r} is not one name directly under the builds root"
            raise ValueError(message)


@dataclass(frozen=True, slots=True, kw_only=True)
class RunLeft:
    """What of a run a removal could not take away.

    `directory` is the run's directory still on this disk, relative to the data
    volume; `in_store` says the store did not delete its objects, which are no
    directory anyone could name.
    """

    directory: PurePosixPath | None
    in_store: bool


class BuildStoreUnavailableError(Exception):
    """The store did not answer for a run this process holds no copy of.

    The run may well exist: what is asked for is unavailable, not missing.
    """


class UnplacedBuildError(ValueError):
    """A stored build whose run is no single name under the builds root."""

    def __init__(self, source_id: str) -> None:
        """Name the source whose row carries it by its key, never the stored value."""
        self.source_id = source_id
        super().__init__(
            f"source {source_key_of(source_id)} has a build whose run is no single name"
            " under the builds root"
        )


def run_name_holding(talk: Path) -> str:
    """The name of the run whose output holds this talk, as `<run>/out/talk`."""
    return talk.parent.parent.name


@dataclass(frozen=True, slots=True, kw_only=True)
class Build:
    """The talk a deck delivers, the commit and toolchain it was built under, and when.

    They travel together because they switch together: a page that named a
    build time of one commit beside the run of another would lie about
    what is on the screen. No toolchain is a build made before a deck recorded
    it, which matches no identity. The run names the build in the store every
    process serves it from.
    """

    run: BuildRun
    commit: str
    built_at: datetime
    toolchain: ToolchainIdentity | None


class BuildOutcome(StrEnum):
    """How the build a deck last started ended, while it is not its talk yet."""

    RUNNING = "running"
    FAILED = "failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class BuildAttempt:
    """The build a deck last started, under which toolchain, until it became its talk.

    A running attempt is one nothing has reported back about yet and carries no
    failure; a failed one carries what its toolchain said, or nothing where no
    words reached the server at all. The successful switch clears the record,
    so a deck carries an attempt only while there is something to say about it.
    """

    commit: str
    started_at: datetime
    outcome: BuildOutcome
    failure: BuildFailure | None
    toolchain: ToolchainIdentity | None

    def failed_with(self, failure: BuildFailure) -> BuildAttempt:
        """This attempt, closed as failed, keeping the moment it started."""
        return BuildAttempt(
            commit=self.commit,
            started_at=self.started_at,
            outcome=BuildOutcome.FAILED,
            failure=failure,
            toolchain=self.toolchain,
        )


class DeckState(StrEnum):
    """What the list and the deck page say a deck is, in one word.

    It is read off the talk that stands and the attempt beside it, never
    stored: two records that can each be written on their own would otherwise
    disagree about one deck. A known window: between a run leaving the store
    and the next refresh, a deck reads ready while its talk answers 404; the
    refresh rebuilds it.
    """

    READY = "ready"
    BUILDING = "building"
    FAILED = "failed"
    NEVER_BUILT = "never-built"


@dataclass(frozen=True, slots=True, kw_only=True)
class Deck:
    """A talk. The folder name is the identity; the title only shows."""

    slug: str
    title: str
    changed_at: datetime
    owner_id: str
    source_id: str
    commit: str
    build: Build | None
    attempt: BuildAttempt | None

    def is_owned_by(self, viewer: str) -> bool:
        """Whether the account owns this talk; only its owner may see it."""
        return self.owner_id == viewer

    def carrying(self, attempt: BuildAttempt) -> Deck:
        """This talk with the build it last started replaced."""
        return Deck(
            slug=self.slug,
            title=self.title,
            changed_at=self.changed_at,
            owner_id=self.owner_id,
            source_id=self.source_id,
            commit=self.commit,
            build=self.build,
            attempt=attempt,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ListedDeck:
    """One row of the deck list, with the state the row shows."""

    slug: str
    title: str
    state: DeckState
    changed_at: datetime


class SourceState(StrEnum):
    """What the sources list says a source is, read off its newest run.

    No run is never-fetched and a successful run is reachable. A host that
    never answers and a credential the instance could not resolve share one
    word, error; the run's reason tells them apart. A refused login and a host
    that answered with something else keep their own words.
    """

    REACHABLE = "reachable"
    ERROR = "error"
    REFUSED = "refused"
    FAILED = "failed"
    NEVER_FETCHED = "never-fetched"


@dataclass(frozen=True, slots=True, kw_only=True)
class ListedSource:
    """One row of the sources list: where it is, how it stands and its newest run."""

    name: str
    url: str
    access: AccessKind | None
    state: SourceState
    reason: SourceRunFailure | None
    fetched_at: datetime | None
    owned_by_viewer: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class ShownSourceRun:
    """One recent poll as the source page shows it: when, commit, or why not."""

    outcome: SourceRunOutcome
    state: SourceState
    at: datetime
    commit: str | None
    reason: SourceRunFailure | None


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceFetch:
    """What one fetch of a source changed.

    The run is None exactly when another refresh held the lock, and then every
    count is 0: the fetch did nothing, and says so rather than "nothing new".
    """

    run: ShownSourceRun | None
    decks_built: int
    builds_failed: int
    decks_removed: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceDeck:
    """A deck this source carries, named the way the page's chips name it."""

    slug: str
    title: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SourcePage:
    """What one source's page says: is it working, and what comes from it."""

    name: str
    url: str
    folder: str
    access: AccessKind | None
    state: SourceState
    reason: SourceRunFailure | None
    fetched_at: datetime | None
    public_key: str | None
    owned_by_viewer: bool
    runs: tuple[ShownSourceRun, ...]
    decks: tuple[SourceDeck, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceRemoval:
    """What removing a source takes with it: its name, its decks, its runs.

    Read before anything is deleted, so a confirm can name this and a person
    can still say no; the same value stands for what the list then reports
    as gone, because nothing changes between the two.
    """

    name: str
    deck_count: int
    run_count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class ShownAttempt:
    """The build a deck page reports on: its commit, when it started, and what broke."""

    commit: str
    started_at: datetime
    outcome: BuildOutcome
    failure: BuildFailure | None


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckPage:
    """What a deck's own page says about it before anyone speaks."""

    slug: str
    title: str
    source: str | None
    commit: str
    built_at: datetime | None
    state: DeckState
    attempt: ShownAttempt | None
    # The themes this instance's toolchain carries, or nothing
    # while its project cannot be read: an empty set is never shown as if it
    # were the real one (R3).
    themes: tuple[str, ...] | None

    @property
    def views_open(self) -> bool:
        """Whether a view can be opened: a talk is delivered and no build runs.

        A build that is running may deliver a half-written talk at any moment,
        so the two views are not offered while one runs.
        """
        return self.built_at is not None and self.state is not DeckState.BUILDING
