"""Private worker logging cannot mute a simultaneous public caller."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from threading import Event

import pytest
from analytics_toolkit.general import time_print
from analytics_toolkit.general.logging import _private_time_print


@pytest.mark.parametrize("sink", ["print", "logging"])
def test_private_logging_is_context_local_and_restored_after_failure(
    capsys, caplog, monkeypatch, sink
):
    monkeypatch.setattr(
        import_module("analytics_toolkit.general.logging"), "_time_print_sink", sink
    )
    caplog.set_level("INFO", logger="analytics_toolkit")
    entered, release = Event(), Event()
    private_messages = []

    def fail_privately():
        with _private_time_print(on_error=private_messages.append):
            time_print("private metadata failure", level="error")
            entered.set()
            assert release.wait(2)
            message = "metadata unavailable"
            raise RuntimeError(message)

    def metadata():
        with pytest.raises(RuntimeError, match="metadata unavailable"):
            fail_privately()
        time_print("restored worker log")

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(metadata)
        try:
            assert entered.wait(2)
            time_print("visible user query", level="error")
        finally:
            release.set()
        future.result(timeout=2)
    captured = capsys.readouterr()
    output = captured.out + captured.err + caplog.text
    assert "private metadata failure" not in output
    assert "visible user query" in output
    assert "restored worker log" in output
    assert private_messages == ["private metadata failure"]
