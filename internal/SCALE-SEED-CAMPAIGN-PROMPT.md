# LibDesk Massive Seed Campaign — Unattended Multi-PR Prompt

Copy everything in this prompt into a fresh OpenCode/agent session run in a
clean checkout of https://github.com/not-wowmagic/libdesk (branch `main`,
all PRs #1–#37 merged). Standing order: grow LibDesk from a 40-book demo
to a library-scale dataset — 10,000 REAL books across 100+ categories,
1,500+ users, 25 librarians, and a real admin role — landed as sequential,
individually verified PRs. Finish the whole campaign without asking the
user anything, except at the hard stop conditions below.

---

## Mission

- Grow the seed from 40 books / 90 copies / 25 members / 2 demo users to:
  **~10,000 real published books** (sourced from Open Library and Project
  Gutenberg — never invented titles), **~22,000 copies, 1,500 members,
  1,500 student logins, 25 librarians, 3 admins** (1,528 user rows),
  plus matching circulation history (~16,000 generated loans, ~900 holds,
  consistent fines). Book records are sourced and verifiable; copies,
  loans, and fictional demo patrons/staff are deterministically generated
  by `seed.py` — never a committed `.db`, never a committed generated
  SQL dump.
- Add a third role, `admin` (system administrator), as a strict superset
  of librarian, with staff-account management librarians cannot do.
- Prove the app stays fast and correct at that scale: catalog/members/
  circulation search+paging, reports, and Insights (whose member×book
  matrices and Warshall closures are O(n²)/O(n³) today) must be scoped,
  indexed, and timing-budgeted — never silently truncated.
- Land it as sequential PRs **PR-S1, PR-S2, PR-S3, PR-S4a, PR-S4b, PR-S5,
  PR-S6, PR-S7 (may split S7a/S7b), PR-S8** — each: one concern, branch
  from clean `origin/main`, `check.py` green with a test that fails
  without the change, live probes, before/after screenshots, `sol-loop`
  APPROVE, push, open PR, then merge (authority below) before branching
  the next PR from updated `main`.
- Preserve every hardening invariant from PRs #1–#37: fail-closed
  `LIBDESK_SECRET`; dev-only demo accounts (`LIBDESK_DEV=1` is the ONLY
  switch); CSRF on every POST; login throttling + timing-safe dummy hash;
  PBKDF2 for real accounts; escaped LIKE search; CSV formula-prefixing;
  WAL + busy_timeout; `PRAGMA user_version` migrations that never rewrite
  user rows; nightly backup; audit log on every desk action; 15-row
  pagination; offline app, **zero new runtime dependencies** (the book
  fetch script is build-time only, stdlib urllib).

## Checkable end state (done = all provable)

- **Books:** ≥6,000 sourced real titles (target 10,000 including the
  canonical 40) across **≥100 categories** (floor 90 only if merges are
  logged per Decision 3), each surviving category ≥25 books and ≤8% of
  catalog. 100% of non-canonical records carry a source ID from Open
  Library or Project Gutenberg; ≥60% carry a checksum-valid real
  ISBN-13; **zero generated titles/authors** (auditable via
  `seed_books.provenance.json`); canonical 40 keep ids 1–40 with their
  ISBNs corrected to verified real ones.
- **Full seed** (`python seed.py`, full profile, dev) builds in ≤120s
  (target ≤60s; record measured time + machine + Python version in the
  PR body): copies ≈2.2× the actual book count (exact number derived
  from the distribution table over the real dataset size and asserted)
  · members 1,500 · loans 40,040 (40 canonical + 16,000 generated:
  4,000 active + 12,000 returned) · users 1,528 (1,500 student +
  25 librarian + 3 admin) · holds ~900.
- Re-running the seed twice yields identical table contents row-for-row
  (excluding `users.password_hash` salts — compare every other column,
  then verify each sampled hash against its known dev password).
  Canonical core is stable: books 1–40, members 1–25 (member 1 =
  Alicia Ramos), the original 28 active / 12 returned loans, flagship
  logins `librarian`/`library123` and `student`/`student123`. Generated
  data appends after the canonical core and never overwrites a canonical
  copy's status or loan.
- Seed invariants hold as SQL-checkable properties at full scale:
  one active loan per copy; ≤5 active loans per member; no member holds
  two copies of one title actively; copy `status` consistent with
  loans/holds/lifecycle stamps; loan dates ordered, `renewal_count`
  0–2 consistent with due dates; every fine belongs to a
  returned-overdue loan, `assessed = billable_days × rate_cents`,
  payments+waivers ≤ assessed; users: ≤1 student login per member,
  staff `member_id IS NULL`, usernames unique under `COLLATE NOCASE`,
  roles ⊆ {student, librarian, admin}.
- Roles behave exactly per Decision 6. Only admins see `/staff`;
  librarians and students are refused. Last-admin and self-lockout
  guards are transactional. Every staff-management action writes an
  `audit_events` row (`staff.created` / `staff.password_reset` /
  `staff.deleted`, actor role snapshot included, passwords never in
  details).
- Non-dev fresh DB still gets **zero** demo users; the only account
  created is the env bootstrap, which now creates an **admin**
  (Decision 7). `check.py` probes prove full-profile non-dev seed
  creates catalog/members but no user rows, and demo passwords cannot
  log in against a non-dev DB.
- Existing databases (schema v3, two-role CHECK) upgrade in place:
  rows, password hashes, settings, fines, holds, notifications,
  announcements, audit history byte-identical after migration; old
  librarian logins keep working; nobody is auto-promoted.
- Performance at full scale, measured and recorded in PR bodies:
  catalog search, members page, circulation overdue filter (15-row
  pages) each <2s; Insights scoped views <3s; full seed ≤120s.
  `EXPLAIN QUERY PLAN` records in `check.py` prove hot filters use
  indexes. CI never touches the network.
- `python check.py` green on Python 3.11 + 3.12: small-profile sections
  stay fast; ONE full-scale section builds the full DB once, asserts
  counts/invariants/timing, validates `seed_books.jsonl` offline, and
  logs in as canonical + generated accounts of every role. README
  carries the scale table, real-book provenance summary, account
  patterns, and the bootstrap-admin procedure.

## Decisions already made (do NOT ask — apply, log, move on)

Unattended protocol: this table is the authority. If a question arises
that is not covered here, write the options, your chosen default, and
your reasoning into the campaign log (`internal/SCALE-SEED-CAMPAIGN-PROMPT.md`,
created in PR-S1 and updated in every PR), apply the recommended-feeling
default, and continue. Never block. Surface all assumptions once, in
the final report, where the user can veto any of them with a follow-up PR.

1. **Merge authority.** Pasting this prompt IS the user's standing
   authorization to push branches, open PRs, AND merge each PR into
   `main` in sequence as its gate passes. Do not wait for per-PR
   approval between PRs. (Never in scope: deploying anywhere, touching
   Vercel/production env vars or secrets, touching a real `libdesk.db`
   outside a throwaway worktree copy.)
2. **Seed profiles.** Add `LIBDESK_SEED_PROFILE=small|full` selecting a
   `SeedScale` dataclass. SMALL = today's exact dataset (40/90/25/40,
   canonical users) — `check.py` bulk sections and the Vercel
   entrypoint (`api/index.py`) use small explicitly. FULL = the target
   numbers in this prompt — the `seed.py` CLI default when unset.
   Programmatic `seed_database(...)` callers pass a scale explicitly;
   app auto-seed on a missing DB uses small.
3. **Books (FULL) — REAL books only, library-wide.** 10,000 books means
   10,000 verifiable published books with real title/author/category
   pairings and a source ID each. **Generating titles or authors from
   word pools is forbidden.** (Physical copies, loans, holds, and
   fictional demo patrons/staff stay synthetic — demo data. Bibliographic
   records are not demo data.)

   **Taxonomy — at least 100 categories, not ~38.** Flat category list
   (the existing `books.category` text column), mainly Dewey-hundred
   subdivisions plus fiction-genre shelving categories. Minimum coverage
   (agent may add more, may not drop groups):
   - 000s: Computer Science; Information Science; Library Science;
     Reference & Encyclopedias; Journalism & Publishing;
     Books & Reading; General Knowledge & Miscellany
   - 100s: Philosophy; Ethics; Logic; Psychology; Mind & Cognition;
     Aesthetics; Self-Help & Personal Development; Religion &
     Spirituality; Christianity & Bible; World Religions;
     Mythology & Folklore
   - 300s: Sociology; Politics & Government; International Relations;
     Economics; Business, Management & Marketing; Finance & Accounting;
     Law; Criminology; Education; Social Welfare; Military Science
   - 400s: Linguistics; English Language & Grammar; Foreign Languages;
     Rhetoric & Composition; Writing & Communication; Translation Studies
   - 500s: Mathematics; Discrete Mathematics; Statistics & Probability;
     Physics; Chemistry; Biology & Life Sciences; Genetics & Evolution;
     Earth Science; Astronomy; Environment & Nature; Popular Science
   - 600s: Engineering; Programming & Software Development;
     Biotechnology; Medicine & Health; Nursing & Public Health;
     Agriculture; Food, Cooking & Nutrition; Technology & Inventions;
     Transportation
   - 700s: Art & Illustration; Architecture; Photography; Music;
     Film & Media Arts; Performing Arts & Theatre; Design;
     Sports, Games & Recreation; Gardening, Crafts & Hobbies
   - 800s: Literature — American; Literature — British;
     Literature — European; Literature — Asian;
     Literature — Philippine & Southeast Asian; Classic Literature;
     Poetry; Drama; Short Stories; Essays, Letters & Criticism;
     Humor & Satire; Literary Fiction
   - 900s: World History; Philippine History & Culture; Asian History;
     European History; American History; Geography & Travel;
     Biography & Memoir; Military History; Archaeology & Antiquities;
     Local History & Genealogy
   - Fiction genres (shelving category wins over Dewey when both fit):
     Mystery & Detective; Science Fiction; Fantasy; Horror; Romance;
     Thriller & Suspense; Historical Fiction; Adventure Fiction;
     War & Spy Fiction; Young Adult Fiction; Children's Literature;
     Comics & Graphic Novels
   - Cross-cutting: Study Skills & Learning; Careers & Work;
     Parenting & Family; Language Arts & Readers
   Every surviving category ends with **≥25 books and ≤8% of catalog**.
   A category verifying fewer than 25 real books is merged into its
   parent group (logged) — never padded with invented titles. If merges
   drop the count below 100 (floor 90), record the true count in the
   README and final report; do not fake the number.

   **Sourcing — public bibliographic sources only, fetched at PR-build
   time (the app itself stays offline):**
   - (a) Open Library subject/search data — verify live endpoint shapes
     and available fields (title, author, subjects, ISBN, work key) and
     use whichever bulk path actually works; (b) Project Gutenberg's
     published catalog (title, authors, subjects/bookshelves, language,
     download counts, Gutenberg ID). Suggested canonical endpoints to
     verify at runtime: `https://openlibrary.org/subjects/<subject>.json`
     and `https://openlibrary.org/search.json`, and Gutenberg's
     `pg_catalog` feed — if a path has moved, find its successor and
     record what you actually used in the manifest.
   - Filter to English/Filipino/Spanish where the source states a
     language. Rank Gutenberg by downloads, Open Library by edition
     count/ratings. Query per category: ≥3 source queries per category
     (OL subject, OL keyword, Gutenberg subject/bookshelf).
   - Commit `scripts/fetch_seed_books.py` (stdlib urllib only, polite
     User-Agent identifying the LibDesk seed dataset, rate-limit +
     retries; imports the shared taxonomy constant from `seed_data.py`
     — never duplicate the taxonomy) and its output:
     `seed_books.jsonl` (one record/line: `title, author, category,
     isbn13|null, source, source_id` — canonical 40 first when wired)
     and `seed_books.provenance.json` (source URLs/query templates
     actually used, retrieval date, per-source/per-category counts,
     dedupe + exclusion stats, mapping version). The committed JSONL
     is the canonical seed input; rerunning the script may drift —
     document that. Copy NO descriptions, covers, or other expressive
     metadata — bibliographic facts only.
   - Map each record to exactly ONE category with an explicit,
     priority-ordered rule table in the script (fiction genre >
     Gutenberg bookshelf > subject-keyword patterns > Dewey group),
     plus a stoplist for junk source tags ("Accessible book", "Protected
     DAISY", …). Print a coverage report (records/category before/after
     mapping); unmapped records are excluded and counted, not dumped
     into a catch-all.
   - Select the final ~10,000 by category round-robin on source rank
     (respects ≥25 / ≤8% bounds). If the verified pool exhausts below
     10,000, target = verified count (floor 6,000) and the README/
     checks derive the count from the file — **never pad to a round
     number with invented books.** Under floor = stop condition.
   - Identifiers: prefer a REAL ISBN from the source; normalize
     ISBN-10→13, validate check digits. Where no ISBN exists, store
     the source identifier (`GUT-<id>` or OL work-key suffix) in the
     isbn column — **never fabricate a checksum-valid-looking ISBN.**
     Record per record which kind it is; gate: ≥60% real ISBN-13,
     100% have `source_id`. Correct the canonical 40s' legacy sequential
     ISBNs to verified real ones in PR-S4a's dataset (applied when
     PR-S4b wires the file); their ids/titles/authors don't move.
   - Dedupe on normalized (title, primary-author surname) across
     sources/editions/translations, and against the canonical 40.
     "Anonymous" only where the source itself says so, ≤2% of catalog.
   - **No entry sourced from the agent's memory alone.** A title the
     agent "knows" enters only if a fetch run returns it with a source
     ID. `check.py` validates the committed file offline (counts,
     category bounds, uniqueness, ISBN checksums, source_id format,
     canonical exclusion) — CI never touches the network.

   **Copies (synthetic):** 1–5 per book weighted 30/30/25/10/5. In
   PR-S4b copies start available or lifecycle-unavailable
   (damaged/lost/withdrawn, stamped with generated staff usernames);
   `on_loan`/`held` are set only by PR-S6's loan/hold generation (plus
   the canonical core). Final statuses ≈55% available, on_loan exactly
   matching generated active loans, held matching ready holds, ~3%
   damaged, ~2% lost, ~3% withdrawn. No new book columns — provenance
   fields live only in the JSONL/manifest.
