# LibDesk Upgrade Campaign Prompt

Copy everything below the line into a fresh OpenCode/agent session run in this
repo. It is the standing order for turning LibDesk from a discrete-math final
project into a real, usable library site — via many small PRs, executed like a
company with specialist teams, not one giant rewrite.

---

## Mission

- Turn LibDesk (Flask + SQLite, `app.py`, 25 routes) into a site a small campus
  library can actually run for real members: secure sign-in, protected forms,
  renewals, holds, fines, notifications, account admin, receipts, imports,
  audit trail, backups, CI, and an honest single-VM deployment path.
- Preserve what must not break: the discrete-math layer stays live
  (`libdesk_math.py`, Insights page, `check.py` independently recomputes every
  result), the offline/no-CDN property stays, seed determinism stays
  (40 books / 90 copies / 25 members / 28 active / 12 overdue).
- Land the work as a sequence of small PRs (target: each PR ≤ ~250 changed
  lines excluding tests/screenshots, one concern, one branch, mergeable alone).
  Never one big-bang PR. Never rewrite the framework. Never swap SQLite for a
  server DB in this campaign — production topology is one VM, one process,
  persistent disk (see PR-13). Vercel stays demo-only until that changes.

## Checkable end state (the campaign is done when all of these are provable)

- `curl /healthz` answers 200 unauthenticated; every response carries CSP,
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: same-origin`; HTML responses are `Cache-Control: no-store`.
- Starting the app without `LIBDESK_SECRET` fails closed (dev flag required to
  bypass); no demo credential (`librarian/library123`, `student/student123`)
  exists in a non-dev deployment; the login page shows the demo box only in dev.
- Every POST form carries a synchronizer CSRF token; tokenless POSTs get 400;
  logout is POST-only. Login is throttled and timing-safe. `TESTING` config
  alone can never authenticate a request as librarian.
- A student can renew (policy rules enforced server-side), place/cancel a hold,
  see fines owed, and open notifications — and cannot see other members'
  borrower names, system counts, or any librarian mutation.
- A librarian can create/link/reset/remove portal accounts from the member
  page (no more "remove the account first" dead end), assess/pay/waive fines,
  mark copies lost/damaged/withdrawn, import books/members by CSV, export
  catalog/members/circulation CSV, print borrow/return receipts, and read a
  who-did-what audit log.
- `python check.py` covers auth, permissions, every page render, CRUD
  round-trips, and the new features; CI runs it on Python 3.11 + 3.12 on every
  PR. A nightly backup exists and one restore has been tested.
- Phone-width login works; skip link exists; icon actions have accessible
  names; error toasts use `role="alert"` and don't vanish; submits show a
  pending state (no double-submit).

## Non-negotiables

- Verify before declaring done: run `check.py`, probe the live server with
  curl, capture before/after screenshots. No verification, no PR.
- Run `sol-loop` (read-only reviewer subagent, session-default model, no model
  override) on every PR diff and get APPROVE with no open blocker/should
  before push. Budget: 3 rounds; extend to 5 only for security/auth/data-loss
  PRs. Budget-end is not approval — a disputed item goes to the user.
- Never touch unrelated dirty files in the main checkout
  (`git status --short` first; user work may be uncommitted). Work in a
  separate `git worktree` per PR branch from clean `origin/main`.
- Never run `seed.py` against the real `libdesk.db` except in a throwaway
  copy/worktree. `check.py` uses a temp DB — keep that invariant.
- Never print secret values (`.env.local`, cookies) in logs, PRs, or commits.
  Key names only.
- Ask the user before: merging anything, flipping the fail-closed secret gate
  in production, deleting data, or deciding any item in "Decisions required".
  Opening a PR is authorized by this campaign; merging is not.
- PR body always: Problem / Change / Scope / Verification / Before and After
  screenshots (both, committed under `screenshots/upgrade/`).
  Title: one human sentence explaining why it matters (house style:
  "Fix reports page when there are no overdue loans").

## Team operating model (how "up to 200 subagents" actually works)

- Total subagent runs across the campaign: up to ~200, spent as waves per PR
  (≈3 auditors + 1 implementer + 1 sol-loop reviewer + 1 verifier per PR ×
  ~25 PRs ≈ 150, plus audit re-runs). Concurrency is capped by file
  disjointness — never 200 simultaneous writers, never two writers in one
  checkout.
- Worker subagents (audits, implementation, verification): model
  `opencode/muse-ember-1.1-free` (OpenCode Zen) when the harness accepts a
  model override. The sol-loop reviewer is the exception: no model override,
  session default, per the sol-loop skill.
- Wave shape per PR: (1) parallel read-only audits of the touched slice,
  (2) ONE implementer in its own worktree/branch, (3) main agent integrates
  and runs checks, (4) ONE sol-loop reviewer on the frozen diff,
  (5) fix round, (6) push + PR. Auditors never edit. Implementers never
  review their own diff.
- Audit method (apply per PR slice): inventory every claim with file:line;
  classify — restates code → delete; mechanically enforceable → convert to
  test/lint/CI first, then delete prose; irreducible judgment → keep only if
  concise. Prove empirically (run it, probe it, screenshot it). Recurring
  failure classes become tests, not reminders.

## Per-PR gate (definition of done, all must hold)

- [ ] Branch from clean `origin/main` in a dedicated worktree; diff ≤ ~250
      lines of behavior code; touched files match the roadmap entry.
- [ ] `python check.py` green, including new records for the new behavior
      (a PR without a failing-without-it test is unfinished for behavior code).
- [ ] Live probes: curl the changed endpoints/headers; browser console error
      count 0 on touched pages; before/after screenshots committed.
- [ ] sol-loop APPROVE on the current diff; blocker/should ledger resolved
      or user-escalated.
- [ ] PR opened against `main` with the required body sections; no merge
      without user go-ahead.

## Decisions required before coding those PRs (ask the user, don't guess)

1. `/return` policy: desk-only (librarian_required) recommended — UI text
   already says "return at the desk" (`my_loans.html:51`) while the endpoint
   lets students return their own loan (`app.py:1489-1491`). Confirm.
2. Renewal rules: renew overdue loans? renewals remaining per loan? extends
   from today or from current due date? (Recommended: not while overdue,
   max 2 renewals, extend from due date, refuse if a hold queue exists.)
3. Holds: pickup window in days (7 recommended), max holds per member (3),
   does a hold block renewal (recommended yes).
4. Fines: cap per loan (e.g. price of book or fixed cap), grace days (0/1).
5. Loan limits: max active loans per member (5?), block borrowing while
   overdue/fine-owed (recommended yes).
6. Demo-mode flag: confirm `LIBDESK_DEV=1` is the only way demo accounts and
   the login demo box appear, and set `LIBDESK_SECRET` in the Vercel
   dashboard BEFORE merging PR-2 (else the demo goes down — by design).
7. Email: confirm deferred (app is offline by design). Librarian-issued
   temporary passwords cover reset; no email columns/mail tokens this campaign.

## Roadmap — small PRs in order (evidence anchors abbreviated; full audit
findings in the appendix below)

Wave 0 — operability floor (PR-1 DONE — see PR):
- PR-1 Headers/health/500: **done** in
  https://github.com/not-wowmagic/libdesk/pull/1 (impl `acaf08f` on
  `feat/production-hardening`, base `origin/main@321a495`). `after_request`
  CSP+nosniff+DENY+Referrer-Policy+HTML no-store; unauthenticated
  `GET /healthz` (`SELECT 1`); `500.html` + logged handler. Files: `app.py`,
  `templates/500.html`, `check.py` (+2 records).
  Decision record: CSP keeps `'unsafe-inline'` for style/script because the
  codebase still has inline `style=` width bars (catalog/dashboard/insights)
  and one `onclick="window.print()"` (reports) — tightening those belongs to
  the later UX PRs, not PR-1. Unauthenticated 500s redirect to `/login`
  (mirrors the 404/403 handlers) and `/healthz` answers JSON 500, so a dead
  database fails probes cleanly instead of redirect-looping through
  `base.html`, which re-queries the DB. Verify: `python check.py` 17/17
  (both new records fail on `origin/main` code), live curl probes, browser
  console 0 errors on login/dashboard/my-loans/reports.

Wave 1 — fail-closed config & auth (security blockers; sequential, disjoint hunks):
- PR-2 Secret gate + cookie policy + env hygiene: refuse start without
  `LIBDESK_SECRET` unless `LIBDESK_DEV=1` or testing config set pre-import;
  explicit `SESSION_COOKIE_HTTPONLY/SAMESITE=Lax`, `Secure` via env flag;
  `MAX_CONTENT_LENGTH`; `.env.example` (names only); `.gitignore` dedupe +
  `!.env.example` + `*.db-wal/shm`; fix docstring port 5000→5050 (`app.py:7`);
  README env table + "Vercel = ephemeral demo" warning. Files: `app.py:49-53`,
  `api/index.py`, `.gitignore`, `.env.example`, `README.md`.
  ⚠ Merge blocker: `LIBDESK_SECRET` must be set in Vercel first.
- PR-3 CI (parallel-safe, new files only): `.github/workflows/ci.yml` runs
  `check.py` on 3.11/3.12 (+ruff). Do early; protects every later PR.
- PR-4 Kill the TESTING bypass + login timing: delete auto-librarian block
  (`app.py:198-211`); `check.py` logs in through `/login` with a real session
  helper; unknown-user login still runs a dummy hash check (`app.py:281-284`).
- PR-5 Gate demo accounts: demo seeding in `support.py:61-86` and the login
  demo box (`login.html:73-85`) only under `LIBDESK_DEV=1`; env/CLI bootstrap
  for the first real librarian (password from env, never a published default).
- PR-6 Login throttling + password policy: per-IP/per-username attempt
  counter/backoff in login POST (`app.py:269-292`); reject password reuse and
  <12 chars at change (`app.py:1751-1776`); rotate session on password change.
- PR-7 CSRF everywhere (largest security PR — alone): synchronizer tokens on
  all POST forms (catalog/members/circulation/settings/password), reject
  tokenless POSTs 400; logout becomes POST-only (forms in `base.html:88`,
  `settings.html:161`); update `check.py` POST flows to fetch tokens first.
- PR-8 Authz tightening: students see no borrower names/due dates on
  `book_detail` (`app.py:861-889`, `book_detail.html:141,208`); `/return`
  becomes librarian-only per Decision 1; student settings page hides system
  counts/DB filename (`app.py:1731-1748`).

Wave 2 — data integrity & serving:
- PR-9 Validation caps: length limits + ISBN format check on book/member
  forms; settings fine must be finite and bounded (`math.isfinite`, cap),
  reject `nan`/`inf` (`app.py:909-924,957-972,1146-1156,1690-1711`).
- PR-10 LIKE/CSV injection one-liners: escape `%`/`_` in search terms +
  `ESCAPE '\'` (`app.py:327-332,544-549,595-598`); prefix `=+-@` cells in CSV
  export (`app.py:1659-1663`); fix `safe_next` backslash case (`app.py:158-161`).
