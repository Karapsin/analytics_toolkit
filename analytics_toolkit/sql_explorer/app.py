from __future__ import annotations

import shlex
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Optional, cast

import pyperclip
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.errors import NoWidget
from textual.widgets import Button, Input, OptionList, Static, TextArea

from .cells import ResultCell
from .clipboard import TerminalClipboard
from .commands import HELP_TEXT, SqlExplorerCursorCommandsMixin
from .completion import CompletionContext, CompletionCoordinator, CompletionCoordinatorPool
from .completion_commands import SqlExplorerCompletionCommandsMixin
from .connections import ConnectionsRestart
from .connections_commands import SqlExplorerConnectionsCommandsMixin
from .create_table import creation_plan
from .create_table_screen import CreateTableScreen
from .editor import SqlEditor
from .errors import SqlExplorerConfigurationError
from .exports import SqlExplorerExportCommandsMixin
from .file_commands import SqlExplorerFileCommandsMixin
from .filetree import read_sql_file
from .help_text import MOVEMENT_HELP, SHORTCUTS_HELP
from .inputs import EditableInput
from .journal_commands import SqlExplorerJournalCommandsMixin
from .journal_screen import JournalScreen
from .picker import DatabasePickerApp
from .query_commands import SqlExplorerQueryCommandsMixin
from .scheduling import ExplorerQueryScheduler
from .settings_commands import SqlExplorerSettingsCommandsMixin
from .settings_screen import SettingsScreen
from .status import QuerySummaryBar, query_summary_for
from .styles import APP_CSS, explorer_css_variables
from .tabs import (
    NewTabButton,
    SqlExplorerTabCommandsMixin,
    TabCloseButton,
    TabSelectButton,
    WorkspaceTab,
    WorkspaceTabStrip,
)
from .terminal_keys import control_compatible_key
from .widgets import (
    CommandInput,
    CompletionMenu,
    ConfirmMutationScreen,
    FileNavigationScreen,
    FindReplaceBar,
    ResultMessage,
    ResultTable,
    _format_cell,
)
from .workspace import SqlExplorerWorkspace, workspace_for

if TYPE_CHECKING:
    import pandas as pd
    from textual.widget import Widget

    from .runtime import ExplorerSession


def _remove_dynamic_binding(bindings: Any, key: str) -> None:
    storage = getattr(bindings, "keys", None)
    if storage is None:
        storage = bindings.key_to_bindings
    storage.pop(key, None)


