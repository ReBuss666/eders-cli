"""Local SQLite state storage for deduplication and assignment tracking."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from .config import get_db_path


class StateDB:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_db_path()
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS synced_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                course_id INTEGER NOT NULL,
                cmid INTEGER NOT NULL,
                item_type TEXT NOT NULL,
                remote_url TEXT NOT NULL,
                local_path TEXT NOT NULL,
                file_size INTEGER DEFAULT 0,
                content_hash TEXT DEFAULT '',
                updated_at INTEGER NOT NULL,
                UNIQUE(course_id, cmid, remote_url)
            );

            CREATE TABLE IF NOT EXISTS assignments (
                cmid INTEGER PRIMARY KEY,
                course_id INTEGER NOT NULL,
                course_alias TEXT NOT NULL,
                name TEXT NOT NULL,
                section TEXT DEFAULT '',
                url TEXT NOT NULL,
                due_raw TEXT DEFAULT '',
                due_ts INTEGER,
                submission_status TEXT DEFAULT '',
                grading_status TEXT DEFAULT '',
                grade TEXT DEFAULT '',
                time_remaining TEXT DEFAULT '',
                intro_hash TEXT DEFAULT '',
                local_dir TEXT DEFAULT '',
                updated_at INTEGER NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_synced_file(self, course_id: int, cmid: int, remote_url: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT * FROM synced_files
            WHERE course_id = ? AND cmid = ? AND remote_url = ?
            """,
            (course_id, cmid, remote_url),
        ).fetchone()
        return dict(row) if row else None

    def upsert_synced_file(
        self,
        course_id: int,
        cmid: int,
        item_type: str,
        remote_url: str,
        local_path: str,
        file_size: int = 0,
        content_hash: str = "",
    ) -> None:
        now = int(time.time())
        self.conn.execute(
            """
            INSERT INTO synced_files (
                course_id, cmid, item_type, remote_url, local_path,
                file_size, content_hash, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(course_id, cmid, remote_url) DO UPDATE SET
                local_path = excluded.local_path,
                file_size = excluded.file_size,
                content_hash = excluded.content_hash,
                updated_at = excluded.updated_at
            """,
            (course_id, cmid, item_type, remote_url, local_path, file_size, content_hash, now),
        )
        self.conn.commit()

    def get_assignment(self, cmid: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM assignments WHERE cmid = ?", (cmid,)).fetchone()
        return dict(row) if row else None

    def upsert_assignment(self, record: dict[str, Any]) -> None:
        now = int(time.time())
        self.conn.execute(
            """
            INSERT INTO assignments (
                cmid, course_id, course_alias, name, section, url,
                due_raw, due_ts, submission_status, grading_status,
                grade, time_remaining, intro_hash, local_dir, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cmid) DO UPDATE SET
                course_id = excluded.course_id,
                course_alias = excluded.course_alias,
                name = excluded.name,
                section = excluded.section,
                url = excluded.url,
                due_raw = excluded.due_raw,
                due_ts = excluded.due_ts,
                submission_status = excluded.submission_status,
                grading_status = excluded.grading_status,
                grade = excluded.grade,
                time_remaining = excluded.time_remaining,
                intro_hash = excluded.intro_hash,
                local_dir = excluded.local_dir,
                updated_at = excluded.updated_at
            """,
            (
                record["cmid"],
                record["course_id"],
                record["course_alias"],
                record["name"],
                record.get("section", ""),
                record["url"],
                record.get("due_raw", ""),
                record.get("due_ts"),
                record.get("submission_status", ""),
                record.get("grading_status", ""),
                record.get("grade", ""),
                record.get("time_remaining", ""),
                record.get("intro_hash", ""),
                record.get("local_dir", ""),
                now,
            ),
        )
        self.conn.commit()

    def list_assignments(self, course_id: int | None = None) -> list[dict[str, Any]]:
        if course_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM assignments WHERE course_id = ? ORDER BY COALESCE(due_ts, 9999999999), cmid",
                (course_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM assignments ORDER BY COALESCE(due_ts, 9999999999), course_alias, cmid"
            ).fetchall()
        return [dict(r) for r in rows]