4. **Members & student users (FULL).** 1,500 members: ids 1–25
   canonical; names sampled **without replacement** from ≥120 given ×
   ≥180 family pools (Filipino/Spanish/English/international mix matching
   the existing roster), some rendered "First M. Lastname". Courses: the
   existing 4 plus ≥8 more (BS Computer Engineering, BS Statistics, BS
   Mathematics, BA English, BEd Elementary, BEd Secondary, BS
   Criminology, Associate in Computer Technology); `year_level` 1–4 per
   schema. Every member gets a student login: canonical `student`
   (member 1), others `student0002`… zero-padded by member id, display
   name = member name, `member_id` 1:1.
5. **Staff (FULL, dev-mode seeding only).** 25 librarians: canonical
   `librarian` (Elena Vargas) + `librarian02`…`librarian25`, generated
   display names, `member_id NULL`. 3 admins: `admin` (Adrian Soriano)
   + `admin02`, `admin03`. Seeded dev passwords are cohort-shared by
   design: students `student123`, librarians `library123`, admins
   `admin12345` (README documents the patterns; the dev-mode login demo
   box gains the flagship admin row). **Hash-once rule:** the seeder
   computes PBKDF2 once per distinct password and reuses the hash string
   for the cohort — 1,528 individual hashes would blow the seed-time
   budget; this exception applies ONLY to dev-seeded demo cohorts.
   Accounts created through the UI always get a fresh full-cost hash.
6. **Roles & permissions.** Levels: student < librarian < admin;
   "staff" = librarian|admin. Replace scattered `role == "librarian"`
   checks (grep them all — `librarian_required`, settings POST guard,
   dashboard/context badges, portal-admin surface, audit page, nav)
   with helpers (`is_staff`, `is_admin`, `staff_required`,
   `admin_required`); `librarian_required` accepts admin too. No
   existing librarian capability is removed. New admin-only Staff page:
   `GET /staff`, `POST /staff/create` (librarian or admin),
   `POST /staff/<id>/password-reset`, `POST /staff/<id>/remove`.
   Guards: cannot remove/reset yourself via this page (own password
   changes stay in Settings); cannot remove the last admin (re-count
   inside `BEGIN IMMEDIATE`); username rules mirror portal creation
   (trim, ≤ cap, no whitespace, NOCASE-unique re-checked in txn).
   Librarians keep managing **student** portal accounts from the member
   page exactly as today, and are refused by the staff routes. Schema:
   migration v4 rebuilds `users` widening the role CHECK to
   `('student','librarian','admin')` preserving every row/hash (the
   copies-lifecycle rebuild in `support.py` is the pattern — per-
   statement, savepoint under caller txn, named `MigrationError` on
   failure). Bump `SCHEMA_VERSION` by appending steps only; never edit
   an applied step.
7. **Bootstrap redefinition.** `bootstrap_first_librarian` becomes:
   fires iff **zero admins** exist (regardless of librarians) and a
   usable `LIBDESK_BOOTSTRAP_PASSWORD` (≥8 chars) is set; creates one
   `admin` with env username (default still `librarian`) / display name;
   username collision ⇒ creates nothing; existing admin ⇒ no-op,
   password never overwritten. Rationale for README: a trusted operator
   with env/shell access is the break-glass path for pre-admin
   databases; unset the variable after first sign-in. Migration v4
   promotes **nobody** automatically.
8. **Loans/holds/fines at scale (FULL).** Canonical 40 loan rows first,
   verbatim. Generated: 12,000 returned loans over ~3 academic years
   (ordered dates, lengths 7/14/21, renewals 0–2 consistent), 4,000
   active (due −40d…+21d); assert the generator's computed overdue
   count, not a wished number. Generator respects, in order: copy
   available → ≤5 active/member → no duplicate active title/member.
   ~900 holds (queued/ready/fulfilled/expired/cancelled; ready ⇒ copy
   `held` + `status_changed_by` staff snapshot). Fines: seeded history
   for returned-overdue generated loans in FULL only (compute the
   expected count from the generated data — on the order of 1,500 —
   some paid/waived via `fine_transactions`, balances ≥0). SMALL profile
   and all real-DB paths keep today's "starts empty, no retroactive
   fines" semantics — comment + README say so. Notifications and
   announcements are **not** seeded (lazy/by-design-empty today);
   verify lazy notification generation for a generated member instead.
   This PR is where generated copies flip to `on_loan`/`held`.