- PR-11 SQLite hardening: `PRAGMA journal_mode=WAL` + `busy_timeout=5000` in
  `get_db()` (skip `:memory:`); `set_settings()` inside `BEGIN IMMEDIATE`;
  borrow/return catch `sqlite3.Error` → rollback + refusal flash, not 500.
- PR-12 Migrations + seed safety: `PRAGMA user_version` runner in
  `ensure_support_schema()` — create core tables + partial unique index
  (`seed.py:61-63`) on existing DBs, `ALTER TABLE ADD COLUMN` when absent;
  `seed.py` copies existing DB to a timestamped backup before unlinking.
- PR-13 Real serving pack: pinned `waitress` (+ explicit pinned `Werkzeug`),
  `HOST` env at `app.py:1814`, `wsgi.py`, `deploy/libdesk.service` +
  Caddyfile example, `seed.py` CLI honors `LIBDESK_DB`, `backup.py`
  (sqlite backup API → timestamped files outside repo), `.python-version`,
  README "Deploy on a VM" (single process, loopback behind TLS proxy,
  persistent DB dir; Vercel labelled demo-only).

Wave 3 — UX quick wins (each CSS/template-only where possible):
- PR-14 Mobile login: ≤760px single-column `.auth-shell` (`style.css:2766-2770`);
  phone sign-in currently unusable (~106px form column at 375px).
