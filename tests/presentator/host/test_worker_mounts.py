"""The worker fixes up its mount roots and judges the pod's mounts."""

import errno
import os
import socket
import stat
from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from logline.testing import LogStream

from presentator.host import worker, worker_self_check
from presentator.host.worker import Boundary
from presentator.host.worker_scratch import (
    OPEN_DIRECTORY_MODE,
    QUEUE_MOUNT,
    SCRATCH_ROOTS,
    SHARED_MEMORY_MOUNT,
    TEMPORARY_MOUNT,
    WORK_MOUNT,
)
from presentator.host.worker_self_check import (
    BUILD_IDENTITY,
    CONTAINERD_SOCKETS,
    DOCKER_SOCKETS,
    KEY_MOUNT,
    MOUNT_ROOT_MODES,
    SERVICE_ACCOUNT_DIRECTORY,
    TERMINATION_LOG,
    UNREAD_MOUNTS,
    WIRE_IDENTITY,
    WORKER_CAPABILITIES,
    Mounts,
    Predicate,
    RootFacts,
    Snapshot,
    first_failing_predicate,
)
from tests.presentator.host.support.audit_recording import (
    LAUNCH_EVENTS,
    READ_EVENTS,
    audit_recording,
)
from tests.presentator.host.support.sealed_snapshot import (
    POD_MOUNTS,
    READ_ONLY,
    READ_WRITE,
    SEALED_STATUS,
    SYSV_HEADERS,
    PodMount,
    read_sealed_snapshot,
    read_staged_root_as_sealed_process,
    sealed_snapshot,
    write_pod_mountinfo,
)
from tests.presentator.host.support.worker_boundary import (
    CHECK,
    SERVE,
    boundary_over,
)
from tests.presentator.host.support.worker_lines import refusal_reasons

pytestmark = pytest.mark.integration

MOUNTS = Predicate.MOUNTS
MEMORY_MOUNTS = (WORK_MOUNT, TEMPORARY_MOUNT, SHARED_MEMORY_MOUNT)
BORN_TERMINATION_LOG_MODE = 0o666
CAP_MKNOD = 27
OUTSIDE_MODE = 0o700
RUNTIME_UID = sealed_snapshot().identity.runtime_uid
CHECK_OR_START = [SERVE, CHECK]
KERNEL_MOUNTINFO = """\
903 722 0:196 / / ro,relatime master:318 - overlay overlay rw
904 903 0:199 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
905 903 0:201 / /work rw,relatime - tmpfs tmpfs rw,size=1048576k
906 903 0:202 / /tmp rw,relatime - tmpfs tmpfs rw,size=524288k
907 903 0:203 / /dev/shm rw,relatime - tmpfs tmpfs rw,size=524288k
908 903 0:204 / /run/secrets/build-worker-key ro,relatime - tmpfs tmpfs rw
909 903 259:2 /kubelet/log /dev/termination-log rw,relatime - ext4 /dev/sda1 rw
910 903 0:195 / /dev/mqueue rw,nosuid,nodev,noexec,relatime - mqueue mqueue rw
911 903 259:2 /kubelet/hostname /etc/hostname ro,relatime - ext4 /dev/sda1 rw
912 904 0:205 / /proc/acpi ro,relatime - tmpfs tmpfs ro
913 904 0:200 /null /proc/masked/null rw,nosuid,relatime - tmpfs tmpfs rw
"""


@pytest.fixture
def pod(sealed_root: Path) -> Path:
    return sealed_root


@pytest.fixture
def fix_up_then_read_events(pod: Path) -> list[tuple[str, object]]:
    audit_recording.start()
    try:
        worker.fix_up_mounts(pod)
        read_sealed_snapshot(pod)
    finally:
        audit_recording.stop()
    return audit_recording.events


def judged(root: Path) -> Predicate | None:
    return first_failing_predicate(read_staged_root_as_sealed_process(root))


def remount(root: Path, mount: str, **changes: str) -> None:
    write_pod_mountinfo(
        root,
        [replace(row, **changes) if row.mount == mount else row for row in POD_MOUNTS],
    )


def unmount(root: Path, mount: str) -> None:
    write_pod_mountinfo(root, [row for row in POD_MOUNTS if row.mount != mount])


def mount_extra(root: Path, row: PodMount) -> None:
    write_pod_mountinfo(root, [*POD_MOUNTS, row])


def stage_directory(root: Path, name: str, mode: int) -> None:
    directory = root / name
    directory.mkdir(parents=True)
    directory.chmod(mode)


