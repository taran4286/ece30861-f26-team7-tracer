# app/services/: business logic

One module per area, callable without any web framework. Each project operation takes the acting user's ID and role and the request's session ID as keyword arguments; test-control operations take only a session ID, a body, or both. The API layer checks the identity headers before calling any of them (see `api/AGENTS.md`).

| Module | Functions and constants | Tests |
| --- | --- | --- |
| `incidents.py` | `create_incident(body, …)`, `get_incident(incident_id, …)`, and the shared `load_incident`, `require_current_version` and `*_to_dict` builders | `tests/test_incidents.py` |
| `evidence.py` | `import_evidence(incident_id, body, …)`, `tag_evidence(incident_id, evidence_id, body, …)`, `load_evidence`, `SHAPES` (where each source's fields come from) and `_FOREIGN_KEYS` | `tests/test_evidence.py` |
| `workflow.py` | `record_determination(incident_id, body, …)`, `transition_incident(incident_id, body, …)`, `list_audit_entries(incident_id, …)`, `audit_entry_to_dict`, `ALLOWED_TRANSITIONS` and `DRAFT_ELEMENTS` | `tests/test_workflow.py` |
| `groups.py` | `create_group(body, …)`, `lock_with_group(tx, incident)`, `GroupedMeanwhile` and `groups_to_dicts(tx, session_id)` | `tests/test_groups.py` |
| `control.py` | `setup_session(body)`, `coverage_report(session_id)`, `update_settings(session_id, body)`, `snapshot(run_id)`, `run_to_dict`, `DEFAULTS`, `default_settings()`, `MUTABLE_SETTINGS`, `INTEGER_MAX` and `IMPLEMENTED_OPTIONAL` | `tests/test_control.py` |
| `placeholders.py` | `refuse_change(incident_id, evidence_id=None, …)` (405) | `tests/test_placeholders.py` |
| `validation.py` | Shared body checks: `require_object`, `require_string`, `parse_integer`, `parse_date`, `parse_date_time`, `invalid` | Covered through the service tests |
| `filings.py` | `validate_filing_request` (pure validation), `record_filing` (storage, state and audit) | `tests/test_filings.py`, `tests/test_filing_storage.py` |
| `drafts.py` | `request_draft(incident_id, …)`, `load_draft_context` (eligibility and provider inputs), `validate_draft_elements` (pure output validation), `MAX_TEXT_LENGTH`, `scan_sensitive`, `accept_draft(draft_id, …)`, `load_draft` and `draft_to_dict` | `tests/test_drafts.py`, `tests/test_draft_request.py`, `tests/test_draft_acceptance.py` |
| `llm.py` | `draft_elements(context, *, timeout=None)`, `ProviderError`, `TIMEOUT_SECONDS`, `MAX_RESPONSE_BYTES`, `TRANSPORT` and `SYSTEM_PROMPT` | `tests/test_draft_request.py` |
| `flags.py` | `incident_flags(incident, filings, session)` | `tests/test_flags.py` |
| `deadlines.py` | `federal_holidays`, `is_business_day`, `add_business_days`, `disclosure_due_date`, `MIN_CALENDAR_YEAR` and `MAX_CALENDAR_YEAR` | `tests/test_deadlines.py` |

Add a row for each new module.

## Shape of every operation

Each project operation takes one keyword-only argument per identity header, `*, user_id, role, session_id`, and runs these steps in this order inside one `transaction()`. The first that fails decides the response, which gives the error order: headers (API layer, 400), session (404), role (403), path IDs (404), body (400), stale version (409), state (409).

1. `load_session(tx, session_id)`: 404 `NOT_FOUND` for an unknown session.
2. `require_role(role, Operation.X)`: 403 `FORBIDDEN_ROLE`.
3. Load the incident with `load_incident(tx, incident_id, session_id=session_id)`, and any evidence named in the path, or the draft with `load_draft`: 404 if unknown or in another session.
4. Validate the whole body: 400 `VALIDATION_ERROR` on the first bad field, before anything is written. Date rules compare against `clock.today(session)`.
5. For a body that carries `version` (determination, transition, filing), `require_current_version(incident, version)`: 409 `STALE_VERSION` when it's older than the stored version (REQ-21). Then check the state: 409 `INVALID_TRANSITION`. The version comes first because the state may be what changed since the client read the incident.
6. Write the change and call `audit(..., session_id=session_id)`. Any error raised inside the transaction rolls back everything, including the audit entry, so a rejected request leaves stored data as it was (REQ-19).

```python
def record_filing(
    incident_id: str, body: Any, *, user_id: str, role: Role | str, session_id: str
) -> dict[str, Any]:
    with transaction() as tx:
        session = load_session(tx, session_id)
        require_role(role, Operation.RECORD_FILING)
        incident = load_incident(tx, incident_id, session_id=session_id, for_update=True)
        fields = validate_filing_request(body, ...)  # raises invalid(field, message)
        require_current_version(incident, fields["version"])
        if incident.state not in {...}:
            raise TracerError(ErrorCode.INVALID_TRANSITION, ...)
        ...  # write
        audit(tx, AuditAction.RECORD_FILING, incident_id, before, after,
              user_id=user_id, session_id=session_id)
        return incident_to_dict(tx, incident)
```

**Sessions, roles, dates and versions**

- Every lookup is scoped to the request's session: an incident belongs to the session that created it and is unknown (404) in any other. Evidence and determinations belong to their incident, and each audit entry records its request's session.
- `roles.PERMISSIONS`: Responder may read, create incidents, import evidence, tag evidence and create groups; DisclosureApprover may do everything; Board may only read.
- Today is `clock.today(session)`, the UTC date of the session's `test_now`. The registrant type is `session.registrant_type`. Neither comes from config or the real date.
- New incidents start at `version: 1`. A determination, successful transition, recorded filing and joining a group each add 1; import and tagging leave it unchanged. Bodies that carry `version` must send an integer ≥ 1 (a 400 otherwise). After the rest of the body, a version older than the stored one is a 409 `STALE_VERSION` whose message says to reload (REQ-21); the current version, or a newer one, is accepted.

**Validation**

- Errors name a path-style `field`: `title`, `items[3].detected_at`, `setup.test_now`, `elements[1]`. Unknown IDs inside a body, like `evidence_refs`, are 400s on that field; only IDs in the path are 404s, except a group's `incident_ids` (see Groups).
- `require_object` rejects a body that isn't a JSON object (a body that isn't JSON arrives as `None`).
- `require_string` rejects missing, non-string and blank (whitespace-only) values, and NUL characters because PostgreSQL text cannot store them.
- `parse_date` accepts only a real `YYYY-MM-DD`; `parse_date_time` accepts only RFC 3339 with seconds and a `Z` or `±HH:MM` offset (lowercase `t` and `z` included), returned in UTC.
- `parse_integer` accepts a whole-number float such as `1.0` and rejects booleans. Pass `maximum=control.INTEGER_MAX` for a value stored in an `Integer` column, so a value too large to store is a 400, not a failed insert.

