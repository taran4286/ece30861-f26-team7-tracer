"""Per-session code coverage (TEST-02): which source lines a session's project calls have run.

Python's sys.monitoring reports each line of the measured files' functions as it runs. A
project call collects the lines it runs in a Recording, and save() stores them under its
session, so whichever instance answers GET /test/report can count them. Lines are measured,
not branches.
"""

import dis
import inspect
import logging
import sys
import threading
from collections import OrderedDict, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from types import CodeType
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_engine
from app.models import CoverageRecord

logger = logging.getLogger(__name__)

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent

# Not measured: the web layer, whose routes run partly outside a call's recording, and this
# module, which does the measuring.
UNMEASURED = (PACKAGE / "api", Path(__file__).resolve())

BASIS = (
    "Source lines in the function bodies of the system's services and foundation modules "
    "(app/, without the web layer in app/api/ or the coverage module) that this session's "
    "project calls have run since setup; lines that run only at import aren't counted"
)

# The sys.monitoring tool IDs tried, in order: the one Python reserves for coverage tools,
# then two it leaves unassigned.
TOOL_IDS = (1, 3, 4)
TOOL_NAME = "tracer session coverage"

# How many sessions' stored lines save() remembers per instance, most recent first.
REMEMBERED_SESSIONS = 32


class Recording:
    """The source lines one project call runs, as (file name, line) pairs, and its session."""

    __slots__ = ("session_id", "lines")

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.lines: set[tuple[str, int]] = set()


_recording: ContextVar[Recording | None] = ContextVar("code_coverage_recording", default=None)

_start_lock = threading.Lock()
_started = False
_tool: int | None = None


def start() -> bool:
    """Start measuring, once per process; returns whether lines are being measured.

    Every function that starts afterwards is checked once: a measured one reports its lines
    from then on, and any other is never checked again.
    """
    global _started, _tool
    with _start_lock:
        if not _started:
            _started = True
            _tool = _claim_tool()
        return _tool is not None


def _claim_tool() -> int | None:
    monitoring = sys.monitoring
    for tool in TOOL_IDS:
        if monitoring.get_tool(tool) is None:
            monitoring.use_tool_id(tool, TOOL_NAME)
            py_start, line = _callbacks(tool)
            monitoring.register_callback(tool, monitoring.events.PY_START, py_start)
            monitoring.register_callback(tool, monitoring.events.LINE, line)
            monitoring.set_events(tool, monitoring.events.PY_START)
            return tool
    logger.warning("code coverage not measured: sys.monitoring tool IDs %s are in use", TOOL_IDS)
    return None


def _callbacks(tool: int) -> tuple[Any, Any]:
    """The PY_START and LINE callbacks. They hold what they use in a closure, not in module
    globals, which Python clears while it shuts down and functions still run."""
    set_local_events = sys.monitoring.set_local_events
    line_event = sys.monitoring.events.LINE
    disable = sys.monitoring.DISABLE
    source_path = _source_path
    current = _recording

    def py_start(code: CodeType, offset: int) -> Any:
        # A callback's exception would be raised in the function it watches, so none escapes;
        # at shutdown _source_path can fail on the module globals it reads.
        try:
            if source_path(code.co_filename) is not None:
                set_local_events(tool, code, line_event)
        except Exception:
            pass
        return disable

    def line(code: CodeType, number: int) -> None:
        # Runs for every line of a measured function, recorded or not, so it does the least.
        recording = current.get()
        if recording is not None:
            recording.lines.add((code.co_filename, number))

    return py_start, line


@contextmanager
def recording(into: Recording) -> Iterator[None]:
    """Collect into `into` the measured lines run in this context, and in the threads given a
    copy of it, as FastAPI's thread pool and asyncio's tasks are."""
    start()
    token = _recording.set(into)
    try:
        yield
    finally:
        _recording.reset(token)


@lru_cache(maxsize=None)
def _source_path(filename: str) -> str | None:
    """A measured file's path from the repo root, such as app/services/incidents.py, or None."""
    # Checked first so names such as "<frozen ...>" never reach the file system.
    if not filename.endswith(".py"):
        return None
    try:
        path = Path(filename).resolve()
    except (OSError, ValueError):
        return None
    if not path.is_relative_to(PACKAGE) or any(path.is_relative_to(u) for u in UNMEASURED):
        return None
    return path.relative_to(ROOT).as_posix()


@lru_cache(maxsize=1)
def executable_lines() -> dict[str, frozenset[int]]:
    """Each measured file's executable lines inside functions, by its path from the repo root.

    These are the lines a function's instructions start on after its RESUME, the lines a LINE
    event can report. A def line runs only at import, and its prologue reports no line.
    """
    found: dict[str, frozenset[int]] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        name = _source_path(str(path))
        if name is not None:
            # The flags import uses, so the line numbers match the running code's.
            module = compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
            found[name] = frozenset(
                line for function in _functions(module) for line in _body_lines(function)
            )
    return found


def _functions(code: CodeType) -> Iterator[CodeType]:
    """Every function, lambda and generator expression defined in `code`, nested ones included.
    Class bodies and the module itself run at import, so they're walked but not yielded."""
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            if constant.co_flags & inspect.CO_OPTIMIZED:
                yield constant
            yield from _functions(constant)


def _body_lines(code: CodeType) -> set[int]:
    lines: set[int] = set()
    started = False
    for instruction in dis.get_instructions(code):
        if started:
            if instruction.positions is not None and instruction.positions.lineno is not None:
                lines.add(instruction.positions.lineno)
        elif instruction.opname == "RESUME":
            started = True
    return lines


_remembered: OrderedDict[str, set[tuple[str, int]]] = OrderedDict()
_remembered_lock = threading.Lock()


def save(recorded: Recording) -> None:
    """Store the lines a call ran that this instance hasn't stored for its session yet.

    Most calls run no new lines, so they store nothing. An unknown session stores nothing. A
    failure is logged, never raised: the call's own answer doesn't depend on its coverage.
    """
    session_id = recorded.session_id
    with _remembered_lock:
        new = recorded.lines - _remembered.get(session_id, set())
    by_file: dict[str, set[int]] = defaultdict(set)
    for filename, line in new:
        if (name := _source_path(filename)) is not None:
            by_file[name].add(line)
    # PostgreSQL text can't hold NUL, so no session's ID has one.
    if not by_file or "\x00" in session_id:
        return
    lines = {name: sorted(by_file[name]) for name in sorted(by_file)}
    try:
        # One statement in autocommit: no BEGIN or COMMIT round trips.
        with get_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(insert(CoverageRecord).values(session_id=session_id, lines=lines))
    except IntegrityError:
        return  # The session doesn't exist; the call itself answered 404.
    except Exception:
        logger.warning("code coverage not saved", exc_info=True)
        return
    with _remembered_lock:
        _remembered.setdefault(session_id, set()).update(new)
        _remembered.move_to_end(session_id)
        while len(_remembered) > REMEMBERED_SESSIONS:
            _remembered.popitem(last=False)


def measure(tx: Session, session_id: str) -> dict[str, Any]:
    """The session's code CoverageMeasure: how many measured lines its project calls ran."""
    executable = executable_lines()
    ran: dict[str, set[int]] = defaultdict(set)
    for stored in tx.scalars(
        select(CoverageRecord.lines).where(CoverageRecord.session_id == session_id)
    ):
        for name, lines in stored.items():
            ran[name].update(lines)
    return {
        "covered": sum(len(lines & ran.get(name, set())) for name, lines in executable.items()),
        "total": sum(len(lines) for lines in executable.values()),
        "basis": BASIS,
    }
