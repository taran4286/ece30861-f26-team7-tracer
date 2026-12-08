from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app.db import get_engine, transaction
from app.errors import ErrorCode, TracerError
from app.models import AuditAction, Decision, Determination, Filing, FormType, Incident, State, TestSession
from app.services import incidents
from app.services.incidents import create_incident, get_incident
from app.services.evidence import import_evidence
from tests.helpers import (
    APPROVER,
    BOARD,
    RESPONDER,
    SESSION_ID,
    TODAY,
    audit_entries,
    in_session,
    new_session,
    table_counts,
    ticket,
)

pytestmark = pytest.mark.usefixtures("default_session")


@pytest.fixture
def statements():
    """Count statements issued by an operation, excluding connection-pool housekeeping."""
    sent = []
    engine = get_engine()

    def record(conn, cursor, statement, parameters, context, many):
        sent.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_create_avoids_reads_of_empty_related_tables(statements):
    created = create_incident({"title": "Old discovery", "discovery_date": "2026-09-01"},
                              **RESPONDER)
    # Only the session lookup and the incident/audit inserts are needed. A newly allocated
    # incident cannot already have a determination, evidence or filings.
    assert len(statements) <= 3
    assert created["flags"] == ["at_risk"]
    assert get_incident(created["incident_id"], **BOARD) == created
    assert len(audit_entries(created["incident_id"])) == 1


def test_get_reuses_the_session_loaded_for_authorization(incident, statements):
    assert get_incident(incident["incident_id"], **BOARD) == incident
    # One session, one incident and two related-data reads, with no second session lookup.
    assert len(statements) <= 4


def test_batch_formatter_preserves_missing_relations_order_and_separate_collections(statements, monkeypatch):
    # Exercise empty, determination-only, evidence-only and fully populated incidents.
    created = [create_incident({"title": str(n), "discovery_date": "2026-10-01"},
                               **RESPONDER) for n in range(4)]
    evidence = {}
    for n in (2, 3):
        evidence[n] = import_evidence(created[n]["incident_id"],
                                     {"source": "ticketing", "items": [ticket(1), ticket(2)]},
                                     **RESPONDER)["evidence"]
    stamp = datetime(2026, 10, 2, tzinfo=UTC)
    with transaction() as tx:
        for n in (1, 3):
            incident = tx.get(Incident, created[n]["incident_id"])
            incident.state = State.DETERMINED_MATERIAL
            incident.required_form = FormType.FORM_8K_ITEM_105
            tx.add(Determination(
                incident_id=incident.incident_id, decision=Decision.MATERIAL,
                determination_date=TODAY, rationale="Stored assessment", evidence_refs=[],
                voluntary_disclosure=False, recorded_by="reviewer", recorded_at=stamp,
            ))
        for n in (0, 1):
            tx.add(Filing(
                incident_id=created[3]["incident_id"], form_type=FormType.FORM_8K_ITEM_105,
                filing_date=TODAY, accession_number=f"accession-{n}", unavailable_elements=[],
                home_disclosure_date=None, recorded_by="reviewer", recorded_at=stamp,
            ))
    ids = [item["incident_id"] for item in reversed(created)]
    with transaction() as tx:
        # The operation already loaded its session and incidents before formatting.
        session = tx.get(TestSession, SESSION_ID)
        rows = [tx.get(Incident, incident_id) for incident_id in ids]
        selected = []
        execute = tx.execute

        def capture(*args, **kwargs):
            records = execute(*args, **kwargs).all()
            selected.extend(records)
            return records

        monkeypatch.setattr(tx, "execute", capture)
        statements.clear()
        result = incidents.incidents_to_dicts(tx, rows)
        assert len(statements) == 2
        # Even a long evidence_refs value travels once per determination, rather
        # than once per evidence item. Filings never multiply these rows either.
        assert len(selected) == 6  # One per evidence item, or one for an empty incident.
        assert sum(determination is not None for _, determination, _ in selected) == 2
        assert session.session_id == SESSION_ID  # Keep the authorization row alive.
    assert [item["incident_id"] for item in result] == ids
    full, evidence_only, determination_only, empty = result
    assert full["determination"]["rationale"] == "Stored assessment"
    assert determination_only["determination"]["rationale"] == "Stored assessment"
    assert determination_only["evidence"] == []
    assert evidence_only["determination"] is None
    for item, n in ((full, 3), (evidence_only, 2)):
        assert item["evidence"] == sorted(evidence[n], key=lambda e: (e["imported_at"], e["evidence_id"]))
    assert [filing["accession_number"] for filing in full["filings"]] == ["accession-0", "accession-1"]
    assert (empty["determination"], empty["evidence"], empty["filings"]) == (None, [], [])
    assert evidence_only["filings"] == determination_only["filings"] == []


def test_empty_batch_formatter_reads_no_related_tables(statements):
    with transaction() as tx:
        statements.clear()
        assert incidents.incidents_to_dicts(tx, []) == []
        assert statements == []


def test_create_rolls_back_if_audit_fails(monkeypatch):
    before = table_counts()
    real_audit = incidents.audit

    def fail_after_audit(*args, **kwargs):
        real_audit(*args, **kwargs)
        raise RuntimeError("audit failure")

    monkeypatch.setattr(incidents, "audit", fail_after_audit)
    with pytest.raises(RuntimeError, match="audit failure"):
        create_incident({"title": "Rolled back", "discovery_date": "2026-10-01"}, **RESPONDER)
    assert table_counts() == before


def _rejected(body, code=ErrorCode.VALIDATION_ERROR, field=None, who=RESPONDER):
    before = table_counts()
    with pytest.raises(TracerError) as err:
        create_incident(body, **who)
    assert err.value.code == code
    assert err.value.field == field
    assert table_counts() == before


