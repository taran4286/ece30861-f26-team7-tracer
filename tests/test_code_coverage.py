"""app/code_coverage.py: the lines a session's project calls run, stored and counted per session."""

import inspect
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

import app.code_coverage as code_coverage
from app import clock
from app.db import transaction
from app.models import CoverageRecord
from app.services import control, deadlines
from server import app as server_app
from tester.spec import response_errors
from tests.helpers import TEST_NOW, new_session, table_counts

client = TestClient(server_app)

# The whole measured total, which every report gives.
TOTAL = sum(len(lines) for lines in code_coverage.executable_lines().values())


def headers(session_id: str, role: str = "Responder") -> dict[str, str]:
    return {"X-User-Id": "pytest-user", "X-User-Role": role, "X-Test-Run": session_id}


def create_incident(session_id: str, role: str = "Responder"):
    body = {"title": "Coverage", "discovery_date": "2026-10-01"}
    return client.post("/system/incidents", json=body, headers=headers(session_id, role))


def report(session_id: str) -> dict:
    response = client.get("/system/test/report", params={"session_id": session_id})
    assert response.status_code == 200
    assert response_errors("GET", "/test/report", 200, response.json()) == []
    return response.json()["coverage"]["code"]


def stored_rows(session_id: str) -> list[dict[str, list[int]]]:
    with transaction() as tx:
        return list(tx.scalars(
            select(CoverageRecord.lines).where(CoverageRecord.session_id == session_id)
        ))


def last_line(function) -> int:
    """The line a function's source ends on: in clock.today, its return statement."""
    source, first = inspect.getsourcelines(function)
    return first + len(source) - 1


def def_line(function) -> int:
    return inspect.getsourcelines(function)[1]


SESSION = SimpleNamespace(test_now=TEST_NOW)


def test_only_function_bodies_outside_the_web_layer_are_measured():
    measured = code_coverage.executable_lines()
    assert "app/services/incidents.py" in measured and "app/sessions.py" in measured
    assert not [name for name in measured if name.startswith("app/api/")]
    assert "app/code_coverage.py" not in measured
    # The def line runs only at import.
    assert def_line(clock.today) not in measured["app/clock.py"]
    assert last_line(clock.today) in measured["app/clock.py"]


def test_a_recording_collects_the_lines_run_in_its_context_and_threads_given_a_copy():
    recorded = code_coverage.Recording("pytest-unsaved")
    with code_coverage.recording(recorded):
        deadlines.add_business_days(date(2026, 10, 5), 4)
        with ThreadPoolExecutor(1) as pool:
            pool.submit(copy_context().run, clock.today, SESSION).result()
    assert (clock.__file__, last_line(clock.today)) in recorded.lines
    assert any(filename == deadlines.__file__ for filename, _ in recorded.lines)

    # Outside a recording nothing is collected, in this thread or another.
    before = set(recorded.lines)
    deadlines.add_business_days(date(2026, 10, 5), 4)
    with ThreadPoolExecutor(1) as pool:
        pool.submit(clock.today, SESSION).result()
    assert recorded.lines == before


def test_a_new_session_has_covered_nothing():
    assert report(new_session()) == {"covered": 0, "total": TOTAL, "basis": code_coverage.BASIS}
    assert control.coverage_report(new_session())["coverage"]["code"]["covered"] == 0


def test_project_calls_count_toward_their_own_session_only():
    mine, other = new_session(), new_session()
    assert create_incident(mine).status_code == 201

    covered = report(mine)
    assert 0 < covered["covered"] <= covered["total"] == TOTAL
    assert report(other)["covered"] == 0
    # Reading the report changes no measurement.
    assert report(mine) == covered
    # Every stored line is one the total counts.
    measured = code_coverage.executable_lines()
    for row in stored_rows(mine):
        for name, lines in row.items():
            assert set(lines) <= measured[name]


def rejected(response, status: int, code: str) -> None:
    """The project Error, with no `field`: these rejections aren't about the body."""
    assert response.status_code == status
    assert response.json()["error"] == code
    assert "field" not in response.json()


def test_a_refused_call_counts_too():
    session_id = new_session()
    before = table_counts()
    rejected(create_incident(session_id, role="Board"), 403, "FORBIDDEN_ROLE")
    assert table_counts() == before
    # Its lines are stored apart from the service tables, and counted.
    assert stored_rows(session_id)
    assert report(session_id)["covered"] > 0


def test_a_call_that_runs_no_new_lines_stores_nothing():
    session_id = new_session()
    incident_id = create_incident(session_id).json()["incident_id"]
    client.get(f"/system/incidents/{incident_id}", headers=headers(session_id))
    rows = len(stored_rows(session_id))
    covered = report(session_id)["covered"]

    assert client.get(f"/system/incidents/{incident_id}", headers=headers(session_id)).status_code == 200
    assert len(stored_rows(session_id)) == rows
    assert report(session_id)["covered"] == covered


def test_an_unknown_session_stores_nothing():
    session_id = f"pytest-unknown-{uuid.uuid4().hex}"
    before = table_counts()
    rejected(create_incident(session_id), 404, "NOT_FOUND")
    assert table_counts() == before
    with transaction() as tx:
        count = tx.scalar(select(func.count()).select_from(CoverageRecord)
                          .where(CoverageRecord.session_id == session_id))
    assert count == 0


def test_a_failed_save_leaves_the_answer_and_a_later_call_saves(monkeypatch):
    def failing_engine():
        raise OperationalError("INSERT", {}, Exception("connection refused"))

    session_id = new_session()
    monkeypatch.setattr(code_coverage, "get_engine", failing_engine)
    assert create_incident(session_id).status_code == 201
    assert report(session_id)["covered"] == 0

    monkeypatch.undo()
    # Nothing was remembered as stored, so the same lines are saved this time.
    assert create_incident(session_id).status_code == 201
    assert report(session_id)["covered"] > 0
