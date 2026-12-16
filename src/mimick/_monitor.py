"""Monitors: a value sampled on an interval while a step runs.

    with s.monitor("vbat_v", every=0.1, unit="V", lower=3.6, gpio=None,
                   software=("meter0", r"([0-9.]+) V")):
        boot()

A Controller-side monitor asks mimickd to sample one of the Station's
peripherals, with steady timing independent of the test. An in-process
monitor calls a function of the test. Either way each sample is a row of the
step, judged against the limits, and stopping the monitor records one series
observation judged over its worst sample. A step stops its open monitors when
it closes.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from mimick import _attrs, _env, _events
from mimick._types import Limits, Verdict

if TYPE_CHECKING:
    from mimick.appliance.v1 import common_pb2
    from mimick.run import Step

_WORST: dict[Verdict, int] = {"unset": 0, "pass": 1, "marginal": 2, "fail": 3}


@dataclass
class Series:
    """What a stopped monitor recorded."""

    count: int = 0
    errors: int = 0
    first: dt.datetime | None = None
    last: dt.datetime | None = None
    min: float | None = None
    max: float | None = None
    verdict: Verdict = "unset"
    # (time, value) pairs, oldest first.
    samples: list[tuple[dt.datetime, float]] = field(default_factory=list)


class Monitor:
    """A value being sampled. Get one from Step.monitor(), which starts it. Use
    it with `with`, or call stop()."""

    def __init__(
        self,
        step: Step,
        name: str,
        every: float,
        unit: str,
        limits: Limits,
        source: Callable[[], float] | None,
        controller: dict[str, Any] | None,
    ) -> None:
        if every < 0.01:
            raise ValueError("a monitor samples at most every 10 ms")
        self.step = step
        self.name = name
        self.every = every
        self.unit = unit
        # What was recorded, once stopped.
        self.series: Series | None = None
        self._limits = limits
        self._source, self._controller = source, controller
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._local = Series()
        self._id = ""

    # -- lifecycle ------------------------------------------------------------

    def _start(self) -> Monitor:
        if self._controller is not None:
            from mimick.appliance.v1 import run_report_pb2, run_report_pb2_grpc

            req = run_report_pb2.StartMonitorRequest(
                name=self.name,
                node_run_id=self.step.id,
                every_ms=int(self.every * 1000),
                unit=self.unit,
                **_limit_fields(self._limits),
                **self._controller,
            )
            stub = run_report_pb2_grpc.RunReportServiceStub(_env.channel(self.step.run._env))
            self._id = stub.StartMonitor(req).id
        elif self._source is not None:
            self._thread = threading.Thread(
                target=self._sample_loop, args=(self._source,), name=f"mimick-monitor-{self.name}", daemon=True
            )
            self._thread.start()
        self.step._monitors.append(self)
        return self

    def stop(self) -> Series:
        """Stops sampling and returns what was recorded. Stopping twice is harmless."""
        if self.series is not None:
            return self.series
        if self._controller is not None:
            from mimick.appliance.v1 import run_report_pb2, run_report_pb2_grpc

            stub = run_report_pb2_grpc.RunReportServiceStub(_env.channel(self.step.run._env))
            got = stub.StopMonitor(run_report_pb2.StopMonitorRequest(id=self._id))
            series = Series(
                count=got.count,
                errors=got.errors,
                first=_time(got.first) if got.count else None,
                last=_time(got.last) if got.count else None,
                min=got.min if got.count else None,
                max=got.max if got.count else None,
                verdict=got.verdict or "unset",
                samples=[(_time(s.at), s.value) for s in got.samples],
            )
        else:
            self._stop.set()
            if self._thread is not None:
                self._thread.join()
            series = self._local
        self.series = series
        if self in self.step._monitors:
            self.step._monitors.remove(self)
        self._record(series)
        return series

    def __enter__(self) -> Monitor:
        return self

    def __exit__(self, *exc: object) -> Literal[False]:
        self.stop()
        return False

    # -- in-process sampling --------------------------------------------------

    def _sample_loop(self, source: Callable[[], float]) -> None:
        next_at = time.monotonic()
        while not self._stop.is_set():
            self._sample_once(source)
            next_at += self.every
            self._stop.wait(max(0.0, next_at - time.monotonic()))

    def _sample_once(self, source: Callable[[], float]) -> None:
        s = self._local
        try:
            v = float(source())
        except Exception:
            # A failed sample is counted, not raised into the test.
            s.errors += 1
            return
        now = dt.datetime.now(dt.timezone.utc)
        verdict = self._limits.judge(v)
        s.count += 1
        s.first = s.first or now
        s.last = now
        s.min = v if s.min is None else min(s.min, v)
        s.max = v if s.max is None else max(s.max, v)
        if _WORST[verdict] > _WORST[s.verdict]:
            s.verdict = verdict
        s.samples.append((now, v))
        del s.samples[:-10000]
        self.step.run._emitter.emit_sample(
            _events.Event(
                _attrs.EVENT_TASK_OBSERVE,
                f"Sampled {self.name}={v:g}" + (f" {self.unit}" if self.unit else ""),
                task_id=self.step.id,
                attrs=sample_attrs(self.name, v, self.unit, verdict),
            )
        )

    # -- the series record ----------------------------------------------------

    def _record(self, s: Series) -> None:
        attrs = {
            _attrs.OBSERVATION_NAME: self.name,
            _attrs.OBSERVATION_VERDICT: s.verdict,
            _attrs.OBSERVATION_SERIES_ROWS: str(s.count),
        }
        if self.unit:
            attrs[_attrs.OBSERVATION_UNIT] = self.unit
        if self._limits.lower is not None:
            attrs[_attrs.OBSERVATION_LOWER] = repr(float(self._limits.lower))
        if self._limits.upper is not None:
            attrs[_attrs.OBSERVATION_UPPER] = repr(float(self._limits.upper))
        if s.first and s.last:
            attrs[_attrs.OBSERVATION_SERIES_FROM] = s.first.isoformat()
            attrs[_attrs.OBSERVATION_SERIES_TO] = s.last.isoformat()
        body = f"Monitored {self.name}: {s.count} samples"
        if s.count:
            body += f", {s.min:g} to {s.max:g}" + (f" {self.unit}" if self.unit else "")
        if s.verdict in ("fail", "marginal"):
            body += f" ({s.verdict})"
        self.step._count_verdict(self.name, s.verdict)
        self.step.run._emitter.emit(
            _events.Event(
                _attrs.EVENT_TASK_OBSERVE,
                body,
                level="warn" if s.verdict == "fail" else "info",
                task_id=self.step.id,
                attrs=attrs,
            )
        )


def sample_attrs(name: str, v: float, unit: str, verdict: Verdict) -> dict[str, str]:
    attrs = {
        _attrs.OBSERVATION_NAME: name,
        _attrs.OBSERVATION_VALUE: repr(float(v)),
        _attrs.OBSERVATION_TYPE: "num",
        _attrs.OBSERVATION_VERDICT: verdict,
        _attrs.OBSERVATION_SAMPLE: "true",
    }
    if unit:
        attrs[_attrs.OBSERVATION_UNIT] = unit
    return attrs


def _limit_fields(limits: Limits) -> dict[str, Any]:
    """The limits of a StartMonitorRequest, with only those that are set."""
    marginal_lower, marginal_upper = limits.marginal or (None, None)
    fields = {
        "lower": limits.lower,
        "upper": limits.upper,
        "marginal_lower": marginal_lower,
        "marginal_upper": marginal_upper,
    }
    return {name: limit for name, limit in fields.items() if limit is not None}


def _time(ts: common_pb2.Timestamp) -> dt.datetime:
    return dt.datetime.fromtimestamp(ts.seconds + ts.nanos / 1e9, tz=dt.timezone.utc)


def controller_source(
    gpio: tuple[str, int] | None = None,
    relay: tuple[str, int] | None = None,
    software: str | tuple[str, str] | None = None,
) -> dict[str, Any]:
    """The StartMonitorRequest source for one Station peripheral.

    gpio=(location, pin), relay=(location, channel), or software=location or
    (location, pattern), where a location is an interface such as io0.gpio0.
    mimickd opens it while the monitor runs.
    """
    from mimick.appliance.v1 import run_report_pb2

    given = [x for x in (gpio, relay, software) if x is not None]
    if len(given) != 1:
        raise ValueError("give exactly one of gpio, relay or software")
    if gpio is not None:
        location, pin = gpio
        return {"gpio_pin": run_report_pb2.GpioPinSource(location=location, pin=pin)}
    if relay is not None:
        location, channel = relay
        return {"relay_channel": run_report_pb2.RelayChannelSource(location=location, channel=channel)}
    assert software is not None  # the only one left
    location, pattern = (software, "") if isinstance(software, str) else software
    return {"software_read": run_report_pb2.SoftwareReadSource(location=location, pattern=pattern)}