## Shared helpers

- `incidents.load_incident(tx, incident_id, *, session_id, for_update=False)` loads the path incident or raises `NOT_FOUND`, treating another session's incident as unknown. `for_update=True` locks the row; transition and filing operations use it, so two concurrent requests can't both pass the version and state checks or bump `version` from the same value: the second waits, then sees the first one's version. Determination loads the incident without the lock, then locks it and any group members through `groups.lock_with_group` (see Groups).
- `incidents.require_current_version(incident, version)` raises 409 `STALE_VERSION` when `version` is older than `incident.version`, with a message naming both versions and saying to reload; equal or newer passes. Only an older version is stale.
- `evidence.load_evidence(tx, incident_id, evidence_id, *, for_update=False)` loads evidence named in the path, after its incident, or raises `NOT_FOUND`; evidence of another incident counts as unknown. `for_update=True` locks the row, which the app role's UPDATE grant on `impact_categories` allows; tagging uses it.
- `drafts.load_draft(tx, draft_id, *, session_id, for_update=False)` loads the draft named in the path, joined to its incident, or raises `NOT_FOUND`; a draft of another session's incident counts as unknown. `for_update=True` locks only the draft row, which the app role's UPDATE grant on the acceptance columns allows; acceptance uses it.
- `incidents.incident_to_dict(tx, incident)` builds a stored Incident (JSON-ready: dates and timestamps as ISO-8601 strings, enums as values). `incidents_to_dicts(tx, incidents)` reads their determinations and evidence together through outer joins, then their filings separately, in two queries for any nonempty batch (none for an empty batch). Each determination is returned only beside its first evidence item (or the empty evidence row), so its evidence references are not repeated for every item; filings stay separate so two collections cannot multiply the returned rows. Both use `_incident_dict`, which also formats a newly created incident directly with empty related data, avoiding reads of tables that cannot contain that new ID yet. `evidence_to_dict`, `determination_to_dict` and `filing_to_dict` build the parts; `raw_item` is never returned.
- An Incident returns its stored `due_date` as YYYY-MM-DD or null, with `flags` computed on read (see Flags) and saved `filings` ordered oldest first by their internal `seq`. Its `evidence` is ordered by `imported_at`, then `evidence_id`; items from one import share an `imported_at` and their IDs are random, so they don't come back in the order they were sent.
- `workflow.audit_entry_to_dict(entry)` builds an audit entry (without `seq` or `session_id`) for the audit list and the snapshot.

## Draft preparation and validation (`drafts.py`; REQ-08, REQ-15, REQ-16)

