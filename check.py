"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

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
        # Portal account admin (librarian creates/resets/removes the
        # student login linked to a member). These records log in for
        # real, so TESTING is off inside each one (the auto-librarian
        # bypass would otherwise mask anon/student refusals) and restored
        # in finally. Passwords are fake fixtures for this throwaway DB.
        # Run order matters: create -> refusals -> reset -> remove.
        # ------------------------------------------------------------------
        PORTAL_MEMBER = 2  # Benjie Cruz: seeded member with no account
        PORTAL_USERNAME = "benjie.cruz"
        PORTAL_PW1 = "temporary-pass-12"
        PORTAL_PW2 = "replacement-pass-9"
        PORTAL_SHORT_PW = "x9!un1que"

        def _portal_token(c, path):
            page = c.get(path)
            match = re.search(
                r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)
            )
            return match.group(1) if match else ""

        def _portal_login(c, username, password):
            return c.post(
                "/login",
                data={"username": username, "password": password},
                follow_redirects=True,
            )

        def _portal_lib_client():
            c = app_module.app.test_client()
            _portal_login(c, "librarian", "library123")
            return c

        def _portal_row(member_id):
            return conn.execute(
                "SELECT id, username, password_hash, role, display_name "
                "FROM users WHERE member_id = ? ORDER BY id LIMIT 1",
                (member_id,),
            ).fetchone()

        def test_portal_admin_refuses_anon_and_student():
            app_module.app.config["TESTING"] = False
            try:
                before = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                anon = app_module.app.test_client()
                anon_get = anon.get(f"/members/{PORTAL_MEMBER}")
                anon_post = anon.post(
                    f"/members/{PORTAL_MEMBER}/portal/create",
                    data={
                        "username": "anontry1",
                        "password": "anon-fixture-12",
                        "confirm_password": "anon-fixture-12",
                    },
                )
                student = app_module.app.test_client()
                _portal_login(student, "student", "student123")
                student_get = student.get("/members")
                with student.session_transaction() as sess:
                    sess["_csrf_token"] = "student-fixture-token"
                student_posts = [
                    student.post(
                        f"/members/{PORTAL_MEMBER}/portal/{action}",
                        data={"csrf_token": "student-fixture-token"},
                    )
                    for action in ("create", "reset", "remove")
                ]
                after = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                ok = (
                    anon_get.status_code == 302
                    and "/login" in anon_get.headers.get("Location", "")
                    and anon_post.status_code == 302
                    and "/login" in anon_post.headers.get("Location", "")
                    and student_get.status_code == 302
                    and all(r.status_code == 302 for r in student_posts)
                    and after == before
                )
                return ok, (
                    f"anon GET={anon_get.status_code} POST={anon_post.status_code} "
                    f"-> login; student GET={student_get.status_code}, "
                    f"POSTs={[r.status_code for r in student_posts]} -> refused, "
                    f"users {before}->{after}"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_create_happy_path_and_scoped_login():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                page = lib.get(f"/members/{PORTAL_MEMBER}")
                page_text = page.get_data(as_text=True)
                token = _portal_token(lib, f"/members/{PORTAL_MEMBER}")
                created = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/create",
                    data={
                        "username": PORTAL_USERNAME,
                        "password": PORTAL_PW1,
                        "confirm_password": PORTAL_PW1,
                        "csrf_token": token,
                    },
                    follow_redirects=True,
                )
                created_text = created.get_data(as_text=True)
                row = _portal_row(PORTAL_MEMBER)
                row_ok = (
                    row is not None
                    and row["username"] == PORTAL_USERNAME
                    and row["role"] == "student"
                    and row["display_name"] == "Benjie Cruz"
                    and row["password_hash"].startswith("pbkdf2:")
                    and PORTAL_PW1 not in row["password_hash"]
                )
                student = app_module.app.test_client()
                _portal_login(student, PORTAL_USERNAME, PORTAL_PW1)
                loans_text = student.get("/my-loans").get_data(as_text=True)
                own_ok = (
                    "Discrete Mathematics and Its Applications" in loans_text
                    and "Database System Concepts" in loans_text
                )
                other_absent = "Mathematics for Computer Science" not in loans_text
                list_text = lib.get("/members").get_data(as_text=True)
                ok = (
                    "No portal account" in page_text
                    and "Portal account created" in created_text
                    and row_ok
                    and own_ok
                    and other_absent
                    and PORTAL_USERNAME in list_text
                )
                return ok, (
                    f"member {PORTAL_MEMBER} had no account, created "
                    f"{PORTAL_USERNAME} (role/display from member row, hashed); "
                    f"new student sees own loans only on /my-loans; "
                    f"members list shows the username"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_create_refusals_preserve_without_password():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                token = _portal_token(lib, "/members/3")
                dup_pw = "do-not-show-123"
                dup = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "BENJIE.CRUZ",
                        "password": dup_pw,
                        "confirm_password": dup_pw,
                        "csrf_token": token,
                    },
                )
                dup_text = dup.get_data(as_text=True)
                linked = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/create",
                    data={
                        "username": "someoneelse",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                short = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "carla.d",
                        "password": PORTAL_SHORT_PW,
                        "confirm_password": PORTAL_SHORT_PW,
                        "csrf_token": token,
                    },
                )
                short_text = short.get_data(as_text=True)
                mismatch = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "carla.d",
                        "password": "valid-pass-12345",
                        "confirm_password": "valid-pass-99999",
                        "csrf_token": token,
                    },
                )
                linked_text = linked.get_data(as_text=True)
                bad_name = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                spaced = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "bad name",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                long_name = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "x" * 65,
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                # Locked DB: BEGIN IMMEDIATE fails after the busy timeout;
                # the refusal must stay graceful (200), never a 500 from an
                # unguarded ROLLBACK with no transaction active.
                lock_conn = sqlite3.connect(db_path, isolation_level=None)
                try:
                    lock_conn.execute("BEGIN IMMEDIATE")
                    locked = lib.post(
                        "/members/3/portal/create",
                        data={
                            "username": "carla.d",
                            "password": "valid-fixture-12",
                            "confirm_password": "valid-fixture-12",
                            "csrf_token": token,
                        },
                    )
                finally:
                    if lock_conn.in_transaction:
                        lock_conn.execute("ROLLBACK")
                    lock_conn.close()
                locked_ok = (
                    locked.status_code == 200
                    and "database rejected" in locked.get_data(as_text=True)
                )
                ok = (
                    "already taken" in dup_text
                    and 'value="BENJIE.CRUZ"' in dup_text
                    and dup_pw not in dup_text
                    and "already has a portal account" in linked_text
                    and "someoneelse" in linked_text
                    and "at least 12" in short_text
                    and 'value="carla.d"' in short_text
                    and PORTAL_SHORT_PW not in short_text
                    and "do not match" in mismatch.get_data(as_text=True)
                    and "username is required" in bad_name.get_data(as_text=True)
                    and "cannot contain spaces" in spaced.get_data(as_text=True)
                    and "at most 64" in long_name.get_data(as_text=True)
                    and locked_ok
                    and _portal_row(3) is None
                )
                return ok, (
                    "duplicate (case-insensitive), already-linked (attempted "
                    "username named in refusal), empty/spaced/over-64 username, "
                    "short, mismatched and locked-DB creates refused gracefully; "
                    "username preserved, typed passwords absent, none created"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_reset_old_fails_new_works():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                token = _portal_token(lib, f"/members/{PORTAL_MEMBER}")
                before_hash = _portal_row(PORTAL_MEMBER)["password_hash"]
                short = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/reset",
                    data={
                        "password": PORTAL_SHORT_PW,
                        "confirm_password": PORTAL_SHORT_PW,
                        "csrf_token": token,
                    },
                )
                short_ok = (
                    "at least 12" in short.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER)["password_hash"] == before_hash
                )
                reuse = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/reset",
                    data={
                        "password": PORTAL_PW1,
                        "confirm_password": PORTAL_PW1,
                        "csrf_token": token,
                    },
                )
                reuse_ok = (
                    "must differ" in reuse.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER)["password_hash"] == before_hash
                )
                reset = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/reset",
                    data={
                        "password": PORTAL_PW2,
                        "confirm_password": PORTAL_PW2,
                        "csrf_token": token,
                    },
                    follow_redirects=True,
                )
                reset_ok = (
                    "Temporary password reset" in reset.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER)["password_hash"] != before_hash
                )
                old_client = app_module.app.test_client()
                old_login = _portal_login(old_client, PORTAL_USERNAME, PORTAL_PW1)
                old_fails = "Invalid username or password" in old_login.get_data(
                    as_text=True
                )
                new_client = app_module.app.test_client()
                _portal_login(new_client, PORTAL_USERNAME, PORTAL_PW2)
                new_text = new_client.get("/my-loans").get_data(as_text=True)
                new_works = "Database System Concepts" in new_text
                ok = short_ok and reuse_ok and reset_ok and old_fails and new_works
                return ok, (
                    "short and reused resets refused (hash unchanged); valid "
                    "reset: old password rejected at login, new one reaches "
                    "the member's own loans"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_remove_keeps_member_and_loans():
            app_module.app.config["TESTING"] = False
            try:
                loans_before = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE member_id = ?",
                    (PORTAL_MEMBER,),
                ).fetchone()[0]
                lib = _portal_lib_client()
                token = _portal_token(lib, f"/members/{PORTAL_MEMBER}")
                removed = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/remove",
                    data={"csrf_token": token},
                    follow_redirects=True,
                )
                member_row = conn.execute(
                    "SELECT id, name FROM members WHERE id = ?",
                    (PORTAL_MEMBER,),
                ).fetchone()
                loans_after = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE member_id = ?",
                    (PORTAL_MEMBER,),
                ).fetchone()[0]
                gone_client = app_module.app.test_client()
                gone_login = _portal_login(gone_client, PORTAL_USERNAME, PORTAL_PW2)
                ok = (
                    "Removed the portal account" in removed.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER) is None
                    and member_row is not None
                    and member_row["name"] == "Benjie Cruz"
                    and loans_after == loans_before
                    and "Invalid username or password" in gone_login.get_data(
                        as_text=True
                    )
                )
                return ok, (
                    f"account deleted and its login fails; member row intact, "
                    f"loans for member {PORTAL_MEMBER} stayed {loans_before}"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_remove_guards_and_link_evidence():
            from werkzeug.security import generate_password_hash

            app_module.app.config["TESTING"] = False
            try:
                unlinked_roles = [
                    row[0]
                    for row in conn.execute(
                        "SELECT role FROM users WHERE member_id IS NULL ORDER BY id"
                    )
                ]
                # Evidence for skipping link UI: the only unlinked seeded
                # user is the librarian; no unlinked student account exists
                # to link (remove deletes the row, it never unlinks).
                # Precondition: seeded entry points create member 1 before
                # the support schema, so the seeded student starts linked;
                # a database seeded without member 1 would leave it
                # unlinked with no UI remedy — accepted on this branch.
                evidence_ok = unlinked_roles == ["librarian"]
                conn.execute(
                    "INSERT INTO users (username, password_hash, role, "
                    "member_id, display_name) VALUES (?, ?, 'librarian', 3, "
                    "'Second Librarian')",
                    (
                        "librarian2",
                        generate_password_hash(
                            "second-fixture-12", method="pbkdf2:sha256"
                        ),
                    ),
                )
                lib = _portal_lib_client()
                # Token from a student-account page: the librarian-linked
                # member 3 card renders no forms (asserted below).
                token3 = _portal_token(lib, "/members/1")
                page3_text = lib.get("/members/3").get_data(as_text=True)
                ui_ok = (
                    "Reset temporary password" not in page3_text
                    and "Remove portal account" not in page3_text
                    and "not changed from a member record" in page3_text
                )
                librarian_try = lib.post(
                    "/members/3/portal/remove", data={"csrf_token": token3}
                )
                librarian_reset = lib.post(
                    "/members/3/portal/reset",
                    data={
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token3,
                    },
                )
                librarian_ok = (
                    "librarian accounts are not removed"
                    in librarian_try.get_data(as_text=True)
                    and "student portal accounts only"
                    in librarian_reset.get_data(as_text=True)
                    and _portal_row(3)["username"] == "librarian2"
                )
                conn.execute("DELETE FROM users WHERE username = 'librarian2'")
                conn.execute(
                    "UPDATE users SET member_id = 4 WHERE username = 'librarian'"
                )
                librarian_count = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'librarian'"
                ).fetchone()[0]
                token4 = _portal_token(lib, "/members/1")
                self_try = lib.post(
                    "/members/4/portal/remove", data={"csrf_token": token4}
                )
                self_ok = (
                    "your own account" in self_try.get_data(as_text=True)
                    and conn.execute(
                        "SELECT COUNT(*) FROM users WHERE username = 'librarian'"
                    ).fetchone()[0]
                    == 1
                )
                conn.execute(
                    "UPDATE users SET member_id = NULL WHERE username = 'librarian'"
                )
                ok = (
                    evidence_ok
                    and ui_ok
                    and librarian_ok
                    and self_ok
                    and librarian_count == 1
                )
                return ok, (
                    f"unlinked seeded roles={unlinked_roles} (no unlinked "
                    f"student to link); librarian card shows no reset/remove "
                    f"forms and direct POSTs are refused; sole librarian "
                    f"(count={librarian_count}) self-removal refused, remains"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_tokenless_posts_are_400():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                _portal_token(lib, "/members/3")  # session holds a token;
                # the POSTs below simply omit the field.
                create = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "carla.d",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                    },
                )
                reset = lib.post(
                    "/members/1/portal/reset",
                    data={
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                    },
                )
                remove = lib.post("/members/1/portal/remove", data={})
                ok = (
                    create.status_code == 400
                    and reset.status_code == 400
                    and remove.status_code == 400
                    and _portal_row(3) is None
                    and _portal_row(1) is not None
                )
                return ok, (
                    f"tokenless create={create.status_code}, "
                    f"reset={reset.status_code}, remove={remove.status_code}; "
                    f"no account created, reset, or removed"
                )
            finally:
                app_module.app.config["TESTING"] = True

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
            "portal admin refuses anon and student GET and POSTs",
            test_portal_admin_refuses_anon_and_student,
        )
        run_test(
            "portal create happy path and scoped student login",
            test_portal_create_happy_path_and_scoped_login,
        )
        run_test(
            "portal create refusals preserve username, never password",
            test_portal_create_refusals_preserve_without_password,
        )
        run_test(
            "portal reset: old password fails, new one works",
            test_portal_reset_old_fails_new_works,
        )
        run_test(
            "portal remove keeps member record and loans",
            test_portal_remove_keeps_member_and_loans,
        )
        run_test(
            "portal remove guards librarian and self; no unlinked student",
            test_portal_remove_guards_and_link_evidence,
        )
        run_test("portal tokenless POSTs are 400", test_portal_tokenless_posts_are_400)

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
