"""Run events: OTLP log records the Cloud's run materializer builds the run from.

Each record carries the run, a client-made event id, this emitter's id, and how
many events the emitter has sent so far. The Cloud applies a record once by its
id, and holds a run's final values until every count up to the highest has
arrived. Records go to the Controller's collector over OTLP/HTTP, whose
disk-backed queue carries them to the Cloud. With no collector reachable, such
as on a developer's machine, each record is printed instead.
"""

from __future__ import annotations

import atexit
import logging
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Protocol

from opentelemetry.proto.collector.logs.v1 import logs_service_pb2
from opentelemetry.proto.common.v1 import common_pb2
from opentelemetry.proto.logs.v1 import logs_pb2
from opentelemetry.proto.resource.v1 import resource_pb2

from mimick import _attrs
from mimick._types import Level

_log = logging.getLogger(__name__)

# The scope and service the Cloud expects run events under, whoever writes them.
SCOPE = "mimickd/task"
SERVICE_NAME = "mimickd"
SYSTEM_ACTOR_ID = "0de1f857-d141-566d-93ce-f07e8bb30720"

SEVERITY: dict[Level, tuple[logs_pb2.SeverityNumber.ValueType, str]] = {
    "debug": (logs_pb2.SEVERITY_NUMBER_DEBUG, "DEBUG"),
    "info": (logs_pb2.SEVERITY_NUMBER_INFO, "INFO"),
    "warn": (logs_pb2.SEVERITY_NUMBER_WARN, "WARN"),
    "error": (logs_pb2.SEVERITY_NUMBER_ERROR, "ERROR"),
}

# How long a record may wait to be batched with others.
_FLUSH_INTERVAL = 0.2
_DIAL_TIMEOUT = 0.4
_POST_TIMEOUT = 10.0
# The wait before a failed batch is sent again, doubling from the first to the second.
_RETRY_MIN = 0.5
_RETRY_MAX = 5.0
# The statuses OTLP/HTTP says to retry. Any other error refuses the batch for good.
_RETRYABLE = {429, 502, 503, 504}
# Keeps a request after an outage within what a collector accepts.
_MAX_BATCH = 512
# How many records may wait before monitor samples are dropped.
_MAX_PENDING = 10_000


@dataclass
class Event:
    name: str
    body: str
    level: Level = "info"
    task_id: str = ""
    attrs: dict[str, str] = field(default_factory=dict)
    # The user's key/value data, stored under mimick.task.data.<key>.
    data: dict[str, str] = field(default_factory=dict)
    time_ns: int = 0


class Sink(Protocol):
    """Where an emitter's events go."""

    def put(self, e: Event, session_id: str) -> None: ...

    def flush(self, timeout: float) -> None: ...


class Emitter:
    """Numbers and sends one run's events from this process."""

    def __init__(self, collector: str, run_id: str = "", session_id: str = "", sink: Sink | None = None) -> None:
        self.run_id = run_id
        self.session_id = session_id
        self.emitter_id = str(uuid.uuid4())
        self._count = 0
        self._lock = threading.Lock()
        self._sink = sink if sink is not None else _sink_for(collector)

    def emit(self, *events: Event) -> None:
        with self._lock:
            for e in events:
                self._count += 1
                e.attrs[_attrs.EVENT_ID] = str(uuid.uuid4())
                e.attrs[_attrs.EMITTER_ID] = self.emitter_id
                e.attrs[_attrs.EVENT_COUNT] = str(self._count)
                if self.run_id:
                    e.attrs[_attrs.RUN_ID] = self.run_id
                e.time_ns = e.time_ns or time.time_ns()
                self._sink.put(e, self.session_id)

    def emit_sample(self, e: Event) -> None:
        """Sends a monitor sample. Samples are not numbered: they stay in the
        log store, and the run's own records are what the count accounts for."""
        if self.run_id:
            e.attrs[_attrs.RUN_ID] = self.run_id
        e.time_ns = e.time_ns or time.time_ns()
        self._sink.put(e, self.session_id)

    def flush(self, timeout: float = _POST_TIMEOUT) -> None:
        self._sink.flush(timeout)


def _sink_for(collector: str) -> Sink:
    if _reachable(collector):
        return _OTLPSink(collector)
    return _PrintSink()


def _reachable(endpoint: str) -> bool:
    u = urllib.parse.urlsplit(endpoint)
    if not u.hostname:
        return False
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((u.hostname, port), timeout=_DIAL_TIMEOUT):
            return True
    except OSError:
        return False


class _PrintSink:
    def put(self, e: Event, session_id: str) -> None:
        line = e.body
        if e.name == _attrs.EVENT_TASK_MESSAGE:
            line = f"[{e.level}] {e.body}"
            if e.data:
                line += " " + " ".join(f"{k}={v}" for k, v in sorted(e.data.items()))
        elif e.name == _attrs.EVENT_TASK_PLAN:
            line = "Declared plan " + e.attrs.get(_attrs.PLAN_DIGEST, "")
        print(line, file=sys.stderr if e.level in ("warn", "error") else sys.stdout)

    def flush(self, timeout: float) -> None:
        pass


