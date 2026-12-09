"""Runs planned cases in order and turns each into one TestResult.

A case is a function that takes the Run and returns its pass message. It raises Fail when
the target's answer breaks the pass rule, TargetError when the answer can't be evaluated,
and Skip when it isn't run; any other exception is a tester fault. Once a call is Stopped by
the run's deadline, every later case is skipped.
"""

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from tester.client import Actor, Reply, Stopped, Target, TargetError


class Fail(Exception):
    """The target answered, and the answer breaks the case's pass rule."""


class Skip(Exception):
    """The case is planned but not run."""


class Run:
    """One session's state, shared by the cases in order.

    It acts in the target's session unless `session_id` names another one the run prepared
    with `prepare`; every session shares the target's deadline and `called`. `tester_url` is
    the tester's own base URL, where the target reaches the LLM stub; None when the run has
    none, which faults every case that needs the stub.
    """

    def __init__(self, target: Target, session_id: str | None = None,
                 tester_url: str | None = None):
        self.target = target
        self.session_id = target.session_id if session_id is None else session_id
        self.tester_url = tester_url
        # A reset a case couldn't make, such as setting the LLM back to the failure stub; the
        # next case tries it again before it runs.
        self.pending_reset: Callable[[], None] | None = None
        # A reset that can wait for a case that needs it: setting the LLM back to the failure
        # stub after llm_at. Made before the next case not marked `drafting`, or dropped when
        # another llm_at block sets the LLM first.
        self.deferred_reset: Callable[[], None] | None = None
        self._setups: dict[str, tuple[bool, Any]] = {}
        self._baseline: dict[str, Any] | None = None

    def call(self, method: str, template: str, actor: Actor | None, **kwargs: Any) -> Reply:
        # Any call may change stored data, so it ends the saved baseline.
        self._baseline = None
        return self.target.call(method, template, actor, session=self.session_id, **kwargs)

    def set_clock(self, test_now: str) -> None:
        """Set this session's test_now (TEST-07); fail unless the target confirms it."""
        self._baseline = None
        reply = self.target.settings(self.session_id, {"test_now": test_now})
        run = expect(reply, 200)
        confirmed = datetime.fromisoformat(run["test_now"].upper())
        if run["run_id"] != self.session_id or confirmed != datetime.fromisoformat(test_now):
            raise Fail(f"{reply.label} sent test_now {test_now} for {self.session_id}, but the "
                       f"target returned run_id {run['run_id']}, test_now {run['test_now']}")

    def set_llm(self, url: str) -> None:
        """Set this session's llm_base_url (TEST-07); fail unless the target confirms it."""
        self._baseline = None
        reply = self.target.settings(self.session_id, {"llm_base_url": url})
        run = expect(reply, 200)
        if run["run_id"] != self.session_id or run["llm_base_url"] != url:
            raise Fail(f"{reply.label} sent llm_base_url {url} for {self.session_id}, but the "
                       f"target returned run_id {run['run_id']}, llm_base_url "
                       f"{run['llm_base_url']}")

    def prepare(self, session_id: str, setup: dict[str, Any]) -> "Run":
        """Prepare another session on the target (TEST-01) and return a Run acting in it."""
        body = expect(self.target.setup(session_id, setup), 201)
        if body["session_id"] != session_id:
            raise Fail(f"POST /test/setup returned session_id {body['session_id']}, not "
                       f"{session_id}")
        return Run(self.target, session_id, self.tester_url)

    def settle(self, drafting: bool = False) -> None:
        """Make the resets this case needs, so it doesn't run on the state an earlier case left:
        one an earlier case couldn't make, then the deferred one unless the case is `drafting`.
        A reset that fails fails or errors this case, and the next tries once more."""
        if self.pending_reset is not None:
            self._reset("failed again")
        if self.deferred_reset is not None and not drafting:
            self.pending_reset, self.deferred_reset = self.deferred_reset, None
            self._reset("failed")

    def _reset(self, failed: str) -> None:
        assert self.pending_reset is not None
        try:
            self.pending_reset()
        except Fail as exc:
            raise Fail(f"Before this case, an earlier case's reset {failed}: {exc}") from exc
        except TargetError as exc:
            raise TargetError(exc.source, f"Before this case, an earlier case's reset {failed}: "
                                          f"{exc.message}") from exc
        self.pending_reset = None

    def once(self, key: str, build: Callable[[], Any]) -> Any:
        """Build a shared setup on first use; a failed build fails every case that needs it."""
        if key not in self._setups:
            try:
                self._setups[key] = (True, build())
            except Exception as exc:
                self._setups[key] = (False, exc)
        ok, value = self._setups[key]
        if ok:
            return value
        if isinstance(value, Fail):
            raise Fail(f"Setup failed: {value}")
        if isinstance(value, TargetError):
            raise TargetError(value.source, f"Setup failed: {value.message}")
        raise value

    def forget(self, key: str) -> None:
        """Drop a setup whose records no longer match it, so the next case builds a new one."""
        self._setups.pop(key, None)

    def snapshot(self) -> dict[str, Any]:
        return expect(self.target.snapshot(self.session_id), 200)

    def baseline(self) -> dict[str, Any]:
        """A snapshot that matches stored data now; reused until the next call."""
        if self._baseline is None:
            self._baseline = self.snapshot()
        return self._baseline

    def unchanged(self, before: dict[str, Any], label: str) -> None:
        """Fail unless the session's snapshot still equals `before`."""
        after = self.snapshot()
        if _normalized(after) != _normalized(before):
            raise Fail(f"{label} changed stored data: {_difference(before, after)}")
        self._baseline = after


