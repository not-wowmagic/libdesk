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
        # Login throttling and password policy (PR-6)
        # These records log in for real: TESTING is switched off so they pass
        # both while the TESTING auto-login bypass exists and after it is
        # removed. Every record uses its own attempted username and source
        # IP (TEST-NET-2, RFC 5737) so throttle keys never pollute each other
        # or the shared harness logins. Passwords below are fake fixtures
        # for this throwaway database only.
        # ------------------------------------------------------------------
        def pr6_login(c, username, password, ip):
            return c.post(
                "/login",
                data={"username": username, "password": password},
                environ_overrides={"REMOTE_ADDR": ip},
            )

        def pr6_create_user(username, password):
            from werkzeug.security import generate_password_hash

            conn.execute(
                "INSERT INTO users (username, password_hash, role, display_name) "
                "VALUES (?, ?, 'student', ?)",
                (
                    username,
                    generate_password_hash(password, method="pbkdf2:sha256"),
                    username,
                ),
            )
            return conn.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()[0]

        def pr6_password_hash(user_id):
            return conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()[0]

        def pr6_login_and_change(username, current, new, confirm, ip):
            c = app_module.app.test_client()
            pr6_login(c, username, current, ip)
            return c, c.post(
                "/settings/password",
                data={
                    "current_password": current,
                    "new_password": new,
                    "confirm_password": confirm,
                },
                follow_redirects=True,
            )

        def test_login_throttle_unknown_user():
            app_module.app.config["TESTING"] = False
            try:
                c = app_module.app.test_client()
                failures = [
                    pr6_login(c, "pr6ghostthrottle", "pr6-wrong-fixture",
                              "198.51.100.11")
                    for _ in range(app_module.LOGIN_MAX_FAILURES)
                ]
                throttled = pr6_login(c, "pr6ghostthrottle",
                                      "pr6-wrong-fixture", "198.51.100.11")
                body = throttled.get_data(as_text=True)
                ok = (
                    all(r.status_code == 200 for r in failures)
                    and all(
                        "Invalid username or password." in r.get_data(as_text=True)
                        for r in failures
                    )
                    and throttled.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE in body
                )
                return (
                    ok,
                    f"max={app_module.LOGIN_MAX_FAILURES}; attempt "
                    f"{app_module.LOGIN_MAX_FAILURES + 1} status="
                    f"{throttled.status_code}, throttled message shown",
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_blocks_correct_password():
            app_module.app.config["TESTING"] = False
            try:
                pr6_create_user("pr6knownthrottle", "Pr6KnownFixture!1")
                c = app_module.app.test_client()
                for _ in range(app_module.LOGIN_MAX_FAILURES):
                    pr6_login(c, "pr6knownthrottle", "pr6-wrong-fixture",
                              "198.51.100.22")
                throttled = pr6_login(c, "pr6knownthrottle",
                                      "Pr6KnownFixture!1", "198.51.100.22")
                body = throttled.get_data(as_text=True)
                ok = (
                    throttled.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE in body
                )
                return ok, (
                    f"correct password while throttled: status="
                    f"{throttled.status_code}"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_does_not_enumerate_users():
            app_module.app.config["TESTING"] = False
            try:
                pr6_create_user("pr6enumknown", "Pr6EnumFixture!1")
                c = app_module.app.test_client()
                for _ in range(app_module.LOGIN_MAX_FAILURES):
                    pr6_login(c, "pr6enumghost", "pr6-wrong-fixture",
                              "198.51.100.33")
                    pr6_login(c, "pr6enumknown", "pr6-wrong-fixture",
                              "198.51.100.34")
                unknown = pr6_login(c, "pr6enumghost", "pr6-wrong-fixture",
                                    "198.51.100.33")
                known = pr6_login(c, "pr6enumknown", "pr6-wrong-fixture",
                                  "198.51.100.34")
                unknown_body = unknown.get_data(as_text=True)
                known_body = known.get_data(as_text=True)
                ok = (
                    unknown.status_code == known.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE in unknown_body
                    and app_module.LOGIN_THROTTLED_MESSAGE in known_body
                    and "Invalid username or password." not in unknown_body
                    and "Invalid username or password." not in known_body
                )
                return ok, (
                    "unknown and known both status 429 with the same "
                    "throttle message"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_success_clears_failures():
            app_module.app.config["TESTING"] = False
            try:
                pr6_create_user("pr6clearuser", "Pr6ClearFixture!1")
                ip = "198.51.100.44"
                near_limit = app_module.LOGIN_MAX_FAILURES - 1
                c = app_module.app.test_client()
                for _ in range(near_limit):
                    pr6_login(c, "pr6clearuser", "pr6-wrong-fixture", ip)
                signed_in = pr6_login(c, "pr6clearuser", "Pr6ClearFixture!1", ip)
                fresh = app_module.app.test_client()
                after = [
                    pr6_login(fresh, "pr6clearuser", "pr6-wrong-fixture", ip)
                    for _ in range(near_limit)
                ]
                ok = (
                    signed_in.status_code == 302
                    and all(r.status_code == 200 for r in after)
                    and all(
                        "Invalid username or password." in r.get_data(as_text=True)
                        for r in after
                    )
                )
                return ok, (
                    f"{near_limit} failures, sign-in status="
                    f"{signed_in.status_code}, then {near_limit} more failures "
                    f"without throttling"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_rejects_short():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6shortuser", "Pr6CurrentFixture!1")
                before = pr6_password_hash(user_id)
                _, page = pr6_login_and_change(
                    "pr6shortuser", "Pr6CurrentFixture!1",
                    "Abcdefg1!xy", "Abcdefg1!xy", "198.51.100.55",
                )
                text = page.get_data(as_text=True)
                ok = (
                    f"at least {app_module.MIN_PASSWORD_LENGTH} characters" in text
                    and pr6_password_hash(user_id) == before
                )
                return ok, "11-character new password rejected, hash unchanged"
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_rejects_reuse():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6reuseuser", "Pr6CurrentFixture!2")
                before = pr6_password_hash(user_id)
                _, page = pr6_login_and_change(
                    "pr6reuseuser", "Pr6CurrentFixture!2",
                    "Pr6CurrentFixture!2", "Pr6CurrentFixture!2",
                    "198.51.100.56",
                )
                text = page.get_data(as_text=True)
                ok = (
                    "must differ from your current password" in text
                    and pr6_password_hash(user_id) == before
                )
                return ok, "reused current password rejected, hash unchanged"
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_absent_current_and_mismatch_still_refused():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6guarduser", "Pr6CurrentFixture!3")
                before = pr6_password_hash(user_id)
                c = app_module.app.test_client()
                pr6_login(c, "pr6guarduser", "Pr6CurrentFixture!3",
                          "198.51.100.57")
                wrong_current = c.post(
                    "/settings/password",
                    data={
                        "current_password": "pr6-wrong-fixture",
                        "new_password": "Pr6NewValidFixture!3",
                        "confirm_password": "Pr6NewValidFixture!3",
                    },
                    follow_redirects=True,
                ).get_data(as_text=True)
                mismatch = c.post(
                    "/settings/password",
                    data={
                        "current_password": "Pr6CurrentFixture!3",
                        "new_password": "Pr6NewValidFixture!3",
                        "confirm_password": "Pr6NewValidFixture!4",
                    },
                    follow_redirects=True,
                ).get_data(as_text=True)
                ok = (
                    "current password is incorrect" in wrong_current
                    and "do not match" in mismatch
                    and pr6_password_hash(user_id) == before
                )
                return ok, "wrong current and mismatched confirm still refused"
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_valid_rotates_session():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6rotateuser", "Pr6CurrentFixture!5")
                before = pr6_password_hash(user_id)
                c = app_module.app.test_client()
                pr6_login(c, "pr6rotateuser", "Pr6CurrentFixture!5",
                          "198.51.100.58")
                with c.session_transaction() as sess:
                    sess["pr6_sentinel"] = "planted-before-change"
                page = c.post(
                    "/settings/password",
                    data={
                        "current_password": "Pr6CurrentFixture!5",
                        "new_password": "Pr6RotatedFixture!5",
                        "confirm_password": "Pr6RotatedFixture!5",
                    },
                    follow_redirects=True,
                )
                text = page.get_data(as_text=True)
                with c.session_transaction() as sess:
                    rotated = (
                        "pr6_sentinel" not in sess
                        and sess.get("user_id") == user_id
                    )
                old_login = pr6_login(
                    app_module.app.test_client(), "pr6rotateuser",
                    "Pr6CurrentFixture!5", "198.51.100.59",
                )
                new_login = pr6_login(
                    app_module.app.test_client(), "pr6rotateuser",
                    "Pr6RotatedFixture!5", "198.51.100.60",
                )
                ok = (
                    "Password changed." in text
                    and rotated
                    and pr6_password_hash(user_id) != before
                    and old_login.status_code == 200
                    and "Invalid username or password."
                    in old_login.get_data(as_text=True)
                    and new_login.status_code == 302
                )
                return ok, (
                    "valid >=12 change accepted, sentinel session key gone, "
                    "fresh user_id only, old password refused, new accepted"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_ip_and_username_keys():
            app_module.app.config["TESTING"] = False
            try:
                c = app_module.app.test_client()
                for _ in range(app_module.LOGIN_MAX_FAILURES):
                    pr6_login(c, "pr6keyusera", "pr6-wrong-fixture",
                              "198.51.100.71")
                # A different attempted username from the same IP is
                # throttled by the IP key alone.
                by_ip = pr6_login(c, "pr6keyuserb", "pr6-wrong-fixture",
                                  "198.51.100.71")
                # The first username from a fresh IP is throttled by the
                # username key alone.
                by_user = pr6_login(c, "pr6keyusera", "pr6-wrong-fixture",
                                    "198.51.100.72")
                ok = (
                    by_ip.status_code == 429
                    and by_user.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE
                    in by_ip.get_data(as_text=True)
                    and app_module.LOGIN_THROTTLED_MESSAGE
                    in by_user.get_data(as_text=True)
                )
                return ok, (
                    "same IP/new username throttled; new IP/same username "
                    "throttled"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_concurrent_burst_capped():
            app_module.app.config["TESTING"] = False
            try:
                from concurrent.futures import ThreadPoolExecutor

                pr6_create_user("pr6burstuser", "Pr6BurstFixture!1")

                def attempt(_n):
                    c = app_module.app.test_client()
                    return pr6_login(
                        c, "pr6burstuser", "pr6-wrong-fixture", "198.51.100.73"
                    ).status_code

                total = 20
                with ThreadPoolExecutor(max_workers=10) as pool:
                    codes = list(pool.map(attempt, range(total)))
                allowed = codes.count(200)
                throttled = codes.count(429)
                ok = (
                    allowed == app_module.LOGIN_MAX_FAILURES
                    and throttled == total - app_module.LOGIN_MAX_FAILURES
                )
                return ok, (
                    f"{total} concurrent wrong attempts: {allowed} verified, "
                    f"{throttled} throttled"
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
            "login throttles an unknown user after the failure limit",
            test_login_throttle_unknown_user,
        )
        run_test(
            "login throttle blocks even the correct password",
            test_login_throttle_blocks_correct_password,
        )
        run_test(
            "throttle response does not enumerate users",
            test_login_throttle_does_not_enumerate_users,
        )
        run_test(
            "successful login clears login failures",
            test_login_success_clears_failures,
        )
        run_test(
            "password change rejects a new password under 12 characters",
            test_password_change_rejects_short,
        )
        run_test(
            "password change rejects reusing the current password",
            test_password_change_rejects_reuse,
        )
        run_test(
            "password change still refuses wrong current and mismatch",
            test_password_change_absent_current_and_mismatch_still_refused,
        )
        run_test(
            "valid password change rotates the session",
            test_password_change_valid_rotates_session,
        )
        run_test(
            "login throttle triggers on the IP key and the username key",
            test_login_throttle_ip_and_username_keys,
        )
        run_test(
            "concurrent login burst cannot bypass the throttle",
            test_login_throttle_concurrent_burst_capped,
        )

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
