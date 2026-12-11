"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

import app as app_module
import libdesk_math as dm
import seed
from support import ensure_support_schema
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
        # CSV exports (Wave 4): catalog, members, circulation
        # ------------------------------------------------------------------
        CATALOG_HEADERS = [
            "book_id", "title", "author", "isbn", "category",
            "total_copies", "available_copies", "on_loan_copies",
        ]
        MEMBERS_HEADERS = [
            "member_id", "name", "course", "year_level",
            "total_loans", "active_loans", "overdue_loans",
        ]
        CIRCULATION_HEADERS = [
            "loan_id", "borrowed_on", "due_on", "returned_on", "status",
            "member_id", "member_name", "member_course",
            "book_id", "title", "author", "category",
            "copy_id", "accession_no",
        ]
        EXPORT_PATHS = {
            "/catalog/export": ("libdesk-catalog.csv", CATALOG_HEADERS),
            "/members/export": ("libdesk-members.csv", MEMBERS_HEADERS),
            "/circulation/export": (
                "libdesk-circulation.csv", CIRCULATION_HEADERS,
            ),
        }

        def _csv_rows(response):
            text = response.get_data(as_text=True).removeprefix("\ufeff")
            return list(csv.reader(io.StringIO(text, newline="")))

        def test_csv_exports_seeded():
            # Live counts: the borrow/return checks above add one returned
            # loan before this test runs, so circulation grows by one.
            expected_counts = {
                "/catalog/export": conn.execute(
                    "SELECT COUNT(*) FROM books"
                ).fetchone()[0],
                "/members/export": conn.execute(
                    "SELECT COUNT(*) FROM members"
                ).fetchone()[0],
                "/circulation/export": conn.execute(
                    "SELECT COUNT(*) FROM loans"
                ).fetchone()[0],
            }
            problems = []
            downloads = {}
            for path, (filename, headers) in EXPORT_PATHS.items():
                first = client.get(path)
                second = client.get(path)
                if first.status_code != 200:
                    problems.append(f"{path} status={first.status_code}")
                    continue
                if not first.data.startswith(b"\xef\xbb\xbf"):
                    problems.append(f"{path} missing UTF-8 BOM")
                content_type = first.headers.get("Content-Type", "")
                if not content_type.startswith("text/csv"):
                    problems.append(f"{path} content-type={content_type}")
                disposition = first.headers.get("Content-Disposition")
                if disposition != f'attachment; filename="{filename}"':
                    problems.append(f"{path} disposition={disposition}")
                if first.data != second.data:
                    problems.append(f"{path} downloads not byte-identical")
                rows = _csv_rows(first)
                downloads[path] = rows
                if not rows or rows[0] != headers:
                    problems.append(
                        f"{path} headers={rows[0] if rows else rows}"
                    )
                if len(rows) - 1 != expected_counts[path]:
                    problems.append(
                        f"{path} data rows={len(rows) - 1} "
                        f"expected={expected_counts[path]}"
                    )
            members_text = client.get("/members/export").get_data(
                as_text=True
            ).lower()
            if "password" in members_text or re.search(
                r"pbkdf2|scrypt", members_text
            ):
                problems.append("members export contains credential material")

            def _ids(rows, index):
                return [row[index] for row in rows[1:]]

            catalog = downloads.get("/catalog/export")
            if catalog:
                expected_ids = [
                    str(row[0])
                    for row in sorted(
                        conn.execute("SELECT id, title FROM books"),
                        key=lambda row: (row[1].lower(), row[0]),
                    )
                ]
                if _ids(catalog, 0) != expected_ids:
                    problems.append("catalog order is not title + book_id")
            members = downloads.get("/members/export")
            if members:
                expected_ids = [
                    str(row[0])
                    for row in sorted(
                        conn.execute("SELECT id, name FROM members"),
                        key=lambda row: (row[1].lower(), row[0]),
                    )
                ]
                if _ids(members, 0) != expected_ids:
                    problems.append("members order is not name + member_id")
            circulation = downloads.get("/circulation/export")
            if circulation:
                expected_ids = [
                    str(row[0])
                    for row in sorted(
                        conn.execute("SELECT id, borrowed_on FROM loans"),
                        key=lambda row: (row[1], row[0]),
                    )
                ]
                if _ids(circulation, 0) != expected_ids:
                    problems.append(
                        "circulation order is not borrowed_on + loan_id"
                    )
                status_index = CIRCULATION_HEADERS.index("status")
                returned = sum(
                    1 for row in circulation[1:]
                    if row[status_index] == "returned"
                )
                expected_returned = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE returned_on IS NOT NULL"
                ).fetchone()[0]
                if returned != expected_returned:
                    problems.append(f"returned loans={returned}")
            return (
                not problems,
                "; ".join(problems[:5])
                or f"catalog={expected_counts['/catalog/export']} rows, "
                f"members={expected_counts['/members/export']} rows, "
                f"circulation={expected_counts['/circulation/export']} rows; "
                "byte-identical repeats; order verified",
            )

        def test_csv_nasty_fixtures():
            nasty_title = 'Comma, "Quote" and\nNewline — Ünïcodé'
            nasty_author = 'Authör, "A"\nB'
            formula_titles = [
                '=HYPERLINK("http://evil.example","click")',
                "+SUM(A1:A9)",
                "-2+3+cmd",
                "@SUM(1+1)",
                "\t=tabbed formula",
                "\r@cr formula",
                "  =spaced formula",
            ]
            problems = []
            try:
                conn.execute(
                    "INSERT INTO books VALUES (9001, ?, ?, ?, ?)",
                    (nasty_title, nasty_author, "978NASTY1", 'Cat, "x"'),
                )
                for offset, title in enumerate(formula_titles):
                    conn.execute(
                        "INSERT INTO books VALUES (?, ?, ?, ?, ?)",
                        (9002 + offset, title, "Nasty Author",
                         f"978NASTY{offset + 2}", "Nasty"),
                    )
                conn.execute(
                    "INSERT INTO copies VALUES (9001, 9001, 'A9001', 'available')"
                )
                conn.execute(
                    "INSERT INTO members VALUES (9001, ?, ?, ?)",
                    ('=Evil, "M"\nLine', "\t@course", 2),
                )
                conn.execute(
                    "INSERT INTO loans VALUES "
                    "(9001, 9001, 9001, '2026-01-01', '2026-01-15', '2026-01-10')"
                )
                # Report 01 (titles with no free copy) must also neutralize
                # the formula-led title of book 9002.
                conn.execute(
                    "INSERT INTO copies VALUES (9002, 9002, 'A9002', 'on_loan')"
                )
                conn.execute(
                    "INSERT INTO loans VALUES "
                    "(9002, 9002, 9001, '2026-01-01', '2027-01-15', NULL)"
                )

                catalog = _csv_rows(client.get("/catalog/export"))
                by_isbn = {row[3]: row for row in catalog[1:]}
                round_trip = by_isbn.get("978NASTY1")
                if (
                    round_trip is None
                    or round_trip[1] != nasty_title
                    or round_trip[2] != nasty_author
                    or round_trip[4] != 'Cat, "x"'
                ):
                    problems.append(f"round-trip mismatch: {round_trip!r}")
                for offset in range(len(formula_titles)):
                    row = by_isbn.get(f"978NASTY{offset + 2}")
                    if row is None or not row[1].startswith("'"):
                        problems.append(
                            "formula title not neutralized: "
                            f"{row[1] if row else None!r}"
                        )
                for path in EXPORT_PATHS:
                    for row in _csv_rows(client.get(path)):
                        for cell in row:
                            if cell.lstrip(" \t\r\n")[:1] in (
                                "=", "+", "-", "@",
                            ):
                                problems.append(
                                    f"unsafe cell in {path}: {cell!r}"
                                )
                report_rows = _csv_rows(client.get("/reports/01/export"))
                report_titles = [
                    row[1] for row in report_rows[1:] if len(row) > 1
                ]
                if not any(
                    title.startswith("'=") for title in report_titles
                ):
                    problems.append(
                        "report export title not neutralized: "
                        f"{report_titles!r}"
                    )
                for row in report_rows:
                    for cell in row:
                        if cell.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@"):
                            problems.append(
                                f"unsafe cell in /reports/01/export: {cell!r}"
                            )
                members = _csv_rows(client.get("/members/export"))
                evil = [row for row in members[1:] if row[0] == "9001"]
                if (
                    not evil
                    or not evil[0][1].startswith("'")
                    or not evil[0][2].startswith("'")
                ):
                    problems.append(
                        f"member formula cells not neutralized: {evil!r}"
                    )
            finally:
                conn.execute("DELETE FROM loans WHERE id IN (9001, 9002)")
                conn.execute("DELETE FROM copies WHERE id IN (9001, 9002)")
                conn.execute(
                    "DELETE FROM books WHERE id BETWEEN 9001 AND 9008"
                )
                conn.execute("DELETE FROM members WHERE id = 9001")
            return (
                not problems,
                "; ".join(problems[:5])
                or "comma/quote/newline/unicode round-trips exactly; "
                "=,+,-,@,tab,CR-led cells prefixed with '",
            )

        def test_csv_auth():
            problems = []
            # Real sessions: turn the TESTING auto-librarian bypass off.
            app_module.app.config["TESTING"] = False
            try:
                anon = app_module.app.test_client()
                for path in EXPORT_PATHS:
                    response = anon.get(path)
                    location = response.headers.get("Location", "")
                    if response.status_code != 302 or "/login" not in location:
                        problems.append(
                            f"anon {path} status={response.status_code} "
                            f"location={location}"
                        )
                student = app_module.app.test_client()
                login = student.post(
                    "/login",
                    data={"username": "student", "password": "student123"},
                )
                if login.status_code != 302:
                    problems.append(f"student login status={login.status_code}")
                for path in EXPORT_PATHS:
                    response = student.get(path)
                    content_type = response.headers.get("Content-Type", "")
                    if response.status_code == 200 or "text/csv" in content_type:
                        problems.append(
                            f"student {path} status={response.status_code}"
                        )
                librarian = app_module.app.test_client()
                librarian.post(
                    "/login",
                    data={"username": "librarian", "password": "library123"},
                )
                for path in EXPORT_PATHS:
                    response = librarian.get(path)
                    if response.status_code != 200:
                        problems.append(
                            f"librarian {path} status={response.status_code}"
                        )
            finally:
                app_module.app.config["TESTING"] = True
            return (
                not problems,
                "; ".join(problems[:5])
                or "anon -> login on all three; student refused; "
                "librarian 200 on all three",
            )

        def test_csv_empty_db():
            empty_path = Path(temp_dir) / "empty.db"
            empty_conn = sqlite3.connect(empty_path)
            try:
                empty_conn.executescript(seed.SCHEMA_SQL)
                ensure_support_schema(empty_conn)
                empty_conn.commit()
            finally:
                empty_conn.close()
            original_db = app_module.app.config["DB_PATH"]
            app_module.app.config["DB_PATH"] = str(empty_path)
            problems = []
            try:
                for path, (_filename, headers) in EXPORT_PATHS.items():
                    response = client.get(path)
                    rows = _csv_rows(response)
                    if response.status_code != 200 or rows != [headers]:
                        problems.append(
                            f"{path} status={response.status_code} rows={rows!r}"
                        )
            finally:
                app_module.app.config["DB_PATH"] = original_db
            return (
                not problems,
                "; ".join(problems[:5])
                or "header-only 200 on all three exports with an empty DB",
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
            "borrowing decrements by 1 and returning restores availability",
            test_borrow_return,
        )
        run_test("borrowing an already-loaned copy is refused", test_refused_borrow)
        run_test(
            "CSV exports: headers, counts, ordering, credential-free",
            test_csv_exports_seeded,
        )
        run_test(
            "CSV exports: quoting round-trip and formula neutralization",
            test_csv_nasty_fixtures,
        )
        run_test(
            "CSV exports: anon redirects, student refused, librarian ok",
            test_csv_auth,
        )
        run_test(
            "CSV exports: empty DB emits header-only 200",
            test_csv_empty_db,
        )

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
