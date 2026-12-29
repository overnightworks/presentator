"""The build worker's self-check: the facts it reads and the predicates it judges."""

import ctypes
import grp
import os
import pwd
import resource
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path, PurePosixPath

from presentator.host.worker_scratch import (
    OPEN_DIRECTORY_MODE,
    QUEUE_MOUNT,
    ROOT_MODE,
    SHARED_MEMORY_MOUNT,
    TEMPORARY_MOUNT,
    VITE_DIRECTORY,
    WORK_MOUNT,
    Scratch,
    read_scratch,
    scratch_empty,
)
from presentator.host.worker_settings import worker_settings_variables
from presentator.host.worker_termination import list_process_ids

WORKER_CAPABILITIES = 0xE0
MAXIMUM_PROCESSES = 512
RUNTIME_USER = "presentator"
BUILD_USER = "presentator-build"
WIRE_USER = "presentator-wire"
BUILD_IDENTITY = (61001, 61001)
WIRE_IDENTITY = (61002, 61002)
NO_CAPABILITIES = "0" * 16
CGROUP_DIRECTORY = "sys/fs/cgroup"
PROCESS_TABLE = "proc"
RUNTIME_PLACED_PARENT = "0"
PROCESS_LIMITS_FILE = "proc/self/limits"
PROCESS_LIMIT_ROW = "Max processes"
GROUP_AND_OTHERS_WRITE = stat.S_IWGRP | stat.S_IWOTH
DOCKER_SOCKETS = ("run/docker.sock", "var/run/docker.sock")
CONTAINERD_SOCKETS = (
    "run/containerd/containerd.sock",
    "run/k3s/containerd/containerd.sock",
)
SERVICE_ACCOUNT_DIRECTORY = "var/run/secrets/kubernetes.io"
EXPOSED_PATHS = (*CONTAINERD_SOCKETS, SERVICE_ACCOUNT_DIRECTORY)
TERMINATION_LOG = "dev/termination-log"
TERMINATION_LOG_MODE = 0o644
# The mount roots a pod's kubelet creates, and the mode `mounts` requires of each.
MOUNT_ROOT_MODES = {
    WORK_MOUNT: ROOT_MODE,
    TEMPORARY_MOUNT: OPEN_DIRECTORY_MODE,
    SHARED_MEMORY_MOUNT: OPEN_DIRECTORY_MODE,
    TERMINATION_LOG: TERMINATION_LOG_MODE,
}
MASKED_AREAS = ("proc", "sys")
# Where the pod mounts the Secret that holds the hello key.
KEY_MOUNT = "run/secrets/build-worker-key"
# The empty name is the root mount.
JUDGED_MOUNTS = frozenset({"", QUEUE_MOUNT, *MOUNT_ROOT_MODES})
TOOLCHAIN_PROJECT = "app/slidev"
SLIDEV_BINARY = f"{TOOLCHAIN_PROJECT}/node_modules/.bin/slidev"
SLIDEV_PACKAGE = f"{TOOLCHAIN_PROJECT}/node_modules/@slidev/cli"
COREPACK_DIRECTORY = "opt/corepack"
PLAYWRIGHT_DIRECTORY = "opt/ms-playwright"
HEADLESS_SHELL_PATTERN = (
    f"{PLAYWRIGHT_DIRECTORY}/chromium_headless_shell-*/"
    "chrome-headless-shell-linux64/chrome-headless-shell"
)
VITE_CACHE_TARGET = f"/{WORK_MOUNT}/{VITE_DIRECTORY}"
# The names the kubelet injects into every container for the `kubernetes` service.
KUBERNETES_ENVIRONMENT_KEYS = frozenset(
    {
        "KUBERNETES_SERVICE_HOST",
        "KUBERNETES_SERVICE_PORT",
        "KUBERNETES_SERVICE_PORT_HTTPS",
        "KUBERNETES_PORT",
        "KUBERNETES_PORT_443_TCP",
        "KUBERNETES_PORT_443_TCP_PROTO",
        "KUBERNETES_PORT_443_TCP_PORT",
        "KUBERNETES_PORT_443_TCP_ADDR",
    }
)
# The image's and its base's keys, logline's two, the runtime's HOSTNAME, Python's
# own LC_CTYPE.
ALLOWED_ENVIRONMENT_KEYS = frozenset(
    {
        "HOME",
        "PLAYWRIGHT_BROWSERS_PATH",
        "COREPACK_HOME",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON_INSTALL_DIR",
        "UV_COMPILE_BYTECODE",
        "UV_NO_CACHE",
        "PATH",
        "PRESENTATOR_MIRRORS",
        "PRESENTATOR_BUILDS",
        "PRESENTATOR_TOOLCHAIN",
        "PRESENTATOR_LOBBY_BUILD",
        "PRESENTATOR_HOST",
        "NODE_VERSION",
        "YARN_VERSION",
        "SERVICE_VERSION",
        "LOG_LEVEL",
    }
    | {"HOSTNAME", "LC_CTYPE"}
    | KUBERNETES_ENVIRONMENT_KEYS
    | worker_settings_variables()
)

