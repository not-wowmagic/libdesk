"""Back up the LibDesk SQLite database.

Usage:
    python backup.py
    python backup.py --db /var/lib/libdesk/libdesk.db
    python backup.py --backup-dir /var/backups/libdesk

The copy is made with sqlite3's online backup API, so a WAL-mode
database is copied consistently (committed WAL frames included)
without closing the running app or copying the database file by hand.
The produced file is integrity-checked before success is reported.
On success the only line printed to stdout is the backup path.

Destination: ``<db_dir>/backups/`` by default, or the directory named
by ``LIBDESK_BACKUP_DIR`` / ``--backup-dir``. Production keeps the
database directory outside the repo, so the default lands outside the
repo too. A destination inside this repo is refused: backups committed
or left next to the code are not backups. Backups are timestamped
(``<stem>.backup-YYYYMMDD-HHMMSS.db``) and an existing file is never
overwritten. Source path defaults to ``LIBDESK_DB`` or ``libdesk.db``
next to this file, matching app.py and seed.py.

Restore is a plain file copy plus an integrity check (see README
"Deploy on a VM"): stop the service, copy the backup over the live
database path, start the service.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
DEFAULT_DB = REPO_DIR / "libdesk.db"


def resolve_db_path(value: str | None = None) -> Path:
    if value:
        return Path(value)
    return Path(os.environ.get("LIBDESK_DB") or DEFAULT_DB)


def _inside_repo(path: Path) -> bool:
    resolved = path.resolve()
    return resolved == REPO_DIR or REPO_DIR in resolved.parents


def _resolve_dir(source: Path, backup_dir: str | Path | None) -> Path:
    if backup_dir:
        return Path(backup_dir)
    env_dir = os.environ.get("LIBDESK_BACKUP_DIR")
    if env_dir:
        return Path(env_dir)
    return source.resolve().parent / "backups"


def backup_database(
    source_path: str | Path,
    backup_dir: str | Path | None = None,
    *,
    now: datetime | None = None,
) -> Path:
    """Copy *source_path* to a new timestamped file and verify it.

    Returns the backup path. Raises FileNotFoundError for a missing
    source and ValueError for an inside-repo or already-existing
    destination; a failed copy never leaves a partial file behind.
    """
    source = Path(source_path)
    if not source.is_file() or source.stat().st_size == 0:
        raise FileNotFoundError(f"database not found or empty: {source}")

    directory = _resolve_dir(source, backup_dir)
    if _inside_repo(directory):
        raise ValueError(
            "refusing an in-repo backup destination; set LIBDESK_BACKUP_DIR "
            "or --backup-dir to a directory outside the repo"
        )

    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = directory / f"{source.stem}.backup-{stamp}.db"
    if target.exists():
        raise ValueError(f"backup already exists, not overwriting: {target}")

    directory.mkdir(parents=True, exist_ok=True)
    # "xb" reserves the name exclusively so a concurrent run in the same
    # second cannot interleave writes into one backup. A 0-byte file is a
    # valid empty database for sqlite3 to back up onto.
    try:
        with target.open("xb"):
            pass
    except FileExistsError:
        raise ValueError(
            f"backup already exists, not overwriting: {target}"
        ) from None
    try:
        dest = sqlite3.connect(target)
        try:
            # Connection.__exit__ commits but does not close, so close
            # explicitly: a leaked handle locks the file on Windows.
            src = sqlite3.connect(source)
            try:
                src.backup(dest)
            finally:
                src.close()
        finally:
            dest.close()
        # as_uri() percent-encodes special characters (e.g. "%", "?")
        # that a hand-built file: URI would misinterpret.
        check = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        if result != "ok":
            raise ValueError(f"integrity_check failed ({result!r}): {target}")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", help="database to back up (default: LIBDESK_DB or ./libdesk.db)")
    parser.add_argument("--backup-dir", help="backup directory (default: LIBDESK_BACKUP_DIR or <db_dir>/backups)")
    args = parser.parse_args(argv)
    try:
        backup = backup_database(resolve_db_path(args.db), args.backup_dir)
    except (FileNotFoundError, ValueError) as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(backup)
    return 0


if __name__ == "__main__":
    sys.exit(main())
