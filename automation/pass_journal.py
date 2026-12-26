"""Private single-review ledger. The supervisor owns generation IDs and retention."""

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .diagnostics import ReviewFailure

# A stored diagnostic may leave the journal. Never forward arbitrary saved text.
READ_ERRORS = frozenset(
    {
        "AUTHENTICATION_FAILED",
        "CONFIGURATION_ERROR",
        "CONTEXT_LIMIT",
        "INVALID_JSON",
        "INVALID_RESPONSE_ID",
        "INVALID_RETRY_AFTER",
        "INVALID_REVIEW_SCHEMA",
        "MISSING_RESPONSE",
        "MODEL_REFUSAL",
        "OUTPUT_TOKEN_LIMIT",
        "PROVIDER_TIMEOUT",
        "PROVIDER_UNAVAILABLE",
        "RATE_LIMITED",
        "REQUEST_TIMEOUT",
        "RESPONSE_MISMATCH",
        "UNKNOWN_ERROR",
    }
)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@contextmanager
def pass_journal(path: Path, *, resume: bool) -> Iterator["PassJournal"]:
    """Allocate exactly once in a trusted private directory. Never recreate on resume."""
    import fcntl  # Only the Unix supervisor uses the durable journal.

    flags = os.O_RDWR if resume else os.O_RDWR | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        raise sqlite3.OperationalError("unable to open database file") from None
    with os.fdopen(fd, "r+b") as owner:
        # Lock before inspecting SQLite, including markers left by a live GET.
        # Keep the same descriptor through startup, every pass and database close.
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReviewFailure("POLL_BUSY") from None
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True)) as db:
            _initialize(db, resume)
            yield PassJournal(db, resume)


def _initialize(db: sqlite3.Connection, resume: bool) -> None:
    db.execute("PRAGMA synchronous = FULL")
    if not resume:
        db.executescript("""
            CREATE TABLE review (id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT, expires REAL);
            CREATE TABLE passes (
                turn INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, fallback INTEGER DEFAULT 0,
                response_id TEXT, reads INTEGER DEFAULT 0, failures INTEGER DEFAULT 0,
                retry_at REAL DEFAULT 0, in_flight INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0, recovery_reads INTEGER NOT NULL DEFAULT 0,
                read_error TEXT, UNIQUE(fallback, response_id)
            );
            PRAGMA user_version = 3;
        """)
    else:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 2:
            # Preserve the original expiry, charges, saved IDs and interrupted reads.
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("ALTER TABLE passes ADD COLUMN read_error TEXT")
                db.execute("PRAGMA user_version = 3")
        elif version != 3:
            raise ReviewFailure("JOURNAL_VERSION")


class PassJournal:
    def __init__(self, db: sqlite3.Connection, resume: bool):
        self.db = db
        self.resume = resume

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
            # Do not use recovery reads on earlier passes when a later result is gone.
            terminal = self.db.execute(
                "SELECT read_error FROM passes WHERE read_error != 'AUTHENTICATION_FAILED' "
                "ORDER BY turn LIMIT 1"
            ).fetchone()
            if terminal:
                raise ReviewFailure(terminal[0] if terminal[0] in READ_ERRORS else "JOURNAL_ERROR")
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
                     AND (read_error IS NULL OR read_error='AUTHENTICATION_FAILED')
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

    def after_read(
        self,
        turn: int,
        failures: int,
        delay: float,
        completed: bool = False,
        *,
        error: str | None = None,
    ) -> None:
        """Commit the outcome before unlocking. Recovery can never reopen normal polling."""
        if error is not None and error not in READ_ERRORS:
            raise ReviewFailure("JOURNAL_ERROR")
        with self.db:
            saved = self.db.execute(
                """UPDATE passes SET failures=?, retry_at=?, completed=max(completed, ?), read_error=?, in_flight=0
                   WHERE turn=? AND in_flight=1""",
                (failures, time.time() + delay, completed, error, turn),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("UNRESOLVED_READ")
