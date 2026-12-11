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
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from seed_data import (
    ACTIVE_DUE_OFFSET_DAYS,
    COURSES,
    FULL_COURSES,
    FULL_LIBRARIAN_USERNAMES,
    GENERATED_RETURNED_SPAN_DAYS,
    HOLD_PICKUP_WINDOW_DAYS,
    HOLD_STATUS_MIX,
    LOAN_LENGTH_DAYS,
    LOAN_RENEWAL_EXTENSION_DAYS,
    MAX_ACTIVE_HOLDS_PER_MEMBER,
    MAX_ACTIVE_LOANS_PER_MEMBER,
    RENEWAL_COUNTS,
    SEED_FINE_CAP_DAYS,
    SEED_FINE_GRACE_DAYS,
    SEED_FINE_OVERDUE_SHARE,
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
CREATE INDEX idx_loans_returned_on_due_on ON loans(returned_on, due_on);
CREATE INDEX idx_loans_member_id_returned_on ON loans(member_id, returned_on);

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
    SMALL, which reproduces today's dataset exactly. FULL loads the
    seed_books.jsonl catalog with generated copies, members, dev-mode
    user cohorts (hash-once, dev only), and generated circulation
    (loans/holds/fines, PR-S6) after the canonical core; the seed warns
    unconditionally that Insights scoping (PR-S7) is still outstanding,
    so the one unwired piece is never silent.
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
        # Unconditional (not verbose-gated): every piece of the FULL
        # seed is wired as of PR-S6; Insights is scoped as of PR-S7a and
        # the member-detail surfaces are the one remaining app-side piece
        # (PR-S7b) -- never silently (D-S1-1 lineage, PR-S4b/S5/S6/S7a).
        print(
            f"profile full: seed_books.jsonl catalog "
            f"({len(book_records)} books), generated copies, members "
            f"({scale.members}) and dev-mode users are wired (PR-S5); "
            f"generated loans ({scale.generated_loans}), holds "
            f"({scale.holds_target}) and fines are wired (PR-S6); "
            "Insights renders a labelled scoped slice (PR-S7a); "
            "member-detail ready-to-borrow and recommendations scoping "
            "remains for PR-S7b",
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
        generated_available: list[tuple[int, int]] = []
        generated_copies_by_book: dict[int, list[int]] = defaultdict(list)
        if book_records is not None:
            # Generated copies append after the canonical 90, never
            # overwriting them: available, or lifecycle-unavailable
            # (damaged/lost/withdrawn) stamped like the app's copy
            # lifecycle marks -- seed date + staff username snapshot.
            # PR-S6 flips available generated copies to on_loan/held
            # for generated circulation (below).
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
                    generated_copies_by_book[book_id].append(copy_id)
                    if status == "available":
                        generated_available.append((copy_id, book_id))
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

        # PR-S6 generated circulation (FULL only, Decision 8): loans,
        # holds and fines over GENERATED members (26+) and GENERATED
        # copies only -- the canonical rows above are untouched.
        # Constraint order: available copies first, then at most 5
        # active loans per member, then no two active copies of one
        # title for one member. The three copy pools (active, ready-
        # held, returned-history) are disjoint, so per-copy timelines
        # cannot overlap and returned-loan copies end available.
        # Seeded fine history is FULL-seed demo data only: SMALL and
        # every real database keep starts-empty semantics -- this code
        # runs solely on the fresh FULL rebuild and never assesses a
        # fine against a pre-existing loan.
        gen_overdue_active = 0
        gen_active_members = 0
        fine_rate_cents = 0
        if book_records is not None:
            gen_members = list(range(len(MEMBER_NAMES) + 1, scale.members + 1))
            avail_by_book: dict[int, list[int]] = defaultdict(list)
            for cid, bid in generated_available:
                avail_by_book[bid].append(cid)
            pool = list(generated_available)
            rng.shuffle(pool)
            next_loan_id = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM loans"
            ).fetchone()[0] + 1

            active_gen, used_active = [], set()
            per_member: Counter = Counter()
            member_books: dict[int, set[int]] = defaultdict(set)
            for cid, bid in pool:
                if len(active_gen) == scale.generated_active_loans:
                    break
                for _try in range(25):
                    mid = rng.choice(gen_members)
                    if (per_member[mid] < MAX_ACTIVE_LOANS_PER_MEMBER
                            and bid not in member_books[mid]):
                        break
                else:
                    continue
                length = rng.choice(LOAN_LENGTH_DAYS)
                renewals = rng.choice(RENEWAL_COUNTS)
                due = day + timedelta(
                    days=rng.randint(*ACTIVE_DUE_OFFSET_DAYS))
                borrowed = due - timedelta(
                    days=length + LOAN_RENEWAL_EXTENSION_DAYS * renewals)
                active_gen.append((next_loan_id, cid, mid, _iso(borrowed),
                                   _iso(due), renewals))
                next_loan_id += 1
                used_active.add(cid)
                per_member[mid] += 1
                member_books[mid].add(bid)
            assert len(active_gen) == scale.generated_active_loans
            gen_overdue_active = sum(
                1 for r in active_gen if r[4] < _iso(day))
            gen_active_members = len(per_member)

            gen_books = list(range(len(BOOKS) + 1, len(book_records) + 1))
            hold_rows, ready_gen = [], []
            seen_mb: set[tuple[int, int]] = set()
            active_holds: Counter = Counter()
            ready_used: set[int] = set()
            for status, count in HOLD_STATUS_MIX.items():
                for _n in range(count):
                    for _try in range(100):
                        mid = rng.choice(gen_members)
                        bid = rng.choice(gen_books)
                        if (mid, bid) in seen_mb:
                            continue
                        if status in ("queued", "ready") and (
                            bid in member_books[mid]
                            or active_holds[mid] >= MAX_ACTIVE_HOLDS_PER_MEMBER
                        ):
                            continue
                        copy_id = None
                        if status == "ready":
                            cands = [c for c in avail_by_book[bid]
                                     if c not in used_active
                                     and c not in ready_used]
                            if not cands:
                                continue
                            copy_id = rng.choice(cands)
                        break
                    else:
                        raise AssertionError(f"could not place {status} hold")
                    seen_mb.add((mid, bid))
                    if status in ("queued", "ready"):
                        active_holds[mid] += 1
                    if status == "queued":
                        placed = day - timedelta(days=rng.randint(0, 60))
                        ready_on = expires_on = None
                    elif status == "ready":
                        ready_on = day - timedelta(days=rng.randint(0, 3))
                        expires_on = ready_on + timedelta(
                            days=HOLD_PICKUP_WINDOW_DAYS)
                        placed = ready_on - timedelta(days=rng.randint(1, 14))
                        ready_used.add(copy_id)
                        ready_gen.append((copy_id, _iso(ready_on)))
                    elif status == "fulfilled":
                        placed = day - timedelta(days=rng.randint(60, 400))
                        ready_on = placed + timedelta(days=rng.randint(1, 14))
                        expires_on = ready_on + timedelta(
                            days=HOLD_PICKUP_WINDOW_DAYS)
                        copy_id = rng.choice(generated_copies_by_book[bid])
                    elif status == "expired":
                        expires_on = day - timedelta(days=rng.randint(1, 90))
                        ready_on = expires_on - timedelta(
                            days=HOLD_PICKUP_WINDOW_DAYS)
                        placed = ready_on - timedelta(days=rng.randint(1, 14))
                        copy_id = rng.choice(generated_copies_by_book[bid])
                    else:  # cancelled while queued
                        placed = day - timedelta(days=rng.randint(1, 120))
                        ready_on = expires_on = None
                    hold_rows.append((
                        mid, bid, copy_id, status, _iso(placed),
                        _iso(ready_on) if ready_on else None,
                        _iso(expires_on) if expires_on else None,
                    ))
            assert len(hold_rows) == scale.holds_target
            assert len(hold_rows) == sum(HOLD_STATUS_MIX.values())

            returned_pool = [(cid, bid) for cid, bid in pool
                             if cid not in used_active
                             and cid not in ready_used]
            window_start = day - timedelta(
                days=GENERATED_RETURNED_SPAN_DAYS)
            last_returned: dict[int, date] = {}
            returned_gen = []
            tries = 0
            while len(returned_gen) < scale.generated_returned_loans:
                tries += 1
                assert tries < 20 * scale.generated_returned_loans + 1000
                cid, bid = rng.choice(returned_pool)
                mid = rng.choice(gen_members)
                length = rng.choice(LOAN_LENGTH_DAYS)
                renewals = rng.choice(RENEWAL_COUNTS)
                span = length + LOAN_RENEWAL_EXTENSION_DAYS * renewals
                earliest = window_start
                if cid in last_returned:
                    earliest = max(earliest,
                                   last_returned[cid] + timedelta(days=1))
                if rng.random() < SEED_FINE_OVERDUE_SHARE:
                    late = rng.randint(
                        SEED_FINE_GRACE_DAYS + 1,
                        SEED_FINE_GRACE_DAYS + SEED_FINE_CAP_DAYS)
                    latest = day - timedelta(days=span + late)
                    if earliest > latest:
                        continue
                    borrowed = earliest + timedelta(
                        days=rng.randint(0, (latest - earliest).days))
                    returned = borrowed + timedelta(days=span + late)
                else:
                    latest = day - timedelta(days=1)
                    if earliest > latest:
                        continue
                    borrowed = earliest + timedelta(
                        days=rng.randint(0, (latest - earliest).days))
                    due0 = borrowed + timedelta(days=span)
                    returned = max(
                        borrowed + timedelta(days=1),
                        min(day, due0 + timedelta(days=rng.randint(-7, 3))))
                due = borrowed + timedelta(days=span)
                returned_gen.append((next_loan_id, cid, mid, _iso(borrowed),
                                     _iso(due), _iso(returned), renewals))
                next_loan_id += 1
                last_returned[cid] = returned

            raw_rate = conn.execute(
                "SELECT value FROM settings WHERE key = 'fine_per_day'"
            ).fetchone()[0]
            fine_rate_cents = int((Decimal(raw_rate) * 100).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP))
            assert fine_rate_cents > 0
            fine_gen, tx_gen = [], []
            for lid, _cid, mid, _b, due_s, ret_s, _r in returned_gen:
                billable = ((date.fromisoformat(ret_s)
                             - date.fromisoformat(due_s)).days
                            - SEED_FINE_GRACE_DAYS)
                if billable <= 0:
                    continue
                # The late window above caps billable at the app cap,
                # so assessed == billable * rate holds exactly.
                assert billable <= SEED_FINE_CAP_DAYS
                assessed = billable * fine_rate_cents
                fine_id = len(fine_gen) + 1
                fine_gen.append((fine_id, lid, mid, assessed,
                                 fine_rate_cents, billable, ret_s))
                roll = rng.random()
                if roll < 0.40:
                    kind, amount = "payment", assessed
                elif roll < 0.55:
                    kind, amount = "waiver", assessed
                elif roll < 0.80:
                    kind, amount = "payment", rng.randint(1, assessed - 1)
                elif roll < 0.90:
                    kind, amount = "waiver", rng.randint(1, assessed - 1)
                else:
                    continue
                ret_date = date.fromisoformat(ret_s)
                created = ret_date + timedelta(days=rng.randint(
                    0, min(30, (day - ret_date).days)))
                tx_gen.append((fine_id, kind, amount, _iso(created)))

            conn.executemany(
                "INSERT INTO loans (id, copy_id, member_id, borrowed_on, "
                "due_on, returned_on, renewal_count) "
                "VALUES (?, ?, ?, ?, ?, NULL, ?)",
                active_gen,
            )
            conn.executemany(
                "INSERT INTO loans (id, copy_id, member_id, borrowed_on, "
                "due_on, returned_on, renewal_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                returned_gen,
            )
            # Flips mirror the canonical seed/app UPDATEs: status only,
            # so generated on-loan copies keep NULL stamps exactly like
            # canonical active copies. Held copies carry the Decision 8
            # staff snapshot (ready date + librarian username), which
            # the desk assign path in app.py does not stamp -- seed-only
            # provenance for the demo snapshot.
            conn.executemany(
                "UPDATE copies SET status = 'on_loan' WHERE id = ?",
                [(r[1],) for r in active_gen],
            )
            conn.executemany(
                "UPDATE copies SET status = 'held', status_changed_on = ?, "
                "status_changed_by = ? WHERE id = ?",
                [(ready_iso, generated_staff_username(cid), cid)
                 for cid, ready_iso in ready_gen],
            )
            conn.executemany(
                "INSERT INTO holds (member_id, book_id, copy_id, status, "
                "placed_on, ready_on, expires_on) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                hold_rows,
            )
            conn.executemany(
                "INSERT INTO fines (id, loan_id, member_id, assessed_cents, "
                "rate_cents, billable_days, assessed_on) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                fine_gen,
            )
            conn.executemany(
                "INSERT INTO fine_transactions (fine_id, kind, "
                "amount_cents, created_on) VALUES (?, ?, ?, ?)",
                tx_gen,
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
        # FULL: books/copies from the JSONL + generated copies and
        # members; loans now include PR-S6 generated circulation. The
        # expected overdue count is the generator's computed value
        # from its own active rows -- the SQL count below must agree
        # with it, never with a wished number (Decision 8).
        expected_counts = scale.expected_counts
        if expected_counts is None and book_records is not None:
            expected_counts = {
                "books": len(book_records),
                "copies": len(copy_rows) + generated_copies,
                "members": scale.members,
                "loans": SMALL.canonical_loans + scale.generated_loans,
                "active": (SMALL.canonical_active_loans
                           + scale.generated_active_loans),
                "overdue": SMALL.canonical_overdue_loans + gen_overdue_active,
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
        # the reflexive co-borrowing property). In FULL the generated
        # members without an active loan are exactly those the PR-S6
        # generator did not assign one (computed counter above); SMALL
        # keeps the original zero. Nobody has two copies of one title
        # actively (asserted just below).
        members_without_active = conn.execute(
            """
            SELECT COUNT(*) FROM members m
            WHERE NOT EXISTS (
                SELECT 1 FROM loans l
                WHERE l.member_id = m.id AND l.returned_on IS NULL
            )
            """
        ).fetchone()[0]
        canonical_without_active = conn.execute(
            """
            SELECT COUNT(*) FROM members m
            WHERE m.id <= ? AND NOT EXISTS (
                SELECT 1 FROM loans l
                WHERE l.member_id = m.id AND l.returned_on IS NULL
            )
            """,
            (len(MEMBER_NAMES),),
        ).fetchone()[0]
        assert canonical_without_active == 0
        if book_records is not None:
            assert members_without_active == (
                counts["members"] - len(MEMBER_NAMES) - gen_active_members)
        else:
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

        # PR-S6 FULL invariant battery (Decision 8): set-based SQL over
        # the generated rows. Each check must hold exactly; the seed
        # fails loudly rather than shipping an inconsistent snapshot.
        if book_records is not None:
            _ext = LOAN_RENEWAL_EXTENSION_DAYS
            _grace = SEED_FINE_GRACE_DAYS
            _window = (day - timedelta(
                days=GENERATED_RETURNED_SPAN_DAYS)).isoformat()
            _checks = [
                ("one active loan per copy",
                 "SELECT COUNT(*) FROM (SELECT copy_id FROM loans "
                 "WHERE returned_on IS NULL GROUP BY copy_id "
                 "HAVING COUNT(*) > 1)", (), 0),
                ("at most 5 active loans per member",
                 "SELECT COUNT(*) FROM (SELECT member_id FROM loans "
                 "WHERE returned_on IS NULL GROUP BY member_id "
                 f"HAVING COUNT(*) > {MAX_ACTIVE_LOANS_PER_MEMBER})", (), 0),
                ("generated on_loan iff active loan",
                 "SELECT COUNT(*) FROM copies c WHERE c.id > 90 AND ("
                 "(c.status = 'on_loan' AND NOT EXISTS (SELECT 1 FROM "
                 "loans l WHERE l.copy_id = c.id AND l.returned_on IS NULL)) "
                 "OR (c.status <> 'on_loan' AND EXISTS (SELECT 1 FROM "
                 "loans l WHERE l.copy_id = c.id "
                 "AND l.returned_on IS NULL)))", (), 0),
                ("generated held iff ready hold",
                 "SELECT COUNT(*) FROM copies c WHERE c.id > 90 AND ("
                 "(c.status = 'held' AND NOT EXISTS (SELECT 1 FROM "
                 "holds h WHERE h.copy_id = c.id AND h.status = 'ready')) "
                 "OR (c.status <> 'held' AND EXISTS (SELECT 1 FROM "
                 "holds h WHERE h.copy_id = c.id "
                 "AND h.status = 'ready')))", (), 0),
                ("ready holds == held copies",
                 "SELECT (SELECT COUNT(*) FROM holds WHERE status = 'ready') "
                 "- (SELECT COUNT(*) FROM copies WHERE status = 'held')",
                 (), 0),
                ("lifecycle copies loan/hold-free",
                 "SELECT COUNT(*) FROM copies c WHERE c.id > 90 AND "
                 "c.status IN ('damaged', 'lost', 'withdrawn') AND ("
                 "EXISTS (SELECT 1 FROM loans l WHERE l.copy_id = c.id "
                 "AND l.returned_on IS NULL) OR EXISTS (SELECT 1 FROM "
                 "holds h WHERE h.copy_id = c.id "
                 "AND h.status = 'ready'))", (), 0),
                ("lifecycle/held stamps present",
                 "SELECT COUNT(*) FROM copies WHERE id > 90 AND "
                 "status IN ('damaged', 'lost', 'withdrawn', 'held') AND "
                 "(status_changed_on IS NULL "
                 "OR status_changed_by IS NULL)", (), 0),
                ("generated available/on_loan stamps NULL",
                 "SELECT COUNT(*) FROM copies WHERE id > 90 AND "
                 "status IN ('available', 'on_loan') AND "
                 "(status_changed_on IS NOT NULL "
                 "OR status_changed_by IS NOT NULL)", (), 0),
                ("canonical copies untouched",
                 "SELECT COUNT(*) FROM copies WHERE id <= 90 AND "
                 "(status NOT IN ('available', 'on_loan') "
                 "OR status_changed_on IS NOT NULL "
                 "OR status_changed_by IS NOT NULL)", (), 0),
                ("generated loan dates ordered and in window",
                 "SELECT COUNT(*) FROM loans WHERE member_id > 25 AND "
                 "(due_on <= borrowed_on OR (returned_on IS NOT NULL AND "
                 "(returned_on <= borrowed_on OR returned_on > ? "
                 "OR borrowed_on < ?)))",
                 (_iso(day), _window), 0),
                ("renewal arithmetic consistent",
                 "SELECT COUNT(*) FROM loans WHERE member_id > 25 AND "
                 "(renewal_count NOT BETWEEN 0 AND 2 OR "
                 "CAST(julianday(due_on) - julianday(borrowed_on) "
                 f"AS INTEGER) - {_ext} * renewal_count NOT IN (7, 14, 21))",
                 (), 0),
                ("generated per-copy timelines never overlap",
                 "SELECT COUNT(*) FROM (SELECT borrowed_on, LAG("
                 "COALESCE(returned_on, due_on)) OVER (PARTITION BY "
                 "copy_id ORDER BY borrowed_on, id) AS prev_end "
                 "FROM loans WHERE member_id > 25) "
                 "WHERE prev_end IS NOT NULL AND borrowed_on < prev_end",
                 (), 0),
                ("ready hold shape and pickup window",
                 "SELECT COUNT(*) FROM holds WHERE status = 'ready' AND "
                 "(copy_id IS NULL OR ready_on IS NULL OR expires_on IS NULL "
                 "OR CAST(julianday(expires_on) - julianday(ready_on) "
                 "AS INTEGER) != 7 OR placed_on > ready_on "
                 "OR expires_on < ?)", (_iso(day),), 0),
                ("queued holds carry no copy",
                 "SELECT COUNT(*) FROM holds WHERE status = 'queued' AND "
                 "(copy_id IS NOT NULL OR ready_on IS NOT NULL "
                 "OR expires_on IS NOT NULL)", (), 0),
                ("historical hold dates ordered",
                 "SELECT COUNT(*) FROM holds WHERE status IN "
                 "('fulfilled', 'expired') AND (ready_on IS NULL "
                 "OR expires_on IS NULL OR placed_on > ready_on "
                 "OR CAST(julianday(expires_on) - julianday(ready_on) "
                 "AS INTEGER) != 7)", (), 0),
                ("expired holds ended before seed day",
                 "SELECT COUNT(*) FROM holds WHERE status = 'expired' "
                 "AND expires_on >= ?", (_iso(day),), 0),
                ("at most 3 active holds per member",
                 "SELECT COUNT(*) FROM (SELECT member_id FROM holds "
                 "WHERE status IN ('queued', 'ready') GROUP BY member_id "
                 f"HAVING COUNT(*) > {MAX_ACTIVE_HOLDS_PER_MEMBER})", (), 0),
                ("no duplicate active hold per member/title",
                 "SELECT COUNT(*) FROM (SELECT member_id, book_id "
                 "FROM holds WHERE status IN ('queued', 'ready') "
                 "GROUP BY member_id, book_id HAVING COUNT(*) > 1)", (), 0),
                ("holds total and generated members only",
                 "SELECT (SELECT COUNT(*) FROM holds) "
                 "+ (SELECT COUNT(*) FROM holds WHERE member_id <= 25)",
                 (), scale.holds_target),
                ("fines count == computed returned-overdue",
                 "SELECT (SELECT COUNT(*) FROM fines) - "
                 "(SELECT COUNT(*) FROM loans WHERE member_id > 25 "
                 "AND returned_on IS NOT NULL "
                 "AND CAST(julianday(returned_on) - julianday(due_on) "
                 f"AS INTEGER) > {_grace})", (), 0),
                ("fines only on generated returned-overdue loans",
                 "SELECT COUNT(*) FROM fines f JOIN loans l "
                 "ON l.id = f.loan_id WHERE l.member_id <= 25 "
                 "OR l.returned_on IS NULL OR CAST(julianday(l.returned_on) "
                 f"- julianday(l.due_on) AS INTEGER) <= {_grace}", (), 0),
                ("fine arithmetic matches loan rows",
                 "SELECT COUNT(*) FROM fines f JOIN loans l "
                 "ON l.id = f.loan_id WHERE f.billable_days != "
                 "CAST(julianday(l.returned_on) - julianday(l.due_on) "
                 f"AS INTEGER) - {_grace} OR f.assessed_cents != "
                 "f.billable_days * f.rate_cents OR f.rate_cents != ? "
                 "OR f.member_id != l.member_id "
                 "OR f.assessed_on != l.returned_on",
                 (fine_rate_cents,), 0),
                ("fine payments+waivers bounded by assessed",
                 "SELECT COUNT(*) FROM (SELECT f.id FROM fines f "
                 "LEFT JOIN fine_transactions t ON t.fine_id = f.id "
                 "GROUP BY f.id HAVING COALESCE(SUM(t.amount_cents), 0) "
                 "> f.assessed_cents)", (), 0),
                ("fine transactions dated within assessed..seed day",
                 "SELECT COUNT(*) FROM fine_transactions t JOIN fines f "
                 "ON f.id = t.fine_id WHERE t.created_on < f.assessed_on "
                 "OR t.created_on > ?", (_iso(day),), 0),
            ]
            for _label, _sql, _params, _expected in _checks:
                _got = conn.execute(_sql, _params).fetchone()[0]
                assert _got == _expected, (_label, _got, _expected)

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
