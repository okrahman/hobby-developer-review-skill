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
        "OVERSIZED_REVIEW",
        "PROVIDER_TIMEOUT",
        "PROVIDER_UNAVAILABLE",
        "RATE_LIMITED",
        "REQUEST_TIMEOUT",
        "RESPONSE_MISMATCH",
        "REVIEW_MISMATCH",
        "UNKNOWN_ERROR",
    }
)

# A windowed intent that provably has no POST outstanding. Stored in read_error,
# where older code still sees a missing ID and stops with UNKNOWN_SPEND.
NOT_SUBMITTED = "NOT_SUBMITTED"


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
                read_error TEXT, answer_digest TEXT, UNIQUE(fallback, response_id)
            );
            CREATE TABLE cooldowns (route INTEGER PRIMARY KEY, until REAL NOT NULL);
            PRAGMA user_version = 5;
        """)
        return
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version in (2, 3, 4):
        with db:
            db.execute("BEGIN IMMEDIATE")
            if version == 2:
                db.execute("ALTER TABLE passes ADD COLUMN read_error TEXT")
            if version < 4:
                db.execute(
                    "CREATE TABLE cooldowns (route INTEGER PRIMARY KEY, until REAL NOT NULL)"
                )
                # Old journals combined backoff and Retry-After. Conservatively honor
                # outstanding error waits without spreading ordinary pending polls.
                db.execute(
                    """INSERT INTO cooldowns
                              SELECT fallback, max(retry_at) FROM passes
                              WHERE failures>0 AND retry_at>? GROUP BY fallback""",
                    (time.time(),),
                )
            # Never infer a previously validated answer from a new GET.
            db.execute("ALTER TABLE passes ADD COLUMN answer_digest TEXT")
            db.execute("PRAGMA user_version = 5")
    elif version != 5:
        raise ReviewFailure("JOURNAL_VERSION")


# Use the same eligibility test at startup and when charging each read.
# A windowed restart reconstructs earlier answers before polling a later
# pass. Allow one such reconstruction per charged later poll, never per
# restart. The final pass and ordinary reviews retain the three-read cap.
READ_BUDGET = """failures<3 AND
    ((completed=0 AND reads<60) OR (completed=1 AND recovery_reads<3 +
        CASE WHEN ? THEN (SELECT coalesce(sum(later.reads), 0) FROM passes AS later
                           WHERE later.turn>passes.turn) ELSE 0 END))"""


class PassJournal:
    def __init__(self, db: sqlite3.Connection, resume: bool):
        self.db = db
        self.resume = resume
        self.shared_project = False
        self.binding: str | None = None
        self.window_seconds = 0
        self.turns = 1
        self.probe: tuple[int, int, str] | None = None

    def start(
        self,
        identity: object,
        timeout: int,
        *,
        window_seconds: int = 0,
        turns: int = 1,
        shared_project: bool = False,
        shared_endpoint: bool = False,
    ) -> float:
        # Enabled routes and turn count are bound in identity. Only one
        # route can accept each pass. Keep one scheduling margin per pass.
        if window_seconds not in (0, 7200, 28800) or turns not in (1, 3):
            raise ReviewFailure("CONFIGURATION_ERROR")
        self.window_seconds = window_seconds
        self.turns = turns
        lifetime = turns * (window_seconds + max(600, timeout)) if self.window_seconds else timeout
        self.shared_project = shared_project
        binding = digest(identity)
        with self.db:
            if not self.resume:
                self.db.execute(
                    "INSERT INTO review VALUES (1, ?, ?)", (binding, time.time() + lifetime)
                )
            row = self.db.execute("SELECT binding, expires FROM review WHERE id=1").fetchone()
            if not row or row[0] != binding:
                raise ReviewFailure("REVIEW_MISMATCH")
            # Later ambiguous submissions take precedence over earlier read budgets.
            if self.db.execute(
                "SELECT 1 FROM passes WHERE response_id='' "
                "OR (response_id IS NULL AND read_error IS NULL)"
            ).fetchone():
                raise ReviewFailure("UNKNOWN_SPEND")
            # Stop before replaying even an earlier pass if any cooldown is unknown.
            if self.db.execute("SELECT 1 FROM passes WHERE in_flight").fetchone():
                raise ReviewFailure("UNRESOLVED_READ")
            # Do not use recovery reads on earlier passes when a later result is gone.
            terminal = self.db.execute(
                "SELECT read_error FROM passes WHERE read_error NOT IN "
                "('AUTHENTICATION_FAILED', ?) ORDER BY turn LIMIT 1",
                (NOT_SUBMITTED,),
            ).fetchone()
            if terminal:
                raise ReviewFailure(terminal[0] if terminal[0] in READ_ERRORS else "JOURNAL_ERROR")
            # The existing unique index only separates primary from alternate.
            if (
                shared_endpoint
                and self.db.execute(
                    "SELECT 1 FROM passes GROUP BY response_id HAVING count(*)>1"
                ).fetchone()
            ):
                raise ReviewFailure("RESPONSE_MISMATCH")
            remaining = row[1] - time.time()
            if not 0 < remaining <= lifetime:
                raise ReviewFailure("REQUEST_TIMEOUT")
            exhausted = self.db.execute(
                f"SELECT turn, completed, failures FROM passes WHERE NOT ({READ_BUDGET})",
                (self.window_seconds,),
            ).fetchall()
            if exhausted:
                self.probe = self._later_job(exhausted)
                if not self.probe:
                    raise ReviewFailure("POLL_LIMIT")
            if self.db.execute(
                "SELECT 1 FROM passes WHERE completed=1 AND answer_digest IS NULL"
            ).fetchone():
                raise ReviewFailure("JOURNAL_VERSION")
            duration = min(timeout, remaining)
            if self.window_seconds:
                # An early wakeup must not exhaust earlier reconstruction reads.
                for (turn,) in self.db.execute("SELECT turn FROM passes WHERE completed=0"):
                    if self.poll_state(turn)[1] >= duration:
                        raise ReviewFailure("REQUEST_TIMEOUT")
        self.binding = binding
        return duration

    def _later_job(self, exhausted: list) -> tuple[int, int, str] | None:
        """Find a saved job whose next charged poll restores one rebuild of each earlier pass."""
        if not self.window_seconds or any(
            not completed or failures >= 3 for _, completed, failures in exhausted
        ):
            return None
        # The probe discards any answer. Leave one more read to accept it.
        return self.db.execute(
            """SELECT turn, fallback, response_id FROM passes
               WHERE completed=0 AND response_id IS NOT NULL AND reads<59 AND failures<3
                 AND turn>?""",
            (max(turn for turn, _, _ in exhausted),),
        ).fetchone()

    def has_response(self, turn: int) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM passes WHERE turn=? AND response_id IS NOT NULL", (turn,)
            ).fetchone()
        )

    def pending_delay(self, turn: int, delay: float) -> float:
        """Shorten a paced poll that would miss the last useful read.

        Later passes need a full window each, so an earlier pass must be read
        before their admission cutoffs as well as the fixed expiry. The first
        read leaves time for a restart. The second catches a late finish.
        """
        (expires,) = self.db.execute("SELECT expires FROM review WHERE id=1").fetchone()
        for later in range(self.turns - turn, -1, -1):
            for reserve in (120, 15):
                left = expires - later * self.window_seconds - reserve - time.time()
                if left > 2:
                    return min(delay, left)
        return delay

    def require_window(self, seconds: int) -> None:
        """Never buy a window that cannot fit. Accepted IDs remain retrievable."""
        if seconds:
            (expires,) = self.db.execute("SELECT expires FROM review WHERE id=1").fetchone()
            if expires - time.time() <= seconds:
                raise ReviewFailure("REQUEST_TIMEOUT")

    def reserve(self, turn: int, evidence: object) -> tuple[int, str] | None:
        """A committed intent without an ID is never permission to submit again.

        An empty ID means that no POST is outstanding. Continue at that route.
        """
        fingerprint = digest(evidence)
        with self.db:
            row = self.db.execute(
                "SELECT fingerprint, fallback, response_id, read_error FROM passes WHERE turn=?",
                (turn,),
            ).fetchone()
            if row:
                if row[0] != fingerprint or row[1] not in (0, 1):
                    raise ReviewFailure("REVIEW_MISMATCH")
                if row[2] is None and row[3] == NOT_SUBMITTED:
                    if row[1] == 0:
                        self.require_window(self.window_seconds)
                    return row[1], ""
                if not row[2]:
                    raise ReviewFailure("UNKNOWN_SPEND")
                return row[1], row[2]
            self.require_window(self.window_seconds)
            # A racing INSERT must fail before either caller can send a second POST.
            self.db.execute(
                "INSERT INTO passes(turn, fingerprint, read_error) VALUES (?, ?, ?)",
                (turn, fingerprint, NOT_SUBMITTED if self.window_seconds else None),
            )
        return None

    def submitting(self, turn: int, route: int, seconds: int) -> None:
        """Arm the durable intent. From here only a definite rejection can clear it."""
        if not self.window_seconds:
            return  # Ordinary reviews commit an armed intent in reserve.
        with self.db:
            self.require_window(seconds)
            saved = self.db.execute(
                """UPDATE passes SET read_error=NULL
                   WHERE turn=? AND fallback=? AND response_id IS NULL AND read_error=?""",
                (turn, route, NOT_SUBMITTED),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("REVIEW_MISMATCH")

    def primary_rejected(self, turn: int, seconds: float, error: str | None = None) -> None:
        """Commit a definite refusal with its wait. Only the alternate may be tried next."""
        with self.db:
            if self.window_seconds:
                saved = self.db.execute(
                    """UPDATE passes SET fallback=1, read_error=?
                       WHERE turn=? AND fallback=0 AND response_id IS NULL AND read_error IS NULL""",
                    (error or NOT_SUBMITTED, turn),
                )
                if saved.rowcount != 1:
                    raise ReviewFailure("REVIEW_MISMATCH")
            if seconds > 0:
                self._defer(0, seconds)

    def accepted(self, turn: int, route: int, response_id: str) -> None:
        with self.db:
            saved = self.db.execute(
                """UPDATE passes SET fallback=?, response_id=?
                   WHERE turn=? AND response_id IS NULL AND read_error IS NULL""",
                (route, response_id, turn),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("REVIEW_MISMATCH")

    def check_answer(self, turn: int, answer: object) -> str:
        """Bind the whole decoded assistant result before filtering findings or rendering."""
        try:
            fingerprint = digest(answer)
        except (RecursionError, TypeError, ValueError):
            raise ReviewFailure("INVALID_REVIEW_SCHEMA") from None
        completed, saved = self.db.execute(
            "SELECT completed, answer_digest FROM passes WHERE turn=?", (turn,)
        ).fetchone()
        if saved != (fingerprint if completed else None):
            raise ReviewFailure("REVIEW_MISMATCH")
        return fingerprint

    def finish_create(
        self, turn: int, error: str | None = None, *, answer_digest: str | None = None
    ) -> None:
        """An immediate reply already has a durable ID, even if validation fails."""
        if (error is None) == (answer_digest is None) or (
            error is not None and error not in READ_ERRORS
        ):
            raise ReviewFailure("JOURNAL_ERROR")
        with self.db:
            saved = self.db.execute(
                """UPDATE passes SET completed=?, read_error=?, answer_digest=?
                   WHERE turn=? AND response_id IS NOT NULL AND completed=0
                     AND reads=0 AND read_error IS NULL""",
                (error is None, error, answer_digest, turn),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("REVIEW_MISMATCH")

    def _defer(self, route: int, seconds: float) -> None:
        # Join the caller's transaction so the read marker and wait cannot diverge.
        self.db.execute(
            """INSERT INTO cooldowns VALUES (?, ?) ON CONFLICT(route)
               DO UPDATE SET until=max(until, excluded.until)""",
            (route, time.time() + seconds),
        )

    def route_wait(self, route: int) -> float:
        # Route indices are bound to endpoint and project by the review identity.
        (until,) = self.db.execute(
            "SELECT max(until) FROM cooldowns WHERE route=? OR ?=1", (route, self.shared_project)
        ).fetchone()
        return max(0.0, (until or 0.0) - time.time())

    def create_wait(self, turn: int) -> float:
        if self.db.execute(
            "SELECT 1 FROM passes WHERE turn=? AND (response_id IS NOT NULL OR fallback)", (turn,)
        ).fetchone():
            return 0.0  # A saved response or refused primary waits on its own route.
        return self.route_wait(0)

    def before_read(self, turn: int) -> None:
        """Charge the GET and commit its marker together, before any outbound read."""
        with self.db:
            saved = self.db.execute(
                f"""UPDATE passes SET in_flight=1, reads=reads+(1-completed),
                          recovery_reads=recovery_reads+completed
                   WHERE turn=? AND response_id IS NOT NULL AND in_flight=0
                     AND (read_error IS NULL OR read_error='AUTHENTICATION_FAILED')
                     AND {READ_BUDGET}""",
                (turn, self.window_seconds),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("POLL_LIMIT")

    def poll_state(self, turn: int) -> tuple[int, float]:
        failures, retry_at, in_flight, route = self.db.execute(
            "SELECT failures, retry_at, in_flight, fallback FROM passes WHERE turn=?", (turn,)
        ).fetchone()
        if in_flight:
            raise ReviewFailure("UNRESOLVED_READ")
        return failures, max(self.route_wait(route), retry_at - time.time())

    def after_read(
        self,
        turn: int,
        failures: int,
        delay: float,
        *,
        answer_digest: str | None = None,
        retry_after: float = 0.0,
        error: str | None = None,
    ) -> None:
        """Commit the outcome before unlocking. Recovery can never reopen normal polling."""
        if error is not None and (error not in READ_ERRORS or answer_digest is not None):
            raise ReviewFailure("JOURNAL_ERROR")
        with self.db:
            saved = self.db.execute(
                """UPDATE passes SET failures=?, retry_at=?, read_error=?, in_flight=0,
                          completed=max(completed, ?), answer_digest=coalesce(answer_digest, ?)
                   WHERE turn=? AND in_flight=1""",
                (
                    failures,
                    time.time() + delay,
                    error,
                    answer_digest is not None,
                    answer_digest,
                    turn,
                ),
            )
            if saved.rowcount != 1:
                raise ReviewFailure("UNRESOLVED_READ")
            if retry_after > 0:
                (route,) = self.db.execute(
                    "SELECT fallback FROM passes WHERE turn=?", (turn,)
                ).fetchone()
                self._defer(route, retry_after)
