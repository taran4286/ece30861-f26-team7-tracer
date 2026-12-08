"""HTTP access to one target system for one test session."""

import ssl
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpcore2
import httpx2

from tester.spec import response_errors

# Each project call waits this long, with no retry, and preparing a session on the target this
# long (Tester API description).
CALL_TIMEOUT = 10.0
SETUP_TIMEOUT_SECONDS = 20.0
NO_BODY = object()

# When the call being made must end, connection to last byte, as a time.monotonic() value.
# httpx2's timeouts bound each connect, write and read separately, so a target sending a byte
# now and then never trips them; deadline_transport's network layer holds them all to this.
_CALL_DEADLINE: ContextVar[float | None] = ContextVar("call_deadline", default=None)


@contextmanager
def call_deadline(seconds: float) -> Iterator[None]:
    """Calls made inside, through a deadline_transport, must end within `seconds`."""
    token = _CALL_DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _CALL_DEADLINE.reset(token)


def _time_left(timeout: float | None, error: type[httpcore2.TimeoutException]) -> float | None:
    """`timeout` cut to the time left before the call's deadline; `error` once none is left."""
    deadline = _CALL_DEADLINE.get()
    if deadline is None:
        return timeout
    left = deadline - time.monotonic()
    if left <= 0:
        raise error("the call's deadline passed")
    return left if timeout is None else min(timeout, left)


class _DeadlineStream(httpcore2.NetworkStream):
    """A connection whose every read, write and TLS handshake ends by the call's deadline."""

    def __init__(self, stream: httpcore2.NetworkStream):
        self._stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, _time_left(timeout, httpcore2.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, _time_left(timeout, httpcore2.WriteTimeout))

    def close(self) -> None:
        self._stream.close()

    def start_tls(self, ssl_context: ssl.SSLContext, server_hostname: str | None = None,
                  timeout: float | None = None) -> httpcore2.NetworkStream:
        return _DeadlineStream(self._stream.start_tls(
            ssl_context, server_hostname, _time_left(timeout, httpcore2.ConnectTimeout)))

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _DeadlineBackend(httpcore2.NetworkBackend):
    """Opens connections by the call's deadline and wraps them in _DeadlineStream."""

    def __init__(self, backend: httpcore2.NetworkBackend):
        self._backend = backend

    def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options: Iterable[Any] | None = None) -> httpcore2.NetworkStream:
        return _DeadlineStream(self._backend.connect_tcp(
            host, port, _time_left(timeout, httpcore2.ConnectTimeout), local_address,
            socket_options))

    def connect_unix_socket(self, path: str, timeout: float | None = None,
                            socket_options: Iterable[Any] | None = None) -> httpcore2.NetworkStream:
        return _DeadlineStream(self._backend.connect_unix_socket(
            path, _time_left(timeout, httpcore2.ConnectTimeout), socket_options))

    def sleep(self, seconds: float) -> None:
        self._backend.sleep(seconds)


def deadline_transport() -> httpx2.HTTPTransport:
    """httpx2's default transport, holding each call made in call_deadline to its deadline.

    A call past its deadline raises httpx2's timeout exceptions, as a slow socket does."""
    transport = httpx2.HTTPTransport()
    # httpx2 has no public setting for its connection pool's network backend.
    pool = transport._pool
    pool._network_backend = _DeadlineBackend(pool._network_backend)
    return transport


@dataclass(frozen=True)
class Actor:
    """The identity headers for one call; None leaves that header out."""

    role: str | None
    user: str | None


class TargetError(Exception):
    """The target's reply can't be evaluated; `source` says where it went wrong."""

    def __init__(self, source: str, message: str):
        super().__init__(message)
        self.source = source
        self.message = message


class Stopped(Exception):
    """The run passed its deadline, so this call was never sent."""


@dataclass
class Reply:
    """One response. sent_at and received_at are the tester's own UTC clock just before the
    request went out and just after the response arrived, so the target handled it between them."""

    label: str
    status: int
    headers: httpx2.Headers
    body: Any
    sent_at: datetime
    received_at: datetime
    schema_errors: list[str] = field(default_factory=list)

    def detail(self) -> str:
        """The error code and message of an Error or TestControlError body, for test messages."""
        if isinstance(self.body, dict) and "error" in self.body:
            return f" {self.body.get('error')}: {self.body.get('message')}"
        if isinstance(self.body, dict) and "source" in self.body:
            return f" from {self.body.get('source')}: {self.body.get('message')}"
        return ""


