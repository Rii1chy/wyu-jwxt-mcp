"""Lightweight local SQLite cache for academic system responses."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import ensure_private_dir, ensure_private_file


class LocalCache:
    """Stores JSON-serializable query results in a local SQLite database."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        ensure_private_dir(self.db_path.parent)
        self._init_db()
        ensure_private_file(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def get(self, key: str, max_age_seconds: int) -> tuple[Any | None, float | None, bool]:
        """Return (value, age_seconds, is_fresh)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value, updated_at FROM cache WHERE key = ?",
                (key,),
            ).fetchone()
        if not row:
            return None, None, False
        raw_value, updated_at = row
        age = max(0.0, time.time() - float(updated_at))
        try:
            parsed = json.loads(raw_value)
        except json.JSONDecodeError:
            return None, None, False
        return parsed, age, age <= max_age_seconds

    def set(self, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cache (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, payload, time.time()),
            )
            conn.commit()
        ensure_private_file(self.db_path)

    def clear(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM cache")
            conn.commit()
            return cur.rowcount
