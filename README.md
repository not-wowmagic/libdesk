# LibDesk — Library Management System

LibDesk is a working library desk for a small campus library. It handles the
day-to-day work first — catalog search, members, borrowing, returns, overdue
lists, reports, and settings — and keeps the discrete-mathematics and SQL work
underneath the features instead of in front of them.

Built with **Python + Flask + SQLite**. No CDN, external API, or internet
connection is required.

## Sign in

| Role | Username | Password |
|---|---|---|
| Librarian | `librarian` | `library123` |
| Student | `student` | `student123` |

The student account is linked to member **M01 · Alicia Ramos**. Accounts are
stored locally in `libdesk.db`.

## Run it

Requires Python 3.11 or newer and Flask.

```powershell
python -m pip install -r requirements.txt
python seed.py
$env:LIBDESK_DEV="1"   # local demo only; production sets LIBDESK_SECRET instead
python app.py
```

Open <http://127.0.0.1:5050>. To use a different port:

```powershell
$env:PORT=5001; python app.py
```

Then open <http://127.0.0.1:5001>.

Run the acceptance checks in a second terminal:

```powershell
python check.py
```

`check.py` builds a temporary database, so it never changes the demo data.

## Environment variables

Copy the names from `.env.example` into your shell or a local `.env.local`
file. Never commit real secret values.

| Variable | Required | What it does |
|---|---|---|
| `LIBDESK_SECRET` | Yes, outside local dev | Signs session cookies. The app refuses to start without it (fail closed, no default secret). Set it in the Vercel dashboard **before** deploying the secret gate, or the demo goes down by design. |
| `LIBDESK_DEV` | No | `1` allows local demo startup without `LIBDESK_SECRET` (an ephemeral per-process key is generated). Never set in production. |
| `LIBDESK_SECURE_COOKIE` | No | `1` adds the `Secure` flag to the session cookie; set it whenever serving over HTTPS. Off by default so local http works. |
| `LIBDESK_DB` | No | SQLite path override. Defaults to `libdesk.db`; Vercel uses `/tmp/libdesk.db`. |
| `LIBDESK_TESTING` | No | Lets `check.py` import the app without a secret. Test seam only (see `check.py`). |
| `PORT` | No | Local dev port. Defaults to 5050. |

> **Vercel is an ephemeral demo only — not production.** Each serverless
> instance keeps its SQLite database in `/tmp`, rebuilt from `seed.py` on
> cold start. Writes are lost when the instance is recycled and are not
> shared between instances, so the Vercel demo must never be treated as the
> system of record. Production is a single VM (campaign PR-13).

## What the app does

### Librarian

- **Dashboard** — collection size, copies available, members, open loans,
  overdue items, category breakdown, recent activity, and popular titles.
- **Catalog** — search by title, author, or ISBN; filter by category and
  availability; add, edit, and remove titles; add copies; open a title to see
  each physical copy, its borrower, and loan history.
- **Members** — search and filter by course, year, and loan status; add, edit,
  and remove members; open a member profile with open loans, history,
  eligible titles, and reader-based recommendations.
- **Circulation** — issue a loan by choosing a copy or scanning an accession
  number, set a 7/14/21-day loan length, return items, and filter open loans
  by overdue or due-soon status.
- **Insights** — the live borrowing grid, reader connections, demand versus
  free copies, the copy × loan-length state space, and the author network.
- **Reports** — overdue, zero-availability, top titles, repeat borrowers, and
  a full loan ledger. Each report has its SQL visible in one click, a CSV
  download, and a print view.
- **Settings** — library name, default loan length, fine, term, student
  notice, password change, and system counts.

### Student

- **Dashboard** — current loans, due dates, overdue warning, reading stats,
  library notice, and recommendations based on shared titles.
- **Catalog** — browse and search the collection; open a title to see
  availability and copy status.
- **My loans** — open loans and full return history.
- **My profile** — member details, account details, and password change.

## Data model

The four required tables are unchanged:

```sql
books(id, title, author, isbn, category)
copies(id, book_id, accession_no, status)   -- available | on_loan
members(id, name, course, year_level)
loans(id, copy_id, member_id, borrowed_on, due_on, returned_on)
```

Two support tables are added for the portal:

```sql
users(id, username, password_hash, role, member_id, display_name)
settings(key, value)
```

Foreign keys are enabled on every connection. A partial unique index prevents
two active loans on the same physical copy. Loan dates are relative to the day
`seed.py` runs.

A fresh seed creates:

- 40 books
- 90 copies
- 25 members
- 40 loan records: 28 active (16 current, 12 overdue) and 12 returned

Re-running `python seed.py` always deletes and rebuilds `libdesk.db`.

## Where the math and SQL run

The math is not a separate tour. Each concept lives in a feature:

| Concept | Where it appears |
|---|---|
| Sets and set difference | `available = owned − on loan` on the book page and in `dm.available_copies` |
| Cartesian product + policy filter | “Ready to borrow” on a member profile, and the co-borrow recommendations |
| Relations and zero-one matrix | **Insights → Borrowing relation** grid |
| Reflexive / symmetric / transitive | **Insights → Reader connections**, with the live counterexample |
| Functions, domain, range, injectivity | `copy_to_book` and `member_to_active_loans` in `libdesk_math.py`; verified by `check.py` |
| Product rule | **Insights → Loan state space**: 90 copies × 3 loan lengths = 270 |
| Demand vs supply | **Insights → Demand vs free copies**, and the zero-availability report |
| Warshall transitive closure | **Insights → Author network** |
| SQL reports | **Reports**; each report shows its exact query behind “View SQL query” |

`libdesk_math.py` holds the named functions with `# Concept:` comments.
`check.py` recomputes each result independently rather than trusting the
helper it is testing.

## Project structure

```text
app.py                    Flask routes, auth, CRUD, circulation, reports
libdesk_math.py           math functions used by the app
reports.py                exact SQL strings for the Reports screen
support.py                support tables, defaults, demo accounts
seed.py                   deterministic database rebuild
check.py                  18 acceptance checks (temporary database)
templates/
  base.html               app shell, sidebar, top bar, toasts
  login.html              split login screen
  dashboard.html          librarian dashboard
  student_dashboard.html  student dashboard
  catalog.html            catalog table + add/edit dialogs
  book_detail.html        title page, copies, set difference, recommendations
  members.html            member directory + add/edit dialogs
  member_detail.html      member profile, eligible titles, history
  circulation.html        issue/return desk
  insights.html           matrix, properties, shortage, product rule, authors
  reports.html            report cards with SQL and CSV export
  settings.html           library settings and account
  my_loans.html           student loan history
  icons.html              inline SVG icon macros
static/style.css          full design system, responsive + print styles
static/app.js             sidebar, dialogs, edit actions, toasts
screenshots/              current screenshots
demo-script.md            2-minute walkthrough
```

## Screenshots

| File | What it shows |
|---|---|
| `login.png` | Split login screen with both demo accounts |
| `dashboard.png` | Librarian overview with stat cards, open loans, and attention list |
| `catalog.png` | Searchable catalog table with availability and row actions |
| `book-detail.png` | Title page with copy status and the `owned − on loan = available` line |
| `circulation.png` | Issue form and open-loan table with due status |
| `members.png` | Member directory with loan filters |
| `member-detail.png` | Member profile, open loans, eligible titles, recommendations |
| `reports.png` | A report table with SQL toggle and CSV action |
| `insights.png` | Borrowing grid, relation properties, state space |
| `student-dashboard.png` | Student portal with current loans and notice |
| `my-loans.png` | Student open loans and return history |
| `settings.png` | Library defaults and account settings |

## Acceptance checks

`python check.py` covers 18 checks:

- seed counts and the 12-overdue state
- set difference equals the SQL count of available copies
- Cartesian-product counts and policy filter
- borrow matrix equals an independent nested-loop recomputation
- `copy_to_book` is many-to-one with a collision
- `member_to_active_loans` is one-to-one
- product-rule count equals brute-force enumeration
- shortage arithmetic is internally consistent
- reflexive, symmetric, and transitive tests match hand-computed expectations
- the author closure contains the original relation and is transitive
- all five report queries execute and agree with the data
- borrowing decrements availability by exactly one and returning restores it
- borrowing an already-loaned copy is refused with no state change
- startup refuses without `LIBDESK_SECRET` unless `LIBDESK_DEV=1` (throwaway subprocess probes)
- session cookie is `HttpOnly` + `SameSite=Lax`; `Secure` only via `LIBDESK_SECURE_COOKIE=1`
- an oversized request body is refused with 413

## Demo

The 2-minute walkthrough is in [`demo-script.md`](demo-script.md).

## Notes

- The database is a generated artifact. Run `python seed.py` before a demo so
  due dates and the 12-overdue state are current.
- `LibDesk-Documentation.pdf` and `docs/` describe the earlier four-screen
  build and are kept for reference; the running app is the source of truth.
- No payments, external services, or network calls are used.
