[All module docs](../README.md)

# analytics_toolkit.sql_explorer

`sql_explorer` opens an exploratory terminal interface over a database key from
the current project's `.connections` file. The base package does not install
its interface, syntax, or clipboard dependencies; install the optional extra:

```bash
pip install 'analytics-toolkit[tui]'
```

## All SQL Explorer Functions

- [All SQL explorer functions](functions/index.md)

## Workflow Guides

- [Launch and execution](#launch-and-execution)
- [Tabs and scheduling](#tabs-and-scheduling)
- [Editor and completion](#editor-and-completion)
- [Navigation mode](#navigation-mode)
- [Results and clipboard](#results-and-clipboard)
- [Query status and cancellation](#query-status-and-cancellation)
- [Query journal](#query-journal)
- [Commands](#commands)
- [Settings](#settings)
- [Creating tables](#creating-tables)

## Launch and execution

Launch from a shell with a `.connections` key:

```bash
atk tui gp
```

Omit the key to choose from valid entries inside the terminal, or launch from a
terminal Python or IPython console:

```python
from analytics_toolkit import sql_explorer

sql_explorer.run("gp")
```

On first launch, Explorer searches all accessible mounted local disks for
virtual environments identified by `pyvenv.cfg`, then searches from each
environment upward for the nearest `.connections`. It includes the normal
calling-directory and current-directory candidates and deduplicates paths.
Network and pseudo filesystems, inaccessible directories, and directory symlinks
are skipped. The scan runs in the background and can be cancelled.

When the completed scan finds one file, Explorer selects it automatically.
Multiple files open a path picker with the database picker's arrow-key and Enter
navigation. `Ctrl+L` focuses manual path entry; Escape cancels. If discovery
finds nothing, enter an existing `.connections` path manually.

Explorer remembers the selected absolute path in its per-user settings, shared
across virtual environments. Later launches reuse it; a missing file triggers
rediscovery. Invalid files show an error and return to selection. An explicit
`general.set_connections_path(...)` takes precedence when launching from Python.
This persistent preference belongs to Explorer; ordinary SQL and Airflow
configuration discovery retains its existing behavior. The longer command
`analytics-toolkit sql explore [DB_KEY]` remains supported.

Use `connections` in the command pane to reopen discovery and choose another
file. Choosing a different file asks Save / Don't Save / Cancel for changed
tabs, removes queued queries, cancels running queries, and waits for user-query
and metadata workers before switching sources. Save or cancellation failures
keep the old source. After switching, choose a database key and start in one
clean tab; old results and completion caches are discarded. Cancelling file
selection or a save prompt keeps the existing workspace. Cancelling the new
database picker exits Explorer, as at initial launch.

The launcher requires an interactive terminal. Notebook kernels and redirected
standard input or output cannot host the TUI.

`Ctrl+Enter` and `F5` are the recommended portable run shortcuts. Explorer Ctrl
shortcuts also accept terminal-forwarded macOS Command and Fn-like modifier
events. `Fn+Enter` runs when reported as keypad Enter, and `Cmd+Enter` runs when
the terminal forwards that chord. Terminals and multiplexers may intercept
Command or Fn before the application receives it, so Ctrl remains portable.

When the editor has non-empty selections, every selected fragment is joined in
document order with newlines, then planned, confirmed when necessary, and
executed. Otherwise, the complete buffer runs. This lets a selected `SELECT`
line and a separately selected `FROM` line execute as one statement. Starting a
query does not replace the editor text or collapse its selections. A selected
multi-statement fragment follows the same routing and mutation-confirmation
rules as a full buffer, and the confirmation dialog shows the SQL that will
execute.

A single row-producing statement uses `sql.read`. A multi-statement selection
or buffer whose final statement produces rows uses `sql.execute_read`. SQL with
no result uses `sql.execute`. Non-read statements require confirmation by
default; exploratory mode is not a database-enforced read-only session.

## Tabs and scheduling

Each tab is an independent SQL workspace with its own editor, command line,
database selection, result or error pane, completion UI, file, and focus
position. Labels use `[db] file.sql`; unsaved work adds `*`, and a new tab uses
`[db] Untitled N`. Click the trailing `+` or press `Ctrl+T` to create a tab.
Click its `×` or press `Ctrl+W` to close it. `Ctrl+Tab` moves forward and
`Ctrl+Shift+Tab` moves backward with wraparound, like browser tabs.
`Ctrl+PageDown` and `Ctrl+PageUp` remain available as alternatives. The final tab remains open.

Closing a changed file or a non-empty untitled tab asks whether to Save, Don't
Save, or Cancel. Closing a running tab first applies that decision, then targets
only that tab's query for cancellation and waits for its worker to finish. A
cancellation failure keeps the tab open. Exiting checks every dirty tab.

Opening a file focuses its existing tab when it is already open. Otherwise it
reuses the active clean untitled tab or opens a new tab, preserving the current
workspace. New tabs inherit the active database, after which `db DB_KEY` changes
only the selected tab.

Changing databases preserves the tab's filename or `Untitled N` label and dirty
marker, resizing the tab to fit the updated database alias.

User queries enter a shared FIFO queue for their selected database. At most one
user query runs on each database across all tabs, while queries for different
databases may run in parallel. Each tab may have only one queued or active
query, and the SQL plus database are captured when Run is pressed. Metadata
completion uses a separate interactive FIFO worker per database alias. Tabs share
its cache and a second worker for background names discovery. Background scans
therefore do not hold up interactive metadata requests or user SQL.

## Editor and completion

The `format` command formats selected SQL, or the complete active editor when
nothing is selected, through
[`sql_format.format_sql`](../sql_format/functions/format_sql.md). It uses the
active database dialect and the formatter's defaults, including lowercase
keywords, four-space indentation, `where 1=1` normalization, and positional
grouping/ordering where applicable. Multiple statements are formatted separately
with a blank line between them. Formatting is local, does not execute SQL, and
can be undone in one step. If any selected statement cannot be formatted, no
editor text changes. Command focus stays in the command pane.

Selectable controls share the startup database picker's subtle mouse-hover
highlight. Keyboard selections use the active tab's amber background and dark
text across buttons, tabs, database and completion lists, file navigation,
and result cells. Editor and input text selections retain their previous
translucent highlighting. Hovering a selected control keeps its amber selection
visible. Unselected dialog buttons use neutral colors.

Clicking anywhere in the command pane focuses command entry. Clicking the
editor pane border or line/column status focuses the editor without moving its
cursor or selection. Buttons, search fields, and completion choices still
perform their actions. After executing a command,
focus remains in the command pane. Secondary editor cursors remain visible on empty lines as well as lines containing text.

The editor uses steady block carets for the main and secondary cursors, styled
exactly like the command pane input's cursor: the character cell at each cursor is
drawn in the input cursor colors (Textual's `input--cursor` style and theme
variables), so the character under the cursor stays readable in inverted colors.
Carets are drawn over the cell at the cursor position, never in an extra cell, so
text never shifts and soft wrapping and mouse clicks map cells directly to columns.
Expanded tabs and wide characters are covered across all of their visible cells.
At line end and on empty lines the caret is a full-cell block in the same colors.
Carets and selections remain visible when the command or find input has focus;
selection and yellow find backgrounds stay on every other cell, and native block
colors are never drawn beneath a caret. Carets never change the SQL buffer.
Text inputs retain steady non-blinking carets. The compact active tab uses a dark surface with amber text and always includes its database key.
The editor displays line numbers, keeps its vertical scrollbar on the right,
shows the active one-based line and column in its lower-right corner without
covering the first editor rows, applies SQL syntax
highlighting, and keeps long SQL lines unwrapped. The `tui` extra installs the Textual 0.73 legacy parser
stack on Python 3.10–3.12 and Textual 0.89 with `tree-sitter-sql` on Python
3.13–3.14, so highlighting is available on every supported Python version. If
a parser installation is damaged or cannot load, the editor still opens
without highlighting and remains editable.

Portable editing keys include Home, End, arrows, Shift+arrows, Ctrl+A,
Ctrl+Left, Ctrl+Right, Tab, Shift+Tab, Enter, Escape, Ctrl+C, Ctrl+Enter, and F5.
Home always moves every cursor to column zero of its current logical line and
collapses its selection; Ctrl+Home goes to the start of the document. Ctrl+A
selects the full buffer. Ctrl+Left and Ctrl+Right move every cursor by one word,
and their Shift variants extend every cursor's independent selection.
Ctrl+Shift+Up and Ctrl+Shift+Down extend
each existing selection by one logical line, preserving its anchor and intended
column across short or empty lines. Repeated presses extend across many lines;
reversing direction shrinks the selection without creating cursors. Clicking in the
editor chooses a new preferred column, even when the caret stays at the same
clamped position. Shift+Up and Shift+Down add a cursor above or below the active cursor. Repeating the key
chains cursors across as many logical lines as needed;
pressing toward an existing cursor at the exact projected position removes it.
Other positions on that row remain, and at least one cursor always remains.
Each cursor has an independent selection, and editing or
pasting applies at every cursor. Copying with multiple cursors retains one
fragment per selection in document order, including empty selections. If all
are empty, copying or cutting clears the clipboard and deletes nothing. Paste
distributes those fragments when
their count matches the destination cursor count. Otherwise, matching clipboard
lines are distributed, including text copied outside Explorer; one trailing line
ending is ignored for this comparison. If neither count matches, each cursor
receives the whole clipboard. A single cursor receives the joined text. Copying
elsewhere in Explorer or receiving different clipboard text clears the stored
fragments. Identical external replacement cannot be detected by text comparison.
A successful empty system-clipboard read stays empty; only transport failure uses
the internal fallback. Ctrl+C/Ctrl+V, `cp`/`pst`, cut, and terminal paste share
these rules. Copying with one unselected cursor retains whole-buffer copy.
Escape collapses multiple cursors to the active
one before toggling focus between the editor and command panel. F6 and Shift+F6
cycle panes explicitly; arrows never switch panes. Tab and Shift+Tab indent or
unindent selected logical lines. Double-clicking selects a complete SQL word such
as `table_name`.

`Ctrl+F` opens a floating Find/Replace overlay on the upper-right side of the
query area, using 40% of its width (32–56 columns) and 8 terminal rows.
Single-row fields and buttons leave one blank row between inputs and actions.
A right-aligned `×` close button sits on its own row above the Find input.
Below it, Find, Replace, Next, Replace, and Replace All appear in that order without reducing the normal editor width. Match highlighting and
Escape-to-close remain available. The close button also clears search
highlights and returns focus to the editor. Search feedback appears in the
command pane only while Find/Replace is open; closing it clears that feedback
without removing a newer command or query notice. While it is open, Up and Down cycle through
its controls; Left and Right keep their normal text-caret behavior in its
inputs. When Replace or Replace All is focused, either Left or Right switches
to the other button without executing it; Enter activates the focused button.

Every single-line field, including commands, Find/Replace, navigation paths,
and export or SQL filenames, supports Shift selection, word selection,
`Ctrl+A`, copy, cut, paste, undo, and redo. Terminal-forwarded Command keys use
the same portable Ctrl behavior. Typing, pasting, or deleting replaces the
active selection, and pasted values remain single-line.

Tab is reserved for completion and indentation. Shift+Tab requests columns in
a SELECT projection or WHERE expression even with a blank prefix; elsewhere it unindents. Neither
key moves focus. Ctrl+Space also requests completion without indentation.
With multiple editor cursors, completion is disabled and Tab only indents.
Accepting complete SQL or command tokens adds a space unless whitespace or
closing punctuation already follows. Catalog, schema, and ClickHouse database
completion inserts a trailing dot with no space, ready to continue qualification.
At a single caret after `select` at line end, Tab completes the line to `select * `
(including one trailing space). The next Tab inserts a new line and `from ` at
the same indentation. Both shortcuts accept absent or existing trailing whitespace,
including when the current SELECT follows unfinished SQL elsewhere in the editor.
For Trino, this shortcut inserts `from ` and opens catalog autocomplete.
Accepting a catalog inserts its name followed by `.` and opens its schema menu;
accepting a schema appends `.` and opens tables from that schema.
These two contexts are case-insensitive.

In the editor, Tab is conditional:

1. The two exact SELECT shortcuts above take precedence. Otherwise, if the
   completion menu is open, Tab accepts its highlighted suggestion.
2. If the cursor has one matching suggestion, Tab inserts it immediately.
3. If the cursor has multiple matches, Tab opens the suggestion menu.
4. If metadata is needed, Tab requests it and applies the same one-or-many rule.
5. Otherwise, Tab performs normal indentation.

Automatic SQL completion is enabled by default. After an edit or cursor-context
change, a debounced popup offers eligible names even with an empty prefix. It
never inserts a single match automatically. Suggestions inside comments and
string literals, or with multiple cursors, are suppressed. Escape dismisses the
popup until another edit, cursor-context change, or manual request. Disable
**Show SQL autocomplete automatically** in Settings to keep only manual completion.
Explicitly accepted namespace completions continue to the next menu even with
automatic popups disabled.

Candidates are filtered to the current SQL scope and typed prefix before ranking.
The most frequently accepted suggestions appear first, with alphabetical ties.
Counts persist locally by connection and namespace/table identity; showing a
popup or executing SQL does not increment them. Aliases and CTEs remain limited
to the current query scope.

SQL completion menus sit below the active SQL row, or above it when space below
is limited, and follow scrolling and terminal resizing without covering that row.
A menu temporarily hidden by layout reappears when there is space again; Escape
clears its candidates so later layout changes cannot reopen it.
Completion menus shrink to their remaining matching rows. Catalog, schema,
table, keyword, and column suggestions all filter locally as the prefix changes.

Schema suggestions, including ClickHouse database names, hide generated names
with the structure `hex-ID__hex-ID__suffix`: both hexadecimal IDs must contain
at least 16 characters, followed by a nonempty suffix. Matching ignores case
and applies to saved and freshly fetched names. These schemas remain in metadata
and can still be typed explicitly; catalog, table, and column suggestions are
unaffected.

The editor keeps keyboard focus while the menu is open, so continued typing or
backspacing filters the visible options. A typed prefix that narrows the menu to
one option remains editable until Tab or Enter accepts it. Up and Down move the
highlight, and Escape closes the menu. Local keyword completion uses lower-case
SQL keywords and does not query a database. Backend metadata completion supports
Trino catalogs, schemas, and tables; Greenplum schemas and tables; and ClickHouse
databases and tables. Opening a connection reads only top-level names: GP schemas,
CH databases, or Trino catalogs. Deeper metadata is fetched only for the
namespace/table being used, and every successful extraction is saved, including
columns. Previously saved metadata has no timer expiry; successful user SQL
updates only the affected objects. Same-request lookups from
multiple tabs fan out from one metadata operation. Closing a tab removes its
queued callbacks without affecting other subscribers. Every cursor-position or
text change cancels that tab’s pending metadata request; the server query is
cancelled when no other subscriber still needs it. Dismissed requests cannot
reopen the menu, including after the cursor returns to its old position. Metadata never replaces
the visible user-query status.
Metadata failures remain in private diagnostics; they do not open error panes or
replace notices in the terminal interface. A failed lookup keeps saved names.

Table completion is available only after `FROM`, `JOIN`, `UPDATE`, or `INTO`.
There is no minimum table-name prefix length. When a namespace has no saved
snapshot, Tab requests its complete table listing. Explorer saves the listing
and filters it locally for the typed prefix. Prefixes match literally, ignoring
case. Characters such as `%` and `_` do not act as SQL wildcards. An empty prefix lists
all names in that scope. Saved scoped listings are filtered locally without
time-based refresh. A catalog,
database, or schema change permits a new lookup; changing the SQL clause or
cursor position reuses matching cached names.

After unqualified FROM or JOIN, completion also includes CTE names visible in
the current query, even when the name is on the next line. CTE names are available
locally while database metadata loads and remain available if that lookup fails.
They share the menu with matching tables and namespaces; namespace entries in
this mixed menu end in a dot. CTEs from another statement or an unrelated nested
query are excluded. Schema-qualified names continue to use database metadata.

Column completion is available in SELECT projections and WHERE expressions,
including operands after AND/OR, when the source tables are present after FROM/JOIN.
An unquoted non-keyword identifier prefix must touch the cursor
on its left on the same line, and the character cell immediately on its right
must be whitespace or the end of the line. Blank prefixes, unquoted keywords, and
positions inside words do not request columns with Tab. Shift+Tab explicitly allows a blank
left-hand prefix, while keeping the right-hand whitespace and single-cursor rules.
It resolves aliases, joined tables, nested SELECTs,
derived tables, and CTE output names, including explicit column lists and stars.
Quoted column names retain their exact identity, including whitespace inside
the quotes; `" id"` remains distinct from `id` when completion is accepted.
Quoted reserved column names also remain identifiers when Tab accepts completion.
At boundaries that do not allow column completion, such as before a comma or
closing quote, Tab leaves the quoted identifier intact.
Escaped quote characters and dots inside a quoted name remain part of its identity.
Database table names retain that identity when offered alongside CTEs.
Press Tab or Ctrl+Space immediately after `alias.` to list all columns from that
source. With automatic autocomplete enabled, typing the dot opens the menu too.
A prefix after the dot filters the suggestions. Aliases with or without AS work for physical tables and CTEs.
Ambiguous unqualified
columns are offered with their source qualifier. Tab requests columns through
a separate `SELECT * FROM <table> LIMIT 1` probe for each uncached source table,
without executing the editor SQL. This requires SELECT access and may read one
row, whose values are discarded. Empty tables still provide column names.
ClickHouse probes include materialized and alias columns; HTTP connections use
JSON metadata so empty results retain their names. A failed probe, or one exceeding
five seconds, triggers cancellation and closure requests plus a fresh metadata-only
fallback. An unresponsive probe driver cannot block that fallback. Failures remain
in private diagnostics rather than terminal error notices. Successfully extracted
column names are saved and reused across launches without timer expiry; successful
user SQL updates the affected table's metadata. Frequency ranking uses accepted
suggestions, with alphabetical ties.
For an unqualified Greenplum table, the metadata worker first resolves the
physical relation through the effective search path. A table found in `public`
is cached under `public`, even when `current_schema()` names another schema.
Explicit schema names never reuse another schema's columns. Successful SQL and
DDL invalidate affected unqualified bindings so nearer relations can shadow
older ones. Ranking reuses resolved bindings without metadata queries; CTE and
derived outputs retain local completion identities.
Unresolvable SQL and recursive outputs without determinable names are omitted.

For example, `|` marks the caret before requesting completion:

```sql
select t1.| from analytics.customers as t1
-- offers the columns of analytics.customers

select * from analytics.customers t1 where t1.na|
-- offers matching column names, such as name

with recent as (select id as customer_id from analytics.customers)
select * from rec|
-- offers recent; after FROM recent r, r. offers customer_id
```

## Navigation mode

File navigation is a separate modal mode, not a permanent workspace pane. Open
an existing file with `Ctrl+O`, terminal-forwarded `Cmd+O`, `open`, or `mode
navigation`. Escape returns to the editor without opening a file. `Ctrl+S` or
`save` writes edits back to the opened `.sql` file. When the tab is untitled,
Save starts the new-file flow, writes the editor text exactly, and continues in
that file without replacing editor state. `Ctrl+N` always creates a blank SQL
file; it reuses a clean untitled tab or opens the file in a new tab so an active
file or dirty buffer stays untouched. Both flows ask for a filename and
destination directory and never overwrite an existing file.

Navigation starts at resolved `Path.cwd()` on the host running the Explorer.
Consequently, an Explorer launched over SSH reads the remote host's filesystem,
not the Linux client's filesystem. Directories appear first, then all regular
files, with case-insensitive sorting; hidden and non-SQL files remain visible.
Symlinks that resolve outside the navigation root are omitted.

Normal typing goes into the path field and filters the current path segment.
Tab completes a sole match or cycles through multiple visible candidates;
Up and Down move through those candidates. Enter or click descends
into a directory. On a file, Enter or click opens it only when its suffix is
`.sql` (case-insensitive); other files remain visible but cannot be opened.
The current SQL file path appears in the tab tooltip. File browsing never
renames or deletes files; save writes only an opened existing `.sql` file, and
new-file creation is limited to the selected project directory. File, decoding, and
permission failures appear in the originating tab's result/message surface and
do not terminate the Explorer.

When navigation is choosing a destination directory, the first Escape focuses
and arms **Select this directory**. Enter then confirms the displayed directory;
a second Escape cancels. Any arrow key returns to path navigation and also
performs its normal move. The ordinary open-file browser still closes on its
first Escape.

## Results and clipboard

Click the top-right `×` in the results/error pane to dismiss output and return
to the editor. Closing output preserves SQL text and query outcome/timing.

At most 200 result rows are displayed, with the result grid's vertical
scrollbar on the right. The query, result, and command panes use square borders
with a one-row separation so their focus treatments never overlap.
Supported final queries use `row_limit=201` through `sql.read` or
`sql.execute_read`, adding or tightening the outer SQL limit without a subquery
wrapper. This lets the Explorer indicate when more than 200 rows exist. Smaller
existing limits are preserved. Commands such as `SHOW`, `EXPLAIN`, and mutations
with `RETURNING`, plus queries that cannot safely be rewritten, run unchanged;
their full result is fetched before the display cap is applied. Full exports
rerun capped queries without Explorer’s added limit. Finite Decimal cells display without
insignificant trailing zeros. Integers, decimals, and floating-point values use
comma thousands separators. Nulls display as `NULL`, and embedded tabs or line
breaks are escaped visibly.

Rows have visual labels beginning at 1. Click selects one data cell; drag or
Shift-click creates an inclusive rectangular range; Shift+arrows extend it.
Plain arrows clear the rectangle and move the active cell. Up from the first
result row selects its column header; Left and Right move between headers, Down
returns to the same column's first row, and a second Up leaves the result pane.
Clicking a header selects only that header label. Ctrl+C copies underlying cell values as tab-separated columns and newline-separated
rows, without display thousands separators or truncation: an integer shown as
`1,000` copies as `1000`. Text commas and numeric precision are preserved; nulls
remain `NULL`, and embedded tabs or line breaks remain escaped. Visual row labels are never
copied, and an ordinary data rectangle never gains a header row.

Copy first emits a base64-encoded OSC 52 sequence to the active terminal. This
is the SSH-compatible route by which a terminal on a Linux client can place
remote Explorer text in the client's local clipboard. OSC 52 may be disabled by
terminal or multiplexer policy. The Explorer still attempts remote Pyperclip
and keeps an in-memory fallback, but it does not assume that a remote macOS
clipboard and a local Linux clipboard are the same. Bracketed paste is the
portable SSH paste path; Ctrl+V/Pyperclip remains a local fallback.

## Query status and cancellation

The top of the command pane shows compact query cards instead of a verbose
query label. A running query has a rectangular loop with a moving, fading snake segment.
Its top and bottom strokes align with the query card borders using ordinary
terminal line characters, without plugins. Elapsed time refreshes every 0.1 seconds
while running, showing tenths of a second below one minute (for example, `0.1s`
or `12.3s`);
completed, failed, and cancelled queries retain their outcome and elapsed time
after result clearing, pane closing, focus changes, or tab switching. Successful
row-producing queries also retain their displayed row count, using `200+ rows`
when the result was server-truncated or `200 of 1,234 rows` when the total is
known. Durations adapt from sub-second values such as `0.128s` to values such as
`1m 05s`. After five minutes, a running query adds the warning
`consider optimizing your query or sit tight`.

The outlined amber **RUN** button occupies the rightmost position in the
status strip when the current tab is ready. It executes the same SQL selection
or editor contents as Ctrl+Enter, including mutation confirmation. RUN is hidden
while that tab has a queued, running, or cancelling query or another SQL
operation in progress; work on other tabs does not prevent submitting a query
from an idle tab.

The outlined red **STOP** button replaces RUN while a query is running. It is enabled only while a query can be interrupted. Operational
system notices share the status-button row; the command input sits below it.

The `STOP` button and `cancel` command use the same targeted cancellation
path. They identify only the active Explorer user-query label through
`sql.show_queries(...)` and call `sql.cancel_queries(...)` for matching IDs.
Metadata queries are cancelled independently when their cursor context becomes
irrelevant; STOP targets only user operations.
The STOP button is visible only for running user SQL, and remains visible but
disabled while cancellation is pending; the interface remains busy until the SQL worker acknowledges completion
or cancellation.

Escape toggles between the editor and command panel. From a visible result/error
pane, Escape moves to the command panel; use F6 and Shift+F6 to cycle panes.
Arrow keys stay within the focused pane. A confirmation or navigation modal consumes Escape
first; Find/Replace and completion overlays close before focus navigation.

## Metadata efficiency

Completion and namespace browsing use names-only queries, without relation-size
functions, row counts, or distributed-statistics lookups. Catalog, schema, and
namespace filters apply at discovery; literal name prefixes filter saved names locally. Greenplum partition children
are hidden when their logical parent is accessible; parent tables and views
remain available. Full `sql.show_tables` calls retain their statistics and
output shape while explicit schema/table filters narrow their base queries.

Metadata names keep their exact case and whitespace; names differing only by case
remain distinct. Completion quotes reserved words and other identifiers when
inserting SQL. Unqualified ClickHouse table completion searches only the current
database; an explicit database prefix searches that database. Database discovery
uses a SELECT from `system.databases`, including with automatic cluster routing.

Every launch loads saved names immediately. On connection activation, the
background worker reads only the top-level names: Greenplum schemas, ClickHouse
databases, or Trino catalogs. Entering or completing a specific catalog loads
its schemas; using a schema loads its tables; using a table loads its columns.
Unqualified names use the effective current/default namespace. No unrelated
namespace or descendant is scanned in advance.

Every complete successful listing, including an empty one, is saved. Partial
cluster results never replace or prune complete snapshots or mark a scan
successful. The last complete names remain available after a failed or partial
lookup, without a terminal error notice. Another explicit use can retry the
missing scope; no background timer repeatedly retries inactive scopes.

Saved metadata has no timer expiry. Successful user SQL updates only the
catalogs, schemas, tables and columns it references or changes. Successful
CREATE, DROP, RENAME, ALTER and SELECT INTO invalidate or update only affected
objects. Failed, cancelled, and internal metadata queries do not trigger metadata
refresh or count toward completion frequency. Historical query replay never
causes a startup namespace crawl. Form-based creation and exports that rerun SQL
retain their successful-query metadata handling. Ambiguous references never
trigger a speculative full scan.

Names, completeness state and accepted-suggestion counts are stored locally in
`.sql_explorer/metadata.sqlite3`, beside the selected `.connections` file.
Snapshots are isolated by connection configuration and exact namespace/table
identity; changing the connection configuration prevents reuse of old snapshots.
The metadata store does not contain credentials, query SQL or result rows.
Configuration changes rebind tabs sharing the connection, and stale or cancelled
workers cannot publish names. Unavailable or corrupt storage is recorded in
private diagnostics while Explorer continues with in-memory metadata.

Complete saved scoped listings support every prefix locally, including an empty
prefix. Same-scope requests across tabs share one live operation. Column discovery
keeps row counts disabled. Size/count details are fetched only by consumers that
request them.

## Commands

`del` performs forward Delete in the editor at every cursor, including deleting
selected text. It leaves focus in the command pane and supports normal Undo.
The editor caret stays visible while commands are entered. A column ruler above
the editor shows one compact row of 1-based logical column labels, spaced every
10 columns; the main cursor's full column number uses the existing accent color.
An empty document shows only column 1. All rows share the range of the longest
row, including its final insertion position. Typing or `mv` can grow that range;
displaying those columns never pads or changes the text on other rows.
The ruler and horizontal scrollbar follow the visible columns together, including
when the terminal is resized or the SQL buffer becomes shorter. The ruler
accounts for tabs and wide characters.

Absolute `mv` creates missing rows when its numeric destination is beyond the
document end. One invocation adds at most 100 lines; larger destinations stop
at the last row created. For example, `mv 10` in a two-line document adds eight
newlines and moves to row 10, column 1. A numeric column beyond the line end
adds at most 10 spaces per invocation, stopping at the last created column.
For example, `mv 1 100` on an empty line adds 10 spaces and reaches column 11.
Both extensions form one undoable edit. Relative movement,
page movement, and selections never extend the document.

In the command line, Tab or Ctrl+Space completes command names and supported
argument choices. `db ` completes configured database keys using configuration
validation only, without connecting to databases. Continued typing filters the
menu; Up/Down selects, Tab/Enter accepts, and Escape dismisses it. Accepting a
suggestion does not execute the command: press Enter again to submit.

Enter commands in the lower panel, with or without a leading colon:

- `run` - run the selection or complete editor buffer
- `create_table` - open the table creation form for the current tab
- `format` - format selections or the complete editor using the active SQL dialect
- `open` - enter remote-host SQL file navigation mode
- `save` - save edits to the opened SQL file
- `cancel` - request cancellation of the active Explorer user query
- `mode [exploratory|navigation]` - show the current mode or enter navigation
- `mv [ROW [COL]]` - absolute movement; omitted coordinates default to 1
- `s ROW COL ROW COL` - inclusive absolute selection
- `mvs ROW COL` - select from the main caret through a destination
- `mv s|e|n|p` / `mvs s|e|n|p` - line or word movement/selection
- `d [N]`, `u [N]`, `pd [N]`, `pu [N]` - bounded line/page navigation
- `start`, `end` - move and scroll to document boundaries
- `cursor N u|d` - add cursors above/below, retaining the original main cursor
- `keyboard [on|off|toggle]` - report/change editable keyboard mode (F8 toggles)
- `results switch` - toggle horizontal/vertical results
- `results expand N`, `results shrink N` - resize in terminal rows/columns
- `cp` - copy one fragment per cursor in document order, including empty selections; with one unselected cursor, copy the whole editor
- `pst` - paste clipboard fragments or matching lines in document order, otherwise the full clipboard at every cursor or selection
- `db DB_KEY` - switch to another valid configured connection
- `shortcut KEY|reset` - save a run shortcut or restore `Ctrl+Enter`
- `settings` - open the settings menu for all Explorer preferences
- `confirm on|off|toggle` - change and save mutation confirmation
- `clear query|results|all` - clear workspace content
- `to_excel` - choose a project directory and save the current result as `.xlsx`
- `to_csv` - choose a project directory and save the current result as `.csv`
- `help` - concise command groups
- `help shortcuts` - non-movement shortcuts
- `help movement` - complete movement/selection reference and examples
- `exit`, `quit`, or `q` - close the Explorer, asking about unsaved changes
- `exit!` or `q!` - close without the Save/Don’t Save dialog, discarding unsaved edits
- `wq` - save every changed tab and exit; untitled tabs request a filename and
  directory. A cancelled or failed save keeps the Explorer open.

Commands are case-sensitive. Coordinates are 1-based: `S` means the first row
or column, and `E` means the last row or physical line end, including trailing
spaces. `s` is absolute inclusive selection; `mvs` starts at the main caret.
The short `mvs S`/`mvs E` aliases select to the current line's start/end.
Word actions accept an optional positive repeat count. Relative moves affect
all cursors; absolute moves and selections collapse extras. Absolute `mv` creates
missing rows, adding at most 100 per invocation and stopping at the last created
row. Missing columns add at most 10 spaces per `mv` invocation. Absolute
selection rows must exist; selection columns and relative navigation clamp at
boundaries. Relative navigation never changes the document.

Each cursor moves independently, including distinct positions on the same row.
Left/Right crosses logical line boundaries; a plain Left/Right or word move
collapses each selection toward that direction. Short lines clamp the visible
caret while preserving each cursor's intended column for vertical movement.
Overlapping selections merge while retaining the primary cursor and direction.
Typing, pasting, deleting, and indentation form one undoable transaction;
undo/redo restores every cursor and its intended column. Cursor snapshots follow
the retained undo/redo history: discarded redo branches and evicted edits release
their snapshots. Loading replacement text clears the edit history, secondary
cursors, and remembered columns, leaving one cursor at the start of the new buffer.
The active line gutter and row/column status values follow only the main cursor,
using the focus accent.
Every caret is a full-cell block over the character at its position, in the command
pane input's cursor colors, so SQL text keeps its columns and find highlights remain
readable around it.

Up/Down in the command pane browses session history for that tab. Moving beyond
the newest entry restores the draft and caret. When completion is open,
Up/Down selects suggestions instead.

Opening parentheses, brackets, braces, and single/double/backtick quotes insert
matching closers only before whitespace or at the end of the text. A character
other than whitespace immediately to the right suppresses the closer. Selected
text is always wrapped, even when another character follows it. Typing the
matching closer skips it; Backspace between an empty pair removes both. Paste inserts literal text.

Keyboard mode is session-wide and starts off until a different preference is
saved. It blocks editor mouse placement,
selection, scrolling, and separator dragging while retaining normal editing
and shortcuts. `KBD` in the position display indicates the mode. F8 or
`keyboard off` exits it. Results begin below the editor; drag their separator
when keyboard mode is off, or use results commands in either mode. Each tab
remembers independent horizontal and vertical sizes. Results orientation, both
split sizes, and keyboard mode are saved in `.sql_explorer/settings.json` beside
`.connections`. Commands and completed separator drags update the defaults for
new tabs and future launches; existing tabs retain their layouts. Restored sizes
are clamped to the terminal. Query results and their open/closed state remain
session-only.

All exit commands cancel running user queries and wait for their workers to stop.

F6/Shift+F6 and F8 are reserved for pane switching and keyboard mode.

The confirmation choice and primary run shortcut are saved with those local
preferences. A new local settings store imports the existing user preferences;
the user config directory continues to remember the selected `.connections`
path. SQL text is not persisted. The export commands first ask for one
filename with the required suffix, then reuse the project directory browser. An
existing destination requires replacement confirmation. If a result has more than
200 rows, confirm saving all rows before the Explorer reruns a capped query.

In every two-choice confirmation dialog, Left selects the affirmative action and
Right selects cancellation; Enter activates the focused choice. The existing Y,
N, Escape, and mouse controls remain available.

## Settings

Enter `settings` (or `:settings`) in the command pane to edit the run shortcut,
mutation confirmation, automatic autocomplete, keyboard mode, results position, and both result-pane
sizes. Choose results below or to the right of the editor; sizes are in terminal
rows and columns respectively. Leave a size blank for automatic sizing.

**Save** validates and saves the entire form before applying changes. Invalid
shortcuts or sizes and file-write failures leave the form open without applying
any changes. **Cancel** or Escape discards edits. **Reset defaults** resets the
form; Save applies those defaults. The selected connections file is preserved.
Tab/Shift+Tab move between controls; arrows navigate choices and Space toggles
checkboxes. Focus returns to the command pane when the menu closes.

Shortcut, confirmation, and keyboard changes apply across the current session.
Layout changes apply to the active tab and become defaults for new tabs and
future launches; other open tabs keep their layouts. The menu displays the
active tab's layout when opened. F5 remains available regardless of the selected
run shortcut.

The menu also shows the current connections file. **Save & change connections**
saves the form and opens the existing connections chooser, including its
unsaved-file prompts and query cancellation when switching sources. These
preferences use the existing connection-local settings store described above.

## Creating tables

`create_table` opens a form that calls
[`sql.create_table`](../sql/functions/create_table.md). The database is fixed to
the originating tab's connection key. Enter `table_name` and choose one source:
`table_schema` provides add/remove column-name and SQL-type rows; `from_sql`
provides a multiline query field and maps to the function's `sql` argument.
Source and advanced Boolean selectors keep their selected label and dropdown
arrow inside one three-row frame. Keyboard focus highlights that frame in amber;
the label stays readable when the form scrolls or the terminal is resized.
Type fields offer backend-specific suggestions using Up/Down and Enter,
while accepting custom type expressions.

The basic form always shows `insert_data`, `skip_if_exists`, and
`drop_if_exists`, initially False. Checkboxes show `[ ]` for False and `[x]` for
True, including disabled controls. Each schema row has a visible `x` control to
remove that column. Form buttons, including removal controls, use a dark surface
when neutral or disabled, a lighter panel on hover, and amber for keyboard focus
even under the pointer. `insert_data` is enabled only with source SQL.
`skip_if_exists` maps to `if_not_exists`; selecting skip clears drop and vice versa.
Advanced expands source database, partition/order, and backend-specific creation
settings. Retry controls are omitted; creation uses the function’s retry defaults. Blank advanced settings retain the function defaults;
structured mapping fields accept JSON objects.

Navigate the form with Up/Down and Enter; Tab and Shift+Tab do not move between
controls. Left/Right changes choices or moves the text caret. Enter accepts type
suggestions, opens/accepts choices, toggles checkboxes and Advanced, or activates
buttons. In multiline SQL, Up/Down moves through lines and leaves the field at
the first/last line; Enter inserts a newline. Escape first dismisses an open
choice/type menu, then cancels the form.

**Cancel** or Escape closes the form without executing SQL. **Create** validates
and queues the operation; the button is its execution confirmation. Creation
shares the user-operation queue and status/cancellation handling. Results and
errors belong to the originating tab, and reopening the form retains the last
submitted values for correction. Table and column caches refresh after creation.

## Query journal

Press `Ctrl+H` or run `journal` to browse the active connection's query history.
Terminal-forwarded Command and Fn-like modifiers share the same shortcut,
including closing the journal. The dialog starts with user actions, newest first;
select **All actions** to include background metadata and cancellation SQL.
Search matches SQL, source filenames and catalog/schema/table names as literal,
case-insensitive substrings. Select an entry to inspect it; **Next SQL** cycles
through user-visible SQL and actual database submissions. **Previous/Next**
replace the current page of up to 100 summaries; query details load only for the
selected action. **Refresh** reloads history. `Ctrl+F` focuses search; Escape closes.
A failed read shows its warning alone when no entries are available; “No matching
journal entries” appears only after a warning-free empty read. Record actions stay
disabled until an entry is available.

**Open in new tab** copies the user-visible query into a new unsaved tab on its
original connection. For an internal action it copies the selected submission.
Opening history does not execute SQL or change an existing tab or journal entry.
**Export SQL** saves only the user-visible query and is disabled for internal
actions. **Export JSON** saves the complete selected action, including actual
submissions and metadata. Both use the filename and destination-directory dialogs
and refuse to overwrite existing files.

Explorer stores history beside the selected `.connections` file:

```text
.sql_explorer/query_journal/<safe_alias>_<alias_hash>/journal.sqlite3
```

All journal data lives in SQLite; SQL/JSON files are created only on export.
Alias folders use safe characters and a stable hash suffix so distinct aliases
remain separate on case-insensitive filesystems.
History is kept until manually removed. The private local databases contain query
text and literals, but no result datasets, credentials, or full connection configuration.
Package updates reuse the same version-independent paths. Supported storage
upgrades migrate in place transactionally, preserving actions, submissions,
search, and exports; the SQLite storage version is independent of export version 1.
Successful actions include an opaque connection fingerprint and namespace defaults
for metadata refresh scheduling. Refresh work is scoped to already used objects.
Startup reads the top-level namespace listing and uses saved descendant metadata
when those scopes are requested. Opening old journal entries does not trigger
metadata discovery. SQLite
uses WAL mode and may create adjacent `-wal` and `-shm` files. Short transactions
and a bounded busy timeout allow independent Explorer workers to share an alias's
history. Database failures produce a deduplicated warning without blocking SQL or
replacing query errors. Unsupported or damaged databases are reported, not reset.

User-visible SQL preserves exactly the selected fragments joined by Explorer, or
the submitted full buffer, including comments. Generated row limits, tracking
comments, retries and helper statements are stored separately as submissions.
Form-based table creation records its options and actual SQL, without inventing
user-visible SQL. Exports that rerun SQL create another action with the original
query; exports using cached results create no entry. Declined confirmations and
queued work cancelled before starting create no entry.

SQLite stores actions, submissions and object references separately, with indexes
for history ordering, user/internal filtering, outcomes and object names. Text
search uses an FTS5 trigram index where available; short search strings and builds
without trigram support use substring matching with the same results. Older
file-based prototype journals are left untouched and are not automatically imported.

### Structured export version 1

- `schema_version`, `action_id`, `connection_alias`, `backend`, `origin` identify
  the record. Origins are `user`, `create_table`, `export`, `metadata`,
  `background` and `cancel`.
- `user_sql` and `source_file` preserve the user input and its source; absent
  values are `null`. `context` describes metadata scope or table-creation options.
- `started_at` and `finished_at` are UTC ISO timestamps; `elapsed_seconds` is
  measured with a monotonic clock. `outcome` is `running`, `completed`, `failed`
  or `cancelled`. `error` contains a type and message when an action fails.
- `statements` describes user SQL. Each item has `action`, `parsed` and `objects`.
  Object entries contain `kind`, `catalog`, `schema` and `name`. Explicit SQL
  qualification is preserved; unresolved qualifiers remain `null`. CTE names
  and table aliases are excluded from physical table references.
- `submissions` contains actual application-issued SQL in submission order,
  including helper queries and retries. Each item has `index`, `sql`, timing,
  outcome, error and statement metadata. Driver protocol traffic and implicit
  server operations are outside the journal; submission timing measures the
  driver call, while action timing includes result fetching and processing.

Metadata extraction is best effort and never determines whether SQL may run.
Unsupported SQL is retained with partial or unknown metadata. Background requests
record their requested catalog/schema separately from the system tables referenced
by their SQL. Cached metadata requires no SQL submission. A process that exits
unexpectedly may leave a `running` record without a finish time.

[All module docs](../README.md)
