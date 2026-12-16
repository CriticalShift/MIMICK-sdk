"""The run object model: a Run, and the Steps (node runs) inside it.

    with run.start(plan) as r:
        with r.step("flash") as s:
            s.observe("vbat", 4.21)

Each step writes a start record when it opens and a stop record when it
closes, with the outcome its body set, or fail when an observation or a child
failed, or error when an exception escaped. Calls to mimickd made inside a step
are recorded under it. The rules match the Go CLI's `mimick task` verbs.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from contextvars import Token
from dataclasses import dataclass, replace
from types import TracebackType
from typing import Any, Final, Literal, TypeAlias, get_args

from mimick import _attrs, _correlation, _env, _events, _monitor
from mimick._env import Unit
from mimick._monitor import Monitor, Series
from mimick._types import ErrorSource, Level, Limits, MarginalLimits, Outcome, Verdict
from mimick.plan import Measure, Node, Plan, PlanError, _canonicalize, _digest, measure, node, plan

__all__ = [
    "ABORTED",
    "ERROR",
    "ERROR_SOURCES",
    "FAIL",
    "INCONCLUSIVE",
    "NONE",
    "PASS",
    "SKIP",
    "ErrorSource",
    "Level",
    "Measure",
    "Monitor",
    "Node",
    "Outcome",
    "Plan",
    "PlanError",
    "Run",
    "Series",
    "Step",
    "Unit",
    "Verdict",
    "measure",
    "node",
    "plan",
    "start",
]

_log = logging.getLogger(__name__)

PASS: Final = "pass"
FAIL: Final = "fail"
ERROR: Final = "error"
ABORTED: Final = "aborted"
SKIP: Final = "skip"
INCONCLUSIVE: Final = "inconclusive"
# A node its framework gives no outcome, such as an OpenHTF group.
NONE: Final = "none"
ERROR_SOURCES: tuple[ErrorSource, ...] = get_args(ErrorSource)

_CODE = re.compile(r"^[A-Z0-9_]+$")

# Best to worst, for a parent's or the run's worst outcome.
_RANK: dict[Outcome | Literal[""], int] = {SKIP: 1, PASS: 2, INCONCLUSIVE: 3, ABORTED: 4, FAIL: 5, ERROR: 6}

_STOP_VERB: dict[Outcome, str] = {
    NONE: "ended",
    PASS: "passed",
    FAIL: "failed",
    SKIP: "skipped",
    ERROR: "errored",
    ABORTED: "aborted",
    INCONCLUSIVE: "was inconclusive",
}

# Identifies the attempts of one step: its key, and its loop coordinates.
_Series: TypeAlias = tuple[str, tuple[tuple[str, str], ...]]
# The latest outcome of each step, and whether it was marginal.
_Latest: TypeAlias = dict[_Series, tuple[Outcome, bool]]


@dataclass(frozen=True)
class _Ending:
    """How a step ends."""

    result: Outcome
    reason: str = ""
    source: ErrorSource | Literal[""] = ""
    codes: tuple[str, ...] = ()
    marginal: bool = False


def _worst(latest: _Latest) -> tuple[Outcome | Literal[""], bool]:
    """The worst latest outcome among steps, and whether any was marginal. A
    retry replaces the attempt before it, so a step that passed on its second
    try fails nothing."""
    worst: Outcome | Literal[""] = ""
    any_marginal = False
    for result, marginal in latest.values():
        if _RANK.get(result, 0) > _RANK.get(worst, 0):
            worst = result
        any_marginal = any_marginal or marginal
    return worst, any_marginal


def _node_key(name: str) -> str:
    """The key a step named name gets when nothing gives it one, as the CLI derives it."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def start(plan: Plan | None = None, *, environ: dict[str, str] | None = None, sink: _events.Sink | None = None) -> Run:
    """Opens the run described by the environment, declaring plan when given."""
    env = _env.from_environ(environ)
    _env.activate(env)
    return Run(env, plan, _events.Emitter(env.collector, env.run_id, env.session_id, sink=sink))


