# Proxyman's Rustrak

This repository (`ProxymanApp/rustrak`) is a fork of
[`rustrak/rustrak`](https://github.com/rustrak/rustrak) with a few changes
Proxyman needs. They are **not** sent upstream: pull requests go to this
repository only, never to `rustrak/rustrak`.

Everything here is written to survive merges from upstream: new behaviour lives
in new files, and every line changed in an upstream file carries a `Proxyman:`
comment, so

```bash
git grep -n "Proxyman"
```

lists every place a merge can conflict with us.

## The customizations

### 1. "Remember me for 2 weeks" on the login page

Upstream signs a dashboard session out after a day without a request, and its
cookie ends when the browser closes. Ticking **Remember me for 2 weeks** keeps
the session for the store's full 14-day lifetime however idle, and gives the
cookie the same expiry, so a browser restart does not sign out either.
Unticked, sign-in is exactly upstream's.

- The flag is session state (`remember_me`). **Every sign-in clears it**
  (`set_user_session` calls `remember_me::forget`), and `login` sets it again
  only when the box is ticked. Renewing a session keeps its state, so without
  that reset an unticked, SSO or invitation sign-in on a browser that still
  held a remembered session would inherit it. A new password rotates the id
  without signing in, so `change_password` carries the flag across.
- The store writes the flag to `sessions.remember_me` on every write (`save`
  and `update`) and skips the idle checks for such a row. The 14-day absolute
  lifetime still applies.
- `RememberMeCookie`, a middleware wrapped outside actix-session's, gives the
  cookie `Max-Age` and `Expires` from that row whenever the session cookie is
  set. A cookie it cannot decrypt is logged, not skipped quietly.
- The checkbox is on the password form only; SSO sign-ins are never
  remembered.

| | Files |
|---|---|
| New | `apps/server/src/auth/remember_me.rs`, `apps/server/migrations/{sqlite,postgres}/20261112173000_proxyman_session_remember_me.*`, `apps/dashboard/src/routes/-components/remember-me-field.tsx` |
| Touched | `apps/server/src/auth/mod.rs`, `apps/server/src/auth/session.rs` (`set_user_session` clears the flag), `apps/server/src/app.rs` (the `.wrap`), `apps/server/src/services/auth_session.rs` (load, purge, save, update), `apps/server/src/models/user.rs` (`LoginRequest.remember_me`), `apps/server/src/routes/auth.rs` (`login`, `change_password`), `apps/dashboard/src/routes/-components/login-form.tsx` |

### 2. "Total users" on the project overview

A KPI card on the overview: the distinct devices that sent sessions (the
sessions' `did`; Sentry's Cocoa SDK fills it with the installation id when the
app sets no user).

- **Two modes**, switched on the card: **All** (the default, the project's
  total) and the page's period (`14d` and so on). Both keep the page's
  environment and release filters; only the window differs. With the page on
  *All time* the two are the same count and the switch is hidden.
- **The period count** comes with the session summary the crash-free cards
  already read: it counted those users for the crash-free rate and now also
  returns them (`SessionSummary.users`).
- **The all-time count** is its own endpoint,
  `GET /api/projects/{id}/sessions/users` (`client.sessions.getUsers`). It
  counts `session_users` only, so the card's default does not also sum every
  `session_counts` bucket the project has. The loader starts it with the
  page's other reads.
- **No index for it, on purpose.** One on `(project_id, did)` makes the
  all-time count about 13× faster, but SQLite's planner then picks it for
  windowed counts too, upstream's summary among them, and those got about 8×
  slower in a 2M-row test.
- With the page on a period that has no sessions, the crash-free note says
  "No sessions in this period" rather than upstream's "No sessions yet",
  because the card beside it may be counting all time.
- **Layout**: a row of its own under the four upstream cards, joining their
  row as a fifth card only from 1700 px wide. Any narrower, five columns push
  the crash-free sessions sparkline out of its card.

| | Files |
|---|---|
| New | `apps/server/src/services/session_users.rs`, `apps/server/src/routes/session_users.rs`, `apps/dashboard/src/routes/_authenticated/projects/$id/-components/total-users-kpi.tsx`, `…/-components/total-users-read.ts` |
| Touched | `apps/server/src/models/session.rs`, `apps/server/src/services/session.rs`, `apps/server/src/services/mod.rs`, `apps/server/src/routes/mod.rs`, `apps/server/src/openapi.rs`, `apps/dashboard/src/features/release/api/queries.ts` (`sessionUsers`), `apps/dashboard/src/routes/_authenticated/projects/$id/-components/overview-panels.tsx` (exports `Kpi` and `KpiPlaceholder`; the `extra` slot on `KpiRow` with its layout, `ROW_WITH_EXTRA` and `EXTRA_SLOT`; the note's window wording), `apps/dashboard/src/routes/_authenticated/projects/$id/index.tsx` (the card, and the all-time read in the loader) |

### 3. Debug file uploads failing with "database is locked"

A bug fix, not a feature: `sentry-cli debug-files upload` (fastlane's
`sentry_debug_files_upload`) failed with a 500 `DatabaseError` on
`difs/assemble` while the server was busy, and retrying did not help. SQLite
has one write lock; the fix changes who holds it, and for how long.

- **The assemble request takes the lock at `BEGIN`.** `enqueue_assembly`
  checks the chunks (a read) and then writes the job. With a plain `BEGIN`,
  SQLite answers that write with `SQLITE_BUSY` at once whenever another
  connection is writing, without waiting out `busy_timeout`: in production, a
  500 within milliseconds, mostly while the assembly worker stored the files
  the previous attempt had queued. It now uses `db::begin_write`, as the
  digest does.
- **A job's chunks are deleted after it commits**, one statement each
  (`delete_unheld_chunks`). Freeing a 10 MB chunk took 1.2 to 1.5 s on the
  server, and the job held the lock for all of them, so a large dSYM made every
  other writer (events included) time out after 5 s. A chunk that cannot be
  deleted is logged and left behind; the job is still done.
- **A DIF job writes its files before it takes the lock** (`put_file`, then
  `record_file` inside the transaction), so no writer waits on the disk for a
  SymCache.

Upstream has the same code. If an upstream merge brings its own fix, prefer
it and keep the tests.

| | Files |
|---|---|
| New | `apps/server/tests/integration/proxyman_upload_lock_test.rs` |
| Touched | `apps/server/src/services/sourcemap.rs` (`enqueue_assembly`, `store_file` split into `put_file` and `record_file`, `finish_job`, `release_job_chunks`, `delete_unheld_chunks`, `assemble_bundle_inner`), `apps/server/src/services/debug_file.rs` (`assemble_dif_for_job`), `apps/server/src/workers/sourcemap_assembly.rs` (`mark_failure`), `apps/server/tests/integration/mod.rs` |

### 4. Disk guard on sentry.proxyman.com

Not a code change: a script and a systemd timer on the server, kept here so
they are versioned with the image they look after. Touches no upstream file.

On 2026-12-08 the server's 58 GB disk filled. SQLite failed every write
with `database or disk is full`, so sign-in and crash ingestion both
answered 500 `DatabaseError`. Two things grew without bound:

- **Debug files, about 1 GB a day.** Rustrak never deletes them (only
  orphans, by hand). Two thirds were raw Mach-O copies of dSYMs that nothing
  reads: Rustrak keeps them only "so a cache can be rebuilt", and events are
  symbolicated with the SymCache it builds at upload.
- **Traces and logs, about 0.5 GB a day**, because Rustrak's retention was
  never set (`scheduled_jobs.storage_cleanup` was `{}`: keep forever).

What keeps it from happening again:

- **Rustrak's own retention**, Settings → Storage: events 90 days,
  transactions (with spans) and logs 30 days, daily at 03:00 UTC.
- **`rustrak-disk-guard`**, every 5 minutes. Nightly from 04:00 UTC, or at
  once past 85% used, it deletes debug files by this policy: raw Mach-O after
  7 days, any debug ID that never symbolicated a crash after 30 days,
  everything after 180 days. It also removes upload chunks no assembly holds
  after 2 days, then the files no row points at, as Rustrak's
  `source-maps/gc` does. Past 90% it deletes the
  oldest debug files, used or not, until the disk is back to 80%, never one
  uploaded in the last 3 days. It warns past 80% and restarts the container
  after 3 failed `/health` checks in a row.

It writes to the database while Rustrak runs, so it keeps to Rustrak's
rules:

- **One short `BEGIN IMMEDIATE` transaction per statement, then a pause of
  twice as long as it held the lock.** Rustrak's writers give up after 5 s,
  and SQLite does not queue them: one sleeping between retries loses the lock
  to a writer that comes straight back. The first run on 2026-12-08 paused
  50 ms between chunk deletes of over a second each, and six envelopes failed
  with "database is locked".
- A row is deleted only if still unreferenced, and a file only after its row.
- It does not return free pages to the disk: new rows reuse them, and
  Rustrak's nightly retention run gives back the rest
  (`reclaim_free_space`).
- It runs as root and Rustrak as uid 65532, so it never opens the database
  while Rustrak's `-wal` and `-shm` are missing (root would create them, and
  Rustrak could no longer open its own database).

Nothing here listens on a port. The guard reaches Rustrak on 127.0.0.1, and
alerts go out only if `WEBHOOK_URL` (Slack-compatible) is set in
`/etc/default/rustrak-disk-guard`, where every other threshold can be
overridden too.

```bash
proxyman/disk-guard/install.sh                     # install or update, runs the tests first
ssh sentry-server sudo rustrak-disk-guard status   # disk, debug files, retention
ssh sentry-server sudo rustrak-disk-guard prune --dry-run
ssh sentry-server journalctl -u rustrak-disk-guard --since today
python3 -m unittest discover -s proxyman/disk-guard
```

If an upstream release adds retention for debug files, prefer it and drop
the guard's debug file rules. If it changes the `source_file`,
`source_file_metadata`, `chunk` or `assembly_job_chunks` tables, update the
script and the schema copy in its test before deploying that release.

| | Files |
|---|---|
| New | `proxyman/disk-guard/rustrak_disk_guard.py`, `…/test_rustrak_disk_guard.py`, `…/rustrak-disk-guard.service`, `…/rustrak-disk-guard.timer`, `…/install.sh` |

### Shared by 1 and 2

- Copy: a top-level `proxyman` namespace at the top of each
  `apps/dashboard/src/shared/i18n/messages/*.json` (all five locales).
- Tests: `apps/server/tests/integration/proxyman_test.rs`, registered with one
  line in `tests/integration/mod.rs`, and one SSO test appended to the end of
  `tests/integration/sso_flow_test.rs` (it needs that file's fake provider).
- Generated: `apps/server/openapi.json`, `packages/client/src/generated/*`, and
  the API reference in `packages/client/README.md` and
  `apps/docs/content/sdks/client.mdx` carry the new fields and the new
  endpoint.

## Merging from upstream

```bash
git remote add upstream https://github.com/rustrak/rustrak.git   # once
git fetch upstream
git switch -c sync/upstream-$(date +%Y%m%d) main
git merge upstream/main
```

When it conflicts:

- **Generated files** (`openapi.json`, `packages/client/src/generated/*`, and
  the API reference in the client README and docs):
  take upstream's version, then regenerate rather than merging by hand:
  ```bash
  (cd apps/server && cargo run --bin gen_openapi --features openapi)
  pnpm --filter @rustrak/client generate
  ```
- **A `Proxyman:` line**: keep upstream's change and re-apply ours on top. The
  sections above say what each one is for.
- **Migrations**: ours use off-grid versions (`...173000`, never upstream's
  `...000000` or `...000001`), so a migration merged from upstream cannot take
  the same number. sqlx applies a migration it has not seen whatever its
  place in the order. Keep that rule for any migration added here.
- **Versions and changesets**: leave upstream's alone. These changes add no
  changeset, so a merge never fights over the release number.

Then run what CI runs: `pnpm run ci` (or at least `cargo test` in
`apps/server` and `pnpm test --filter=@rustrak/dashboard`). The tests in
`proxyman_test.rs` fail if a merge quietly drops either customization's
server side.