def test_new_incident_has_defaults(incident):
    assert incident["incident_id"].startswith("inc_")
    assert incident == {
        "incident_id": incident["incident_id"],
        "title": "Ransomware",
        "discovery_date": "2026-10-01",
        "state": "UnderAssessment",
        "determination": None,
        "required_form": None,
        "due_date": None,
        "flags": [],
        "filings": [],
        "evidence": [],
        "group_id": None,
        "version": 1,
    }


def test_new_incident_belongs_to_the_session(incident):
    with transaction() as tx:
        assert tx.get(Incident, incident["incident_id"]).session_id == SESSION_ID


def test_get_returns_the_stored_incident_for_every_role(incident):
    for who in (RESPONDER, APPROVER, BOARD):
        assert get_incident(incident["incident_id"], **who) == incident


@pytest.mark.parametrize("incident_id", ["inc_missing", "inc\x00nul"])
def test_get_unknown_incident_is_not_found(incident_id):
    # PostgreSQL text can't hold NUL, so that ID is unknown without a query that would fail.
    with pytest.raises(TracerError) as err:
        get_incident(incident_id, **BOARD)
    assert err.value.code == ErrorCode.NOT_FOUND


def test_get_with_unknown_role_is_forbidden(incident):
    with pytest.raises(TracerError) as err:
        get_incident(incident["incident_id"], user_id="u", role="Auditor", session_id=SESSION_ID)
    assert err.value.code == ErrorCode.FORBIDDEN_ROLE


def test_another_sessions_incident_is_not_found(incident):
    other = new_session()
    with pytest.raises(TracerError) as err:
        get_incident(incident["incident_id"], **in_session(BOARD, other))
    assert err.value.code == ErrorCode.NOT_FOUND


def test_unknown_session_is_not_found_before_the_role():
    _rejected({}, code=ErrorCode.NOT_FOUND, who=in_session(BOARD, "pytest-missing"))
    with pytest.raises(TracerError) as err:
        get_incident("inc_missing", **in_session(BOARD, "pytest-missing"))
    assert err.value.code == ErrorCode.NOT_FOUND


def test_hundred_incidents_get_distinct_ids():
    ids = {
        create_incident({"title": f"Incident {n}", "discovery_date": "2026-10-01"}, **RESPONDER)[
            "incident_id"
        ]
        for n in range(100)
    }
    assert len(ids) == 100


@pytest.mark.parametrize(
    "body",
    [
        {"discovery_date": "2026-10-01"},
        {"title": "", "discovery_date": "2026-10-01"},
        {"title": "   ", "discovery_date": "2026-10-01"},
        {"title": None, "discovery_date": "2026-10-01"},
        {"title": 42, "discovery_date": "2026-10-01"},
    ],
)
def test_missing_or_empty_title_is_rejected(body):
    _rejected(body, field="title")


@pytest.mark.parametrize(
    "discovery_date",
    [None, "", "2026-02-30", "20261001", "2026-10-01T00:00:00Z", "01/10/2026", 20261001],
)
def test_missing_or_malformed_discovery_date_is_rejected(discovery_date):
    body = {"title": "Phishing"}
    if discovery_date is not None:
        body["discovery_date"] = discovery_date
    _rejected(body, field="discovery_date")


def test_discovery_date_after_today_is_rejected():
    tomorrow = (TODAY + timedelta(days=1)).isoformat()
    _rejected({"title": "Phishing", "discovery_date": tomorrow}, field="discovery_date")


def test_discovery_date_equal_to_today_is_accepted():
    created = create_incident(
        {"title": "Phishing", "discovery_date": TODAY.isoformat()}, **APPROVER
    )
    assert created["discovery_date"] == TODAY.isoformat()


def test_today_is_the_date_of_the_sessions_test_now():
    # 23:30 at -04:00 is already 2027-01-11 in UTC.
    test_now = datetime.fromisoformat("2027-01-10T23:30:00-04:00")
    later = in_session(RESPONDER, new_session(test_now=test_now))
    body = {"title": "Phishing", "discovery_date": "2027-01-11"}
    assert create_incident(body, **later)["discovery_date"] == "2027-01-11"
    _rejected({**body, "discovery_date": "2027-01-12"}, field="discovery_date", who=later)
    # The default session's today is still 2026-10-05.
    _rejected(body, field="discovery_date")


def test_non_object_body_is_rejected():
    _rejected(["title", "discovery_date"], field=None)


def test_board_cannot_create_an_incident():
    _rejected(
        {"title": "Phishing", "discovery_date": "2026-10-01"},
        code=ErrorCode.FORBIDDEN_ROLE,
        who=BOARD,
    )


def test_forbidden_message_names_the_role():
    with pytest.raises(TracerError) as err:
        create_incident({"title": "Phishing", "discovery_date": "2026-10-01"}, **BOARD)
    assert err.value.message == "Role 'Board' is not allowed to create_incident"


def test_role_is_checked_before_the_body():
    _rejected({}, code=ErrorCode.FORBIDDEN_ROLE, who=BOARD)


def test_each_create_writes_one_audit_entry(incident):
    [entry] = audit_entries(incident["incident_id"])
    assert entry.action == AuditAction.CREATE_INCIDENT
    assert entry.session_id == SESSION_ID
    assert entry.user_id == RESPONDER["user_id"]
    assert entry.before is None
    assert entry.after == {
        "state": "UnderAssessment",
        "title": "Ransomware",
        "discovery_date": "2026-10-01",
        "version": 1,
    }