def record(e: Event, session_id: str) -> logs_pb2.LogRecord:
    """The OTLP log record of one event, as the Go CLI writes it."""
    number, text = SEVERITY.get(e.level, SEVERITY["info"])
    attrs = {_attrs.USER_ID: SYSTEM_ACTOR_ID}
    if session_id:
        attrs[_attrs.SESSION_ID] = session_id
    if e.task_id:
        attrs[_attrs.TASK_ID] = e.task_id
    attrs.update({k: v for k, v in e.attrs.items() if v != ""})
    attrs.update({_attrs.TASK_DATA_PREFIX + k: v for k, v in e.data.items()})
    return logs_pb2.LogRecord(
        time_unix_nano=e.time_ns,
        observed_time_unix_nano=e.time_ns,
        severity_number=number,
        severity_text=text,
        event_name=e.name,
        body=common_pb2.AnyValue(string_value=e.body),
        attributes=[
            common_pb2.KeyValue(key=k, value=common_pb2.AnyValue(string_value=v)) for k, v in sorted(attrs.items())
        ],
    )


class _OTLPSink:
    """Batches records and posts them on a background thread.

    Records are sent in the order they were numbered, and stay queued until the
    collector accepts them or refuses them for good. A resend is safe: the Cloud
    applies a numbered record once. Org and Controller identity are left off the
    resource: the collector stamps its own.
    """

    def __init__(self, collector: str) -> None:
        self._url = collector.rstrip("/").removesuffix("/v1/logs") + "/v1/logs"
        # Includes the batch being sent, which leaves once it is dealt with.
        self._pending: list[logs_pb2.LogRecord] = []
        self._cond = threading.Condition()
        # Set by flush(), to send now rather than when the current wait is over.
        self._hurry = False
        self._dropping = False
        self._thread = threading.Thread(target=self._run, name="mimick-events", daemon=True)
        self._thread.start()
        atexit.register(self.flush, _POST_TIMEOUT)

    def put(self, e: Event, session_id: str) -> None:
        with self._cond:
            # Only samples may be dropped: the Cloud waits for every numbered record.
            drop = len(self._pending) >= _MAX_PENDING and _attrs.EVENT_ID not in e.attrs
            warn = drop and not self._dropping
            self._dropping = drop or (self._dropping and len(self._pending) >= _MAX_PENDING)
            if not drop:
                self._pending.append(record(e, session_id))
                self._cond.notify_all()
        if warn:
            _log.warning("mimick: too many run events are waiting to be sent: dropping monitor samples")

    def flush(self, timeout: float) -> None:
        with self._cond:
            if self._pending:
                self._hurry = True
                self._cond.notify_all()
            self._cond.wait_for(lambda: not self._pending, timeout)
            unsent = len(self._pending)
        if unsent:
            _log.warning("mimick: %d run events were not sent", unsent)

    def _run(self) -> None:
        delay, failures = _FLUSH_INTERVAL, 0
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._pending)
                self._cond.wait_for(lambda: self._hurry, delay)
                self._hurry = False
                batch = self._pending[:_MAX_BATCH]
            err, retry = self._post(batch)
            if err is not None and retry:
                if failures == 0:
                    _log.warning("mimick: could not send run events to the collector, will retry: %s", err)
                delay = min(_RETRY_MIN * 2**failures, _RETRY_MAX)
                # Capped, so a long outage does not grow the power without end.
                failures = min(failures + 1, 10)
                continue
            if err is not None:
                _log.warning("mimick: the collector refused %d run events: %s", len(batch), err)
            failures = 0
            with self._cond:
                del self._pending[: len(batch)]
                delay = 0.0 if self._pending else _FLUSH_INTERVAL
                self._cond.notify_all()

    def _post(self, batch: list[logs_pb2.LogRecord]) -> tuple[Exception | None, bool]:
        """Sends batch. Returns what went wrong, and whether to send it again."""
        req = logs_service_pb2.ExportLogsServiceRequest(
            resource_logs=[
                logs_pb2.ResourceLogs(
                    resource=resource_pb2.Resource(
                        attributes=[
                            common_pb2.KeyValue(
                                key="service.name", value=common_pb2.AnyValue(string_value=SERVICE_NAME)
                            )
                        ]
                    ),
                    scope_logs=[
                        logs_pb2.ScopeLogs(scope=common_pb2.InstrumentationScope(name=SCOPE), log_records=batch)
                    ],
                )
            ]
        )
        http = urllib.request.Request(
            self._url,
            data=req.SerializeToString(),
            headers={"Content-Type": "application/x-protobuf"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(http, timeout=_POST_TIMEOUT) as resp:
                resp.read()
        except urllib.error.HTTPError as err:
            err.close()
            return err, err.code in _RETRYABLE
        except (OSError, HTTPException) as err:
            return err, True
        return None, False
