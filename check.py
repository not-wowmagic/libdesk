"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

import app as app_module
import libdesk_math as dm
import seed
from reports import (
    BONUS_JOIN_SQL,
    LOANS_PER_MEMBER_SQL,
    OVERDUE_SQL,
    OVERDUE_SUMMARY_SQL,
    TOP_FIVE_SQL,
    ZERO_AVAILABLE_SQL,
)

# Hand-computed from the deterministic seed:
#   M01 and M02 both hold B01.
#   M02 and M03 both hold B11.
#   M01 and M03 share no active title.
# Therefore R(1,2)=1, R(2,3)=1, and R(1,3)=0.
EXPECTED_PROPERTIES = {
    "reflexive": True,
    "symmetric": True,
    "transitive": False,
}
HAND_COMPUTED_TRANSITIVE_WITNESS = (1, 2, 3)

passed = 0
failed = 0


def record(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name}")
    if detail:
        print(f"       {detail}")
    if ok:
        passed += 1
    else:
        failed += 1


def run_test(name: str, function) -> None:
    try:
        ok, detail = function()
    except Exception as exc:  # keep going so every test gets a line
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    record(name, ok, detail)


def main() -> int:
    global passed, failed

    print("LibDesk acceptance checks")
    print("=" * 72)

    with tempfile.TemporaryDirectory(prefix="libdesk-check-") as temp_dir:
        db_path = Path(temp_dir) / "check.db"
        seed.seed_database(db_path, verbose=False)

        app_module.app.config.update(
            TESTING=True,
            DB_PATH=str(db_path),
            SECRET_KEY="libdesk-check-secret",
        )
        client = app_module.app.test_client()

        conn = sqlite3.connect(db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")

        seed_counts = {
            row[0]: row[1]
            for row in conn.execute(
                """
                SELECT 'books', COUNT(*) FROM books
                UNION ALL SELECT 'copies', COUNT(*) FROM copies
                UNION ALL SELECT 'members', COUNT(*) FROM members
                UNION ALL SELECT 'loans', COUNT(*) FROM loans
                UNION ALL SELECT 'active', COUNT(*)
                    FROM loans WHERE returned_on IS NULL
                UNION ALL SELECT 'overdue', COUNT(*)
                    FROM loans
                    WHERE returned_on IS NULL
                      AND due_on < date('now', 'localtime')
                """
            )
        }
        expected_seed_counts = {
            "books": 40,
            "copies": 90,
            "members": 25,
            "loans": 40,
            "active": 28,
            "overdue": 12,
        }
        record(
            "seed counts match the brief",
            seed_counts == expected_seed_counts,
            f"actual={seed_counts}",
        )
        print()

        member_ids = [row[0] for row in conn.execute("SELECT id FROM members ORDER BY id")]
        book_ids = [row[0] for row in conn.execute("SELECT id FROM books ORDER BY id")]
        copy_ids = [row[0] for row in conn.execute("SELECT id FROM copies ORDER BY id")]

        # ------------------------------------------------------------------
        # Sets
        # ------------------------------------------------------------------
        def test_sets():
            mismatches = []
            example = ""
            for book_id in book_ids:
                owned, on_loan, available = dm.available_copies(conn, book_id)
                sql_available = {
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM copies "
                        "WHERE book_id = ? AND status = 'available'",
                        (book_id,),
                    )
                }
                sql_count = conn.execute(
                    "SELECT COUNT(*) FROM copies "
                    "WHERE book_id = ? AND status = 'available'",
                    (book_id,),
                ).fetchone()[0]
                if not (
                    on_loan <= owned
                    and available == owned - on_loan
                    and available == sql_available
                    and len(available) == sql_count
                ):
                    mismatches.append(book_id)
                if book_id == 3:
                    example = (
                        f"B03: |O|={len(owned)}, |L|={len(on_loan)}, "
                        f"|A|={len(available)}, SQL count={sql_count}"
                    )
            return (
                not mismatches,
                (example or "no example") if not mismatches
                else f"titles with mismatches: {mismatches}",
            )

        # ------------------------------------------------------------------
        # Cartesian product
        # ------------------------------------------------------------------
        def test_cartesian():
            pairs = dm.candidate_pairs(conn)
            active = {
                (row[0], row[1])
                for row in conn.execute(
                    """
                    SELECT DISTINCT l.member_id, c.book_id
                    FROM loans l
                    JOIN copies c ON c.id = l.copy_id
                    WHERE l.returned_on IS NULL
                    """
                )
            }
            zero_available = {
                book_id
                for book_id in book_ids
                if not dm.available_copies(conn, book_id)[2]
            }
            expected_after = 0
            for member_id in member_ids:
                for book_id in book_ids:
                    if (member_id, book_id) not in active and book_id not in zero_available:
                        expected_after += 1

            # The final equality checks the partition: removed reasons +
            # survivors must equal the product.
            ok = (
                pairs["before_count"] == len(member_ids) * len(book_ids)
                and pairs["before_count"] == pairs["product_count"]
                and pairs["after_count"] == expected_after
                and pairs["excluded_already_holding"]
                + pairs["excluded_no_copy"]
                + pairs["after_count"]
                == pairs["before_count"]
            )
            return (
                ok,
                f"|M| x |T| = {pairs['before_count']}; after policy = "
                f"{pairs['after_count']}; removed = "
                f"{pairs['excluded_already_holding']} already holding + "
                f"{pairs['excluded_no_copy']} unavailable",
            )

        # ------------------------------------------------------------------
        # Matrix
        # ------------------------------------------------------------------
        relation = dm.borrow_relation(conn)

        def test_matrix():
            member_order = [member["id"] for member in relation["members"]]
            book_order = [book["id"] for book in relation["books"]]
            copy_to_book = {
                row[0]: row[1]
                for row in conn.execute("SELECT id, book_id FROM copies")
            }
            active_rows = [
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT member_id, copy_id FROM loans WHERE returned_on IS NULL"
                )
            ]

            # Independent nested-loop recomputation: no call into the matrix
            # builder, only the raw members, books, copies, and active loans.
            expected = []
            for member_id in member_order:
                row = []
                for book_id in book_order:
                    hit = 0
                    for loan_member, loan_copy in active_rows:
                        if loan_member == member_id and copy_to_book[loan_copy] == book_id:
                            hit = 1
                            break
                    row.append(hit)
                expected.append(row)

            ids_match = (
                member_order == member_ids
                and book_order == book_ids
                and len(relation["matrix"]) == len(member_ids)
                and all(len(row) == len(book_ids) for row in relation["matrix"])
            )
            equal = ids_match and relation["matrix"] == expected
            return (
                equal,
                f"{len(member_order)} x {len(book_order)} cells, "
                f"{sum(map(sum, expected))} ones, identical nested-loop result"
                if equal else "matrix differs from independent recomputation",
            )

        # ------------------------------------------------------------------
        # Functions
        # ------------------------------------------------------------------
        def test_copy_function():
            function = dm.copy_to_book(conn)
            ok = (
                function["domain_size"] == len(copy_ids)
                and function["range_size"] == len(book_ids)
                and not function["one_to_one"]
                and function["example_collision"] is not None
            )
            collision = function["example_collision"]
            detail = (
                f"domain={function['domain_size']} copies, "
                f"range={function['range_size']} books, "
                f"{function['classification']}"
            )
            if collision:
                detail += (
                    f"; collision: copy ids {collision['copy_ids']} "
                    f"-> {collision['book_id']} ({collision['book_title']})"
                )
            return ok, detail

        def test_member_function():
            function = dm.member_to_active_loans(conn)
            ok = (
                function["domain_size"] == len(member_ids)
                and function["range_size"] == len(member_ids)
                and function["one_to_one"]
                and function["example_collision"] is None
            )
            return (
                ok,
                f"domain={function['domain_size']} members, "
                f"range={function['range_size']} distinct loan sets, "
                f"{function['classification']}; no collision",
            )

        # ------------------------------------------------------------------
        # Product rule
        # ------------------------------------------------------------------
        def test_product_rule():
            rule = dm.product_rule(conn)
            brute_force = 0
            for _copy_id in copy_ids:
                for _length in dm.LOAN_LENGTH_DAYS:
                    brute_force += 1
            states_ok = (
                len(rule["states"]) == brute_force
                and all(state[0] in copy_ids and state[1] in dm.LOAN_LENGTH_DAYS
                        for state in rule["states"])
            )
            ok = (
                rule["count"] == brute_force
                and rule["copy_count"] == len(copy_ids)
                and rule["length_count"] == len(dm.LOAN_LENGTH_DAYS)
                and states_ok
            )
            return (
                ok,
                f"|C| x |L| = {rule['copy_count']} x {rule['length_count']} "
                f"= {rule['count']}; brute-force enumeration = {brute_force}",
            )

        # ------------------------------------------------------------------
        # Shortage arithmetic
        # ------------------------------------------------------------------
        def test_shortage():
            shortage = dm.shortage_cases(conn)
            demand_rows = {
                row[0]: row[1]
                for row in conn.execute(
                    """
                    SELECT c.book_id, COUNT(DISTINCT l.member_id)
                    FROM loans l
                    JOIN copies c ON c.id = l.copy_id
                    GROUP BY c.book_id
                    """
                )
            }
            expected = []
            for book_id in book_ids:
                available = len(dm.available_copies(conn, book_id)[2])
                requested = demand_rows.get(book_id, 0)
                if requested > available:
                    expected.append((book_id, requested, available, requested - available))
            actual = [
                (case["book_id"], case["demand"], case["available"], case["shortfall"])
                for case in shortage["cases"]
            ]
            arithmetic_ok = all(
                case["demand"] > case["available"]
                and case["shortfall"] == case["demand"] - case["available"]
                and case["expression"]
                == f"{case['demand']} - {case['available']} = {case['shortfall']}"
                for case in shortage["cases"]
            )
            ok = (
                sorted(actual) == sorted(expected)
                and arithmetic_ok
                and shortage["total_shortfall"]
                == sum(case["shortfall"] for case in shortage["cases"])
            )
            return (
                ok,
                f"{shortage['total_cases']} shortage cases, "
                f"total shortfall={shortage['total_shortfall']}; "
                f"example: {shortage['cases'][0]['expression']} "
                f"for {shortage['cases'][0]['title']}"
                if shortage["cases"] else "no shortage cases",
            )

        # ------------------------------------------------------------------
        # Relation properties
        # ------------------------------------------------------------------
        co_relation = dm.co_borrow_relation(conn, relation)
        properties = dm.relation_properties(
            co_relation["matrix"], co_relation["member_ids"]
        )
        member_index = {
            member_id: index
            for index, member_id in enumerate(co_relation["member_ids"])
        }

        def test_reflexive():
            actual = properties["reflexive"]
            expected = EXPECTED_PROPERTIES["reflexive"]
            return (
                actual == expected,
                f"hand-computed expected={expected}, actual={actual}; "
                f"diagonal ones={properties['diagonal_ones']}/{properties['size']}",
            )

        def test_symmetric():
            actual = properties["symmetric"]
            expected = EXPECTED_PROPERTIES["symmetric"]
            return (
                actual == expected,
                f"hand-computed expected={expected}, actual={actual}; "
                f"R equals its transpose" if actual else "symmetry counterexample found",
            )

        def test_transitive():
            actual = properties["transitive"]
            expected = EXPECTED_PROPERTIES["transitive"]
            first, second, third = HAND_COMPUTED_TRANSITIVE_WITNESS
            witness_ok = (
                co_relation["matrix"][member_index[first]][member_index[second]] == 1
                and co_relation["matrix"][member_index[second]][member_index[third]] == 1
                and co_relation["matrix"][member_index[first]][member_index[third]] == 0
            )
            ok = actual == expected and (actual or witness_ok)
            return (
                ok,
                f"hand-computed expected={expected}, actual={actual}; "
                f"stored witness ({first},{second},{third}) verified",
            )

        # ------------------------------------------------------------------
        # Optional extension: author co-borrowing transitive closure
        # ------------------------------------------------------------------
        def test_author_closure():
            data = dm.author_transitive_closure(conn)
            original = data["matrix"]
            closure = data["closure"]
            contains_original = all(
                original[i][j] <= closure[i][j]
                for i in range(data["author_count"])
                for j in range(data["author_count"])
            )
            closure_properties = dm.relation_properties(closure, data["authors"])
            counts_ok = (
                data["original_ones"] == sum(sum(row) for row in original)
                and data["closure_ones"] == sum(sum(row) for row in closure)
                and data["added_ones"] == data["closure_ones"] - data["original_ones"]
                and data["added_ones"] == 2 * data["new_pair_count"]
            )
            ok = (
                contains_original
                and closure_properties["transitive"]
                and counts_ok
            )
            return (
                ok,
                f"authors={data['author_count']}, "
                f"1-entries {data['original_ones']} -> {data['closure_ones']}, "
                f"new unordered pairs={data['new_pair_count']}, "
                f"Warshall transitive={closure_properties['transitive']}",
            )

        # ------------------------------------------------------------------
        # Reports
        # ------------------------------------------------------------------
        def test_reports():
            zero_rows = [dict(row) for row in conn.execute(ZERO_AVAILABLE_SQL)]
            expected_zero = sorted(
                book_id
                for book_id in book_ids
                if not dm.available_copies(conn, book_id)[2]
            )
            got_zero = sorted(row["book_id"] for row in zero_rows)

            top_rows = [dict(row) for row in conn.execute(TOP_FIVE_SQL)]
            top_counts = [row["times_borrowed"] for row in top_rows]

            overdue_rows = [dict(row) for row in conn.execute(OVERDUE_SQL)]
            summary = dict(conn.execute(OVERDUE_SUMMARY_SQL).fetchone())
            overdue_ok = (
                summary["overdue_loans"] == len(overdue_rows)
                and summary["total_days_late"]
                == sum(row["days_late"] for row in overdue_rows)
                and all(row["days_late"] > 0 for row in overdue_rows)
            )

            member_rows = [dict(row) for row in conn.execute(LOANS_PER_MEMBER_SQL)]
            bonus_rows = [dict(row) for row in conn.execute(BONUS_JOIN_SQL)]

            ok = (
                got_zero == expected_zero
                and len(top_rows) == 5
                and top_counts == sorted(top_counts, reverse=True)
                and overdue_ok
                and len(overdue_rows) == 12
                and all(row["loan_count"] > 1 for row in member_rows)
                and len(bonus_rows) == 10
            )
            return (
                ok,
                f"zero-available={len(zero_rows)}, top5={top_counts}, "
                f"overdue={len(overdue_rows)} loans/{summary['total_days_late']} days, "
                f"members>1={len(member_rows)}, bonus join={len(bonus_rows)} rows",
            )

        # ------------------------------------------------------------------
        # Migrations and seed safety (PR-12)
        # ------------------------------------------------------------------
        def _make_legacy_db(path, *, with_returned_on=True, duplicate=False):
            """Pre-support core-only DB: no users/settings, no indexes, v0."""
            conn_l = sqlite3.connect(path, isolation_level=None)
            conn_l.execute("PRAGMA foreign_keys = ON")
            returned_col = "returned_on TEXT," if with_returned_on else ""
            returned_check = (
                "CHECK (returned_on IS NULL OR returned_on >= borrowed_on)"
                if with_returned_on else ""
            )
            conn_l.executescript(f"""
                CREATE TABLE books (
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                    author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE,
                    category TEXT NOT NULL);
                CREATE TABLE copies (
                    id INTEGER PRIMARY KEY,
                    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                    accession_no TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL
                        CHECK (status IN ('available', 'on_loan')));
                CREATE TABLE members (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    course TEXT NOT NULL,
                    year_level INTEGER NOT NULL CHECK (year_level BETWEEN 1 AND 4));
                CREATE TABLE loans (
                    id INTEGER PRIMARY KEY,
                    copy_id INTEGER NOT NULL REFERENCES copies(id),
                    member_id INTEGER NOT NULL REFERENCES members(id),
                    borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL,
                    {returned_col}
                    CHECK (due_on >= borrowed_on) {returned_check});
                INSERT INTO books VALUES
                    (1, 'Sentinel Title', 'Sentinel Author',
                     '978-sentinel', 'SentinelCat');
                INSERT INTO copies VALUES (1, 1, 'A0001', 'on_loan');
                INSERT INTO members VALUES
                    (1, 'Sentinel Member', 'BS Sentinel', 2),
                    (2, 'Second Member', 'BS Sentinel', 3);
            """)
            if with_returned_on:
                conn_l.execute(
                    "INSERT INTO loans VALUES "
                    "(1, 1, 1, '2026-01-01', '2026-01-15', NULL)"
                )
                if duplicate:
                    conn_l.execute(
                        "INSERT INTO loans VALUES "
                        "(2, 1, 2, '2026-01-02', '2026-01-16', NULL)"
                    )
            else:
                conn_l.execute(
                    "INSERT INTO loans "
                    "(id, copy_id, member_id, borrowed_on, due_on) VALUES "
                    "(1, 1, 1, '2026-01-01', '2026-01-15')"
                )
            return conn_l

        def _table_names(conn_l):
            return {
                row[0]
                for row in conn_l.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }

        def _index_sql(conn_l, name):
            row = conn_l.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'index' AND name = ?",
                (name,),
            ).fetchone()
            return row[0] if row else ""

        def test_migration_legacy():
            from support import (
                SCHEMA_VERSION,
                MigrationError,
                ensure_support_schema,
            )

            conn_l = _make_legacy_db(
                Path(temp_dir) / "legacy.db", with_returned_on=False
            )
            try:
                before_version = conn_l.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                ensure_support_schema(conn_l)
                version = conn_l.execute("PRAGMA user_version").fetchone()[0]
                loan_cols = {
                    row[1] for row in conn_l.execute("PRAGMA table_info(loans)")
                }
                partial_sql = _index_sql(
                    conn_l, "idx_loans_one_active_per_copy"
                )
                indexes_ok = all(
                    _index_sql(conn_l, name)
                    for name in (
                        "idx_copies_book_id",
                        "idx_loans_member_id",
                        "idx_loans_returned_on",
                        "idx_loans_one_active_per_copy",
                    )
                ) and (
                    "UNIQUE" in partial_sql.upper()
                    and "WHERE returned_on IS NULL" in partial_sql
                )
                sentinel = conn_l.execute(
                    "SELECT b.title, m.name, l.copy_id, l.member_id, "
                    "l.borrowed_on, l.due_on, l.returned_on "
                    "FROM loans l JOIN books b ON b.id = 1 "
                    "JOIN members m ON m.id = l.member_id WHERE l.id = 1"
                ).fetchone()
                settings_name = conn_l.execute(
                    "SELECT value FROM settings WHERE key = 'library_name'"
                ).fetchone()
                student_link = conn_l.execute(
                    "SELECT member_id FROM users WHERE username = 'student'"
                ).fetchone()
                ok = (
                    before_version == 0
                    and version == SCHEMA_VERSION
                    and {"users", "settings"} <= _table_names(conn_l)
                    and "returned_on" in loan_cols
                    and indexes_ok
                    and tuple(sentinel) == (
                        "Sentinel Title", "Sentinel Member", 1, 1,
                        "2026-01-01", "2026-01-15", None,
                    )
                    and settings_name is not None
                    and student_link == (1,)
                )

                # A same-named but wrong index must not be rubber-stamped.
                wrong = _make_legacy_db(
                    Path(temp_dir) / "legacy-wrong-index.db"
                )
                try:
                    wrong.execute(
                        "CREATE INDEX idx_loans_one_active_per_copy "
                        "ON loans(copy_id)"
                    )
                    wrong_error = None
                    try:
                        ensure_support_schema(wrong)
                    except MigrationError as exc:
                        wrong_error = exc
                    wrong_ok = (
                        wrong_error is not None
                        and wrong.execute(
                            "PRAGMA user_version"
                        ).fetchone()[0] == 1
                        and wrong.execute(
                            "SELECT COUNT(*) FROM loans"
                        ).fetchone()[0] == 1
                    )
                finally:
                    wrong.close()

                # A unique partial index on the wrong column likewise.
                wrong2 = _make_legacy_db(
                    Path(temp_dir) / "legacy-wrong-index2.db"
                )
                try:
                    wrong2.execute(
                        "CREATE UNIQUE INDEX idx_loans_one_active_per_copy "
                        "ON loans(member_id) WHERE returned_on IS NULL"
                    )
                    wrong2_error = None
                    try:
                        ensure_support_schema(wrong2)
                    except MigrationError as exc:
                        wrong2_error = exc
                    wrong2_ok = (
                        wrong2_error is not None
                        and wrong2.execute(
                            "PRAGMA user_version"
                        ).fetchone()[0] == 1
                    )
                finally:
                    wrong2.close()
                return ok and wrong_ok and wrong2_ok, (
                    f"user_version {before_version}->{version}, "
                    f"returned_on added, partial index: {partial_sql.strip()}"
                    f"; wrong same-named indexes rejected="
                    f"{wrong_ok and wrong2_ok}"
                )
            finally:
                conn_l.close()

        def test_migration_idempotent():
            from support import SCHEMA_VERSION, ensure_support_schema

            conn_l = _make_legacy_db(Path(temp_dir) / "legacy-idem.db")
            try:
                ensure_support_schema(conn_l)

                def snapshot():
                    return (
                        conn_l.execute("PRAGMA user_version").fetchone()[0],
                        {
                            table: conn_l.execute(
                                f"SELECT * FROM {table} ORDER BY 1, 2"
                            ).fetchall()
                            for table in (
                                "books", "copies", "members", "loans",
                                "users", "settings",
                            )
                        },
                    )

                first = snapshot()
                ensure_support_schema(conn_l)
                ensure_support_schema(conn_l)
                second = snapshot()

                seeded = sqlite3.connect(db_path, isolation_level=None)
                try:
                    ensure_support_schema(seeded)
                    seeded_ok = (
                        seeded.execute("PRAGMA user_version").fetchone()[0]
                        == SCHEMA_VERSION
                        and seeded.execute(
                            "SELECT COUNT(*) FROM books"
                        ).fetchone()[0] == 40
                    )
                finally:
                    seeded.close()
                ok = first == second and seeded_ok
                return ok, (
                    f"version and all rows identical after two re-runs "
                    f"(version={first[0]}); fresh seed DB also at target"
                )
            finally:
                conn_l.close()

        def test_migration_duplicate_active_loans():
            from support import (
                SCHEMA_VERSION,
                MigrationError,
                ensure_support_schema,
            )

            conn_l = _make_legacy_db(
                Path(temp_dir) / "legacy-dup.db", duplicate=True
            )
            try:
                rows_before = conn_l.execute(
                    "SELECT * FROM loans ORDER BY id"
                ).fetchall()
                error = None
                try:
                    ensure_support_schema(conn_l)
                except MigrationError as exc:
                    error = exc
                rows_after = conn_l.execute(
                    "SELECT * FROM loans ORDER BY id"
                ).fetchall()
                version = conn_l.execute("PRAGMA user_version").fetchone()[0]
                ok = (
                    error is not None
                    and "duplicate active loans" in str(error)
                    and "copy 1" in str(error)
                    and rows_before == rows_after
                    and len(rows_after) == 2
                    and version == 1 and version < SCHEMA_VERSION
                    and not _index_sql(conn_l, "idx_loans_one_active_per_copy")
                    and "users" not in _table_names(conn_l)
                )
                detail = (
                    f"{type(error).__name__ if error else 'no error'}: "
                    f"{error}; rows untouched={rows_before == rows_after}, "
                    f"user_version={version}"
                )
                if not ok:
                    return False, detail
                # Hand-resolving the duplicate (the documented remedy)
                # lets a later open finish the migration.
                conn_l.execute("DELETE FROM loans WHERE id = 2")
                ensure_support_schema(conn_l)
                recovered = (
                    conn_l.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and bool(
                        _index_sql(conn_l, "idx_loans_one_active_per_copy")
                    )
                    and conn_l.execute(
                        "SELECT copy_id FROM loans WHERE id = 1"
                    ).fetchone() == (1,)
                )
                # A malformed legacy loans table (no copy_id) must surface
                # as the named MigrationError, not a raw sqlite error.
                bad = sqlite3.connect(
                    Path(temp_dir) / "malformed.db", isolation_level=None
                )
                try:
                    bad.executescript("""
                        CREATE TABLE books (
                            id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                            author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE,
                            category TEXT NOT NULL);
                        CREATE TABLE copies (
                            id INTEGER PRIMARY KEY,
                            book_id INTEGER NOT NULL, accession_no TEXT NOT NULL,
                            status TEXT NOT NULL);
                        CREATE TABLE members (
                            id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                            course TEXT NOT NULL, year_level INTEGER NOT NULL);
                        CREATE TABLE loans (
                            id INTEGER PRIMARY KEY, member_id INTEGER NOT NULL,
                            borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL,
                            returned_on TEXT);
                        INSERT INTO loans VALUES
                            (1, 1, '2026-01-01', '2026-01-15', NULL);
                    """)
                    bad_error = None
                    try:
                        ensure_support_schema(bad)
                    except MigrationError as exc:
                        bad_error = exc
                    malformed_ok = (
                        bad_error is not None
                        and bad.execute(
                            "PRAGMA user_version"
                        ).fetchone()[0] == 1
                        and bad.execute(
                            "SELECT COUNT(*) FROM loans"
                        ).fetchone()[0] == 1
                    )
                finally:
                    bad.close()
                return recovered and malformed_ok, (
                    detail
                    + f"; manual fix then re-open OK; malformed loans "
                      f"schema rejected as MigrationError={malformed_ok}"
                )
            finally:
                conn_l.close()

        def test_migration_caller_transaction():
            from support import (
                SCHEMA_VERSION,
                MigrationError,
                ensure_support_schema,
            )

            # Success path: default isolation, caller transaction open
            # (the SAVEPOINT path seed.py uses); caller commit persists.
            ok_path = Path(temp_dir) / "caller-ok.db"
            _make_legacy_db(ok_path).close()
            conn_c = sqlite3.connect(ok_path)  # default isolation level
            try:
                conn_c.execute(
                    "INSERT INTO books VALUES "
                    "(2, 'Caller Row', 'Caller Author', '978-caller', 'CallerCat')"
                )
                assert conn_c.in_transaction
                ensure_support_schema(conn_c)
                inside_ok = (
                    conn_c.in_transaction
                    and conn_c.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and bool(_index_sql(conn_c, "idx_loans_one_active_per_copy"))
                    and conn_c.execute(
                        "SELECT title FROM books WHERE id = 2"
                    ).fetchone() == ("Caller Row",)
                )
                conn_c.commit()
            finally:
                conn_c.close()
            check_c = sqlite3.connect(ok_path, isolation_level=None)
            try:
                persisted_ok = (
                    inside_ok
                    and check_c.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0] == SCHEMA_VERSION
                    and check_c.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0] == 2
                )
            finally:
                check_c.close()

            # Failure path: duplicate active loans inside a caller
            # transaction roll the step back to its SAVEPOINT, leaving
            # the caller's inserts and version untouched in that
            # transaction; the caller's own rollback reverts step 1 too.
            dup_path = Path(temp_dir) / "caller-dup.db"
            _make_legacy_db(dup_path, duplicate=True).close()
            conn_d = sqlite3.connect(dup_path)  # default isolation level
            try:
                conn_d.execute(
                    "INSERT INTO books VALUES "
                    "(2, 'Caller Row', 'Caller Author', '978-caller', 'CallerCat')"
                )
                error = None
                try:
                    ensure_support_schema(conn_d)
                except MigrationError as exc:
                    error = exc
                inside_version = conn_d.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                failure_ok = (
                    error is not None
                    and conn_d.in_transaction
                    and inside_version == 1
                    and not _index_sql(conn_d, "idx_copies_book_id")
                    and not _index_sql(conn_d, "idx_loans_returned_on")
                    and not _index_sql(
                        conn_d, "idx_loans_one_active_per_copy"
                    )
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM loans"
                    ).fetchone()[0] == 2
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0] == 2
                )
                conn_d.rollback()
                after_rollback_ok = (
                    failure_ok
                    and conn_d.execute("PRAGMA user_version").fetchone()[0] == 0
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0] == 1
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM loans"
                    ).fetchone()[0] == 2
                )
            finally:
                conn_d.close()
            return persisted_ok and after_rollback_ok, (
                f"caller-txn success persists after commit={persisted_ok}; "
                f"duplicate step rolls back to savepoint, caller rollback "
                f"reverts version/inserts={after_rollback_ok}"
            )

        def test_migration_memory_and_wal():
            from support import SCHEMA_VERSION, ensure_support_schema

            memory = sqlite3.connect(":memory:", isolation_level=None)
            memory.execute("PRAGMA foreign_keys = ON")
            try:
                ensure_support_schema(memory)  # used to fail: no members
                memory_ok = (
                    memory.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and {"books", "copies", "members", "loans", "users"}
                    <= _table_names(memory)
                    and memory.execute(
                        "SELECT COUNT(*) FROM users"
                    ).fetchone()[0] == 2
                )
            finally:
                memory.close()

            wal_path = Path(temp_dir) / "legacy-wal.db"
            wal = _make_legacy_db(wal_path)
            try:
                wal.execute("PRAGMA journal_mode = WAL").fetchone()
                ensure_support_schema(wal)
                journal = wal.execute("PRAGMA journal_mode").fetchone()[0]
                wal_ok = (
                    str(journal).lower() == "wal"
                    and wal.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and wal.execute(
                        "SELECT title FROM books WHERE id = 1"
                    ).fetchone() == ("Sentinel Title",)
                )
            finally:
                wal.close()
            return memory_ok and wal_ok, (
                f"empty :memory: bootstraps core tables first "
                f"({memory_ok}); WAL file DB migrates and stays WAL "
                f"({wal_ok})"
            )

        def test_seed_backup():
            probe_dir = Path(temp_dir) / "seed-probe"
            probe_dir.mkdir()

            def sentinel_value(db_file):
                probe = sqlite3.connect(db_file)
                try:
                    return probe.execute(
                        "SELECT value FROM sentinel"
                    ).fetchone()
                finally:
                    probe.close()

            # Fresh-directory seeding creates no spurious backup.
            seed.seed_database(probe_dir / "fresh.db", verbose=False)
            fresh_backups = list(probe_dir.glob("fresh.backup-*.db"))

            target = probe_dir / "sentinel.db"
            original = sqlite3.connect(target)
            original.execute("CREATE TABLE sentinel (value TEXT)")
            original.execute("INSERT INTO sentinel VALUES ('keep-me')")
            original.commit()
            original.close()

            # Pin the backup timestamp so both seeds below land in the
            # same second: the second must take a counter suffix rather
            # than overwrite the first backup.
            from datetime import datetime as _real_datetime

            class _FixedDatetime(_real_datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 1, 1, 1, 1, 1)

            _real_seed_datetime = seed.datetime
            seed.datetime = _FixedDatetime
            seed.seed_database(target, verbose=False)
            backups = sorted(probe_dir.glob("sentinel.backup-*.db"))
            backup_bytes = backups[0].read_bytes() if backups else b""
            backup_sentinel = (
                sentinel_value(backups[0]) if len(backups) == 1 else None
            )
            counts_conn = sqlite3.connect(target)
            try:
                counts = {
                    row[0]: row[1]
                    for row in counts_conn.execute(
                        """
                        SELECT 'books', COUNT(*) FROM books
                        UNION ALL SELECT 'copies', COUNT(*) FROM copies
                        UNION ALL SELECT 'members', COUNT(*) FROM members
                        UNION ALL SELECT 'loans', COUNT(*) FROM loans
                        UNION ALL SELECT 'active', COUNT(*) FROM loans
                            WHERE returned_on IS NULL
                        UNION ALL SELECT 'overdue', COUNT(*) FROM loans
                            WHERE returned_on IS NULL
                            AND due_on < date('now', 'localtime')
                        """
                    )
                }
            finally:
                counts_conn.close()
            expected = {
                "books": 40, "copies": 90, "members": 25,
                "loans": 40, "active": 28, "overdue": 12,
            }

            # A second seed must not overwrite the first backup.
            seed.seed_database(target, verbose=False)
            seed.datetime = _real_seed_datetime
            backups_after = sorted(probe_dir.glob("sentinel.backup-*.db"))
            first_backup = probe_dir / "sentinel.backup-20260101-010101.db"
            first_preserved = (
                len(backups_after) >= 2
                and first_backup.exists()
                and first_backup.read_bytes() == backup_bytes
                and sentinel_value(first_backup) == ("keep-me",)
            )
            sidecars_left = [
                name for name in ("sentinel.db-wal", "sentinel.db-shm")
                if (probe_dir / name).exists()
            ]

            # Corrupt existing file: reseeding is the recovery path, so
            # the raw bytes are preserved and the rebuild proceeds.
            corrupt = probe_dir / "corrupt.db"
            corrupt.write_bytes(b"this is not a sqlite database")
            seed.seed_database(corrupt, verbose=False)
            corrupt_backups = sorted(probe_dir.glob("corrupt.backup-*.db"))
            corrupt_conn = sqlite3.connect(corrupt)
            try:
                corrupt_fresh = corrupt_conn.execute(
                    "SELECT COUNT(*) FROM books"
                ).fetchone()
            finally:
                corrupt_conn.close()
            corrupt_ok = (
                len(corrupt_backups) == 1
                and corrupt_backups[0].read_bytes()
                == b"this is not a sqlite database"
                and corrupt_fresh == (40,)
            )

            # WAL database with an uncheckpointed committed row, left by
            # a writer that exited without closing (hot -wal/-shm): the
            # backup must contain that row -- a raw main-file copy
            # would lose it -- and the sidecars must be gone afterwards.
            import subprocess

            wal_target = probe_dir / "wal-sentinel.db"
            child_code = (
                "import os, sqlite3\n"
                f"c = sqlite3.connect({str(wal_target)!r})\n"
                "c.execute('PRAGMA journal_mode=WAL').fetchone()\n"
                "c.execute('PRAGMA wal_autocheckpoint=0')\n"
                "c.execute('CREATE TABLE sentinel (value TEXT)')\n"
                "c.execute(\"INSERT INTO sentinel VALUES ('wal-keep-me')\")\n"
                "c.commit()\n"
                "os._exit(0)\n"
            )
            subprocess.run(
                [sys.executable, "-c", child_code], check=True
            )
            wal_before = sorted(
                p.name for p in probe_dir.glob("wal-sentinel.db-*")
            )
            seed.seed_database(wal_target, verbose=False)
            wal_backups = sorted(probe_dir.glob("wal-sentinel.backup-*.db"))
            wal_ok = (
                "wal-sentinel.db-wal" in wal_before
                and len(wal_backups) == 1
                and sentinel_value(wal_backups[0]) == ("wal-keep-me",)
                and not (probe_dir / "wal-sentinel.db-wal").exists()
                and not (probe_dir / "wal-sentinel.db-shm").exists()
            )
            ok = (
                not fresh_backups
                and len(backups) == 1
                and backup_sentinel == ("keep-me",)
                and counts == expected
                and first_preserved
                and {b.name for b in backups_after} == {
                    "sentinel.backup-20260101-010101.db",
                    "sentinel.backup-20260101-010101-1.db",
                }
                and not sidecars_left
                and corrupt_ok
                and wal_ok
            )
            return ok, (
                f"backups={[b.name for b in backups_after]}, "
                f"sentinel in backup={backup_sentinel}, "
                f"fresh counts intact={counts == expected}, "
                f"first backup preserved={first_preserved}, "
                f"corrupt file raw-preserved={corrupt_ok}, "
                f"hot-WAL row in backup + sidecars gone={wal_ok}"
            )

        # ------------------------------------------------------------------
        # Borrow and return through the real HTTP endpoints
        # ------------------------------------------------------------------
        def test_borrow_return():
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, c.book_id, c.accession_no, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'available'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id
                        AND l.returned_on IS NULL
                        AND c2.book_id = c.book_id
                  )
                ORDER BY c.id, m.id
                LIMIT 1
                """
            ).fetchone()
            if candidate is None:
                return False, "no eligible available copy found"

            copy_id = candidate["copy_id"]
            book_id = candidate["book_id"]
            member_id = candidate["member_id"]
            accession = candidate["accession_no"]

            before = len(dm.available_copies(conn, book_id)[2])
            borrow_page = client.post(
                "/borrow",
                data={"member_id": member_id, "copy_id": copy_id, "days": 14},
                follow_redirects=True,
            )
            borrow_text = borrow_page.get_data(as_text=True)
            loan = conn.execute(
                "SELECT id, returned_on FROM loans "
                "WHERE copy_id = ? AND member_id = ? AND returned_on IS NULL",
                (copy_id, member_id),
            ).fetchone()
            after_borrow = len(dm.available_copies(conn, book_id)[2])
            status_after_borrow = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]

            borrow_ok = (
                borrow_page.status_code == 200
                and "Borrowed" in borrow_text
                and loan is not None
                and loan["returned_on"] is None
                and after_borrow == before - 1
                and status_after_borrow == "on_loan"
            )
            if not borrow_ok:
                return False, (
                    f"borrow failed for {accession} (M{member_id:02d}): "
                    f"before={before}, after={after_borrow}, status={status_after_borrow}"
                )

            return_page = client.post(
                "/return",
                data={"loan_id": loan["id"], "member_id": member_id},
                follow_redirects=True,
            )
            return_text = return_page.get_data(as_text=True)
            after_return = len(dm.available_copies(conn, book_id)[2])
            returned_row = conn.execute(
                "SELECT returned_on FROM loans WHERE id = ?", (loan["id"],)
            ).fetchone()
            status_after_return = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]

            return_ok = (
                return_page.status_code == 200
                and "Returned" in return_text
                and after_return == before
                and returned_row["returned_on"] is not None
                and status_after_return == "available"
            )
            return (
                borrow_ok and return_ok,
                f"{accession} (B{book_id:02d}, M{member_id:02d}): "
                f"{before} -> {after_borrow} -> {after_return} available",
            )

        def test_refused_borrow():
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, c.book_id, c.accession_no, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'on_loan'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id
                        AND l.returned_on IS NULL
                        AND c2.book_id = c.book_id
                  )
                ORDER BY c.id, m.id
                LIMIT 1
                """
            ).fetchone()
            if candidate is None:
                return False, "no on-loan copy and eligible member found"

            copy_id = candidate["copy_id"]
            book_id = candidate["book_id"]
            member_id = candidate["member_id"]
            accession = candidate["accession_no"]

            before_available = len(dm.available_copies(conn, book_id)[2])
            before_active = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]
            response = client.post(
                "/borrow",
                data={"member_id": member_id, "copy_id": copy_id, "days": 14},
                follow_redirects=True,
            )
            text = response.get_data(as_text=True).lower()
            after_available = len(dm.available_copies(conn, book_id)[2])
            after_active = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]

            ok = (
                response.status_code == 200
                and "already on loan" in text
                and "refused" in text
                and after_available == before_available
                and after_active == before_active
            )
            return (
                ok,
                f"{accession} (B{book_id:02d}) by M{member_id:02d}: "
                f"refusal message shown, availability stayed {after_available}, "
                f"active loans stayed {after_active}",
            )

        # ------------------------------------------------------------------
        # Run the checks
        # ------------------------------------------------------------------
        run_test("available copies = owned - on loan = SQL count", test_sets)
        run_test("Cartesian product counts and policy filter", test_cartesian)
        run_test(
            "borrow matrix equals independent nested-loop recomputation",
            test_matrix,
        )
        run_test("copy_to_book is many-to-one", test_copy_function)
        run_test("member_to_active_loans is one-to-one", test_member_function)
        run_test("product rule count equals brute-force enumeration", test_product_rule)
        run_test("shortage arithmetic is consistent", test_shortage)
        run_test("reflexive matches hand-computed expectation", test_reflexive)
        run_test("symmetric matches hand-computed expectation", test_symmetric)
        run_test("transitive matches hand-computed expectation", test_transitive)
        run_test("optional author closure contains R and is transitive", test_author_closure)
        run_test("report queries execute and agree with the data", test_reports)
        run_test(
            "legacy DB migrates: tables, columns, indexes, version, data intact",
            test_migration_legacy,
        )
        run_test("migrations are idempotent on re-run", test_migration_idempotent)
        run_test(
            "duplicate active loans fail loudly and leave rows untouched",
            test_migration_duplicate_active_loans,
        )
        run_test(
            "migrations nest in a caller transaction via SAVEPOINT",
            test_migration_caller_transaction,
        )
        run_test(
            "ensure_support_schema works on empty :memory: and WAL file DBs",
            test_migration_memory_and_wal,
        )
        run_test(
            "seed backs up existing DB before replacing it",
            test_seed_backup,
        )
        run_test(
            "borrowing decrements by 1 and returning restores availability",
            test_borrow_return,
        )
        run_test("borrowing an already-loaned copy is refused", test_refused_borrow)

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