# The probe sends one datagram to a documentation address of each family, off the
# loopback, and prints how each ended, IPv4 first.
SEND_PROBE_PROGRAM = """\
import errno
import socket


def end_of(family, address):
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.sendto(b"probe", address)
    except OSError as refused:
        return errno.errorcode[refused.errno]
    return "sent"


print(
    end_of(socket.AF_INET, ("192.0.2.1", 9)),
    end_of(socket.AF_INET6, ("2001:db8::1", 9)),
)
"""
SEND_PROBE_SECONDS = 5.0
SEND_DROPPED = "EPERM"
# A pod with no IPv6 route ends the send at the route lookup, before the packet
# filter sees it; nothing leaves by that path either.
SEND_WITHOUT_IPV6_PATH = frozenset({"ENETUNREACH", "EADDRNOTAVAIL", "EAFNOSUPPORT"})
# The controller and the two uids that run a deck's code, each in its own process.
PROBED_IDENTITIES: tuple[tuple[int, int] | None, ...] = (
    None,
    BUILD_IDENTITY,
    WIRE_IDENTITY,
)
PR_GET_DUMPABLE = 3
PR_SET_DUMPABLE = 4


class Predicate(StrEnum):
    """A self-check predicate, named in refusal order."""

    NON_DUMPABLE = "non-dumpable"
    CAPABILITIES = "capabilities"
    MOUNTS = "mounts"
    EGRESS = "egress"
    RESOURCE_BOUNDS = "resource-bounds"
    IDENTITIES = "identities"
    ENVIRONMENT = "environment"
    PID_ONE = "pid-one"
    ALONE = "alone"
    SCRATCH = "scratch"
    TOOLCHAIN = "toolchain"


@dataclass(frozen=True)
class Identity:
    """The process identity and the users the image created."""

    uid: int
    euid: int
    gid: int
    supplementary_gids: tuple[int, ...]
    runtime_uid: int
    runtime_gid: int
    users: Mapping[str, tuple[int, int]]


@dataclass(frozen=True)
class Toolchain:
    """What the sealed container holds of the build toolchain."""

    slidev_mode: int | None
    corepack_mode: int | None
    headless_shell_modes: tuple[int | None, ...]
    vite_link_target: str | None


@dataclass(frozen=True)
class RootFacts:
    """The type and mode of a mount's root, and who owns it."""

    mode: int
    owner_uid: int


@dataclass(frozen=True)
class Mounts:
    """What the pod's mounts, their roots and the paths over them look like."""

    root_read_only: bool
    mountinfo: str
    docker_socket_present: bool
    table_roots: Mapping[str, RootFacts]
    other_roots: Mapping[str, RootFacts]
    exposed_path_present: bool


@dataclass(frozen=True)
class ResourceBounds:
    """The cgroup bounds and the process limit the container runs under."""

    memory_max: str
    process_limit: tuple[str, str]


