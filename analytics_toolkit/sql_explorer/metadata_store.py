"""Private, transactional names-only snapshots for SQL Explorer."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from time import time
from typing import TYPE_CHECKING, Dict, Tuple

if TYPE_CHECKING:
    from pathlib import Path

SnapshotKey = Tuple[str, str, str]
Snapshots = Dict[SnapshotKey, Tuple[str, ...]]
_PHYSICAL_TABLE_PARTS = 3


class MetadataStore:
    def __init__(self, directory: Path, identity: str) -> None:
        self.path = directory / "metadata.sqlite3"
        self.identity = identity

    def connect(self) -> sqlite3.Connection:
        """Open storage for a short transaction shared with the scan ledger."""
        return self._connect()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=1)
        try:
            self.path.chmod(0o600)
            connection.execute(
                "CREATE TABLE IF NOT EXISTS snapshots ("
                "identity TEXT, kind TEXT, catalog TEXT, schema_name TEXT, "
                "names TEXT NOT NULL, refreshed_at REAL NOT NULL, "
                "PRIMARY KEY (identity, kind, catalog, schema_name))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS column_snapshots (identity TEXT, table_key TEXT, "
                "names TEXT NOT NULL, PRIMARY KEY(identity, table_key))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS completion_usage (identity TEXT, object_key TEXT, "
                "accepted INTEGER NOT NULL, PRIMARY KEY(identity, object_key))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS column_refresh (identity TEXT, table_key TEXT, "
                "PRIMARY KEY(identity, table_key))"
            )
        except Exception:
            connection.close()
            raise
        return connection

    def column_names(self, table_key: str) -> tuple[str, ...] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT names FROM column_snapshots WHERE identity=? AND table_key=?",
                (self.identity, table_key),
            ).fetchone()
            if row is None:
                return None
            names = json.loads(row[0])
            if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                message = "Invalid cached column names."
                raise ValueError(message)
            return tuple(names)

    def save_columns(self, table_key: str, names: tuple[str, ...]) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT OR REPLACE INTO column_snapshots VALUES (?,?,?)",
                (self.identity, table_key, json.dumps(names)),
            )
            connection.execute(
                "DELETE FROM column_refresh WHERE identity=? AND table_key=?",
                (self.identity, table_key),
            )

    def mark_columns_stale(self, table_keys: tuple[str, ...]) -> None:
        with closing(self._connect()) as connection, connection:
            connection.executemany(
                "INSERT OR IGNORE INTO column_refresh VALUES (?,?)",
                [(self.identity, key) for key in table_keys],
            )

    def columns_stale(self, table_key: str) -> bool:
        with closing(self._connect()) as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM column_refresh WHERE identity=? AND table_key=?",
                    (self.identity, table_key),
                ).fetchone()
                is not None
            )

    def stale_column_keys(self) -> tuple[str, ...]:
        with closing(self._connect()) as connection:
            return tuple(
                row[0]
                for row in connection.execute(
                    "SELECT table_key FROM column_refresh WHERE identity=?", (self.identity,)
                )
            )

    def forget_columns(self, table_keys: tuple[str, ...]) -> None:
        with closing(self._connect()) as connection, connection:
            connection.executemany(
                "DELETE FROM column_snapshots WHERE identity=? AND table_key=?",
                [(self.identity, key) for key in table_keys],
            )
            connection.executemany(
                "DELETE FROM column_refresh WHERE identity=? AND table_key=?",
                [(self.identity, key) for key in table_keys],
            )

    def acceptance_counts(self, keys: tuple[str, ...] | None = None) -> dict[str, int]:
        if keys is not None:
            keys = tuple(dict.fromkeys(keys))
            if not keys:
                return {}
        with closing(self._connect()) as connection:
            query = "SELECT object_key,accepted FROM completion_usage WHERE identity=?"
            if keys is None:
                return dict(connection.execute(query, (self.identity,)))
            counts: dict[str, int] = {}
            # Supported SQLite builds allow at least 999 bound variables.
            for offset in range(0, len(keys), 900):
                batch = keys[offset : offset + 900]
                placeholders = ",".join("?" for _ in batch)
                counts.update(
                    connection.execute(
                        query + f" AND object_key IN ({placeholders})",
                        (self.identity, *batch),
                    )
                )
            return counts

    def accept_completion(self, object_key: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO completion_usage VALUES (?,?,1) ON CONFLICT(identity,object_key) "
                "DO UPDATE SET accepted=accepted+1",
                (self.identity, object_key),
            )

    def load(self) -> Snapshots:
        if not self.path.exists():
            return {}
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT kind, catalog, schema_name, names FROM snapshots WHERE identity = ?",
                (self.identity,),
            )
            snapshots = {}
            for kind, catalog, schema, payload in rows:
                names = json.loads(payload)
                if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                    message = "Invalid cached metadata names."
                    raise ValueError(message)
                snapshots[(kind, catalog, schema)] = tuple(names)
            return snapshots

    def save(self, snapshots: Snapshots) -> None:
        """Replace one connection's snapshots in a single transaction."""
        with closing(self._connect()) as connection, connection:
            connection.execute("DELETE FROM snapshots WHERE identity = ?", (self.identity,))
            connection.executemany(
                "INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (self.identity, *key, json.dumps(names), time())
                    for key, names in snapshots.items()
                ],
            )

    def update(self, key: SnapshotKey, names: tuple[str, ...]) -> None:
        """Commit one schema without rewriting every other schema's table names."""
        with closing(self._connect()) as connection, connection:
            self.write_snapshot(connection, key, names, time())

    def write_snapshot(
        self, connection: sqlite3.Connection, key: SnapshotKey, names: tuple[str, ...], now: float
    ) -> None:
        """Write names in the caller's ledger transaction."""
        connection.execute(
            "INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?, ?, ?)",
            (self.identity, *key, json.dumps(names), now),
        )
        kind, catalog, _schema = key
        self._prune_columns(connection, key, names)
        if kind == "table":
            return
        keys = connection.execute(
            "SELECT kind, catalog, schema_name FROM snapshots WHERE identity = ?",
            (self.identity,),
        ).fetchall()
        removed = [
            (self.identity, *candidate)
            for candidate in keys
            if (kind == "catalog" and candidate[0] != "catalog" and candidate[1] not in names)
            or (
                kind == "schema"
                and candidate[0] == "table"
                and candidate[1] == catalog
                and candidate[2] not in names
            )
        ]
        connection.executemany(
            "DELETE FROM snapshots WHERE identity = ? AND kind = ? "
            "AND catalog = ? AND schema_name = ?",
            removed,
        )

    def _prune_columns(
        self, connection: sqlite3.Connection, key: SnapshotKey, names: tuple[str, ...]
    ) -> None:
        kind, catalog, schema = key
        if kind == "table":
            # Suggestion listings may intentionally omit existing partition children.
            # Only an explicit object deletion proves their column snapshots invalid.
            return
        removed = []
        for (table_key,) in connection.execute(
            "SELECT table_key FROM column_snapshots WHERE identity=? UNION "
            "SELECT table_key FROM column_refresh WHERE identity=?",
            (self.identity, self.identity),
        ):
            parts = json.loads(table_key)
            if not isinstance(parts, list) or len(parts) != _PHYSICAL_TABLE_PARTS:
                continue
            table_catalog, table_schema, table_name = parts
            if (
                (kind == "catalog" and table_catalog not in names)
                or (kind == "schema" and table_catalog == catalog and table_schema not in names)
                or (
                    kind == "table"
                    and (table_catalog, table_schema) == (catalog, schema)
                    and table_name not in names
                )
            ):
                removed.append((self.identity, table_key))
        connection.executemany(
            "DELETE FROM column_snapshots WHERE identity=? AND table_key=?", removed
        )
        connection.executemany(
            "DELETE FROM column_refresh WHERE identity=? AND table_key=?", removed
        )
