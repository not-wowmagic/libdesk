"""SQL shown on the LibDesk Reports screen.

Each entry is a static, copy-pasteable query. Every query that accepts user
input elsewhere in the app uses ? placeholders; these reports take no input.
"""

ZERO_AVAILABLE_SQL = """
SELECT c.book_id,
       (SELECT b.title FROM books b WHERE b.id = c.book_id) AS title,
       COUNT(*) AS owned,
       COUNT(CASE WHEN c.status = 'available' THEN 1 END) AS available
FROM copies c
GROUP BY c.book_id
HAVING COUNT(CASE WHEN c.status = 'available' THEN 1 END) = 0
ORDER BY title;
""".strip()

# PR-S6 (Decision D-S6-7): pre-aggregated LEFT JOIN form. The
# correlated-subquery form scanned loans once per book (181.6s at
# FULL scale, measured); a direct LEFT JOIN still scans loans per
# copy (24.4s, no usable copy_id index for returned loans). Counting
# per book in one loans pass preserves identical columns/rows/order
# (zero-loan books included via COALESCE) and runs in milliseconds.
TOP_FIVE_SQL = """
SELECT b.id AS book_id,
       b.title,
       COALESCE(t.times_borrowed, 0) AS times_borrowed
FROM books b
LEFT JOIN (
    SELECT c.book_id AS book_id, COUNT(*) AS times_borrowed
    FROM loans l
    JOIN copies c ON c.id = l.copy_id
    GROUP BY c.book_id
) t ON t.book_id = b.id
ORDER BY times_borrowed DESC, b.title ASC
LIMIT 5;
""".strip()

OVERDUE_SQL = """
SELECT l.id AS loan_id,
       (SELECT c.accession_no FROM copies c WHERE c.id = l.copy_id) AS accession_no,
       (SELECT b.title
        FROM books b
        WHERE b.id = (
            SELECT c.book_id FROM copies c WHERE c.id = l.copy_id
        )) AS title,
       (SELECT m.name FROM members m WHERE m.id = l.member_id) AS member,
       l.due_on,
       CAST(julianday(date('now', 'localtime')) - julianday(l.due_on) AS INTEGER) AS days_late
FROM loans l
WHERE l.returned_on IS NULL
  AND l.due_on < date('now', 'localtime')
ORDER BY days_late DESC, l.id;
""".strip()

OVERDUE_SUMMARY_SQL = """
SELECT COUNT(*) AS overdue_loans,
       COALESCE(SUM(CAST(julianday(date('now', 'localtime')) - julianday(due_on) AS INTEGER)), 0) AS total_days_late
FROM loans
WHERE returned_on IS NULL
  AND due_on < date('now', 'localtime');
""".strip()

LOANS_PER_MEMBER_SQL = """
SELECT l.member_id,
       (SELECT m.name FROM members m WHERE m.id = l.member_id) AS member,
       COUNT(*) AS loan_count
FROM loans l
GROUP BY l.member_id
HAVING COUNT(*) > 1
ORDER BY loan_count DESC, l.member_id ASC;
""".strip()

BONUS_JOIN_SQL = """
SELECT l.id AS loan_id,
       m.name AS member,
       b.title,
       c.accession_no,
       l.borrowed_on,
       l.due_on,
       COALESCE(l.returned_on, 'not returned') AS returned_on
FROM loans l
JOIN copies c ON c.id = l.copy_id
JOIN books b ON b.id = c.book_id
JOIN members m ON m.id = l.member_id
ORDER BY l.id
LIMIT 10;
""".strip()

REPORTS = [
    {
        "number": "01",
        "title": "Titles with no free copy",
        "requirement": "GROUP BY book_id · HAVING COUNT(available) = 0",
        "note": "No copy of these titles is currently available to borrow.",
        "sql": ZERO_AVAILABLE_SQL,
        "badge": None,
        "summary_sql": None,
        "summary_labels": None,
    },
    {
        "number": "02",
        "title": "Top 5 most borrowed titles",
        "requirement": "COUNT · ORDER BY · LIMIT 5",
        "note": "Ranked by total loan records, including returned loans.",
        "sql": TOP_FIVE_SQL,
        "badge": None,
        "summary_sql": None,
        "summary_labels": None,
    },
    {
        "number": "03",
        "title": "Overdue report",
        "requirement": "WHERE returned_on IS NULL · days late · SUM",
        "note": "Unreturned items past their due date, with a total for follow-up.",
        "sql": OVERDUE_SQL,
        "badge": None,
        "summary_sql": OVERDUE_SUMMARY_SQL,
        "summary_labels": {
            "overdue_loans": "Overdue loans",
            "total_days_late": "Total days late",
        },
    },
    {
        "number": "04",
        "title": "Members with repeat loans",
        "requirement": "GROUP BY member_id · COUNT · HAVING COUNT > 1",
        "note": "Readers who have borrowed more than once.",
        "sql": LOANS_PER_MEMBER_SQL,
        "badge": None,
        "summary_sql": None,
        "summary_labels": None,
    },
    {
        "number": "05",
        "title": "Full loan ledger",
        "requirement": "Multi-table JOIN",
        "note": "Loans joined across copies, titles, and members.",
        "sql": BONUS_JOIN_SQL,
        "badge": "Bonus — not yet covered in lecture",
        "summary_sql": None,
        "summary_labels": None,
    },
]