class SqlExplorerApp(
    SqlExplorerSettingsCommandsMixin,
    SqlExplorerJournalCommandsMixin,
    SqlExplorerConnectionsCommandsMixin,
    SqlExplorerCompletionCommandsMixin,
    SqlExplorerQueryCommandsMixin,
    SqlExplorerTabCommandsMixin,
    SqlExplorerCursorCommandsMixin,
    SqlExplorerFileCommandsMixin,
    SqlExplorerExportCommandsMixin,
    App[Optional[ConnectionsRestart]],
):
    keyboard_mode = False

    TITLE = "analytics-toolkit SQL explorer"
    CSS = APP_CSS
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("f6", "focus_next_pane", "Next pane", show=False, priority=True),
        Binding("shift+f6", "focus_previous_pane", "Previous pane", show=False, priority=True),
        Binding("f8", "toggle_keyboard", "Keyboard mode", show=False, priority=True),
        Binding("f5", "run_query", "Run", priority=True),
        Binding("ctrl+h", "open_journal", "Query journal", show=False, priority=True),
        Binding("ctrl+o", "open_navigation", "Open SQL file", priority=True),
        Binding("ctrl+s", "save_file", "Save SQL file", show=False, priority=True),
        Binding("ctrl+n", "new_sql_file", "New SQL file", show=False, priority=True),
        Binding("ctrl+t", "new_tab", "New tab", show=False, priority=True),
        Binding("ctrl+w", "close_tab", "Close tab", show=False, priority=True),
        Binding("ctrl+tab,ctrl+pagedown", "next_tab", "Next tab", show=False, priority=True),
        Binding(
            "ctrl+shift+tab,ctrl+pageup",
            "previous_tab",
            "Previous tab",
            show=False,
            priority=True,
        ),
        Binding(
            "meta+o,super+o",
            "open_navigation",
            "Open SQL file",
            show=False,
            priority=True,
        ),
        Binding(
            "kp_enter,hyper+enter,meta+enter,super+enter",
            "run_query",
            "Run",
            show=False,
            priority=True,
        ),
        Binding("ctrl+space", "complete", "Complete", show=False, priority=True),
        Binding("tab", "plain_tab", "Complete or indent", show=False, priority=True),
        Binding("shift+tab", "plain_shift_tab", "Unindent", show=False, priority=True),
        Binding("ctrl+c", "copy_focused", "Copy", show=False, priority=True),
        Binding("ctrl+f", "open_find", "Find", show=False, priority=True),
        Binding("escape", "escape", "Toggle editor/command", show=False),
    ]

    def __init__(self, session: ExplorerSession) -> None:
        super().__init__()
        self._workspace_sequence = 1
        self._untitled_sequence = 1
        self._active_tab_id = "1"
        initial = SqlExplorerWorkspace("1", 1, session)
        self._workspaces: dict[str, SqlExplorerWorkspace] = {"1": initial}
        self._tab_order: list[str] = ["1"]
        self._query_scheduler = ExplorerQueryScheduler()
        self._completion_pool = CompletionCoordinatorPool(
            state_directory=getattr(session, "explorer_state_dir", None),
            journal=getattr(session, "journal", None),
        )
        self.keyboard_mode = session.settings.keyboard_mode
        self._exit_requested = False
        self._connections_restart: ConnectionsRestart | None = None
        self._connections_stop_started: float | None = None
        self._connections_stop_timer: Any = None
        self._exit_dirty_tabs: list[str] = []
        self._exit_save_all = False
        self._primary_binding: str | None = None
        self._clipboard = ""
        self._clipboard_fragments: tuple[str, ...] | None = None
        self._terminal_clipboard = TerminalClipboard()
        self._find_navigation_bound = False

    def get_css_variables(self) -> dict[str, str]:
        return explorer_css_variables()

    @property
    def active_workspace(self) -> SqlExplorerWorkspace:
        return self._workspaces[self._active_tab_id]

    @property
    def session(self) -> ExplorerSession:
        return self.active_workspace.session

    @property
    def busy(self) -> bool:
        return self.active_workspace.busy

    @busy.setter
    def busy(self, value: bool) -> None:
        self.active_workspace.busy = bool(value)

    @property
    def cancelling(self) -> bool:
        return self.active_workspace.cancelling

    @cancelling.setter
    def cancelling(self, value: bool) -> None:
        self.active_workspace.cancelling = bool(value)

    @property
    def results_open(self) -> bool:
        return self.active_workspace.results_open

    @results_open.setter
    def results_open(self, value: bool) -> None:
        self.active_workspace.results_open = bool(value)

    @property
    def _current_file(self) -> Path | None:
        return self.active_workspace.current_file

    @_current_file.setter
    def _current_file(self, value: Path | None) -> None:
        self.active_workspace.current_file = value

    @property
    def _saved_text(self) -> str:
        return self.active_workspace.saved_text

    @_saved_text.setter
    def _saved_text(self, value: str) -> None:
        self.active_workspace.saved_text = value

    @property
    def _completion(self) -> CompletionCoordinator | None:
        return self.active_workspace.completion

    @_completion.setter
    def _completion(self, value: CompletionCoordinator | None) -> None:
        self.active_workspace.completion = value

    @property
    def _completion_context(self) -> CompletionContext | None:
        return self.active_workspace.completion_context

    @_completion_context.setter
    def _completion_context(self, value: CompletionContext | None) -> None:
        self.active_workspace.completion_context = value

    @property
    def _exit_after_cancel(self) -> bool:
        return self.active_workspace.exit_after_cancel

    @_exit_after_cancel.setter
    def _exit_after_cancel(self, value: bool) -> None:
        self.active_workspace.exit_after_cancel = bool(value)

    async def on_event(self, event: events.Event) -> None:
        if self.keyboard_mode and isinstance(event, events.MouseEvent) and not event.is_forwarded:
            try:
                widget, _ = self.get_widget_at(event.x, event.y)
            except NoWidget:
                widget = None
            if widget is not None and any(
                node.has_class("query-pane") or node.has_class("results-separator")
                for node in (widget, *widget.ancestors)
            ):
                event.stop()
                event.prevent_default()
                return
        if isinstance(event, events.Key) and not event.is_forwarded:
            compatible = control_compatible_key(event.key)
            if compatible != event.key:
                event = events.Key(compatible, None)
        if (
            isinstance(event, events.Key)
            and event.key.split("+")[-1] == "tab"
            and event.key not in {"tab", "shift+tab", "ctrl+tab", "ctrl+shift+tab"}
        ):
            event.stop()
            event.prevent_default()
            return
        await super().on_event(event)

    def compose(self) -> ComposeResult:
        with WorkspaceTabStrip(id="tab-strip"):
            yield WorkspaceTab("1", self.active_workspace.tab_title)
            yield NewTabButton()
        with Vertical(id="workspace-stack"):
            yield self.active_workspace

    def on_mount(self) -> None:
        workspace = self.active_workspace
        workspace.result_message.styles.display = "none"
        workspace.completion_menu.styles.display = "none"
        self._install_primary_binding(self.session.settings.run_binding)
        self._start_completion_coordinator(workspace)
        self._refresh_tab(workspace)
        self.query_one("#tab-1", WorkspaceTab).set_active(True)
        self._refresh_close_buttons()
        self._update_status(workspace)
        self._update_editor_status(workspace)
        if self.session.settings_warning:
            self._set_notice(self.session.settings_warning, workspace)
        workspace.editor.focus()
        self.set_interval(0.1, self._update_all_statuses)

    def on_unmount(self) -> None:
        self._completion_pool.stop()

    def action_focus_next_pane(self) -> None:
        self._focus_relative(1)

    def action_focus_previous_pane(self) -> None:
        self._focus_relative(-1)

    def action_escape(self) -> None:
        # Modal screens own Escape; the app-level priority binding must not
        # dismiss or navigate behind them.
        if len(self.screen_stack) > 1:
            return
        workspace = self.active_workspace
        command_input = workspace.command_input
        if isinstance(command_input, CommandInput) and command_input.completion_menu.display:
            command_input.close_completion()
            return
        bar = workspace.find_bar
        if bar.styles.display != "none":
            bar.action_close()
            return
        menu = workspace.completion_menu
        if menu.suggestions:
            result_focused = isinstance(self.focused, (ResultTable, ResultMessage))
            self._dismiss_completion(workspace)
            if not result_focused:
                return
        self._cancel_completion_request(workspace)
        editor = workspace.editor
        if editor.cursor_count > 1:
            editor.collapse_to_active()
            return
        if isinstance(self.focused, (SqlEditor, ResultTable, ResultMessage)):
            workspace.command_input.focus()
            return
        editor.focus()

    def action_ignore_tab(self) -> None:
        """Compatibility action for explicitly ignored Tab-key combinations."""

    def action_plain_tab(self) -> None:
        if isinstance(self.screen, SettingsScreen):
            self.screen.action_next_field()
            return
        if isinstance(self.screen, CreateTableScreen):
            if not self.screen.accept_type() and isinstance(self.focused, TextArea):
                self.screen.action_form_indent(1)
            return
        if isinstance(self.screen, FileNavigationScreen):
            self.screen.action_complete_path()
            return
        if len(self.screen_stack) > 1:
            return
        if isinstance(self.focused, CommandInput):
            self.focused.request_completion()
            return
        if isinstance(self.focused, SqlEditor) and self._complete_select_shortcut(self.focused):
            return
        if self.active_workspace.completion_menu.is_open and (
            isinstance(self.focused, SqlEditor)
            or self.focused is self.active_workspace.completion_menu
        ):
            self._accept_completion()
        elif isinstance(self.focused, SqlEditor) and not self._request_completion():
            self.focused.action_indent()

    def action_plain_shift_tab(self) -> None:
        if isinstance(self.screen, SettingsScreen):
            self.screen.action_previous_field()
            return
        if isinstance(self.screen, CreateTableScreen):
            self.screen.action_form_indent(-1)
            return
        if (
            len(self.screen_stack) == 1
            and isinstance(self.focused, SqlEditor)
            and not self._request_completion(columns_only=True)
        ):
            self.focused.action_unindent()

    def action_complete(self) -> None:
        if isinstance(self.screen, FileNavigationScreen):
            self.screen.action_complete_path()
            return
        if len(self.screen_stack) > 1:
            return
        if isinstance(self.focused, CommandInput):
            self.focused.request_completion()
            return
        if self.active_workspace.completion_menu.is_open and (
            isinstance(self.focused, SqlEditor)
            or self.focused is self.active_workspace.completion_menu
        ):
            self._accept_completion()
        elif isinstance(self.focused, SqlEditor):
            self._request_completion()

    def action_copy_focused(self) -> None:
        focused = self.focused
        if isinstance(focused, EditableInput):
            if focused.copy_selection():
                self._set_notice("Copied selection.")
        elif isinstance(focused, SqlEditor):
            focused.copy_to_clipboard()
            has_selection = any(not item.is_empty for item in focused.cursor_selections)
            self._set_notice(
                "Copied editor selection."
                if has_selection
                else "Clipboard cleared."
                if focused.cursor_count > 1
                else "Copied editor."
            )
        elif isinstance(focused, ResultTable):
            value = focused.copy_text()
            if value:
                self.copy_to_explorer_clipboard(value)
                self._set_notice("Copied selection.")

    def action_open_find(self) -> None:
        if isinstance(self.screen, JournalScreen):
            self.screen.action_search()
            return
        workspace = self.active_workspace
        workspace.editor.collapse_to_active()
        workspace.find_bar.open()

    def action_find_previous_control(self) -> None:
        self._focus_find_control(-1)

    def action_find_next_control(self) -> None:
        self._focus_find_control(1)

    def action_open_navigation(self) -> None:
        if len(self.screen_stack) > 1:
            return
        tab_id = self._active_tab_id
        self.push_screen(
            FileNavigationScreen(Path.cwd()),
            lambda path: self._navigation_closed(path, tab_id),
        )

    def enable_find_navigation(self) -> None:
        if self._find_navigation_bound:
            return
        self._bindings.bind(
            "up",
            "find_previous_control",
            "Find/Replace previous control",
            show=False,
            priority=False,
        )
        self._bindings.bind(
            "down",
            "find_next_control",
            "Find/Replace next control",
            show=False,
            priority=False,
        )
        self._find_navigation_bound = True
        self.refresh_bindings()

    def disable_find_navigation(self) -> None:
        if not self._find_navigation_bound:
            return
        _remove_dynamic_binding(self._bindings, "up")
        _remove_dynamic_binding(self._bindings, "down")
        self._find_navigation_bound = False
        self.refresh_bindings()

    def _focus_find_control(self, direction: int) -> None:
        if len(self.screen_stack) != 1:
            return
        bar = self.active_workspace.find_bar
        if bar.is_open and self.focused is not None and bar in self.focused.ancestors:
            bar.focus_relative(direction)

    def _focus_relative(self, direction: int) -> None:
        workspace = self.active_workspace
        panes: list[Widget] = [workspace.editor]
        if workspace.results_open:
            table = workspace.result_table
            message = workspace.result_message
            panes.append(message if message.styles.display != "none" else table)
        panes.append(workspace.command_input)
        focused = self.focused
        try:
            index = panes.index(focused) if focused is not None else -1
        except ValueError:
            index = -1 if direction > 0 else 0
        panes[(index + direction) % len(panes)].focus()

    def show_dataframe(
        self,
        dataframe: pd.DataFrame,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        workspace = workspace or self.active_workspace
        table = workspace.result_table
        table.clear_rectangular_selection()
        table.clear(columns=True)
        for index, column in enumerate(dataframe.columns):
            table.add_column(Text(str(column)), key=f"column-{index}")
        for row_number, row in enumerate(dataframe.itertuples(index=False, name=None), 1):
            table.add_row(
                *(ResultCell(value) for value in row),
                label=str(row_number),
            )
        workspace.result_message.styles.display = "none"
        table.styles.display = "block"
        self._open_results(workspace)

    def show_message(
        self,
        message: str,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        workspace = workspace or self.active_workspace
        table = workspace.result_table
        table.styles.display = "none"
        result_message = workspace.result_message
        result_message.update(message)
        result_message.styles.display = "block"
        self._open_results(workspace)

    def show_error(
        self,
        exc: Exception,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        workspace = workspace or self.active_workspace
        message = f"{type(exc).__name__}: {exc}"
        query = getattr(workspace.session, "last_query", None)
        notice = (
            "SQL explorer query was cancelled."
            if query is not None and query.state == "cancelled"
            else "SQL explorer operation failed."
        )
        self._set_notice(notice, workspace)
        self.show_message(message, workspace)
        self._update_status(workspace)

    def show_notice(
        self,
        message: str,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        self._set_notice(message, workspace)

    def _open_results(self, workspace: SqlExplorerWorkspace | None = None) -> None:
        workspace = workspace or self.active_workspace
        workspace.query_one(".result-pane", Vertical).styles.display = "block"
        workspace.results_open = True
        workspace.apply_results_layout()

    def close_results(
        self,
        *,
        focus_editor: bool = True,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        workspace = workspace or self.active_workspace
        pane = workspace.query_one(".result-pane", Vertical)
        pane.styles.display = "none"
        table = workspace.result_table
        table.clear_rectangular_selection()
        table.clear(columns=True)
        workspace.result_message.update("")
        workspace.results_open = False
        workspace.apply_results_layout()
        if focus_editor:
            workspace.editor.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "command-input":
            return
        if isinstance(event.input, CommandInput):
            event.input.remember_command(event.value)
        command_text = event.value.strip()
        event.input.value = ""
        if not command_text:
            return
        try:
            command = command_text[1:] if command_text.startswith(":") else command_text
            parts = shlex.split(command)
        except ValueError as exc:
            self.show_error(SqlExplorerConfigurationError(str(exc)))
            return
        workspace = workspace_for(event.input)
        self._activate_tab(workspace.tab_id)
        self._handle_command(parts)
        if len(self.screen_stack) == 1:
            workspace.command_input.focus()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if isinstance(event.text_area, SqlEditor) and event.text_area.is_attached:
            workspace = workspace_for(event.text_area)
            event.text_area.refresh_search_matches()
            self._refresh_tab(workspace)
            self._update_editor_status(workspace)
            if len(self.screen_stack) > 1:
                return
            self._refresh_open_completion(workspace)
            self._queue_automatic_completion(workspace)
            self._update_status(workspace)

    def on_text_area_selection_changed(self, event: TextArea.SelectionChanged) -> None:
        if isinstance(event.text_area, SqlEditor) and event.text_area.is_attached:
            workspace = workspace_for(event.text_area)
            self._update_editor_status(workspace)
            self._refresh_open_completion(workspace)
            self._queue_automatic_completion(workspace)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if isinstance(event.option_list, CompletionMenu):
            event.stop()
            self._accept_completion(workspace_for(event.option_list))

    def load_sql_file(
        self,
        path: str | Path,
        source_workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        resolved = Path(path).resolve()
        for workspace in self._workspaces.values():
            if workspace.current_file == resolved:
                self._activate_tab(workspace.tab_id)
                return
        try:
            text = read_sql_file(resolved)
        except (OSError, UnicodeError) as exc:
            self.show_message(f"{type(exc).__name__}: {exc}")
            return
        source = source_workspace or self.active_workspace
        workspace = source if source.is_clean_untitled else self._add_workspace()
        if workspace.is_mounted:
            self._populate_file(workspace, resolved, text)
        else:
            workspace.pending_mount_action = lambda: self._populate_file(
                workspace,
                resolved,
                text,
            )

    def _load_sql_file_now(
        self,
        path: Path,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        self.load_sql_file(path, workspace)

    def _populate_file(
        self,
        workspace: SqlExplorerWorkspace,
        path: Path,
        text: str,
    ) -> None:
        editor = workspace.editor
        editor.text = text
        editor.cursor_location = (0, 0)
        workspace.current_file = path
        workspace.saved_text = text
        self._activate_tab(workspace.tab_id)
        self._set_notice(f"Loaded {path}", workspace)
        self._refresh_tab(workspace)
        self._update_status(workspace)
        self.call_after_refresh(self._update_status, workspace)
        editor.focus()

    def _navigation_closed(self, path: Path | None, tab_id: str | None = None) -> None:
        if path is not None:
            workspace = self._workspaces.get(tab_id or self._active_tab_id)
            self.load_sql_file(path, workspace)

    def _handle_command(self, parts: list[str]) -> None:
        if not parts:
            return
        command, *arguments = [part.strip() for part in parts]
        if self._exit_requested and command != "cancel":
            self._set_notice("Waiting for existing work to stop.")
            return
        if command in {"s", "d", "u", "pd", "pu", "start", "end", "cursor"}:
            self._command_navigation(command, arguments)
            return
        handlers = {
            "cancel": self._command_cancel,
            "create_table": self._command_create_table,
            "clear": self._command_clear,
            "confirm": self._command_confirmation,
            "connections": self._command_connections,
            "db": self._command_database,
            "exit": self._command_exit,
            "exit!": self._command_exit_force,
            "format": self._command_format,
            "help": self._command_help,
            "journal": self._command_journal,
            "del": self._command_delete,
            "mode": self._command_mode,
            "keyboard": self._command_keyboard,
            "results": self._command_results,
            "mv": self._command_move,
            "mvs": self._command_move_select,
            "open": self._command_open,
            "cp": self._command_copy,
            "pst": self._command_paste,
            "quit": self._command_exit,
            "q": self._command_exit,
            "q!": self._command_exit_force,
            "wq": self._command_write_quit,
            "run": self._command_run,
            "save": self._command_save,
            "settings": self._command_settings,
            "shortcut": self._command_shortcut,
            "to_csv": self._command_to_csv,
            "to_excel": self._command_to_excel,
        }
        handler = handlers.get(command)
        if handler is None:
            self.show_error(SqlExplorerConfigurationError(f"Unknown command: {command}"))
            return
        handler(arguments)

    def _command_run(self, arguments: list[str]) -> None:
        if arguments:
            self.show_error(SqlExplorerConfigurationError("Usage: run"))
            return
        self.action_run_query()

    def _command_create_table(self, arguments: list[str]) -> None:
        if arguments:
            self.show_error(SqlExplorerConfigurationError("Usage: create_table"))
            return
        workspace = self.active_workspace
        if workspace.busy or self._query_scheduler.job_for_tab(workspace.tab_id) is not None:
            self._set_notice("This tab already has a queued or running query.", workspace)
            return
        database = workspace.session.database

        def submit(options: dict[str, Any] | None) -> None:
            if options is not None and workspace.tab_id in self._workspaces:
                self._enqueue_query(workspace, creation_plan(options), database)
            workspace.command_input.focus()

        self.push_screen(
            CreateTableScreen(
                database.connection_key, database.backend, workspace.create_table_draft
            ),
            submit,
        )

    def _command_open(self, arguments: list[str]) -> None:
        if arguments:
            self.show_error(SqlExplorerConfigurationError("Usage: open"))
            return
        self.action_open_navigation()

    def _command_mode(self, arguments: list[str]) -> None:
        if not arguments or arguments == ["exploratory"]:
            self._set_notice("Current mode: exploratory.")
            return
        if arguments == ["navigation"]:
            self.action_open_navigation()
            return
        self.show_error(
            SqlExplorerConfigurationError("Available modes are exploratory and navigation.")
        )

    def _command_help(self, arguments: list[str]) -> None:

        if arguments not in ([], ["shortcuts"], ["movement"]):
            self.show_error(SqlExplorerConfigurationError("Usage: help [shortcuts|movement]"))
            return
        content = (
            MOVEMENT_HELP
            if arguments == ["movement"]
            else SHORTCUTS_HELP
            if arguments
            else HELP_TEXT
        )
        self.show_message(content)
        self.active_workspace.result_message.update_help(content)

    def _command_exit(self, arguments: list[str]) -> None:
        if arguments:
            self.show_error(SqlExplorerConfigurationError("Usage: exit"))
        else:
            self._request_exit()

    def _command_cancel(self, arguments: list[str]) -> None:
        if arguments:
            self.show_error(SqlExplorerConfigurationError("Usage: cancel"))
            return
        self._request_cancel(workspace=self.active_workspace, exit_after=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, TabSelectButton):
            self._activate_tab(event.button.tab_id)
        elif isinstance(event.button, TabCloseButton):
            self._request_close_tab(event.button.tab_id)
        elif isinstance(event.button, NewTabButton):
            self.action_new_tab()
        elif event.button.id == "close-results":
            self.close_results(workspace=workspace_for(event.button))
        elif event.button.id == "run-query":
            workspace_for(event.button).command_input.focus()
            self.action_run_query()
        elif event.button.has_class("interrupt"):
            workspace_for(event.button).command_input.focus()
            self._request_cancel(
                workspace=workspace_for(event.button),
                exit_after=False,
            )

    def _command_database(self, arguments: list[str]) -> None:
        if len(arguments) != 1:
            self.show_error(SqlExplorerConfigurationError("Usage: db DB_KEY"))
            return
        workspace = self.active_workspace
        if workspace.busy:
            self._set_notice(
                "Wait for the current SQL operation before switching databases.",
                workspace,
            )
            return
        previous_key = workspace.session.database.connection_key
        try:
            database = workspace.session.switch_database(arguments[0])
        except Exception as exc:  # noqa: BLE001 -- validation errors are rendered in the TUI.
            self.show_error(exc, workspace)
            return
        self._completion_pool.release(workspace.tab_id, previous_key)
        workspace.completion = None
        self.close_results(focus_editor=False, workspace=workspace)
        self._start_completion_coordinator(workspace)
        self._refresh_tab(workspace)
        self._update_status(workspace)
        self._set_notice(
            f"Switched to {database.connection_key} ({database.backend}).",
            workspace,
        )

    def _command_shortcut(self, arguments: list[str]) -> None:
        if len(arguments) != 1:
            self.show_error(SqlExplorerConfigurationError("Usage: shortcut KEY|reset"))
            return
        try:
            settings = self.session.set_run_binding(arguments[0])
        except Exception as exc:  # noqa: BLE001 -- settings errors are rendered in the TUI.
            self.show_error(exc)
            return
        for workspace in self._workspaces.values():
            workspace.session.settings = settings
        self._install_primary_binding(settings.run_binding)
        self._update_all_statuses()
        self._set_notice(f"Primary run shortcut: {settings.run_binding}.")

    def _command_confirmation(self, arguments: list[str]) -> None:
        if len(arguments) != 1 or arguments[0].lower() not in {"on", "off", "toggle"}:
            self.show_error(SqlExplorerConfigurationError("Usage: confirm on|off|toggle"))
            return
        value = arguments[0].lower()
        enabled = (
            not self.session.settings.confirm_mutations if value == "toggle" else value == "on"
        )
        try:
            settings = self.session.set_confirmation(enabled=enabled)
        except OSError as exc:
            self.show_error(exc)
            return
        for workspace in self._workspaces.values():
            workspace.session.settings = settings
        self._update_all_statuses()
        state = "on" if settings.confirm_mutations else "off"
        self._set_notice(f"Mutation confirmation is {state}.")

    def _command_clear(self, arguments: list[str]) -> None:
        if len(arguments) != 1 or arguments[0].lower() not in {"query", "results", "all"}:
            self.show_error(SqlExplorerConfigurationError("Usage: clear query|results|all"))
            return
        target = arguments[0].lower()
        workspace = self.active_workspace
        if target in {"query", "all"}:
            editor = workspace.editor
            editor.text = ""
            editor.collapse_to_active()
        if target in {"results", "all"}:
            self.close_results(workspace=workspace)
        self._set_notice(f"Cleared {target}.", workspace)

    def _install_primary_binding(self, binding: str) -> None:
        if self._primary_binding and self._primary_binding != "f5":
            _remove_dynamic_binding(self._bindings, self._primary_binding)
        if binding != "f5":
            self._bindings.bind(
                binding,
                "run_query",
                "Run",
                show=False,
                priority=True,
            )
        self._primary_binding = binding
        self.refresh_bindings()

    def copy_to_explorer_clipboard(
        self, value: str, *, fragments: tuple[str, ...] | None = None
    ) -> None:
        self._terminal_clipboard.copy(value)
        with suppress(pyperclip.PyperclipException):
            pyperclip.copy(value)
        self._clipboard = value
        self._clipboard_fragments = fragments

    def clipboard_fragments(self, value: str) -> tuple[str, ...] | None:
        if value != self._clipboard:
            self._clipboard_fragments = None
        return self._clipboard_fragments

    def paste_from_explorer_clipboard(self) -> str:
        try:
            value = cast("str", pyperclip.paste())
        except pyperclip.PyperclipException:
            return self._clipboard
        self.clipboard_fragments(value)
        return value

    def _update_all_statuses(self) -> None:
        for workspace in tuple(self._workspaces.values()):
            self._update_status(workspace)

    def _update_status(self, workspace: SqlExplorerWorkspace | None = None) -> None:
        if not self.screen_stack:
            return
        workspace = workspace or self.active_workspace
        journal = getattr(workspace.session, "journal", None)
        if journal is not None:
            warning = journal.take_warning()
            if warning:
                self.notify(warning, severity="warning", timeout=10)
        try:
            summary = workspace.query_one(QuerySummaryBar)
            interrupt = workspace.query_one(".interrupt", Button)
            run = workspace.query_one("#run-query", Button)
            summary.update_presentation(query_summary_for(workspace))
        except NoMatches:
            return
        run.disabled = workspace.busy or workspace.query_state != "ready"
        run.display = not run.disabled
        interrupt.disabled = not workspace.busy or workspace.cancelling
        interrupt.display = workspace.query_state in {"running", "cancelling"}
        self._refresh_tab(workspace)

    def _update_editor_status(self, workspace: SqlExplorerWorkspace | None = None) -> None:
        if not self.screen_stack:
            return
        workspace = workspace or self.active_workspace
        try:
            row, column = workspace.editor.cursor_location
            position = Text("SQL  Ln ")
            accent = self.get_css_variables()["accent"]
            position.append(str(row + 1), style=accent)
            position.append(", Col ")
            position.append(str(column + 1), style=accent)
            if self.keyboard_mode:
                position.append("  KBD", style=accent)
            workspace.query_one("#editor-status", Static).update(position)
            workspace.query_one("#column-ruler", Static).refresh(layout=True)
        except NoMatches:
            return

    def _set_notice(
        self,
        message: str | None,
        workspace: SqlExplorerWorkspace | None = None,
    ) -> None:
        if self.screen_stack:
            workspace = workspace or self.active_workspace
            workspace.find_notice_active = False
            if message != workspace.completion_loading_notice:
                workspace.completion_loading_notice = None
            with suppress(NoMatches):
                notice = workspace.query_one("#notice", Static)
                notice.update(Text(message or "", no_wrap=True, overflow="ellipsis"))
                notice.tooltip = message


__all__ = [
    "CommandInput",
    "ConfirmMutationScreen",
    "DatabasePickerApp",
    "FindReplaceBar",
    "ResultMessage",
    "ResultTable",
    "SqlEditor",
    "SqlExplorerApp",
    "_format_cell",
]
