"""Native query timezone profiling remains an adapter-owned routing policy."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from analytics_toolkit.sql.backends.base import BackendAdapter


@pytest.mark.parametrize("source_backend", ["gp", "trino", "ch"])
@pytest.mark.parametrize("required", [False, True])
def test_native_query_timezone_profile_preserves_backend_policy(source_backend, required):
    schema = {"stamp": "TIMESTAMP"}
    observed = []

    def destination_zone(target):
        observed.append(target)
        return required

    adapter = SimpleNamespace(requires_destination_timezone=destination_zone)
    actual = BackendAdapter.requires_query_timezone_profile(adapter, source_backend, schema)
    assert actual is (required and source_backend != "ch")
    assert observed == ([] if source_backend == "ch" else [schema])
