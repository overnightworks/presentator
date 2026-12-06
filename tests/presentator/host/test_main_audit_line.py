"""An audit record reaches stdout as JSON once the host has set its logging up."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from webauth.ports import AccountEvent, AccountEventKind

from presentator.adapters.audit import LoggingAuditSink
from presentator.host import main
from tests.support.instance_settings import a_settings
from tests.support.log_lines import json_lines

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures("json_logging")
def test_an_audit_record_reaches_stdout_as_json_after_the_hosts_logging_setup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(main, "load_settings", a_settings)

    def an_instance_without_a_server(
        settings: object, issuer_calls: object, migrations_directory: object
    ) -> SimpleNamespace:
        del settings, issuer_calls, migrations_directory
        return SimpleNamespace(lobby=FastAPI())

    monkeypatch.setattr(main, "build_instance", an_instance_without_a_server)

    async def without_serving(
        instance: SimpleNamespace, settings: object, stop_line: object
    ) -> None:
        del instance, settings, stop_line

    monkeypatch.setattr(main, "serve", without_serving)

    main.main([])
    LoggingAuditSink().account_event(
        AccountEvent(
            kind=AccountEventKind.USER_CREATED,
            actor_id=None,
            subject_id="subject-9",
            role="user",
        )
    )

    (audit,) = [
        line
        for line in json_lines(capsys.readouterr().out)
        if line["event"] == "account_event.recorded"
    ]
    assert audit["service"] == "presentator"
    assert audit["level"] == "info"
