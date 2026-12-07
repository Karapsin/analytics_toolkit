"""Read optional frequency persistence without blocking editor events."""

from __future__ import annotations

from typing import Any


def ranking_is_persistent(rank: Any, coordinator: Any) -> bool:
    owner = getattr(rank, "__self__", coordinator)
    return getattr(getattr(owner, "discovery", None), "store", None) is not None


def schedule_ranking(
    app: Any,
    workspace: Any,
    context: Any,
    suggestions: tuple[str, ...],
    ranking: tuple[Any, dict[str, Any]],
) -> bool:
    rank, kwargs = ranking
    owner = getattr(rank, "__self__", workspace.completion)
    if not ranking_is_persistent(rank, workspace.completion):
        return False
    workspace.completion_rank_generation += 1
    generation = workspace.completion_rank_generation
    workspace.completion_rank_pending = True
    signature = (
        workspace.editor.text,
        workspace.editor.cursor_location,
        workspace.completion_epoch,
    )
    captured = dict(kwargs)
    if "candidate_details" in captured:
        captured["candidate_details"] = dict(captured["candidate_details"])

    def apply(values: tuple[str, ...]) -> None:
        if workspace.completion_rank_generation != generation:
            return
        workspace.completion_rank_pending = False
        if (
            app._exit_requested  # noqa: SLF001 -- app-owned completion callback lifecycle.
            or not workspace.is_mounted
            or workspace is not app.active_workspace
            or not workspace.editor.has_focus
            or len(app.screen_stack) > 1
            or (workspace.editor.text, workspace.editor.cursor_location, workspace.completion_epoch)
            != signature
        ):
            return
        app._open_completion(context, values, workspace=workspace, accept_single=False, rank=False)  # noqa: SLF001 -- apply on the owning UI thread.

    def read() -> None:
        from .completion_candidates import history_request  # noqa: PLC0415 -- shared UI identity.

        try:
            values = rank(history_request(context, signature[0]), suggestions, **captured)
        except Exception as exc:  # noqa: BLE001 -- usage storage cannot block editing.
            journal = getattr(owner, "journal", None)
            if journal is not None:
                journal.metadata_warning(exc)
            values = suggestions
        app._post_metadata(apply, values)  # noqa: SLF001 -- marshal onto the UI event thread.

    app.run_worker(
        read,
        thread=True,
        group=f"completion-rank-{workspace.tab_id}",
        exclusive=True,
        exit_on_error=False,
    )
    return True
