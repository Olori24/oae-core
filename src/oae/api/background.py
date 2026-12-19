"""Combined long-lived background service: durable worker + outbox relay.

Enzonic Deploy (and similar platforms) run request-driven code as functions
that scale to zero; a bare worker loop that never listens on a port may never
be kept alive. This entrypoint therefore runs the durable-job worker and the
transactional-outbox relay in threads alongside a tiny HTTP health server on
``$PORT``. Listening on a port is what switches such platforms to server
mode (one always-on instance per node on Business plans), and ``/health`` /
``/ready`` give the platform and operators a probe target.

The standalone ``oae-worker`` / ``oae-relay`` entrypoints remain available for
compose-style deployments where each process is managed separately.
"""

import argparse
import json
import logging
import os
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from oae.api.config import settings
from oae.api.db import db, worker_database_context
from oae.api.durable_jobs import DurableJobRepository
from oae.api.durable_worker import DurableWorker
from oae.api.migrations import ensure_postgres_migrations
from oae.api.outbox_relay import OutboxRelay

logger = logging.getLogger("oae.api.background")

_state_lock = threading.Lock()
_state = {
    "worker_alive": False,
    "relay_alive": False,
    "worker_last_cycle_at": None,
    "relay_last_cycle_at": None,
    "worker_last_error": None,
    "relay_last_error": None,
    "migrations_applied": None,
    "migration_error": None,
}


def _set_state(**values) -> None:
    with _state_lock:
        _state.update(values)


def background_state() -> dict:
    with _state_lock:
        return dict(_state)


def _worker_loop(stop: threading.Event, *, name: str, pool: str, poll_seconds: float) -> None:
    """Claim and execute durable jobs until stopped; survive transient DB errors."""
    with worker_database_context():
        repository = DurableJobRepository()
        worker_id = None
        while not stop.is_set():
            try:
                if worker_id is None:
                    worker_id = repository.register_worker(worker_name=name, pool=pool)
                    logger.info("durable_worker_registered worker_id=%s pool=%s", worker_id, pool)
                worker = DurableWorker(repository, worker_id)
                # Alive while executing a long job, not only between cycles.
                _set_state(worker_alive=True, worker_last_error=None)
                _hb = getattr(repository, 'heartbeat_worker', None)
                if _hb:
                    _hb(worker_id)
                recovered = repository.recover_expired_leases()
                ran = worker.run_once()
                _set_state(
                    worker_alive=True,
                    worker_last_cycle_at=time.time(),
                    worker_last_error=None,
                )
                if not ran and recovered == 0:
                    stop.wait(max(poll_seconds, 0.1))
            except Exception as exc:  # keep the service alive across DB blips
                logger.exception("durable_worker_loop_failed")
                _set_state(worker_alive=False, worker_last_error=type(exc).__name__)
                worker_id = None
                stop.wait(min(max(poll_seconds, 1.0), 30.0))
    _set_state(worker_alive=False)


def _relay_loop(stop: threading.Event, *, poll_seconds: float, batch_size: int) -> None:
    """Project outbox events until stopped; survive transient DB errors."""
    with worker_database_context():
        relay = OutboxRelay()
        _set_state(relay_alive=True)
        while not stop.is_set():
            try:
                result = relay.run_once(batch_size)
                _set_state(
                    relay_alive=True,
                    relay_last_cycle_at=time.time(),
                    relay_last_error=None,
                )
                if result.claimed == 0:
                    stop.wait(max(poll_seconds, 0.1))
            except Exception as exc:
                logger.exception("outbox_relay_loop_failed")
                _set_state(relay_alive=False, relay_last_error=type(exc).__name__)
                stop.wait(min(max(poll_seconds, 1.0), 30.0))
    _set_state(relay_alive=False)


def _database_ready() -> bool:
    try:
        with worker_database_context():
            with db() as conn:
                conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        logger.exception("background_readiness_database_failed")
        return False


class _HealthHandler(BaseHTTPRequestHandler):
    server_version = "oae-background"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        logger.debug("health_http " + format, *args)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - stdlib handler name
        state = background_state()
        loops_alive = bool(state["worker_alive"] and state["relay_alive"])
        if self.path in ("/health", "/"):
            self._send_json(
                200 if loops_alive else 503,
                {
                    "status": "ok" if loops_alive else "degraded",
                    "service": "oae-background",
                    "worker": state["worker_alive"],
                    "relay": state["relay_alive"],
                    "worker_last_cycle_age_seconds": (
                        round(time.time() - state["worker_last_cycle_at"], 1)
                        if state["worker_last_cycle_at"] else None
                    ),
                },
            )
        elif self.path == "/ready":
            ready = loops_alive and _database_ready()
            self._send_json(
                200 if ready else 503,
                {
                    "status": "ok" if ready else "unavailable",
                    "service": "oae-background",
                    "worker": state["worker_alive"],
                    "relay": state["relay_alive"],
                },
            )
        else:
            self._send_json(404, {"status": "not_found", "service": "oae-background"})