Case = tuple[str, Callable[[Run], str]]


def drafting(case: Callable[[Run], str]) -> Callable[[Run], str]:
    """Mark a case that changes its session's LLM only inside llm_at and makes no other call
    the LLM affects, so a deferred reset left by the case before it needn't be made first."""
    case.drafting = True  # type: ignore[attr-defined]
    return case


def expect(reply: Reply, status: int, error: str | None = None, field: str | None = None) -> Any:
    """Return the reply's body if it has this status, error code and field; raise otherwise.

    A 5xx other than 501 is a system failure. A 501 is a route the case needs but the target
    hasn't built, which fails the case. A body that breaks its spec schema fails it too.
    """
    if reply.status != status:
        if reply.status >= 500 and reply.status != 501:
            raise TargetError("system", f"{reply.label} returned {reply.status}{reply.detail()}")
        raise Fail(f"{reply.label}: expected {status}, got {reply.status}{reply.detail()}")
    if reply.schema_errors:
        raise Fail(f"{reply.label}: {status} body breaks the spec schema: {reply.schema_errors[0]}")
    body = reply.body if isinstance(reply.body, dict) else {}
    if error is not None and body.get("error") != error:
        raise Fail(f"{reply.label}: expected error {error}, got {body.get('error')}")
    if field is not None and not field_matches(body.get("field"), field):
        raise Fail(f"{reply.label}: expected field {field!r}, got {body.get('field')!r}")
    return reply.body


def field_matches(actual: Any, expected: str) -> bool:
    # A team may name a part of the field, e.g. evidence_refs[0] for evidence_refs, or
    # items[0].ticket_id for items[0].
    return isinstance(actual, str) and (
        actual == expected or actual.startswith((f"{expected}[", f"{expected}."))
    )


def _normalized(snapshot: dict[str, Any]) -> dict[str, Any]:
    # The spec doesn't order snapshot arrays, so compare them sorted by ID.
    incidents = [
        {**i, "evidence": sorted(i["evidence"], key=lambda e: e["evidence_id"])}
        for i in snapshot["incidents"]
    ]
    return {
        "run": snapshot["run"],
        "incidents": sorted(incidents, key=lambda i: i["incident_id"]),
        "groups": sorted(snapshot["groups"], key=lambda g: g["group_id"]),
        "audit": sorted(snapshot["audit"], key=lambda a: a["entry_id"]),
    }


def _difference(before: dict[str, Any], after: dict[str, Any]) -> str:
    for key in ("incidents", "groups", "audit"):
        if len(before[key]) != len(after[key]):
            return f"{key} went from {len(before[key])} to {len(after[key])}"
    old = {i["incident_id"]: i for i in _normalized(before)["incidents"]}
    for incident in _normalized(after)["incidents"]:
        if old.get(incident["incident_id"]) != incident:
            return f"incident {incident['incident_id']} changed"
    return "audit entries, groups or run settings changed"


def run_cases(
    cases: Iterable[Case], target: Target, tester_url: str | None = None
) -> list[dict[str, Any]]:
    """Run every case in order and return one TestResult per case.

    The case the deadline stops is an error from the tester, since its evaluation was cut
    short, and every case after it is skipped. `tester_url` is where the target reaches the
    tester's LLM stub.
    """
    run = Run(target, tester_url=tester_url)
    results = []
    stopped = False
    for test_id, case in cases:
        if stopped:
            results.append({"test_id": test_id, "outcome": "skip",
                            "message": "Not run: the run reached its time limit"})
            continue
        try:
            run.settle(getattr(case, "drafting", False))
            result = {"test_id": test_id, "outcome": "pass", "message": case(run)}
        except Stopped as exc:
            stopped = True
            result = {"test_id": test_id, "outcome": "error", "source": "tester",
                      "message": f"Stopped: {exc}"}
        except Skip as exc:
            result = {"test_id": test_id, "outcome": "skip", "message": str(exc)}
        except Fail as exc:
            result = {"test_id": test_id, "outcome": "fail", "message": str(exc)}
        except TargetError as exc:
            result = {"test_id": test_id, "outcome": "error", "message": exc.message,
                      "source": exc.source}
        except Exception as exc:
            result = {"test_id": test_id, "outcome": "error", "source": "tester",
                      "message": f"Tester fault: {type(exc).__name__}: {exc}"}
        results.append(result)
    return results
