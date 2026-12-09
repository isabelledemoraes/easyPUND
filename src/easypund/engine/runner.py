"""Measurement engine: the FR-10 state machine, independent of Qt (M4).

``IDLE -> VALIDATE -> CONFIG_AWG -> CONFIG_SCOPE -> ARM -> RUN -> FETCH -> SAVE ->
DONE | ABORTED | ERROR``

* Abort is checked between every state and inside every wait loop (< 1 s latency).
* ``finally``: AWG outputs OFF and scope stopped, on success, abort and exception (FR-11).
* Data already fetched is kept: raw channels are written one by one (FR-16); the file
  is closed out with status ``aborted``/``error`` (FR-15).
* ``before_state`` lets a caller pause before each state (step-by-step bring-up).
"""

from __future__ import annotations

import enum
import logging
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from easypund.analysis.derived import RawChannel, compute_derived
from easypund.config import AppConfig
from easypund.instrument.awg import AwgController
from easypund.instrument.base import AbortRequested, InstrumentError
from easypund.instrument.scope import ChannelData, ScopeController
from easypund.storage.hdf5 import InstrumentInfo, RunInfo, RunWriter
from easypund.validation import ValidationReport, validate

log = logging.getLogger(__name__)


class State(str, enum.Enum):
    IDLE = "IDLE"
    VALIDATE = "VALIDATE"
    CONFIG_AWG = "CONFIG_AWG"
    CONFIG_SCOPE = "CONFIG_SCOPE"
    ARM = "ARM"
    RUN = "RUN"
    FETCH = "FETCH"
    SAVE = "SAVE"
    DONE = "DONE"
    ABORTED = "ABORTED"
    ERROR = "ERROR"


PROGRESS = {
    State.VALIDATE: 5,
    State.CONFIG_AWG: 15,
    State.CONFIG_SCOPE: 35,
    State.ARM: 50,
    State.RUN: 60,
    State.FETCH: 75,
    State.SAVE: 90,
    State.DONE: 100,
}


class ValidationFailed(Exception):
    def __init__(self, report: ValidationReport):
        self.report = report
        super().__init__("Configuration invalid:\n" + "\n".join(str(e) for e in report.errors))


class ConfirmationRequired(Exception):
    pass


@dataclass
class RunResult:
    status: str  # completed | aborted | error | invalid
    state: State
    run_dir: Path | None = None
    h5_path: Path | None = None
    error: str = ""
    abort_state: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    report: ValidationReport | None = None
    channels: list[ChannelData] = field(default_factory=list)


@dataclass
class EngineCallbacks:
    on_state: Callable[[State], None] = lambda s: None
    on_progress: Callable[[int, str], None] = lambda p, m: None
    on_event: Callable[[str, str], None] = lambda k, m: None
    before_state: Callable[[State], None] = lambda s: None  # may block (step mode)


