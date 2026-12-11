"""Shared seed constants for LibDesk (PR-S1, massive seed campaign).

Home for seed profiles (Decision 2), the category taxonomy (Decision
3, defined once here for PR-S4a to import), name pools/generators
(Decisions 4-5), distribution tables (Decisions 3/8, for PR-S4b/S6),
and the offline seed_books.jsonl loader+validator. Stdlib-only at
import. SMALL is used explicitly by check.py/Vercel/app auto-seed;
FULL wiring lands in PR-S4b/S5/S6 (D-S1-1 in the campaign log).
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

PROFILE_ENV = "LIBDESK_SEED_PROFILE"
SEED_RNG_SEED = 20261124


@dataclass(frozen=True)
class SeedScale:
    """One seed profile's target shape (Decision 2)."""

    name: str
    books_target: int
    copies_target: int | None  # exact for SMALL; derived for FULL (S4b)
    members: int
    canonical_active_loans: int = 28
    canonical_returned_loans: int = 12
    canonical_overdue_loans: int = 12
    generated_active_loans: int = 0
    generated_returned_loans: int = 0
    holds_target: int = 0
    student_users: int = 0
    librarian_users: int = 0
    admin_users: int = 0

    @property
    def canonical_loans(self) -> int:
        return self.canonical_active_loans + self.canonical_returned_loans

    @property
    def generated_loans(self) -> int:
        return self.generated_active_loans + self.generated_returned_loans

    @property
    def total_loans_target(self) -> int:
        return self.canonical_loans + self.generated_loans

    @property
    def total_users(self) -> int:
        return self.student_users + self.librarian_users + self.admin_users

    @property
    def expected_counts(self) -> dict | None:
        """Exact SMALL expectation table (Decision 11); FULL derives later."""
        if self.name != "small":
            return None
        return {
            "books": self.books_target,
            "copies": self.copies_target,
            "members": self.members,
            "loans": self.canonical_loans,
            "active": self.canonical_active_loans,
            "overdue": self.canonical_overdue_loans,
        }


SMALL = SeedScale(
    name="small",
    books_target=40,
    copies_target=90,
    members=25,
    holds_target=0,
    student_users=1,
    librarian_users=1,
    admin_users=0,
)

FULL = SeedScale(
    name="full",
    books_target=10000,
    copies_target=None,  # ~2.2x the real book count, derived in PR-S4b
    members=1500,
    generated_active_loans=4000,
    generated_returned_loans=12000,
    holds_target=900,
    student_users=1500,
    librarian_users=25,
    admin_users=3,
)

_SCALES = {SMALL.name: SMALL, FULL.name: FULL}


def scale_from_name(name: str) -> SeedScale:
    key = str(name).strip().lower()
    if key not in _SCALES:
        raise ValueError(
            f"unknown {PROFILE_ENV} profile {name!r}: expected 'small' or 'full'"
        )
    return _SCALES[key]


def resolve_seed_scale(scale=None, *, environ=None, default: str = "full") -> SeedScale:
    """Explicit scale wins, then $LIBDESK_SEED_PROFILE, then *default*.

    Empty env value counts as unset (campaign log decision D-S1-2).
    The CLI passes ``default="full"`` (Decision 2); programmatic
    ``seed_database`` callers default to SMALL.
    """
    if scale is not None:
        return scale if isinstance(scale, SeedScale) else scale_from_name(str(scale))
    env = os.environ if environ is None else environ
    raw = env.get(PROFILE_ENV)
    if raw is None or str(raw).strip() == "":
        return scale_from_name(default)
    return scale_from_name(str(raw))


# Canonical-core courses (SMALL) plus the Decision 4 additions (FULL).
COURSES = (
    "BS Computer Science",
    "BS Information Technology",
    "BS Information Systems",
    "BS Data Science",
)
FULL_COURSES = COURSES + (
    "BS Computer Engineering",
    "BS Statistics",
    "BS Mathematics",
    "BA English",
    "BEd Elementary",
    "BEd Secondary",
    "BS Criminology",
    "Associate in Computer Technology",
)