- `load_draft_context(incident_id, *, role, session_id)` checks session, role, scoped incident, then state. UnderAssessment and DeterminedNotMaterial return `NOT_MATERIAL`; other ineligible states return `INVALID_TRANSITION`. Eligible states are DeterminedMaterial, DisclosureDelayed and AmendmentPending.
- The loader returns the incident ID, title, discovery date, state, stored form type, session LLM URL and the incident's normalized evidence. The transaction closes before the caller uses those inputs. No incident, filing or audit record changes.
- `validate_draft_elements(elements, *, evidence_ids)` checks the provider's output against the context's evidence IDs: exactly the four elements, each exactly `text`, `citations` and `sensitive_flags`; text of at most `MAX_TEXT_LENGTH` (10,000) characters, which also bounds `scan_sensitive`'s time; drafted text with at least one citation, each one of this incident's evidence IDs; the exact placeholder `Not yet determined` with empty citations and flags; each flag an object with string `excerpt` and `reason`. Invalid output raises a field-specific `TracerError` without mutating the input, which `request_draft` turns into a 503. The validator checks citation ownership, while reviewers check whether the prose is supported.

### Missing-information normalization (`drafts.py`, `llm.py`)

- The provider prompt distinguishes evidence that merely says impact is unknown from known partial impact; known operational impact belongs in the impact element even if financial loss is unknown.
- `_generate` first calls `validate_draft_elements(..., before_normalization=True)` to check shape, flags and ownership of any supplied citations while allowing uncited text, then calls `normalize_missing_information` and the full validator. Uncited known facts still fail the final check. Invalid references cannot be hidden by normalization. Recognized full uncertainty-only clauses become exactly `Not yet determined` with empty citations and flags. The helper copies elements and leaves the provider response unchanged.
- Recognition uses bounded, full-clause patterns for unqualified or qualified impact, unknown extent/count subjects and whether-statements, with common unknown/undetermined verb forms; empty punctuation clauses are ignored. Patterns encode grammatical forms rather than evaluation sentences. Mixed factual/unknown prose and unrecognized formulations are preserved. This is not a general semantic-support checker; broader evidence support, omissions and raw model compliance still require evaluation.

## Draft requests (`drafts.py`, `llm.py`; REQ-15, REQ-16, REQ-17, REQ-20)

`request_draft` (DisclosureApprover only) stores a Proposed advisory draft of the incident's required form. The request has no body. It writes no audit entry, and the incident's state and version are unchanged. Unlike other operations, it runs in two transactions with the LLM call between them, so no connection or lock is held while the model runs.

1. `load_draft_context`: session 404, role 403, incident 404, state 409, all before any LLM call, so a 503 never hides a client error.
2. With no evidence, every element is `Not yet determined` and the LLM isn't called. Otherwise `llm.draft_elements(context, timeout=...)` asks the session's `llm_base_url`, with what's left of `llm.TIMEOUT_SECONDS` since the request began, so the read in step 1 counts against the same deadline; then `validate_draft_elements` checks the reply before and after missing-information normalization (above).
3. A `ProviderError` or a validation `TracerError` becomes 503 `DRAFTING_UNAVAILABLE`, message `Drafting unavailable`, with nothing written. The cause is logged as a warning and never put in the response. A Gemini 429 containing a `google.rpc.QuotaFailure` violation whose `quotaId` contains `PerDay` adds a fixed user-facing `detail` (the provider error may be an object or a root array of error objects): the daily AI drafting limit has been reached and the caller should try after its reset. The HTTP status, error code and message stay the same. Other 429s keep the generic failure; no local counter, retry, or daily-limit estimate is used.
4. `scan_sensitive(text, model_flags)` sets each element's `sensitive_flags` (REQ-17): first the model's flags whose excerpt appears verbatim in the text, then every match of the deterministic patterns in text order, skipping an excerpt already flagged. The patterns and their reasons: CVE IDs (`CVE`), IPv4 and IPv6 addresses (`IP address`; IPv6 confirmed by `ipaddress`), dotted hostnames of at most 126 labels before the last, more than a DNS name can hold, so a long dotted run isn't rescanned from every label (`hostname`), except names whose last label is a common file extension in `_FILE_EXTENSIONS` (`README.txt`, `payroll.xlsx.locked`), "unpatched", optionally followed within 40 characters by system, server, host, device or software (`unpatched system`), and "firewall rule(s)" (`firewall rule`). The placeholder gets none.
5. A new transaction locks the incident with `load_incident(..., for_update=True)` and checks the state again (the same 409s as step 1). If its state or `required_form` changed since step 1, even to another state that allows drafting, it's a 409 `INVALID_TRANSITION` saying to request a new draft. Then it inserts the `Draft` (`form_type` = `required_form`, status Proposed) and returns `draft_to_dict` (201 over HTTP).

