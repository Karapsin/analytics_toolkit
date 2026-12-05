"""Real startup captures retain the composed automatic completion menu."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pandas as pd
from analytics_toolkit import sql

from agent_tools import sql_explorer_visual, sql_explorer_visual_capture
from tests._support.paths import REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

    import pytest


def test_initial_visual_capture_waits_for_automatic_popup_candidates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sql, "read", lambda *_args, **_kwargs: pd.DataFrame())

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

    monkeypatch.setattr(sql_explorer_visual_capture, "_capture_frame", inspect_frame)
    asyncio.run(
        sql_explorer_visual_capture.capture_scene(
            "editor-ready",
            tmp_path / "evidence.json",
            REPO_ROOT / sql_explorer_visual.MANIFEST,
            tmp_path / "screenshot.png",
        )
    )