# Category taxonomy (Decision 3 minimum list, 102 categories): the
# single shared constant PR-S4a's fetch script imports. Do not
# duplicate this list anywhere else.
CATEGORIES = (
    # 000s
    "Computer Science", "Information Science", "Library Science",
    "Reference & Encyclopedias", "Journalism & Publishing",
    "Books & Reading", "General Knowledge & Miscellany",
    # 100s
    "Philosophy", "Ethics", "Logic", "Psychology", "Mind & Cognition",
    "Aesthetics", "Self-Help & Personal Development",
    "Religion & Spirituality", "Christianity & Bible", "World Religions",
    "Mythology & Folklore",
    # 300s
    "Sociology", "Politics & Government", "International Relations",
    "Economics", "Business, Management & Marketing",
    "Finance & Accounting", "Law", "Criminology", "Education",
    "Social Welfare", "Military Science",
    # 400s
    "Linguistics", "English Language & Grammar", "Foreign Languages",
    "Rhetoric & Composition", "Writing & Communication",
    "Translation Studies",
    # 500s
    "Mathematics", "Discrete Mathematics", "Statistics & Probability",
    "Physics", "Chemistry", "Biology & Life Sciences",
    "Genetics & Evolution", "Earth Science", "Astronomy",
    "Environment & Nature", "Popular Science",
    # 600s
    "Engineering", "Programming & Software Development", "Biotechnology",
    "Medicine & Health", "Nursing & Public Health", "Agriculture",
    "Food, Cooking & Nutrition", "Technology & Inventions",
    "Transportation",
    # 700s
    "Art & Illustration", "Architecture", "Photography", "Music",
    "Film & Media Arts", "Performing Arts & Theatre", "Design",
    "Sports, Games & Recreation", "Gardening, Crafts & Hobbies",
    # 800s
    "Literature — American", "Literature — British",
    "Literature — European", "Literature — Asian",
    "Literature — Philippine & Southeast Asian", "Classic Literature",
    "Poetry", "Drama", "Short Stories",
    "Essays, Letters & Criticism", "Humor & Satire", "Literary Fiction",
    # 900s
    "World History", "Philippine History & Culture", "Asian History",
    "European History", "American History", "Geography & Travel",
    "Biography & Memoir", "Military History",
    "Archaeology & Antiquities", "Local History & Genealogy",
    # Fiction genres (shelving category wins over Dewey when both fit)
    "Mystery & Detective", "Science Fiction", "Fantasy", "Horror",
    "Romance", "Thriller & Suspense", "Historical Fiction",
    "Adventure Fiction", "War & Spy Fiction", "Young Adult Fiction",
    "Children's Literature", "Comics & Graphic Novels",
    # Cross-cutting
    "Study Skills & Learning", "Careers & Work", "Parenting & Family",
    "Language Arts & Readers",
)

# Distribution tables for PR-S4b/PR-S6 (data only in PR-S1; SMALL
# seeding keeps today's fixed shapes and never reads these).
COPY_COUNT_WEIGHTS = {1: 30, 2: 30, 3: 25, 4: 10, 5: 5}  # Decision 3, sums to 100
COPY_LIFECYCLE_SHARES = {"damaged": 0.03, "lost": 0.02, "withdrawn": 0.03}

# FULL librarian usernames (Decision 5; user ROWS land in PR-S5). In
# PR-S4b they exist only as deterministic status_changed_by stamp
# strings on generated lifecycle-unavailable copies.
FULL_LIBRARIAN_USERNAMES = ("librarian",) + tuple(
    f"librarian{n:02d}" for n in range(2, 26)
)


def _spec_bucket(spec: str, ident: int, modulus: int) -> int:
    payload = f"libdesk-{spec}:{SEED_RNG_SEED}:{ident}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8]) % modulus