@dataclass(frozen=True)
class Snapshot:
    """Everything the self-check reads, taken once."""

    dumpable: int
    process_status: str
    mounts: Mounts
    resource_bounds: ResourceBounds
    sends: tuple[str, ...]
    identity: Identity
    environment_keys: frozenset[str]
    pid: int
    descendants: int
    scratch: Scratch
    toolchain: Toolchain
    unreadable: frozenset[Predicate] = frozenset()


def status_fields(process_status: str) -> dict[str, str]:
    """The name and value of each line of a process status file."""
    fields = (line.partition(":") for line in process_status.splitlines())
    return {name: value.strip() for name, _, value in fields}


def _capabilities_sealed(snapshot: Snapshot) -> bool:
    fields = status_fields(snapshot.process_status)
    worker = f"{WORKER_CAPABILITIES:016x}"
    return (
        fields.get("CapEff") == worker
        and fields.get("CapPrm") == worker
        and fields.get("CapInh") == NO_CAPABILITIES
        and fields.get("CapAmb") == NO_CAPABILITIES
        and int(fields.get("CapBnd", "-1"), 16) & ~WORKER_CAPABILITIES == 0
        and fields.get("NoNewPrivs") == "1"
        and fields.get("Seccomp") == "2"
    )


def _mount_table(mountinfo: str) -> dict[str, tuple[str, frozenset[str]]]:
    table: dict[str, tuple[str, frozenset[str]]] = {}
    for line in mountinfo.splitlines():
        head, _, tail = line.partition(" - ")
        fields = head.split()
        mount = fields[4].removeprefix("/")
        table[mount] = (tail.split()[0], frozenset(fields[5].split(",")))
    return table


def _in_masked_area(mount: str) -> bool:
    return any(PurePosixPath(mount).is_relative_to(area) for area in MASKED_AREAS)


def _is_key_volume(
    mount: str, mounted: tuple[str, frozenset[str]], root: RootFacts
) -> bool:
    """The key's read-only tmpfs, whose root the kubelet opens to all."""
    filesystem, options = mounted
    return (
        mount == KEY_MOUNT
        and filesystem == "tmpfs"
        and "ro" in options
        and stat.S_ISDIR(root.mode)
        and root.owner_uid == 0
    )


def _other_root_admitted(
    mount: str, mounted: tuple[str, frozenset[str]], root: RootFacts | None
) -> bool:
    if root is None:
        return False
    filesystem, options = mounted
    if _in_masked_area(mount) and (
        stat.S_ISCHR(root.mode) or (filesystem == "tmpfs" and "ro" in options)
    ):
        return True
    if _is_key_volume(mount, mounted, root):
        return True
    return (
        (stat.S_ISDIR(root.mode) or stat.S_ISREG(root.mode))
        and root.owner_uid == 0
        and not root.mode & GROUP_AND_OTHERS_WRITE
    )


def _fixed_up(root: RootFacts | None, mode: int) -> bool:
    return (
        root is not None
        and not stat.S_ISLNK(root.mode)
        and root.owner_uid == 0
        and stat.S_IMODE(root.mode) == mode
    )


def _mount_table_sealed(mounts: Mounts) -> bool:
    table = _mount_table(mounts.mountinfo)
    return (
        all(
            mount in table and table[mount][0] == "tmpfs"
            for mount in MOUNT_ROOT_MODES
            if mount != TERMINATION_LOG
        )
        and table.get(QUEUE_MOUNT, ("", frozenset()))[0] == "mqueue"
        and all(
            _fixed_up(mounts.table_roots.get(mount), mode)
            for mount, mode in MOUNT_ROOT_MODES.items()
        )
        and all(
            _other_root_admitted(mount, table[mount], mounts.other_roots.get(mount))
            for mount in table.keys() - JUDGED_MOUNTS
        )
    )


def _mounts_sealed(snapshot: Snapshot) -> bool:
    mounts = snapshot.mounts
    return (
        mounts.root_read_only
        and not mounts.docker_socket_present
        and not mounts.exposed_path_present
        and _mount_table_sealed(mounts)
    )


