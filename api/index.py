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


def _seed_once() -> None:
    if DB_PATH.exists() and DB_PATH.stat().st_size > 0:
        return

    # Seeding must never raise at import: a raise here takes the whole
    # function down (every route 500s, including /healthz). In non-dev
    # mode without bootstrap credentials the seed creates the catalog
    # but no user accounts -- support.py seeds demo accounts only under
    # LIBDESK_DEV=1 and the bootstrap librarian only from env -- so the
    # deployment serves a locked-out login until LIBDESK_BOOTSTRAP_*
    # is set, instead of serving nothing at all.
    import seed
    import seed_data

    staging = DB_PATH.with_name(f"libdesk.{os.getpid()}.seed.db")
    try:
        seed.seed_database(staging, verbose=False, scale=seed_data.SMALL)
        os.replace(staging, DB_PATH)
    except OSError:
        # A concurrent instance may have finished first, which is fine.
        if not DB_PATH.exists():
            raise
    finally:
        for leftover in (staging, Path(f"{staging}-wal"), Path(f"{staging}-shm")):
            leftover.unlink(missing_ok=True)


_seed_once()