class Target:
    """Sends project and test-control calls to a system base URL as one session.

    `http` is an httpx2 client whose base URL is the system base URL. Every reply is
    checked against the spec's schema for its operation and status. `deadline` is a
    `time.monotonic()` value by which every call must end, its whole timeout included, so `call`
    sends nothing whose timeout would run past it; `called` records each
    (method, template) sent, for component coverage. `session_id` is the run's session; a
    call can name another session the run prepared with `setup`.
    """

    def __init__(self, http: httpx2.Client, session_id: str, deadline: float | None = None):
        self.http = http
        self.session_id = session_id
        self.deadline = deadline
        self.stopped = False
        self.called: set[tuple[str, str]] = set()

    def call(
        self,
        method: str,
        template: str,
        actor: Actor | None,
        *,
        json: Any = NO_BODY,
        session: str | None = None,
        timeout: float = CALL_TIMEOUT,
        **path: str,
    ) -> Reply:
        """Send one call; `template` is the spec path, filled from `path`.

        A project call's X-Test-Run is `session`, or the run's session when it's None. Raises
        Stopped when the call's timeout would end past the deadline, and
        TargetError("communication") when no response arrives.
        """
        if self.deadline is not None and time.monotonic() + timeout > self.deadline:
            self.stopped = True
            raise Stopped(f"{method} {template} wasn't sent: its {timeout:g} s timeout would run "
                          "past the run's time limit")
        return self._send(method, template, actor, json=json, path=path, session=session,
                          timeout=timeout)

    def coverage(self) -> Reply:
        """The session's code coverage report (TEST-02).

        Not held to the deadline: the run asks for it after its last case, aborted or not.
        """
        return self._send("GET", "/test/report", None, query={"session_id": self.session_id},
                          timeout=CALL_TIMEOUT)

    def snapshot(self, session: str | None = None) -> Reply:
        """A session's stored incidents, groups and audit entries (TEST-06)."""
        return self.call("GET", "/test/report/{run_id}", None, run_id=session or self.session_id)

    def settings(self, session: str, changes: dict[str, Any]) -> Reply:
        """Change a session's clock or other mutable settings (TEST-07)."""
        return self.call("PATCH", "/test/sessions/{session_id}/settings", None, json=changes,
                         session_id=session)

    def setup(self, session: str, setup: dict[str, Any]) -> Reply:
        """Prepare another session on the target (TEST-01), waiting as long as the runner does."""
        return self.call("POST", "/test/setup", None, json={"session_id": session, "setup": setup},
                         timeout=SETUP_TIMEOUT_SECONDS)

    def _send(
        self,
        method: str,
        template: str,
        actor: Actor | None,
        *,
        json: Any = NO_BODY,
        path: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
        session: str | None = None,
        timeout: float = CALL_TIMEOUT,
    ) -> Reply:
        label = f"{method} {template}"
        self.called.add((method, template))
        url = template.format(**{k: quote(str(v), safe="") for k, v in (path or {}).items()})
        if query:
            url += f"?{urlencode(query)}"
        headers = {}
        if actor is not None:
            # Project calls carry the session; test-control calls take no identity headers.
            headers["X-Test-Run"] = session or self.session_id
            if actor.user is not None:
                headers["X-User-Id"] = actor.user
            if actor.role is not None:
                headers["X-User-Role"] = actor.role
        kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
        if json is not NO_BODY:
            kwargs["json"] = json
        sent_at = datetime.now(UTC)
        try:
            # httpx2 appends a relative URL to the base URL's path, /system included. The whole
            # call, however slowly the target sends its response, ends within `timeout`.
            with call_deadline(timeout):
                response = self.http.request(method, url, **kwargs)
        except httpx2.TimeoutException:
            raise TargetError("communication", f"{label}: no response within {timeout:g} s")
        except httpx2.TransportError as exc:
            raise TargetError("communication", f"{label}: {type(exc).__name__}: {exc}")
        received_at = datetime.now(UTC)
        reply = Reply(label, response.status_code, response.headers, None, sent_at, received_at)
        try:
            reply.body = response.json() if response.content else None
        except ValueError:
            reply.schema_errors = ["body is not JSON"]
            return reply
        reply.schema_errors = response_errors(method, template, response.status_code, reply.body)
        return reply
