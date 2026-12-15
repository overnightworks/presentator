"""An app that ends while starting or never ends on stop reports its last lines."""

import os
import signal
import subprocess
import sys

import pytest

from tests.presentator.host.support.app_process import ANSWER_PREFIX
from tests.presentator.host.support.app_processes import App, wait_until_ready

pytestmark = pytest.mark.integration

_LEAVES_A_HOLDER_OF_THE_OUTPUT = (
    "import subprocess, sys;"
    "subprocess.Popen(['sleep', '60']);"
    'print(\'{"event": "last words"}\', flush=True);'
    "sys.stdin.readline()"
)


def test_a_held_open_output_fails_the_stop_naming_the_app_and_its_last_lines() -> None:
    with subprocess.Popen(  # noqa: S603 - the command is this test's own
        [sys.executable, "-c", _LEAVES_A_HOLDER_OF_THE_OUTPUT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as process:
        app = App(process, 4711)
        try:
            app.log_line_where(lambda _: True)
            with pytest.raises(AssertionError, match=r"(?s)port 4711.*last words"):
                app.stop(within=1)
        finally:
            os.killpg(process.pid, signal.SIGKILL)
        assert app.ended.wait(timeout=30)


def test_an_app_ending_while_starting_reports_code_and_log_lines_not_answers() -> None:
    ends_after_one_line_and_one_answer = (
        "import sys;"
        'print(\'{"event": "last words"}\', flush=True);'
        f"print({ANSWER_PREFIX + 'a-token'!r}, flush=True);"
        "sys.exit(3)"
    )
    with subprocess.Popen(  # noqa: S603 - the command is this test's own
        [sys.executable, "-c", ends_after_one_line_and_one_answer],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        app = App(process, 4711)
        with pytest.raises(AssertionError) as failure:
            wait_until_ready(app)
    assert "code 3" in str(failure.value)
    assert "last words" in str(failure.value)
    assert "a-token" not in str(failure.value)