def generated_copy_count(book_id: int) -> int:
    """Deterministic 1-5 copies for a generated (non-canonical) book.

    Spec bucket over COPY_COUNT_WEIGHTS; check.py re-derives the same
    buckets independently from the weight table (Decision 11)."""
    bucket = _spec_bucket("s4b-copies", book_id, 100)
    edge = 0
    for count in sorted(COPY_COUNT_WEIGHTS):
        edge += COPY_COUNT_WEIGHTS[count]
        if bucket < edge:
            return count
    return max(COPY_COUNT_WEIGHTS)


def generated_copy_status(copy_id: int) -> str:
    """available, or a lifecycle status at COPY_LIFECYCLE_SHARES."""
    bucket = _spec_bucket("s4b-status", copy_id, 1000)
    edge = 0
    for status, share in COPY_LIFECYCLE_SHARES.items():
        edge += round(share * 1000)
        if bucket < edge:
            return status
    return "available"


def generated_staff_username(copy_id: int) -> str:
    """Deterministic FULL librarian username stamp for a copy."""
    spot = _spec_bucket("s4b-staff", copy_id, len(FULL_LIBRARIAN_USERNAMES))
    return FULL_LIBRARIAN_USERNAMES[spot]
LOAN_LENGTH_DAYS = (7, 14, 21)
RENEWAL_COUNTS = (0, 1, 2)
ACTIVE_DUE_OFFSET_DAYS = (-40, 21)  # inclusive window (Decision 8)
GENERATED_RETURNED_SPAN_DAYS = 365 * 3

# PR-S6 circulation generation (Decision 8). A renewal extends due_on by
# the default_loan_days setting (14 on a fresh seed DB), mirroring
# app.py renew_loan, so due = borrowed + length + 14 * renewal_count.
# Fine grace/cap mirror app.py FINE_GRACE_DAYS / FINE_CAP_DAYS and the
# hold caps mirror MAX_ACTIVE_HOLDS / HOLD_PICKUP_DAYS (check.py asserts
# every mirror against the app constants). The fine RATE is not a
# constant here: the seeder reads fine_per_day from settings.
LOAN_RENEWAL_EXTENSION_DAYS = 14
SEED_FINE_GRACE_DAYS = 3
SEED_FINE_CAP_DAYS = 10
SEED_FINE_OVERDUE_SHARE = 0.125  # returned loans 4-13d late (billable 1-10)
HOLD_STATUS_MIX = {
    "queued": 270, "ready": 90, "fulfilled": 270, "expired": 135,
    "cancelled": 135,
}  # sums to FULL.holds_target (900)
MAX_ACTIVE_LOANS_PER_MEMBER = 5
MAX_ACTIVE_HOLDS_PER_MEMBER = 3
HOLD_PICKUP_WINDOW_DAYS = 7

