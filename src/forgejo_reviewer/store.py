"""SQLite persistence: review progress per PR, the bot's comments, handled replies, job log."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY,
    received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS prs (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    last_reviewed_sha TEXT NOT NULL,
    oversize INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS review_requests (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    requested_at REAL NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS comments (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    comment_id INTEGER NOT NULL,
    review_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    line INTEGER NOT NULL,
    side TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_sha TEXT NOT NULL,
    PRIMARY KEY (repo, comment_id)
);
CREATE TABLE IF NOT EXISTS handled (
    repo TEXT NOT NULL,
    comment_id INTEGER NOT NULL,
    PRIMARY KEY (repo, comment_id)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    kind TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    status TEXT NOT NULL DEFAULT 'running',
    cost_usd REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    turns INTEGER,
    error TEXT
);
"""

# Comment statuses
OPEN = "open"
ADDRESSED = "addressed"
OBSOLETE = "obsolete"
RESOLVED = "resolved"  # resolved by a person in the Forgejo UI
GONE = "gone"  # deleted on the server


@dataclass(frozen=True)
class BotComment:
    comment_id: int
    review_id: int
    path: str
    line: int
    side: str
    body: str
    status: str
    created_sha: str


class Store:
    def __init__(self, path: Path | str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    # -- webhook deliveries -------------------------------------------------
    def first_delivery(self, delivery_id: str) -> bool:
        """Record a delivery id. False when it was already seen (a redelivery)."""
        cur = self._db.execute(
            "INSERT OR IGNORE INTO deliveries (id, received_at) VALUES (?, ?)",
            (delivery_id, time.time()),
        )
        self._db.execute("DELETE FROM deliveries WHERE received_at < ?", (time.time() - 7 * 86400,))
        return cur.rowcount == 1

    # -- PR progress --------------------------------------------------------
    def last_reviewed_sha(self, repo: str, number: int) -> str | None:
        row = self._db.execute(
            "SELECT last_reviewed_sha FROM prs WHERE repo = ? AND number = ?", (repo, number)
        ).fetchone()
        return row[0] if row else None

    def was_oversize(self, repo: str, number: int) -> bool:
        """Whether the last look at this pull request skipped it for being too large."""
        row = self._db.execute(
            "SELECT oversize FROM prs WHERE repo = ? AND number = ?", (repo, number)
        ).fetchone()
        return bool(row and row[0])

    def set_last_reviewed_sha(
        self, repo: str, number: int, sha: str, *, oversize: bool = False
    ) -> None:
        self._db.execute(
            "INSERT INTO prs (repo, number, last_reviewed_sha, oversize, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (repo, number) DO UPDATE SET "
            "last_reviewed_sha = excluded.last_reviewed_sha, "
            "oversize = excluded.oversize, updated_at = excluded.updated_at",
            (repo, number, sha, int(oversize), time.time()),
        )

    # -- review requests ----------------------------------------------------
    # Forgejo drops the bot's review request once it posts a review, so whether a pull request
    # opted in is remembered here.
    def set_requested(self, repo: str, number: int) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO review_requests (repo, number, requested_at) VALUES (?, ?, ?)",
            (repo, number, time.time()),
        )

    def clear_requested(self, repo: str, number: int) -> None:
        self._db.execute(
            "DELETE FROM review_requests WHERE repo = ? AND number = ?", (repo, number)
        )

    def is_requested(self, repo: str, number: int) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM review_requests WHERE repo = ? AND number = ?", (repo, number)
        ).fetchone()
        return row is not None

    # -- the bot's own inline comments --------------------------------------
    def add_comment(self, repo: str, number: int, comment: BotComment) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO comments "
            "(repo, number, comment_id, review_id, path, line, side, body, status, created_sha) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                repo,
                number,
                comment.comment_id,
                comment.review_id,
                comment.path,
                comment.line,
                comment.side,
                comment.body,
                comment.status,
                comment.created_sha,
            ),
        )

    def comments(self, repo: str, number: int, status: str | None = None) -> list[BotComment]:
        sql = (
            "SELECT comment_id, review_id, path, line, side, body, status, created_sha "
            "FROM comments WHERE repo = ? AND number = ?"
        )
        args: list[object] = [repo, number]
        if status is not None:
            sql += " AND status = ?"
            args.append(status)
        rows = self._db.execute(sql + " ORDER BY comment_id", args).fetchall()
        return [BotComment(**dict(row)) for row in rows]

    def set_comment_status(self, repo: str, comment_id: int, status: str) -> None:
        self._db.execute(
            "UPDATE comments SET status = ? WHERE repo = ? AND comment_id = ?",
            (status, repo, comment_id),
        )

    # -- replies already dealt with -----------------------------------------
    def is_handled(self, repo: str, comment_id: int) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM handled WHERE repo = ? AND comment_id = ?", (repo, comment_id)
        ).fetchone()
        return row is not None

    def mark_handled(self, repo: str, comment_id: int) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO handled (repo, comment_id) VALUES (?, ?)", (repo, comment_id)
        )

    # -- job log ------------------------------------------------------------
    def start_job(self, repo: str, number: int, kind: str) -> int:
        cur = self._db.execute(
            "INSERT INTO jobs (repo, number, kind, started_at) VALUES (?, ?, ?, ?)",
            (repo, number, kind, time.time()),
        )
        return int(cur.lastrowid or 0)

    def finish_job(
        self,
        job_id: int,
        status: str,
        *,
        cost_usd: float | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        turns: int | None = None,
        error: str | None = None,
    ) -> None:
        self._db.execute(
            "UPDATE jobs SET finished_at = ?, status = ?, cost_usd = ?, input_tokens = ?, "
            "output_tokens = ?, turns = ?, error = ? WHERE id = ?",
            (time.time(), status, cost_usd, input_tokens, output_tokens, turns, error, job_id),
        )

    def jobs_last_day(self, repo: str, number: int) -> int:
        """Agent runs for this pull request in the last 24 hours, including failed ones."""
        row = self._db.execute(
            "SELECT COUNT(*) FROM jobs WHERE repo = ? AND number = ? AND started_at > ?",
            (repo, number, time.time() - 86400),
        ).fetchone()
        return int(row[0])
