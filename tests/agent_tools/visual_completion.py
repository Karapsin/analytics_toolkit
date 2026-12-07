"""Real startup captures retain the composed automatic completion menu."""

from __future__ import annotations

import asyncio
from threading import Event
from typing import TYPE_CHECKING

import pytest
from agent_tools.sql_explorer_visual_metadata import VisualCompletionPool
from agent_tools.sql_explorer_visual_scene import VisualExplorerApp
from analytics_toolkit import sql
from analytics_toolkit.sql.metadata import column_names
from analytics_toolkit.sql_explorer import completion

from agent_tools import sql_explorer_visual, sql_explorer_visual_capture
from tests._support.paths import REPO_ROOT
from tests.agent_tools._support import wait_for_scene
from tests.sql._support.completion import _wait_for

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any


def test_initial_visual_capture_waits_for_automatic_popup_candidates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def forbidden(*_args, **_kwargs):
        message = "headless capture accessed real SQL or configuration"
        raise AssertionError(message)

    monkeypatch.setattr(sql, "read", forbidden)
    monkeypatch.setattr(completion, "get_connection_config", forbidden)
    monkeypatch.setattr(completion, "journal_context", forbidden)
    capture_frame = sql_explorer_visual_capture._capture_frame
    rendered = []
    monkeypatch.setattr(
        sql_explorer_visual_capture, "_write_png", lambda *_args: rendered.append(True)
    )

    def inspect_frame(app: Any, *_args: object) -> None:
        assert sql_explorer_visual_capture._scene_ready(app), app.scene_readiness_details()
        workspace = app.active_workspace
        assert workspace.completion_auto_timer is None
        menu = workspace.completion_menu
        assert menu.is_open
        rows = [
            strip.crop(menu.region.x, menu.region.right).text
            for strip in app.screen._compositor.render_strips()[menu.region.y : menu.region.bottom]
        ]
        assert "select" in menu.suggestions
        assert all(any(value in row for row in rows) for value in menu.suggestions[:3]), rows
        capture_frame(app, *_args)

    monkeypatch.setattr(sql_explorer_visual_capture, "_capture_frame", inspect_frame)
    asyncio.run(
        sql_explorer_visual_capture.capture_scene(
            "editor-ready",
            tmp_path / "evidence.json",
            REPO_ROOT / sql_explorer_visual.MANIFEST,
            tmp_path / "screenshot.png",
        )
    )
    assert rendered == [True]


def test_editor_ready_gate_rejects_a_missing_startup_menu(tmp_path):
    async def exercise():
        app = VisualExplorerApp(
            "editor-ready", tmp_path / "evidence.json", REPO_ROOT / sql_explorer_visual.MANIFEST
        )
        async with app.run_test(size=(208, 47)) as pilot:
            await wait_for_scene(app, pilot)
            app.active_workspace.completion_menu.action_close()
            assert not sql_explorer_visual_capture._scene_ready(app)
            with pytest.raises(RuntimeError, match="not ready"):
                sql_explorer_visual_capture._capture_frame(
                    app,
                    "editor-ready",
                    tmp_path / "evidence.json",
                    REPO_ROOT / sql_explorer_visual.MANIFEST,
                    tmp_path / "png",
                )

    asyncio.run(exercise())


def test_headless_column_workers_have_no_real_connection_or_probe_path(monkeypatch):
    def forbidden(*_args, **_kwargs):
        message = "headless column completion accessed a real connection"
        raise AssertionError(message)

    monkeypatch.setattr(completion, "get_connection_config", forbidden)
    monkeypatch.setattr(column_names, "get_sql_connection", forbidden)
    monkeypatch.setattr(sql, "read", forbidden)
    pool = VisualCompletionPool()
    coordinator = pool.acquire("gp", "gp", "fixture")
    delivered = Event()
    values, errors = [], []
    try:
        coordinator.enqueue(
            completion.CompletionRequest(
                "gp",
                "gp",
                "column",
                "",
                context="SELECT __explorer_cursor_column__ FROM analytics.orders",
            ),
            owner_id="fixture",
            on_success=lambda result: (values.append(result.suggestions), delivered.set()),
            on_error=lambda _result, exc: (errors.append(exc), delivered.set()),
        )
        assert delivered.wait(5)
        assert errors == []
        assert values == [("customer_name", "order_id", "revenue")]
    finally:
        pool.stop()
        _wait_for(lambda: pool.is_stopped)
