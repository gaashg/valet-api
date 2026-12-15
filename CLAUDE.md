# parking-api

The server for שכנייה. The project-wide rules are in `../CLAUDE.md`, and the design is in `../docs/design.md`. Progress is tracked in `../PROGRESS.md`. This file covers only this repo.

This repo is `github.com/gaashg/valet-api` (public). The web app is a separate repo, `github.com/gaashg/valet-web`, checked out next to this one as `../parking-web`. The docs folder and `PROGRESS.md` sit in the parent folder, outside both repos.

## Commands

All commands run from this folder, through uv.

| What | Command |
| --- | --- |
| Install or sync dependencies | `uv sync` |
| Run all tests | `uv run pytest` |
| Run tests without a database | `uv run pytest -m "not db"` |
| Lint | `uv run ruff check .` |
| Format | `uv run ruff format .` |
| Run the server locally | `uv run uvicorn app.main:app --reload` (API at `/api`, docs at `/api/docs`) |
| Start or stop the local dev database | `uv run python -m devtools.portable_pg start` (or `stop`, `status`, `url`) |
| New migration | `uv run alembic revision --autogenerate -m "<what>"`, then review it by hand |
| Apply migrations | `uv run alembic upgrade head` (uses `DATABASE_URL`) |
| Add the license header where it is missing | `uv run python -m devtools.license_headers` (`--check` only lists) |

- Ask before adding any dependency: every download needs approval.
- Never run a migration against production without asking.
- The web app's end-to-end tests start this API through `devtools/e2e_server.py`. A change to the seed or the fakes there can break them: run `npm run e2e` in `../parking-web`. Its people agreed to the current `PRIVACY_VERSION` (`app/privacy.py`).

## Layout

