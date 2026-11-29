"""SQLite 처리 이력, 중복 판정, 해시 캐시."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id             TEXT PRIMARY KEY,   -- 원본 SHA-256
    source_path    TEXT,
    source_name    TEXT,
    recorded_at    TEXT,
    duration_sec   INTEGER,
    engine         TEXT,
    model          TEXT,
    chunks         INTEGER,
    cost_usd       REAL,
    status         TEXT,               -- done | failed | skipped
    error          TEXT,
    transcript_path TEXT,
    drive_path     TEXT,
    updated_at     TEXT
);
-- 해시 캐시. 15분마다 전체 스캔할 때 대용량 파일을 매번 다시 해시하지 않기 위함.
CREATE TABLE IF NOT EXISTS file_index (
    path     TEXT PRIMARY KEY,
    size     INTEGER,
    mtime_ns INTEGER,
    sha256   TEXT
);
"""

RUN_COLUMNS = (
    "source_path", "source_name", "recorded_at", "duration_sec", "engine", "model",
    "chunks", "cost_usd", "status", "error", "transcript_path", "drive_path",
)


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


class State:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- runs ----
    def get(self, sha: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (sha,)).fetchone()

    def done_for_path(self, source_path: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM runs WHERE source_path = ? AND status = 'done' ORDER BY updated_at DESC LIMIT 1",
            (source_path,),
        ).fetchone()

    def status_of(self, sha: str) -> str | None:
        row = self.get(sha)
        return row["status"] if row else None

    def record(self, sha: str, **fields) -> None:
        """부분 갱신 가능한 upsert. 넘긴 필드만 덮어쓴다."""
        fields = {k: v for k, v in fields.items() if k in RUN_COLUMNS}
        for k, v in list(fields.items()):
            if isinstance(v, Path):
                fields[k] = str(v)
        fields["updated_at"] = now_iso()
        cols = ["id", *fields.keys()]
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{k} = excluded.{k}" for k in fields)
        self.conn.execute(
            f"INSERT INTO runs ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}",
            (sha, *fields.values()),
        )
        self.conn.commit()

    def recent(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM runs ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()

    def month_cost(self, when: datetime | None = None) -> float:
        prefix = (when or datetime.now()).strftime("%Y-%m")
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE updated_at LIKE ? AND cost_usd IS NOT NULL",
            (prefix + "%",),
        ).fetchone()
        return float(row[0])

    def total_cost(self) -> float:
        row = self.conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM runs").fetchone()
        return float(row[0])

    def counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) FROM runs GROUP BY status").fetchall()
        return {r[0]: r[1] for r in rows}

    # ---- hash cache ----
    def cached_hash(self, path: Path, size: int, mtime_ns: int) -> str | None:
        row = self.conn.execute(
            "SELECT sha256 FROM file_index WHERE path = ? AND size = ? AND mtime_ns = ?",
            (str(path), size, mtime_ns),
        ).fetchone()
        return row[0] if row else None

    def store_hash(self, path: Path, size: int, mtime_ns: int, sha: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO file_index (path, size, mtime_ns, sha256) VALUES (?, ?, ?, ?)",
            (str(path), size, mtime_ns, sha),
        )
        self.conn.commit()