- PR-15 Skip link + sidebar disclosure: `#content` skip link, `id/tabindex`
  on `<main>`, footer out of `<main>` (`base.html:12-13,131-152`);
  `aria-expanded/controls` on menu toggle + `visibility:hidden` closed
  sidebar (`style.css:3068-3079`, `app.js:11-19`).
- PR-16 Accessible names: `aria-label` on 9 title-only icon actions/loops
  (`catalog.html:109-124`, `members.html:125-138`, `dashboard.html:110-112`,
  `base.html:88-90`); labels on 3 placeholder-only toolbar searches
  (`catalog.html:25-26`, `members.html:43-44`, `circulation.html:118-119`).
- PR-17 Contrast/focus CSS: fix 3.63:1 nav-section, 4.2:1 footer muted,
  4.34:1 grey badge, 1.92:1 placeholder, 2.54:1 focus outline
  (`style.css:5-24,71-73,181-182,467-468,649-652,1551`); stop inputs
  suppressing `:focus-visible`.
- PR-18 Toasts + submit pending: error toasts `role="alert"`, no auto-dismiss
  (pause on hover/focus); global submit handler disables submitter +
  "Working…" (17 POST forms currently double-submittable).
- PR-19 Dialog hygiene: restore trigger focus on close, strip
  `?edit=`/`#add-book` deep links on close, dirty-check backdrop/X closes
  (`app.js:22-81,157-161`).