# Name pools (Decisions 4-5): Filipino/Spanish/English/international
# mix matching the existing roster. Generators only in PR-S1; FULL
# member/user wiring is PR-S5.
GIVEN_NAMES = (
    "Alicia", "Benjie", "Carla", "Daniel", "Elena", "Farah", "Gabriel",
    "Hannah", "Ian", "Jasmine", "Kevin", "Liza", "Marco", "Nadine",
    "Oscar", "Patricia", "Queenie", "Rafael", "Sofia", "Paolo",
    "Trisha", "Ulysses", "Vanessa", "Wilfredo", "Xenia", "Jose",
    "Maria", "Ana", "Juan", "Rosa", "Pedro", "Grace", "Angel", "Mae",
    "Joy", "Mark", "Paul", "Anne", "Mary", "John", "James", "Robert",
    "Michael", "William", "David", "Richard", "Joseph", "Thomas",
    "Charles", "Christopher", "Matthew", "Anthony", "Donald",
    "Steven", "Andrew", "Kenneth", "Joshua", "Brian", "George",
    "Edward", "Ronald", "Timothy", "Jason", "Jeffrey", "Ryan",
    "Jacob", "Gary", "Nicholas", "Eric", "Jonathan", "Stephen",
    "Larry", "Justin", "Scott", "Brandon", "Benjamin", "Samuel",
    "Gregory", "Alexander", "Patrick", "Frank", "Raymond", "Jack",
    "Dennis", "Jerry", "Tyler", "Aaron", "Nathan", "Adam", "Henry",
    "Douglas", "Zachary", "Peter", "Kyle", "Noah", "Ethan", "Jeremy",
    "Walter", "Priya", "Kenji", "Fatima", "Ahmed", "Yuki", "Hiroshi",
    "Aiko", "Mei", "Wei", "Arjun", "Ananya", "Rohan", "Vikram",
    "Sandra", "Roberto", "Lucia", "Carmen", "Miguel", "Isabella",
    "Mateo", "Valentina", "Santiago", "Leon", "Hugo", "Diego",
    "Fernando", "Alejandro", "Ricardo", "Eduardo", "Francisco",
    "Christian", "Sarah", "Emily", "Jessica", "Ashley", "Amanda",
)

FAMILY_NAMES = (
    'Ramos', 'Dela Cruz', 'Garcia', 'Mendoza', 'Torres', 'Flores',
    'Reyes', 'Bautista', 'Ocampo', 'Aguilar', 'Dela Rosa', 'Santiago',
    'Fernandez', 'Gonzales', 'Dela Peña', 'Pascual', 'Corpuz', 'Manalo',
    'Marquez', 'Del Rosario', 'Domingo', 'Santos', 'Aquino', 'Navarro',
    'Salazar', 'Mercado', 'Velasco', 'Villanueva', 'Castillo', 'Dizon',
    'Ong', 'Robles', 'Perez', 'Lucero', 'Padilla', 'Lim',
    'Lopez', 'Hernandez', 'Gutierrez', 'De Guzman', 'Diaz', 'Tomas',
    'Romero', 'Cruz', 'Smith', 'Johnson', 'Williams', 'Brown',
    'Jones', 'Miller', 'Davis', 'Wilson', 'Moore', 'Taylor',
    'Anderson', 'Thomas', 'Jackson', 'White', 'Harris', 'Martin',
    'Thompson', 'Martinez', 'Robinson', 'Clark', 'Rodriguez', 'Lewis',
    'Lee', 'Walker', 'Hall', 'Allen', 'Young', 'King',
    'Wright', 'Hill', 'Scott', 'Green', 'Adams', 'Baker',
    'Nelson', 'Carter', 'Mitchell', 'Roberts', 'Turner', 'Phillips',
    'Campbell', 'Parker', 'Evans', 'Edwards', 'Collins', 'Stewart',
    'Sanchez', 'Morris', 'Rogers', 'Reed', 'Cook', 'Morgan',
    'Bell', 'Murphy', 'Bailey', 'Rivera', 'Cooper', 'Richardson',
    'Cox', 'Howard', 'Ward', 'Peterson', 'Gray', 'Ramirez',
    'James', 'Watson', 'Brooks', 'Kelly', 'Sanders', 'Price',
    'Barnes', 'Ross', 'Henderson', 'Coleman', 'Jenkins', 'Perry',
    'Powell', 'Long', 'Patterson', 'Hughes', 'Washington', 'Butler',
    'Simmons', 'Foster', 'Bryant', 'Alexander', 'Russell', 'Griffin',
    'Hayes', 'Myers', 'Ford', 'Hamilton', 'Graham', 'Sullivan',
    'Wallace', 'Woods', 'Cole', 'West', 'Jordan', 'Owens',
    'Reynolds', 'Fisher', 'Ellis', 'Harrison', 'Gibson', 'McDonald',
    'Marshall', 'Ortiz', 'Gomez', 'Murray', 'Freeman', 'Wells',
    'Webb', 'Simpson', 'Stevens', 'Tucker', 'Porter', 'Hunter',
    'Hicks', 'Crawford', 'Henry', 'Boyd', 'Mason', 'Morales',
    'Kennedy', 'Warren', 'Dixon', 'Burns', 'Gordon', 'Shaw',
    'Holmes', 'Rice', 'Robertson', 'Hunt', 'Black', 'Daniels',
    'Palmer', 'Mills', 'Nichols', 'Grant', 'Knight', 'Ferguson',
    'Rose', 'Stone', 'Hawkins', 'Dunn', 'Perkins', 'Hudson',
    'Spencer', 'Gardner', 'Stephens', 'Payne', 'Pierce', 'Berry',
    'Matthews', 'Arnold', 'Wagner', 'Willis', 'Ray', 'Watkins',
    'Olson', 'Carroll', 'Duncan', 'Snyder', 'Hart', 'Cunningham',
    'Bradley', 'Lane', 'Andrews', 'Harper', 'Fox', 'Riley',
    'Armstrong', 'Carpenter', 'Weaver', 'Greene', 'Blackburn', 'Alvarado',
    'Jimenez',
)

