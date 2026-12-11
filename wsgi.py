"""Production WSGI entrypoint for LibDesk.

Run directly (the systemd unit does this):

    python wsgi.py

Any WSGI server can also import ``application`` from this module; that
import path does not seed anything, so run ``python seed.py`` with
``LIBDESK_DB`` set first. Direct execution (below) seeds a missing or
empty database itself, like ``app.py`` does.

Environment (names only; see README "Deploy on a VM"):

    LIBDESK_HOST  bind address, default 127.0.0.1 (loopback only:
                  public exposure happens at the TLS proxy in front)
    LIBDESK_PORT  port, default PORT if set, else 5050
    LIBDESK_DB    SQLite path, read by app.py at import

Single process is a hard requirement, not a tuning choice. Login
throttling and sessions live in this process's memory, and the SQLite
database is a single file on a single persistent disk (production
topology: one VM, one process). Multiple workers/processes would each
keep their own throttle/session state and contend on that one file, so
Waitress is run as exactly one process here (threads inside that one
process are fine; they share the same state). Never raise this to a
multi-process server without first moving that state out of process.
"""

from __future__ import annotations

import os
from pathlib import Path

from app import app

application = app


def _host() -> str:
    return os.environ.get("LIBDESK_HOST") or "127.0.0.1"


def _port() -> int:
    return int(os.environ.get("LIBDESK_PORT") or os.environ.get("PORT") or "5050")


def _ensure_seeded() -> None:
    db_path = Path(app.config["DB_PATH"])
    if not db_path.exists() or db_path.stat().st_size == 0:
        import seed
        import seed_data

        seed.seed_database(db_path, scale=seed_data.SMALL)


if __name__ == "__main__":
    from waitress import serve

    _ensure_seeded()
    serve(application, host=_host(), port=_port())