class Run:
    """One execution of a test. Get one from start(), and use it with `with`."""

    def __init__(self, environment: _env.Env, plan: Plan | None, emitter: _events.Emitter) -> None:
        self.plan = plan
        self._env = environment
        self._emitter = emitter
        self._lock = threading.Lock()
        self._open: list[Step] = []
        self._attempts: dict[_Series, int] = {}
        # The latest outcome of each top-level step.
        self._top: _Latest = {}
        self._closed = False

    @property
    def unit(self) -> Unit:
        """The Unit on the Station when the run started."""
        return self._env.unit

    @property
    def in_runbook(self) -> bool:
        """Whether a Station is running this. Outside a runbook, events are
        printed and files cannot be attached."""
        return self._env.in_runbook

    @property
    def closed(self) -> bool:
        """Whether the run has ended."""
        return self._closed

    # -- lifecycle ------------------------------------------------------------

    def __enter__(self) -> Run:
        if self.plan is not None:
            canonical, _ = _canonicalize(self.plan._canonical())
            self._emitter.emit(
                _events.Event(
                    _attrs.EVENT_TASK_PLAN,
                    canonical.decode("utf-8"),
                    attrs={_attrs.PLAN_DIGEST: _digest(canonical)},
                )
            )
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        if exc is not None:
            reason = f"{type(exc).__name__}: {exc}"
            self._abandon(_Ending(ERROR, reason, source="test"))
            self.end(ERROR, reason)
        else:
            self._abandon(_Ending(ABORTED, "The run ended with this step open"))
            self.end()
        self._emitter.flush()
        return False

    def _abandon(self, ending: _Ending) -> None:
        """Closes every step still open, innermost first."""
        with self._lock:
            still_open = list(reversed(self._open))
        for s in still_open:
            if not s.closed:
                s._close(ending)

    def end(self, outcome: Outcome | Literal[""] = "", reason: str = "", marginal: bool = False) -> None:
        """Closes the run itself. The outcome defaults to the worst top-level one."""
        if self._closed:
            return
        self._closed = True
        worst, worst_marginal = _worst(self._top)
        result = outcome or worst or PASS
        marginal = result == PASS and (marginal or worst_marginal)
        attrs = {_attrs.TASK_RESULT: result, _attrs.TASK_MARGINAL: _bool_text(marginal)}
        if reason:
            attrs[_attrs.TASK_REASON] = reason
        body = f"Run ended: {result}" + (f": {reason}" if reason else "")
        self._emitter.emit(_events.Event(_attrs.EVENT_TASK_STOP, body, level=_stop_level(result), attrs=attrs))

    def flush(self) -> None:
        """Waits, up to a limit, for the events so far to be sent. Leaving the
        run's `with` block does this."""
        self._emitter.flush()

    # -- steps ----------------------------------------------------------------

    def step(
        self,
        key: str = "",
        name: str = "",
        kind: str = "",
        attempt: int = 0,
        iteration: dict[str, str] | None = None,
    ) -> Step:
        """A node run, opened by `with`. key defaults to the slug of name."""
        if not key:
            if not name:
                raise ValueError("a step needs a key or a name")
            key = _node_key(name)
        declared = self.plan._find(key) if self.plan else None
        if declared is not None:
            name = name or declared.name
            kind = kind or declared.kind
        return Step(self, key, name or key, kind or "task", attempt, dict(iteration or {}), declared)

    def retry(self, key: str = "", name: str = "", tries: int = 3, **kwargs: Any) -> Iterator[Step]:
        """Attempts of one step until one passes, at most tries of them.

            for s in r.retry("flash", tries=3):
                with s:
                    flash()

        An exception in an attempt before the last is recorded on that attempt
        and does not leave the loop.
        """
        for i in range(tries):
            s = self.step(key, name, **kwargs)
            s._swallow = i < tries - 1
            yield s
            if s.outcome == PASS:
                return

    def set_current_step(self, step: Step | None) -> None:
        """Names the step that log() and calls to the Station are recorded
        under on a thread that has not entered one with `with`, or clears it.

        For an adapter that opens steps with begin(), whose framework runs the
        test on threads of its own. It applies to the whole process.
        """
        _correlation.set_fallback(step.id if step is not None else "")

    def log(self, message: str, level: Level = "info", code: str = "", **data: Any) -> None:
        """A message on the innermost open step, or on the run. data is recorded
        with it as key/value pairs."""
        self._log(_correlation.current(), message, level, code, data)

    def _log(self, task_id: str, message: str, level: Level, code: str, data: dict[str, Any]) -> None:
        if level not in _events.SEVERITY:
            raise ValueError(f"level must be one of {', '.join(_events.SEVERITY)}")
        if code:
            _check_code(code)
        self._emitter.emit(
            _events.Event(
                _attrs.EVENT_TASK_MESSAGE,
                message,
                level=level,
                task_id=task_id,
                attrs={_attrs.CODE: code} if code else {},
                data={k: str(v) for k, v in data.items()},
            )
        )

    def _opened(self, step: Step) -> None:
        """Nests step in the innermost open one, and numbers its attempt."""
        with self._lock:
            step.parent = self._open[-1] if self._open else None
            self._open.append(step)
            attempt = step.attempt or self._attempts.get(step._series, 0) + 1
            self._attempts[step._series] = max(self._attempts.get(step._series, 0), attempt)
            step.attempt = attempt

    def _step_closed(self, step: Step, ending: _Ending) -> None:
        """Records step's outcome with its parent, or with the run."""
        with self._lock:
            if step in self._open:
                self._open.remove(step)
            latest = step.parent._children if step.parent is not None else self._top
            latest[step._series] = (ending.result, ending.marginal)


