"""The audit sink logs an account event as one line, at info."""

import pytest
from webauth.ports import AccountEvent, AccountEventKind, AuditSink

from presentator.adapters.audit import LoggingAuditSink
from tests.support.log_lines import json_logged

pytestmark = pytest.mark.integration


def test_the_audit_sink_logs_the_event_the_person_and_the_roles_at_info(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sink: AuditSink = LoggingAuditSink()

    with json_logged(capsys) as logged:
        sink.account_event(
            AccountEvent(
                kind=AccountEventKind.ROLE_CHANGED,
                actor_id=None,
                subject_id="subject-1",
                role="admin",
                previous_role="user",
            )
        )

    (line,) = logged.lines
    assert line["event"] == "account_event.recorded"
    assert line["level"] == "info"
    assert line["kind"] == AccountEventKind.ROLE_CHANGED.value
    assert line["sub"] == "subject-1"
    assert "subject_id" not in line
    assert (line["role"], line["previous_role"]) == ("admin", "user")
