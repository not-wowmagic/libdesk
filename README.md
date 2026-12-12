# LibDesk — Library Management System

LibDesk is a working library desk for a small campus library. It handles the
day-to-day work first — catalog search, members, borrowing, returns, overdue
lists, reports, and settings — and keeps the discrete-mathematics and SQL work
underneath the features instead of in front of them.

Built with **Python + Flask + SQLite**. No CDN, external API, or internet
connection is required.

## Sign in

Demo accounts exist **only in local dev mode** (`LIBDESK_DEV=1` is the only
way they are seeded or shown on the login page):

| Role | Username | Password |
|---|---|---|
| Librarian | `librarian` | `library123` |
| Student | `student` | `student123` |
| Admin (FULL dev seed only) | `admin` | `admin12345` |

The student account is linked to member **M01 · Alicia Ramos**. Accounts are
stored locally in `libdesk.db`. The flagship `admin` account exists only in
the FULL dev seed (see [Seed profiles and scale](#seed-profiles-and-scale)):
the SMALL dev seed and app auto-seed create no admin, and the login demo box
shows the Administrator row only when that account actually exists. Roles are
ordered `student < librarian < admin`; "staff" means librarian or admin.

In non-dev mode a fresh database gets **no** demo accounts. Create the first
real admin from the environment instead (names only — never commit
values; see `.env.example`):

| Variable | Required | What it does |
|---|---|---|
| `LIBDESK_BOOTSTRAP_PASSWORD` | Yes, non-dev fresh DB | Password for the first admin (minimum 8 characters). Absent or too short creates no account. Unset it after the first admin sign-in. |
| `LIBDESK_BOOTSTRAP_USERNAME` | No | Bootstrap username. Defaults to `librarian`. |
| `LIBDESK_BOOTSTRAP_DISPLAY_NAME` | No | Bootstrap display name. Defaults to `Librarian`. |
| `LIBDESK_DEV` | No | `1` enables local demo mode: demo accounts are seeded and the login demo box is shown. Never set in production. |

Bootstrap is idempotent: once any admin exists, re-running with a
different bootstrap password changes nothing — an existing admin's
password is never reset. If `LIBDESK_BOOTSTRAP_USERNAME` is already taken
by any account, bootstrap creates nothing; choose a different
bootstrap username. Starting the app locally (or running `python seed.py`) against
a missing database with neither `LIBDESK_DEV=1` nor a usable
`LIBDESK_BOOTSTRAP_PASSWORD` refuses instead of silently seeding demo
data. On Vercel the ephemeral database is rebuilt on cold start either
way, but the seed creates no user accounts without `LIBDESK_DEV=1` or a
usable `LIBDESK_BOOTSTRAP_PASSWORD` — so set the `LIBDESK_BOOTSTRAP_*`
variables there to create the first admin; with neither, the
deployment serves health/login pages with no accounts (locked out)
until they are set.

**Limitation — existing databases:** a database seeded before this gating
keeps its existing user rows; nothing is deleted automatically. Rotate or
remove those accounts deliberately, or rebuild a fresh database, before
treating the deployment as non-dev.

## Run it

Requires Python 3.11 or newer (3.12 is pinned in `.python-version`) and the pinned dependencies in `requirements.txt`.

```powershell
python -m pip install -r requirements.txt
$env:LIBDESK_DEV="1"   # local demo only: seeds demo accounts + login demo box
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

## Seed profiles and scale

`python seed.py` takes a profile from `LIBDESK_SEED_PROFILE=small|full`. When
the variable is unset the CLI defaults to **FULL**; an empty value counts as
unset, and an unknown value is an error. Three callers always use SMALL
explicitly: the app's auto-seed on a missing database, the Vercel entrypoint
(`api/index.py`), and the bulk sections of `check.py`. Programmatic callers
pass a `SeedScale` to `seed_database(...)` explicitly.

| | SMALL (default for app/check/Vercel) | FULL (CLI default, dev demo at library scale) |
|---|---|---|
| Books | 40 canonical | 10,000 = 40 canonical + 9,611 Open Library + 349 Project Gutenberg |
| Categories | — | 102 (min 30, General Knowledge & Miscellany; max 113, Computer Science = 1.13%) |
| Real ISBN-13 | legacy sequential | 9,565 (95.65%); 8 anonymous authors (0.08%) |
| Copies | 90 | 23,042 = 90 canonical + 22,952 generated (available 17,148 / on_loan 4,028 / held 90 / damaged 655 / lost 461 / withdrawn 660) |
| Members | 25 (member 1 = Alicia Ramos) | 1,500 |
| Users (dev only) | 2 (1 student + 1 librarian) | 1,528 = 1,500 student + 25 librarian + 3 admin |
| Loans | 40 (28 active / 12 returned) | 16,040 = 40 canonical + 12,000 returned + 4,000 active (2,559 overdue-active: 2,547 generated + 12 canonical) |
| Holds | 0 | 900 (queued 270 / ready 90 / fulfilled 270 / expired 135 / cancelled 135) |
| Fines | 0 (starts empty) | 1,453 seeded demo-history fines (assessed 3,903,000c; paid 1,952,450c; waived 844,948c; balance 1,105,602c) |
| Build time | ~1.5s | ~5.9s (5.68s measured standalone, Python 3.12.10, machine "Gab"; budget ≤120s) |

### Real-book provenance

Every FULL book record is a real published book fetched at dataset-build time
from Open Library or Project Gutenberg — never an invented title and never an
entry from memory alone. Sources actually used: Open Library `search.json`
(`?subject=` / `?q=`) and `subjects/<term>.json`, and Project Gutenberg's
bulk catalog at its current successor
`https://gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz` (the legacy
`pg_catalog.csv` feed paths now return 404), with download counts enriched
from bounded Gutendex popular pages only. Retrieval date: 2026-12-11 (full
query templates, per-category counts, and outcomes in
`seed_books.provenance.json`). The committed `seed_books.jsonl` is the
canonical seed input; rerunning `scripts/fetch_seed_books.py` may drift as
both catalogs change daily. Funnel: mapped pool 82,982; unmapped excluded
1,048; dedupe dropped 2,473 work-key duplicates + 27 canonical duplicates;
exclusions — Open Library language 816 / no language evidence 5,930 / missing
author 295, Gutenberg non-text 1,251 / language 15,408 / periodical-only
3,586. Zero categories were merged: deeper paging lifted every category to
at least 25 books. Canonical ISBNs: 38/40 verified real ISBN-13s via Open
Library; #16 Bawden and #17 Laudon are `null` with `CANON-16`/`CANON-17`
source IDs (no Open Library match). Where a source has no ISBN, the book's
`isbn` column stores its source identifier (`GUT-<id>`, an Open Library work
key, or `CANON-<nn>`) — never a fabricated checksum-valid ISBN. No
descriptions, covers, or other expressive metadata were copied, only
bibliographic facts. `check.py` validates the committed JSONL and manifest
offline; CI never touches the network.

Known consequence: those 435 source-identifier `isbn` values (e.g.
`GUT-68711`, `CANON-16`) do not have ISBN-10/13 shape, so the book-edit form
rejects saving such a book with its ISBN unchanged ("ISBN must be a valid
ISBN-10 or ISBN-13") — editing its title/author requires also entering a
real ISBN, and CSV import has the same rule. Books themselves display and
circulate normally.

### Account patterns (FULL dev seed)

Dev-mode seeding only (`LIBDESK_DEV=1` is the only switch): `student` /
`student123` (member 1), `student0002`…`student1500` / `student123`
(zero-padded by member id, one per member), `librarian` / `library123` plus
`librarian02`…`librarian25` / `library123`, and `admin` / `admin12345` plus
`admin02`, `admin03` / `admin12345`. Passwords are cohort-shared by design;
the seeder computes each cohort's PBKDF2 hash once and reuses the hash string
for the cohort (hash-once rule). This applies only to dev-seeded demo
cohorts — accounts created through the UI always get a fresh full-cost hash,
as does the env bootstrap below. A non-dev FULL seed creates catalog,
copies, and members but **zero dev-cohort user rows** (the env bootstrap
below may still create its one admin).

### Bootstrap admin (first real account)

On a fresh production database the env bootstrap is the break-glass path: it
fires iff **zero admins** exist (regardless of librarians) **and**
`LIBDESK_BOOTSTRAP_PASSWORD` is set to at least 8 characters. It creates
exactly one `admin` using `LIBDESK_BOOTSTRAP_USERNAME` (default `librarian`)
and `LIBDESK_BOOTSTRAP_DISPLAY_NAME` (default `Librarian`). If that username
is already taken by any account, it creates nothing. Once any admin exists
the bootstrap is a no-op and never overwrites a password. Migration v4
promotes nobody automatically. Unset `LIBDESK_BOOTSTRAP_PASSWORD` after the
first admin sign-in. A trusted operator with env/shell access is the intended
break-glass path for pre-admin databases.

### Seeded vs lazy

Seeded in FULL dev: the real catalog plus synthetic demo copies, loans,
holds, and patched fine history — demo data, not real circulation. NOT
seeded: notifications (generated lazily on demand, verified against a
generated member in `check.py`) and announcements (empty by design). Fines
start empty and are never retroactive on real/non-seed databases or on SMALL;
only the fresh FULL rebuild writes demo fine history.

### Roles and the admin upgrade

`student < librarian < admin`; staff = librarian|admin, and no librarian
capability was removed. Only admins may use `/staff` (staff-account
management); librarians and students are refused, and every staff-management
action writes an `audit_events` row. Existing v3 databases migrate in place
to v4: rows, password hashes, settings, fines, holds, notifications,
announcements, and audit history are byte-identical after migration, nobody
is auto-promoted, and old librarian logins keep working.

### Indexes at scale

`books(category)`, `books(author)`, `copies(status)`,
`copies(book_id, status)`, `loans(returned_on, due_on)`,
`loans(member_id, returned_on)`, `holds(book_id, status)`,
`holds(member_id, status)`, `fines(member_id)`, and `users(role)` exist in
both fresh seeds and migrated databases. Title contains-search is still a
leading-`%` LIKE over `books` — a full scan by construction, honestly
measured at ~0.02–0.05s at FULL scale; category/author equality and the
copy/loan/hold hot filters are the indexed paths.

## Environment variables

Copy the names from `.env.example` into your shell or a local `.env.local`
file. Never commit real secret values.

| Variable | Required | What it does |
|---|---|---|
| `LIBDESK_SECRET` | Yes, outside local dev | Signs session cookies. The app refuses to start without it (fail closed, no default secret). Set it in the Vercel dashboard **before** deploying the secret gate, or the demo goes down by design. |
| `LIBDESK_DEV` | No | `1` allows local demo startup without `LIBDESK_SECRET` (an ephemeral per-process key is generated). Never set in production. |
| `LIBDESK_SECURE_COOKIE` | No | `1` adds the `Secure` flag to the session cookie; set it whenever serving over HTTPS. Off by default so local http works. |
| `LIBDESK_DB` | No | SQLite path override. Defaults to `libdesk.db`; Vercel uses `/tmp/libdesk.db`. |
| `LIBDESK_SEED_PROFILE` | No | `small` or `full` seed profile for `seed.py`. Unset/empty means `full` for the CLI; the app auto-seed, Vercel entrypoint, and `check.py` bulk sections always use `small`. |
| `LIBDESK_TESTING` | No | Lets `check.py` import the app without a secret. Test seam only (see `check.py`). |
| `PORT` | No | Local dev port. Defaults to 5050. |

> **Vercel is an ephemeral demo only — not production.** Each serverless
> instance keeps its SQLite database in `/tmp`, rebuilt from `seed.py` on
> cold start. Writes are lost when the instance is recycled and are not
> shared between instances, so the Vercel demo must never be treated as the
> system of record. Production is a single VM (campaign PR-13).

## Deploy on a VM

Production topology is deliberately boring: **one VM, one process,
persistent disk.** SQLite stays a single file — never swap it for a server
database. Vercel is an ephemeral demo only (its database is rebuilt from
seed in `/tmp` per cold start, see `api/index.py`); never run production
there, and never point the VM service at Vercel.

The app serves through Waitress as a single process (`python wsgi.py`,
or any WSGI server importing `application` from `wsgi.py` — that import
path does not seed, so run `seed.py` with `LIBDESK_DB` set first). One process
is a hard requirement, not a tuning choice: login throttling and sessions
live in process memory, and every worker would otherwise contend on the
same SQLite file with its own view of that state. The process binds to
loopback only; a TLS reverse proxy in front (example: `deploy/Caddyfile`)
is the only public exposure. Python 3.12 is pinned in `.python-version`;
3.11 (the other CI matrix leg) is also supported.

Keep the database outside the repo on the persistent disk, e.g.
`/var/lib/libdesk/libdesk.db`, and point the service user at it through
an env file (`deploy/libdesk.env.example` is the template; on the VM it
lives at `/etc/libdesk/libdesk.env`, mode `0600`, never committed).
`deploy/libdesk.service` is the matching systemd unit: dedicated
`libdesk` user, `WorkingDirectory` at the checkout, `ExecStart` via the
venv's Python running `wsgi.py`, `Restart=on-failure`, and hardening
that still allows writing the persistent database directory.

Environment variables (names only — values belong in the VM's env file):

| Name | Default | What it does |
|---|---|---|
| `LIBDESK_DB` | `libdesk.db` next to the code | SQLite path for the app, `seed.py`, and `backup.py`. Production sets it outside the repo. |
| `LIBDESK_SECRET` | — | Signs session cookies. Set a long random value on the VM. |
| `LIBDESK_HOST` | `127.0.0.1` | Bind address for `app.py` and `wsgi.py`. Leave loopback behind the TLS proxy. |
| `LIBDESK_PORT` | `PORT`, else `5050` | Listen port for `app.py` and `wsgi.py`. |
| `LIBDESK_BACKUP_DIR` | `<db_dir>/backups` | Where `backup.py` writes timestamped backups. Must be outside the repo. |

Bootstrap admin (Decision 7): on a fresh production database,
`LIBDESK_BOOTSTRAP_USERNAME`, `LIBDESK_BOOTSTRAP_PASSWORD`, and
`LIBDESK_BOOTSTRAP_DISPLAY_NAME` create the first admin from the env
instead of seeding demo accounts. Set the password (minimum length
enforced there) only in the VM env file, and unset it after the first
admin sign-in.

Day-to-day deployment procedures:

```bash
# Install (once, in a venv at the checkout):
python -m venv venv && venv/bin/pip install -r requirements.txt

# Seed/rebuild the production database at the env-named path:
LIBDESK_DB=/var/lib/libdesk/libdesk.db venv/bin/python seed.py

# Serve (systemd example: deploy/libdesk.service):
venv/bin/python wsgi.py
```

**Backup, nightly.** `python backup.py` copies the database with
sqlite3's online backup API (WAL-safe), writes a timestamped
`<stem>.backup-YYYYMMDD-HHMMSS.db` under `LIBDESK_BACKUP_DIR` or
`<db_dir>/backups/`, refuses in-repo destinations and overwrites, and
prints only the backup path after `integrity_check` passes.
`deploy/libdesk-backup.timer` + `deploy/libdesk-backup.service` schedule
it nightly under systemd.

**Restore (tested procedure).** Stop the service, copy a verified backup
over the live `LIBDESK_DB` path, start the service, and confirm sign-in
and the seed counts (SMALL: books 40, copies 90, members 25, loans 40;
FULL: books 10,000, copies 23,042, members 1,500, loans 16,040). This exact round-trip — seed a throwaway database,
insert a sentinel row, back it up, open the restored copy, and check the
counts plus sentinel — is automated in `check.py`
("backup round-trip preserves seed counts and a sentinel row").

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
copies(id, book_id, accession_no, status)   -- available | on_loan | held | damaged | lost | withdrawn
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

A fresh SMALL seed creates 40 books, 90 copies, 25 members, and 40 loan
records (28 active, 12 of them overdue, and 12 returned); a fresh FULL seed
creates the library-scale dataset in the
[scale table above](#seed-profiles-and-scale). Re-running `python seed.py`
always deletes and rebuilds `libdesk.db` (backing up any existing database
beside itself first).

## Where the math and SQL run

The math is not a separate tour. Each concept lives in a feature:

| Concept | Where it appears |
|---|---|
| Sets and set difference | `available = owned − on loan − not available` (damaged/lost/withdrawn/held) on the book page and in `dm.available_copies` |
| Cartesian product + policy filter | “Ready to borrow” on a member profile, and the co-borrow recommendations |
| Relations and zero-one matrix | **Insights → Borrowing relation** grid |
| Reflexive / symmetric / transitive | **Insights → Reader connections**, with the live counterexample |
| Functions, domain, range, injectivity | `copy_to_book` and `member_to_active_loans` in `libdesk_math.py`; verified by `check.py` |
| Product rule | **Insights → Loan state space**: copies × 3 loan lengths (90 × 3 = 270 products on the SMALL seed; a labelled scoped slice at FULL scale) |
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
check.py                  acceptance battery incl. the FULL-scale gate (temporary databases)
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
internal/                 project-process docs (campaign prompts/log; not app requirements)
demo-script.md            2-minute walkthrough
```

## Screenshots

| File | What it shows |
|---|---|
| `login.png` | Split login screen with both demo accounts (dev mode only) |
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

`python check.py` covers 272 records (SMALL bulk sections plus the
FULL-scale sections from PR-S4b through PR-S8, which reuse shared
full-profile builds):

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
- non-dev fresh DB seeds no demo accounts; dev mode seeds both
- login demo box appears only in dev mode, and demo credentials cannot log in on a non-dev DB
- bootstrap env creates one admin when zero admins exist, never overwrites an existing password, and absent/short passwords create none; migration v4 preserves every user row/hash and admits the admin role
- `python seed.py` and `python app.py` refuse to seed demo data in non-dev mode without a bootstrap password, while the Vercel entrypoint imports and seeds its ephemeral database with no user accounts (throwaway subprocess probes)
- `wsgi.application` is the Flask app, with loopback/port defaults from the env
- a backup round-trip preserves the seed counts and a sentinel row, refuses in-repo destinations, and never overwrites
- `seed.py` honors the `LIBDESK_DB` target path
- at FULL scale: JSONL/database agreement, category bounds, real-ISBN share, copy/member/user/loan/hold/fine counts recomputed independently, the seed-invariant battery as SQL (one active loan per copy, ≤5 active per member, no duplicate active title, copy-status consistency, renewal arithmetic, fine arithmetic, exactly one student login per member), and consolidated hot-page timings within budget (catalog/members/circulation/dashboard/member detail <2s, Insights <3s, full seed ≤120s)
- `scripts/full_seed_smoke.py` (the CI full-seed smoke) builds the FULL dev seed offline and asserts the headline counts plus one sampled cohort password per role

## Demo

The 2-minute walkthrough is in [`demo-script.md`](demo-script.md).

## Notes

- The database is a generated artifact. Run `python seed.py` before a demo so
  due dates and the 12-overdue state are current.
- `LibDesk-Documentation.pdf` and `docs/` describe the earlier four-screen
  build and are kept for reference; the running app is the source of truth.
- No payments, external services, or network calls are used.