def _sends_dropped(ends: str) -> bool:
    ipv4, _, ipv6 = ends.partition(" ")
    return ipv4 == SEND_DROPPED and ipv6 in {SEND_DROPPED, *SEND_WITHOUT_IPV6_PATH}


def _egress_dropped(snapshot: Snapshot) -> bool:
    return len(snapshot.sends) == len(PROBED_IDENTITIES) and all(
        map(_sends_dropped, snapshot.sends)
    )


def _within_maximum(value: str) -> bool:
    return value.isdecimal() and int(value) <= MAXIMUM_PROCESSES


def _resources_bounded(snapshot: Snapshot) -> bool:
    bounds = snapshot.resource_bounds
    return all(map(_within_maximum, bounds.process_limit)) and (
        bounds.memory_max.isdecimal()
    )


def _identities_sealed(snapshot: Snapshot) -> bool:
    identity = snapshot.identity
    build_user = identity.users.get(BUILD_USER)
    wire_user = identity.users.get(WIRE_USER)
    unusable = {0, identity.runtime_uid, identity.runtime_gid}
    return (
        identity.uid == 0
        and identity.euid == 0
        and identity.gid == 0
        and set(identity.supplementary_gids) <= {0}
        and build_user == BUILD_IDENTITY
        and wire_user == WIRE_IDENTITY
        and not unusable & {*BUILD_IDENTITY, *WIRE_IDENTITY}
    )


def _environment_allowed(snapshot: Snapshot) -> bool:
    return snapshot.environment_keys <= ALLOWED_ENVIRONMENT_KEYS


def _is_pid_one(snapshot: Snapshot) -> bool:
    return snapshot.pid == 1


def _is_alone(snapshot: Snapshot) -> bool:
    return snapshot.descendants == 0


def _toolchain_present(snapshot: Snapshot) -> bool:
    toolchain = snapshot.toolchain
    entries = (
        toolchain.slidev_mode,
        toolchain.corepack_mode,
        *toolchain.headless_shell_modes,
    )
    return (
        len(toolchain.headless_shell_modes) == 1
        and all(
            mode is not None
            and mode & stat.S_IXOTH
            and not mode & GROUP_AND_OTHERS_WRITE
            for mode in entries
        )
        and toolchain.vite_link_target == VITE_CACHE_TARGET
    )


SELF_CHECK: tuple[tuple[Predicate, Callable[[Snapshot], bool]], ...] = (
    (Predicate.NON_DUMPABLE, lambda snapshot: snapshot.dumpable == 0),
    (Predicate.CAPABILITIES, _capabilities_sealed),
    (Predicate.MOUNTS, _mounts_sealed),
    (Predicate.EGRESS, _egress_dropped),
    (Predicate.RESOURCE_BOUNDS, _resources_bounded),
    (Predicate.IDENTITIES, _identities_sealed),
    (Predicate.ENVIRONMENT, _environment_allowed),
    (Predicate.PID_ONE, _is_pid_one),
    (Predicate.ALONE, _is_alone),
    (Predicate.SCRATCH, lambda snapshot: scratch_empty(snapshot.scratch)),
    (Predicate.TOOLCHAIN, _toolchain_present),
)


def _holds(
    predicate: Predicate, judge: Callable[[Snapshot], bool], snapshot: Snapshot
) -> bool:
    if predicate in snapshot.unreadable:
        return False
    try:
        return judge(snapshot)
    except ValueError, IndexError:
        return False


def first_failing_predicate(snapshot: Snapshot) -> Predicate | None:
    """The first predicate, in refusal order, that the snapshot fails.

    A predicate whose facts could not be read or parsed fails.
    """
    return next(
        (name for name, judge in SELF_CHECK if not _holds(name, judge, snapshot)),
        None,
    )


def _capped(limit: int, ceiling: int) -> int:
    return ceiling if limit == resource.RLIM_INFINITY else min(limit, ceiling)


def lowered_process_limit(soft: int, hard: int) -> tuple[int, int]:
    """The soft and hard process limit lowered to at most the maximum, never raised."""
    lowered_hard = _capped(hard, MAXIMUM_PROCESSES)
    return _capped(soft, lowered_hard), lowered_hard


