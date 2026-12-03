# app/: foundation modules and the data model

The building blocks every service uses, and the system's tables. Business logic lives in `services/` (see `services/AGENTS.md`) and the FastAPI app in `api/` (see `api/AGENTS.md`).

## Modules

| Module | Provides |
| --- | --- |
| `config.py` | `Settings` through the cached `get_settings()`: `database_url` (from `DATABASE_URL`), and the optional drafting settings `llm_api_key` (a `SecretStr`), `llm_model` and `llm_trusted_base_url`, each `None` when unset |
| `db.py` | `Base`, the cached `get_engine()`, and `transaction()`: one session per operation, committed on success and rolled back on any error. `get_engine()` reads `DATABASE_URL` through `parse_url(value, setting)`, which raises `ArgumentError`, a `SQLAlchemyError`, for a malformed URL, where SQLAlchemy alone would raise a plain `ValueError` that storage handlers miss. Its message names the setting, never the URL, which holds a password |
| `models.py` | The nine tables (`TestSession` first), their enums, `SiemSeverity` (checked on import, not stored), `Flag` (computed on read, not stored) and `new_id(prefix)` |
| `errors.py` | `ErrorCode`, `HTTP_STATUS` (each code's status) and `TracerError(code, message, field=None, *, detail=None)`, whose `status` comes from that map; `to_dict()` returns `error`, `message` and `field`, with `field` as `None` when unset, which the API layer leaves out (see `api/AGENTS.md`). An optional safe `detail` is included only when set; drafting uses it to explain an explicit daily quota without changing the fixed message. The 409 codes are `INVALID_TRANSITION`, `STALE_VERSION` (REQ-21), `CONFLICT` and `NOT_MATERIAL`. `DRAFTING_UNAVAILABLE` maps to 503; only a draft request raises it |
| `roles.py` | `Role`, `Operation`, the `PERMISSIONS` map and `require_role(role, operation)`, which raises `FORBIDDEN_ROLE`; a role string that isn't a `Role` gets no permissions, so it also gets `FORBIDDEN_ROLE`. `Operation.REPLACE_OR_DELETE` covers the 405 routes: only DisclosureApprover passes it, and then gets 405 |
| `clock.py` | `today(session)`, the UTC date of the session's `test_now`, for every date rule, and `utcnow()` for stored timestamps |
| `sessions.py` | `load_session(tx, session_id, *, for_update=False)`: the `TestSession` a request names in `X-Test-Run` or a test-control path, or `NOT_FOUND`; `for_update=True` locks its row, which the app role's column-level UPDATE grant on `test_sessions` allows |
| `audit.py` | `audit(tx, action, target_id, before, after, *, user_id, session_id)`, which adds one entry inside the caller's transaction, with a new `entry_id` and `timestamp` from `utcnow()` |
| `code_coverage.py` | Per-session code coverage (TEST-02; see "Code coverage" below): `Recording`, `recording(into)`, `start()`, `save(recorded)`, `executable_lines()`, `measure(tx, session_id)` and `BASIS` |

## Data model

Nine tables hold the system's data; the tester keeps its own in `tester_sessions` (see `tester/AGENTS.md`). IDs are opaque strings from `new_id()` except session IDs, which the caller supplies. Every timestamp column is `timestamp with time zone`, stored in UTC. JSON columns are `JSONB`.

**test_sessions** (`TestSession`)

| Column | Type | Notes |
| --- | --- | --- |
| session_id | text, primary key | supplied by `POST /test/setup` |
| test_now | timestamp, not null | its UTC date is today in the session |
| registrant_type | `registrant_type` enum, not null | |
| at_risk_threshold_days | integer, not null | |
| llm_base_url | text, not null | |
| created_at | timestamp, not null | real server time |

**incidents** (`Incident`)

| Column | Type | Notes |
| --- | --- | --- |
| incident_id | text, primary key | `inc_…` |
| session_id | text, not null, references test_sessions, indexed | the session that created it |
| title | text, not null | |
| discovery_date | date, not null | |
| state | `state` enum, not null | |
| required_form | `form_type` enum, nullable | |
| due_date | date, nullable | four business days after a Domestic Material determination or amendment availability date; null for FPI or NotMaterial |
| group_id | text, nullable | the incident's group, set once by `POST /groups`; null when ungrouped |
| version | integer, not null | |

**determinations** (`Determination`)

| Column | Type | Notes |
| --- | --- | --- |
| incident_id | text, primary key, references incidents | so at most one per incident |
| decision | `decision` enum, not null | |
| determination_date | date, not null | |
| rationale | text, not null | |
| evidence_refs | JSONB array of evidence IDs, not null | |
| voluntary_disclosure | boolean, not null | as sent; false when omitted |
| recorded_by | text, not null | the acting user |
| recorded_at | timestamp, not null | real server time |

**filings** (`Filing`)

`services/filings.py` appends filings; the shared incident formatter reads them oldest first. `scripts/setup_db.py` creates the table and its grants.

| Column | Type | Notes |
| --- | --- | --- |
| seq | bigint `Identity()`, primary key | sets "oldest first" order, so the latest filing has the highest `seq`; never returned by the API, whose `Filing` has no ID |
| incident_id | text, not null, references incidents, indexed | |
| form_type | `form_type` enum, not null | the same type as `incidents.required_form` |
| filing_date | date, not null | |
| accession_number | text, not null | |
| unavailable_elements | JSONB array of element names, not null | |
| home_disclosure_date | date, nullable | |
| recorded_by | text, not null | the acting user |
| recorded_at | timestamp, not null | real server time |

**evidence** (`Evidence`)

| Column | Type | Notes |
| --- | --- | --- |
| evidence_id | text, primary key | `ev_…` |
| incident_id | text, not null, references incidents, indexed | |
| source | `evidence_source` enum, not null | |
| source_ref | text, not null | from `ticket_id` or `alert_id` |
| summary | text, not null | from `summary` or `rule_name` |
| observed_at | timestamp, not null | from `created_at` or `detected_at` |
| imported_by | text, not null | the importing user |
| imported_at | timestamp, not null | real server time |
| impact_categories | JSONB array, not null | empty on import; replaced by tagging, in the order sent |
| raw_item | JSONB, not null | the item as sent; never returned by the API |

**drafts** (`Draft`)

A draft request inserts a draft, and accepting one changes only `status`, `accepted_by` and `accepted_at` (both in `services/drafts.py`). A draft reaches its session through its incident.

| Column | Type | Notes |
| --- | --- | --- |
| draft_id | text, primary key | `drf_…` |
| incident_id | text, not null, references incidents, indexed | |
| form_type | `form_type` enum, not null | the same type as `incidents.required_form` |
| elements | JSONB object, not null | `nature`, `scope`, `timing` and `impact`, each `{text, citations, sensitive_flags}` |
| status | `draft_status` enum, not null | defaults to Proposed |
| accepted_by | text, nullable | the accepting user |
| accepted_at | timestamp, nullable | real server time |

**incident_groups** (`IncidentGroup`)

`services/groups.py` inserts one row per group. Members aren't listed here: a member incident's `group_id` names its group, with no foreign key to this table.

| Column | Type | Notes |
| --- | --- | --- |
| group_id | text, primary key | `grp_…` |
| session_id | text, not null, references test_sessions, indexed | the session that created it |

**audit_entries** (`AuditEntry`)

| Column | Type | Notes |
| --- | --- | --- |
| seq | bigint `Identity()`, primary key | sets "oldest first" order; an identity column, so the app role needs no sequence grant |
| entry_id | text, unique, not null | `aud_…` |
| session_id | text, not null, references test_sessions, indexed | the request's session |
| user_id | text, not null | the acting user |
| timestamp | timestamp, not null | real server time |
| action | `audit_action` enum, not null | |
| target_id | text, not null, indexed | the incident ID |
| before | JSONB, nullable | SQL `NULL` on create and import |
| after | JSONB, not null | |

**coverage_records** (`CoverageRecord`)

`code_coverage.save()` inserts one row for each project call that ran lines the instance hadn't stored for its session yet; nothing updates them.

| Column | Type | Notes |
| --- | --- | --- |
| seq | bigint `Identity()`, primary key | |
| session_id | text, not null, references test_sessions, indexed | the call's `X-Test-Run` session |
| lines | JSONB object, not null | line numbers by file path from the repo root, e.g. `{"app/services/incidents.py": [41, 42]}` |

**Enums** (each stored as the Postgres enum type named in the tables above, by value)

- `State`: UnderAssessment, DeterminedMaterial, DeterminedNotMaterial, DisclosureDelayed, DisclosureRecorded, AmendmentPending, Closed.
- `FormType`: `8-K Item 1.05`, `8-K Item 8.01`, `6-K`, `8-K/A`.
- `Decision`: Material, NotMaterial.
- `EvidenceSource`: ticketing, siem.
- `AuditAction`: create_incident, import_evidence, tag_evidence, record_determination, transition, record_filing, accept_draft, create_group.
- `DraftStatus`: Proposed, Accepted.
- `RegistrantType`: Domestic, FPI.
- Not stored as a type: `ImpactCategory` (operational, financial, legal_regulatory, reputational, data_compromised) `SiemSeverity` (low, medium, high, critical, checked on import) and `Flag` (at_risk, warning, overdue, computed on read).

## Code coverage (`code_coverage.py`)

`GET /test/report?session_id=` reports the source lines a session's project calls have run since setup, out of every measured line.

- Measured: the function bodies of every file under `app/` except the web layer in `app/api/` and `code_coverage.py` itself. `executable_lines()` compiles each file and takes, for every function, lambda and generator expression, the lines of its instructions after its `RESUME`. Module and class bodies, and def lines, run only at import, so they aren't counted. The total is the same on every instance of a deployment.
- `start()` claims a `sys.monitoring` tool ID (1, the one Python reserves for coverage tools, else 3 or 4) once per process and watches every function that starts: a measured one reports each line it runs from then on, and any other is never checked again. If all three IDs are taken it logs a warning and nothing is recorded in that process. A callback's exception would surface in the watched function, so the callbacks never raise, and they keep what they use in a closure, since Python clears module globals at shutdown while code still runs.
- `recording(into)` collects the measured lines run in its context into a `Recording`, as (file name, line) pairs. FastAPI's thread pool and asyncio's tasks run with a copy of the context, so a service's lines in a worker thread, and in `llm.py`'s `asyncio.run`, are collected too. Lines run outside a recording are dropped.
- `save(recorded)` stores the lines this instance hasn't stored for the session yet (it remembers the last `REMEMBERED_SESSIONS`, 32, sessions), as one `coverage_records` row in a single autocommit `INSERT`. A call that runs nothing new stores nothing. An unknown session's insert fails its foreign key and stores nothing. Any other failure is logged and never raised, so the call's own answer doesn't change; the lines aren't remembered, so a later call stores them.
- `measure(tx, session_id)` unions the session's rows and counts the lines that are in `executable_lines()`, giving `{covered, total, basis: BASIS}`. Reading it writes nothing.
- `api/calls.py`'s `call()` records each project operation and saves before answering (see `api/AGENTS.md`).

## Rules

- Keep `app/` free of web framework imports, apart from `app/api/`; services must stay callable without one.
- Never call `datetime.now()` or `date.today()` outside `clock.py`; use `clock`. Date rules use `today(session)`, never the real date.
- Raise only `TracerError`, with a path-style `field` on validation errors. A new `ErrorCode` needs its status in `HTTP_STATUS`.
- Loaders (`load_session`, `load_incident`, `load_evidence`, `load_draft`) treat an ID containing NUL as unknown without querying: PostgreSQL text can't hold NUL, so the query would fail instead of returning nothing.
- Make IDs with `new_id()`. Prefixes in use: `inc`, `ev`, `aud`, `drf`, `grp`. Session IDs are the exception: the caller supplies them.
- `TestSession` sets `__test__ = False`, so pytest doesn't collect it as a test class when a test file imports it.
- `get_settings()`, `get_engine()` and the session factory behind `transaction()` (`_session_factory()`) are cached. A test that changes a setting, `DATABASE_URL` included, clears all three before and after; otherwise later code keeps the old settings or database.
- `get_engine()` sets `pool_pre_ping`, so a pooled connection the server dropped while idle is replaced before use instead of failing the operation. Neon drops them whenever it pauses (see the root "Deployment" section); keep it on.
- `get_engine()` also passes `connect_timeout` (`CONNECT_TIMEOUT_SECONDS`, 5 s). psycopg applies it to each address the host resolves to, so a Neon database that stops answering (three addresses) fails in about 15 s. Without it, psycopg waits 130 s per address, longer than Vercel's 300 s function limit. `pool_pre_ping` doesn't bound that wait.
- JSON columns accept `date` and `datetime` values directly; `db.py` stores them as ISO-8601 strings.
- Enums are stored by value (`"8-K Item 1.05"`), not by member name, through `_db_enum()`.
- `AuditEntry.before` stores Python `None` as SQL `NULL`, not JSON `null`.

## When you change `models.py`

- Update the Data model section above to match.
- Adding a table: add it to `GRANTS` in `scripts/setup_db.py` (the script refuses to run otherwise), update `scripts/AGENTS.md`, and re-run the script.
- Adding an enum value: re-run the setup script, which adds it. Changing a column, or removing or renaming an enum value: follow the notes under root "Local setup steps"; the setup script doesn't alter existing columns.
- Adding an `AuditAction`: list it above, and document its `before` and `after` shapes under its operation in `services/AGENTS.md`.
