"""The uv version reader: the tag of the Dockerfile's `AS uv` stage."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "read_uv_version"
_OTHER_STAGE = "FROM ghcr.io/astral-sh/uv:9.9.9 AS other\n"


def _read(tmp_path: Path, dockerfile: str) -> subprocess.CompletedProcess[str]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(_SCRIPT, scripts / _SCRIPT.name)
    (tmp_path / "Dockerfile").write_text(dockerfile)
    return subprocess.run(  # noqa: S603
        [str(scripts / _SCRIPT.name)],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "line",
    [
        "FROM ghcr.io/astral-sh/uv:1.2.3@sha256:abcdef AS uv",
        "FROM ghcr.io/astral-sh/uv:1.2.3 AS uv",
    ],
    ids=["tag-with-digest", "tag-without-digest"],
)
def test_prints_the_tag_of_the_uv_stage(tmp_path: Path, line: str) -> None:
    result = _read(tmp_path, f"FROM python:3 AS base\n{_OTHER_STAGE}{line}\n")

    assert (result.returncode, result.stdout) == (0, "1.2.3\n")


@pytest.mark.parametrize(
    "dockerfile",
    ["FROM python:3 AS base\n", _OTHER_STAGE],
    ids=["no-uv-line", "uv-image-in-another-stage"],
)
def test_fails_with_a_message_when_no_uv_stage_line_exists(
    tmp_path: Path, dockerfile: str
) -> None:
    result = _read(tmp_path, dockerfile)

    assert (result.returncode, result.stdout) == (1, "")
    assert "AS uv" in result.stderr
