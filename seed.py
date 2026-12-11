"""Rebuild the LibDesk SQLite database from scratch.

Usage:
    python seed.py

The random seed is fixed so the generated catalog, members, and loan
patterns are reproducible. Loan dates are relative to the day the seed is
run, which keeps the overdue set meaningful on demo day.
"""

from __future__ import annotations

import os
import random
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from seed_data import (
    COURSES,
    FULL_COURSES,
    FULL_LIBRARIAN_USERNAMES,
    SEED_RNG_SEED,
    SMALL,
    dev_password_hash,
    generated_copy_count,
    generated_copy_status,
    generated_staff_username,
    generate_member_names,
    generate_staff_names,
    load_seed_books,
    resolve_seed_scale,
)
from support import (
    BOOTSTRAP_PASSWORD_ENV,
    bootstrap_credentials,
    dev_mode_enabled,
    ensure_support_schema,
)

# LIBDESK_DB names the rebuild target when set (production keeps the
# database outside the repo); the repo-local libdesk.db is the default.
DB_PATH = Path(os.environ.get("LIBDESK_DB") or Path(__file__).resolve().with_name("libdesk.db"))
RANDOM_SEED = SEED_RNG_SEED

SCHEMA_SQL = """
CREATE TABLE books (
    id       INTEGER PRIMARY KEY,
    title    TEXT NOT NULL,
    author   TEXT NOT NULL,
    isbn     TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL
);

CREATE TABLE copies (
    id           INTEGER PRIMARY KEY,
    book_id      INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    accession_no TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL CHECK (status IN ('available', 'on_loan', 'held', 'damaged', 'lost', 'withdrawn')),
    status_changed_on TEXT,
    status_changed_by TEXT
);

CREATE TABLE members (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    course     TEXT NOT NULL,
    year_level INTEGER NOT NULL CHECK (year_level BETWEEN 1 AND 4)
);

CREATE TABLE loans (
    id          INTEGER PRIMARY KEY,
    copy_id     INTEGER NOT NULL REFERENCES copies(id),
    member_id   INTEGER NOT NULL REFERENCES members(id),
    borrowed_on TEXT NOT NULL,
    due_on      TEXT NOT NULL,
    returned_on TEXT,
    renewal_count INTEGER NOT NULL DEFAULT 0,
    CHECK (due_on >= borrowed_on),
    CHECK (returned_on IS NULL OR returned_on >= borrowed_on)
);

CREATE INDEX idx_copies_book_id ON copies(book_id);
CREATE INDEX idx_books_category ON books(category);
CREATE INDEX idx_books_author ON books(author);
CREATE INDEX idx_copies_status ON copies(status);
CREATE INDEX idx_copies_book_id_status ON copies(book_id, status);
CREATE INDEX idx_loans_member_id ON loans(member_id);
CREATE INDEX idx_loans_returned_on ON loans(returned_on);

-- A physical copy can have at most one active loan.
CREATE UNIQUE INDEX idx_loans_one_active_per_copy
    ON loans(copy_id) WHERE returned_on IS NULL;
"""

