"""Metadata diagnostics are durable but never become TUI notifications."""

from __future__ import annotations

import json
import os

from analytics_toolkit.general import time_print
from analytics_toolkit.general.logging import _private_time_print
from analytics_toolkit.sql.execution.cancellation import SqlCancellationScope
from analytics_toolkit.sql_explorer.journal import QueryJournal
from analytics_toolkit.sql_explorer.journal_workers import cancel_metadata


def test_private_metadata_warning_preserves_normal_user_journal_warning(tmp_path):
    journal = QueryJournal(tmp_path)
    with _private_time_print():
        journal.warn(RuntimeError("metadata storage failed"))
    assert journal.take_warning() is None
    path = journal.directory / "metadata-diagnostics.jsonl"
    record = json.loads(path.read_text())
    assert record["type"] == "RuntimeError"
    assert record["message"] == "metadata storage failed"
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    journal.warn(RuntimeError("user-query journal failed"))
    assert "user-query journal failed" in journal.take_warning()


def test_unwritable_private_diagnostic_does_not_escape_or_become_ui_warning(tmp_path, monkeypatch):
    journal = QueryJournal(tmp_path)

    def unavailable(*args, **kwargs):
        message = "diagnostics unavailable"
        raise OSError(message)

    monkeypatch.setattr(os, "open", unavailable)
    with _private_time_print():
        journal.warn(RuntimeError("metadata error"))
    assert journal.take_warning() is None


def test_cancellation_warning_is_retained_without_terminal_or_ui_output(tmp_path, capsys):
    journal = QueryJournal(tmp_path)
    scope = SqlCancellationScope()
    scope.register_alias("gp")

    def cancel(_scope):
        time_print("could not confirm cancellation", level="warning")

    cancel_metadata(scope, journal, "gp", "gp", cancel)
    assert capsys.readouterr().out == ""
    assert journal.take_warning() is None
    assert (
        "could not confirm cancellation"
        in (journal.directory / "metadata-diagnostics.jsonl").read_text()
    )