9. **Insights & recommendations scoping.** No signature changes in
   `libdesk_math.py`. Callers scope inputs: matrices (borrowing grid,
   reader connections, author closure) render a labelled deterministic
   slice — default first 100 members × 100 books by search/id, closure
   capped at ≤250 nodes — with visible scope text ("Showing 100 of
   1,500 members × 100 of 10,000 books — narrow with search") and
   `?member_q=&book_q=` parameters. Member-detail "ready to borrow" and
   recommendations become SQL-filtered + 15-row paginated (reuse the
   catalog pagination pattern), policy exclusions in SQL, not Python
   loops over the whole catalog/population. Silent truncation anywhere
   is a blocker finding.
10. **Indexes.** Add, via a newly appended migration step (never by
    editing applied steps) AND in the seed schema, so fresh and existing
    DBs both gain them: `books(category)`, `books(author)`,
    `copies(status)`, `copies(book_id,status)`,
    `loans(returned_on,due_on)`, `loans(member_id,returned_on)`,
    `holds(book_id,status)`, `holds(member_id,status)`,
    `fines(member_id)`, `users(role)`.
11. **`check.py` counts.** Inventory every hardcoded seed expectation
    (counts dicts, `== 40` book checks, backup round-trip 40/90,
    pagination totals, bootstrap-librarian counts) and parametrize by
    profile: SMALL keeps today's numbers as its expectation table;
    FULL gets expectations **recomputed independently in the check**
    (from the distribution tables and, for books, from the JSONL file
    itself — not copied from generator internals, though the JSONL
    count must equal the DB book count). Replacing an assertion with a
    weaker one without an invariant query beside it is not allowed.

## Stop conditions (the ONLY reasons to ask the user / halt a PR)

- GitHub auth/push permission failure, or `origin/main` moved in a way
  that does not rebase cleanly onto the PR branch.
- A real secret value would be required (prod env, real passwords) —
  tests use throwaway values in subprocess env only; never commit,
  print, or log any secret. Key names only.
- **No network route to either bibliographic source** (Open Library and
  Gutenberg both unreachable): park PR-S4a only — S2/S3 and other
  independent PRs continue — and report it as the headline blocker.
  Never substitute invented titles to unblock it.
- `sol-loop` blocker unresolved after 5 rounds on a security/auth/
  data-loss PR: park that PR (branch+PR stay open, mark BLOCKED in the
  log), continue with PRs that don't depend on it, report in the final
  summary. Never merge a disputed blocker.
- `check.py` red with no diagnosable root cause after systematic
  debugging: park that PR the same way. Everything else: decide per
  the table, log it, continue.

## Team operating model

- Waves per PR: (1) parallel read-only audits of the touched slice
  (inventory claims with file:line; classify restates-code → delete /
  mechanically-enforceable → test first / judgment → keep concise),
  (2) ONE implementer in its own worktree, (3) main agent integrates +
  runs checks, (4) ONE `sol-loop` reviewer (session-default model, NO
  model override) on the frozen diff, (5) fix round, (6) push + PR +
  merge on green.
- Worker subagents: `opencode/muse-ember-1.1-free` when the harness
  accepts overrides. Auditors never edit; implementers never review
  their own diff; never two writers in one checkout; concurrency capped
  by file disjointness.
- Verify before declaring done, every PR: `python check.py`, live
  probes against a throwaway `LIBDESK_DEV=1` server (seeded via
  `LIBDESK_DB` to a worktree temp path; curl endpoints + browser
  console 0 errors on touched pages), before/after screenshots
  committed under `screenshots/upgrade/scale-*`. Never run `seed.py`
  against a real `libdesk.db`. `git status --short` first; user work in
  the main checkout is untouchable — separate worktree per PR from
  clean `origin/main`.

## Per-PR gate (all must hold before merge)

- [ ] ≤ ~250 lines of behavior code (deterministic pools in
      `seed_data.py`, the `seed_books.jsonl` dataset, tests, and
      screenshots are exempt — data doesn't count, logic does); one
      concern; files match the roadmap entry.
- [ ] `python check.py` green incl. a record that fails without this
      PR's change; measured numbers recorded where the entry demands.
- [ ] sol-loop APPROVE on the current diff, no open blocker/should.
- [ ] PR body: Problem / Change / Scope / Verification (actual
      commands, outputs, timings) / Before and After screenshots
      (both, always). Title: one human sentence, house style
      ("Seed a library-scale catalog of 10,000 real books").
- [ ] Campaign file updated in the PR: roadmap checkbox, PR link,
      merge commit, decision-log entries, measured numbers.

## Roadmap — sequential PRs (merge each before branching the next)

- **PR-S1 Generator core + scale profiles (no visible change).**
  Create `seed_data.py`: `SeedScale` (SMALL + FULL constants), the
  taxonomy constant, member/staff name pools + generators, copy/loan
  distribution tables, and the `seed_books.jsonl` loader + offline
  validator (tested against small fixtures — the real dataset arrives
  in PR-S4a). Refactor `seed.py` onto it with `executemany` bulk
  inserts and the hash-once cache. SMALL profile reproduces today's DB
  exactly (counts + canonical rows asserted; determinism test: two
  seeds → identical dumps modulo password salts). Save this prompt
  verbatim as `internal/SCALE-SEED-CAMPAIGN-PROMPT.md` with the log section.
- **PR-S2 Admin role + migration v4 + permission matrix.** `users`
  CHECK rebuilt to three roles; helpers (`is_staff`, `is_admin`,
  `staff_required`, `admin_required`); every existing
  `role == "librarian"` site migrated with librarian behavior
  preserved; bootstrap→admin redefinition (Decision 7). Tests:
  migration round-trip from a hand-built v3 fixture (all support
  tables populated; hashes/settings byte-identical; failed step rolls
  back to v3), full route×role matrix (anon/student/librarian/admin ×
  every route) in `check.py`, bootstrap case table from Decision 7.
- **PR-S3 Staff page (admin).** `/staff` list + create/reset/remove
  for librarian/admin accounts, guards from Decision 6, audit events,
  nav entry admins-only, portal-account validation + refusal UX
  patterns reused. Screenshots: admin staff page, librarian refusal,
  student refusal.
- **PR-S4a Real book dataset.** `scripts/fetch_seed_books.py` +
  `seed_books.jsonl` (~9,960 non-canonical records; canonical 40
  included in-file with verified ISBNs) + `seed_books.provenance.json`
  + category-coverage report — all per Decision 3. PR body carries the
  category×source count table, dedupe/exclusion/unmapped stats, real-
  ISBN share. Offline validation records in `check.py` (schema, bounds,
  uniqueness, checksums, source_id formats). Dataset exempt from the
  line cap; no app/seed behavior change in this PR.
- **PR-S4b Wire the catalog.** FULL profile loads the JSONL (canonical
  first, then file order — deterministic); copies per Decision 3
  (available/lifecycle only at this stage); index migration (Decision
  10, books/copies part); catalog probes at full size: search by title
  fragment/author/category, pagination correctness (totals, last-page
  size), book-detail `owned − on loan − unavailable = available`
  arithmetic on generated-tail titles. Screenshots: catalog at scale,
  one real book's detail page.
- **PR-S5 Members, students, staff at scale.** FULL members + 1,500
  student logins + 24 generated librarians + 3 admins (Decisions 4–5),
  hash-once path; members search/paging probes at 1,500; real `/login`
  POSTs with CSRF flows as canonical student, generated student #1500,
  generated librarian, admin02 (all succeed; wrong password fails);
  non-dev full-seed probe = zero users. Screenshots: members page at
  scale, dev-mode login box incl. admin.
- **PR-S6 Circulation history at scale.** Generated loans/holds/fines
  per Decision 8; every seed invariant from the end state as SQL
  assertions in the seeder; copies flip to `on_loan`/`held`;
  reports (overdue, top titles, ledger) and member fine balances
  recomputed independently in `check.py`; circulation overdue filter
  indexed + timed. Screenshot: circulation overdue page at scale.
- **PR-S7 Scale-proof Insights & recommendations.** Scoping per
  Decision 9 across Insights (borrowing grid, reader connections,
  author closure, demand-vs-supply, loan state space) and member
  detail/recommendations; scope labels + search params; timing and
  query-plan records at FULL; scoped results cross-checked against
  brute-force recomputation on the same slice. Split into S7a
  (Insights) / S7b (member + recommendations) if the diff threatens
  the cap — splitting unattended is pre-authorized.
- **PR-S8 Docs + full-scale gate.** README: scale table, book
  provenance summary (sources, categories, counts, ISBN share),
  account patterns, profile selection, bootstrap-admin procedure,
  "seeded vs lazy" notes (notifications/announcements/fines).
  `check.py` FULL section finalized per Decision 11; CI runs the
  full-seed smoke once (timeout = measured worst case ×2). Final
  screenshot set (`screenshots/upgrade/scale-*`: dashboard, catalog,
  members, circulation, staff, scoped insights). Campaign log
  completed in `internal/SCALE-SEED-CAMPAIGN-PROMPT.md`.

## Execution order & parallelism

- Strictly sequential S1→S8 (S7a→S7b if split); each PR merges to
  `main` before the next branches; stack nothing. Parallelism exists
  only inside a wave (read-only audits) and never between dependent
  PRs.
- After each merge: `git fetch`, branch the next PR from fresh
  `origin/main` in a new worktree, re-run `check.py` on the base
  before touching anything (red base = diagnose first, never build
  on red).

## Final report (the only user-facing summary)

- PR table: number, title, merge commit, one-line verification.
- Actual vs target scale table (books by source + category count +
  real-ISBN share, copies, members, users by role, loans, holds,
  fines) with measured seed + worst-page timings.
- Book provenance summary: sources/queries used, counts per category,
  dedupe/exclusion/unmapped totals, any categories merged and why.
- Decision log: every default applied beyond this prompt's table,
  each revertible in a follow-up PR.
- Parked/blocked items, if any (incl. the no-network book-data case),
  with exact blocker text.
- Manual follow-ups for the user only (e.g. unset
  `LIBDESK_BOOTSTRAP_PASSWORD` on a real deployment after creating its
  first admin) — instructions only; you never touch prod.

---
End of prompt. If the book sources are unreachable, say so in the final
report with PR-S4a parked; never fill the shelves with invented books.

## Campaign log

Maintained by each sequential PR (PR-S1..PR-S8). Roadmap checkboxes,
PR links, merge commits (reported in the PR author's final answer when
the hash only exists after merge), decision-log entries, and measured
numbers live here.

### Roadmap

- [x] PR-S1 Generator core + scale profiles (no visible change)
- [x] PR-S2 Admin role + migration v4 + permission matrix
- [x] PR-S3 Staff page (admin)
- [x] PR-S4a Real book dataset
- [x] PR-S4b Wire the catalog
- [x] PR-S5 Members, students, staff at scale
- [x] PR-S6 Circulation history at scale
- [x] PR-S7 Scale-proof Insights & recommendations (split: S7a
      Insights landed; S7b member detail/recommendations landed)
- [x] PR-S8a (extra, authorized by the scale end state) Staff
      dashboard popular-books speed at FULL scale
- [x] PR-S8 Docs + full-scale gate

### PR-S1

- Branch: `scale-s1-generator-core`, based on clean `origin/main`
  (`d2dff3c`, Merge PR #37).
- Base verification (untouched tree): `python check.py` ->
  224/224 passed, 0 failed.
- PR: [#38 Add seed generator core and scale profiles](https://github.com/not-wowmagic/libdesk/pull/38)
  (sol-loop: 3 rounds, session-default model, APPROVE; round-1 blocker
  surname-key mismatch and all shoulds/nits fixed with regression
  assertions). Merge commit: reported in the final answer to the lead,
  per S1 brief -- no post-merge push to main outside a PR.
- Decision D-S1-0 (campaign file): prompt text retrieved verbatim via
  session messages (`ses_d9ac6a84effeTaRvSAqQxZFDUy`, first user
  message); the trailing execution instruction ("Execute PR-S1
  first...") is excluded per the S1 brief, ending the prompt at
  "...invented books."
- Decision D-S1-1 (FULL profile in S1): `seed_database(scale=FULL)`
  seeds the canonical core identical to SMALL and warns, because
  FULL books/members/users/loans wiring lands in PR-S4b/PR-S5/PR-S6.
  Target constants are the contract those PRs fill; the CLI default
  resolution returns FULL (Decision 2) while SMALL is used explicitly
  by check.py, the Vercel entrypoint, and app/wsgi auto-seed.
  Options considered: raising on FULL (breaks the unchanged
  `python seed.py` demo flow in S1) -- rejected; silent SMALL
  fallback -- rejected (must warn).
- Decision D-S1-2 (empty profile env): `LIBDESK_SEED_PROFILE=""`
  is treated as unset (falls back to the caller's default).
- Decision D-S1-3 (validator sources): `source` must be
  `open_library`, `project_gutenberg`, or `canonical`;
  `GUT-<id>` ids pair with Gutenberg, Open Library work keys
  (`OL<n>W`, optional `/works/` prefix) with Open Library, and
  canonical records may carry any non-empty `source_id` (the real
  canonical provenance is decided in PR-S4a).
- Decision D-S1-4 (hash-once): the cache lives in `seed_data.py`
  (`dev_password_hash`) and is used only by the dev-defaults loop in
  `support.py`; bootstrap and UI-created accounts keep fresh
  full-cost hashes. Dev-seeded cohorts only -- never real accounts.
- Decision D-S1-5 (FULL loan total): the prompt's end-state line
  "loans 40,040 (40 canonical + 16,000 generated)" is internally
  inconsistent; 40 + 16,000 = 16,040. FULL constants use
  4,000 generated active + 12,000 generated returned + 40 canonical
  = 16,040 total. Correct the prompt figure in PR-S8's final report.
- Measured numbers (Python 3.12.10, this worktree): base
  `check.py` 224/224; after PR-S1 `check.py` 229/229 (5 new records:
  SMALL exactness, determinism modulo salts, validator fixtures,
  profile selection + non-dev zero users, pools/generators/FULL
  constants). SMALL seed time ~1.5s. Before/after DB dumps (base vs
  PR-S1, all 12 tables) identical row-for-row excluding
  `users.password_hash` salts. Live probe (throwaway LIBDESK_DBs,
  ports 5191/5192): catalog + members load on both, browser console
  0 errors on both; screenshots
  `screenshots/upgrade/scale-s1-before-catalog.png` and
  `scale-s1-after-catalog.png` (40/40 titles, identical -- the
  no-visible-change proof). Pools: 134 given / 223 family names,
  102 categories. Behavior-logic lines: see PR body count.

### PR-S2

- Branch: `scale-s2-admin-role`, based on clean `origin/main`
  (`93746ab`, Merge PR #38).
- Base verification (untouched tree): `python check.py` ->
  229/229 passed, 0 failed.
- PR: [#39 Add admin role with migration v4 and permission
  matrix](https://github.com/not-wowmagic/libdesk/pull/39)
  (sol-loop: 2 rounds, session-default model, APPROVE; round-1
  nits S2-1..S2-4 fixed, round-2 nit S2-5 test-probe fix).
  Merge commit: reported in the final answer to the lead, per the
  standing no-direct-push-to-main rule.
- Decision D-S2-1 (bootstrap rename): `bootstrap_first_librarian`
  renamed cleanly to `bootstrap_first_admin` (only caller was
  support.py itself; check.py updated). No alias kept.
- Decision D-S2-2 (bootstrap defaults unchanged): env username
  default stays `librarian`, display-name default stays
  `Librarian` -- Decision 7 pins only the username default as
  "still librarian"; minimal-change reading. The sidebar/role
  label renders "Admin" from the role regardless.
- Decision D-S2-3 (`librarian_required` kept): the decorator name
  stays on every desk route; its implementation is the new
  `staff_required` widened to librarian|admin. `admin_required`
  ships now (no route uses it until PR-S3) and is unit-probed.
- Decision D-S2-4 (template flag): render-context `is_librarian`
  renamed to `is_staff` (catalog/book_detail/settings), and
  base/receipt/member_detail role checks made admin-aware, so no
  template tests the old two-role equality.
- Decision D-S2-5 (matrix construction): inventory from the app
  `url_map` minus `static` and the check-only `_check_boom`
  (49 rules / 51 method jobs); POST jobs send benign empty forms
  with CSRF on a throwaway seeded DB, destructive-id endpoints
  sampled at 999999, logout re-logs-in per role; one fine is
  seeded so receipt parity is non-vacuous.
- Decision D-S2-6 (helper defaults): `is_staff`/`is_admin` take a
  user row/object or default to the current request user via a
  sentinel; explicit `None` means no user (False).
- Measured numbers (Python 3.12.10, this worktree): base
  `check.py` 229/229; after PR-S2 `check.py` 231/231 (migration
  round-trip + route matrix added; bootstrap record updated in
  place). With behavior files stashed and tests kept: 227/231,
  failing exactly bootstrap, portal-message, migration, matrix
  -- so each new record fails without this change. Migration:
  all 12 tables byte-identical (hashes included), roles
  unchanged, admin insert admitted, bogus role rejected; failed
  step (missing `password_hash`) rolls back to v3 with no
  `users_new` leak; hand-fix recovers to v4. Matrix: admin ==
  librarian on all 51 method jobs, no 500 for any role, 11
  staff-only GETs asserted exactly, anon always to /login.
  Live probes 19/19 (dev server + bootstrap-admin server on
  throwaway LIBDESK_DBs; browser console 0 errors). Screenshots:
  `screenshots/upgrade/scale-s2-before-librarian-settings.png`
  and `scale-s2-after-admin-settings.png`. Behavior lines: 226
  changed (155 insertions) across runtime files.

### PR-S3

- Branch: `scale-s3-staff-page`, based on clean `origin/main`
  (`ad5df18`, Merge PR #39).
- Base verification (untouched tree): `python check.py` ->
  231/231 passed, 0 failed.
- PR: [#40 Add admin-only staff account management
  page](https://github.com/not-wowmagic/libdesk/pull/40)
  (sol-loop: 2 rounds, session-default model, APPROVE; round-1
  nits S3-1..S3-3 fixed, round-2 doc-count recount). Merge
  commit: reported in the final answer to the lead, per the
  standing no-direct-push-to-main rule.
- Decision D-S3-1 (display name): create takes an optional display
  name, trimmed, capped at `MAX_MEMBER_NAME_LENGTH`, defaulting to
  the username when blank (portal creation has no such field; staff
  rows need a non-NULL display name).
- Decision D-S3-2 (refusal UX): create refusals flash + redirect to
  `/staff` preserving non-password old input and the culprit field
  (the settings `_refuse` pattern); reset/remove refusals flash +
  redirect. A nonexistent staff id is refused by flash, not 404, so
  the route-matrix POST jobs stay 302 with no DB change.
- Decision D-S3-3 (remove guard order): inside one `BEGIN IMMEDIATE`
  the checks run nonexistent -> student/member-linked -> last-admin
  count -> self. A sole admin removing itself therefore gets the
  last-admin refusal (the count guard provably fires); with 2+
  admins self-removal gets the self refusal. Both guards remain
  transactional either way.
- Decision D-S3-4 (reset mirrors portal): new password must differ
  from the current one, hash is computed before `BEGIN IMMEDIATE`,
  target guards are re-checked inside the transaction, and the
  audit row is written inside the same transaction so mutation +
  audit commit or roll back together (create/reset/remove alike).
- Decision D-S3-5 (own row in the UI): the staff list hides
  reset/remove forms on the actor's own row ("You" badge, pointer
  to Settings); the server guards stay authoritative and are tested
  by direct POSTs.
- Decision D-S3-6 (matrix divergence): admin == librarian parity in
  the route matrix now excludes the four admin-only staff endpoints,
  which get explicit assertions instead (admin 200/302-to-/staff,
  librarian+student 302-to-/, anon 302-to-/login). Rules 49 -> 53,
  method jobs 51 -> 55.
- Measured numbers (Python 3.12.10, this worktree): base
  `check.py` 231/231; after PR-S3 `check.py` 236/236 in 302s on the
  frozen tree (matrix updated in place + 5 new PR-S3 records). With behavior files stashed
  (`app.py`, `templates/base.html`, `templates/staff.html`) and
  tests kept: 230/236, failing exactly the matrix record
  (`admin_only_staff=False`) and the 5 PR-S3 records -- so each new
  record fails without this change. Guards record: self-remove,
  self-reset, student reset/remove, nonexistent reset/remove,
  duplicate-case username, whitespace username, over-cap username,
  invalid role (student + free-text), over-cap display name, short
  password, confirm mismatch, short/mismatched/same-password reset
  refusals, sole-admin last-admin refusal (admin count stays 1),
  Settings own-password change for an admin, blank display name
  defaulting to the username, and successful removal of a second
  admin -- all True. Audit: `staff.created` x2 in the create record
  (same throwaway password, different fresh hashes -- never the dev
  hash-once cache), `staff.password_reset`, `staff.deleted`; actor
  id/username/role snapshots asserted, details exactly
  `{username, role}`, chosen passwords absent from details and from
  the whole audit row. Live probes on throwaway LIBDESK_DBs (dev
  server port 5193; non-dev bootstrap server port 5194 with
  throwaway env secret/password): bootstrap DB started with only
  the env admin; admin created librarian `probelib` through the
  real create form (CSRF included), `probelib` signed in, librarian
  and student `/staff` refused with the administrators toast, new
  librarian `/staff` refused; browser console 0 errors on login,
  settings, staff, and refusal pages. Screenshots:
  `screenshots/upgrade/scale-s3-before-librarian-settings.png`,
  `scale-s3-after-admin-staff.png`,
  `scale-s3-librarian-refused.png`,
  `scale-s3-student-refused.png`. Logic lines: 176 non-blank
  insertions across `app.py` + `templates/base.html` (202 including
  blanks/comments; `app.py` alone is 199); `templates/staff.html`
  is 112 lines of presentation markup following
  `member_detail.html` -- logic count under the ~250 gate by either
  reading that excludes markup.

### PR-S4a

- Branch: `scale-s4a-book-dataset`, based on clean `origin/main`
  (`0bd5004`, Merge PR #40).
- Base verification (untouched tree): `python check.py` ->
  236/236 passed, 0 failed.
- PR: [#41 Seed a library-scale catalog of 10,000 real books
  from Open Library and Gutenberg](https://github.com/not-wowmagic/libdesk/pull/41)
  (sol-loop: 3 rounds, session-default model, APPROVE; round-1
  shoulds + nits fixed with dataset regeneration, round-2
  APPROVE with martial-arts/nits fixed, round-3 APPROVE).
  Merge commit: reported in the final answer to the lead, per the
  standing no-direct-push-to-main rule.
- Sources actually used (probed live before writing the fetcher):
  Open Library `search.json` (`?subject=`/`?q=`, fields incl.
  `isbn,subject,language,ddc,edition_count,ratings_*`; deep offsets
  to 10000+ verified) and `subjects/<term>.json` (limit/offset);
  Project Gutenberg bulk catalog at its successor URL
  `https://gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz`
  (79,769 rows). Dead paths (also in the manifest): legacy
  `.../cache/resources/feeds/pg_catalog.csv[.rdf.bz2]` and
  `.../metadata/catalog/pg_catalog.csv` all HTTP 404; Gutendex
  `?topic=`/`?ids=` respond but at 40-105s per request, so downloads
  were enriched only from bounded popular pages (16 pages en+es,
  cached; first run 13/16 ok, re-run 16/16, 508 download counts
  matched). The current CSV successor carries NO download-count
  field (columns verified: Text#,Type,Issued,Title,Language,
  Authors,Subjects,LoCC,Bookshelves).
- Dataset: 10,000 records (canonical 40 first, then 9,611
  `open_library` + 349 `project_gutenberg`), all 102 taxonomy
  categories survive, min category 30 (General Knowledge &
  Miscellany), max share 1.13% (Computer Science, 113). Real
  ISBN-13: 9,565/10,000 (95.7%). Anonymous: 8 (0.08%, only where
  the source says so). Mapped pool 82,982; unmapped excluded
  1,048; dedupe dropped 2,473 (work-key) + 27 canonical
  duplicates; exclusions: OL language 816, OL records with no
  language evidence 5,930 (subjects-endpoint-only candidates,
  D-S4a-6), missing author 295, PG non-text 1,251, PG language
  15,408, PG periodical-only 3,586.
- Merge (0): deeper booster paging (offsets vary per round,
  D-S4a-6) lifted every category to >=25 mapped books (thinnest
  pools: General Knowledge & Miscellany 30, Careers & Work 36,
  Translation Studies 42). No merges needed; no category padded.
- Canonical ISBNs: 38/40 verified real ISBN-13s from Open Library
  title+author search with the work key as `source_id`
  (source=`canonical`); 2 unverified with `isbn13: null` +
  `CANON-16`/`CANON-17` (Bawden, Laudon -- zero OL hits even on
  broad q= search; per-title outcomes in the manifest). Legacy
  sequential ISBNs are NOT carried into the dataset.
- Decision D-S4a-1 (canonical categories): seed.BOOKS legacy
  categories outside the taxonomy are remapped once (Set Theory/
  Proofs -> Mathematics; Databases/Algorithms/Networks/OS/Data
  Science -> Computer Science; Information Systems -> Information
  Science; Software Engineering/Python -> Programming & Software
  Development; Statistics -> Statistics & Probability; Study
  Skills -> Study Skills & Learning; Writing -> Writing &
  Communication). Titles/authors unchanged; ids stay 1-40 by order
  when S4b wires the file. Table in the fetcher.
- Decision D-S4a-2 (canonical provenance): `source=canonical`
  with the verified OL work key as `source_id` (S1 validator
  allows either; the work key keeps every canonical record
  re-derivable). `CANON-<nn>` only where no OL work matched.
- Decision D-S4a-3 (Gutenberg ranking): CSV has no downloads, so
  ranking is download_count where Gutendex popular-page enrichment
  matched (508 of 63,110 kept texts -- the popular head), else
  authored/subject-rich/Text# fallback. ISBN-bearing OL rank
  precedes PG in selection (ISBN-share gate), which is why the
  final PG share is 349 records despite a 63k PG candidate pool;
  PG concentrates where OL is thin (see the manifest's
  per-category source counts).
- Decision D-S4a-4 (validator canonical handling): no seed_data
  change. The S1 validator rejects records duplicating a canonical
  book, so check.py validates the whole file with `canonical=()`
  and asserts canonical-first-40 identity plus tail exclusion
  separately. Corrupted-copy sub-assertions (duplicated last
  record, truncated to 1000) must produce validator errors.
- Decision D-S4a-5 (cache): raw responses cache under
  `.fetch-cache/` (added to .gitignore); nothing raw is committed.
- Decision D-S4a-6 (sol-loop round 1 fixes): PG fallback ranking
  sign/order corrected (subject-rich first, numeric Text#
  tie-break); PG author cleaning strips lifedate/parenthetical
  tokens per comma-part (open-ended years, BCE ranges, `ca.`);
  OL candidates with no language evidence (subjects-endpoint-only)
  are excluded in finalize; the fetcher now runs the S1 validator
  over the assembled dataset BEFORE writing either output and
  withholds both on failure (merge loop gained a cycle guard);
  booster rounds page deeper (offsets vary per round) instead of
  repeating cached URLs; per-category Gutenberg yields are counted
  and recorded (`pg_query_yields`); the bare `art` subject needle
  matches whole tokens only. Dataset regenerated from cache after
  the fixes; numbers above are post-fix.
- Measured numbers (Python 3.12.10, this worktree): base
  `check.py` 236/236; after PR-S4a `check.py` 237/237. Fetch:
  first run wall 3034.5s (516 HTTP requests, 9 retries, Gutendex
  13/16 pages); canonical-matcher re-run from cache wall 398.6s
  (558 cache hits, 6 requests); post-sol-loop regeneration wall
  335.2s (72 requests, 546 cache hits) -- manifest records the
  final run that produced the committed file. Independent audit
  recount agrees with the validator (0 errors; 10,000 lines, 102
  categories, ISBN 95.65%, sources canonical 40 / OL 9,611 /
  PG 349, anonymous 8). Live probe (throwaway LIBDESK_DBs, ports
  5195/5196, base tree vs this tree): catalog loads identical on
  both (40/40 titles), browser console 0 errors; screenshots
  `screenshots/upgrade/scale-s4a-before-catalog.png` and
  `scale-s4a-after-catalog.png` (identical -- data-only PR, zero
  behavior change). Lines: dataset exempt; fetcher script 1,327
  lines total (~440 lines of per-category query + mapping data
  tables; ~790 lines of fetch/filter/map/select logic including
  comments) + check.py +99 -- mapping logic over the ~250 gate,
  reported honestly per the S4a brief; no app/seed behavior lines
  changed (app.py, seed.py, seed_data.py untouched).

### PR-S4b

- Branch: `scale-s4b-wire-catalog`, based on clean `origin/main`
  (`88b29f7`, Merge PR #41).
- Base verification (untouched tree): `python check.py` ->
  237/237 passed, 0 failed, 302.7s.
- PR: [#42 Wire the 10,000-book catalog into the full
  seed](https://github.com/not-wowmagic/libdesk/pull/42)
  (sol-loop: 2 rounds, session-default model, APPROVE; round-1
  blocker S4b-1 -- lifecycle rebuild dropping v5 copies indexes
  on legacy DBs -- fixed with recreation + ensure-time re-assert
  and a legacy regression leg; S2/S3 nits fixed, S4 nit declined
  as logged follow-up D-S4b-6). Merge commit: reported in the
  final answer to the lead, per the standing no-direct-push-to-main
  rule.
- Catalog wired: FULL `seed_database` loads `seed_books.jsonl` via
  the S1 loader in file order -- canonical 40 first (ids 1-40,
  titles/authors unchanged, isbn column = verified isbn13 for 38,
  `CANON-16`/`CANON-17` for Bawden/Laudon exactly as stored), then
  9,960 records in file order (isbn13, or the record's source
  identifier where the source has none; no new book columns). DB
  books 10,000 == JSONL lines (read independently in check.py);
  102 categories. SMALL path is byte-exact as today (legacy
  sequential ISBNs, 40 books) by design -- the S1 SMALL
  determinism/count records stay green untouched.
- Copies (exact): canonical 90 first (ids 1-90, statuses unchanged:
  available 62 / on_loan 28, stamps NULL as today), then generated
  copies appended: 22,952 generated + 90 = 23,042 total copies,
  ratio 2.3042 copies/book. Generated statuses exactly: available
  21,176 (92.26%), damaged 655 (2.85%), lost 461 (2.01%),
  withdrawn 660 (2.88%); no on_loan/held on generated copies yet
  (PR-S6 flips them). Lifecycle copies carry
  `status_changed_on` = seed date and `status_changed_by` from the
  25-name FULL staff set (`librarian`, `librarian02`..`librarian25`
  -- stamp strings only; user rows land in PR-S5); available copies
  NULL/NULL, mirroring canonical copies and the app's lifecycle
  marking (`UPDATE copies SET status, status_changed_on,
  status_changed_by = date('now'), current username` in app.py).
- Decision D-S4b-1 (assignment mechanism): copy counts/statuses/
  staff stamps are spec buckets -- SHA-256 of
  `libdesk-s4b-<spec>:<SEED_RNG_SEED>:<id>` mod 100 (counts, over
  COPY_COUNT_WEIGHTS 30/30/25/10/5), mod 1000 (statuses, over
  COPY_LIFECYCLE_SHARES 3/2/3%), mod 25 (staff). Chosen over an RNG
  stream or ordinal buckets because each row's assignment is
  order-independent and check.py re-derives the exact totals from
  the distribution tables alone (never calling the seed helpers).
  Changing a spec string changes the pinned totals -- intended.
- Decision D-S4b-2 (canonical stamps): canonical copies keep NULL
  lifecycle stamps exactly as today (the canonical seed has no
  damaged/lost/withdrawn copies to stamp); the app's lifecycle
  stamp semantics are mirrored only on generated lifecycle copies.
- Decision D-S4b-3 (indexes, migration v5): appended step 5 adds
  `idx_books_category` ON books(category), `idx_books_author` ON
  books(author), `idx_copies_status` ON copies(status),
  `idx_copies_book_id_status` ON copies(book_id, status) -- in the
  migration and in seed.py's fresh SCHEMA_SQL, IF NOT EXISTS in the
  migration. Applied steps untouched; remaining Decision 10 indexes
  (loans/holds/fines/users) are NOT here. The hand-built v3 fixture
  in the migration test never had step 2's `idx_copies_book_id`, so
  its migrated set is the fresh set minus that one index (stated in
  the test); fresh SMALL and FULL seeds both expose exactly
  {idx_books_category, idx_books_author, idx_copies_status,
  idx_copies_book_id_status, idx_copies_book_id,
  sqlite_autoindex_books_1, sqlite_autoindex_copies_1} for
  books/copies, matching the migration result for the new four.
- Decision D-S4b-4 (FULL warning): the D-S1-1 warning now states
  precisely what is wired ("seed_books.jsonl catalog (10000 books)
  and generated copies are wired (PR-S4b)") and what is not
  ("members, users, generated loans/holds/fines remain
  canonical-only until PR-S5/PR-S6"), still unconditional on
  stderr; SMALL stays silent.
- Decision D-S4b-5 (LIBDESK_DB CLI record): the pre-existing
  "seed.py honors LIBDESK_DB" subprocess record expected SMALL
  counts only because PR-S1 FULL was canonical-core-only. The CLI
  default is FULL (Decision 2), so the record now removes any
  inherited `LIBDESK_SEED_PROFILE`, expects books == JSONL lines,
  and asserts the copies ratio band; the exact copies total is
  pinned by the PR-S4b record.
- Decision D-S4b-6 (source-id ISBNs vs book edit, sol-loop S4b-4
  nit, declined here): 435 FULL books store a source identifier
  (`GUT-`.../OL work key/`CANON-16`/`CANON-17`) in `isbn` per
  Decision 3, and app.py's `isbn_shape_ok` rejects that shape, so
  those books cannot be saved through `/catalog/<id>/edit` (or
  round-tripped through CSV import) without changing the ISBN.
  Storage is mandated by this PR's brief and app.py is out of
  scope here; accepting an existing source-id shape on edit is a
  follow-up (noted for PR-S8 docs / a later fix PR), not expanded
  into S4b.
- Decision D-S4b-7 (lifecycle rebuild vs v5 indexes, sol-loop
  S4b-1 blocker, fixed): `_ensure_copy_lifecycle_statuses` rebuilds
  `copies` after migrations run, which dropped the just-created
  v5 copies indexes on legacy DBs (verified empirically; a second
  ensure did not heal). The rebuild now recreates both copies
  indexes, and `ensure_support_schema` re-asserts all four v5
  indexes after the rebuild so already-stamped v5 DBs converge;
  the migration record gained a legacy narrow-CHECK leg.
- Measured numbers (Python 3.12.10, machine "Gab", this worktree):
  base `check.py` 237/237 in 302.7s; after PR-S4b `check.py`
  243/243 in 313.1s (6 new PR-S4b records; S1 profile-selection,
  S2 migration, and LIBDESK_DB records updated in place). With
  behavior files stashed (`seed.py`, `seed_data.py`, `support.py`)
  and tests kept: 234/243, failing exactly the LIBDESK_DB record,
  the updated S1-profile/S2-migration records, and the 6 PR-S4b
  records -- so each new/updated record fails without this change.
  FULL seed build: 2.26s inside check.py (2.16s standalone smoke;
  budget 120s, target 60s). Catalog probes (check.py test client,
  each <2s): title fragment `Computer Design` 0.02s (1 hit = SQL),
  author fragment `Morris Mano` 0.02s (2 = SQL), category Computer
  Science 0.01s (113 = SQL/file), deep page 667 0.05s (10 rows);
  category pagination sizes [15x7, 8] over 8 pages == SQL id order,
  no dup/missing. Curl against the live FULL server (port 5197):
  /catalog 0.040s, author search 0.018s, title search 0.024s,
  category 0.013s, page 667 0.055s, /catalog/10000 0.009s, all 200.
  EXPLAIN QUERY PLAN: category_eq/author_eq USE COVERING INDEX
  idx_books_category/idx_books_author, copies_status USES
  idx_copies_status, copies book+status USES
  idx_copies_book_id_status, catalog category join SEARCHES via
  idx_books_category; title contains-LIKE is `SCAN books` (a
  leading-% LIKE cannot use a btree index -- recorded honestly,
  not claimed). Live probes (throwaway LIBDESK_DBs, ports
  5197 FULL / 5198 SMALL, seeded via the documented CLI profiles):
  FULL catalog 10000 of 10000 titles, deep page 667 (10 books),
  category 113, author 2, title 1, book 10000 detail (4 available
  copies A23039-A23042); SMALL catalog 40 of 40 titles; browser
  console 0 errors on both. Screenshots:
  `screenshots/upgrade/scale-s4b-before-catalog.png` (SMALL, 40
  titles), `scale-s4b-after-catalog.png` (FULL, 10000 titles),
  `scale-s4b-after-book-detail.png` (book 10000, last record).
  Logic lines: 161 non-blank insertions (129 excluding comment-only
  lines) across seed.py + seed_data.py + support.py -- under the
  ~250 gate; check.py/screenshots/log exempt. (Counts after the
  sol-loop round-1 fixes.)

### PR-S5

- Branch: `scale-s5-members-users`, based on clean `origin/main`
  (`642f6ab`, Merge PR #42).
- Base verification (untouched tree): `python check.py` ->
  243/243 passed, 0 failed, 313.5s.
- PR: [#43 Seed 1,500 members and full staff cohorts in the full
  profile](https://github.com/not-wowmagic/libdesk/pull/43)
  (sol-loop: 3 rounds, session-default model, APPROVE; round-1
  should S5-S1 -- demo-box admin row gated on the flagship account
  existing -- and nit S5-S2 -- bootstrap suppressed on the FULL dev
  seed path -- both fixed with regression records, round-2
  APPROVE; round-3 APPROVE on the D-S5-9 drive-by lint fix. CI on
  the PR: check (3.11) and check (3.12) both pass). Merge commit:
  reported in the final answer to the lead,
  per the standing no-direct-push-to-main rule.
- Members wired: FULL ids 1-25 canonical UNCHANGED (member 1 Alicia
  Ramos; full rows byte-identical to a fresh SMALL seed, asserted in
  check.py), generated ids 26-1500 appended (1,475). Names via the S1
  `generate_member_names` pools sampled without replacement, disjoint
  from the canonical roster, all 1,500 rendered names unique
  (asserted in seed + SQL). Courses = the 12 expected (existing 4 +
  Decision 4's 8), year_level 1-4; generated ids contiguous 26..1500.
- Users wired (dev-mode seeding ONLY, exactly like the demo users):
  1,528 rows = 1,500 student (canonical `student`/member 1 plus
  `student0002`..`student1500` by member id, display = member name,
  member_id 1:1 -- join-both-ways SQL: zero members without exactly
  one student login, zero student orphans) + 25 librarian (canonical
  `librarian`/Elena Vargas plus `librarian02`..`librarian25`, generated
  display names, member_id NULL) + 3 admin (`admin`/Adrian Soriano
  plus `admin02`, `admin03`, member_id NULL); all 28 staff
  member_id IS NULL; usernames unique COLLATE NOCASE; roles exactly
  {student, librarian, admin}. Cohort passwords student123 /
  library123 / admin12345, hash-once via `dev_password_hash`
  (seed.py; one PBKDF2 per cohort, shared hash string per cohort --
  SQL DISTINCT counts 1/1/1, pairwise distinct, each verifies its
  password and rejects a wrong one; canonical student/librarian
  still verify). SMALL dev seed stays exactly 2 users.
- Decision D-S5-1 (RNG order): canonical members consume the seeded
  RNG first exactly as before (choice over COURSES + randint per
  member), so SMALL and FULL canonical rows are unchanged; generated
  names are then sampled on the same RNG stream and each generated
  member takes choice(FULL_COURSES) + randint(1,4) interleaved.
  With the fixed seed all 12 courses occur among generated members.
- Decision D-S5-2 (staff names + flagship admin): 26 staff display
  names are sampled after the generated members, excluding canonical
  members, generated members, Elena Vargas, and Adrian Soriano (24
  librarians + admin02/03 in sample order). The flagship `admin` row
  is created by seed.py's FULL dev path (support defaults carry no
  admin, so SMALL is untouched); canonical `librarian`/`student`
  rows still come from the support defaults in ensure. Test builds
  pop LIBDESK_BOOTSTRAP_* so a stray bootstrap env cannot add a
  non-cohort admin via ensure and skew cohort counts; bootstrap
  behavior itself is unchanged (non-dev boot with
  LIBDESK_BOOTSTRAP_PASSWORD still creates the single env admin via
  the bootstrap path, never via seed).
- Decision D-S5-3 (active-loan invariant): the seed asserted every
  member has an active loan; generated FULL members have none until
  generated loans land in PR-S6, so the assertion is now
  members_without_active == members - 25 (canonical all-active still
  enforced; SMALL unchanged at 0).
- Decision D-S5-4 (no members index): Decision 10 lists no members
  index, and none was added (no migration). EXPLAIN QUERY PLAN at
  1,500 rows: name/course contains-LIKE and course equality are both
  `SCAN members` -- recorded honestly in check.py; measured in-check
  timings are far under 2s (below), which is the acceptance bar.
- Decision D-S5-5 (warning): the FULL stderr warning now states
  catalog, generated copies, members (1500) and dev-mode users are
  wired (PR-S5), and generated loans/holds/fines remain
  canonical-only until PR-S6; updated in place in the S1-profile and
  S4b-timing records. SMALL stays silent. Non-dev FULL seeding still
  creates books/copies/members with ZERO user rows.
- Decision D-S5-7 (demo admin gate, sol-loop S5-S1): the login demo
  box's Administrator row renders only when a flagship `admin` user
  actually exists in the DB (fail-closed helper in app.py, checked
  only in dev mode). SMALL dev seeds no admin, so its box shows
  librarian/student only -- previously the row advertised a
  credential that could not log in on SMALL. FULL dev still shows it
  (asserted in check.py against both DBs).
- Decision D-S5-8 (bootstrap suppression, sol-loop S5-S2): the FULL
  dev seed path passes `skip_bootstrap=True` to
  `ensure_support_schema`, so a stray LIBDESK_BOOTSTRAP_* env cannot
  create a non-cohort admin (1,529 users) or crash the cohort insert
  with a UNIQUE failure when the bootstrap username collides
  (`admin`/`librarian02`). Every other path (non-dev seed, SMALL,
  app boot) keeps bootstrap behavior unchanged; check.py pins the
  colliding-username FULL dev seed at exactly 1,528 users / 3 admins.
- Decision D-S5-9 (drive-by CI lint fix): PR #43's CI failed in
  26s on a pre-existing ruff F841 (`placed` assigned but never
  read) in `scripts/fetch_seed_books.py` -- main has been red on
  that step since PR #41. Both assignments are removed (behavior-
  identical; the fetcher is build-time only and the variable was
  never read), so CI lint passes and the 3.11/3.12 check jobs
  actually run. Logged here rather than silently expanded scope.
- Decision D-S5-6 (determinism): the record compares two pristine
  FULL builds row-for-row over all 12 tables excluding
  users.password_hash (salts differ), then verifies sampled hashes
  (canonical student/librarian + one per cohort + flagship admin).
  The shared _full DB is not used for the comparison because the
  login probes legitimately append audit rows to it.
- Measured numbers (Python 3.12.10, machine "Gab", this worktree):
  base `check.py` 243/243 in 313.5s; after PR-S5 `check.py` 249/249
  in 372.2s on the frozen tree (6 new PR-S5 records; S1-profile and
  S4b-timing warning
  assertions updated in place). With behavior files stashed
  (`seed.py`, `templates/login.html`) and tests kept: 241/249,
  failing exactly the S1-profile and S4b-timing records and the 6
  PR-S5 records -- so each new/updated record fails without this
  change. FULL dev seed: 4.71s for the shared in-check build
  (4.66s/4.46s for the two determinism builds; 5.06s CLI smoke;
  budget 120s, target 60s). Members probes (check.py test client,
  each <2s): name fragment `Carter` 0.02s (5 = SQL), course
  `BS Statistics` 131 rows over 9 pages sizes [15x8, 11] == SQL id
  order with no dup/missing (last page 0.02s), unfiltered 0.14s
  (Total members 1500, Page 1 of 100), deep page 100 0.22s (15
  rows). Live probes (throwaway LIBDESK_DBs, ports 5199 FULL dev /
  5200 SMALL dev / 5201 FULL non-dev): FULL login page demo box
  shows Administrator `admin / admin12345` alongside librarian/
  student; browser logins as student1500 and admin02 land on `/`,
  wrong password shows "Invalid username or password." and stays
  on /login; members search `Carter` 0.104s and deep page 100
  0.279s (Playwright goto); browser console 0 errors on login and
  members pages (before and after). Non-dev FULL server: login page
  200 with NO demo accounts box and no demo credentials, student1500
  login has no account to match (fails in check.py against the
  seeded non-dev DB), /healthz 200, anon /catalog redirects to
  /login (existing anon behavior, recorded as-is). Screenshots:
  `screenshots/upgrade/scale-s5-before-login.png` (SMALL dev demo
  box, librarian+student only -- captured under the base template),
  `scale-s5-before-members.png` (25 total members),
  `scale-s5-after-login.png` (Administrator row added),
  `scale-s5-after-members.png` (1,500 total, `Carter` search,
  generated student portal badges + new courses). Logic lines: 154
  non-blank insertions (122 excluding comment-only lines) across
  seed.py + app.py + support.py + templates/login.html -- under
  the ~250 gate;
  check.py/screenshots/log exempt.

### PR-S6

- Branch: `scale-s6-circulation`, based on clean `origin/main`
  (`b13ef8a`, Merge PR #43).
- Base verification (untouched tree): `python check.py` ->
  249/249 passed, 0 failed.
- PR: [#44 Seed 16,000-loan circulation history with holds and
  fines](https://github.com/not-wowmagic/libdesk/pull/44).
  Sol-loop: 2 rounds, session-default
  model, APPROVE; round-1 nits -- S1 (historical hold copy_id
  realism) declined with evidence (no caller reads
  fulfilled/expired copy_id), S2 (report rows compared as
  returned) and S3 (battery fine-count computed in SQL) fixed,
  round-2 APPROVE with all ids resolved. Merge commit: reported
  in the final answer to the lead, per the standing
  no-direct-push-to-main rule.
- Circulation wired: generated loans 16,000 (12,000 returned over
  3 years + 4,000 active, due -40d..+21d) + canonical 40 = 16,040
  total (D-S1-5 arithmetic). Generator-computed overdue-active =
  2,547 generated (+12 canonical = 2,559), asserted from the
  generated rows in seed and recomputed in check. Holds exactly
  900: queued 270 / ready 90 / fulfilled 270 / expired 135 /
  cancelled 135. Fines 1,453 = the independently computed
  returned-overdue generated count; assessed 3,903,000c, paid
  1,952,450c, waived 844,948c, balance 1,105,602c (full 789 /
  partial 517 / unpaid 147). Copy flips: generated available
  21,176 -> on_loan 4,000 + held 90, leaving final totals
  available 17,148 / on_loan 4,028 / held 90 / damaged 655 /
  lost 461 / withdrawn 660 of 23,042 (available 74.4% of all
  copies -- the prompt's ~55% narrative does not hold for the
  S4b-derived pool; exact counts above are the contract).
  Notifications/announcements: still zero seeded rows; lazy
  generation proven for generated member 26 (0 seeded -> 4 rows:
  overdue x2, hold_expired, fine_assessed) on a fresh FULL build.
- Decision D-S6-1 (renewal arithmetic): each renewal extends
  due_on by the default_loan_days setting (14 on a fresh seed),
  mirroring app.py renew_loan, so due = borrowed + length +
  14 * renewal_count with length in {7,14,21}, renewals 0-2.
  seed_data.LOAN_RENEWAL_EXTENSION_DAYS carries the 14; check.py
  asserts it equals the settings row and every other seed mirror
  (grace/cap/limits/pickup window) equals the app constant.
- Decision D-S6-2 (fine late window): generated returned-overdue
  loans are returned 4-13 days after due (billable 1-10), so
  assessed == billable_days * rate_cents EXACTLY and also equals
  the app's capped formula min(billable,10)*rate. Rate is read
  from the seeded settings row (fine_per_day 5.00 -> 500c), never
  hardcoded. Seeded fines are FULL-seed demo history only (code
  comment in seed.py); SMALL and real DBs keep starts-empty.
- Decision D-S6-3 (disjoint copy pools): active-loan copies,
  ready-held copies and returned-history copies are disjoint
  subsets of the S4b available pool (in that generation order).
  Per-copy timelines therefore cannot overlap (asserted with a
  LAG window; a self-join measured 7.6s and was rewritten to
  0.03s), returned-loan copies end available, lifecycle copies
  stay loan-free. All generated loans/holds/fines involve
  generated members (26-1500) only.
- Decision D-S6-4 (copy stamps on flips): generated on_loan
  copies keep NULL stamps (status-only UPDATE, mirroring
  canonical active copies and the app borrow path). Held copies
  carry status_changed_on = ready_on + status_changed_by =
  generated staff username per Decision 8 -- note the app desk
  assign path (_assign_copy_to_first_queued) sets status only;
  the seed stamp is demo provenance for the snapshot.
- Decision D-S6-5 (hold date/copy shapes): queued = placed within
  60d, copy/ready/expires NULL (queued books are sampled without
  a shelf-availability condition); ready = ready_on within 3d,
  expires = ready_on+7 (app HOLD_PICKUP_DAYS); fulfilled/expired
  carry a historical generated copy_id with ordered
  placed<=ready, expires=ready+7 (expired expires < seed day);
  cancelled = queued-path shape. No member+book repeats across
  all 900; active holds respect <=3/member and never duplicate
  an actively loaned title (app place_hold rules).
- Decision D-S6-6 (migration v6): appended step 6 adds
  loans(returned_on,due_on), loans(member_id,returned_on),
  holds(book_id,status), holds(member_id,status),
  fines(member_id) as idx_fines_member_id, users(role). The step
  is table-existence-guarded (holds/fines/users are created by
  support defaults after migrations on fresh DBs) and
  ensure_support_schema re-asserts all six unguarded afterwards
  (S4b convergence pattern). idx_fines_member_id duplicates the
  older idx_fines_member coverage; both names stay (Decision 10
  set explicit/stable). The two loans indexes also join seed.py
  SCHEMA_SQL. _ensure_copy_lifecycle_statuses now preserves
  copies indexes GENERICALLY (captures live index DDL, replays
  after rename; explicit trio backstops) -- regression leg with
  a custom pre-existing index proves it.
- Decision D-S6-7 (top-5 report rewrite, drive-by): measured at
  FULL scale the correlated-subquery TOP_FIVE_SQL took 181.6s
  (SCAN loans per book) and check.py's reports record paid that
  twice. Rewritten as a pre-aggregated LEFT JOIN (identical
  columns/rows/order incl. zero-loan books via COALESCE): 0.02s,
  top-5 rows byte-identical. A direct LEFT JOIN rewrite measured
  24.4s (no copy_id index usable for returned loans) and was
  rejected. reports.py is otherwise untouched.
- Decision D-S6-8 (check build topology): counts/invariants/fines
  run on a PRISTINE S6 FULL build (seed day 2026-01-15), not the
  shared _full -- S4b/S5 page hits call expire_ready_holds under
  the real clock and expire the shared build's seed-day ready
  holds (observed: ready 90 -> 2). Clock-facing records (reports
  recomputation, circulation overdue timing/pagination, lazy
  notifications) run on a fresh real-today FULL build. The S5
  determinism record already iterates ALL tables dynamically
  (verified in its detail output: loans/holds/fines/
  fine_transactions included), so it covers the new tables with
  no change.
- Decision D-S6-9 (warning): kept, now precise -- catalog, copies,
  members, dev users (PR-S5) and generated loans/holds/fines
  (PR-S6) wired; Insights scoping remains for PR-S7. SMALL silent.
  S1/S4b warning assertions and the S2/S4b SCHEMA_VERSION==5
  assertions updated in place (now 6); the S4b generated-statuses
  record now expects the post-flip distribution (available
  17,086 generated).
- Measured numbers (Python 3.12.10, machine "Gab", this worktree):
  base `check.py` 249/249; after PR-S6 `check.py` 256/256 in
  523s on the frozen tree (7 new PR-S6 records; the pre-rewrite
  run measured ~13min dominated by 2x181.6s top-5 report
  executions, eliminated by D-S6-7). FULL seed:
  5.74s in-check pristine build (5.81/5.76s determinism builds,
  5.97s CLI live seed; budget 120s). Reports recomputed:
  overdue list 2,559 rows first loan 4 / last loan 3949,
  summary (2559, 51367 days), top-5 [(8387 Lean UX 9), (3666
  Pattern cutting and making up 9), (6340 Richard Long 9),
  (2279 The Old Curiosity Shop 9), (9920 United States History
  I 9)] -- all match independent SQL. Circulation overdue filter:
  2,559 total / 171 pages, page1 0.273s, last page (9 rows)
  0.262s, ids equal independent SQL on both pages; plan
  verbatim: SEARCH l USING INDEX idx_loans_returned_on_due_on
  (returned_on=? AND due_on<?) -- the app query shape already
  uses the v6 index, no app query change needed. Live probes
  (throwaway LIBDESK_DBs, ports 5206 SMALL / 5207 FULL): FULL
  overdue page goto 1.548s, member detail + reports load,
  browser console 0 errors on all pages. Screenshots:
  `screenshots/upgrade/scale-s6-before-circulation.png` (SMALL,
  canonical-only: 28 open / 12 overdue / Page 1 of 1),
  `scale-s6-after-circulation-overdue.png` (FULL: 4,028 open /
  2,559 overdue / Page 1 of 171). Logic lines: 531 non-blank
  insertions (459 excluding comment-only) across seed.py (407)
  + seed_data.py (11) + support.py (34) + reports.py (7) --
  OVER the ~250 gate, reported honestly: ~120 of seed.py's lines
  are the mandated set-based invariant battery SQL (prompt item
  7) and ~200 the Decision 8 generator; compressing further
  means one-line SQL strings. check.py/screenshots/log exempt.

### PR-S7a (Insights half of Decision 9)

- Branch: `scale-s7a-insights`, based on clean `origin/main`
  (`aa91a59`, Merge PR #44).
- Base verification (untouched detached worktree at `aa91a59`):
  `python check.py` -> 256/256 passed, 0 failed, 542s.
- PR: [#45 Scope Insights views to search-narrowed slices at
  library scale](https://github.com/not-wowmagic/libdesk/pull/45)
  (sol-loop: 3 rounds, session-default model, APPROVE; round-1
  nits S1-S7 -- drop stale temp tables at entry, try/finally in
  the checker, demand "top N of M", search-column allowlist,
  author match count, co-borrow arithmetic, EOF blank -- all
  fixed; round-2 nits S8-S10 -- empty-slice guard, refreshed line
  counts, guards for the new label strings -- all fixed;
  round-3 nits S11-S12 -- unambiguous author-match assertion,
  conditional demand clause -- both fixed, tests/format only).
  Merge commit: reported in the final answer to the lead, per the
  standing no-direct-push-to-main rule.
- Split (pre-authorized): S7a covers ALL five Insights views --
  borrowing grid, reader connections, author closure,
  demand-vs-supply, loan state space. **S7b remainder:** member
  detail "ready to borrow" + recommendations (SQL-filtered,
  policy exclusions in SQL, 15-row pagination). This PR does not
  reduce S7b's size.
- Audit before the change (FULL build, Python 3.12.10, machine
  "Gab"): one `/insights` route called every math function on
  whole tables through the live connection. Complexity at FULL
  (books 10,000 / members 1,500 / copies 23,042 / loans 16,040 /
  distinct authors 7,412):
  - borrowing grid `borrow_relation`: 1,500 x 10,000 = 15M matrix
    cells, each a dict membership test.
  - reader connections `co_borrow_relation`: a 1,500 x 1,500
    induced matrix whose cells each scan min(members, books) =
    1,500 title columns, ~3.4e9 shared-title probes (the same
    scan-width cap D-S7a-6 depends on).
  - author closure `author_transitive_closure`: 7,412^2 = 54.9M
    cells in two matrices (~900 MB) plus Warshall ~4.07e11
    inner steps.
  - demand vs supply `shortage_cases`: 3 queries per book over
    10,000 books -- measured 3.43s.
  - "Most borrowed" `popular_books(db, limit=5)` inside the same
    route: measured 28.93s (full-table aggregate).
  - loan state space `product_rule`: 23,042 x 3 = 69,126 states,
    measured 0.02s (linear).
  - data model checks: `copy_to_book` 0.04s,
    `member_to_active_loans` 0.01s.
  Bounded before-measurements (timeouts; never an unbounded
  closure on a box with 1.5 GB free): grid and connections were
  cut off at 120s each; the closure was not attempted and is
  recorded as ~900 MB of matrices plus ~4.07e11 Warshall steps,
  i.e. minutes to hours -- the timeout IS the before-measurement.
- Decision D-S7a-1 (scoping mechanism): the caller shadows
  `members`, `books`, `copies` and `loans` with TEMP tables on
  the request's connection; SQLite resolves an unqualified name
  in `temp` before `main`, so every unchanged math call sees only
  the slice. Chosen over adding optional parameters to
  libdesk_math (signature changes are out of bounds) and over
  fetching whole tables then slicing in Python (the fetch is the
  bottleneck). `libdesk_math.py` has an empty diff.
- Decision D-S7a-2 (default slice): first 100 members x first 100
  books by id, named once as `INSIGHTS_MEMBER_SLICE` /
  `INSIGHTS_BOOK_SLICE`; `?member_q=` (name) and `?book_q=`
  (title or author, catalog semantics) narrow them with the
  app's escaped-LIKE rule, and the slice is min(matches, cap).
- Decision D-S7a-3 (author cap): 120, inside Decision 9's
  250-node ceiling, chosen after timing the untouched Warshall
  core: 120 nodes measures 0.015s in the page, while 250 nodes
  is 15.6M inner steps for no extra demo value. Authors are
  chosen deterministically by name (COLLATE NOCASE, then the raw
  author), then the books of those authors -- this is why the
  closure is an author network rather than the grid's 100 books.
- Decision D-S7a-4 (per-view loan scope): the grid and
  connections use the sliced members' loans; demand-vs-supply,
  "Most borrowed" and the closure widen loans to every member's
  loans of the scoped titles, because demand and co-borrowing are
  per-title facts and restricting them to 100 readers would
  under-report. `member_to_active_loans` runs before the slice so
  that card stays whole-library.
- Decision D-S7a-5 (what stays whole-library): the two data-model
  mapping cards (linear, 0.05s at FULL) and the population
  totals. `popular_books` is scoped -- it was the 28.93s offender
  inside the route and is shared with the dashboard, so the fix
  is the caller's slice rather than a rewrite of a shared query.
- Decision D-S7a-6 (scan width, no silent truncation): the
  untouched `co_borrow_relation` scans one title column per
  member (`min(members, books)`), which at the default FULL slice
  is all 100 books but bites when a search narrows members below
  the book count. It is kept as-is (the SMALL expected values
  45/20 depend on it) and the card now says which titles it read
  ("reads the first X of those Y titles"); the checker recomputes
  the relation over exactly that width.
- Decision D-S7a-7 (labels): every view carries the exact
  pattern "Showing X of 1,500 members x Y of 10,000 books --
  narrow with search" with thousands separators and totals from
  `COUNT(*)`; with a search active each count gains "(N match
  ...)". State space adds "N of 23,042 copies in the library";
  the closure says "Showing 120 of 7,412 authors -- the cap is
  120 ..."; the mapping card says "Whole library, not the slice".
  Nothing is truncated without saying so.
- Measured numbers (Python 3.12.10, this worktree): base
  `check.py` 256/256 in 542s; after PR-S7a `check.py` 262/262
  (6 new records: per-view FULL timings, scope labels,
  member_q/book_q narrowing, default-slice brute force,
  narrowed-slice brute force, SMALL parity). The five FULL
  records fail without the change (no labels, whole-table slices;
  the unbounded route was probed with a 120s timeout instead of
  being allowed to hang the run).
- Per-view FULL timings after (check record, 100x100 default
  slice): page 0.295s HTTP 200; payload 0.217s -- grid 0.003s,
  connections 0.105s, state_space 0.003s, demand 0.005s,
  closure 0.017s; narrowed search (member_q=Ramos x
  book_q=Discrete) 8x30. Live server: default page 445ms,
  narrowed 134ms.
- Brute-force equality (independent SQL + plain Python in
  check.py, no libdesk_math call): default slice 100x100 --
  grid ones 29, connections 20 off-diagonal, demand 26 cases,
  state space 235 copies x 3 = 705, closure 120 nodes / 146
  direct / 172 closure / 13 new pairs -- all equal to the view,
  and the HTML carries the same numbers. Narrowed slices
  ('Marquez'/'Logic' 9x60, ''/'Logic' 100x60, 'Marquez'/'' 9x100)
  recomputed the same way, all equal.
- Search narrowing vs independent SQL: member_q='Ramos' -> 8 of
  1,500 (SQL count 8), book_q='Discrete' -> 30 of 10,000 (SQL
  count 30), combined 8x30 with both params reflected in the
  form; member_q='Cruz', book_q='History' -> 15 of 1,500
  (294 match "History", 100 shown) on the live server.
- SMALL regression: at 25 members / 40 books the slice covers
  everything, and grid matrix/pairs/ones, connections matrix and
  properties, shortage cases, closure matrix and new pairs, and
  the product count all equal `libdesk_math` called directly on
  the full SMALL inputs; no SMALL expectation moved; no temp
  table survives the request.
- Live probes (throwaway LIBDESK_DBs, ports 5311 SMALL base tree
  / 5312 FULL this tree): every covered view loads in the
  browser, narrowed URLs work, browser console 0 errors on all
  pages. Screenshots: `scale-s7a-before-insights.png` (SMALL,
  base tree: no scope labels, 28 pairs / 20 connections / 270
  states), `scale-s7a-after-insights-grid.png` (FULL: "Showing
  100 of 1,500 members x 100 of 10,000 books"),
  `scale-s7a-after-insights-connections.png`,
  `scale-s7a-after-insights-demand.png` ("Showing demand for 100
  of 10,000 books"),
  `scale-s7a-after-insights-state-space.png` ("235 of 23,042
  copies"), `scale-s7a-after-insights-closure.png` ("Showing 120
  of 7,412 authors"), `scale-s7a-after-insights-narrowed.png`
  (book_q=Discrete -> 30 of 10,000 books, 219 states). The
  unscoped FULL page is NOT screenshotted by design: its closure
  needs ~900 MB and hours, so the before shot is SMALL and the
  FULL timeout is recorded above.
- Logic lines: 203 non-blank non-comment insertions in `app.py`
  (250 added incl. comments/blank, 21 removed) + 81 inserted
  lines of presentation markup in `templates/insights.html`
  (84/1 with blanks); `seed.py` warning text 6/3. The gate is
  ~250 lines of behavior code, so `app.py` sits at 203 logic
  lines (250 is the raw added count, not a second budget) and
  the template is markup, like `staff.html` in PR-S3.

### PR-S7b (member detail + recommendations half of Decision 9)

- Branch: `scale-s7b-member-recs`, based on clean `origin/main`
  (`b8b254c`, Merge PR #45).
- Base verification (untouched worktree): `python check.py` ->
  262/262 passed, 0 failed, 516.3s (Python 3.12.10, machine "Gab").
- PR: [#46 Paginate member borrowing suggestions with SQL-side policy filters](https://github.com/not-wowmagic/libdesk/pull/46) (sol-loop:
  session-default model, NO override; verdict below). Merge commit:
  reported in the final answer to the lead, per the standing
  no-direct-push-to-main rule.
- Audit before the change (FULL build, 1,500 members x 10,000 books /
  23,042 copies / 16,040 loans): `_member_detail_page` called
  `libdesk_math.candidate_pairs(db)` on every request, which
  materialises member x title as real ordered pairs and runs three
  copy queries per title. Measured: 15,000,000 pairs built in 6.14s
  (13,471,382 survived the policy filter, 8,980 for M26), 0.539s to
  scan that list for one member, then the old
  `recommendations_for_member` fallback (`popular_books`, a
  whole-table GROUP BY over books/copies/loans with limit 12) took
  24.009s. Whole old page work ~30.7s of the ~32.8s the page actually
  served: the 5 new records against the stashed (old) behavior
  measured page1 32.770s and last page 32.294s -- silence was also
  literal, the page showed the first 4 of 8,980 candidates ("35 of
  1000 pairs" at SMALL) with no pager.
- Fix: one SQL predicate per list, policy exclusions in SQL, both
  paged 15 rows with the catalog `paginate()`/`page_nav()` pattern.
  `libdesk_math.py` has an empty diff; the page no longer calls
  `candidate_pairs` (the demo/test caller at check.py stays).
- Candidate predicates (read from the real pre-change code, not
  assumed):
  - ready-to-borrow: EXISTS a copy with `status = 'available'` AND
    NOT EXISTS an active loan of this member on the same title. Order
    `title COLLATE NOCASE, id` (catalog default). `product_count` stays
    arithmetic (`members x books` = 15,000,000) and is labelled
    "N of M pairs".
  - recommendations, co-borrower basis: peers = distinct members with
    an active loan on any title this member holds actively; candidates
    = those peers' active loans, book not in this member's read set
    (the old code's `read | active` union is exactly `read`, since
    active loans are loans), and at least one available copy. Rank
    `score DESC, title COLLATE NOCASE, id` where score = COUNT of peer
    active loans on the title -- the old query's ORDER BY plus an id
    tie-break so the order is total across pages.
  - recommendations, fallback basis (only when the co-borrower pool is
    empty): books this member never read with an available copy, ranked
    by all-time loan count DESC, then title, then id. This is the old
    `popular_books(db, limit=12)` candidate order minus the silent
    `limit=12`; the old top-4 is a prefix of it.
- Exclusion list, proven in SQL and on the rendered page for M26:
  3 actively held titles and 1,017 titles with no available copy are
  absent from both ready-to-borrow and recommendations. Member-level
  blocks (cap / overdue / fines) stay display-only in
  `member_borrow_state` exactly as before: the fine-blocked member 27
  page still says "Borrowing is blocked for this member right now"
  and still lists ready candidates (asserted).
- Decision D-S7b-1 (pager params): `?ready_page=` and `?rec_page=` on
  `/members/<id>`; one `page` param cannot drive two independent
  lists, and keeping the default URLs unchanged preserves every
  existing member link. `page_nav()` gained optional `page_param` /
  `path_args` arguments (existing three callers untouched).
- Decision D-S7b-2 (ready ordering): title NOCASE then id, i.e. the
  catalog's default sort. The old page showed the first 4 in book-id
  order; the candidate SET is unchanged (SMALL set equality below), so
  this is a display-order default, not a policy change.
- Decision D-S7b-3 (recommendation ranking): co-borrower support first
  (score as above), title, id; the library-wide fallback is
  all-time-loan popularity. Chosen because it is the existing rule in
  SQL form -- no new affinity model was invented. At FULL no member's
  co-borrower pool exceeds 15 rows (measured max 15, 721 of 1,475
  generated members non-empty), so the multi-page recommendation path
  is exercised by the fallback pool (8,972 rows, 599 pages); the SMALL
  record pages a co-borrower list too (targeted fixture).
- Decision D-S7b-4 (SMALL fixture): at SMALL every canonical
  co-borrowed title is fully out on loan, so no member has a
  co-borrower candidate. The check flips one on-loan copy of such a
  title to `available` on its own throwaway SMALL copy, then compares
  the old loop with the new pages for that member (book 11, M1: ready
  36, co-borrower 1 = M2/M4's other title). The flip is test-local
  data surgery, never seed logic.
- Decision D-S7b-5 (labels, no silent truncation): the ready badge
  prints the true total with thousands separators ("8,980 of
  15,000,000 pairs"), each list has a pager ("Page 1 of 599 · 8,980
  total"), and the fallback basis is stated in the card ("No
  shared-borrower matches yet -- popular across the library right
  now."). No candidate pool is capped; there is nothing to disclaim.
- Decision D-S7b-6 (seed warning): the FULL stderr warning's last
  clause now says member-detail suggestions are SQL-filtered and
  paged 15 at a time (PR-S7b), and the S1-profile record asserts the
  new sentence. Message text only -- no seed data, schema or
  generation change.
- Decision D-S7b-7 (indexes): no new index or migration. EXPLAIN
  QUERY PLAN at FULL shows the existing v5/v6 set doing the work:
  ready count/rows SEARCH `idx_copies_book_id_status (book_id=?
  AND status=?)` and `idx_loans_member_id_returned_on (member_id=?
  AND returned_on=?)` (+ `idx_copies_book_id` for the join); the
  co-borrower CTE uses the same loans index plus
  `idx_loans_one_active_per_copy` / `idx_copies_book_id`; the fallback
  count/rows use `idx_copies_book_id_status` with a materialized
  read set. Whole-catalog COUNT/ORDER scans are honest and cheap
  (measured below), not index claims.
- Measured numbers after (check record, shared real-today FULL build,
  page = 15; final tree, re-run 267/267 in 463.1s): M26 ready
  candidates 8,980 / 599 pages, page1 0.134s
  (15 rows), last page 0.138s (10 rows), pager (1,599,8980),
  page-through pages 1-3 = 45 SQL-ordered ids, no dup/missing.
  Recommendations M26 fallback 8,972 / 599 pages, page1 0.140s,
  last 0.159s, pager (1,599,8972), page-through exact (last-page
  fetch 0.147s); co-borrower M27
  2 candidates / 1 page, exact. Exclusions: 3 held + 1,017
  unavailable titles absent everywhere; fine-blocked M27 keeps its
  candidates. No-truncation: badge "8,980 of 15,000,000 pairs", both
  pagers exact, page 2 = rows 16-30 of the SQL order.
- SMALL set equality (old full-loop logic re-created in the check,
  not left as dead code; 25 members x 40 books): all 25 members
  compared -- ready totals 33-35 per member, every page-through set
  equal to the old loop's set; recommendations 33-35, all `popular`
  basis, sets equal and the first 4 rows in the old order; fixture M1
  peers 1 = old logic.
- Live probes (throwaway DBs, port 5320 SMALL base tree / 5321 FULL
  this tree, `LIBDESK_DEV=1`): before page /members/1 shows "35 of
  1000 pairs" with 4 cards and 4 recommendations; after /members/26
  (Noah Turner) page1 0.214s with 15 cards, "8,980 of 15,000,000
  pairs", pager "Page 1 of 599 · 8980 total" and 15 recommendations
  on the popular basis; ready last page 0.145s ("Page 599 of 599",
  10 cards), page 2 0.128s, rec page 1 0.128s, rec last 0.155s (2
  rows), M27 0.134s ("Page 1 of 1 · 2 total", co-borrower basis);
  browser console 0 errors on every page (before and after).
- Negative control: behavior files stashed, tests kept -> 261/267 with
  exactly the S1-profile warning record and the five PR-S7b records
  failing (old page served in 32.770s/32.294s); restored -> 267/267.
- Screenshots: `screenshots/upgrade/scale-s7b-before-member.png`
  (SMALL base tree: 4 of 35 cards, 4 recommendations),
  `scale-s7b-after-member-ready.png` (FULL: 15 cards, pager, 8,980 of
  15,000,000 pairs), `scale-s7b-after-member-ready-last.png`
  (page 599, 10 cards), `scale-s7b-after-member-recommendations.png`
  (fallback basis, 15 rows, 599 pages).
- Logic lines: 199 non-blank non-comment insertions in `app.py`
  (226 added incl. comments/blank, 98 removed) + 26 lines of
  presentation markup (`member_detail.html` 23, `pagination.html` 3)
  + 4/4 in `seed.py` (warning text). check.py/screenshots/log exempt.
- sol-loop (session-default model, NO override), round 1 on the
  frozen diff: APPROVE, six nits. Fixed S1 (stale "S7b outstanding"
  comment), S2 (false warm-up rationale; the member page is read-only,
  warm-up dropped), S3 (SMALL equality now walks all 25 members, not a
  five-member sample), S4 (recommendation record now follows whichever
  basis the timed member actually gets, pages the co-borrower member's
  last page too, and uses a dedicated fallback member for the
  multi-page pool). S5 (screenshots are gitignored like the earlier
  campaign images) fixed by `git add -f`. S6 declined as out of scope:
  `popular_books` still takes ~24s on the staff dashboard at FULL; it
  was measured in the S7a audit (D-S7a-5) and predates S7b, and
  changing a shared dashboard/Insights query here would add untested
  surface -- follow-up for PR-S8's full-scale gate. No behavior
  change from the fixes; check.py re-run: 267/267 in 463.1s.

### PR-S8a (extra: full-scale staff dashboard hotspot)

- Branch: `scale-s8a-dashboard-speed`, based on clean `origin/main`
  (`3e36cf8`, Merge PR #46).
- Base verification (untouched tree): `python check.py` ->
  267/267 passed, 0 failed, 459.3s (Python 3.12.10, machine "Gab").
- Why an extra PR (D-S8a-0): this closes the one full-scale slowness
  PR-S7b's report left open -- `popular_books` at ~24s on the staff
  dashboard. The roadmap's PR-S8 is docs + the full-scale gate, but
  the mission's end state says "the app stays fast ... at that scale"
  and the dashboard is the staff entry point, so this is a gate
  input, not documentation. Authorized by that end state and logged
  here; PR-S8 (docs + gate) follows unchanged.
- PR: [#47 Speed up the full-scale staff dashboard](https://github.com/not-wowmagic/libdesk/pull/47)
  (sol-loop: 1 round, session-default model, no override, APPROVE;
  nits S1/S3 declined with reasons, S2 applied as a test-only plan
  assertion -- see D-S8a-2). Merge commit: reported in the final
  answer to the lead, per the standing no-direct-push-to-main rule.
- Audit before (FULL build, 1,500 members x 10,000 books / 23,042
  copies / 16,040 loans): `popular_books(db, limit=5)` 24.4998s
  median (24.3457s min, 3 reps); limits 12 and 10,000 measured the
  same ~24.4s. Staff dashboard (`/` as librarian, in-process test
  client): 24.121s median; live curl against a FULL server: 24.168s
  median (min 24.023s), HTTP 200. EXPLAIN QUERY PLAN verbatim:
  `SCAN b | SEARCH c USING COVERING INDEX idx_copies_book_id
  (book_id=?) LEFT-JOIN | SCAN l LEFT-JOIN | CORRELATED SCALAR
  SUBQUERY 1 | SEARCH c USING COVERING INDEX idx_copies_book_id
  (book_id=?) | CORRELATED SCALAR SUBQUERY 2 | SEARCH c USING
  COVERING INDEX idx_copies_book_id_status (book_id=? AND status=?)
  | USE TEMP B-TREE FOR ORDER BY`. The inner `SCAN l LEFT-JOIN`
  rescans all 16,040 loans once per copy: returned loans have no
  copy_id index (the partial `idx_loans_one_active_per_copy` cannot
  serve them), the same shape and same ~24.4s as D-S6-7's rejected
  direct join.
- Decision D-S8a-1 (fix shape): `popular_books` now counts loans per
  book in one pass -- `LEFT JOIN (SELECT c.book_id, COUNT(*) FROM
  loans l JOIN copies c ON c.id = l.copy_id GROUP BY c.book_id)`,
  COALESCEd to 0 for zero-loan books -- exactly the D-S6-7
  TOP_FIVE_SQL shape. No new index, no migration, no signature
  change, no caller edit; `libdesk_math.py` untouched. Options
  considered: appending a `loans(copy_id)` index (would also help but
  adds a migration and write amplification where one scan suffices;
  D-S6-9 says shape first -- rejected) and caching (the helper is
  shared with live desk writes, so invalidation is real surface --
  rejected).
- After: helper 0.0247s median (min 0.0216s; limit 12 0.0218s; all
  10,000 rows 0.0707s), dashboard 0.068s median in-process and
  0.067s live curl; Insights (the other caller) 0.392s live HTTP
  200. Plan verbatim: `MATERIALIZE pop | SCAN l | SEARCH c USING
  INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY |
  SCAN b | BLOOM FILTER ON pop (book_id=?) | SEARCH pop USING
  AUTOMATIC COVERING INDEX (book_id=?) LEFT-JOIN | CORRELATED SCALAR
  SUBQUERY 1 | SEARCH c USING COVERING INDEX idx_copies_book_id
  (book_id=?) | CORRELATED SCALAR SUBQUERY 2 | SEARCH c USING
  COVERING INDEX idx_copies_book_id_status (book_id=? AND status=?)
  | USE TEMP B-TREE FOR ORDER BY`. This is a query-shape gain, not an
  index claim: loans are scanned once and joined to copies by rowid.
- Row equality: all 10,000 book rows compared with an independent
  Python recomputation from the raw tables (a counter over loan
  copy_ids mapped through copies, plus per-book owned/available
  counts, ASCII-only NOCASE sort) -- identical multiset, identical
  top-5 order (all 9 loans, title tie-break: Lean UX, Pattern cutting
  and making up, Richard Long, The Old Curiosity Shop, United States
  History I : 1607-1876), totals summing back to loans 16,040 /
  copies 23,042 / available 17,148. Top-5 sort keys are unique, so
  the displayed order is total. The shared contract is unchanged:
  dashboard and Insights keep the same signature/columns; the S7a
  FULL record stays green and live Insights stays 0.392s.
- Decision D-S8a-2 (records + negative control): three new records --
  dashboard+helper timing with a structural shape assertion (page and
  helper <2s; FULL seed re-assert <120s), row equality against the
  independent recomputation, and the EXPLAIN QUERY PLAN record (one
  loans pass, named copies indexes). Equality is preservation, not
  new behaviour, so that record is gated on the new
  `POPULAR_BOOKS_SQL` pre-aggregated shape; on the old code all three
  fail instead of one silently proving the old code equals itself.
  Negative control (`app.py` reverted, tests kept): 267/270 with
  exactly those three records failing -- old dashboard 24.326s
  median, helper 24.0796s, shape False, plan "POPULAR_BOOKS_SQL
  missing"; restored -> 270/270.
- sol-loop (1 round, session-default model, NO override): APPROVE.
  Nits: S1 (make the reference recomputation skip a loan whose copy
  row is missing) declined -- the FULL seed's FK guarantees the copy,
  and a corrupt reference should fail loudly rather than be hidden;
  S2 (pin the `SEARCH pop USING AUTOMATIC COVERING INDEX` line)
  applied as a test-only strengthening; S3 (tighten the 2.0s budgets
  to ~0.5s/0.25s) declined -- the campaign's dashboard discipline is
  2.0s, matching catalog/members/circulation, and the 24s form is what
  the record must catch. No behaviour code changed after review.
- Measured numbers (final frozen tree): base `check.py` 267/267 in
  459.3s; after `check.py` 270/270 in 412.8s; FULL seed 5.59-6.43s
  in-check
  (budget 120s). Screenshots:
  `screenshots/upgrade/scale-s8a-before-dashboard.png` (base tree,
  FULL: same dashboard, 24.2s) and
  `scale-s8a-after-dashboard.png` (this tree, FULL) -- byte-identical
  captures (275,116 bytes, 1265x1693), so the visible content did not
  move; browser console 0 errors on both. Live probe pair on throwaway
  LIBDESK_DBs (ports 5340 base tree / 5341 this tree, FULL dev):
  24.168s -> 0.067s median, identical top-5 titles.
- Logic lines: 17 non-blank non-comment insertions in `app.py` (25
  added incl. comments, 16 removed); check.py/screenshots/log exempt.
  No schema, migration, dependency or template change.

### PR-S8 (final: docs + full-scale gate)

- Branch: `scale-s8-docs-gate`, based on clean `origin/main`
  (`20bc53e`, Merge PR #47).
- Base verification (untouched tree at `20bc53e`): `python check.py` ->
  270/270 passed, 0 failed (per PR-S8a's frozen-tree run, 412.8s;
  re-derived numbers below were measured fresh on this tree).
- PR: [#48 Document library-scale seeding and add the full-scale CI
  gate](https://github.com/not-wowmagic/libdesk/pull/48)
  (sol-loop: 1 round, session-default model, NO override, APPROVE;
  six nits S1-S6 fixed doc/test-only). Title as filed. Note: the
  original push of this branch was refused for lack of the OAuth
  `workflow` scope (the commit touches ci.yml); the lead pushed
  `6f69f58` with a one-time workflow-scoped token. Merge commit:
  reported in the final answer to the lead, per the standing
  no-direct-push-to-main rule.
- Decision D-S8-1 (check.py FULL consolidation, Decision 11): two new
  records only; no existing assertion weakened or removed. The
  end-state record runs on the pristine S6 FULL build (seed day
  2026-01-15, so ready holds cannot have expired under the real
  clock) and recomputes every expectation HERE: books from
  seed_books.jsonl parsed line-by-line (DB rows compared tuple-for-
  tuple; category min/max/share, real-ISBN share via the validator's
  checksum, anonymous count from the file), copies from the S4b
  bucket recomputation over COPY_COUNT_WEIGHTS/COPY_LIFECYCLE_SHARES
  plus the FULL.generated_active_loans / HOLD_STATUS_MIX flips,
  members/users/loans/holds from the SeedScale spec fields, fines
  from the loans table + settings rate + app grace constant. The
  14-query invariant battery (one active loan per copy; <=5 active
  per member; no duplicate active title per member; generated
  on_loan iff active loan; generated held iff ready hold; generated
  loan dates ordered; renewal arithmetic span-14*renewals in
  {7,14,21}; every fine on a returned-overdue loan; assessed ==
  billable x rate; payments+waivers <= assessed per fine; exactly
  one student login per member; staff member_id NULL; usernames
  unique COLLATE NOCASE; roles subset) sits beside the counts, never
  instead of them. The timings record re-measures all eight hot
  paths on the live real-today build in one place. Inventory result:
  NO expectation had drifted -- every FULL literal in earlier records
  (10,000 / 23,042 / 1,500 / 1,528 / 16,040 / 900 / 1,453) still
  equals its independent recomputation, and SMALL's table is
  untouched. Options considered: rewriting earlier records to call
  the new battery (rejected -- churn without signal; the earlier
  records already recompute independently per PR) and hardcoding the
  end-state numbers (rejected -- Decision 11 forbids it).
- Decision D-S8-2 (CI smoke): new single job `full-seed-smoke`
  (Python 3.12 only, never the matrix -- check.py already builds
  FULL databases on both legs, so a second smoke per leg doubles
  cost for no new signal). Command: `python
  scripts/full_seed_smoke.py` (builds the FULL dev seed into a temp
  DB, asserts counts against the JSONL + spec constants, verifies
  one cohort password per role; opens no URL -- offline by
  construction). Timeout arithmetic: worst measured local run 7.98s
  (3 reps: 7.98 / 7.88 / 7.91s, Python 3.12.10, machine "Gab") x2 =
  15.96s, which normally rounds up to a 1-minute timeout; the step
  uses `timeout-minutes: 2` as a conservative allowance for slower
  shared runners; job timeout 15m bounds setup + smoke.
- Decision D-S8-3 (D-S4b-6 disposition): documented, not fixed here.
  Verified on this tree: 435 FULL books store a source identifier in
  `isbn`; `isbn_shape_ok` (app.py) rejects that shape, so the book
  edit form refuses to save such a book with its ISBN unchanged and
  CSV import applies the same rule. The books display/circulate
  normally; editing title/author requires entering a real ISBN.
  README's provenance section states this verbatim-extension. It IS
  a broken user flow for those 435 titles, so it is reported as a
  finding for a follow-up fix PR (accept an unchanged source-id
  shape on edit) rather than silently changed in a docs PR -- no app
  behavior changed in PR-S8.
- README: scale table (SMALL vs FULL, every number re-derived below),
  provenance summary (OL search.json/subjects, Gutenberg
  pg_catalog.csv.gz successor + bounded Gutendex enrichment,
  retrieval 2026-12-11, funnel totals, zero merges, canonical
  outcomes, committed-JSONL-is-canonical + drift, offline CI),
  profile selection (CLI FULL default; app auto-seed/api/index.py/
  check bulk = SMALL explicitly), account patterns + hash-once,
  bootstrap-admin procedure, seeded-vs-lazy, roles + v4 upgrade
  byte-identical note, Decision-10 index list + title-LIKE scan
  truth. Stale SMALL-only counts elsewhere in README (restore
  counts, data-model statuses, product-rule line, acceptance-count
  lines) updated to match.
- Measured numbers (Python 3.12.10, machine "Gab", this worktree):
  base `check.py` 270/270 (~413s per PR-S8a); after PR-S8 `check.py`
  272/272 in 431s on the final frozen tree (2 new PR-S8 records). Independent derivation (fresh FULL dev
  build to a throwaway LIBDESK_DB, 5.68s standalone; JSONL parsed
  separately): books 10,000 (40 canonical + 9,611 OL + 349 PG);
  102 categories, min 30 General Knowledge & Miscellany, max 113
  Computer Science = 1.13%; real ISBN-13 9,565 = 95.65%; anonymous
  8 = 0.08%; copies 23,042 (available 17,148 / on_loan 4,028 / held
  90 / damaged 655 / lost 461 / withdrawn 660); members 1,500
  (member 1 Alicia Ramos); users 1,528 (1,500/25/3); loans 16,040
  (40 canonical + 12,000 returned + 4,000 active; overdue-active
  2,559 = 2,547 generated + 12 canonical); holds 900 (270/90/270/
  135/135); fines 1,453 (assessed 3,903,000c, paid 1,952,450c,
  waived 844,948c, balance 1,105,602c, rate 500c); notifications 0,
  announcements 0 seeded; schema v6; non-real-shape isbn values
  435. Consolidated timings (PR-S8 record, live FULL build): FULL
  seed 5.43s in-check (/<=120s); catalog search 0.027s, catalog deep
  page 667 0.054s, members page 0.181s, members deep page 100
  0.237s, circulation overdue 0.268s, insights 0.315s (/3s), member
  detail M26 0.141s, dashboard 0.065s -- all <2s except Insights
  <3s, all HTTP 200. CI smoke: `python scripts/full_seed_smoke.py`
  PASS 7.47s direct (worst of 4 runs 7.98s), timeout above.
  sol-loop (1 round, session-default model, NO override): APPROVE,
  six nits S1-S6 all fixed (SMALL-caller count, spec-derived
  canonical-available term, timeout-derivation wording, non-dev
  user-rows qualification, cohort-password wording, FULL-section
  description); fixes are doc/test-only, no behavior change, so no
  second round per the skill budget.
  Screenshots (throwaway FULL dev server, port 5055, admin session,
  browser console 0 errors): `scale-s8-dashboard.png`,
  `scale-s8-catalog.png` (10,000 of 10,000 titles, Page 1 of 667),
  `scale-s8-members.png` (1,500), `scale-s8-circulation-overdue.png`
  (2,559 overdue), `scale-s8-staff.png`, `scale-s8-insights-scoped.png`
  (labelled 100x100 slice). Logic lines: the smoke script is the
  only new executable code (~95 lines incl. comments; CI gate
  tooling, like tests); check.py/README/log/screenshots/workflow
  exempt per the gate. No app/seed/support behavior change.

### Campaign close-out: consolidated decision index

Every D-* default applied across the campaign beyond the prompt's
decision table (each revertible in a follow-up PR):

- PR-S1: D-S1-0 campaign file provenance (verbatim prompt via
  session message); D-S1-1 FULL-in-S1 warns and seeds canonical core
  only; D-S1-2 empty LIBDESK_SEED_PROFILE counts as unset; D-S1-3
  validator source/source_id pairing (canonical may carry any
  non-empty id); D-S1-4 hash-once cache lives in seed_data, dev-seed
  only; D-S1-5 FULL loan arithmetic correction -- 40 + 16,000 =
  16,040 loans, NOT the prompt end-state line's "40,040" (the
  prompt's own line was internally inconsistent; 16,040 is the
  shipped, asserted total).
- PR-S2: D-S2-1 bootstrap renamed `bootstrap_first_admin`, no alias;
  D-S2-2 bootstrap env defaults unchanged (username `librarian`,
  display `Librarian`); D-S2-3 `librarian_required` name kept,
  widened to staff; D-S2-4 render flag renamed `is_librarian` ->
  `is_staff`, templates made admin-aware; D-S2-5 route-matrix
  construction from url_map minus static/_check_boom (49 rules ->
  51 method jobs); D-S2-6 is_staff/is_admin sentinel defaults.
- PR-S3: D-S3-1 staff-create display name optional, defaults to
  username; D-S3-2 refusal UX = flash + redirect preserving
  non-password input (nonexistent id flashes, not 404); D-S3-3
  remove guard order nonexistent -> student/linked -> last-admin ->
  self; D-S3-4 reset mirrors portal (must differ, hash before txn,
  audit inside txn); D-S3-5 own row hides reset/remove forms;
  D-S3-6 matrix parity excludes the 4 admin-only staff endpoints
  (53 rules / 55 jobs after).
- PR-S4a: D-S4a-1 canonical legacy categories remapped once into
  the taxonomy; D-S4a-2 canonical provenance = verified OL work key
  as source_id, `CANON-<nn>` only where no work matched; D-S4a-3
  Gutenberg ranking (download count where Gutendex matched -- the
  current CSV successor has no downloads field -- else
  authored/subject-rich/Text# fallback; ISBN-bearing OL precedes PG
  in selection); D-S4a-4 check validates the whole file with
  `canonical=()` + separate first-40/tail-exclusion assertions;
  D-S4a-5 raw fetch cache under gitignored `.fetch-cache/`;
  D-S4a-6 sol-loop round-1 fixes (PG fallback order, author
  cleaning, no-language-evidence exclusion, validate-before-write,
  booster deep paging, per-category PG yields, whole-token `art`).
- PR-S4b: D-S4b-1 copy assignment = SHA-256 spec buckets over the
  distribution tables (order-independent, independently
  re-derivable); D-S4b-2 canonical copies keep NULL stamps;
  D-S4b-3 migration v5 adds the 4 books/copies Decision-10 indexes;
  D-S4b-4 FULL warning text states exactly what is wired;
  D-S4b-5 LIBDESK_DB record expects JSONL-derived counts (CLI
  default FULL); D-S4b-6 source-id ISBNs vs book edit -- DECLINED
  in S4b, documented in PR-S8 (D-S8-3), still open as a follow-up
  fix; D-S4b-7 lifecycle rebuild preserves v5 indexes generically.
- PR-S5: D-S5-1 canonical RNG order preserved, generated names on
  the same stream; D-S5-2 26 staff names sampled after members,
  flagship admin created by the FULL dev path; D-S5-3
  members-without-active assertion becomes members - 25;
  D-S5-4 no members index (Decision 10 lists none; SCAN honestly
  recorded, timings far under budget); D-S5-5 warning updated,
  non-dev FULL = zero users; D-S5-6 determinism over all tables
  modulo password_hash salts; D-S5-7 demo-box admin row gated on
  the flagship account existing; D-S5-8 FULL dev seed passes
  skip_bootstrap=True; D-S5-9 drive-by ruff F841 fix in the fetcher
  (main had been red on CI lint since PR #41).
- PR-S6: D-S6-1 renewal extends due by the 14-day setting,
  due = borrowed + length + 14*renewals; D-S6-2 fine window 4-13
  days late so assessed == billable*rate exactly, rate read from
  settings; D-S6-3 disjoint copy pools (active/ready/returned);
  D-S6-4 copy stamps (on_loan NULL like canonical; held stamped --
  seed-only provenance); D-S6-5 hold date/copy shapes per status;
  D-S6-6 migration v6 adds the 6 remaining Decision-10 indexes
  (table-guarded step + unguarded re-assert; both fines index names
  kept); D-S6-7 TOP_FIVE_SQL rewritten pre-aggregated (181.6s ->
  0.02s, rows byte-identical); D-S6-8 check build topology
  (pristine seed-day build vs real-today live build); D-S6-9
  warning precision + SCHEMA_VERSION 5->6 assertions updated.
- PR-S7a: D-S7a-1 TEMP-table shadowing (libdesk_math untouched);
  D-S7a-2 default slice 100x100 by id, ?member_q=/?book_q= narrow;
  D-S7a-3 author cap 120 (inside Decision 9's 250 ceiling, timed);
  D-S7a-4 per-view loan scope (demand/closure see all members'
  loans of scoped titles); D-S7a-5 mapping cards + totals stay
  whole-library, popular_books scoped by the caller; D-S7a-6
  co-borrow scan width kept as-is and labelled, never silently
  truncated; D-S7a-7 exact scope-label pattern on every view.
- PR-S7b: D-S7b-1 pager params ?ready_page=/?rec_page=; D-S7b-2
  ready ordering = catalog default (title NOCASE, id); D-S7b-3
  recommendation ranking = existing rule in SQL form (peer score,
  then library-wide all-time popularity fallback); D-S7b-4 SMALL
  co-borrower fixture by test-local copy flip; D-S7b-5 labels print
  true totals ("N of M pairs", exact pagers); D-S7b-6 seed warning
  clause for PR-S7b; D-S7b-7 no new index (v5/v6 set does the work,
  plans recorded).
- PR-S8a (extra, authorized by the end state): D-S8a-0 the extra PR
  itself (dashboard hotspot as a gate input, not docs); D-S8a-1
  popular_books pre-aggregated shape (D-S6-7 form), no new index;
  D-S8a-2 three records with the equality record gated on the new
  shape (negative control 267/270 with exactly those failing).
- PR-S8: D-S8-1 consolidated FULL gate = 2 new recomputing records,
  no assertion weakened, zero drifted expectations found; D-S8-2
  CI full-seed smoke in one job only, timeout = measured worst
  7.98s x2 = 15.96s, set as a conservative 2-minute step timeout
  (1 minute would be the plain rounding; sol-loop S3);
  D-S8-3 D-S4b-6 documented verbatim in README and carried as an
  open follow-up finding (no silent behavior change in a docs PR).

Parked items: none. Open follow-up (non-blocking, user-visible):
D-S4b-6/D-S8-3 -- 435 FULL books whose source-identifier ISBN the
book-edit form rejects unchanged; fix by accepting an unchanged
source-id shape on edit in a separate PR. Manual follow-up for the
user on any real deployment: unset LIBDESK_BOOTSTRAP_PASSWORD after
creating the first admin.

### Post-campaign restructure: internal/ (repo-root hygiene)

- Branch: `internal-docs-folder`, based on clean `origin/main`
  (`4f409b4`, Merge PR #48).
- Decision D-INT-1 (group process docs under `internal/`): moved
  this file (`internal/SCALE-SEED-CAMPAIGN-PROMPT.md`) and
  `internal/UPGRADE-CAMPAIGN-PROMPT.md` from the repository root
  into `internal/` with `git mv` (rename, history follows); added
  `internal/README.md` (what belongs here, what does not, and the
  visibility warning below); updated this file's three
  self-references to the `internal/` path and added one
  project-structure line in README. `deploy/` was inspected and
  kept at the root: it is already a dedicated folder holding VM
  deployment configuration (Caddyfile, systemd units, env
  template) needed to run and deploy the app and referenced by
  README's deploy section -- not internal process material. No
  other root entry qualified: everything else is app code, seed
  code/data, tests, `check.py`, scripts, CI, config, or the
  existing `screenshots/` evidence folder, all of which stay put
  (code/tests/scripts are the verification contract and CI
  entrypoints; moving them churns CI/README for zero benefit).
- Visibility caveat (honest): moving a file into `internal/` does
  NOT hide it -- this repository is public and the files remain
  browsable at their new paths, with history intact. This change
  only declutters the root and groups process material. Truly
  removing material requires deleting it from the tree (still in
  git history) or rewriting history / making the repo private --
  the owner's explicit decision, deliberately not taken here.
- Measured numbers (Python 3.12.10, machine "Gab", this worktree):
  `python check.py` 272/272 passed, 0 failed, 410.4s (base
  272/272); `python scripts/full_seed_smoke.py` PASS (7.52s,
  exit 0); `git grep` finds no reference to either prompt's old
  root path anywhere in the tree (every hit carries the
  `internal/` prefix), and neither prompt was ever referenced by
  app code, templates, static assets, `check.py`, CI workflows,
  or scripts -- so no live probe applies to this docs-only move
  and no code path changed.
