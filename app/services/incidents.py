"""Create and get incidents (REQ-01, REQ-22), and the full Incident every operation returns."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.audit import audit
from app.clock import today
from app.db import transaction
from app.errors import ErrorCode, TracerError
from app.models import (
    AuditAction,
    Determination,
    Evidence,
    Filing,
    Incident,
    State,
    TestSession,
    new_id,
)
from app.roles import Operation, Role, require_role
from app.services.flags import incident_flags
from app.services.validation import invalid, parse_date, require_object, require_string
from app.sessions import load_session


def create_incident(
    body: Any, *, user_id: str, role: Role | str, session_id: str
) -> dict[str, Any]:
    """POST /incidents: a new incident in UnderAssessment at version 1."""
    with transaction() as tx:
        session = load_session(tx, session_id)
        require_role(role, Operation.CREATE_INCIDENT)
        body = require_object(body)
        title = require_string(body, "title", "title")
        discovery_date = parse_date(body.get("discovery_date"), "discovery_date")
        if discovery_date > today(session):
            raise invalid("discovery_date", "discovery_date must not be after today")

        incident = Incident(
            incident_id=new_id("inc"),
            session_id=session_id,
            title=title,
            discovery_date=discovery_date,
            state=State.UNDER_ASSESSMENT,
            required_form=None,
            due_date=None,
            group_id=None,
            version=1,
        )
        tx.add(incident)
        tx.flush()
        after = {
            "state": incident.state.value,
            "title": incident.title,
            "discovery_date": incident.discovery_date,
            "version": incident.version,
        }
        audit(
            tx, AuditAction.CREATE_INCIDENT, incident.incident_id, None, after,
            user_id=user_id, session_id=session_id,
        )
        # This new ID has no related rows yet. Use the shared formatter without three
        # empty-table reads; transaction() still commits the incident and audit together.
        return _incident_dict(incident, None, [], [], session)


def get_incident(
    incident_id: str, *, user_id: str, role: Role | str, session_id: str
) -> dict[str, Any]:
    """GET /incidents/{incident_id}: the full Incident, for every role."""
    with transaction() as tx:
        # Keep a strong reference: SQLAlchemy's identity map uses weak references, so
        # discarding this row would make the response formatter fetch it a second time.
        session = load_session(tx, session_id)
        require_role(role, Operation.READ)
        return incident_to_dict(tx, load_incident(tx, incident_id, session_id=session.session_id))


def load_incident(
    tx: Session, incident_id: str, *, session_id: str, for_update: bool = False
) -> Incident:
    """The incident named in the path, or NOT_FOUND; another session's incident counts as unknown."""
    # PostgreSQL text can't hold NUL, so no stored ID has one, and querying for it would fail.
    incident = None if "\x00" in incident_id else tx.get(
        Incident, incident_id, with_for_update=for_update
    )
    if incident is None or incident.session_id != session_id:
        raise TracerError(ErrorCode.NOT_FOUND, f"Incident {incident_id!r} not found")
    return incident


def require_current_version(incident: Incident, version: int) -> None:
    """REQ-21: reject a change based on an older version than the stored one.

    Only an older version is stale; the spec defines no error for a newer one.
    """
    if version < incident.version:
        raise TracerError(
            ErrorCode.STALE_VERSION,
            f"Incident {incident.incident_id} has changed since version {version} and is now at "
            f"version {incident.version}; reload it and try again",
        )


def incident_to_dict(tx: Session, incident: Incident) -> dict[str, Any]:
    """The full Incident schema, JSON-ready. Every operation that returns an Incident uses this."""
    [result] = incidents_to_dicts(tx, [incident])
    return result