BOOKS = [
    ("Discrete Mathematics and Its Applications", "Kenneth H. Rosen", "Discrete Mathematics"),
    ("Discrete Mathematics with Applications", "Susanna S. Epp", "Discrete Mathematics"),
    ("Mathematics for Computer Science", "Eric Lehman", "Discrete Mathematics"),
    ("Concrete Mathematics", "Ronald L. Graham", "Discrete Mathematics"),
    ("Introduction to Logic", "Irving M. Copi", "Logic"),
    ("Logic and Structure", "Dirk van Dalen", "Logic"),
    ("Set Theory and Logic", "Robert R. Stoll", "Set Theory"),
    ("Naive Set Theory", "Paul R. Halmos", "Set Theory"),
    ("Proofs and Fundamentals", "Ethan D. Bloch", "Proofs"),
    ("How to Prove It", "Daniel J. Velleman", "Proofs"),
    ("Database System Concepts", "Abraham Silberschatz", "Databases"),
    ("SQL in Ten Minutes", "Ben Forta", "Databases"),
    ("Learning SQL", "Alan Beaulieu", "Databases"),
    ("Database Design for Mere Mortals", "Michael J. Hernandez", "Databases"),
    ("Management Information Systems", "Kenneth C. Laudon", "Information Systems"),
    ("Information Management for the Digital Age", "David Bawden", "Information Systems"),
    ("Modern Information Systems", "Kenneth C. Laudon", "Information Systems"),
    ("Data Structures and Algorithms", "Alfred V. Aho", "Algorithms"),
    ("Introduction to Algorithms", "Thomas H. Cormen", "Algorithms"),
    ("Algorithms Unlocked", "Thomas H. Cormen", "Algorithms"),
    ("Computer Science Distilled", "Wladston Ferreira Filho", "Algorithms"),
    ("The Pragmatic Programmer", "Andrew Hunt", "Software Engineering"),
    ("Clean Code", "Robert C. Martin", "Software Engineering"),
    ("Software Engineering", "Ian Sommerville", "Software Engineering"),
    ("Design Patterns", "Erich Gamma", "Software Engineering"),
    ("Computer Networks", "Andrew S. Tanenbaum", "Networks"),
    ("Networking All-in-One", "Doug Lowe", "Networks"),
    ("Operating Systems", "Abraham Silberschatz", "Operating Systems"),
    ("NoSQL Distilled", "Pramod J. Sadalage", "Databases"),
    ("Data Science for Business", "Foster Provost", "Data Science"),
    ("Python Crash Course", "Eric Matthes", "Python"),
    ("Automate the Boring Stuff with Python", "Al Sweigart", "Python"),
    ("Flask Web Development", "Miguel Grinberg", "Python"),
    ("The Art of Statistics", "David Spiegelhalter", "Statistics"),
    ("How to Lie with Statistics", "Darrell Huff", "Statistics"),
    ("Book of Proof", "Richard Hammack", "Proofs"),
    ("Mathematical Writing", "Donald E. Knuth", "Proofs"),
    ("A Mind for Numbers", "Barbara Oakley", "Study Skills"),
    ("The Elements of Style", "William Strunk Jr.", "Writing"),
    ("Information Rules", "Carl Shapiro", "Information Systems"),
]

MEMBER_NAMES = [
    "Alicia Ramos",
    "Benjie Cruz",
    "Carla Domingo",
    "Daniel Reyes",
    "Elena Santos",
    "Farah Aquino",
    "Gabriel Lim",
    "Hannah Bautista",
    "Ian Navarro",
    "Jasmine Dela Cruz",
    "Kevin Torres",
    "Liza Fernandez",
    "Marco Villanueva",
    "Nadine Castillo",
    "Oscar Garcia",
    "Patricia Ong",
    "Queenie Salazar",
    "Rafael Dizon",
    "Sofia Mercado",
    "Paolo Mendoza",
    "Trisha Velasco",
    "Ulysses Padilla",
    "Vanessa Lucero",
    "Wilfredo Perez",
    "Xenia Robles",
]

# 28 active loans. 12 of these are overdue (negative due offset).
# copy_id, member_id, due_offset_in_days, loan_length_in_days
ACTIVE_LOANS = [
    # Book 1: three copies all out. M1 and M2 share B01 (co-borrowing chain).
    (1, 1, -30, 21),
    (2, 2, 14, 14),
    (3, 4, -8, 14),
    # Book 2: all three copies out.
    (4, 5, -40, 21),
    (5, 6, 21, 21),
    (6, 7, -20, 14),
    # Book 3: two of three out.
    (7, 8, -12, 21),
    (8, 9, 7, 7),
    # Book 11: both copies out. M2 and M3 share B11.
    (31, 2, 15, 21),
    (32, 3, -6, 14),
    # Books 12-13: all copies out.
    (33, 10, -33, 21),
    (34, 11, -15, 14),
    (35, 12, 12, 14),
    (36, 13, 18, 21),
    # Single active loans with one copy still available.
    (37, 14, 20, 21),
    (39, 15, 9, 14),
    (41, 16, 16, 21),
    (43, 17, 11, 14),
    (45, 18, 19, 21),
    (47, 19, 8, 14),
    (49, 20, 17, 21),
    (51, 21, 13, 14),
    (53, 22, 20, 21),
    (55, 23, 10, 14),
    (57, 24, -5, 7),
    (59, 25, -18, 21),
    (61, 16, -25, 14),
    (63, 17, -3, 21),
]

