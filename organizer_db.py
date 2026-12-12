"""SQLite database for move history, 1-click undo, duplicate detection, and AI semantic search."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional


def compute_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class OrganizerDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    original_path TEXT NOT NULL,
                    dest_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    bucket TEXT NOT NULL,
                    category TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    tags TEXT DEFAULT '',
                    sha256 TEXT DEFAULT '',
                    file_size INTEGER DEFAULT 0,
                    is_sensitive INTEGER DEFAULT 0,
                    is_duplicate INTEGER DEFAULT 0,
                    undone INTEGER DEFAULT 0
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_history_sha256 ON history(sha256)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_history_ts ON history(timestamp DESC)")

    def find_existing_by_hash(self, sha256: str, exclude_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
        if not sha256:
            return None
        exclude_resolved = None
        if exclude_path is not None:
            try:
                exclude_resolved = exclude_path.resolve()
            except OSError:
                exclude_resolved = exclude_path
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM history
                WHERE sha256 = ? AND undone = 0 AND is_duplicate = 0
                ORDER BY id DESC LIMIT 10
                """,
                (sha256,),
            ).fetchall()
        for row in rows:
            dest = Path(row["dest_path"])
            if not dest.exists():
                continue
            try:
                if exclude_resolved is not None and dest.resolve() == exclude_resolved:
                    continue
            except OSError:
                pass
            return dict(row)
        return None

    def record_move(
        self,
        *,
        original_path: Path,
        dest_path: Path,
        bucket: str,
        category: str,
        reason: str = "",
        tags: list[str] | str = "",
        sha256: str = "",
        file_size: int = 0,
        is_sensitive: bool = False,
        is_duplicate: bool = False,
    ) -> int:
        tags_str = ", ".join(tags) if isinstance(tags, list) else str(tags)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO history (
                    timestamp, original_path, dest_path, filename, bucket,
                    category, reason, tags, sha256, file_size, is_sensitive, is_duplicate, undone
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    time.time(),
                    str(original_path),
                    str(dest_path),
                    dest_path.name,
                    bucket,
                    category,
                    reason,
                    tags_str,
                    sha256,
                    int(file_size),
                    1 if is_sensitive else 0,
                    1 if is_duplicate else 0,
                ),
            )
            return int(cur.lastrowid)

    def mark_undone(self, record_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE history SET undone = 1 WHERE id = ?", (record_id,))

    def clear_history(self) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM history")
            return int(cur.rowcount)

    def get_last_undoable(self) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM history WHERE undone = 0 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def get_all_undoable(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM history WHERE undone = 0 ORDER BY id DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_record(self, record_id: int) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM history WHERE id = ?", (record_id,)).fetchone()
        return dict(row) if row else None

    def search(self, query: str = "", limit: int = 100) -> list[dict[str, Any]]:
        q = (query or "").strip()
        with self._lock, self._connect() as conn:
            if not q:
                rows = conn.execute(
                    "SELECT * FROM history WHERE undone = 0 ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                tokens = [t for t in q.split() if t]
                clauses = []
                params: list[Any] = []
                for tok in tokens:
                    like = f"%{tok}%"
                    clauses.append(
                        "(filename LIKE ? OR bucket LIKE ? OR category LIKE ? OR reason LIKE ? OR tags LIKE ? OR dest_path LIKE ?)"
                    )
                    params.extend([like, like, like, like, like, like])
                where_sql = " AND ".join(clauses)
                params.append(limit)
                rows = conn.execute(
                    f"SELECT * FROM history WHERE undone = 0 AND {where_sql} ORDER BY id DESC LIMIT ?",
                    params,
                ).fetchall()
        return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            total_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(file_size), 0) AS total_bytes FROM history WHERE undone = 0"
            ).fetchone()
            dup_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM history WHERE undone = 0 AND is_duplicate = 1"
            ).fetchone()
            sens_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM history WHERE undone = 0 AND is_sensitive = 1"
            ).fetchone()
            buckets = conn.execute(
                """
                SELECT bucket, COUNT(*) AS cnt, COALESCE(SUM(file_size), 0) AS bytes
                FROM history WHERE undone = 0
                GROUP BY bucket ORDER BY cnt DESC
                """
            ).fetchall()
        return {
            "total_files": int(total_row["cnt"]),
            "total_bytes": int(total_row["total_bytes"]),
            "duplicates": int(dup_row["cnt"]),
            "sensitive": int(sens_row["cnt"]),
            "buckets": [dict(b) for b in buckets],
        }