def incidents_to_dicts(tx: Session, incidents: Sequence[Incident]) -> list[dict[str, Any]]:
    """Build incidents with two related-data reads, regardless of the incident count."""
    ids = [incident.incident_id for incident in incidents]
    if not ids:
        return []
    determinations: dict[str, Determination] = {}
    evidence: dict[str, list[Evidence]] = {incident_id: [] for incident_id in ids}
    # Return the determination only beside the first evidence item (or no evidence).
    # Otherwise its potentially long evidence_refs list would repeat for every item.
    evidence_rows = select(
        Evidence,
        func.row_number().over(
            partition_by=Evidence.incident_id,
            order_by=(Evidence.imported_at, Evidence.evidence_id),
        ).label("position"),
    ).where(Evidence.incident_id.in_(ids)).subquery()
    evidence_item = aliased(Evidence, evidence_rows)
    # Outer joins retain either kind of missing data. Filings stay separate: joining
    # two collections would multiply evidence by filings instead of saving work.
    for incident_id, determination, item in tx.execute(
        select(Incident.incident_id, Determination, evidence_item)
        .select_from(Incident)
        .outerjoin(evidence_item, evidence_item.incident_id == Incident.incident_id)
        .outerjoin(Determination, and_(
            Determination.incident_id == Incident.incident_id,
            or_(evidence_rows.c.position == 1, evidence_item.evidence_id.is_(None)),
        ))
        .where(Incident.incident_id.in_(ids))
        .order_by(evidence_item.imported_at, evidence_item.evidence_id)
    ):
        if determination is not None:
            determinations[incident_id] = determination
        if item is not None:
            evidence[incident_id].append(item)
    filings: dict[str, list[Filing]] = {incident_id: [] for incident_id in ids}
    for filing in tx.scalars(
        select(Filing).where(Filing.incident_id.in_(ids)).order_by(Filing.seq)
    ):
        filings[filing.incident_id].append(filing)
    return [
        _incident_dict(incident, determinations.get(incident.incident_id),
                       evidence[incident.incident_id], filings[incident.incident_id],
                       # Already loaded by the operation's load_session, so this runs no query.
                       tx.get(TestSession, incident.session_id))
        for incident in incidents
    ]


def _incident_dict(
    incident: Incident, determination: Determination | None, evidence: list[Evidence],
    filings: list[Filing], session: TestSession,
) -> dict[str, Any]:
    """Build the public incident response, including its stored deadline when present."""
    return {
        "incident_id": incident.incident_id,
        "title": incident.title,
        "discovery_date": incident.discovery_date.isoformat(),
        "state": incident.state.value,
        "determination": determination_to_dict(determination) if determination else None,
        "required_form": incident.required_form.value if incident.required_form else None,
        "due_date": incident.due_date.isoformat() if incident.due_date else None,
        "flags": incident_flags(incident, filings, session),
        "filings": [filing_to_dict(filing) for filing in filings],
        "evidence": [evidence_to_dict(item) for item in evidence],
        "group_id": incident.group_id,
        "version": incident.version,
    }


def filing_to_dict(filing: Filing) -> dict[str, Any]:
    """The public Filing schema; the internal sequence and incident ID stay out."""
    return {
        "form_type": filing.form_type.value,
        "filing_date": filing.filing_date.isoformat(),
        "accession_number": filing.accession_number,
        "unavailable_elements": list(filing.unavailable_elements),
        "home_disclosure_date": (
            filing.home_disclosure_date.isoformat() if filing.home_disclosure_date else None
        ),
        "recorded_by": filing.recorded_by,
        "recorded_at": filing.recorded_at.isoformat(),
    }


def determination_to_dict(determination: Determination) -> dict[str, Any]:
    return {
        "decision": determination.decision.value,
        "determination_date": determination.determination_date.isoformat(),
        "rationale": determination.rationale,
        "evidence_refs": list(determination.evidence_refs),
        "voluntary_disclosure": determination.voluntary_disclosure,
        "recorded_by": determination.recorded_by,
        "recorded_at": determination.recorded_at.isoformat(),
    }


def evidence_to_dict(evidence: Evidence) -> dict[str, Any]:
    """The EvidenceItem schema; raw_item stays in the database for traceability."""
    return {
        "evidence_id": evidence.evidence_id,
        "incident_id": evidence.incident_id,
        "source": evidence.source.value,
        "source_ref": evidence.source_ref,
        "summary": evidence.summary,
        "observed_at": evidence.observed_at.isoformat(),
        "imported_by": evidence.imported_by,
        "imported_at": evidence.imported_at.isoformat(),
        "impact_categories": list(evidence.impact_categories),
    }
