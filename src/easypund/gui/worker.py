"""The single worker thread that performs all instrument I/O (FR-19, NFR-6).

GUI code never touches instruments: it emits a request signal; the worker (living in
its own QThread) executes it and answers with signals. Abort and step-mode answers are
``threading.Event`` objects set directly from the GUI thread.
"""

from __future__ import annotations

import logging
import threading

from PySide6 import QtCore

from easypund.config import AppConfig
from easypund.engine.runner import EngineCallbacks, PundRun, RunResult, State
from easypund.engine.session import InstrumentSession
from easypund.instrument.base import AbortRequested
from easypund.instrument.discovery import discover_instruments
from easypund.logging_setup import set_scpi_logging

log = logging.getLogger(__name__)


class InstrumentWorker(QtCore.QObject):
    # results
    busy = QtCore.Signal(bool)
    scan_done = QtCore.Signal(object)  # Discovery
    connected = QtCore.Signal(object)  # ConnectReport
    disconnected = QtCore.Signal()
    failed = QtCore.Signal(str, str)  # (what, message)
    self_check_done = QtCore.Signal(object)  # dict
    run_state = QtCore.Signal(str)
    run_progress = QtCore.Signal(int, str)
    run_event = QtCore.Signal(str, str)
    run_finished = QtCore.Signal(object)  # RunResult
    step_requested = QtCore.Signal(str)  # state name; answer with continue_step()/abort()

    def __init__(self, session: InstrumentSession | None = None):
        super().__init__()
        self.session = session or InstrumentSession()
        self.abort_event = threading.Event()
        self._step_event = threading.Event()
        self.step_mode = False
        self.running = False

    # ------------------------------------------------------------- GUI-thread API
    def abort(self) -> None:
        """Thread-safe: request abort of the running measurement."""
        log.warning("Abort requested")
        self.abort_event.set()
        self._step_event.set()

    def continue_step(self) -> None:
        self._step_event.set()

    # ------------------------------------------------------------- slots (worker thread)
    @QtCore.Slot(bool, int)
    def scan(self, include_simulated: bool, timeout_ms: int) -> None:
        self.busy.emit(True)
        try:
            self.scan_done.emit(
                discover_instruments(timeout_ms=timeout_ms, include_simulated=include_simulated)
            )
        except Exception as exc:
            log.exception("scan failed")
            self.failed.emit("scan", str(exc))
        finally:
            self.busy.emit(False)

    @QtCore.Slot(object)
    def connect_instruments(self, cfg: AppConfig) -> None:
        self.busy.emit(True)
        try:
            set_scpi_logging(cfg.instruments.log_scpi)
            self.connected.emit(self.session.connect(cfg))
        except Exception as exc:
            log.exception("connect failed")
            self.failed.emit("connect", str(exc))
        finally:
            self.busy.emit(False)

    @QtCore.Slot()
    def disconnect_instruments(self) -> None:
        try:
            self.session.disconnect()
        finally:
            self.disconnected.emit()

    @QtCore.Slot()
    def self_check(self) -> None:
        self.busy.emit(True)
        try:
            out = {}
            for name in ("awg", "scope"):
                ctrl = getattr(self.session, name)
                out[name] = ctrl.self_check() if ctrl else ["not connected"]
            self.self_check_done.emit(out)
        except Exception as exc:
            self.failed.emit("self-check", str(exc))
        finally:
            self.busy.emit(False)

    @QtCore.Slot(object)
    def run(self, cfg: AppConfig) -> None:
        self.busy.emit(True)
        self.running = True
        self.abort_event.clear()
        try:
            if not self.session.connected:
                raise RuntimeError("Instruments are not connected (Instruments page)")
            set_scpi_logging(cfg.instruments.log_scpi)
            callbacks = EngineCallbacks(
                on_state=lambda s: self.run_state.emit(s.value),
                on_progress=self.run_progress.emit,
                on_event=self.run_event.emit,
                before_state=self._before_state,
            )
            result = PundRun(
                cfg, self.session.awg, self.session.scope, callbacks, self.abort_event
            ).run()
        except Exception as exc:
            log.exception("run could not start")
            result = RunResult(status="error", state=State.ERROR, error=str(exc))
        finally:
            self.running = False
            self.busy.emit(False)
        self.run_finished.emit(result)

    def _before_state(self, state: State) -> None:
        if not self.step_mode or state == State.VALIDATE:
            return
        self._step_event.clear()
        self.step_requested.emit(state.value)
        while not self._step_event.wait(0.05):
            pass
        if self.abort_event.is_set():
            raise AbortRequested(f"step mode: stopped before {state.value}")

    @QtCore.Slot()
    def shutdown(self) -> None:
        """Called on window close: outputs off and close connections."""
        try:
            self.session.disconnect()
        except Exception:
            log.exception("shutdown failed")


class WorkerHost(QtCore.QObject):
    """Owns the QThread and the request signals connected to the worker's slots."""

    request_scan = QtCore.Signal(bool, int)
    request_connect = QtCore.Signal(object)
    request_disconnect = QtCore.Signal()
    request_self_check = QtCore.Signal()
    request_run = QtCore.Signal(object)
    request_shutdown = QtCore.Signal()

    def __init__(self, session: InstrumentSession | None = None, parent=None):
        super().__init__(parent)
        self.thread = QtCore.QThread()
        self.thread.setObjectName("instruments")
        self.worker = InstrumentWorker(session)
        self.worker.moveToThread(self.thread)
        q = QtCore.Qt.ConnectionType.QueuedConnection
        self.request_scan.connect(self.worker.scan, q)
        self.request_connect.connect(self.worker.connect_instruments, q)
        self.request_disconnect.connect(self.worker.disconnect_instruments, q)
        self.request_self_check.connect(self.worker.self_check, q)
        self.request_run.connect(self.worker.run, q)
        self.request_shutdown.connect(self.worker.shutdown, q)
        self.thread.start()

    def stop(self, timeout_ms: int = 15000) -> bool:
        """Abort any run, shut instruments down safely, stop the thread."""
        self.worker.abort()
        self.request_shutdown.emit()
        self.thread.quit()
        return self.thread.wait(timeout_ms)
