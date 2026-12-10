"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from werkzeug.security import check_password_hash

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
        # Dev-mode test configuration: LIBDESK_DEV=1 is the ONLY way demo
        # accounts are seeded, so the checks below run with it on for the
        # main database. Non-dev records further down flip it off locally
        # (and restore it), never relying on any TESTING bypass.
        os.environ["LIBDESK_DEV"] = "1"
        seed.seed_database(db_path, verbose=False)

        app_module.app.config.update(
            TESTING=True,
            DEV_MODE=True,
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
        # Demo gating (LIBDESK_DEV=1 only) and first-librarian bootstrap
        # ------------------------------------------------------------------
        _GATE_ENV_KEYS = (
            "LIBDESK_DEV",
            "LIBDESK_BOOTSTRAP_USERNAME",
            "LIBDESK_BOOTSTRAP_PASSWORD",
            "LIBDESK_BOOTSTRAP_DISPLAY_NAME",
        )

        def _save_gate_env():
            return {key: os.environ.get(key) for key in _GATE_ENV_KEYS}

        def _restore_gate_env(saved):
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        def _fresh_user_rows(filename, env):
            """Ensure support schema on a fresh DB under *env*; return rows.

            *env* values of None remove the variable. Rows are
            (username, role, password_hash, display_name).
            """
            from support import ensure_support_schema

            saved = _save_gate_env()
            try:
                for key, value in env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                conn_fresh = sqlite3.connect(Path(temp_dir) / filename)
                try:
                    ensure_support_schema(conn_fresh)
                    conn_fresh.commit()
                    return conn_fresh.execute(
                        "SELECT username, role, password_hash, display_name "
                        "FROM users ORDER BY id"
                    ).fetchall()
                finally:
                    conn_fresh.close()
            finally:
                _restore_gate_env(saved)

        def test_demo_seeding_gate():
            dev_rows = _fresh_user_rows(
                "gate-dev.db",
                {
                    "LIBDESK_DEV": "1",
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            nondev_rows = _fresh_user_rows(
                "gate-nondeven.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            # Only exactly "1" enables demo mode; other truthy-looking
            # values must not seed demo accounts either.
            also_rows = _fresh_user_rows(
                "gate-notone.db",
                {
                    "LIBDESK_DEV": "true",
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            dev_names = [row[0] for row in dev_rows]
            ok = (
                dev_names == ["librarian", "student"]
                and [row[1] for row in dev_rows] == ["librarian", "student"]
                and nondev_rows == []
                and also_rows == []
            )
            return (
                ok,
                f"LIBDESK_DEV=1 users={dev_names}; non-dev users="
                f"{[row[0] for row in nondev_rows]}; LIBDESK_DEV=true users="
                f"{[row[0] for row in also_rows]}",
            )

        def test_login_demo_box_dev_only():
            # TESTING is forced off so no test bypass can mask the real
            # login page; DEV_MODE alone drives the demo box.
            saved_testing = app_module.app.config.get("TESTING")
            saved_dev = app_module.app.config.get("DEV_MODE")
            app_module.app.config["TESTING"] = False
            try:
                app_module.app.config["DEV_MODE"] = False
                nondev_page = app_module.app.test_client().get("/login")
                nondev_text = nondev_page.get_data(as_text=True)
                app_module.app.config["DEV_MODE"] = True
                dev_page = app_module.app.test_client().get("/login")
                dev_text = dev_page.get_data(as_text=True)
            finally:
                app_module.app.config["TESTING"] = saved_testing
                app_module.app.config["DEV_MODE"] = saved_dev
            ok = (
                nondev_page.status_code == 200
                and "Demo accounts" not in nondev_text
                and "library123" not in nondev_text
                and dev_page.status_code == 200
                and "Demo accounts" in dev_text
                and "library123" in dev_text
            )
            return (
                ok,
                f"non-dev /login -> {nondev_page.status_code}, demo box "
                f"shown={'Demo accounts' in nondev_text}; dev /login -> "
                f"{dev_page.status_code}, demo box shown="
                f"{'Demo accounts' in dev_text}",
            )

        def test_demo_credentials_rejected_nondeven():
            nondb = Path(temp_dir) / "gate-login.db"
            rows = _fresh_user_rows(
                "gate-login.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            saved_env = _save_gate_env()
            saved_config = {
                key: app_module.app.config.get(key)
                for key in ("DB_PATH", "TESTING", "DEV_MODE")
            }
            try:
                os.environ.pop("LIBDESK_DEV", None)
                os.environ.pop("LIBDESK_BOOTSTRAP_PASSWORD", None)
                app_module.app.config.update(
                    DB_PATH=str(nondb), TESTING=False, DEV_MODE=False
                )
                fresh = app_module.app.test_client()
                login_page = fresh.get("/login")
                attempt = fresh.post(
                    "/login",
                    data={"username": "librarian", "password": "library123"},
                    follow_redirects=False,
                )
                text = attempt.get_data(as_text=True)
            finally:
                _restore_gate_env(saved_env)
                app_module.app.config.update(saved_config)
            ok = (
                rows == []
                and login_page.status_code == 200
                and "Demo accounts" not in login_page.get_data(as_text=True)
                and attempt.status_code == 200
                and "Invalid username or password." in text
            )
            return (
                ok,
                f"non-dev DB users={[row[0] for row in rows]}; demo login "
                f"attempt -> {attempt.status_code}, rejected="
                f"{'Invalid username or password.' in text}",
            )

        def test_bootstrap_first_librarian():
            absent_rows = _fresh_user_rows(
                "boot-absent.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            short_rows = _fresh_user_rows(
                "boot-short.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": "short7!",
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            created = _fresh_user_rows(
                "boot-created.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": "bootstrap-check-pass-1",
                    "LIBDESK_BOOTSTRAP_USERNAME": "chief",
                    "LIBDESK_BOOTSTRAP_DISPLAY_NAME": "Chief Librarian",
                },
            )
            # Idempotency: re-running ensure on the same DB with a
            # DIFFERENT bootstrap password must not overwrite the hash.
            from support import ensure_support_schema

            saved = _save_gate_env()
            try:
                os.environ.pop("LIBDESK_DEV", None)
                os.environ["LIBDESK_BOOTSTRAP_PASSWORD"] = (
                    "bootstrap-check-pass-2"
                )
                os.environ["LIBDESK_BOOTSTRAP_USERNAME"] = "chief"
                os.environ["LIBDESK_BOOTSTRAP_DISPLAY_NAME"] = "Chief Librarian"
                conn_boot = sqlite3.connect(Path(temp_dir) / "boot-created.db")
                try:
                    ensure_support_schema(conn_boot)
                    conn_boot.commit()
                    rerun_rows = conn_boot.execute(
                        "SELECT username, role, password_hash, display_name "
                        "FROM users ORDER BY id"
                    ).fetchall()
                finally:
                    conn_boot.close()
            finally:
                _restore_gate_env(saved)

            created_ok = (
                len(created) == 1
                and created[0][0] == "chief"
                and created[0][1] == "librarian"
                and created[0][3] == "Chief Librarian"
                and check_password_hash(
                    created[0][2], "bootstrap-check-pass-1"
                )
                and not check_password_hash(
                    created[0][2], "wrong-password-xyz"
                )
            )
            idempotent_ok = (
                len(rerun_rows) == 1
                and rerun_rows[0][2] == created[0][2]
                and not check_password_hash(
                    rerun_rows[0][2], "bootstrap-check-pass-2"
                )
            ) if created and rerun_rows else False
            ok = (
                absent_rows == []
                and short_rows == []
                and created_ok
                and idempotent_ok
            )
            return (
                ok,
                f"absent password users={[r[0] for r in absent_rows]}; "
                f"short password users={[r[0] for r in short_rows]}; "
                f"bootstrap users={[r[0] for r in created]}; rerun keeps "
                f"original password={idempotent_ok}",
            )

        def test_startup_refuses_nondeven_seeding():
            # Throwaway subprocesses: every seeding entrypoint must refuse
            # loudly in non-dev mode without a bootstrap password, rather
            # than silently producing a demo-seeded or locked-out DB.
            # LIBDESK_TESTING is deliberately left inherited if present:
            # it is only an import seam after PR #2, never a seeding gate.
            repo = Path(__file__).resolve().parent
            base_env = dict(os.environ)
            for key in _GATE_ENV_KEYS:
                base_env.pop(key, None)

            app_db = Path(temp_dir) / "startup-app.db"
            app_run = subprocess.run(
                [sys.executable, "app.py"],
                cwd=repo,
                env={**base_env, "LIBDESK_DB": str(app_db), "PORT": "5199"},
                capture_output=True, text=True, timeout=30,
            )
            seed_run = subprocess.run(
                [sys.executable, "seed.py"],
                cwd=repo, env=base_env,
                capture_output=True, text=True, timeout=30,
            )
            api_tmp = Path(temp_dir) / "api-tmp"
            api_tmp.mkdir(exist_ok=True)
            api_run = subprocess.run(
                [sys.executable, "-c", "import api.index"],
                cwd=repo,
                env={**base_env, "TMP": str(api_tmp), "TEMP": str(api_tmp)},
                capture_output=True, text=True, timeout=30,
            )

            app_out = app_run.stdout + app_run.stderr
            seed_out = seed_run.stdout + seed_run.stderr
            api_out = api_run.stdout + api_run.stderr
            ok = (
                app_run.returncode != 0
                and "Refusing to start" in app_out
                and not app_db.exists()
                and seed_run.returncode != 0
                and "Refusing to seed" in seed_out
                and api_run.returncode != 0
                and "Refusing to seed a non-dev database" in api_out
            )
            return (
                ok,
                f"app.py rc={app_run.returncode} refused="
                f"{'Refusing to start' in app_out} db_created={app_db.exists()}; "
                f"seed.py rc={seed_run.returncode} refused="
                f"{'Refusing to seed' in seed_out}; api import rc="
                f"{api_run.returncode} refused="
                f"{'Refusing to seed a non-dev database' in api_out}",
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
            "non-dev fresh DB seeds no demo accounts (LIBDESK_DEV=1 only)",
            test_demo_seeding_gate,
        )
        run_test(
            "login demo box appears only in dev mode",
            test_login_demo_box_dev_only,
        )
        run_test(
            "demo credentials cannot log in on a non-dev DB",
            test_demo_credentials_rejected_nondeven,
        )
        run_test(
            "first-librarian env bootstrap is idempotent and opt-in",
            test_bootstrap_first_librarian,
        )
        run_test(
            "startup entrypoints refuse non-dev demo seeding without bootstrap",
            test_startup_refuses_nondeven_seeding,
        )

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
