"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

import io
import re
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
        # CSV import: books and members (librarian-only, all-or-nothing)
        # ------------------------------------------------------------------
        def _import_counts():
            return {
                table: conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
                for table in ("books", "copies", "members", "users")
            }

        def _import_token(http_client, page):
            html = http_client.get(page).get_data(as_text=True)
            match = re.search(r'name="csrf_token" value="([^"]+)"', html)
            return match.group(1) if match else ""

        def _upload(http_client, path, payload, token="TOKEN", filename="import.csv"):
            data = {"csv_file": (io.BytesIO(payload), filename)}
            if token == "TOKEN":
                page = "/catalog" if path.startswith("/catalog") else "/members"
                data["csrf_token"] = _import_token(http_client, page)
            elif token is not None:
                data["csrf_token"] = token
            return http_client.post(
                path,
                data=data,
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        def test_import_books_happy():
            before = _import_counts()
            payload = (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Alpha,Author One,9789990000011,Testing,2\n"
                "=CSVIMPORT Formula Title,Author Two,9789990000012,Testing,1\n"
                "CSVIMPORT Gamma,Author Three,9789990000013,Testing,3\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            rows = conn.execute(
                "SELECT title, author, isbn, category FROM books "
                "WHERE isbn LIKE '978999000001%' ORDER BY isbn"
            ).fetchall()
            copies = conn.execute(
                "SELECT COUNT(*) FROM copies c JOIN books b ON b.id = c.book_id "
                "WHERE b.isbn LIKE '978999000001%' AND c.status = 'available'"
            ).fetchone()[0]
            ok = (
                response.status_code == 200
                and "Imported 3 book(s) with 6 copies" in text
                and after["books"] == before["books"] + 3
                and after["copies"] == before["copies"] + 6
                and [tuple(row) for row in rows] == [
                    ("CSVIMPORT Alpha", "Author One", "9789990000011", "Testing"),
                    ("=CSVIMPORT Formula Title", "Author Two", "9789990000012", "Testing"),
                    ("CSVIMPORT Gamma", "Author Three", "9789990000013", "Testing"),
                ]
                and copies == 6
            )
            return (
                ok,
                f"books {before['books']}->{after['books']}, "
                f"copies {before['copies']}->{after['copies']}; "
                "formula-led title stored literally",
            )

        def test_import_members_happy():
            before = _import_counts()
            payload = (
                "name,course,year_level\n"
                "CSVIMPORT Person One,BS Computer Science,2\n"
                "CSVIMPORT Person Two,BS Mathematics,4\n"
            ).encode()
            response = _upload(client, "/members/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            rows = conn.execute(
                "SELECT name, course, year_level FROM members "
                "WHERE name LIKE 'CSVIMPORT%' ORDER BY name"
            ).fetchall()
            ok = (
                response.status_code == 200
                and "Imported 2 member(s)" in text
                and after["members"] == before["members"] + 2
                and after["users"] == before["users"]
                and [tuple(row) for row in rows] == [
                    ("CSVIMPORT Person One", "BS Computer Science", 2),
                    ("CSVIMPORT Person Two", "BS Mathematics", 4),
                ]
            )
            return (
                ok,
                f"members {before['members']}->{after['members']}, "
                f"users unchanged at {after['users']} (no portal accounts)",
            )

        def test_import_bad_header():
            problems = []
            cases = [
                ("/catalog/import", b"wrong,header\nA,B\n",
                 "title,author,isbn,category,copies"),
                ("/members/import", b"name,course\nA,B\n",
                 "name,course,year_level"),
                ("/catalog/import", b"title,author,isbn,category,copies\n",
                 "no data rows"),
            ]
            for path, payload, needle in cases:
                before = _import_counts()
                response = _upload(client, path, payload)
                text = response.get_data(as_text=True)
                after = _import_counts()
                if not (
                    response.status_code == 200
                    and "Import refused" in text
                    and "nothing was imported" in text
                    and needle in text
                    and after == before
                ):
                    problems.append(f"{path} payload={payload[:24]!r} after={after} before={before}")
            return (
                not problems,
                "; ".join(problems[:3]) or "bad/missing headers and header-only file refused, zero delta",
            )

        def test_import_one_bad_row_all_or_nothing():
            before = _import_counts()
            payload = (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Atomic One,Author,9789990000021,Testing,1\n"
                "CSVIMPORT Atomic Two,Author,9789990000022,Testing,99\n"
                "CSVIMPORT Atomic Three,Author,9789990000023,Testing,1\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            leaked = conn.execute(
                "SELECT COUNT(*) FROM books WHERE isbn = '9789990000021'"
            ).fetchone()[0]
            ok = (
                response.status_code == 200
                and "Import refused" in text
                and "line 3" in text
                and "copies must be a whole number between 1 and 20" in text
                and after == before
                and leaked == 0
            )
            return (
                ok,
                f"line 3 copies=99 refused; books/copies delta "
                f"{after['books'] - before['books']}/{after['copies'] - before['copies']}, clean row absent",
            )

        def test_import_duplicate_isbn():
            problems = []
            cases = [
                (
                    "title,author,isbn,category,copies\n"
                    "CSVIMPORT Dup DB,Author,9780000000001,Testing,1\n",
                    "line 2",
                ),
                (
                    "title,author,isbn,category,copies\n"
                    "CSVIMPORT Dup File A,Author,9789990000031,Testing,1\n"
                    "CSVIMPORT Dup File B,Author,9789990000031,Testing,1\n",
                    "line 3",
                ),
            ]
            for body, needle in cases:
                before = _import_counts()
                response = _upload(client, "/catalog/import", body.encode())
                text = response.get_data(as_text=True)
                after = _import_counts()
                if not (
                    "Import refused" in text
                    and "already exists" in text
                    and needle in text
                    and after == before
                ):
                    problems.append(f"needle={needle} text_ok={'already exists' in text}")
            return (
                not problems,
                "; ".join(problems[:2]) or "DB duplicate (line 2) and within-file duplicate (line 3) refused, zero delta",
            )

        def test_import_missing_and_malformed_rows():
            problems = []
            cases = [
                ("/catalog/import",
                 "title,author,isbn,category,copies\n"
                 ",Author,9789990000071,Testing,1\n", "title is required"),
                ("/catalog/import",
                 "title,author,isbn,category,copies\n"
                 "CSVIMPORT Short Row,Author,9789990000072\n",
                 "expected 5 columns, found 3"),
                ("/members/import",
                 "name,course,year_level\nCSVIMPORT No Course,,2\n",
                 "course is required"),
                ("/members/import",
                 "name,course,year_level\nCSVIMPORT Bad Year,BS CS,9\n",
                 "year_level must be 1, 2, 3, or 4"),
                ("/catalog/import",
                 "title,author,isbn,category,copies\n"
                 "CSVIMPORT Bad ISBN,Author,12345,Testing,1\n",
                 "ISBN must be a valid ISBN-10 or ISBN-13"),
            ]
            for path, body, needle in cases:
                before = _import_counts()
                response = _upload(client, path, body.encode())
                text = response.get_data(as_text=True)
                after = _import_counts()
                if not (
                    "Import refused" in text and needle in text and after == before
                ):
                    problems.append(f"{path} needle={needle!r} found={needle in text}")
            return (
                not problems,
                "; ".join(problems[:3]) or "missing fields, short row, bad year, malformed ISBN refused with reasons, zero delta",
            )

        def test_import_caps():
            problems = []
            before = _import_counts()
            many_rows = ["name,course,year_level"] + [
                f"CSVIMPORT Cap {i},BS CS,1" for i in range(1001)
            ]
            response = _upload(
                client, "/members/import", ("\n".join(many_rows) + "\n").encode()
            )
            text = response.get_data(as_text=True)
            after = _import_counts()
            if not (
                "Import refused" in text and "more than 1000 data rows" in text
                and after == before
            ):
                problems.append("row cap (1001 rows) not refused cleanly")
            before = _import_counts()
            huge = (
                "title,author,isbn,category,copies\n"
                + ("x" * (1024 * 1024 + 16))
                + ",Author,9789990000081,Testing,1\n"
            ).encode()
            response = _upload(client, "/catalog/import", huge)
            text = response.get_data(as_text=True)
            after = _import_counts()
            if not (
                response.status_code == 200
                and "Import refused" in text and "KiB limit" in text
                and after == before
            ):
                problems.append(f"byte cap status={response.status_code}")
            return (
                not problems,
                "; ".join(problems[:2]) or "1001 rows and >1 MiB file refused cleanly (no 500), zero delta",
            )

        def test_import_bom_tolerated():
            before = _import_counts()
            payload = b"\xef\xbb\xbf" + (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Bom Book,Author,9789990000041,Testing,1\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            ok = (
                "Imported 1 book(s)" in text
                and after["books"] == before["books"] + 1
                and after["copies"] == before["copies"] + 1
            )
            return ok, f"UTF-8 BOM file imported; books {before['books']}->{after['books']}"

        def test_import_blank_lines_skipped():
            before = _import_counts()
            payload = (
                "title,author,isbn,category,copies\n"
                "\n"
                "CSVIMPORT Blank One,Author,9789990000051,Testing,1\n"
                "   \n"
                "CSVIMPORT Blank Two,Author,9789990000052,Testing,2\n"
                ",,,,\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            ok = (
                "Imported 2 book(s) with 3 copies" in text
                and after["books"] == before["books"] + 2
                and after["copies"] == before["copies"] + 3
            )
            return ok, "blank lines skipped; 2 books / 3 copies imported"

        def test_import_export_format_round_trip():
            problems = []
            before = _import_counts()
            payload = (
                "book_id,title,author,isbn,category,total_copies,"
                "available_copies,on_loan_copies\n"
                "777,CSVIMPORT Export Book,Author,9789990000061,Testing,2,2,0\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            if not (
                "Imported 1 book(s) with 2 copies" in text
                and after["books"] == before["books"] + 1
            ):
                problems.append("books export-format file did not import")
            before = _import_counts()
            payload = (
                "member_id,name,course,year_level,total_loans,"
                "active_loans,overdue_loans\n"
                "888,CSVIMPORT Export Person,BS IT,3,0,0,0\n"
            ).encode()
            response = _upload(client, "/members/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            if not (
                "Imported 1 member(s)" in text
                and after["members"] == before["members"] + 1
            ):
                problems.append("members export-format file did not import")
            return (
                not problems,
                "; ".join(problems[:2]) or "PR-32 export-format files re-import unchanged (ids/derived columns ignored)",
            )

        def test_import_authz():
            problems = []
            payload = (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Authz,Author,9789990000091,Testing,1\n"
            ).encode()
            app_module.app.config["TESTING"] = False
            try:
                before = _import_counts()
                anon = app_module.app.test_client()
                for path in ("/catalog/import", "/members/import"):
                    response = anon.post(
                        path,
                        data={"csv_file": (io.BytesIO(payload), "x.csv")},
                        content_type="multipart/form-data",
                    )
                    location = response.headers.get("Location", "")
                    if response.status_code != 302 or "/login" not in location:
                        problems.append(
                            f"anon {path} status={response.status_code} location={location}"
                        )
                student = app_module.app.test_client()
                student.post(
                    "/login", data={"username": "student", "password": "student123"}
                )
                for path in ("/catalog/import", "/members/import"):
                    response = student.post(
                        path,
                        data={"csv_file": (io.BytesIO(payload), "x.csv")},
                        content_type="multipart/form-data",
                    )
                    if response.status_code != 302:
                        problems.append(f"student {path} status={response.status_code}")
                librarian = app_module.app.test_client()
                librarian.post(
                    "/login",
                    data={"username": "librarian", "password": "library123"},
                )
                for path in ("/catalog/import", "/members/import"):
                    response = _upload(librarian, path, payload, token=None)
                    if response.status_code != 400:
                        problems.append(f"librarian tokenless {path} status={response.status_code}")
                response = _upload(librarian, "/catalog/import", payload, token="wrong-token")
                if response.status_code != 400:
                    problems.append(f"librarian wrong-token status={response.status_code}")
                after = _import_counts()
                if after != before:
                    problems.append(f"authz attempts changed counts {before}->{after}")
            finally:
                app_module.app.config["TESTING"] = True
            return (
                not problems,
                "; ".join(problems[:3]) or "anon->login, student refused, librarian tokenless/wrong-token 400 on both kinds, zero delta",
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
        run_test("CSV import: books happy path (books+copies, fields exact)", test_import_books_happy)
        run_test("CSV import: members happy path (no portal accounts)", test_import_members_happy)
        run_test("CSV import: bad header refused, zero delta", test_import_bad_header)
        run_test("CSV import: one bad row in many imports nothing", test_import_one_bad_row_all_or_nothing)
        run_test("CSV import: duplicate ISBN vs DB and within file refused", test_import_duplicate_isbn)
        run_test("CSV import: missing/malformed rows refused with reasons", test_import_missing_and_malformed_rows)
        run_test("CSV import: row and byte caps refused cleanly", test_import_caps)
        run_test("CSV import: UTF-8 BOM file imports", test_import_bom_tolerated)
        run_test("CSV import: blank lines skipped", test_import_blank_lines_skipped)
        run_test("CSV import: export-format files re-import (round-trip)", test_import_export_format_round_trip)
        run_test("CSV import: anon/student/tokenless authz on both kinds", test_import_authz)

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
