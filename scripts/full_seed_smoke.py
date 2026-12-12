"""One-shot FULL-profile seed smoke for CI (PR-S8).

    python scripts/full_seed_smoke.py

Builds the full dev seed into a throwaway temp database, asserts the
headline counts against the committed seed_books.jsonl and the
seed_data spec constants, and verifies one sampled cohort password
against its cohort password. Offline by construction: the only inputs
are the committed JSONL and this repo's own modules -- no URL is ever
opened. Exit code 0 means the full-scale gate passed.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["LIBDESK_DEV"] = "1"
for key in (
    "LIBDESK_BOOTSTRAP_PASSWORD",
    "LIBDESK_BOOTSTRAP_USERNAME",
    "LIBDESK_BOOTSTRAP_DISPLAY_NAME",
    "LIBDESK_SEED_PROFILE",
):
    os.environ.pop(key, None)

import seed  # noqa: E402
import seed_data  # noqa: E402
from werkzeug.security import check_password_hash  # noqa: E402


def main() -> int:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="libdesk-smoke-") as tmp:
        db_path = Path(tmp) / "smoke.db"
        seed.seed_database(db_path, verbose=False, scale=seed_data.FULL)
        conn = sqlite3.connect(db_path)
        try:
            jsonl_books = sum(
                1 for line in (ROOT / "seed_books.jsonl").read_text(
                    encoding="utf-8").splitlines() if line.strip())
            counts = {
                table: conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("books", "copies", "members", "users",
                              "loans", "holds", "fines")
            }
            roles = dict(conn.execute(
                "SELECT role, COUNT(*) FROM users GROUP BY role").fetchall())
            member1 = conn.execute(
                "SELECT name FROM members WHERE id = 1").fetchone()[0]
            samples = {
                username: conn.execute(
                    "SELECT password_hash FROM users WHERE username = ?",
                    (username,)).fetchone()[0]
                for username in ("student1500", "librarian25", "admin02")
            }
        finally:
            conn.close()
    passwords_ok = (
        check_password_hash(samples["student1500"], "student123")
        and check_password_hash(samples["librarian25"], "library123")
        and check_password_hash(samples["admin02"], "admin12345")
    )
    full = seed_data.FULL
    ok = (
        counts["books"] == jsonl_books == full.books_target
        and 2.2 <= counts["copies"] / jsonl_books <= 2.4
        and counts["members"] == full.members
        and roles == {
            "student": full.student_users,
            "librarian": full.librarian_users,
            "admin": full.admin_users,
        }
        and counts["loans"] == full.total_loans_target
        and counts["holds"] == full.holds_target
        and counts["fines"] > 0
        and member1 == "Alicia Ramos"
        and passwords_ok
    )
    secs = time.perf_counter() - started
    print(
        f"full-seed smoke: {secs:.2f}s counts={counts} roles={roles} "
        f"member1={member1!r} cohort_passwords_ok={passwords_ok} "
        f"verdict={'PASS' if ok else 'FAIL'}"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
