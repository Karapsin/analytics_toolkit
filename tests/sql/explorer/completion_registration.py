"""Publication and registration share a cache decision without losing subscribers."""

from __future__ import annotations

from dataclasses import replace
from threading import Event

import pytest
from analytics_toolkit.sql_explorer.completion import CompletionCoordinator, CompletionRequest

from tests.sql._support.completion import FakeProvider, _wait_for


class HeldMetadataProvider(FakeProvider):
    def __init__(self, entered, release):
        super().__init__()
        self.entered = entered
        self.release = release

    def _result(self, kind):
        self._enter(kind)
        try:
            self.entered.set()
            assert self.release.wait(10)
            return ("one", "two")
        finally:
            self._leave()

    def list_catalogs(self, **kwargs):
        return self._result("catalog")

    def list_schemas(self, **kwargs):
        return self._result("schema")

    def list_tables(self, **kwargs):
        return self._result("table")


@pytest.mark.parametrize("kind", ["catalog", "schema", "table"])
@pytest.mark.parametrize("publication_held", [False, True], ids=["finished", "callback-held"])
def test_registration_rechecks_cache_after_publication_in_the_lookup_gap(
    monkeypatch, kind, publication_held
):
    entered, release_query, published, release_callback, delivered = (
        Event(),
        Event(),
        Event(),
        Event(),
        Event(),
    )

    provider = HeldMetadataProvider(entered, release_query)
    coordinator = CompletionCoordinator("gp", "gp", provider=provider)
    request = CompletionRequest(
        "gp", "gp", kind, "", schema="public" if kind == "table" else None, context="original"
    )

    def original_result(result):
        assert result.suggestions == ("one", "two")
        published.set()
        if publication_held:
            assert release_callback.wait(10)

    try:
        coordinator.enqueue(request, owner_id="first", on_success=original_result)
        assert entered.wait(2)
        original_cached = coordinator.cached

        def racing_cached(next_request):
            cached = original_cached(next_request)
            if next_request.context == "racing" and cached is None:
                release_query.set()
                assert published.wait(2)
                if not publication_held:
                    _wait_for(lambda: not coordinator.snapshot()[2])
            return cached

        monkeypatch.setattr(coordinator, "cached", racing_cached)

        def racing_result(result):
            # Callbacks must run outside the non-reentrant registration lock.
            assert coordinator._lock.acquire(blocking=False)
            coordinator._lock.release()
            assert result.suggestions == ("one", "two")
            delivered.set()

        coordinator.enqueue(
            replace(request, context="racing"), owner_id="second", on_success=racing_result
        )
        assert delivered.wait(2)
        assert provider.calls == [kind]
    finally:
        release_query.set()
        release_callback.set()
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)


def test_explicit_request_after_published_failure_is_not_lost_in_old_subscribers():
    failed, release_callback, delivered = Event(), Event(), Event()

    class Provider(FakeProvider):
        def list_tables(self, **kwargs):
            super().list_tables(**kwargs)
            if len(self.table_calls) == 1:
                message = "first lookup failed"
                raise ConnectionError(message)
            return ("one", "two")

    provider = Provider()
    coordinator = CompletionCoordinator("gp", "gp", provider=provider)
    request = CompletionRequest("gp", "gp", "table", "", schema="public")

    def first_failure(*args):
        failed.set()
        assert release_callback.wait(10)

    try:
        coordinator.enqueue(request, on_error=first_failure)
        assert failed.wait(2)
        coordinator.enqueue(request, on_success=lambda result: delivered.set())
        assert coordinator.snapshot()[1] == 1
        release_callback.set()
        assert delivered.wait(2)
        assert len(provider.table_calls) == 2
    finally:
        release_callback.set()
        coordinator.stop()
        _wait_for(lambda: coordinator.is_stopped)