def libc_prctl(option: int, value: int) -> int:
    """Call prctl, raising the errno it sets on failure."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, *[ctypes.c_ulong] * 4]
    libc.prctl.restype = ctypes.c_int
    result = libc.prctl(option, value, 0, 0, 0)
    if result < 0:
        raise OSError(ctypes.get_errno(), "prctl failed")
    return result


def _mode_if_file_or_directory(path: Path) -> int | None:
    try:
        mode = path.stat().st_mode
    except OSError:
        return None
    return mode if stat.S_ISREG(mode) or stat.S_ISDIR(mode) else None


def _vite_link_target(root: Path) -> str | None:
    vite = root / SLIDEV_PACKAGE / "node_modules" / ".vite"
    try:
        return str(vite.readlink())
    except OSError:
        return None


def _read_toolchain(root: Path) -> Toolchain:
    slidev_binary = root / SLIDEV_BINARY
    return Toolchain(
        slidev_mode=_mode_if_file_or_directory(slidev_binary),
        corepack_mode=_mode_if_file_or_directory(root / COREPACK_DIRECTORY),
        headless_shell_modes=tuple(
            map(_mode_if_file_or_directory, root.glob(HEADLESS_SHELL_PATTERN))
        ),
        vite_link_target=_vite_link_target(root),
    )


def _read_identity() -> Identity:
    runtime = pwd.getpwnam(RUNTIME_USER)
    users = {
        user.pw_name: (user.pw_uid, user.pw_gid)
        for user in map(pwd.getpwnam, (BUILD_USER, WIRE_USER))
    }
    return Identity(
        uid=os.getuid(),
        euid=os.geteuid(),
        gid=os.getgid(),
        supplementary_gids=tuple(os.getgroups()),
        runtime_uid=runtime.pw_uid,
        runtime_gid=grp.getgrnam(RUNTIME_USER).gr_gid,
        users=users,
    )


def lstat_if_present(path: Path) -> os.stat_result | None:
    """The lstat of `path`, or None when it does not exist."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _any_present(root: Path, paths: tuple[str, ...]) -> bool:
    return any(lstat_if_present(root / path) is not None for path in paths)


def _root_facts(status: os.stat_result) -> RootFacts:
    return RootFacts(mode=status.st_mode, owner_uid=status.st_uid)


def _read_mounts(root: Path) -> Mounts:
    mountinfo = (root / "proc/self/mountinfo").read_text()
    table_statuses = {
        mount: lstat_if_present(root / mount) for mount in MOUNT_ROOT_MODES
    }
    return Mounts(
        root_read_only=bool(os.statvfs(root).f_flag & os.ST_RDONLY),
        mountinfo=mountinfo,
        docker_socket_present=_any_present(root, DOCKER_SOCKETS),
        table_roots={
            mount: _root_facts(status)
            for mount, status in table_statuses.items()
            if status is not None
        },
        other_roots={
            mount: _root_facts(os.lstat(root / mount))
            for mount in _mount_table(mountinfo).keys() - JUDGED_MOUNTS
        },
        exposed_path_present=_any_present(root, EXPOSED_PATHS),
    )


def _read_cgroup_file(root: Path, name: str) -> str:
    return (root / CGROUP_DIRECTORY / name).read_text().strip()


def _count_descendants(root: Path) -> int:
    """The processes with a parent inside the container.

    The runtime places the container's init and every process it execs into it,
    a readiness probe's among them, with no parent inside; any other process
    descends from the worker or from one of those.
    """
    table = root / PROCESS_TABLE
    descendants = 0
    for process in list_process_ids(table):
        try:
            status = (table / process / "status").read_text()
        except FileNotFoundError, ProcessLookupError:
            continue  # the process ended since the listing
        descendants += status_fields(status)["PPid"] != RUNTIME_PLACED_PARENT
    return descendants


