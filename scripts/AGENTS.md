# scripts/: database setup and the deadline backfill

`setup_db.py` creates the app and tester roles, all ten tables and the grants, running as the owner role. Root "Database roles" says which role is which, and "Local setup steps" says how to run it and read the result. `backfill_deadlines.py` fills missing 8-K due dates (see its section at the end).

## What it applies

Each run resets both login roles, so leftover privileges don't survive, then grants exactly:

| Role | Schema `public` | Tables |
| --- | --- | --- |
| App (`GRANTS`, `COLUMN_GRANTS`) | USAGE | `test_sessions`: SELECT, INSERT, and UPDATE on `test_now`, `at_risk_threshold_days` and `llm_base_url` only; `incidents`: SELECT, INSERT, UPDATE; `evidence`: SELECT, INSERT, and UPDATE on `impact_categories` only; `determinations`: SELECT, INSERT; `filings`: SELECT, INSERT; `drafts`: SELECT, INSERT, and UPDATE on `status`, `accepted_by` and `accepted_at` only; `incident_groups`: SELECT, INSERT; `audit_entries`: SELECT, INSERT; `coverage_records`: SELECT, INSERT |
| Tester (`TESTER_GRANTS`) | USAGE | `tester_sessions`: SELECT, INSERT, UPDATE |

Nothing else: no DELETE or TRUNCATE anywhere, no UPDATE on `determinations`, `filings`, `incident_groups`, `audit_entries` or `coverage_records`, none on the other columns of `test_sessions` (so `registrant_type` can't change, TEST-07), `evidence` or `drafts`, and neither role gets anything on the other's tables. `audit_entries.seq` and `filings.seq` are identity columns, so the app role needs no sequence grant.

## How it's built

- Each role the deployed code connects as is a `Login`: the variable holding its URL (`DATABASE_URL` or `TESTER_DATABASE_URL`), the URL, its table grants and its column grants (`COLUMN_GRANTS` for the app role, none for the tester). `SetupSettings` reads all three URLs from the environment or `.env`; `app/config.py` never reads `ADMIN_DATABASE_URL`.
- `main()` checks that each login URL has a user and password and names the same database as `ADMIN_DATABASE_URL`, and that the two logins use different roles. It runs `setup()` in one owner transaction, then logs in through each login URL and compares a server fingerprint (role OID, postmaster start time, database name) to confirm it reaches the same server.
- `setup()` runs in this order:
  1. Check `GRANTS` against `app.models` and `TESTER_GRANTS` against `tester.models`: each must list exactly the tables in its models module. Every table in `COLUMN_GRANTS` must be in `GRANTS`, and every column it names must exist.
  2. For each login: refuse a user that is the owner; create its role, or set its password if it exists; revoke every role membership it holds; check `rolsuper`, `rolcreatedb`, `rolcreaterole`, `rolreplication` and `rolbypassrls`, clearing them with `ALTER ROLE` only when the owner is a superuser and failing otherwise; and fail if it owns the database or schema `public`, since a schema's owner can drop any table in it.
  3. Revoke CREATE on `public` from `PUBLIC`.
  4. Add each value an existing enum type lacks, in model order, with `ALTER TYPE … ADD VALUE`; fail if a type holds a value the models don't, since only a wipe or a migration fixes that. Then `create_all` for both models, which creates only missing tables and types.
  5. Apply the grants: the owner takes ownership of all ten tables and every enum type they use; on each table, all privileges are revoked from `PUBLIC` and both roles, column privileges included; then each role gets USAGE on `public`, its table grants and its column grants.
  6. Verify each role with `has_table_privilege` on every table in both grant maps (SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, plus MAINTAIN on Postgres 17 and later), `has_column_privilege` on every column of each table in `COLUMN_GRANTS` for each privilege it lists (a column grant doesn't show in `has_table_privilege`), and `has_schema_privilege` on `public` (USAGE yes, CREATE no). It prints each role's grid and fails on any mismatch; the grids are the AC-23 permission demo.
- It puts the repo root on `sys.path` so it can import `app` and `tester`; nothing in either imports it.

## Exit codes and messages

- 0: the last line is `setup_db: done; <roles> have exactly the expected privileges`.
- 1 with a `setup_db:` message:
  - A bad login URL (no user or password, another database, the same role twice) fails before connecting.
  - A `SetupError` or database error inside `setup()` rolls everything back and ends `; nothing was changed`.
  - A failed login check after the commit says setup finished on the owner's server, so the changes stay.
- 1 with a Python traceback instead, because `main()` doesn't catch these:
  - a missing variable (pydantic `ValidationError`);
  - a malformed URL (from `make_url`);
  - a bare `postgresql://` scheme. On `ADMIN_DATABASE_URL` that fails before anything is written. On a login URL it fails at the login check, after the commit, and doesn't say the setup was applied.

## When you change it

- New table or changed grant: update `GRANTS`, `COLUMN_GRANTS` or `TESTER_GRANTS` and the table above together, re-run the script locally and check the printed grids, then run it against Neon (root "Running `setup_db.py` against Neon").
- New check: raise `SetupError` from inside `setup()`, so a failure rolls back and the message says nothing was changed.
- New script: give it a module docstring with its usage and exit codes, like `setup_db.py`, and add it to this file.

## `backfill_deadlines.py`

`python scripts/backfill_deadlines.py` connects as the app role through `DATABASE_URL` (environment or `.env`) and fills `due_date` where it's null on every incident in a Domestic session with a Material determination and `required_form` `8-K Item 1.05`. Each date comes from `disclosure_due_date` on the determination date. It changes nothing else: other incidents, populated deadlines and versions stay as they are, and it writes no audit entries.

- Run it only against a database whose deployed service already stores deadlines. Otherwise determinations recorded after the run keep a null `due_date`. Try it on a Neon branch before production.
- One transaction locks the rows, calculates every deadline, then writes them, so a deadline outside the holiday calendar's years or any other error rolls back the whole run. Re-running is safe.
- Exit 0 prints `backfill_deadlines: done; updated <count> incidents`. Exit 1 prints `backfill_deadlines: failed (<exception type>); nothing was changed` to stderr; it names only the type, since database errors can hold credentials.