`llm.draft_elements` makes one OpenAI-compatible call:

- It POSTs to `{llm_base_url}/chat/completions` (a trailing slash on the base URL is dropped) with `SYSTEM_PROMPT`, a user message holding the incident's title and form type and each evidence item's `evidence_id`, `source`, `summary`, `observed_at` and `impact_categories` as JSON, `response_format: {"type": "json_object"}` and `temperature: 0`. `model` is sent only when `LLM_MODEL` is set.
- `Authorization: Bearer <LLM_API_KEY>` is sent only when the key is set and the session's base URL is `LLM_TRUSTED_BASE_URL`: the same scheme, case-insensitive host, port (80/443 defaults) and path (a trailing slash ignored). Any tester can set `llm_base_url`, so the key goes nowhere else, not even to another path on the trusted server.
- A host that is or ends in `.invalid` (the session default `https://llm.invalid/v1` when `LLM_TRUSTED_BASE_URL` is unset) raises `ProviderError` without any request (RFC 6761), and so does a base URL with a query or fragment (`?` or `#`), since the appended path would land after it.
- The call runs with `httpx2.AsyncClient` on its own event loop (`asyncio.run`), so it must be called from a thread without one, as every service is. `asyncio.timeout(timeout)` bounds the whole call. `timeout` defaults to `TIMEOUT_SECONDS` (59 s), which `request_draft` treats as the budget for the whole request, so the 503 arrives inside the spec's 60 s and AC-21's 60 s ± 2 s; with no time left, it raises `ProviderError` without a request. httpx2's own timeouts bound only each operation, which a provider sending a byte at a time never trips. At the deadline the request is cancelled and its response and connection closed, so nothing keeps running after the 503.
- `DailyQuotaExceeded`, a `ProviderError`, identifies only an explicit daily quota in the bounded, uncompressed 429 body; malformed or unfamiliar error bodies are ordinary provider failures. `ProviderError` covers any httpx2 error, a non-2xx status (redirects aren't followed), a `Content-Encoding` other than identity (requests send `Accept-Encoding: identity`, so the size limit counts bytes as received, not after httpx2 expands them), a body over `MAX_RESPONSE_BYTES` (1,000,000), a body without a string `choices[0].message.content`, and content that isn't a JSON object. JSON nested too deeply to parse (`RecursionError`) counts as either. Content wrapped in one Markdown code fence (```` ``` ```` or ```` ```json ````, in any case) is unwrapped by `_unfence`, which uses plain string checks so its time stays in step with the length. The shape of the parsed object is left to `validate_draft_elements`.
- Tests set `TRANSPORT` to an `httpx2.MockTransport`, whose handler may be async; `None` uses the network.

## Draft acceptance (`drafts.py`; REQ-22)

`accept_draft` (DisclosureApprover only) marks a stored draft Accepted. The request has no body, and the incident, its `version` and the draft's text are left as they are.

- After the session and role, it loads the path's draft with `load_draft(..., for_update=True)`, so of two concurrent acceptances the second waits, then finds the draft accepted.
- An Accepted draft is a 409 `CONFLICT` with nothing changed. The incident's state isn't checked.
- It sets `status` to Accepted, `accepted_by` to the user and `accepted_at` to server time, and writes one `accept_draft` audit entry (`target_id` = the draft's incident, `before: {draft_id, status, accepted_by, accepted_at}` with the last two null, `after` the same fields as stored).
- It returns the Draft from `draft_to_dict` (200 over HTTP): `{draft_id, incident_id, form_type, elements, advisory: true, status, accepted_by, accepted_at}`.

## Filing request validation (`filings.py`; REQ-12, REQ-13, REQ-19)

- `validate_filing_request(body, *, today, determination_date, required_form)` checks an object and returns parsed fields without database access or changes to the input. The caller supplies the session date and the incident's determination date and required form; either incident value may be null. It performs no session, role, state or stale-version check.
- Checks run in this order: allowed filing form (`8-K Item 1.05`, `6-K`, `8-K/A`), filing date (real date, not after today or before a supplied determination date), accession number (10 ASCII digits, hyphen, 2 digits, hyphen, 6 digits), integer version at least 1, unavailable elements, home-disclosure date, then matching a supplied required form.
- `unavailable_elements` defaults to an empty list; sent values must be arrays of unique `nature`, `scope`, `timing` or `impact` names. Invalid items name their index. The result contains a separate list.
- `home_disclosure_date` is required for `6-K` and checked whenever sent: a real date no later than today. Otherwise its result is null. Returned dates are Python dates, `form_type` is a `FormType`, and `version` is an integer. Unknown request fields are ignored.

## Filing recording (`filings.py`; REQ-12, REQ-13, REQ-14, REQ-22)

- `record_filing` (DisclosureApprover only) follows the common error order, locks the incident row, and calls the validation helper with the session date and stored determination and required form. Then a stale `version` is 409 `STALE_VERSION`.
- After the version check, only DeterminedMaterial, DisclosureDelayed and AmendmentPending allow filing; other states return 409 `INVALID_TRANSITION` with no change. Resending a filing with the version it was sent with is therefore a `STALE_VERSION`, and with the new version an `INVALID_TRANSITION`.
- It appends a `Filing` with the parsed fields and real recording timestamp, sets DisclosureRecorded and adds 1 to the incident version. Determination, required form and due date are preserved. No EDGAR submission is performed.
- It writes one `record_filing` audit entry in the same transaction: `before: {state, version}`, `after: {state, version, filing}`. `filing` uses the public Filing schema, including nullable home-disclosure date, without internal `seq` or incident ID. Any failure rolls back the filing, incident change and audit together.
- Returns the full Incident, including all saved filings. The API returns 201; single reads and snapshots use the same formatter.

## Test control (`control.py`; TEST-01, TEST-02, TEST-06, TEST-07)

These take no identity headers or role and write no audit entries or project records. They raise `TracerError` like the rest, and the API layer turns it into `{message, source: "system"}` (see `api/AGENTS.md`).

- Each setting's value is checked by one function in `_CHECKS`, which setup and the settings update share, so both accept the same values: `test_now` (date-time), `registrant_type` (Domestic or FPI), `at_risk_threshold_days` (integer from 1 to `INTEGER_MAX`, 2,147,483,647) and `llm_base_url` (an absolute URI: a scheme, a colon, then something without whitespace, and valid under RFC 3986 by `rfc3986-validator`, so a malformed escape such as `%ZZ`, a character RFC 3986 doesn't allow, or a second `#` is a 400).
- `setup_session(body)` (`POST /test/setup`) checks the whole body before opening a transaction, so its 400s need no database:
  - `session_id` must be a non-blank string, and `setup` an object.
  - `setup` may hold only the four settings; any other key or a bad value is a 400 on `setup.<key>`. Unknown keys are checked first, then values in the order above.
  - A missing setting takes `default_settings()`: `test_now` 2026-10-05T15:00:00Z, Domestic and 7 from `DEFAULTS`, and for `llm_base_url` the deployment's configured LLM, `LLM_TRUSTED_BASE_URL`, read at each setup. Unset, it's `DEFAULTS`' `https://llm.invalid/v1`, so drafting answers 503.
  - It stores the session and returns `{session_id}`. An ID already in use is `CONFLICT` (409), including one stored by a concurrent setup after the existence check, caught on flush.
- `coverage_report(session_id)` (`GET /test/report?session_id=`) rejects a missing or blank `session_id` (400) before touching the database, then 404s an unknown session. In the same transaction it returns `{session_id, coverage: {code}}`, `code` from `code_coverage.measure`: the measured source lines the session's project calls have run since setup, out of all of them, with `basis` = `code_coverage.BASIS` (`app/AGENTS.md`, "Code coverage"). A new session reports 0 covered. Reading it changes no measurement.
- `update_settings(session_id, body)` (`PATCH /test/sessions/{session_id}/settings`) changes an existing session's `MUTABLE_SETTINGS` (`test_now`, `at_risk_threshold_days`, `llm_base_url`). It checks the whole request before opening a transaction, so its 400s need no database and come before the 404:
  - A missing or blank `session_id` is a 400, as in `coverage_report`; a body that isn't an object is a 400 with no field.
  - Each key in body order: `registrant_type` is a 400 on `registrant_type` saying it's fixed for the session and can't be changed, whatever its value; any other key outside `MUTABLE_SETTINGS` is a 400 on that key ("Unknown setting '<key>'"). Then each value sent, in `MUTABLE_SETTINGS` order, through `_CHECKS`: a bad one is a 400 on `<key>`.
  - A setting left out keeps its value, so `{}` changes nothing and returns the settings as stored.
  - In one transaction it loads the session with `load_session(..., for_update=True)` (unknown, or an ID with NUL, → 404), sets the changed attributes and returns `run_to_dict(session)` (200). The ORM's UPDATE names only the attributes set, which are the columns the app role may update (see `scripts/AGENTS.md`); `{}` issues no UPDATE. Any error leaves the session as it was.
  - Every later date rule in the session uses the new `test_now` through `clock.today(session)`.
- `snapshot(run_id)` (`GET /test/report/{run_id}`) returns `{run, incidents, groups, audit}`: the session's TestRun from `run_to_dict` (`run_id` is the session ID, `implemented_optional` lists `IMPLEMENTED_OPTIONAL`: `["REQ-04", "REQ-05", "REQ-09", "REQ-17", "REQ-18", "REQ-20", "REQ-21"]`, groups under Groups, the tags under Evidence tags, the at-risk flag under Flags, sensitive flags and the drafting 503 under Draft requests, voluntary Item 8.01 under Materiality determination and the stale-version check under "Sessions, roles, dates and versions"), its incidents as full Incidents ordered by `incident_id` (random, not creation order), its groups from `groups.groups_to_dicts`, and its audit entries ordered by `seq`. Unknown session → 404. It runs as a read-only REPEATABLE READ transaction, the only one that isn't READ COMMITTED, so all its reads see one committed state: a request committing meanwhile shows in all of the report or none of it.

## Incidents (`incidents.py`; REQ-01, REQ-22)

- `create_incident` (Responder, DisclosureApprover) checks `title` (`require_string`), then `discovery_date` (a date not after today; equal to today passes). It inserts the incident in the request's session with `state: UnderAssessment`, `required_form`, `due_date` and `group_id` null and `version: 1`, writes a `create_incident` audit entry (`before: null`, `after: {state, title, discovery_date, version}`) and returns the full Incident.
- `get_incident` (all roles) returns the full Incident. It retains the loaded test session while formatting the response, so SQLAlchemy's weak identity map does not cause a second session lookup.

## Evidence import (`evidence.py`; REQ-02, REQ-03)

`import_evidence` (Responder, DisclosureApprover) takes one batch of ticketing or SIEM items; one bad item rejects the whole batch. It works in every state, Closed included, and never changes `version`.

- It checks `source` (ticketing or siem), then `items` (a non-empty array), then each item in order: an object (`items[i]`), then its fields in a fixed order (ticketing: `ticket_id`, `summary`, `created_at`; SIEM: `alert_id`, `rule_name`, `severity` ∈ low/medium/high/critical, `detected_at`).
- It then rejects the other source's keys listed in `_FOREIGN_KEYS` (`items[i].<key>`): ticketing rejects `alert_id`, `rule_name`, `severity` and `detected_at`; SIEM rejects `ticket_id` and `created_at`. Other extra keys, including `summary` on a SIEM item, are kept in `raw_item`.
- Each item becomes an evidence row: `source_ref` from `ticket_id`/`alert_id`, `summary` from `summary`/`rule_name`, `observed_at` from `created_at`/`detected_at`, `imported_by` from the user, `impact_categories: []`, `raw_item` as sent, and one `imported_at` (real server time) shared by the batch.
- It writes one `import_evidence` audit entry per request (`target_id` = incident ID, `before: null`, `after: {source, evidence_ids}`) and returns `{"evidence": [...]}` in input order.

## Evidence tags (`evidence.py`; REQ-05, REQ-22)

`tag_evidence` (Responder, DisclosureApprover) replaces one evidence item's `impact_categories`. It works in every state, Closed included, never changes `version`, and takes no `version` in its body.

- After the incident, it loads the path's evidence with `load_evidence(..., for_update=True)`, so a concurrent tag of the same item waits and each audit entry's `before` is what that request replaced.
- It checks `impact_categories`: missing or not an array is a 400 on `impact_categories`; each entry must be an `ImpactCategory` value (operational, financial, legal_regulatory, reputational, data_compromised; case-sensitive) and not repeat an earlier one, else a 400 on `impact_categories[i]` (AC-05's "misc" included). An empty array clears the tags. Other body keys are ignored.
- It stores the categories in the order sent, changes no other column, writes one `tag_evidence` audit entry (`target_id` = incident ID, `before: {evidence_id, impact_categories}`, `after: {evidence_id, impact_categories}`) and returns the EvidenceItem (200 over HTTP). Every successful request writes an entry, even one that sends the stored categories again.

## Groups (`groups.py`; REQ-04, REQ-22)

`create_group` (Responder, DisclosureApprover) links incidents of the request's session into a new group. It has no path IDs and no `version` in its body.

- It checks `incident_ids`: missing, not an array, or fewer than two entries is a 400 on `incident_ids`; each entry must be a non-blank string without NUL and not repeat an earlier one (so an incident can't be linked to itself), else a 400 on `incident_ids[i]`. Other body keys are ignored.
- It then locks the named incidents in `incident_id` order. An ID that isn't an incident of this session is a 404 `NOT_FOUND` with `field` set to `incident_ids[i]`, the first in body order, since the spec's NOT_FOUND covers unknown incidents. Every entry's shape is checked before any ID is looked up. After that, a member already in a group or not UnderAssessment is a 409 `CONFLICT` with nothing changed, so linking grouped incidents again changes nothing.
- It inserts an `IncidentGroup`, sets each member's `group_id`, adds 1 to its `version`, and writes one `create_group` audit entry per member (`target_id` = that member, `before: {group_id: null, version}`, `after: {group_id, incident_ids, version}`).
- It returns the Group, `{group_id, incident_ids}`, with members ordered by `incident_id` (201 over HTTP). No operation changes a group's members after that.
- `lock_with_group(tx, incident)` locks an incident loaded without a lock, and every member of its group, in `incident_id` order, the order `create_group` locks in, so two requests on members of one group wait for each other instead of deadlocking. It returns the members in that order, or the incident alone when it isn't grouped. An incident grouped between the load and the lock raises `GroupedMeanwhile` instead, before anything is written: waiting for the other members while holding its lock could deadlock, so the caller rolls back and runs again, and the second run finds the group on its first read. A `group_id` is set only once, so that can't happen twice.
- `groups_to_dicts(tx, session_id)` returns the session's groups for the snapshot, ordered by `group_id`, with members by `incident_id`. It reads groups and members in one statement, so a group created meanwhile is either listed with all its members or not at all, and a group with no members is still listed.

## Materiality determination (`workflow.py`; REQ-04, REQ-07, REQ-08, REQ-18)

`record_determination` (DisclosureApprover only) is the only code that writes a materiality value. On a grouped incident it applies the same determination to every member of the group, which it locks through `groups.lock_with_group` before reading the body. On `GroupedMeanwhile` it runs its whole transaction once more.

- It checks, in order: `decision` (Material or NotMaterial); `determination_date` (a date, then on or after `discovery_date`, the latest member's for a group, and not after today, both ends included, then, for a Domestic Material determination, a due date the holiday calendar can compute; see Deadline calendar); `rationale` (`require_string`); `evidence_refs` (a non-empty array of unique, non-blank strings without NUL, then every ID must belong to this incident, or, for a grouped incident, to any member of its group, both on `evidence_refs`); `version`; then `voluntary_disclosure`, false when omitted: a non-boolean (`null` included) is a 400, and `true` with Material is a 400, since it's valid only with NotMaterial.
- After those, a stale `version` of the path incident is 409 `STALE_VERSION`, then a state other than UnderAssessment on any member is 409 `INVALID_TRANSITION`. A second determination is a 409 either way: `STALE_VERSION` with the version the first one replaced, `INVALID_TRANSITION` with the current one. The same holds for a request on another member of the same group, since the first one changed every member.
- Material sets `DeterminedMaterial` and `required_form` from the session: `8-K Item 1.05` for Domestic, `6-K` for FPI. NotMaterial sets `DeterminedNotMaterial` and `required_form: null`, or `8-K Item 8.01` with `voluntary_disclosure: true` for either registrant type (REQ-18).
- Domestic Material sets `due_date` to four business days after `determination_date`; FPI and NotMaterial, voluntary or not, set it to null.
- For each member (the incident alone when it isn't grouped) it stores the determination with `voluntary_disclosure` as sent (false when omitted), `recorded_by` = the user and `recorded_at` = server time, sets the state, form and due date above, adds 1 to its `version` and writes a `record_determination` audit entry (`target_id` = that member, `before: {state, determination: null, version}`, `after: {state, determination: {decision, determination_date}, required_form, due_date, version}`). Every member stores the same determination, including `evidence_refs`, which may name any member's evidence. It returns the path incident's full Incident.

## Flags (`flags.py`; REQ-09)

`incident_flags` computes an Incident's `flags` on every read, from the session's `test_now`; nothing is stored, so moving the clock changes them with no write and no `version` change.

- `at_risk`: the incident is UnderAssessment and more than `at_risk_threshold_days` have passed since 00:00 UTC on `discovery_date`. Exactly the threshold isn't at risk. A determination clears it by leaving UnderAssessment.
- Due-date flags apply only with a `due_date`, in any state, DisclosureDelayed included:
  1. A filing whose `form_type` is the current `required_form` means no flag. An AmendmentPending incident never counts as filed, so an earlier 8-K/A filing doesn't clear a later amendment.
  2. Today after `due_date` is `overdue`.
  3. At most one business day after today, through `due_date`, is `warning`, so the due date itself is a `warning`.
- The count walks back from `due_date` and stops at its second business day, so a session clock outside the holiday calendar's range can't raise `OverflowError` on a read.
- `at_risk` comes before a due-date flag in the array.

## Deadline calendar (`deadlines.py`)

- Business days are Monday through Friday excluding U.S. federal holidays from the `holidays` library's `UnitedStates` calendar with `observed=True` and no state subdivision. Each cached year includes the following year's holidays before filtering, so New Year's Day observed in December is retained. Holiday dates and historical rules come from the library.
- `add_business_days(start, days=4)` excludes the start date, including a weekend or holiday start. Zero days returns the start unchanged. Calendar calculations do not depend on real time or session settings.
- Calendar years must be within the library's `start_year` and `end_year` (`MIN_CALENDAR_YEAR` and `MAX_CALENDAR_YEAR`). Unsupported starts, direct calendar queries and deadlines crossing the range raise `OverflowError`, which determination turns into a 400 on `determination_date` and amendment transition turns into a 400 on `info_available_date`. Both precede the version and state checks; the determination error also precedes its `voluntary_disclosure` check. The final supported year's calendar retains next New Year's observed holiday without requesting an unsupported year.
- `disclosure_due_date(required_form, start)` returns four business days after start for `8-K Item 1.05` and `8-K/A`, and null for other forms.

## State transitions (`workflow.py`; REQ-06)

`transition_incident` (DisclosureApprover only) applies only the pairs in `ALLOWED_TRANSITIONS`:

| From | To |
| --- | --- |
| DeterminedMaterial | DisclosureDelayed |
| DisclosureDelayed | DeterminedMaterial |
| DeterminedNotMaterial | Closed |
| DisclosureRecorded | AmendmentPending |
| DisclosureRecorded | Closed |

- It checks `to` (a `State` name: a non-string or unknown name is a 400 on `to`), then `version`, then `info_available_date` (a date not after today) and `elements` (a non-empty array, else a 400 on `elements`; each entry one of `DRAFT_ELEMENTS` (nature, scope, timing, impact) and not repeated, else a 400 on `elements[i]`).
- `info_available_date` and `elements` are required when `to` is AmendmentPending and checked whenever they're sent for any other target.
- For AmendmentPending, the latest filing is the one with the highest `seq`. When a filing exists, every requested element must be in its `unavailable_elements`; otherwise 400 on `elements[i]`, before the state check. A recorded filing is required to start an amendment; an incident with none returns 409 `INVALID_TRANSITION` after the body, version and state checks.
- A Domestic amendment requires `8-K/A`, due four business days after `info_available_date`; an FPI amendment requires `6-K` with a null due date. The existing calendar helper computes the deadline. A deadline outside its range is a 400 on `info_available_date`, before the version and state checks. The availability date has no lower-bound check against earlier filing dates.
- After the body, a stale `version` is 409 `STALE_VERSION`; then any pair not in the table is 409 `INVALID_TRANSITION` with nothing changed. Determination and filing operations perform their own state changes; a direct transition never enters DisclosureRecorded. Closed has no outgoing transition.
- On success it sets `state`, adds 1 to `version`, writes a `transition` audit entry and returns the full Incident. Ordinary transitions preserve the determination, form and deadline and use `before: {state, version}`, `after: {state, version}`. Amendment requests also change form/deadline: both audit snapshots include `required_form` and `due_date`, and `after` also records `info_available_date` and the requested `elements`. Existing filings and determinations are never modified.

## Audit trail (`workflow.py`; REQ-22)

- Every successful create, import request, tag, transition, filing and draft acceptance writes exactly one audit entry through `app/audit.py`, in the same transaction; a determination writes one per incident it determines, and a new group one per member. Draft requests, rejected requests and GETs write none.
- `list_audit_entries` (all roles) returns `{"entries": [...]}`: every entry whose `target_id` is the incident, import entries included, oldest first by `seq`.
- Entries are never updated or deleted: no code path does, the audit routes' PUT, PATCH and DELETE return 405 (below), and the app role has only INSERT and SELECT on `audit_entries` (see `scripts/AGENTS.md`).

## 405 operations (`placeholders.py`)

Each runs steps 1 to 3 (session, role, path IDs) in one transaction, then raises; it writes nothing and never reads the body, so a 405 never hides another error. `refuse_change` always checks `Operation.REPLACE_OR_DELETE` and raises 405 `METHOD_NOT_ALLOWED`.

| Operation | Function and `Operation` | Roles that pass | Path IDs looked up | Result |
| --- | --- | --- | --- | --- |
| `PUT`, `DELETE /incidents/{id}` | `refuse_change`, `REPLACE_OR_DELETE` | DisclosureApprover | incident | 405 |
| `DELETE /incidents/{id}/evidence/{evidence_id}` | `refuse_change`, `REPLACE_OR_DELETE` | DisclosureApprover | incident, evidence | 405 |
| `PUT`, `PATCH`, `DELETE /incidents/{id}/audit` | `refuse_change`, `REPLACE_OR_DELETE` | DisclosureApprover | incident | 405 |

## Rules

- Services take the raw request body and do all body validation themselves. A 400 must come after the 404 checks, so the API layer must not reject a body before the service runs.
- Materiality is written only in `workflow.record_determination` (AC-09).
- Keep the allowed pairs in `ALLOWED_TRANSITIONS`; `transition_incident` checks only that set.
- An operation that ends in 405 goes in `placeholders.py`.
- Don't name a service function with a leading `test`: pytest would collect it from any test file that imports it. The snapshot's TestRun builder is `control.run_to_dict` for that reason.