def _read_process_limit(root: Path) -> tuple[str, str]:
    for line in (root / PROCESS_LIMITS_FILE).read_text().splitlines():
        if line.startswith(PROCESS_LIMIT_ROW):
            fields = line.removeprefix(PROCESS_LIMIT_ROW).split()
            if fields[1:]:
                return fields[0], fields[1]
    raise KeyError(PROCESS_LIMIT_ROW)


def _read_resource_bounds(root: Path) -> ResourceBounds:
    return ResourceBounds(
        memory_max=_read_cgroup_file(root, "memory.max"),
        process_limit=_read_process_limit(root),
    )


UNREAD_MOUNTS = Mounts(
    root_read_only=False,
    mountinfo="",
    docker_socket_present=True,
    table_roots={},
    other_roots={},
    exposed_path_present=True,
)
UNREAD_RESOURCE_BOUNDS = ResourceBounds("", ("", ""))
UNREAD_IDENTITY = Identity(-1, -1, -1, (), -1, -1, {})
UNREAD_TOOLCHAIN = Toolchain(None, None, (), None)
UNREAD_SCRATCH = Scratch(frozenset(), {})
UNREAD_SENDS: tuple[str, ...] = ()


class _FactReader:
    """Reads facts, remembering the predicate of each one that failed to read."""

    def __init__(self) -> None:
        self.unreadable: set[Predicate] = set()

    def read[Fact](
        self, predicate: Predicate, reading: Callable[[], Fact], placeholder: Fact
    ) -> Fact:
        try:
            return reading()
        except OSError, KeyError, IndexError, UnicodeDecodeError:
            self.unreadable.add(predicate)
            return placeholder


def send_probes(
    run_program: Callable[..., str],
) -> tuple[str, ...]:
    """What new sockets meet when they send off the loopback, per probed identity.

    The answer holds the IPv4 end and the IPv6 end, apart by a space. Each probe
    runs the datagram program in a process of its own, as the
    identity (the caller's own when None), so what is judged is what a deck's
    code would meet. `run_program` is the runner of that process.
    """
    return tuple(
        run_program(SEND_PROBE_PROGRAM, identity, seconds=SEND_PROBE_SECONDS)
        for identity in PROBED_IDENTITIES
    )


def read_snapshot(root: Path, *, read_sends: Callable[[], tuple[str, ...]]) -> Snapshot:
    """Read the facts the predicates judge, from the filesystem under `root`.

    A fact that cannot be read or decoded marks its predicate unreadable, so the
    self-check judges every predicate in order. The container's process table is
    read first and the scratch places right after it: no other fact is read and
    no child is launched in between. The probes launch children, so they follow.
    """
    facts = _FactReader()
    read = facts.read
    descendants = read(Predicate.ALONE, partial(_count_descendants, root), -1)
    scratch = read(Predicate.SCRATCH, partial(read_scratch, root), UNREAD_SCRATCH)
    dumpable = read(Predicate.NON_DUMPABLE, partial(libc_prctl, PR_GET_DUMPABLE, 0), -1)
    process_status = read(
        Predicate.CAPABILITIES, (root / "proc/self/status").read_text, ""
    )
    mounts = read(Predicate.MOUNTS, partial(_read_mounts, root), UNREAD_MOUNTS)
    resource_bounds = read(
        Predicate.RESOURCE_BOUNDS,
        partial(_read_resource_bounds, root),
        UNREAD_RESOURCE_BOUNDS,
    )
    return Snapshot(
        dumpable=dumpable,
        process_status=process_status,
        mounts=mounts,
        resource_bounds=resource_bounds,
        sends=read(Predicate.EGRESS, read_sends, UNREAD_SENDS),
        identity=read(Predicate.IDENTITIES, _read_identity, UNREAD_IDENTITY),
        environment_keys=frozenset(os.environ),
        pid=os.getpid(),
        descendants=descendants,
        scratch=scratch,
        toolchain=read(
            Predicate.TOOLCHAIN, partial(_read_toolchain, root), UNREAD_TOOLCHAIN
        ),
        unreadable=frozenset(facts.unreadable),
    )