```
app/
  __init__.py      __version__ and __license__
  main.py          FastAPI app; every route is under /api
  config.py        settings from env (.env locally); secrets have no defaults
  cli.py           setup commands (create-building, add-spots, grant-system-admin,
                   gen-vapid-keys, telegram-set-webhook, ...), key rotation
                   (reencrypt-fields, rehash-emails), the kill switch
                   (end-all-sessions, ../docs/incident-procedure.md),
                   list-deletions and reapply-deletions for a restore, and
                   email-link (a one-time link to change a lost email address)
  strings.py       every Hebrew UI string: errors, emails, notifications, bot replies
  privacy.py       PRIVACY_VERSION: the privacy policy version every member must have
                   agreed to (open issue 29). Raise it after the web app's new text is live
  text.py          cut_text: shortens text without splitting a letter from its marks,
                   an emoji sequence or a flag
  storage.py       Supabase Storage client for floor plans (private bucket, signed links)
  errors.py        the error model: ApiError(status, code) -> {"code", "message"}
  error_codes.py   every error code with its statuses and a one-line meaning (design 9.2
                   points here); a new code goes here and in strings.ERRORS, and
                   tests/test_error_codes.py checks each ApiError call's status
  ratelimit.py     in-memory limits per address: every route, and the public guest routes
  middleware.py    security headers on every response, and the every-route limit
  timefloor.py     login and the auth email routes answer no sooner than a floor, so
                   their speed doesn't tell whether an account exists
  api/             routers, one file per area; internal.py is for other services only
                   (the auth email hook, the tick, keepalive, the Telegram webhook);
                   watch.py writes a security event for each refused or wrong request
                   schema_gate.py: 503 MAINTENANCE while the database is behind the
                   code; bump SCHEMA_HEAD with every new migration
  auth/            token check (tokens), the permission layer (access), the Supabase
                   Auth client (gotrue), webhook signatures (webhooks), and the
                   session cookies (cookies): a request with X-Session: cookie gets
                   its tokens in httpOnly cookies, not in the answer (open issue 28)
  services/        business logic the routers call (accounts, members, spots, maps,
                   settings, availability and search, bookings, notifications, audit;
                   buildings: the building's name rules, for create-building and the
                   admin's rename (the admin area asks a new building's admin first);
                   ending: reminders and overstay in the tick; occupied: "my spot is
                   taken" reports; parking_requests: asking the building for spots;
                   guests: guest links, "חניתי כאן" and "פיניתי" without an account;
                   plans: floor plans with booked spots marked, for the guest page
                   and the booking confirmation;
                   join_requests: asking to join with no account, by an email code;
                   the account is made only when an admin approves (open issue 13);
                   email_change: a new email address, by a code from each address,
                   or by an admin's one-time link when the old one is lost; every
                   session ends, both addresses get a notice, then 7 days locked
                   (decision 30); the old address's notice has a "not me" link for 7
                   days, which blocks the account (login 403 ACCOUNT_BLOCKED, every
                   route 401, no notifications) until an admin's link opens it
                   (decision 31);
                   attempts: login, code and auth-email limits, counted in rate_hits;
                   auth_hold: after Supabase Auth's 429, login and codes answer 429 for
                   every email until it ends;
                   deletion: a person deleting their own account; rotation: moving
                   stored values onto the newest key; locking: the order every
                   transaction locks rows in, read it before adding a FOR UPDATE;
                   deletion_journal: every deleted account, sent to the system admin
                   in Telegram, for reapply-deletions after a restore (DR-6);
                   departure: a resident leaves (tenant change); deactivation: a
                   spot turned off or on; building_messages: the admin's messages;
                   retention: the daily deletions, departed residents and accounts
                   with no building; mail_budget: the day's email cap;
                   security_events: what is written, the tick's alerts to the system
                   admin, and tick failures; database_size: the largest tables, and the
                   daily notice to the system admin from 60% of the 500 MB, DR-14)
  notify/          channel senders: Web Push through pywebpush (open issue 6), the Telegram
                   bot, get_channels(); messages.py renders a notification's text
  timeslots.py     the clock (get_now, which tests replace), 10-minute slots, interval
                   math and local days
  mail/            email templates and the Gmail SMTP sender
  db/              engine and session, Base and naming convention, encrypted column types
  models/          the 18 tables (design 5.1's 14, plus rate_hits, security_events,
                   deletion_journal and join_requests), and enums
  security/        field encryption (AES-GCM), keyrings, email hash, and the common
                   passwords that sign-up and reset refuse (open issue 11a)
migrations/        Alembic; versions/NNNN_<slug>.py
ops/               what the admin runs by hand: tick-schedule.sql (pg_cron, once per
                   Supabase project), db-roles.sql (the roles' grants, again after a
                   restore), gmail-cleanup.gs (deletes old sent mail in the system Gmail)
vercel.json        the region (fra1, next to the database) and the daily keepalive cron
devtools/          local-only helpers: portable PostgreSQL, the license header tool,
                   e2e_server.py (the real API for the web app's Playwright tests, with
                   the fakes below and /__e2e routes to reseed; never deployed),
                   estimate_volume.py (a year of one building in a throwaway database,
                   each table's size before and after the purge; design 6.6 item 6)
tests/             unit tests; tests/db/ needs PostgreSQL (marker: db)
  auth_helpers.py  signs test access tokens: bearer(user_id, aal="aal2")
  fake_gotrue.py   an in-memory Supabase Auth, through httpx.MockTransport
  fake_mail.py     a mailer that keeps emails in memory
  fake_channels.py a push service, a browser that decrypts pushes, and a Telegram API;
                   tests/db/conftest.py puts them in place for every DB test
  fake_storage.py  an in-memory Supabase Storage, through httpx.MockTransport
  images.py        tiny PNG, JPEG and WebP headers for the plan image check
  db/notify_helpers.py  people, booking and tick helpers shared by the notification,
                   ending and occupied tests
```

Setup commands, against `DATABASE_URL`: `uv run python -m app.cli --help`. Create the floor-plan bucket once per Supabase project: `uv run python -m app.cli create-storage-bucket`.

Notifications:

- `notify()` writes the row in the action's transaction. The route calls `send_pending(db, now)` after its commit. The tick sends what that missed, and retries.
- Never send from inside a transaction, and never let sending fail a request.
- A channel without its settings is off (`get_channels()`). Tests always use `tests/fake_channels.py`.
- Each person chooses channels (`chosen_channels()`, `channels` in `notification_prefs`; missing means all). A notification goes to each chosen one that is connected; if none sends, to one other connected channel. Connecting a channel calls `channel_connected()`, which chooses it.

CI is `.github/workflows/ci.yml`: ruff, then pytest against PostgreSQL 17. Dependabot (`.github/dependabot.yml`) opens weekly update pull requests for uv and the actions. The weekly encrypted backup of production, with its setup, restore and drill, is in a private repo, checked out next to this one as `../parking-backup` (open issue 15). Its drill and restore run the app's tools from this folder. The web repo's CI checks out this repo's `main` to check its generated API types, so an API change that alters `/api/openapi.json` needs `npm run gen:api` in the web repo.

Spot residents: each entry of `spots.assigned_residents` is `{"user": <id>, "since": <UTC ISO time>}`, or a plain id string from before CR-23, read as "always". Write them only through `app/services/spots.py` (`assign`, `set_residents`), which keeps the time of a resident who stays.

## Conventions

- **Database rules.** The only rule in the database is `bookings_no_overlap`. There are no CHECK constraints, no native enums, no triggers and no SQL functions. Statuses are plain text, and Python validates them.
- **RLS.** Every new table gets `ENABLE ROW LEVEL SECURITY`, with no policies, in its migration. `tests/db/test_schema.py` fails otherwise.
- **Roles (design review DR-5, migration 0018).** The server runs as `app_rw`: rows only, with no schema changes, and on `audit_log` only `SELECT` and `INSERT`. The daily audit-log purge runs as `app_retention` (`RETENTION_DATABASE_URL`, `retention_session()`). The backup reads as `app_backup`. All three skip RLS (`BYPASSRLS`). A new table gets their grants through the default privileges, so a migration adds none, unless a role must not have them (as `audit_log` does). Migrations, and the setup, rotation and kill switch commands, run as the owner. `tests/db/test_database_roles.py` checks every table's grants.
- **Migrations.**
  - Keep them backward compatible with the code that is live. Expand first, and contract in a later release.
  - A new migration raises `SCHEMA_HEAD` in `app/api/schema_gate.py` (a test checks it). Run it on production before pushing the code that needs it: until then, that code answers 503 MAINTENANCE.
  - Don't import from `app/`.
  - Write encrypted columns as `sa.LargeBinary()`, and statuses as `sa.String(32)`.
  - Review autogenerate output by hand. It renders `app.db.types` and `sa.Enum`, and it drops `use_alter` foreign keys.
- **Settings.** `app/config.py` reads the environment, then `.env`. An empty or blank value means unset. With `ENVIRONMENT=production`, startup fails on any missing or unsafe value. The guard that `ENVIRONMENT` is really `production` in production relies on Vercel's `VERCEL_ENV`: on any other host, set `ENVIRONMENT=production` yourself.
- **Encrypted fields.** Anything that identifies a person, or links a person to a spot, uses `EncryptedText` or `EncryptedJSON`:
  - The context is `"<table>.<field>"`.
  - The column name ends in `_enc`.
  - A context never changes once data exists, because existing values would no longer decrypt.