# 12 returned loans. Some reuse copies that are now on loan again, with
# the historical loan ending before the active loan started.
# copy_id, member_id, borrowed_offset_in_days, loan_length_in_days, returned_offset_in_days
RETURNED_LOANS = [
    (1, 18, -130, 21, -108),
    (3, 19, -120, 14, -104),
    (4, 20, -140, 21, -118),
    (9, 21, -110, 21, -90),
    (7, 22, -100, 14, -84),
    (31, 23, -95, 14, -80),
    (32, 24, -90, 21, -68),
    (33, 25, -85, 14, -70),
    (35, 1, -80, 14, -65),
    (38, 2, -75, 14, -60),
    (40, 3, -70, 14, -55),
    (42, 4, -65, 21, -43),
]


def _iso(value: date) -> str:
    return value.isoformat()


def _delete_if_exists(path: Path) -> None:
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass


def _backup_existing_database(target: Path) -> Path | None:
    """Copy an existing database beside itself before it is replaced.

    SQLite backup API: a WAL database is copied with its committed WAL
    contents, never a raw file copy. Never overwrites an existing
    backup (exclusive reservation + counter). Prints only the path.
    """
    if not target.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = target.suffix or ".db"
    # Reserve the name exclusively so two seed processes in the same
    # second can never select (and interleave writes into) one backup.
    counter = 0
    while True:
        stem = f"{target.stem}.backup-{stamp}"
        if counter:
            stem += f"-{counter}"
        backup = target.with_name(f"{stem}{suffix}")
        try:
            with open(backup, "xb"):
                pass
            break
        except FileExistsError:
            counter += 1

    try:
        source = sqlite3.connect(target)
        try:
            dest = sqlite3.connect(backup)
            try:
                source.backup(dest)
            except sqlite3.DatabaseError as exc:
                # Only the exact "file is not a database" error takes
                # the raw-bytes path (reseeding is a corrupt file's
                # recovery). Subclasses (locked, I/O) abort loudly
                # instead of raw-copying a possibly inconsistent main
                # file while its WAL sidecars are about to be deleted.
                dest.close()
                if type(exc) is not sqlite3.DatabaseError:
                    raise
                backup.write_bytes(target.read_bytes())
                print(backup)
                return backup
            dest.close()
        finally:
            source.close()
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    print(backup)
    return backup


