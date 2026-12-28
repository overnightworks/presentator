"""Where a program that mirrors starts its child processes, git's among them.

Each start takes an argument list led by a bare name or an absolute path, never a
shell, and the child gets exactly the environment its caller states. A bare name
is looked up on the child's own `PATH`, not on this process's.
"""

import errno
import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path


def run_captured(
    argv: Sequence[str], *, env: Mapping[str, str], timeout: float | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run the program to its end, or to `timeout` seconds, and keep what it wrote."""
    return subprocess.run(
        argv,
        executable=_executable(argv[0], env),
        env=env,
        capture_output=True,
        check=False,
        timeout=timeout,
    )


def start_in_own_session(
    argv: Sequence[str], *, env: Mapping[str, str], cwd: Path, stderr: int
) -> subprocess.Popen[bytes]:
    """Start the program in a session of its own, with its standard output discarded."""
    return subprocess.Popen(
        argv,
        executable=_executable(argv[0], env),
        env=env,
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=stderr,
        start_new_session=True,
    )


def _executable(name: str, env: Mapping[str, str]) -> str:
    if Path(name).is_absolute():
        return name
    found = shutil.which(name, path=env.get("PATH", os.defpath))
    if found is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
    return found