- **Times.** Times are `tstzrange` in UTC, half-open `[start, end)`, and rounded to 10 minutes. They are shown in `Asia/Jerusalem`. Read "now" through the `Now` dependency (`app/timeslots.py`), never `datetime.now()`, so tests can move the clock (the `clock` fixture in `tests/db/conftest.py`).
- **Permissions.** Every route takes the weakest dependency from `app/auth/access.py` that fits: `CurrentCaller`, `ConsentedCaller`, `ActiveMember`, `BuildingAdmin` or `SystemAdmin`. `CurrentCaller` is only for what stays open before a person agrees to the current privacy policy (reading `/api/me`, agreeing, the export, deleting the account, the auth routes, the building code check); everything else answers `403 CONSENT_REQUIRED` until then (open issue 29). `ConsentedCaller` and the export also refuse a building admin or the system admin without two-factor (`aal2`) with `403 MFA_REQUIRED`, on resident routes too (open issue 16); tests sign such calls with `bearer(user_id, aal="aal2")`. Session lifetimes (open issue 21): a session ends 30 days after its login (`401 SESSION_EXPIRED`, also from `/api/auth/refresh`); admin routes answer `403 MFA_STALE` 2 hours after the last two-factor code; a message to the whole building, removing a resident, making an admin and appointing one need a code from the last 5 minutes (`require_fresh_mfa`, `403 MFA_FRESH_REQUIRED`). These ages come from the token's `amr` against the real clock (`tokens.unix_now()`), not `Now`. `bearer()` signs a login and a code from now; pass `amr=login_amr(aal, at, mfa_at=...)` for older ones. Status and role come from the database on every request.
- **Supabase Auth.** Only `app/auth/gotrue.py` talks to it. Supabase sees only the email alias, never the real email. Routes that start from an email answer the same whether the account exists or not.
- **Retries.** A route that creates bookings or requests takes `ClientKey` (`app/api/idempotency.py`) and stores the key's hash on the rows it makes (`client_key`). A repeat with the same `Idempotency-Key` answers with those rows. Look them up after the lock that orders the caller's calls (the role row, or the request row), so a repeat that runs alongside the first sees what the first made (web CR-4).
- **Logging.** Never log personal data, decrypted values, tokens or keys. Error messages from `app.security` never include them.
- **Notifications.** A notification's `dedupe_key` names only a booking, request or report id, never a spot, a person or an owner (design review DR-10). Push and Telegram text is lock-screen safe: no names, except where design 6.2 allows one. A name for the notification center goes in `NOTIFICATIONS_IN_APP`.
- **Tests.** Every rule that prevents a double booking or a data leak gets a test (design 14.2). Database behavior is tested against real PostgreSQL, never SQLite.
- **Language.** Code, comments and commits are in English. UI strings are in Hebrew, in one strings file.
- **License (AGPL-3.0-or-later, with the attribution terms in `NOTICE`).**
  - Every source file starts with the license header, in its language's comment syntax: `#` for Python and the Mako migration template, `--` for SQL. Empty files don't need one. The header goes before the module docstring. `tests/test_license_headers.py` fails without it; `uv run python -m devtools.license_headers` adds it.
  - A new dependency needs a license compatible with the AGPL: MIT, BSD, ISC, Apache-2.0, MPL-2.0, PSF, LGPL, GPL-3.0 or AGPL-3.0. Never GPL-2.0-only, proprietary or non-commercial.
  - `GET /api/about` gives the license, the credit and `SOURCE_CODE_URL` (AGPL section 13). The web app's about screen shows them.

## Before you commit

- Does the change alter what is stored, who sees it, or for how long? Then update design 6.1 and 6.6 and the privacy policy (`../docs/privacy-policy.md`), or note it in `../PROGRESS.md` for the owner.
- Does it differ from `../docs/design.md`? Then update the design, or open an issue in `../docs/open-issues.md`.
- The repo is public: check the staged diff for secrets and personal details.

## Database for tests

`tests/db/conftest.py` chooses the database in this order:

1. `TEST_DATABASE_URL`, used in CI. The database name must contain "test".
2. Portable PostgreSQL 17 binaries in `../.tools/pgsql/bin`, or `PG_BIN_DIR`. A throwaway server starts in a temp folder.
3. Neither: DB tests are skipped.

The `engine` and `db` fixtures connect as `app_rw`, like the server in production, so a test that needs a grant the server lacks fails. A test that migrates, changes the schema or runs a command meant for the owner uses `owner_engine`. The purge uses `retention_engine`, as `app_retention`.
