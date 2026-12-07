"""Instance transport patches must not leave inherited methods behind."""

from __future__ import annotations

import pytest
from analytics_toolkit.sql.backends import get_backend


@pytest.mark.parametrize("backend", ["gp", "ch", "trino"])
def test_singleton_transport_patch_preserves_inherited_method_absence(backend):
    adapter = get_backend(backend)
    original = dict(vars(adapter))
    sentinel = object()
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(vars(adapter), "open_connection", lambda *_args, **_kwargs: sentinel)
        assert adapter.open_connection(None) is sentinel
    assert vars(adapter) == original
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(adapter), "open_connection", lambda *_args, **_kwargs: sentinel)
        assert adapter.open_connection(None) is sentinel
    assert vars(adapter) == original
