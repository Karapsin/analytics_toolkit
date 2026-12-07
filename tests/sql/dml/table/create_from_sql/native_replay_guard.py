"""Native data retries keep the acknowledged target and suppress driver payloads."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.dml import query_native_replay as replay
from analytics_toolkit.sql.dml.load.load_sql_table import AmbiguousTableLoadError
from analytics_toolkit.sql.execution.plans import SqlOperationMetadata


@pytest.fixture
def native_publication(monkeypatch):
    events = []
    original, reconnected = object(), object()
    target = object()
    options = SimpleNamespace(
        to_db_backend="gp",
        to_db_key="gp",
        retry_cnt=2,
        timeout_increment=0,
        input_resolution={"publication_ownership": SimpleNamespace(scoped_resources=[target])},
    )
    prepared = SimpleNamespace(options=options)
    ref = {"connection": original}
    adapter = SimpleNamespace(
        backend="gp", rollback_quietly=lambda conn: events.append(("rollback", conn))
    )
    monkeypatch.setattr(replay, "get_backend_adapter", lambda _backend: adapter)
    monkeypatch.setattr(replay, "preserve_recovery_artifacts", lambda **_kwargs: None)
    monkeypatch.setattr(
        replay, "replace_connection", lambda _key, ref: ref.update(connection=reconnected)
    )
    monkeypatch.setattr(
        replay,
        "require_created_resource",
        lambda _adapter, conn, resource: events.append(("require", conn, resource)),
    )
    return prepared, ref, SqlOperationMetadata(), events, original, reconnected, target


def test_native_publication_retry_reuses_generation_and_only_repeats_data(native_publication):
    prepared, ref, metadata, events, original, reconnected, target = native_publication
    calls = []

    def publish():
        calls.append(ref["connection"])
        if len(calls) == 1:
            message = "private selected value"
            raise ConnectionError(message)
        return 3

    assert replay.replay_native_population(prepared, ref, metadata, publish) == 3
    assert calls == [original, reconnected]
    assert events == [
        ("require", original, target),
        ("rollback", original),
        ("require", reconnected, target),
    ]
    assert metadata.data_write_replay_possible is True


def test_native_publication_sanitizes_terminal_error_without_repeating_it(
    native_publication, capsys, caplog
):
    prepared, ref, metadata, _events, _original, _reconnected, _target = native_publication
    failure = ValueError("sensitive row value 931921")
    failure.analytics_toolkit_sql_retry_safe = False
    calls = []

    def publish():
        calls.append(1)
        raise failure

    with pytest.raises(AmbiguousTableLoadError) as caught:
        replay.replay_native_population(prepared, ref, metadata, publish)
    assert caught.value.__cause__ is failure
    assert str(failure) not in str(caught.value)
    assert calls == [1]
    output = capsys.readouterr()
    assert str(failure) not in output.out + output.err + caplog.text
