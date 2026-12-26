"""Private single-review ledger. The supervisor owns generation IDs and retention."""

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .diagnostics import ReviewFailure


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@contextmanager
def pass_journal(path: Path, *, resume: bool) -> Iterator["PassJournal"]:
    """Allocate exactly once in a trusted private directory. Never recreate on resume."""
    if not resume:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True)
    try:
        db.execute("PRAGMA synchronous = FULL")
        if not resume:
            db.executescript("""
                CREATE TABLE review (id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT, expires REAL);
                CREATE TABLE passes (
                    turn INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, fallback INTEGER DEFAULT 0,
                    response_id TEXT, reads INTEGER DEFAULT 0, failures INTEGER DEFAULT 0,
                    retry_at REAL DEFAULT 0, UNIQUE(fallback, response_id)
                );
                PRAGMA user_version = 1;
            """)
        elif db.execute("PRAGMA user_version").fetchone()[0] != 1:
            # Legacy rows cannot attest the original project or pre-intent evidence.
            raise ReviewFailure("JOURNAL_VERSION")
        yield PassJournal(db, resume, path.absolute())
    finally:
        db.close()


class PassJournal:
    def __init__(self, db: sqlite3.Connection, resume: bool, path: Path):
        self.db = db
        self.resume = resume
        self.path = path

    @contextmanager
    def poll_owner(self) -> Iterator[None]:
        """Serialize pollers without keeping a SQLite transaction open over HTTP."""
        import fcntl  # Only the Unix supervisor uses the durable journal.

        with self.path.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReviewFailure("POLL_BUSY") from None
            # Closing the descriptor (including on process exit) releases the lock.
            yield

    def start(self, identity: object, timeout: int) -> float:
        binding = digest(identity)
        with self.db:
            if not self.resume:
                self.db.execute(
                    "INSERT INTO review VALUES (1, ?, ?)", (binding, time.time() + timeout)
                )
            row = self.db.execute("SELECT binding, expires FROM review WHERE id=1").fetchone()
            if not row or row[0] != binding:
                raise ReviewFailure("REVIEW_MISMATCH")
            remaining = row[1] - time.time()
            if not 0 < remaining <= timeout:
                raise ReviewFailure("REQUEST_TIMEOUT")
            return remaining

    def reserve(self, turn: int, evidence: object) -> tuple[int, str] | None:
        """A committed intent without an ID is never permission to submit again."""
        fingerprint = digest(evidence)
        with self.db:
            row = self.db.execute(
                "SELECT fingerprint, fallback, response_id FROM passes WHERE turn=?", (turn,)
            ).fetchone()
            if row:
                if row[0] != fingerprint or row[1] not in (0, 1):
                    raise ReviewFailure("REVIEW_MISMATCH")
                if not row[2]:
                    raise ReviewFailure("UNKNOWN_SPEND")
                return row[1], row[2]
            # A racing INSERT must fail before either caller can send a second POST.
            self.db.execute(
                "INSERT INTO passes(turn, fingerprint) VALUES (?, ?)", (turn, fingerprint)
            )
        return None

    def accepted(self, turn: int, route: int, response_id: str) -> None:
        with self.db:
            saved = self.db.execute(
                "UPDATE passes SET fallback=?, response_id=? WHERE turn=? AND response_id IS NULL",
                (route, response_id, turn),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("REVIEW_MISMATCH")

    def before_read(self, turn: int) -> None:
        with self.db:
            saved = self.db.execute(
                "UPDATE passes SET reads=reads+1 WHERE turn=? AND reads<60 AND failures<3",
                (turn,),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("POLL_LIMIT")

    def poll_state(self, turn: int) -> tuple[int, float]:
        row = self.db.execute(
            "SELECT failures, retry_at FROM passes WHERE turn=?", (turn,)
        ).fetchone()
        return row[0], max(0.0, row[1] - time.time())

    def after_read(self, turn: int, failures: int, delay: float) -> None:
        with self.db:
            self.db.execute(
                "UPDATE passes SET failures=?, retry_at=? WHERE turn=?",
                (failures, time.time() + delay, turn),
            )
