"""SQLite-backed asynchronous job store for long-running Flow generations."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any, Dict, Iterator, List, Optional
import uuid


TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _is_pid_alive(pid: Optional[int]) -> bool:
    """Return True if an OS process with ``pid`` currently exists and has not exited."""
    if not pid or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobStore:
    """Thread-safe SQLite repository tracking queued, running, and completed jobs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt TEXT NOT NULL DEFAULT '',
                    params_json TEXT NOT NULL DEFAULT '{}',
                    progress_stage TEXT NOT NULL DEFAULT '',
                    progress_percent INTEGER,
                    media_id TEXT,
                    source_media_id TEXT,
                    project_id TEXT,
                    remote_url TEXT,
                    local_path TEXT,
                    sha256 TEXT,
                    byte_size INTEGER,
                    error_code TEXT,
                    error_message TEXT,
                    owner_pid INTEGER,
                    uploaded_media_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_cache (
                    sha256 TEXT NOT NULL,
                    aspect_ratio TEXT NOT NULL,
                    flow_project_id TEXT NOT NULL,
                    media_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (sha256, aspect_ratio, flow_project_id)
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "owner_pid" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN owner_pid INTEGER")
            if "uploaded_media_json" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN uploaded_media_json TEXT")
            conn.commit()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        try:
            data["params"] = json.loads(data.pop("params_json") or "{}")
        except Exception:
            data["params"] = {}
        raw_uploaded = data.pop("uploaded_media_json", None)
        if raw_uploaded:
            try:
                data["uploaded_media"] = json.loads(raw_uploaded)
            except Exception:
                data["uploaded_media"] = []
        else:
            data["uploaded_media"] = []
        return data

    def create_job(
        self,
        *,
        kind: str,
        model: str,
        prompt: str = "",
        params: Optional[Dict[str, Any]] = None,
        source_media_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Insert a new queued job record and return its serialized dictionary."""
        now = _utc_now()
        job_id = str(uuid.uuid4())
        params_json = json.dumps(params or {}, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, kind, status, model, prompt, params_json,
                    progress_stage, source_media_id, project_id, owner_pid, created_at, updated_at
                ) VALUES (?, ?, 'queued', ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    kind,
                    model,
                    prompt,
                    params_json,
                    source_media_id,
                    project_id,
                    os.getpid(),
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_job(job_id)  # type: ignore[return-value]

    def update_job(self, job_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        """Update allowed columns on an existing job record."""
        allowed = {
            "status",
            "progress_stage",
            "progress_percent",
            "media_id",
            "source_media_id",
            "project_id",
            "remote_url",
            "local_path",
            "sha256",
            "byte_size",
            "error_code",
            "error_message",
            "uploaded_media_json",
            "completed_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if "uploaded_media" in fields:
            updates["uploaded_media_json"] = json.dumps(
                fields["uploaded_media"] or [], ensure_ascii=False
            )
        if not updates:
            return self.get_job(job_id)
        updates["updated_at"] = _utc_now()
        if updates.get("status") in TERMINAL_STATUSES and "completed_at" not in updates:
            updates["completed_at"] = updates["updated_at"]

        assignments = ", ".join(f"{col} = ?" for col in updates)
        values = list(updates.values()) + [job_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE jobs SET {assignments} WHERE job_id = ?", values)
            conn.commit()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single job by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_jobs(
        self,
        *,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        """List recent jobs ordered newest first."""
        clauses: List[str] = []
        args: List[Any] = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if kind:
            clauses.append("kind = ?")
            args.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit or 25), 200))
        args.append(safe_limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT ?", args
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def mark_interrupted_on_startup(self) -> int:
        """Mark leftover queued/running jobs whose owner PID is no longer alive as failed."""
        now = _utc_now()
        marked = 0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id, owner_pid FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
            dead_ids = [
                row["job_id"]
                for row in rows
                if not _is_pid_alive(row["owner_pid"])
            ]
            if dead_ids:
                placeholders = ",".join("?" for _ in dead_ids)
                cur = conn.execute(
                    f"""
                    UPDATE jobs
                    SET status = 'failed',
                        error_code = 'server_restarted',
                        error_message = 'MCP server restarted before job completed',
                        updated_at = ?,
                        completed_at = ?
                    WHERE job_id IN ({placeholders})
                    """,
                    [now, now, *dead_ids],
                )
                marked = int(cur.rowcount or 0)
            return marked

    def get_cached_media_id(
        self, sha256: str, aspect_ratio: str, flow_project_id: str
    ) -> Optional[str]:
        """Return a previously uploaded Flow media_id for ``(sha256, aspect_ratio, flow_project_id)``."""
        if not sha256 or not flow_project_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT media_id FROM media_cache
                WHERE sha256 = ? AND aspect_ratio = ? AND flow_project_id = ?
                """,
                (sha256, aspect_ratio, flow_project_id),
            ).fetchone()
        return str(row["media_id"]).strip() if row and row["media_id"] else None

    def save_cached_media_id(
        self, sha256: str, aspect_ratio: str, flow_project_id: str, media_id: str
    ) -> None:
        """Persist a Flow media_id for reuse across future image/video generations."""
        if not sha256 or not flow_project_id or not media_id:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO media_cache
                    (sha256, aspect_ratio, flow_project_id, media_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sha256, aspect_ratio, flow_project_id, media_id, _utc_now()),
            )