def sample_names(count: int, rng: random.Random, *, exclude=(),
                 middle_initial_share: float = 0.25) -> list[str]:
    """Sample *count* unique names without replacement (some rendered
    "First M. Lastname"); *exclude* pairs are never sampled."""
    if count < 0:
        raise ValueError("count must be >= 0")

    def unrendered(name) -> str:
        tokens = str(name).split()
        if len(tokens) >= 3 and re.fullmatch(r"[A-Z]\.", tokens[1]):
            del tokens[1]  # "First M. Last" excludes the (First, Last) pair
        return " ".join(tokens)

    excluded = {unrendered(entry) for entry in exclude}
    pairs = [
        (given, family)
        for given in GIVEN_NAMES
        for family in FAMILY_NAMES
        if f"{given} {family}" not in excluded
    ]
    if count > len(pairs):
        raise ValueError(f"cannot sample {count} unique names from {len(pairs)} pairs")
    names = []
    for given, family in rng.sample(pairs, count):
        if rng.random() < middle_initial_share:
            names.append(f"{given} {rng.choice('ABCDEFGHIJKLMNOPQRSTUVWXYZ')}. {family}")
        else:
            names.append(f"{given} {family}")
    return names


def generate_member_names(count: int, rng: random.Random, *, exclude=()) -> list[str]:
    """Generated member names for PR-S5 (not wired in PR-S1)."""
    return sample_names(count, rng, exclude=exclude, middle_initial_share=0.25)


def generate_staff_names(count: int, rng: random.Random, *, exclude=()) -> list[str]:
    """Generated librarian/admin display names for PR-S5."""
    return sample_names(count, rng, exclude=exclude, middle_initial_share=0.0)


def dev_password_hash(password: str, cache: dict) -> str:
    """PBKDF2 hash cached per password. DEV-SEED ONLY (Decision 5
    hash-once): demo cohorts share one hash per distinct password;
    UI-created accounts and the env bootstrap always get a fresh
    full-cost hash -- never use this for real accounts."""
    if password not in cache:
        from werkzeug.security import generate_password_hash

        cache[password] = generate_password_hash(password, method="pbkdf2:sha256")
    return cache[password]


class SeedBookError(ValueError):
    """A seed_books record or file violates the loader/validator schema."""


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return decomposed.encode("ascii", "ignore").decode("ascii")


