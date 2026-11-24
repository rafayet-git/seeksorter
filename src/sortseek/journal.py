"""SQLite journal of every file move, so a run can be undone."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id         INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    source     TEXT NOT NULL,
    undone_at  TEXT
);
CREATE TABLE IF NOT EXISTS moves (
    id       INTEGER PRIMARY KEY,
    run_id   INTEGER NOT NULL REFERENCES runs(id),
    src      TEXT NOT NULL,
    dst      TEXT NOT NULL,
    dst_root TEXT NOT NULL,  -- library, review or junk folder the file went into
    kind     TEXT NOT NULL,  -- library / review / junk
    note     TEXT NOT NULL DEFAULT '',
    status   TEXT NOT NULL   -- pending / done / undone
);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Journal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def start_run(self, source: Path) -> int:
        cur = self.db.execute("INSERT INTO runs (started_at, source) VALUES (?, ?)", (_now(), str(source)))
        self.db.commit()
        return cur.lastrowid

    def add_pending(self, run_id: int, rows: list[tuple[Path, Path, Path, str, str]]) -> list[int]:
        """rows: (src, dst, dst_root, kind, note). Written *before* the files are moved."""
        ids = []
        for src, dst, root, kind, note in rows:
            cur = self.db.execute(
                "INSERT INTO moves (run_id, src, dst, dst_root, kind, note, status) VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                (run_id, str(src), str(dst), str(root), kind, note),
            )
            ids.append(cur.lastrowid)
        self.db.commit()
        return ids

    def set_status(self, move_id: int, status: str) -> None:
        self.db.execute("UPDATE moves SET status = ? WHERE id = ?", (status, move_id))

    def commit(self) -> None:
        self.db.commit()

    def runs(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT r.*, (SELECT COUNT(*) FROM moves m WHERE m.run_id = r.id AND m.status != 'undone') AS files "
            "FROM runs r ORDER BY r.id"
        ).fetchall()

    def latest_run_id(self) -> int | None:
        row = self.db.execute("SELECT MAX(id) FROM runs WHERE undone_at IS NULL").fetchone()
        return row[0]

    def moves(self, run_id: int) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM moves WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()

    def mark_undone(self, run_id: int) -> None:
        self.db.execute("UPDATE runs SET undone_at = ? WHERE id = ?", (_now(), run_id))
        self.db.commit()

    def close(self) -> None:
        self.db.close()
