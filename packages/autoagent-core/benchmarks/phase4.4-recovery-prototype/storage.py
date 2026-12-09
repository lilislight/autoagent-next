"""SQLite durability adapter for the Recovery experiment only."""

from __future__ import annotations

import sqlite3
from pathlib import Path


class Journal:
    def __init__(self, path: Path, *, batch: int = 1) -> None:
        self.path = path
        self.batch = batch
        self.pending = []
        self.confirmed = 0
        self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS commits (number INTEGER PRIMARY KEY, full INTEGER NOT NULL, body BLOB NOT NULL)"
        )

    def append(self, number: int, full: bool, body: bytes) -> None:
        self.pending.append((number, full, body))
        if len(self.pending) == self.batch:
            self.flush()

    def flush(self) -> None:
        if not self.pending:
            return
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.executemany(
                "INSERT INTO commits VALUES (?, ?, ?)", self.pending
            )
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise
        self.confirmed = self.pending[-1][0]
        self.pending.clear()

    def records(self, target: int) -> list[bytes]:
        [snapshot] = self.connection.execute(
            "SELECT max(number) FROM commits WHERE full=1 AND number <= ?", (target,)
        ).fetchone()
        if snapshot is None:
            raise ValueError("No reliable snapshot for target commit")
        return [
            body
            for (body,) in self.connection.execute(
                "SELECT body FROM commits WHERE number BETWEEN ? AND ? ORDER BY number",
                (snapshot, target),
            )
        ]

    @property
    def bytes_on_disk(self) -> int:
        return sum(
            path.stat().st_size for path in self.path.parent.glob(self.path.name + "*")
        )

    def close(self) -> None:
        self.connection.close()
