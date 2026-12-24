"""The SQLite outbox: every received frame waits here until the server has confirmed it.

Durability: WAL with synchronous=FULL means a committed frame survives a power cut. Frames are
committed in groups every 200 ms, so a power cut can lose at most the last 200 ms.
"""

import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS frames(
  seq    INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_us  INTEGER NOT NULL,      -- UTC microseconds at reception
  can_id INTEGER NOT NULL,
  data   BLOB NOT NULL
);
"""

RawFrame = tuple[int, int, bytes]  # ts_us, can_id, data
StoredFrame = tuple[int, int, int, bytes]  # seq, ts_us, can_id, data


@dataclass(frozen=True)
class OutboxStats:
    frames: int
    bytes: int
    oldest_ts_us: int | None
    last_seq: int
    dropped: int


class Outbox:
    """One instance is shared by the writer and the uploader thread; a lock keeps them apart."""

    def __init__(self, path: Path, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            for statement in SCHEMA.split(";\n"):
                if statement.strip():
                    self._db.execute(statement)
            self._db.execute("INSERT OR IGNORE INTO meta VALUES('stream_id', ?)", (str(uuid4()),))
            self._db.execute("INSERT OR IGNORE INTO meta VALUES('dropped', '0')")
            self._db.execute("COMMIT")
            self.stream_id = UUID(self._meta("stream_id"))

    def _meta(self, key: str) -> str:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0])

    def _used_bytes(self) -> int:
        """Bytes in use. Deleted pages stay in the file but are free for new frames."""
        pages = self._db.execute("PRAGMA page_count").fetchone()[0]
        free = self._db.execute("PRAGMA freelist_count").fetchone()[0]
        size = self._db.execute("PRAGMA page_size").fetchone()[0]
        return int((pages - free) * size)

    def _count(self) -> int:
        """Numbers are continuous and only the oldest rows are deleted, so this equals count(*).
        A real count would scan millions of rows after a long outage."""
        low, high = self._db.execute(
            "SELECT (SELECT min(seq) FROM frames), (SELECT max(seq) FROM frames)"
        ).fetchone()
        return 0 if low is None else high - low + 1

    def append(self, frames: Sequence[RawFrame]) -> int:
        """Commits a group of frames. Returns how many old frames were dropped to make room."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.executemany(
                    "INSERT INTO frames(ts_us, can_id, data) VALUES(?, ?, ?)", frames
                )
                dropped = self._make_room()
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return dropped

    def _make_room(self) -> int:
        """Deletes the oldest frames while over the limit, in the same transaction as the count."""
        dropped = 0
        while self._used_bytes() > self._max_bytes:
            total = self._count()
            if total <= 1:
                break
            chunk = max(1, total // 50)
            cursor = self._db.execute(
                "DELETE FROM frames WHERE seq IN (SELECT seq FROM frames ORDER BY seq LIMIT ?)",
                (chunk,),
            )
            dropped += cursor.rowcount
        if dropped:
            self._db.execute(
                "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT) "
                "WHERE key = 'dropped'",
                (dropped,),
            )
        return dropped

    def next_batch(self, limit: int) -> tuple[list[StoredFrame], int]:
        """The oldest frames, and the number of frames dropped before them."""
        with self._lock:
            self._db.execute("BEGIN")
            rows = self._db.execute(
                "SELECT seq, ts_us, can_id, data FROM frames ORDER BY seq LIMIT ?", (limit,)
            ).fetchall()
            dropped = int(self._meta("dropped"))
            self._db.execute("COMMIT")
            return rows, dropped

    def delete_through(self, seq: int) -> int:
        with self._lock:
            return self._db.execute("DELETE FROM frames WHERE seq <= ?", (seq,)).rowcount

    def count_up_to(self, limit: int) -> int:
        """Number of waiting frames, but stops counting at ``limit``."""
        with self._lock:
            row = self._db.execute(
                "SELECT count(*) FROM (SELECT 1 FROM frames LIMIT ?)", (limit,)
            ).fetchone()
            return int(row[0])

    def stats(self) -> OutboxStats:
        with self._lock:
            count = self._count()
            oldest_seq = self._db.execute("SELECT min(seq) FROM frames").fetchone()[0]
            oldest = self._db.execute(
                "SELECT ts_us FROM frames WHERE seq = ?", (oldest_seq,)
            ).fetchone()
            last = self._db.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'frames'"
            ).fetchone()
            return OutboxStats(
                frames=count,
                bytes=self._used_bytes(),
                oldest_ts_us=oldest[0] if oldest else None,
                last_seq=last[0] if last else 0,
                dropped=int(self._meta("dropped")),
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()