def link_to_host_devices(root: Path, area: str) -> str:
    (root / area).mkdir(exist_ok=True)
    (root / area / "devices").symlink_to("/dev")
    return f"{area}/devices/null"


def with_owner(snapshot: Snapshot, mount: str, uid: int) -> Snapshot:
    def owned(roots: Mapping[str, RootFacts]) -> dict[str, RootFacts]:
        return {
            path: replace(facts, owner_uid=uid) if path == mount else facts
            for path, facts in roots.items()
        }

    return replace(
        snapshot,
        mounts=replace(
            snapshot.mounts,
            table_roots=owned(snapshot.mounts.table_roots),
            other_roots=owned(snapshot.mounts.other_roots),
        ),
    )


def test_the_staged_pod_passes_the_self_check(
    pod: Path,
) -> None:
    assert judged(pod) is None


def test_a_mount_table_spelled_as_the_kernel_writes_it_passes(pod: Path) -> None:
    (pod / "proc/self/mountinfo").write_text(KERNEL_MOUNTINFO)

    assert judged(pod) is None


def test_a_writable_root_refuses(pod: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def writable_root(_root: Path) -> SimpleNamespace:
        return SimpleNamespace(f_flag=0)

    monkeypatch.setattr(worker_self_check.os, "statvfs", writable_root)

    assert judged(pod) == MOUNTS


MEMORY_MOUNT_FAULTS = {
    "not tmpfs": partial(remount, filesystem="ext4"),
    "missing": unmount,
}


@pytest.mark.parametrize("mount", MEMORY_MOUNTS)
@pytest.mark.parametrize(
    "fault", MEMORY_MOUNT_FAULTS.values(), ids=MEMORY_MOUNT_FAULTS.keys()
)
def test_a_memory_mount_that_is_not_tmpfs_or_is_missing_refuses(
    pod: Path, mount: str, fault: Callable[..., None]
) -> None:
    fault(pod, mount)

    assert judged(pod) == MOUNTS


WRONG_MODES = {
    "work not fixed up": (WORK_MOUNT, OPEN_DIRECTORY_MODE),
    "tmp without the sticky bit": (TEMPORARY_MOUNT, 0o777),
    "shared memory without the sticky bit": (SHARED_MEMORY_MOUNT, 0o777),
    "termination log as born": (TERMINATION_LOG, BORN_TERMINATION_LOG_MODE),
}


@pytest.mark.parametrize(
    ("mount", "mode"), WRONG_MODES.values(), ids=WRONG_MODES.keys()
)
def test_a_table_root_in_the_wrong_mode_refuses(
    pod: Path, mount: str, mode: int
) -> None:
    (pod / mount).chmod(mode)

    assert judged(pod) == MOUNTS


@pytest.mark.parametrize("mount", MOUNT_ROOT_MODES)
def test_a_table_root_not_owned_by_root_refuses(pod: Path, mount: str) -> None:
    snapshot = read_staged_root_as_sealed_process(pod)

    assert first_failing_predicate(with_owner(snapshot, mount, RUNTIME_UID)) == MOUNTS


def test_an_absent_termination_log_refuses(pod: Path) -> None:
    (pod / TERMINATION_LOG).unlink()

    assert judged(pod) == MOUNTS


def test_an_extra_read_write_directory_open_to_others_refuses(pod: Path) -> None:
    stage_directory(pod, "data", 0o777)
    mount_extra(pod, PodMount("data", READ_WRITE, "ext4"))

    assert judged(pod) == MOUNTS


@pytest.mark.parametrize(
    "uid",
    [BUILD_IDENTITY[0], WIRE_IDENTITY[0], RUNTIME_UID],
    ids=["build", "wire", "runtime"],
)
def test_an_extra_directory_owned_by_a_child_or_the_runtime_refuses(
    pod: Path, uid: int
) -> None:
    stage_directory(pod, "data", 0o755)
    mount_extra(pod, PodMount("data", READ_WRITE, "ext4"))
    snapshot = read_staged_root_as_sealed_process(pod)

    assert first_failing_predicate(snapshot) is None
    assert first_failing_predicate(with_owner(snapshot, "data", uid)) == MOUNTS


@pytest.mark.parametrize("mount", ["etc/presentator", "data/secret"])
def test_a_regular_file_open_to_others_refuses(pod: Path, mount: str) -> None:
    path = pod / mount
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    path.chmod(0o666)
    mount_extra(pod, PodMount(mount, READ_WRITE, "ext4"))

    assert judged(pod) == MOUNTS


def test_the_staged_extra_file_without_others_write_passes(pod: Path) -> None:
    path = pod / "etc/extra"
    path.touch()
    path.chmod(0o644)
    mount_extra(pod, PodMount("etc/extra", READ_ONLY, "ext4"))

    assert judged(pod) is None


@pytest.mark.parametrize("area", ["proc/masked-directory", "sys/masked-directory"])
def test_a_read_only_tmpfs_under_proc_or_sys_passes(pod: Path, area: str) -> None:
    stage_directory(pod, area, OPEN_DIRECTORY_MODE)
    mount_extra(pod, PodMount(area, READ_ONLY, "tmpfs"))

    assert judged(pod) is None


@pytest.mark.parametrize(
    "mount",
    ["etc/presentator", "processes"],
    ids=["elsewhere", "named like a masked area"],
)
def test_a_read_only_tmpfs_outside_the_masked_areas_refuses(
    pod: Path, mount: str
) -> None:
    stage_directory(pod, mount, OPEN_DIRECTORY_MODE)
    mount_extra(pod, PodMount(mount, READ_ONLY, "tmpfs"))

    assert judged(pod) == MOUNTS


@pytest.mark.parametrize(
    ("options", "filesystem"),
    [(READ_WRITE, "tmpfs"), (READ_ONLY, "ext4")],
    ids=["read-write tmpfs", "read-only ext4"],
)
def test_only_a_read_only_tmpfs_is_masked_under_proc(
    pod: Path, options: str, filesystem: str
) -> None:
    stage_directory(pod, "proc/unmasked", OPEN_DIRECTORY_MODE)
    mount_extra(pod, PodMount("proc/unmasked", options, filesystem))

    assert judged(pod) == MOUNTS


MOUNT_FAULTS: dict[str, Callable[[Path], None]] = {
    "a missing message queue directory": lambda root: unmount(root, QUEUE_MOUNT),
    "a tmpfs message queue directory": lambda root: remount(
        root, QUEUE_MOUNT, filesystem="tmpfs"
    ),
    "a read-write key volume": lambda root: remount(
        root, KEY_MOUNT, options=READ_WRITE
    ),
    "an ext4 key volume": lambda root: remount(root, KEY_MOUNT, filesystem="ext4"),
}


@pytest.mark.parametrize("fault", MOUNT_FAULTS.values(), ids=MOUNT_FAULTS.keys())
def test_a_message_queue_directory_or_key_volume_that_is_not_as_sealed_refuses(
    pod: Path, fault: Callable[[Path], None]
) -> None:
    fault(pod)

    assert judged(pod) == MOUNTS


def test_a_key_volume_owned_by_a_child_refuses(pod: Path) -> None:
    snapshot = read_staged_root_as_sealed_process(pod)

    assert (
        first_failing_predicate(with_owner(snapshot, KEY_MOUNT, BUILD_IDENTITY[0]))
        == MOUNTS
    )


@pytest.mark.parametrize("unread_field", [field.name for field in fields(Mounts)])
def test_each_fact_of_the_unread_placeholder_fails_the_mounts_on_its_own(
    unread_field: str,
) -> None:
    snapshot = sealed_snapshot()
    unread = replace(
        snapshot,
        mounts=replace(
            snapshot.mounts, **{unread_field: getattr(UNREAD_MOUNTS, unread_field)}
        ),
    )

    assert first_failing_predicate(unread) == MOUNTS


def test_a_mount_whose_root_was_not_read_refuses(pod: Path) -> None:
    stage_directory(pod, "data", 0o755)
    mount_extra(pod, PodMount("data", READ_WRITE, "ext4"))
    snapshot = read_staged_root_as_sealed_process(pod)
    unread = replace(snapshot, mounts=replace(snapshot.mounts, other_roots={}))

    assert first_failing_predicate(unread) == MOUNTS


@pytest.mark.parametrize("area", ["proc", "sys"])
def test_a_device_bind_under_proc_or_sys_passes(pod: Path, area: str) -> None:
    mount_extra(pod, PodMount(link_to_host_devices(pod, area), READ_WRITE, "tmpfs"))

    assert judged(pod) is None


NOT_GROUP_OR_OTHERS_WRITABLE = 0o644


def make_socket(path: Path) -> None:
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(f"/proc/self/fd/{directory}/{path.name}")
    finally:
        os.close(directory)
    path.chmod(NOT_GROUP_OR_OTHERS_WRITABLE)


def make_fifo(path: Path) -> None:
    os.mkfifo(path)
    path.chmod(NOT_GROUP_OR_OTHERS_WRITABLE)


@pytest.mark.parametrize("make", [make_socket, make_fifo], ids=["socket", "fifo"])
def test_a_socket_or_fifo_root_at_an_unexpected_path_refuses(
    pod: Path, make: Callable[[Path], None]
) -> None:
    (pod / "srv").mkdir()
    make(pod / "srv/endpoint")
    mount_extra(pod, PodMount("srv/endpoint", READ_WRITE, "tmpfs"))

    assert judged(pod) == MOUNTS


def test_a_socket_root_under_proc_refuses(pod: Path) -> None:
    make_socket(pod / "proc/endpoint")
    mount_extra(pod, PodMount("proc/endpoint", READ_WRITE, "tmpfs"))

    assert judged(pod) == MOUNTS


def test_a_character_device_root_outside_proc_and_sys_refuses(pod: Path) -> None:
    (pod / "srv").symlink_to("/dev")
    mount_extra(pod, PodMount("srv/null", READ_WRITE, "tmpfs"))

    assert judged(pod) == MOUNTS


def test_a_mount_point_that_cannot_be_looked_up_refuses_as_unreadable(
    pod: Path,
) -> None:
    mount_extra(pod, PodMount("vanished", READ_WRITE, "ext4"))

    snapshot = read_staged_root_as_sealed_process(pod)

    assert first_failing_predicate(snapshot) == MOUNTS
    assert snapshot.unreadable == {MOUNTS}


def make_present(path: Path) -> None:
    path.touch()


def make_dangling(path: Path) -> None:
    path.symlink_to(path.parent / "nowhere")


@pytest.mark.parametrize("make", [make_present, make_dangling], ids=["file", "link"])
@pytest.mark.parametrize("socket_path", [*DOCKER_SOCKETS, *CONTAINERD_SOCKETS])
def test_a_container_runtime_socket_refuses(
    pod: Path, socket_path: str, make: Callable[[Path], None]
) -> None:
    (pod / socket_path).parent.mkdir(parents=True, exist_ok=True)
    make(pod / socket_path)

    assert judged(pod) == MOUNTS


def test_a_service_account_directory_refuses(pod: Path) -> None:
    (pod / SERVICE_ACCOUNT_DIRECTORY).mkdir(parents=True)

    assert judged(pod) == MOUNTS


def pod_boundary(
    root: Path,
    events: list[str],
    fix_up: Callable[[], None] | None = None,
) -> Boundary:
    def lower() -> None:
        events.append("lower")

    def fix_up_the_pod() -> None:
        events.append("fix-up")
        (fix_up or partial(worker.fix_up_mounts, root))()

    def read() -> Snapshot:
        events.append("read")
        return read_staged_root_as_sealed_process(root)

    return replace(
        boundary_over(sealed_snapshot(), events),
        lower_process_limit=lower,
        fix_up_mounts=fix_up_the_pod,
        read_snapshot=read,
    )


def born_pod(root: Path) -> None:
    (root / WORK_MOUNT).chmod(OPEN_DIRECTORY_MODE)
    (root / TERMINATION_LOG).chmod(BORN_TERMINATION_LOG_MODE)


@pytest.mark.parametrize("arguments", CHECK_OR_START)
def test_a_start_fixes_up_the_born_pod_between_the_lowering_and_the_read(
    pod: Path, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    born_pod(pod)
    events: list[str] = []

    status = worker.main(arguments, pod_boundary(pod, events))

    assert status == 0
    assert events[:5] == ["prctl", "umask", "lower", "fix-up", "read"]
    assert ("serve" in events) is (arguments == SERVE)
    logged = LogStream(capsys.readouterr().out)
    assert refusal_reasons(logged) == []
    assert (
        stat.S_IMODE((pod / WORK_MOUNT).stat().st_mode)
        == (MOUNT_ROOT_MODES[WORK_MOUNT])
    )
    assert (
        stat.S_IMODE((pod / TERMINATION_LOG).stat().st_mode)
        == (MOUNT_ROOT_MODES[TERMINATION_LOG])
    )


def remove_termination_log(root: Path) -> None:
    (root / TERMINATION_LOG).unlink()


def deny(_root: Path) -> Callable[[], None]:
    def denied() -> None:
        raise PermissionError(errno.EPERM, "denied")

    return denied


FIX_UP_FAILURES = {
    "a missing path": remove_termination_log,
    "a denied change": deny,
}


@pytest.mark.parametrize(
    "failure", FIX_UP_FAILURES.values(), ids=FIX_UP_FAILURES.keys()
)
@pytest.mark.parametrize("arguments", CHECK_OR_START)
def test_a_failed_fix_up_refuses_the_start_as_mounts_before_the_read(
    pod: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    failure: Callable[[Path], Callable[[], None] | None],
) -> None:
    events: list[str] = []
    fix_up = failure(pod)

    status = worker.main(arguments, pod_boundary(pod, events, fix_up))

    assert status == worker.REFUSAL_EXIT_STATUS
    logged = LogStream(capsys.readouterr().out)
    assert refusal_reasons(logged) == [MOUNTS]
    assert events == ["prctl", "umask", "lower", "fix-up"]


def break_mountinfo_line(root: Path) -> None:
    (root / "proc/self/mountinfo").write_text("a line of too few fields\n")


def break_mountinfo_encoding(root: Path) -> None:
    (root / "proc/self/mountinfo").write_bytes(b"\xff\xfe\n")


@pytest.mark.parametrize("arguments", CHECK_OR_START)
@pytest.mark.parametrize("break_it", [break_mountinfo_line, break_mountinfo_encoding])
def test_a_malformed_mountinfo_refuses_the_pod_as_mounts_without_a_traceback(
    pod: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    break_it: Callable[[Path], None],
) -> None:
    break_it(pod)

    status = worker.main(arguments, pod_boundary(pod, []))

    assert status == worker.REFUSAL_EXIT_STATUS
    logged = LogStream(capsys.readouterr().out)
    assert refusal_reasons(logged) == [MOUNTS]
    assert "Traceback" not in logged.text()


def test_a_symlinked_table_root_refuses_and_its_target_keeps_its_mode(
    pod: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(OUTSIDE_MODE)
    temporary = pod / TEMPORARY_MOUNT
    temporary.rmdir()
    temporary.symlink_to(outside)
    events: list[str] = []

    status = worker.main(SERVE, pod_boundary(pod, events))

    assert status == worker.REFUSAL_EXIT_STATUS
    logged = LogStream(capsys.readouterr().out)
    assert refusal_reasons(logged) == [MOUNTS]
    assert events == ["prctl", "umask", "lower", "fix-up"]
    assert stat.S_IMODE(outside.stat().st_mode) == OUTSIDE_MODE


def test_the_fix_up_opens_the_table_paths_then_the_read_starts(
    pod: Path, fix_up_then_read_events: list[tuple[str, object]]
) -> None:
    events = fix_up_then_read_events
    reads = [
        (event, Path(str(path)).relative_to(pod))
        for event, path in events
        if event in READ_EVENTS and Path(str(path)).is_relative_to(pod)
    ]

    table_paths = [Path(path) for path in MOUNT_ROOT_MODES]
    fix_up_reads = len(table_paths)
    scratch_reads = len(SYSV_HEADERS) + len(SCRATCH_ROOTS)
    assert not [event for event, _ in events if event in LAUNCH_EVENTS]
    assert sorted(reads[:fix_up_reads]) == sorted(("open", p) for p in table_paths)
    assert reads[fix_up_reads] == ("os.scandir", Path("proc"))
    assert sorted(reads[fix_up_reads + 1 : fix_up_reads + 1 + scratch_reads]) == sorted(
        [("os.scandir", Path(root)) for root in SCRATCH_ROOTS]
        + [("open", Path("proc/sysvipc") / table) for table in SYSV_HEADERS]
    )
    later_scans = [
        path
        for event, path in reads[fix_up_reads + 1 + scratch_reads :]
        if event in {"os.scandir", "os.listdir"}
    ]
    assert all(path.parts[0] == "opt" for path in later_scans)


def test_no_table_or_scratch_root_is_opened_or_listed_at_the_hosts_root(
    fix_up_then_read_events: list[tuple[str, object]],
) -> None:
    opened = {
        Path(str(path))
        for event, path in fix_up_then_read_events
        if event in READ_EVENTS
    }
    at_host_root = {Path("/") / name for name in (*MOUNT_ROOT_MODES, *SCRATCH_ROOTS)}

    assert at_host_root.isdisjoint(opened)


def test_without_no_new_privileges_the_pod_refuses_as_capabilities(pod: Path) -> None:
    (pod / "proc/self/status").write_text(
        SEALED_STATUS.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0")
    )

    assert judged(pod) == Predicate.CAPABILITIES


def test_a_bounding_set_holding_the_node_creation_capability_refuses(pod: Path) -> None:
    widened = f"{WORKER_CAPABILITIES | 1 << CAP_MKNOD:016x}"
    (pod / "proc/self/status").write_text(
        SEALED_STATUS.replace("CapBnd:\t00000000000000e0", f"CapBnd:\t{widened}")
    )

    assert judged(pod) == Predicate.CAPABILITIES