def primary_surname(author: str) -> str:
    """Surname key of the primary author, same for "Last, First" and
    "First ... Last" forms: the surname part's last token, suffix-
    stripped (so "Van Dalen, Dirk" and "Dirk van Dalen" key alike)."""
    folded = _fold(str(author).strip())
    surname_part = folded.split(",", 1)[0] if "," in folded else folded
    tokens = [t.strip(" .-").lower() for t in surname_part.split()]
    tokens = [t for t in tokens if t]
    while tokens and tokens[-1] in {"jr", "sr", "ii", "iii", "iv"}:
        tokens.pop()
    return tokens[-1] if tokens else ""


def title_key(title: str) -> str:
    folded = re.sub(r"[^a-z0-9 ]", " ", _fold(str(title)).lower())
    words = folded.split()
    if words and words[0] in {"the", "a", "an"}:
        words = words[1:]
    return " ".join(words)


def work_key(title: str, author: str) -> tuple[str, str]:
    return (title_key(title), primary_surname(author))


def _isbn13_check_digit(first12: str) -> str:
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(first12))
    return str((10 - total % 10) % 10)


def normalize_isbn13(value) -> str | None:
    """Normalize ISBN-10/13 to checksum-valid ISBN-13; None passes
    through, anything malformed raises (never fabricate, Decision 3)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise SeedBookError(f"isbn13 must be a string or null, got {type(value).__name__}")
    compact = re.sub(r"[-\s]", "", value).upper()
    if len(compact) == 10:
        body, check = compact[:9], compact[9]
        if not body.isdigit() or not (check.isdigit() or check == "X"):
            raise SeedBookError(f"malformed ISBN-10 {value!r}")
        total = sum(int(d) * (10 - i) for i, d in enumerate(body))
        expected = (11 - total % 11) % 11
        if check != ("X" if expected == 10 else str(expected)):
            raise SeedBookError(f"ISBN-10 checksum invalid: {value!r}")
        base = "978" + body
        return base + _isbn13_check_digit(base)
    if len(compact) == 13 and compact.isdigit():
        if _isbn13_check_digit(compact[:12]) != compact[12]:
            raise SeedBookError(f"ISBN-13 checksum invalid: {value!r}")
        return compact
    raise SeedBookError(f"malformed ISBN {value!r}: expected 10 or 13 digits")


_REQUIRED_FIELDS = ("title", "author", "category", "source", "source_id")
_BOOK_SOURCES = {"open_library", "project_gutenberg", "canonical"}


def load_seed_books(path) -> list[dict]:
    """Parse seed_books.jsonl (schema/types only; semantics are in
    validate_seed_books). Missing isbn13 defaults to None."""
    records = []
    for lineno, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SeedBookError(f"{path}:{lineno}: invalid JSON ({exc.msg})") from exc
        if not isinstance(obj, dict):
            raise SeedBookError(f"{path}:{lineno}: record must be a JSON object")
        for field in _REQUIRED_FIELDS:
            if field not in obj:
                raise SeedBookError(f"{path}:{lineno}: missing {field}")
        obj.setdefault("isbn13", None)
        for field in _REQUIRED_FIELDS:
            if not isinstance(obj[field], str):
                raise SeedBookError(f"{path}:{lineno}: {field} must be a string")
        if obj["isbn13"] is not None and not isinstance(obj["isbn13"], str):
            raise SeedBookError(f"{path}:{lineno}: isbn13 must be a string or null")
        records.append(obj)
    return records


def _canonical_work_keys(canonical) -> set[tuple[str, str]]:
    keys = set()
    for entry in canonical:
        if isinstance(entry, dict):
            title, author = entry.get("title", ""), entry.get("author", "")
        else:
            title, author = entry[0], entry[1]
        keys.add(work_key(str(title), str(author)))
    return keys


def validate_seed_books(records, *, canonical=(), categories=CATEGORIES,
                        min_per_category: int = 25, max_share: float = 0.08,
                        min_categories: int = 90,
                        min_isbn_share: float | None = None) -> list[str]:
    """Offline validation returning error strings. Bounds are
    parameterized (real dataset: >=25/category, <=8%, >=90 categories)."""
    errors: list[str] = []
    known = set(categories)
    canonical_keys = _canonical_work_keys(canonical)
    counts: Counter = Counter()
    seen_keys: dict[tuple[str, str], int] = {}
    seen_isbns: dict[str, int] = {}
    seen_source_ids: dict[str, int] = {}
    isbn_holders = 0

    for idx, rec in enumerate(records, 1):
        label = f"record {idx}"
        title = rec.get("title") if isinstance(rec, dict) else None
        author = rec.get("author") if isinstance(rec, dict) else None
        category = rec.get("category") if isinstance(rec, dict) else None
        source = rec.get("source") if isinstance(rec, dict) else None
        source_id = rec.get("source_id") if isinstance(rec, dict) else None
        for field, value in (("title", title), ("author", author),
                             ("category", category), ("source", source),
                             ("source_id", source_id)):
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{label}: missing {field}")
        if isinstance(category, str) and category.strip():
            if category not in known:
                errors.append(f"{label}: unknown category {category!r}")
            else:
                counts[category] += 1
        if isinstance(source, str) and source not in _BOOK_SOURCES:
            errors.append(f"{label}: unknown source {source!r}")
        if isinstance(source_id, str) and source_id.strip():
            gut = re.fullmatch(r"GUT-\d+", source_id)
            ol = re.fullmatch(r"(?:/works/)?OL\d+W", source_id)
            if source == "project_gutenberg" and not gut:
                errors.append(f"{label}: source_id {source_id!r} must match GUT-<id>")
            if source == "open_library" and not ol:
                errors.append(f"{label}: source_id {source_id!r} must be an OL work key")
            if gut and source not in ("project_gutenberg", "canonical"):
                errors.append(f"{label}: GUT source_id with source {source!r}")
            if ol and source not in ("open_library", "canonical"):
                errors.append(f"{label}: OL source_id with source {source!r}")
            # Normalize the dedupe key: "OL3W" and "/works/OL3W" are
            # the same work (sol-loop S2-1).
            sid_key = source_id.strip()
            if sid_key.startswith("/works/"):
                sid_key = sid_key[len("/works/"):]
            if sid_key in seen_source_ids:
                errors.append(f"{label}: duplicate source_id {source_id!r}")
            else:
                seen_source_ids[sid_key] = idx
        raw_isbn = rec.get("isbn13") if isinstance(rec, dict) else None
        if raw_isbn is not None:
            isbn_holders += 1
            try:
                normalized = normalize_isbn13(raw_isbn)
            except SeedBookError as exc:
                errors.append(f"{label}: {exc}")
            else:
                if normalized in seen_isbns:
                    errors.append(f"{label}: duplicate isbn13 {normalized}")
                else:
                    seen_isbns[normalized] = idx
        if isinstance(title, str) and isinstance(author, str) and title.strip() and author.strip():
            key = work_key(title, author)
            if key in seen_keys:
                errors.append(f"{label}: duplicate (title, surname) {key!r}")
            elif key in canonical_keys:
                errors.append(f"{label}: duplicates canonical book {key!r}")
            else:
                seen_keys[key] = idx

    total = len(records)
    if total == 0:
        errors.append("no records: seed book dataset is empty")
    if total:
        if len(counts) < min_categories:
            errors.append(
                f"only {len(counts)} categories present (minimum {min_categories})"
            )
        for category, count in sorted(counts.items()):
            if count < min_per_category:
                errors.append(
                    f"category {category!r} has {count} books (minimum {min_per_category})"
                )
            if count / total > max_share:
                errors.append(
                    f"category {category!r} has {count}/{total} books "
                    f"({count / total:.1%} exceeds {max_share:.0%} max share)"
                )
        if min_isbn_share is not None and isbn_holders / total < min_isbn_share:
            errors.append(
                f"real ISBN-13 share {isbn_holders}/{total} below minimum {min_isbn_share:.0%}"
            )
    return errors
