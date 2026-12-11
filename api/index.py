"""Vercel entrypoint: serves the Flask app as one serverless function.

Vercel's Python runtime loads this module and adapts the exported ``app``.
The project files stay at the repository root, so the root is put on
``sys.path`` before importing ``app``.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Serverless functions only get a writable /tmp, so the demo database lives
# there and is rebuilt from seed.py on the first cold start of each instance.
DB_PATH = Path(tempfile.gettempdir()) / "libdesk.db"
os.environ.setdefault("LIBDESK_DB", str(DB_PATH))

# Importing app refuses to start unless LIBDESK_SECRET is set in the Vercel
# dashboard (LIBDESK_DEV must never be set there) — see README.
from app import app  # noqa: E402  (name `app` is what Vercel's adapter looks for)
from support import (  # noqa: E402
    BOOTSTRAP_PASSWORD_ENV,
    bootstrap_credentials,
    dev_mode_enabled,
)


def _seed_once() -> None:
    if DB_PATH.exists() and DB_PATH.stat().st_size > 0:
        return

    if not dev_mode_enabled() and bootstrap_credentials() is None:
        # Fail loudly instead of serving a locked-out login page (demo
        # accounts are never seeded outside dev mode).
        raise RuntimeError(
            "Refusing to seed a non-dev database: set LIBDESK_DEV=1 for "
            "the Vercel demo or "
            f"{BOOTSTRAP_PASSWORD_ENV} to create the first librarian "
            "(see README)."
        )

    import seed

    staging = DB_PATH.with_name(f"libdesk.{os.getpid()}.seed.db")
    try:
        seed.seed_database(staging, verbose=False)
        os.replace(staging, DB_PATH)
    except OSError:
        # A concurrent instance may have finished first, which is fine.
        if not DB_PATH.exists():
            raise
    finally:
        for leftover in (staging, Path(f"{staging}-wal"), Path(f"{staging}-shm")):
            leftover.unlink(missing_ok=True)


_seed_once()
