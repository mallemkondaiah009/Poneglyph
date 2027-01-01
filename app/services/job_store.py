import json
import sqlite3
import threading
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional
from app.config import get_settings
from app.models.schemas import IngestJobResponse


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SQLiteJobStore:
    """Thread-safe SQLite persistence for background ingestion jobs."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ingestion_jobs (
                job_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                stage TEXT NOT NULL,
                progress INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_created_at ON ingestion_jobs (created_at DESC)"
        )
        self._conn.commit()

    def save_job(self, job: IngestJobResponse) -> None:
        payload = json.dumps(job.model_dump())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ingestion_jobs (
                    job_id, status, stage, progress, source, payload_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status = excluded.status,
                    stage = excluded.stage,
                    progress = excluded.progress,
                    source = excluded.source,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    job.job_id,
                    job.status,
                    job.stage,
                    int(job.progress or 0),
                    job.source,
                    payload,
                    job.created_at,
                    job.updated_at,
                ),
            )
            self._conn.commit()

    def get_job(self, job_id: str) -> Optional[IngestJobResponse]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT payload_json FROM ingestion_jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return IngestJobResponse.model_validate_json(row[0])

    def list_jobs(self, limit: int = 30) -> list[IngestJobResponse]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT payload_json FROM ingestion_jobs ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            )
            rows = cur.fetchall()
        return [IngestJobResponse.model_validate_json(r[0]) for r in rows]

    def mark_interrupted_jobs_failed(self) -> int:
        """Mark jobs left in-progress from a prior crash/restart as failed."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT payload_json FROM ingestion_jobs WHERE status IN ('queued', 'parsing', 'captioning', 'indexing')"
            )
            rows = cur.fetchall()
            if not rows:
                return 0
            now = _now_iso()
            count = 0
            for (payload_json,) in rows:
                job = IngestJobResponse.model_validate_json(payload_json)
                job.status = "failed"
                job.stage = "Interrupted by server restart"
                job.error = job.error or "Server restarted while this job was running."
                job.updated_at = now
                self._conn.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = ?, stage = ?, payload_json = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (job.status, job.stage, json.dumps(job.model_dump()), now, job.job_id),
                )
                count += 1
            self._conn.commit()
            return count

    def prune_old_jobs(self, keep: int = 100) -> int:
        """Delete oldest completed/failed jobs beyond `keep` rows to keep jobs.db compact."""
        with self._lock:
            cur = self._conn.execute(
                """
                DELETE FROM ingestion_jobs
                WHERE status IN ('completed', 'failed')
                  AND job_id NOT IN (
                      SELECT job_id FROM ingestion_jobs
                      ORDER BY created_at DESC
                      LIMIT ?
                  )
                """,
                (int(keep),),
            )
            deleted = cur.rowcount or 0
            if deleted:
                self._conn.commit()
            return deleted


@lru_cache
def get_job_store() -> SQLiteJobStore:
    settings = get_settings()
    return SQLiteJobStore(settings.jobs_db)