def _ensure_migrations() -> None:
    """Apply pending migrations before the loops touch durable tables.

    Without this, a production database that only ever ran the API
    bootstrap has no ``workers``/``outbox_events`` relations and both
    loops fail forever. Runs as the schema owner (DATABASE_URL) under
    an advisory lock; idempotent and a no-op when up to date. Failure
    propagates so the caller (CLI exit, or the entrypoint's lazy-start
    retry on the next probe) surfaces it instead of starting loops
    against a missing schema. Opt out with AUTO_MIGRATE_ENABLED=false
    when oae-migrate runs separately.
    """
    if not settings.auto_migrate_enabled:
        logger.info("auto_migrate_disabled")
        _set_state(migrations_applied=[])
        return
    try:
        applied = ensure_postgres_migrations()
    except Exception as exc:
        _set_state(
            worker_alive=False,
            relay_alive=False,
            migrations_applied=None,
            migration_error=type(exc).__name__,
        )
        logger.exception("auto_migrate_failed")
        raise
    _set_state(migrations_applied=applied, migration_error=None)


def start_background_threads(
    stop: threading.Event | None = None,
    *,
    name: str | None = None,
    pool: str = "engineering",
    poll_seconds: float = 1.0,
    batch_size: int | None = None,
) -> tuple[threading.Event, list[threading.Thread]]:
    """Start worker + relay threads; return (stop_event, threads).

    Shared by the ``oae-background`` CLI and the repo-root ``main.py``
    FastAPI entrypoint (Enzonic serverless builder). Caller owns shutdown:
    set the stop event and join the threads.
    """
    _require_configuration()
    _ensure_migrations()
    stop = stop or threading.Event()
    threads = [
        threading.Thread(
            target=_worker_loop,
            kwargs={
                "name": name or f"{socket.gethostname()}-worker",
                "pool": pool,
                "poll_seconds": poll_seconds,
            },
            args=(stop,),
            name="oae-durable-worker",
            daemon=True,
        ),
        threading.Thread(
            target=_relay_loop,
            kwargs={
                "poll_seconds": poll_seconds,
                "batch_size": batch_size or settings.outbox_relay_batch_size,
            },
            args=(stop,),
            name="oae-outbox-relay",
            daemon=True,
        ),
    ]
    for thread in threads:
        thread.start()
    logger.info("oae_background_threads_started pool=%s poll_seconds=%s", pool, poll_seconds)
    return stop, threads


def _require_configuration() -> None:
    if not settings.resolved_worker_database_url:
        raise SystemExit("OAE_WORKER_DATABASE_URL is required for the background service.")
    if settings.database_backend != "postgres":
        raise SystemExit(
            "The background service requires PostgreSQL (DATABASE_URL or "
            "OAE_WORKER_DATABASE_URL) with OAE migrations applied."
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the OAE durable worker and outbox relay as one long-lived service."
    )
    parser.add_argument("--name", default=f"{socket.gethostname()}-worker")
    parser.add_argument("--pool", default="engineering")
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--batch-size", type=int, default=settings.outbox_relay_batch_size)
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("PORT", "8000")),
        help="Health HTTP port (default: $PORT or 8000). Listening switches "
        "function platforms to server mode.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one worker cycle and one relay batch, then exit (no HTTP server).",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    _require_configuration()

    if args.once:
        _ensure_migrations()
        with worker_database_context():
            repository = DurableJobRepository()
            worker_id = repository.register_worker(worker_name=args.name, pool=args.pool)
            repository.recover_expired_leases()
            DurableWorker(repository, worker_id).run_once()
            OutboxRelay().run_once(args.batch_size)
        return 0

    stop = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("background_shutdown_signal signal=%s", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    stop, threads = start_background_threads(
        stop,
        name=args.name,
        pool=args.pool,
        poll_seconds=args.poll_seconds,
        batch_size=args.batch_size,
    )

    server = ThreadingHTTPServer(("0.0.0.0", args.port), _HealthHandler)
    server.timeout = 1.0
    logger.info(
        "oae_background_started port=%s pool=%s poll_seconds=%s",
        args.port,
        args.pool,
        args.poll_seconds,
    )
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        stop.set()
        server.server_close()
        for thread in threads:
            thread.join(timeout=10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