def seed_database(path: str | Path = DB_PATH, today: date | None = None,
                  verbose: bool = True, scale=None) -> Path:
    """Delete and rebuild the database at *path*.

    ``today`` exists for deterministic checks; the app and CLI use the
    actual current date. *scale* is a SeedScale (or profile name);
    programmatic callers pass it explicitly and the legacy default is
    SMALL, which reproduces today's dataset exactly. FULL (PR-S4b/S5)
    loads the seed_books.jsonl catalog with generated copies and
    generated members after the canonical core; dev-mode seeding also
    adds the student/staff user cohorts (hash-once, dev only), while
    generated loans/holds/fines remain canonical-only until PR-S6, and
    the seed warns unconditionally so that is never silent.
    """
    scale = resolve_seed_scale(scale, default="small")
    # FULL loads the catalog before anything is backed up or deleted,
    # so a malformed/missing JSONL fails without touching the target
    # and the warning can state the count actually being loaded.
    book_records = None
    if scale.name == "full":
        book_records = load_seed_books(
            Path(__file__).resolve().with_name("seed_books.jsonl")
        )
        # Unconditional (not verbose-gated): FULL generated
        # loans/holds/fines are not wired until PR-S6 -- never
        # silently (D-S1-1, PR-S4b/S5).
        print(
            f"profile full: seed_books.jsonl catalog "
            f"({len(book_records)} books), generated copies, members "
            f"({scale.members}) and dev-mode users are wired (PR-S5); "
            "generated loans/holds/fines remain canonical-only until PR-S6",
            file=sys.stderr,
        )
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Preserve whatever is being replaced; _delete_if_exists below also
    # removes the old -wal/-shm sidecars, which the backup has already
    # captured consistently.
    _backup_existing_database(target)
    _delete_if_exists(target)

    day = today or date.today()
    rng = random.Random(RANDOM_SEED)

    conn = sqlite3.connect(target)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA_SQL)

        # FULL loads the committed JSONL in file order (canonical 40
        # first, so ids/titles/authors never move); the isbn column
        # holds the record's real isbn13, or its source identifier
        # when the source has none -- never a fabricated ISBN. SMALL
        # keeps the legacy sequential ISBNs byte-exact by design.
        if book_records is not None:
            book_rows = [
                (
                    book_id,
                    rec["title"],
                    rec["author"],
                    rec["isbn13"] if rec["isbn13"] is not None else rec["source_id"],
                    rec["category"],
                )
                for book_id, rec in enumerate(book_records, start=1)
            ]
        else:
            book_rows = [
                (book_id, title, author, f"97800000{book_id:05d}", category)
                for book_id, (title, author, category) in enumerate(BOOKS, start=1)
            ]
        conn.executemany(
            "INSERT INTO books (id, title, author, isbn, category) VALUES (?, ?, ?, ?, ?)",
            book_rows,
        )

        copy_rows = []
        copy_id = 0
        for book_id in range(1, len(BOOKS) + 1):
            for _ in range(3 if book_id <= 10 else 2):
                copy_id += 1
                copy_rows.append((copy_id, book_id, f"A{copy_id:04d}"))
        conn.executemany(
            "INSERT INTO copies (id, book_id, accession_no, status) "
            "VALUES (?, ?, ?, 'available')",
            copy_rows,
        )

        generated_copies = 0
        if book_records is not None:
            # Generated copies append after the canonical 90, never
            # overwriting them: available, or lifecycle-unavailable
            # (damaged/lost/withdrawn) stamped like the app's copy
            # lifecycle marks -- seed date + staff username snapshot.
            # No on_loan/held yet; PR-S6 flips generated copies.
            generated_rows = []
            for book_id in range(len(BOOKS) + 1, len(book_records) + 1):
                for _ in range(generated_copy_count(book_id)):
                    copy_id += 1
                    status = generated_copy_status(copy_id)
                    lifecycle = status != "available"
                    generated_rows.append((
                        copy_id,
                        book_id,
                        f"A{copy_id:04d}",
                        status,
                        day.isoformat() if lifecycle else None,
                        generated_staff_username(copy_id) if lifecycle else None,
                    ))
            generated_copies = len(generated_rows)
            conn.executemany(
                "INSERT INTO copies (id, book_id, accession_no, status, "
                "status_changed_on, status_changed_by) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                generated_rows,
            )

        # RNG call order per canonical member is unchanged from the
        # pre-refactor seed, so SMALL member courses/years (and the
        # canonical 1-25 in FULL) reproduce exactly.
        member_rows = [
            (member_id, name, rng.choice(COURSES), rng.randint(1, 4))
            for member_id, name in enumerate(MEMBER_NAMES, start=1)
        ]
        generated_staff_names: list[str] = []
        generated_librarian_count = len(FULL_LIBRARIAN_USERNAMES) - 1
        if book_records is not None:
            # FULL members append after the canonical core: names
            # sampled without replacement from the S1 pools, disjoint
            # from the canonical roster, courses over FULL_COURSES.
            generated_names = generate_member_names(
                scale.members - len(MEMBER_NAMES), rng, exclude=MEMBER_NAMES
            )
            assert len(set(generated_names)) == len(generated_names)
            assert not (set(generated_names) & set(MEMBER_NAMES))
            member_rows += [
                (
                    member_id,
                    name,
                    rng.choice(FULL_COURSES),
                    rng.randint(1, 4),
                )
                for member_id, name in zip(
                    range(len(MEMBER_NAMES) + 1, scale.members + 1),
                    generated_names,
                )
            ]
            generated_staff_names = generate_staff_names(
                generated_librarian_count + scale.admin_users - 1,
                rng,
                exclude=[
                    *MEMBER_NAMES,
                    *generated_names,
                    "Elena Vargas",
                    "Adrian Soriano",
                ],
            )
            assert len(set(generated_staff_names)) == len(generated_staff_names)
        conn.executemany(
            "INSERT INTO members (id, name, course, year_level) VALUES (?, ?, ?, ?)",
            member_rows,
        )

        # Portal accounts and editable library settings. These are extra
        # support tables; the four required tables above are unchanged.
        # FULL dev seeding skips the env bootstrap so the cohort
        # admins below are the first admins (see D-S5-8).
        ensure_support_schema(
            conn,
            skip_bootstrap=book_records is not None and dev_mode_enabled(),
        )

        if book_records is not None and dev_mode_enabled():
            # FULL dev-mode cohorts ONLY (Decisions 4-5): one student
            # login per member (canonical `student` for member 1 was
            # inserted by the support defaults above), generated
            # librarians/admins with member_id NULL (the flagship
            # `admin` row is FULL-only; support defaults carry no
            # admin). Hash-once dev exception: one PBKDF2 computation
            # per cohort password, reused for the cohort -- never for
            # UI-created or bootstrap accounts. Non-dev seeding
            # creates ZERO user rows here (bootstrap stays separate).
            hash_cache: dict[str, str] = {}
            cohort_hashes = {
                password: dev_password_hash(password, hash_cache)
                for password in ("student123", "library123", "admin12345")
            }
            name_by_id = {row[0]: row[1] for row in member_rows}
            user_rows = [
                (
                    f"student{member_id:04d}",
                    cohort_hashes["student123"],
                    "student",
                    member_id,
                    name_by_id[member_id],
                )
                for member_id in range(2, scale.members + 1)
            ]
            user_rows += [
                (
                    username,
                    cohort_hashes["library123"],
                    "librarian",
                    None,
                    generated_staff_names[index],
                )
                for index, username in enumerate(FULL_LIBRARIAN_USERNAMES[1:])
            ]
            user_rows += [
                ("admin", cohort_hashes["admin12345"], "admin", None, "Adrian Soriano"),
                ("admin02", cohort_hashes["admin12345"], "admin", None, generated_staff_names[generated_librarian_count]),
                ("admin03", cohort_hashes["admin12345"], "admin", None, generated_staff_names[generated_librarian_count + 1]),
            ]
            conn.executemany(
                "INSERT INTO users (username, password_hash, role, member_id, display_name) "
                "VALUES (?, ?, ?, ?, ?)",
                user_rows,
            )

        active_rows = []
        for cid, mid, due_offset, length in ACTIVE_LOANS:
            due = day + timedelta(days=due_offset)
            active_rows.append((cid, mid, _iso(due - timedelta(days=length)), _iso(due)))
        conn.executemany(
            "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on) "
            "VALUES (?, ?, ?, ?, NULL)",
            active_rows,
        )
        conn.executemany(
            "UPDATE copies SET status = 'on_loan' WHERE id = ?",
            [(cid,) for cid, *_rest in ACTIVE_LOANS],
        )

        returned_rows = []
        for cid, mid, borrowed_offset, length, returned_offset in RETURNED_LOANS:
            borrowed = day + timedelta(days=borrowed_offset)
            returned_rows.append(
                (cid, mid, _iso(borrowed), _iso(borrowed + timedelta(days=length)),
                 _iso(day + timedelta(days=returned_offset)))
            )
        conn.executemany(
            "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on) "
            "VALUES (?, ?, ?, ?, ?)",
            returned_rows,
        )

        # State checks: the seed must satisfy the brief and the transaction
        # rules the application relies on.
        counts = {
            "books": conn.execute("SELECT COUNT(*) FROM books").fetchone()[0],
            "copies": conn.execute("SELECT COUNT(*) FROM copies").fetchone()[0],
            "members": conn.execute("SELECT COUNT(*) FROM members").fetchone()[0],
            "loans": conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0],
            "active": conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0],
            "overdue": conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL AND due_on < ?",
                (_iso(day),),
            ).fetchone()[0],
        }
        # FULL (PR-S4b/S5): books/copies from the JSONL + generated
        # copies and members; loans are still the canonical core (S6).
        expected_counts = scale.expected_counts
        if expected_counts is None and book_records is not None:
            expected_counts = {
                "books": len(book_records),
                "copies": len(copy_rows) + generated_copies,
                "members": scale.members,
                "loans": SMALL.canonical_loans,
                "active": SMALL.canonical_active_loans,
                "overdue": SMALL.canonical_overdue_loans,
            }
        if expected_counts is None:
            # A custom scale with neither an expectation table nor
            # the FULL catalog falls back to SMALL's table (base
            # behavior); book_records is None only off the FULL path.
            expected_counts = SMALL.expected_counts
        assert counts == expected_counts, counts

        # Every on-loan copy has exactly one active loan, and every active
        # loan points at an on-loan copy.
        mismatches = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT c.id
                FROM copies c
                LEFT JOIN loans l ON l.copy_id = c.id AND l.returned_on IS NULL
                WHERE (c.status = 'on_loan' AND l.id IS NULL)
                   OR (c.status = 'available' AND l.id IS NOT NULL)
            )
            """
        ).fetchone()[0]
        assert mismatches == 0

        # Every canonical member has at least one active loan (used by
        # the reflexive co-borrowing property); generated FULL members
        # have none until generated loans land in PR-S6. Nobody has
        # two copies of one title actively.
        members_without_active = conn.execute(
            """
            SELECT COUNT(*) FROM members m
            WHERE NOT EXISTS (
                SELECT 1 FROM loans l
                WHERE l.member_id = m.id AND l.returned_on IS NULL
            )
            """
        ).fetchone()[0]
        assert members_without_active == counts["members"] - len(MEMBER_NAMES)

        duplicate_member_title = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT l.member_id, c.book_id
                FROM loans l
                JOIN copies c ON c.id = l.copy_id
                WHERE l.returned_on IS NULL
                GROUP BY l.member_id, c.book_id
                HAVING COUNT(*) > 1
            )
            """
        ).fetchone()[0]
        assert duplicate_member_title == 0

        # A returned loan on a copy that is active again must have ended
        # before the active loan started.
        overlapping_history = conn.execute(
            """
            SELECT COUNT(*)
            FROM loans active
            JOIN loans past
              ON past.copy_id = active.copy_id
             AND past.returned_on IS NOT NULL
             AND past.id <> active.id
            WHERE active.returned_on IS NULL
              AND past.returned_on >= active.borrowed_on
            """
        ).fetchone()[0]
        assert overlapping_history == 0

        conn.commit()
    finally:
        conn.close()

    if verbose:
        print(f"Rebuilt {target.name} with fixed random seed {RANDOM_SEED}")
        print(
            "books {books} | copies {copies} | members {members} | "
            "loans {loans} | active {active} | overdue {overdue}".format(**counts)
        )
    return target


if __name__ == "__main__":
    if not dev_mode_enabled() and bootstrap_credentials() is None:
        # Never silently rebuild a demo database outside dev mode; this
        # also protects an existing database from being deleted by a
        # non-dev run. Programmatic seed_database() callers (app startup,
        # check.py) apply their own mode checks.
        raise SystemExit(
            "Refusing to seed: LIBDESK_DEV is not 1 and "
            f"{BOOTSTRAP_PASSWORD_ENV} is not set to a usable value. "
            "Set LIBDESK_DEV=1 for local demo data (see README), or "
            f"{BOOTSTRAP_PASSWORD_ENV} to seed the catalog with a "
            "bootstrap admin instead of demo accounts."
        )
    try:
        cli_scale = resolve_seed_scale(default="full")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    seed_database(scale=cli_scale)