class Step:
    """One attempt of one step. Get one from Run.step(), and open it with `with`.

    It passes unless its body sets another outcome, an observation in it fails,
    or a child fails. An exception that escapes it records an error.
    """

    def __init__(
        self,
        run: Run,
        key: str,
        name: str,
        kind: str,
        attempt: int,
        iteration: dict[str, str],
        declared: Node | None,
    ) -> None:
        self.run = run
        self.key = key
        self.name = name
        self.kind = kind
        self.id = str(uuid.uuid4())
        self.parent: Step | None = None
        self.attempt = attempt
        self.iteration = iteration
        # The outcome once closed, and '' before.
        self.outcome: Outcome | Literal[""] = ""
        self.closed = False
        self._series: _Series = (key, tuple(sorted(iteration.items())))
        self._declared = declared
        # What the body asked for, with fail() and the like.
        self._requested: _Ending | None = None
        self._failed_observations: list[str] = []
        self._marginal = False
        # The latest outcome of each child step.
        self._children: _Latest = {}
        self._swallow = False
        self._context_token: Token[str] | None = None
        self._monitors: list[Monitor] = []

    # -- lifecycle ------------------------------------------------------------

    def __enter__(self) -> Step:
        self.begin()
        self._context_token = _correlation._current.set(self.id)
        return self

    def begin(self) -> Step:
        """Opens the step without making it the context's current one, for an
        adapter that opens and closes steps from threads other than the test's.
        Close it with end()."""
        self.run._opened(self)
        attrs = {
            _attrs.TASK_NAME: self.name,
            _attrs.TASK_NODE: self.key,
            _attrs.TASK_KIND: self.kind,
            _attrs.TASK_ATTEMPT: str(self.attempt),
        }
        if self.parent is not None:
            attrs[_attrs.TASK_PARENT] = self.parent.id
        for k, v in self.iteration.items():
            attrs[_attrs.TASK_ITERATION_PREFIX + k] = str(v)
        self._emit(_attrs.EVENT_TASK_START, f'Started task "{self.name}"', attrs)
        return self

    def end(
        self,
        result: Outcome,
        reason: str = "",
        marginal: bool = False,
        source: ErrorSource | Literal[""] = "",
        codes: tuple[str, ...] = (),
    ) -> None:
        """Closes the step with the outcome its framework reported, as is: no
        failed observation or child turns a pass into a fail."""
        if not self.closed:
            self._close(_Ending(result, reason, source, codes, marginal), apply_rules=False)

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool:
        if self._context_token is not None:
            _correlation._current.reset(self._context_token)
            self._context_token = None
        if self.closed:
            return False
        if exc is None:
            self._close(self._requested or _Ending(PASS))
            return False
        ending = self._requested or _Ending(ERROR, source="test")
        if ending.result not in (FAIL, ERROR):
            ending = replace(ending, result=ERROR, source="test")
        self._close(replace(ending, reason=ending.reason or f"{type(exc).__name__}: {exc}"))
        return self._swallow

    def _close(self, ending: _Ending, apply_rules: bool = True) -> None:
        # Monitors end with their step, and their series count toward its outcome.
        self._stop_monitors()
        if apply_rules:
            ending = self._apply_rules(ending)
        self.run._emitter.emit(*self._closing_events(ending))
        self.outcome, self.closed = ending.result, True
        self.run._step_closed(self, ending)

    def _stop_monitors(self) -> None:
        for m in list(self._monitors):
            try:
                m.stop()
            except Exception as err:
                # A monitor that cannot stop must not hide the step.
                _log.warning("mimick: could not stop monitor %s: %s", m.name, err)

    def _apply_rules(self, ending: _Ending) -> _Ending:
        """Turns a pass into a fail when an observation or a child failed, and
        marks a pass marginal when one was."""
        worst_child, child_marginal = _worst(self._children)
        if ending.result == PASS:
            why = ""
            if self._failed_observations:
                why = "observation " + ", ".join(self._failed_observations) + " failed"
            elif worst_child in (FAIL, ERROR):
                why = f"a child step {worst_child}ed"
            if why:
                ending = replace(ending, result=FAIL, reason=ending.reason or "Passed, but " + why)
                _log.warning('mimick: "%s" is recorded as failed: %s', self.name, why)
        marginal = ending.result == PASS and (ending.marginal or self._marginal or child_marginal)
        return replace(ending, marginal=marginal)

    def _closing_events(self, ending: _Ending) -> list[_events.Event]:
        """A message per diagnosis code, or one for a failure with none, then the stop."""
        result, reason = ending.result, ending.reason
        out = [
            _events.Event(
                _attrs.EVENT_TASK_MESSAGE,
                reason or "Diagnosis " + code,
                level="error",
                task_id=self.id,
                attrs={_attrs.CODE: code},
            )
            for code in ending.codes
        ]
        if not out and result in (FAIL, ERROR):
            out.append(
                _events.Event(_attrs.EVENT_TASK_MESSAGE, reason or "Task failed", level="error", task_id=self.id)
            )
        attrs = {
            _attrs.TASK_NAME: self.name,
            _attrs.TASK_RESULT: result,
            _attrs.TASK_MARGINAL: _bool_text(ending.marginal),
        }
        if reason:
            attrs[_attrs.TASK_REASON] = reason
        if ending.source:
            attrs[_attrs.TASK_ERROR_SOURCE] = ending.source
        body = f'Task "{self.name}" {_STOP_VERB.get(result, "stopped")}' + (f": {reason}" if reason else "")
        out.append(_events.Event(_attrs.EVENT_TASK_STOP, body, level=_stop_level(result), task_id=self.id, attrs=attrs))
        return out

    def _emit(self, event: str, body: str, attrs: dict[str, str], level: Level = "info") -> None:
        self.run._emitter.emit(_events.Event(event, body, level=level, task_id=self.id, attrs=attrs))

    # -- outcome --------------------------------------------------------------

    def fail(self, reason: str = "", source: ErrorSource | Literal[""] = "", codes: tuple[str, ...] = ()) -> None:
        """Ends the step as failed: the Unit did not meet a requirement.

        Like the other outcomes, it takes effect when the step closes, and does
        not leave the `with` block. source says what caused it. codes are
        diagnosis codes, such as FLASH_TIMEOUT, that reports can search.
        """
        self._request(_Ending(FAIL, reason, source, tuple(codes)))

    def error(self, reason: str = "", source: ErrorSource | Literal[""] = "", codes: tuple[str, ...] = ()) -> None:
        """Ends the step as errored: it could not be carried out, so it says
        nothing about the Unit. source and codes are as for fail()."""
        self._request(_Ending(ERROR, reason, source, tuple(codes)))

    def skip(self, reason: str = "") -> None:
        """Ends the step as skipped: it did not need to run."""
        self._request(_Ending(SKIP, reason))

    def abort(self, reason: str = "") -> None:
        """Ends the step as aborted: it was stopped before it finished."""
        self._request(_Ending(ABORTED, reason))

    def inconclusive(self, reason: str = "") -> None:
        """Ends the step as inconclusive: it ran, and neither passed nor failed."""
        self._request(_Ending(INCONCLUSIVE, reason))

    def passed(self, marginal: bool = False) -> None:
        """Ends the step as passed, which is also the default. A failed
        observation or child still makes it a fail."""
        self._request(_Ending(PASS, marginal=marginal))

    def _request(self, ending: _Ending) -> None:
        if ending.source and ending.source not in ERROR_SOURCES:
            raise ValueError(f"source must be one of {', '.join(ERROR_SOURCES)}")
        for code in ending.codes:
            _check_code(code)
        self._requested = ending

    # -- results --------------------------------------------------------------

    def observe(
        self,
        name: str,
        value: Any,
        unit: str = "",
        lower: float | None = None,
        upper: float | None = None,
        marginal: MarginalLimits | None = None,
        coords: dict[str, str] | None = None,
        verdict: bool | Verdict = True,
    ) -> Verdict:
        """Records one value and returns its verdict: pass, fail, marginal or unset.

        A value the plan declares takes its unit and limits from the plan, and
        the arguments override them. A failed verdict makes the step fail.
        verdict=False records no verdict, and a verdict string, such as one a
        test framework already judged, is recorded as given.
        """
        unit, limits = self._with_declared(name, unit, lower, upper, marginal)
        value_type, text, number = _value_type(value)
        result: Verdict = "unset"
        if isinstance(verdict, str):
            if verdict not in get_args(Verdict):
                raise ValueError("verdict must be pass, fail, marginal or unset")
            result = verdict
        elif verdict and value_type == "num":
            result = limits.judge(number)

        if result == "fail":
            _log.warning("mimick: %s=%s is outside its limits", name, text)
        elif result == "marginal":
            _log.warning("mimick: %s=%s is outside its marginal limits", name, text)
        self._count_verdict(name, result)

        attrs = {
            _attrs.OBSERVATION_NAME: name,
            _attrs.OBSERVATION_VALUE: text,
            _attrs.OBSERVATION_TYPE: value_type,
            _attrs.OBSERVATION_VERDICT: result,
        }
        if unit:
            attrs[_attrs.OBSERVATION_UNIT] = unit
        # Only limits given here: the Cloud has the plan's.
        if lower is not None:
            attrs[_attrs.OBSERVATION_LOWER] = _number_text(lower)
        if upper is not None:
            attrs[_attrs.OBSERVATION_UPPER] = _number_text(upper)
        for k, v in (coords or {}).items():
            attrs[_attrs.OBSERVATION_COORD_PREFIX + k] = str(v)
        body = f"Observed {name}={text}" + (f" {unit}" if unit else "")
        if result in ("fail", "marginal"):
            body += f" ({result})"
        self._emit(_attrs.EVENT_TASK_OBSERVE, body, attrs, level="warn" if result == "fail" else "info")
        return result

    def _with_declared(
        self,
        name: str,
        unit: str,
        lower: float | None,
        upper: float | None,
        marginal: MarginalLimits | None,
    ) -> tuple[str, Limits]:
        """The unit and limits of an observation: those given, else the plan's."""
        observations = self._declared.observations if self._declared is not None else []
        declared = next((o for o in observations if o.name == name), Measure(name))
        return unit or declared.unit, Limits(
            lower if lower is not None else declared.lower,
            upper if upper is not None else declared.upper,
            marginal or declared.marginal,
        )

    def _count_verdict(self, name: str, verdict: Verdict) -> None:
        """Counts an observation's or a series' verdict toward the step's outcome."""
        if verdict == "fail":
            self._failed_observations.append(name)
        elif verdict == "marginal":
            self._marginal = True

    def log(self, message: str, level: Level = "info", code: str = "", **data: Any) -> None:
        """Records a message on this step. code is a diagnosis code, such as
        FLASH_TIMEOUT, that reports can search. data is recorded with the message
        as key/value pairs."""
        self.run._log(self.id, message, level, code, data)

    def monitor(
        self,
        name: str,
        every: float = 1.0,
        unit: str = "",
        lower: float | None = None,
        upper: float | None = None,
        marginal: MarginalLimits | None = None,
        source: Callable[[], float] | None = None,
        gpio: tuple[str, int] | None = None,
        relay: tuple[str, int] | None = None,
        software: str | tuple[str, str] | None = None,
    ) -> Monitor:
        """Samples a value every `every` seconds until the returned monitor
        stops, or the step closes. `source` is a function of the test; gpio,
        relay or software name a Station peripheral that mimickd samples:
        gpio=(peripheral, pin), relay=(peripheral, channel), software=peripheral
        or (peripheral, pattern). A value the plan declares takes its unit and
        limits from the plan.
        """
        unit, limits = self._with_declared(name, unit, lower, upper, marginal)
        controller = None
        if source is None:
            controller = _monitor.controller_source(gpio=gpio, relay=relay, software=software)
        elif any(x is not None for x in (gpio, relay, software)):
            raise ValueError("give a source function or a Station peripheral, not both")
        return Monitor(self, name, every, unit, limits, source, controller)._start()

    def attach(self, path: str, name: str = "", media_type: str = "") -> str:
        """Uploads a file and attaches it to this step. Returns its file id."""
        from mimick import _files

        return _files.attach(self.run, self.id, path, name, media_type)

    def attach_bytes(self, name: str, data: bytes, media_type: str = "") -> str:
        """Uploads data held in memory as a file called name, and attaches it to
        this step. Returns its file id."""
        from mimick import _files

        return _files.attach_bytes(self.run, self.id, name, data, media_type)

    def step(self, *args: Any, **kwargs: Any) -> Step:
        """A step nested in this one while this one is the innermost open step.
        Takes what Run.step() takes."""
        return self.run.step(*args, **kwargs)


def _check_code(code: str) -> None:
    if not _CODE.match(code):
        raise ValueError(f"diagnosis code {code!r} must be upper-case letters, digits and underscores")


def _stop_level(result: Outcome) -> Level:
    return "error" if result in (FAIL, ERROR) else "info"


def _value_type(value: Any) -> tuple[Literal["num", "bool", "text"], str, float]:
    """How a value is recorded: its type, its text, and its number when it is one."""
    if isinstance(value, bool):
        return "bool", _bool_text(value), 0.0
    if isinstance(value, (int, float)) and math.isfinite(value):
        return "num", _number_text(value), float(value)
    text = str(value)
    if text in ("true", "false"):
        return "bool", text, 0.0
    try:
        number = float(text)
    except ValueError:
        return "text", text, 0.0
    return ("num", text, number) if math.isfinite(number) else ("text", text, 0.0)


def _bool_text(value: bool) -> str:
    return str(value).lower()


def _number_text(value: float) -> str:
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