class PundRun:
    """One single-shot PUND measurement on connected controllers."""

    def __init__(
        self,
        cfg: AppConfig,
        awg: AwgController,
        scope: ScopeController,
        callbacks: EngineCallbacks | None = None,
        abort_event: threading.Event | None = None,
    ):
        self.cfg = cfg
        self.awg = awg
        self.scope = scope
        self.cb = callbacks or EngineCallbacks()
        self.abort_event = abort_event or threading.Event()
        self.state = State.IDLE
        self.events: list[dict[str, Any]] = []
        self.writer: RunWriter | None = None
        # route instrument events (retries, SCPI errors, warnings) into the run log
        awg.on_event = self._instrument_event
        scope.on_event = self._instrument_event

    # ----------------------------------------------------------------- helpers
    def _event(self, kind: str, message: str, **extra: Any) -> None:
        entry = {
            "t_utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "t_mono": time.monotonic(),
            "kind": kind,
            "state": self.state.value,
            "message": message,
            **extra,
        }
        self.events.append(entry)
        log.info("[%s] %s: %s", self.state.value, kind, message)
        self.cb.on_event(kind, message)

    def _instrument_event(self, kind: str, message: str) -> None:
        self._event(kind, message)

    def aborted(self) -> bool:
        return self.abort_event.is_set()

    def _enter(self, state: State, message: str = "") -> None:
        if self.aborted():
            raise AbortRequested(f"before {state.value}")
        self.cb.before_state(state)
        if self.aborted():
            raise AbortRequested(f"before {state.value}")
        self.state = state
        self._event("state", message or state.value)
        self.cb.on_state(state)
        if state in PROGRESS:
            self.cb.on_progress(PROGRESS[state], message or state.value)

    # ----------------------------------------------------------------- main
    def run(self) -> RunResult:
        cfg = self.cfg
        result = RunResult(status="error", state=State.ERROR, events=self.events)
        fetched: list[ChannelData] = []
        try:
            self._enter(State.VALIDATE)
            report = validate(cfg)
            result.report = report
            for w in report.warnings:
                self._event("validation_warning", str(w))
            if not report.ok:
                raise ValidationFailed(report)
            if not cfg.safety.session_confirmed:
                raise ConfirmationRequired(
                    "The first run of a session must be confirmed (safety.session_confirmed)"
                )
            wf = report.waveform
            assert wf is not None and report.estimate is not None

            self.writer = RunWriter.begin(cfg.output_dir, cfg, self._run_info(), wf)
            result.run_dir = self.writer.run_dir

            self._enter(State.CONFIG_AWG, f"uploading {wf.n_points} points")
            awg_applied = self.awg.apply(cfg, wf)

            self._enter(State.CONFIG_SCOPE)
            scope_applied = self.scope.apply(cfg, report.estimate, wf.duration_s)
            self.writer.write_applied(
                asdict(awg_applied), scope_applied.summary(), scope_applied.settings
            )

            self._enter(State.ARM)
            self.scope.arm(abort=self.aborted)

            self._enter(State.RUN)
            self.awg.output_on()
            shots = cfg.scope.average_n if cfg.scope.acq_mode == "average" else 1
            spacing = max(2 * wf.duration_s, 2e-3)
            for k in range(shots):
                if self.aborted():
                    raise AbortRequested("during triggering")
                self.awg.fire()
                if shots > 1:
                    self.cb.on_progress(PROGRESS[State.RUN], f"shot {k + 1}/{shots}")
                    time.sleep(spacing)
            self.scope.wait_complete(cfg.scope.timeout_s, abort=self.aborted)
            self.awg.output_off()

            self._enter(State.FETCH)
            channels = [n for n, c in sorted(cfg.scope.channels.items()) if c.enabled]
            roles = {n: cfg.scope.channels[n].role for n in channels}
            for n in channels:
                if self.aborted():
                    raise AbortRequested("during fetch")
                data = self.scope.fetch([n], roles)[0]
                fetched.append(data)
                self.writer.write_raw_channel(data.t, self._raw_channel(data))
                self.cb.on_progress(PROGRESS[State.FETCH], f"CH{n} fetched")

            self._enter(State.SAVE)
            raw = [self._raw_channel(d) for d in fetched]
            derived = compute_derived(cfg, fetched[0].t, raw)
            for note in derived.notes:
                self._event("note", note)
            self.writer.write_derived(derived)
            result.status, result.state = "completed", State.DONE
        except AbortRequested as exc:
            result.status, result.state = "aborted", State.ABORTED
            result.abort_state = self.state.value
            self._event("abort", f"aborted in {self.state.value} ({exc})")
        except ValidationFailed as exc:
            result.status, result.state, result.error = "invalid", State.ERROR, str(exc)
            self._event("error", str(exc))
        except ConfirmationRequired as exc:
            result.status, result.state, result.error = "invalid", State.ERROR, str(exc)
            self._event("error", str(exc))
        except InstrumentError as exc:
            result.status, result.state, result.error = "error", State.ERROR, str(exc)
            self._event("error", str(exc), instrument=exc.instrument, command=exc.command)
        except Exception as exc:
            result.status, result.state = "error", State.ERROR
            result.error = f"{exc.__class__.__name__}: {exc}"
            self._event("error", result.error, traceback=traceback.format_exc())
            log.exception("unexpected error in state %s", self.state.value)
        finally:
            self._safe_shutdown()
            result.channels = fetched
            if self.writer is not None:
                try:
                    status = result.status if result.status in ("completed", "aborted") else "error"
                    result.h5_path = self.writer.finish(
                        status, result.error, result.abort_state, self.events
                    )
                except Exception as exc:  # pragma: no cover - disk full etc.
                    log.exception("could not finish the run file")
                    result.error = (
                        result.error + "; " if result.error else ""
                    ) + f"saving failed: {exc}"
                    result.status, result.state = "error", State.ERROR
            self.state = result.state
            self.cb.on_state(result.state)
            if result.state == State.DONE:
                self.cb.on_progress(100, "done")
        return result

    def _safe_shutdown(self) -> None:
        """AWG outputs OFF first (safety), then stop the scope. Never raises."""
        self.awg.shutdown_safe()
        self.scope.shutdown_safe()
        self._event("shutdown", "AWG outputs off, scope stopped")

    def _run_info(self) -> RunInfo:
        def info(ctrl) -> InstrumentInfo:
            ident = ctrl.identity
            return InstrumentInfo(
                ident.raw if ident else "", ident.firmware if ident else "", ctrl.address
            )

        transports = {self.awg.transport, self.scope.transport}
        return RunInfo(info(self.awg), info(self.scope), "/".join(sorted(transports)))

    def _raw_channel(self, d: ChannelData) -> RawChannel:
        cfg = self.cfg
        chc = cfg.scope.channels[d.number]
        pre = d.preamble
        attrs = {
            "probe_attenuation": float(chc.probe_attenuation),
            "coupling": chc.coupling,
            "termination_ohm": float(chc.termination_ohm),
            # scaling of the transferred codes, at the scope input connector
            "y_origin": pre.y_zero / d.scope_attenuation,
            "y_offset": pre.y_offset,
            "y_scale": pre.y_multiplier / d.scope_attenuation,
            "x_increment": pre.x_increment,
            "record_length": int(d.codes.size),
            "scope_encoding": "WORD_BIG_ENDIAN"
            if pre.byte_order == "MSB"
            else "WORD_LITTLE_ENDIAN",
            "acq_mode": cfg.scope.acq_mode,
            "average_n": int(cfg.scope.average_n if cfg.scope.acq_mode == "average" else 1),
            "scope_attenuation": d.scope_attenuation,
            "clipped": bool(d.clipped),
        }
        return RawChannel(d.number, d.role, d.v_input, attrs, d.codes)