- PR-20 Tap targets: 40px row-action buttons with ≥6px gaps, 32px
  toast-close/password-toggle (`style.css:552-573,2729-2744`). Deliberate
  density change — screenshot pair required.
- PR-21 Empty states + print finish: `{% else %}` mini-empties (dashboard
  popular/recent, insights top-readers, book copies), disable Issue when no
  copies exist, `@page` margins + global `.page-actions` print-hide.
- PR-22 Validation preservation: POST errors redirect back with old input,
  dialog reopens (`?edit=`/`#add-book`), `aria-invalid`/`aria-describedby`
  on culprit fields; password hint linked (`settings.html:117,129-135`).

Wave 4 — real library features (value order; dependencies noted):
- PR-23 Renewals (librarian desk): `POST /loans/<id>/renew` beside
  `return_loan`; rules per Decision 2; buttons in `circulation.html`,
  `member_detail.html`. Fast-follow PR-23b: student-own renew in `my_loans.html`.
- PR-24 Pagination (catalog): limit/offset+count in `catalog_rows`
  (`app.py:534-582`), `page` param, filter-preserving pager; fix `?edit=`
  deep-link server-side (`app.js:72-81`) or it breaks across pages.
  Repeat slices later for members/circulation (PR-24b).
- PR-25 Portal account admin: librarian create/link/reset/remove user from
  `/members/<id>` (replaces badge at `member_detail.html:28-30`; unblocks
  `delete_member`'s impossible "remove account first" and the `no_member`
  dead end). No schema change.
- PR-26 Holds MVP: `holds` table (`support.py` SUPPORT_SCHEMA), place/cancel
  routes, borrow precedence + pickup expiry job-on-read, student "Place hold"
  on all-out books (`book_detail.html:33-39`), "My holds" + queue panel.
- PR-27 Fines ledger: `fines` table; assess `days_late × fine_per_day` inside
  `return_loan` transaction; balance on member detail + my-loans; pay/waive
  routes (librarian); Report 03 switches estimated→actual.
- PR-28 Receipts: `GET /loans/<id>/receipt` (owner-or-librarian), printable
  borrow/return slips reusing print CSS.
- PR-29 Notifications inbox (derived, no new table initially): due-soon,
  overdue, hold-ready, fine-owed; nav badge for students; read-state table
  only if derived proves insufficient.
- PR-30 CSV export: catalog/members/circulation exports generalizing
  `export_report` pattern (`app.py:1647-1671`).
- PR-31 CSV import: books first (transactional, ISBN-unique, accession
  allocation mirroring `add_book`), then members slice. Validate row-by-row;
  report per-row errors; never partial-write a bad file silently.
- PR-32 Copy lifecycle: lost/damaged/withdrawn statuses (CHECK rebuild via
  PR-12 migration machinery), per-copy status route, `libdesk_math`
  availability subtracts non-available statuses (verify: owned −
  (on_loan+lost+…) = available invariant in check.py).
- PR-33 Announcements: multi-notice table with expiry/audience replacing the
  singleton string; render on librarian dashboard + student dashboard.
