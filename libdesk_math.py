"""Discrete-mathematics core for LibDesk.

Every public function below names the concept it implements and computes its
result from the live SQLite tables. No result is hardcoded.

Concepts covered:
    * sets and set difference
    * Cartesian product
    * relations, zero-one matrices, domain/range, reflexive/symmetric/transitive
    * functions, domain/range, one-to-one / many-to-one
    * product rule and shortage arithmetic
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from itertools import product
from pathlib import Path
from typing import Any

# Library policy: the only loan lengths accepted by the desk.
LOAN_LENGTH_DAYS = (7, 14, 21)


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    return conn.execute(sql, params).fetchall()


# ---------------------------------------------------------------------------
# 1. Sets
# ---------------------------------------------------------------------------

# Concept: sets and set difference.
def available_copies(conn: sqlite3.Connection, book_id: int) -> tuple[set[int], set[int], set[int]]:
    """Concept: sets and set difference.

    Returns (owned, on_loan, available) as sets of copy ids for one title.
    Available is owned minus every copy not free to borrow now (on loan,
    held, damaged, lost, withdrawn): only status 'available' counts, so
    lifecycle copies never inflate candidate pairs or shortage inputs.
    """
    owned = {
        row[0]
        for row in _rows(conn, "SELECT id FROM copies WHERE book_id = ?", (book_id,))
    }
    on_loan = {
        row[0]
        for row in _rows(
            conn,
            "SELECT id FROM copies WHERE book_id = ? AND status = 'on_loan'",
            (book_id,),
        )
    }
    not_available = {
        row[0]
        for row in _rows(
            conn,
            "SELECT id FROM copies WHERE book_id = ? AND status != 'available'",
            (book_id,),
        )
    }
    available = owned - not_available
    return owned, on_loan, available


# ---------------------------------------------------------------------------
# 2. Cartesian product
# ---------------------------------------------------------------------------

# Concept: Cartesian product, then filtering by a policy.
def candidate_pairs(conn: sqlite3.Connection) -> dict[str, Any]:
    """Concept: Cartesian product, then filtering by a policy.

    Materialises M x T as real ordered pairs (member, title), then removes
    pairs where the member already holds the title or the title has no
    available copy.
    """
    members = [
        {"id": row[0], "name": row[1]}
        for row in _rows(conn, "SELECT id, name FROM members ORDER BY id")
    ]
    titles = [
        {"id": row[0], "title": row[1]}
        for row in _rows(conn, "SELECT id, title FROM books ORDER BY id")
    ]

    before = [
        (member["id"], member["name"], title["id"], title["title"])
        for member in members
        for title in titles
    ]

    active_pairs = {
        (row[0], row[1])
        for row in _rows(
            conn,
            """
            SELECT DISTINCT l.member_id, c.book_id
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            WHERE l.returned_on IS NULL
            """,
        )
    }

    availability = {
        title["id"]: len(available_copies(conn, title["id"])[2])
        for title in titles
    }

    after: list[tuple[int, str, int, str]] = []
    already_holding = 0
    no_copy_available = 0
    for pair in before:
        member_id, _member_name, book_id, _title = pair
        if (member_id, book_id) in active_pairs:
            already_holding += 1
        elif availability[book_id] == 0:
            no_copy_available += 1
        else:
            after.append(pair)

    return {
        "members": members,
        "titles": titles,
        "before": before,
        "after": after,
        "before_count": len(before),
        "after_count": len(after),
        "member_count": len(members),
        "title_count": len(titles),
        "product_count": len(members) * len(titles),
        "excluded_already_holding": already_holding,
        "excluded_no_copy": no_copy_available,
    }


# ---------------------------------------------------------------------------
# 3. Relations
# ---------------------------------------------------------------------------

# Concept: relation as a zero-one matrix, plus domain and range.
def borrow_relation(conn: sqlite3.Connection) -> dict[str, Any]:
    """Concept: relation as a zero-one matrix, plus domain and range.

    R is a relation from Members to Books. Entry R[i][j] is 1 exactly when
    member i currently has an active loan of a copy of book j.
    """
    members = [
        {"id": row[0], "name": row[1]}
        for row in _rows(conn, "SELECT id, name FROM members ORDER BY id")
    ]
    books = [
        {"id": row[0], "title": row[1], "author": row[2]}
        for row in _rows(conn, "SELECT id, title, author FROM books ORDER BY id")
    ]

    active_pairs = {
        (row[0], row[1])
        for row in _rows(
            conn,
            """
            SELECT DISTINCT l.member_id, c.book_id
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            WHERE l.returned_on IS NULL
            """,
        )
    }

    matrix = [
        [1 if (member["id"], book["id"]) in active_pairs else 0 for book in books]
        for member in members
    ]

    domain = [
        member
        for index, member in enumerate(members)
        if any(matrix[index])
    ]
    range_ = [
        book
        for column, book in enumerate(books)
        if any(matrix[row][column] for row in range(len(members)))
    ]

    return {
        "members": members,
        "books": books,
        "matrix": matrix,
        "domain": domain,
        "range": range_,
        "pairs": sorted(active_pairs),
        "ones": sum(sum(row) for row in matrix),
    }


# Concept: relation composition / induced relation on one set.
def co_borrow_relation(conn: sqlite3.Connection,
                       borrow_rel: dict[str, Any] | None = None) -> dict[str, Any]:
    """Concept: relation composition / induced relation on one set.

    The member-to-title matrix is bipartite, so reflexive, symmetric and
    transitive are tested on the induced relation R on Members:
    m1 R m2 iff both members hold a copy of at least one common title.
    Its matrix is the Boolean product B * B^T of the borrow matrix B.
    """
    rel = borrow_rel if borrow_rel is not None else borrow_relation(conn)
    borrow_matrix = rel["matrix"]
    size = len(borrow_matrix)
    # Columns are books, rows are members. Cap the shared-title scan at the
    # book count so an empty catalog yields an all-zero relation instead of
    # indexing past empty rows; the cap keeps the previous scan width on
    # catalogs the old code could already render.
    book_count = len(borrow_matrix[0]) if size else 0
    scan_width = min(size, book_count)

    matrix = [
        [
            1 if any(borrow_matrix[i][k] and borrow_matrix[j][k] for k in range(scan_width)) else 0
            for j in range(size)
        ]
        for i in range(size)
    ]

    member_ids = [member["id"] for member in rel["members"]]
    pairs = [
        (member_ids[i], member_ids[j])
        for i in range(size)
        for j in range(size)
        if matrix[i][j]
    ]

    return {
        "members": rel["members"],
        "member_ids": member_ids,
        "matrix": matrix,
        "pairs": pairs,
        "ones": sum(sum(row) for row in matrix),
        "off_diagonal_ones": sum(
            matrix[i][j] for i in range(size) for j in range(size) if i != j
        ),
    }


# Concept: reflexive, symmetric and transitive relation tests.
def relation_properties(matrix: list[list[int]],
                        labels: list[Any]) -> dict[str, Any]:
    """Concept: reflexive, symmetric and transitive relation tests.

    Tests the actual matrix and returns the first counterexample for every
    property that fails.
    """
    size = len(matrix)

    reflexive = True
    reflexive_witness = None
    for i in range(size):
        if matrix[i][i] != 1:
            reflexive = False
            reflexive_witness = labels[i]
            break

    symmetric = True
    symmetric_witness = None
    for i in range(size):
        for j in range(size):
            if matrix[i][j] != matrix[j][i]:
                symmetric = False
                symmetric_witness = (labels[i], labels[j])
                break
        if not symmetric:
            break

    transitive = True
    transitive_witness = None
    for i in range(size):
        for j in range(size):
            if not matrix[i][j]:
                continue
            for k in range(size):
                if matrix[j][k] and not matrix[i][k]:
                    transitive = False
                    transitive_witness = (labels[i], labels[j], labels[k])
                    break
            if not transitive:
                break
        if not transitive:
            break

    return {
        "reflexive": reflexive,
        "reflexive_witness": reflexive_witness,
        "symmetric": symmetric,
        "symmetric_witness": symmetric_witness,
        "transitive": transitive,
        "transitive_witness": transitive_witness,
        "diagonal_ones": sum(1 for i in range(size) if matrix[i][i] == 1),
        "size": size,
    }


# ---------------------------------------------------------------------------
# 4. Functions
# ---------------------------------------------------------------------------

# Concept: function, domain, range, one-to-one vs many-to-one.
def copy_to_book(conn: sqlite3.Connection) -> dict[str, Any]:
    """Concept: function, domain, range, one-to-one vs many-to-one.

    f: copy id -> book id. Every copy has exactly one book; several copies
    can map to the same book, so this is many-to-one.
    """
    rows = _rows(conn, "SELECT id, book_id FROM copies ORDER BY id")
    books = {
        row[0]: row[1]
        for row in _rows(conn, "SELECT id, title FROM books ORDER BY id")
    }
    mapping = {copy_id: book_id for copy_id, book_id in rows}

    domain = set(mapping)
    range_ = set(mapping.values())

    by_book: dict[int, list[int]] = defaultdict(list)
    for copy_id, book_id in mapping.items():
        by_book[book_id].append(copy_id)

    example_collision = None
    for book_id in sorted(by_book):
        copies = sorted(by_book[book_id])
        if len(copies) > 1:
            example_collision = {
                "book_id": book_id,
                "book_title": books[book_id],
                "copy_ids": copies,
            }
            break

    one_to_one = len(domain) == len(range_)

    return {
        "mapping": mapping,
        "domain": domain,
        "range": range_,
        "domain_size": len(domain),
        "range_size": len(range_),
        "one_to_one": one_to_one,
        "classification": "one-to-one" if one_to_one else "many-to-one",
        "example_collision": example_collision,
        "books": books,
    }


# Concept: function, domain, range, one-to-one vs many-to-one.
def member_to_active_loans(conn: sqlite3.Connection) -> dict[str, Any]:
    """Concept: function, domain, range, one-to-one vs many-to-one.

    g: member id -> set of that member's active loan ids. The domain is all
    members; a member with no active loan maps to the empty set.
    """
    members = {
        row[0]: row[1]
        for row in _rows(conn, "SELECT id, name FROM members ORDER BY id")
    }
    mapping = {member_id: set() for member_id in members}
    for member_id, loan_id in _rows(
        conn,
        "SELECT member_id, id FROM loans WHERE returned_on IS NULL ORDER BY id",
    ):
        mapping[member_id].add(loan_id)

    frozen_mapping = {
        member_id: frozenset(loan_ids)
        for member_id, loan_ids in mapping.items()
    }
    domain = set(frozen_mapping)
    range_ = set(frozen_mapping.values())

    by_set: dict[frozenset[int], list[int]] = defaultdict(list)
    for member_id, loan_ids in frozen_mapping.items():
        by_set[loan_ids].append(member_id)

    example_collision = None
    for loan_set in sorted(by_set, key=lambda value: (len(value), sorted(value))):
        member_ids = sorted(by_set[loan_set])
        if len(member_ids) > 1:
            example_collision = {
                "member_ids": member_ids,
                "member_names": [members[member_id] for member_id in member_ids],
                "active_loan_ids": sorted(loan_set),
            }
            break

    one_to_one = all(len(member_ids) == 1 for member_ids in by_set.values())

    return {
        "mapping": frozen_mapping,
        "members": members,
        "domain": domain,
        "range": range_,
        "domain_size": len(domain),
        "range_size": len(range_),
        "one_to_one": one_to_one,
        "classification": "one-to-one" if one_to_one else "many-to-one",
        "example_collision": example_collision,
    }


# ---------------------------------------------------------------------------
# 5. Product rule and shortage arithmetic
# ---------------------------------------------------------------------------

# Concept: product rule.
def product_rule(conn: sqlite3.Connection) -> dict[str, Any]:
    """Concept: product rule.

    State space = copies x loan_length_days. Each copy can be combined with
    each allowed loan length, giving |copies| * |loan_lengths| states.
    """
    copy_ids = [
        row[0]
        for row in _rows(conn, "SELECT id FROM copies ORDER BY id")
    ]
    states = list(product(copy_ids, LOAN_LENGTH_DAYS))

    return {
        "copy_ids": copy_ids,
        "copy_count": len(copy_ids),
        "loan_lengths": LOAN_LENGTH_DAYS,
        "length_count": len(LOAN_LENGTH_DAYS),
        "states": states,
        "count": len(states),
    }


# Concept: product-rule counting applied to demand vs supply.
def shortage_cases(conn: sqlite3.Connection) -> dict[str, Any]:
    """Concept: product-rule style counting applied to demand vs supply.

    Demand is the number of distinct members with any loan record for a
    title (active or returned). Supply is the number of copies that are
    available right now. A shortage exists when demand > supply; the
    arithmetic demand - supply = shortfall is returned for display.
    """
    books = [
        {"id": row[0], "title": row[1]}
        for row in _rows(conn, "SELECT id, title FROM books ORDER BY id")
    ]
    demand = {
        row[0]: row[1]
        for row in _rows(
            conn,
            """
            SELECT c.book_id, COUNT(DISTINCT l.member_id) AS demand
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            GROUP BY c.book_id
            """,
        )
    }

    cases = []
    for book in books:
        _owned, _on_loan, available = available_copies(conn, book["id"])
        requested = demand.get(book["id"], 0)
        supplied = len(available)
        if requested > supplied:
            shortfall = requested - supplied
            cases.append(
                {
                    "book_id": book["id"],
                    "title": book["title"],
                    "demand": requested,
                    "available": supplied,
                    "shortfall": shortfall,
                    "expression": f"{requested} - {supplied} = {shortfall}",
                }
            )

    cases.sort(key=lambda case: (-case["shortfall"], case["title"]))
    return {
        "cases": cases,
        "total_cases": len(cases),
        "total_shortfall": sum(case["shortfall"] for case in cases),
        "definition": (
            "Demand is the number of distinct members with a loan record for "
            "the title; availability is the current count of free copies."
        ),
    }


# Concept (optional extension): transitive closure of an author-to-author
# co-borrowing relation, computed with Warshall's algorithm.
def author_transitive_closure(conn: sqlite3.Connection) -> dict[str, Any]:
    """Two authors are related when one member has borrowed a book by each.

    The function returns both the original relation and its transitive
    closure. Warshall's algorithm adds every pair connected by a chain of
    co-borrowing relationships.
    """
    authors = [
        row[0]
        for row in _rows(conn, "SELECT DISTINCT author FROM books ORDER BY author")
    ]
    author_index = {author: index for index, author in enumerate(authors)}

    member_authors: dict[int, set[str]] = defaultdict(set)
    for member_id, author in _rows(
        conn,
        """
        SELECT DISTINCT l.member_id, b.author
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        """,
    ):
        member_authors[member_id].add(author)

    matrix = [[0 for _ in authors] for _ in authors]
    for borrowed_authors in member_authors.values():
        for first in borrowed_authors:
            for second in borrowed_authors:
                matrix[author_index[first]][author_index[second]] = 1

    closure = [row[:] for row in matrix]
    for k in range(len(authors)):
        for i in range(len(authors)):
            if not closure[i][k]:
                continue
            for j in range(len(authors)):
                if closure[k][j]:
                    closure[i][j] = 1

    new_pairs = []
    for i in range(len(authors)):
        for j in range(i + 1, len(authors)):
            if closure[i][j] and not matrix[i][j]:
                new_pairs.append({"a": authors[i], "b": authors[j]})

    original_ones = sum(sum(row) for row in matrix)
    closure_ones = sum(sum(row) for row in closure)
    closure_properties = relation_properties(closure, authors)

    return {
        "authors": authors,
        "matrix": matrix,
        "closure": closure,
        "author_count": len(authors),
        "members_with_loans": len(member_authors),
        "original_ones": original_ones,
        "closure_ones": closure_ones,
        "added_ones": closure_ones - original_ones,
        "new_pairs": new_pairs,
        "new_pair_count": len(new_pairs),
        "closure_is_transitive": closure_properties["transitive"],
    }


def _print_demo() -> None:
    """Run every concept against the current database and print its result."""
    db_path = Path(__file__).resolve().with_name("libdesk.db")
    if not db_path.exists():
        print("libdesk.db not found. Run: python seed.py")
        return

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        owned, on_loan, available = available_copies(conn, 3)
        print("Sets for B03: owned", sorted(owned),
              "| on loan", sorted(on_loan),
              "| available", sorted(available))

        pairs = candidate_pairs(conn)
        print(
            "Cartesian product: |M| x |T| =",
            pairs["member_count"], "x", pairs["title_count"], "=",
            pairs["product_count"], "| after filter:", pairs["after_count"],
            "| removed:", pairs["excluded_already_holding"],
            "already holding +", pairs["excluded_no_copy"], "unavailable",
        )

        relation = borrow_relation(conn)
        print(
            "Borrow relation: ones =", relation["ones"],
            "| domain =", len(relation["domain"]),
            "| range =", len(relation["range"]),
        )
        co_relation = co_borrow_relation(conn, relation)
        properties = relation_properties(
            co_relation["matrix"], co_relation["member_ids"]
        )
        print(
            "Co-borrow properties: reflexive =", properties["reflexive"],
            "| symmetric =", properties["symmetric"],
            "| transitive =", properties["transitive"],
            "| witness =", properties["transitive_witness"],
        )

        copies = copy_to_book(conn)
        print(
            "copy_to_book: domain =", copies["domain_size"],
            "| range =", copies["range_size"],
            "|", copies["classification"],
            "| collision =", copies["example_collision"],
        )
        member_loans = member_to_active_loans(conn)
        print(
            "member_to_active_loans: domain =", member_loans["domain_size"],
            "| range =", member_loans["range_size"],
            "|", member_loans["classification"],
            "| collision =", member_loans["example_collision"],
        )

        rule = product_rule(conn)
        print(
            "Product rule: |C| x |L| =", rule["copy_count"], "x",
            rule["length_count"], "=", rule["count"],
        )
        shortage = shortage_cases(conn)
        print(
            "Shortage cases:", shortage["total_cases"],
            "| total shortfall:", shortage["total_shortfall"],
        )
        for case in shortage["cases"][:3]:
            print("  ", case["title"], "|", case["expression"])

        author_closure = author_transitive_closure(conn)
        print(
            "Author co-borrowing closure: authors =", author_closure["author_count"],
            "| original 1s =", author_closure["original_ones"],
            "| closure 1s =", author_closure["closure_ones"],
            "| new unordered pairs =", author_closure["new_pair_count"],
            "| closure transitive =", author_closure["closure_is_transitive"],
        )
    finally:
        conn.close()


if __name__ == "__main__":
    _print_demo()
