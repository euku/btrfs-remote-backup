"""SQLite inventory and run history.

Keeping an inventory means retention and parent resolution operate on recorded
metadata (UUIDs, timestamps) rather than on re-parsed directory names, and it
gives the future daemon and GUI something to render without touching btrfs.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .core.snapshots import Snapshot, parse_timestamp

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    source    TEXT NOT NULL,
    name      TEXT NOT NULL,
    location  TEXT NOT NULL,
    path      TEXT NOT NULL,
    uuid      TEXT,
    created   TEXT NOT NULL,
    UNIQUE (source, name, location)
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    started     TEXT NOT NULL,
    finished    TEXT,
    status      TEXT NOT NULL,
    strategy    TEXT,
    parent_name TEXT,
    snapshot    TEXT,
    message     TEXT,
    bytes_sent  INTEGER
);

CREATE INDEX IF NOT EXISTS idx_runs_source_started ON runs (source, started DESC);
"""


@dataclass
class RunRecord:
    id: int
    source: str
    started: datetime
    finished: datetime | None
    status: str
    strategy: str | None
    parent_name: str | None
    snapshot: str | None
    message: str | None
    bytes_sent: int | None = None

    @property
    def duration(self) -> float | None:
        """Seconds the run took; None while it runs, and for an interrupted
        run, whose ``finished`` is when the service came back."""
        if self.finished is None or self.status == "interrupted":
            return None
        return max((self.finished - self.started).total_seconds(), 0.0)


class StateStore:
    """Small persistence layer; safe to use as a context manager."""

    def __init__(self, path: Path) -> None:
        self.path = path
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        with closing(self.conn.cursor()):
            self.conn.executescript(SCHEMA)
        self._add_missing_columns()
        self.conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self.conn.commit()

    def _add_missing_columns(self) -> None:
        """Add columns that a database created by an earlier build lacks.

        Only additive: the history is an index, so a column that is missing
        just shows as unknown for the runs recorded before it existed.
        """
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(runs)")}
        if "bytes_sent" not in columns:
            self.conn.execute("ALTER TABLE runs ADD COLUMN bytes_sent INTEGER")

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    # ---- snapshot inventory --------------------------------------------

    def record_snapshot(self, snapshot: Snapshot) -> None:
        self.conn.execute(
            """
            INSERT INTO snapshots (source, name, location, path, uuid, created)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (source, name, location)
            DO UPDATE SET path = excluded.path, uuid = excluded.uuid
            """,
            (
                snapshot.source,
                snapshot.name,
                snapshot.location,
                str(snapshot.path),
                snapshot.uuid,
                snapshot.created.isoformat(),
            ),
        )
        self.conn.commit()

    def forget_snapshot(self, source: str, name: str, location: str) -> None:
        self.conn.execute(
            "DELETE FROM snapshots WHERE source = ? AND name = ? AND location = ?",
            (source, name, location),
        )
        self.conn.commit()

    def sync_snapshots(
        self, source: str, location: str, snapshots: list[Snapshot]
    ) -> None:
        """Replace the recorded inventory for one source/location pair."""
        self.conn.execute(
            "DELETE FROM snapshots WHERE source = ? AND location = ?",
            (source, location),
        )
        self.conn.executemany(
            """
            INSERT INTO snapshots (source, name, location, path, uuid, created)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    s.source,
                    s.name,
                    location,
                    str(s.path),
                    s.uuid,
                    s.created.isoformat(),
                )
                for s in snapshots
            ],
        )
        self.conn.commit()

    def list_snapshots(self, source: str, location: str) -> list[Snapshot]:
        rows = self.conn.execute(
            """
            SELECT source, name, location, path, uuid, created FROM snapshots
            WHERE source = ? AND location = ? ORDER BY created DESC
            """,
            (source, location),
        ).fetchall()
        result: list[Snapshot] = []
        for row in rows:
            created = parse_timestamp(row["name"]) or datetime.fromisoformat(
                row["created"]
            )
            result.append(
                Snapshot(
                    source=row["source"],
                    name=row["name"],
                    created=created,
                    path=Path(row["path"]),
                    uuid=row["uuid"],
                    location=row["location"],
                )
            )
        return result

    # ---- run history ----------------------------------------------------

    def start_run(self, source: str, started: datetime) -> int:
        cursor = self.conn.execute(
            "INSERT INTO runs (source, started, status) VALUES (?, ?, 'running')",
            (source, started.isoformat()),
        )
        self.conn.commit()
        return int(cursor.lastrowid or 0)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        finished: datetime,
        strategy: str | None = None,
        parent_name: str | None = None,
        snapshot: str | None = None,
        message: str | None = None,
        bytes_sent: int | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE runs SET finished = ?, status = ?, strategy = ?,
                            parent_name = ?, snapshot = ?, message = ?,
                            bytes_sent = ?
            WHERE id = ?
            """,
            (
                finished.isoformat(),
                status,
                strategy,
                parent_name,
                snapshot,
                message,
                bytes_sent,
                run_id,
            ),
        )
        self.conn.commit()

    def interrupt_stale_runs(self, finished: datetime) -> int:
        """Close runs left as ``running`` by a process that died mid-run.

        Only call this while holding the run lock: then no run can actually
        be in progress.  Returns the number of runs marked ``interrupted``.
        """
        cursor = self.conn.execute(
            """
            UPDATE runs SET finished = ?, status = 'interrupted',
                            message = 'the backup service stopped during this run'
            WHERE status = 'running'
            """,
            (finished.isoformat(),),
        )
        self.conn.commit()
        return cursor.rowcount

    def recent_runs(self, limit: int = 20, source: str | None = None) -> list[RunRecord]:
        if source:
            rows = self.conn.execute(
                "SELECT * FROM runs WHERE source = ? ORDER BY started DESC LIMIT ?",
                (source, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM runs ORDER BY started DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            RunRecord(
                id=row["id"],
                source=row["source"],
                started=datetime.fromisoformat(row["started"]),
                finished=datetime.fromisoformat(row["finished"])
                if row["finished"]
                else None,
                status=row["status"],
                strategy=row["strategy"],
                parent_name=row["parent_name"],
                snapshot=row["snapshot"],
                message=row["message"],
                bytes_sent=row["bytes_sent"],
            )
            for row in rows
        ]

    def last_successful_run(self, source: str | None = None) -> RunRecord | None:
        for run in self.recent_runs(limit=50, source=source):
            if run.status == "success":
                return run
        return None
