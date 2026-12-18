"""Shared database-backed control-plane rate limiting."""

import threading
import time

from oae.api.db import db

_CLEANUP_INTERVAL_SECONDS = 300


class RateLimitExceeded(RuntimeError):
    """Raised when a principal or origin exceeds its control-plane budget."""


class DatabaseRateLimiter:
    def __init__(self) -> None:
        self._cleanup_lock = threading.Lock()
        self._last_cleanup = 0.0

    def _cleanup_due(self, now: float) -> bool:
        # Periodic cleanup only: the old per-call DELETE sweep added a write
        # transaction to every control-plane request.
        with self._cleanup_lock:
            if now - self._last_cleanup < _CLEANUP_INTERVAL_SECONDS:
                return False
            self._last_cleanup = now
            return True

    def enforce(self, *, scope: str, subject: str, limit: int, window_seconds: int = 60, conn=None) -> None:
        if limit <= 0:
            return
        if window_seconds < 1:
            raise ValueError("window_seconds must be positive")
        now = int(time.time())
        window_start = now - (now % window_seconds)
        cleanup = self._cleanup_due(float(now))
        if conn is not None:
            self._enforce_on(conn, scope, subject, limit, window_start, window_seconds, cleanup)
            return
        with db(statement_timeout_ms=10000) as owned:
            self._enforce_on(owned, scope, subject, limit, window_start, window_seconds, cleanup)

    def _enforce_on(self, conn, scope, subject, limit, window_start, window_seconds, cleanup) -> None:
        row = conn.execute(
            """
            INSERT INTO rate_limit_buckets(scope,subject,window_start,hit_count)
            VALUES(?,?,?,1)
            ON CONFLICT(scope,subject,window_start)
            DO UPDATE SET hit_count=rate_limit_buckets.hit_count+1
            RETURNING hit_count
            """,
            (scope, subject, window_start),
        ).fetchone()
        if row and int(row[0]) > limit:
            raise RateLimitExceeded("Control-plane rate limit exceeded. Retry after the current window.")
        if cleanup:
            conn.execute(
                "DELETE FROM rate_limit_buckets WHERE window_start < ?",
                (window_start - (window_seconds * 2),),
            )


# Backward-compatible name for existing callers/tests; implementation is shared DB-backed.
ProcessRateLimiter = DatabaseRateLimiter

rate_limiter = DatabaseRateLimiter()