- PR-34 Audit log (LAST, alone): `audit_log` table, `log_event()` in every
  POST handler, librarian `/audit` page. Scheduled last because it touches
  every handler — maximum conflict surface if done early.
- Deferred (need decisions/deps, do not start): self-registration + email
  forgot-password (needs email decision; librarian-mediated PR-25 covers
  campus reality); bulk actions + member/loan sorting (after PR-24 pattern);
  tokenised CSS spacing/type/radius (zero-visual-change refactor, filler PR);
  managed-Postgres migration (only if multi-instance hosting ever required).

## Execution order & parallelism

- Strictly sequential: PR-1 → PR-2 → PR-4 → PR-5 → PR-6 → PR-7 (auth/config
  hunks collide otherwise). PR-3 (CI) parallel-safe any time after PR-1.
- Wave 3 PRs are file-disjoint enough to run 2–3 implementers in separate
  worktrees (CSS-only vs template-only vs JS-only partitions), merged in
  order. Wave 4 follows its dependency notes (25 unlocks student features;
  26→29, 27→28/29; 12 before 32; 34 last).
- After each PR: update this file's roadmap (mark done, record PR link and
  any decision taken) in a docs commit on that PR's branch.

## Appendix — evidence base (2026-12-10 audits; re-verify before citing)

Security blockers: hardcoded `SECRET_KEY` fallback (`app.py:51`); demo
accounts auto-seeded + shown on login (`support.py:61-86`, `login.html:73-85`);
zero CSRF anywhere (all POST routes `app.py:909-1751`); cookie flags unset
(`app.py:49-53`); login unthrottled + unknown-user timing gap (`app.py:281-284`);
TESTING auto-librarian bypass (`app.py:198-211`). Shoulds: GET logout
(`app.py:302-306`); student borrower-name exposure (`app.py:861-889`);
student self-return vs desk-only UI (`app.py:1489-1491`); unbounded/non-finite
fine setting (`app.py:1705-1711`); LIKE wildcards unescaped; settings save
non-transactional; no WAL/busy_timeout; settings counts visible to students
(`app.py:1731-1748`); `safe_next` backslash (`app.py:158-161`).
Verified good: parameterized SQL throughout, Jinja autoescape, FK on,
pbkdf2 hashes, borrow/return atomic conditional updates, partial unique
index exists in seed (`seed.py:61-63`) but is never created on old DBs.

Ops: Vercel+SQLite is demo-only by construction (`api/index.py:16-43` —
per-instance `/tmp`, lost writes); no production server config anywhere;
`seed.py` deletes DB with no backup; `__main__` silently reseeds demo data if
DB missing (`app.py:1809-1812`); auth/HTTP layer untested (`check.py:76-81`
TESTING bypass, only borrow/return POSTs exercised); no CI/lint/tests
framework; no logging or `/healthz`; `.env.local` inert (no dotenv loading)
and `LIBDESK_SECRET` absent from it; `requirements.txt` = Flask only with
Werkzeug unpinned transitively; docstring port 5000 vs code 5050 (`app.py:7`
vs `:1813`); README links to gitignored/untracked assets.

UX highs: phone login unusable (`.auth-shell` never collapses,
`style.css:2766-2770`); off-canvas sidebar stays tabbable (`style.css:3068-3079`);
no skip link, footer inside `<main>` (`base.html:12-13,131-152`); 9
title-only icon actions lack accessible names; 3 toolbar searches are
placeholder-only labels. Also: error toasts auto-dismiss with typed dialog
input lost on redirect; zero submit pending states on 17 forms; contrast
fails listed in PR-17; no pagination anywhere (unbounded fetchall).

Product dead ends: all-out book → no hold action for students; loan screens
read-only; account-linking loop impossible in UI (`no_member.html:8` vs
badge-only `member_detail.html:28-30`); forgotten password = lockout; overdue
report rows inert; damaged copies have no lifecycle (CHECK allows only
available/on_loan, `seed.py:36`); renewals/fines/notifications-delivery/
imports/audit-log/pagination all missing (route inventory: 25 routes,
`app.py:260-1786`).

---
End of prompt. Execute Wave 0→1 in order; open PR-1 first; stop and ask the
user at every "Decisions required" item that blocks the PR in hand.
