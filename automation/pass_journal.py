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
                    retry_at REAL DEFAULT 0, in_flight INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0, recovery_reads INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(fallback, response_id)
                );
                PRAGMA user_version = 2;
            """)
        elif db.execute("PRAGMA user_version").fetchone()[0] != 2:
            # A legacy counter cannot prove its last read outcome was committed.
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
            # Stop before replaying even an earlier pass if any cooldown is unknown.
            if self.db.execute("SELECT 1 FROM passes WHERE in_flight").fetchone():
                raise ReviewFailure("UNRESOLVED_READ")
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

    def accepted(self, turn: int, route: int, response_id: str, completed: bool = False) -> None:
        with self.db:
            saved = self.db.execute(
                "UPDATE passes SET fallback=?, response_id=?, completed=? "
                "WHERE turn=? AND response_id IS NULL",
                (route, response_id, completed, turn),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("REVIEW_MISMATCH")

    def before_read(self, turn: int) -> None:
        """Charge the GET and commit its marker together, before any outbound read."""
        with self.db:
            saved = self.db.execute(
                """UPDATE passes SET in_flight=1, reads=reads+(1-completed),
                          recovery_reads=recovery_reads+completed
                   WHERE turn=? AND response_id IS NOT NULL AND in_flight=0 AND failures<3
                     AND ((completed=0 AND reads<60) OR (completed=1 AND recovery_reads<3))""",
                (turn,),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("POLL_LIMIT")

    def poll_state(self, turn: int) -> tuple[int, float]:
        failures, retry_at, in_flight = self.db.execute(
            "SELECT failures, retry_at, in_flight FROM passes WHERE turn=?", (turn,)
        ).fetchone()
        if in_flight:
            raise ReviewFailure("UNRESOLVED_READ")
        return failures, max(0.0, retry_at - time.time())

    def after_read(self, turn: int, failures: int, delay: float, completed: bool = False) -> None:
        """Commit the outcome before unlocking. Recovery can never reopen normal polling."""
        with self.db:
            saved = self.db.execute(
                """UPDATE passes SET failures=?, retry_at=?, completed=max(completed, ?), in_flight=0
                   WHERE turn=? AND in_flight=1""",
                (failures, time.time() + delay, completed, turn),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("UNRESOLVED_READ")
