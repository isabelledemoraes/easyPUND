"""Main window: pages, log dock, worker wiring, safe close (FR-11, FR-19)."""

from __future__ import annotations

import contextlib
import logging

from PySide6 import QtCore, QtGui, QtWidgets

from easypund import __version__
from easypund.config import AppConfig, default_config_path
from easypund.engine.session import InstrumentSession
from easypund.gui.pages import ConfigPage, DataPage, InstrumentsPage, RunPage
from easypund.gui.worker import WorkerHost
from easypund.validation import summary_text

log = logging.getLogger(__name__)


class _LogEmitter(QtCore.QObject):
    record = QtCore.Signal(str, int)


class QtLogHandler(logging.Handler):
    """Forwards log records (from any thread) to the GUI thread via a queued signal."""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.emitter = _LogEmitter()
        self.record = self.emitter.record
        self.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(RuntimeError):  # window already destroyed
            self.emitter.record.emit(self.format(record), record.levelno)


class MainWindow(QtWidgets.QMainWindow):
    def __init__(
        self,
        cfg: AppConfig | None = None,
        session: InstrumentSession | None = None,
        config_path=None,
        ask_confirmation: bool = True,
    ):
        super().__init__()
        self.setWindowTitle(f"easyPUND {__version__}")
        self.resize(1300, 860)
        self.config_path = config_path or default_config_path()
        self.cfg = cfg or self._load_last_config()
        self.cfg.safety.session_confirmed = False  # every session starts unconfirmed (FR-8)
        self.session_confirmed = False
        self.ask_confirmation = ask_confirmation
        self.last_result = None
        self.host = WorkerHost(session, self)
        self.worker = self.host.worker

        self.instruments = InstrumentsPage(self.cfg)
        self.config_page = ConfigPage(self.cfg)
        self.run_page = RunPage()
        self.data_page = DataPage(self.cfg.output_dir)
        tabs = QtWidgets.QTabWidget()
        tabs.addTab(self.instruments, "1 · Instruments")
        tabs.addTab(self.config_page, "2 · Configuration")
        tabs.addTab(self.run_page, "3 · Run")
        tabs.addTab(self.data_page, "4 · Data")
        self.tabs = tabs
        self.setCentralWidget(tabs)

        self.log_view = QtWidgets.QPlainTextEdit(readOnly=True)
        self.log_view.setMaximumBlockCount(5000)
        dock = QtWidgets.QDockWidget("Log", self)
        dock.setWidget(self.log_view)
        self.addDockWidget(QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        self.resizeDocks([dock], [160], QtCore.Qt.Orientation.Vertical)
        self.log_handler = QtLogHandler()
        self.log_handler.record.connect(self._append_log)
        logging.getLogger().addHandler(self.log_handler)

        self.conn_label = QtWidgets.QLabel("instruments: not connected")
        self.statusBar().addPermanentWidget(self.conn_label)

        # pages -> worker
        self.instruments.scan_requested.connect(self.host.request_scan)
        self.instruments.connect_requested.connect(self._connect)
        self.instruments.disconnect_requested.connect(self.host.request_disconnect)
        self.instruments.self_check_requested.connect(self.host.request_self_check)
        self.run_page.start_requested.connect(self._start_run)
        self.run_page.abort_requested.connect(self.worker.abort)
        # worker -> pages
        w = self.worker
        w.busy.connect(self.instruments.set_busy)
        w.scan_done.connect(self.instruments.show_discovery)
        w.connected.connect(self._on_connected)
        w.disconnected.connect(lambda: self._set_conn("instruments: disconnected"))
        w.failed.connect(self._on_failed)
        w.self_check_done.connect(self._on_self_check)
        w.run_state.connect(self.run_page.on_state)
        w.run_progress.connect(self.run_page.on_progress)
        w.run_event.connect(self.run_page.on_event)
        w.run_finished.connect(self._on_run_finished)
        w.step_requested.connect(self._on_step)

        QtGui.QShortcut(QtGui.QKeySequence("Escape"), self, activated=self.worker.abort)
        self.statusBar().showMessage("Esc = Abort", 0)

    # ------------------------------------------------------------- config
    def _load_last_config(self) -> AppConfig:
        try:
            if self.config_path.exists():
                log.info("restoring last configuration from %s", self.config_path)
                return AppConfig.load(self.config_path)
        except Exception as exc:
            log.warning("could not restore last configuration (%s); using defaults", exc)
        return AppConfig()

    def current_config(self) -> AppConfig:
        cfg = self.config_page.cfg
        self.config_page.apply_to(cfg)
        self.instruments.apply_to(cfg)
        cfg.safety.session_confirmed = self.session_confirmed
        return cfg

    def save_last_config(self) -> None:
        try:
            cfg = self.current_config().copy()
            cfg.safety.session_confirmed = False
            cfg.save(self.config_path)
        except Exception as exc:  # pragma: no cover - disk issues
            log.warning("could not save configuration: %s", exc)

    # ------------------------------------------------------------- actions
    def _connect(self) -> None:
        self._set_conn("instruments: connecting…")
        self.host.request_connect.emit(self.current_config().copy())

    def _on_connected(self, report) -> None:
        text = f"AWG: {report.awg}\nScope: {report.scope}"
        if report.warnings:
            text += "\nWARNING: " + "\n".join(report.warnings)
        self.instruments.status.setText(text)
        self._set_conn("instruments: connected")

    def _on_failed(self, what: str, message: str) -> None:
        self._set_conn(f"instruments: {what} failed")
        self.instruments.status.setText(f"{what} failed: {message}")
        QtWidgets.QMessageBox.critical(self, f"{what.capitalize()} failed", message)

    def _on_self_check(self, result: dict) -> None:
        lines = [f"{k}: {'OK' if not v else '; '.join(v)}" for k, v in result.items()]
        self.instruments.status.setText("\n".join(lines))

    def _start_run(self, step_mode: bool) -> None:
        cfg = self.current_config()
        rep = self.config_page.report
        if self.config_page.parse_errors or rep is None or not rep.ok:
            QtWidgets.QMessageBox.warning(
                self, "Invalid configuration", "Fix the errors on the Configuration page first."
            )
            self.tabs.setCurrentWidget(self.config_page)
            return
        if not self.session_confirmed and self.ask_confirmation:
            answer = QtWidgets.QMessageBox.question(
                self,
                "Confirm first run of this session",
                summary_text(cfg, rep) + "\n\nApply these pulses to the sample?",
            )
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        self.session_confirmed = True
        cfg.safety.session_confirmed = True
        self.save_last_config()
        self.worker.step_mode = step_mode
        self.run_page.set_running(True)
        self.tabs.setCurrentWidget(self.run_page)
        self.host.request_run.emit(cfg.copy())

    def _on_step(self, state: str) -> None:
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("Step mode")
        box.setText(f"Next state: <b>{state}</b><br>Inspect the instruments, then continue.")
        cont = box.addButton("Continue", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Abort", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is cont:
            self.worker.continue_step()
        else:
            self.worker.abort()

    def _on_run_finished(self, result) -> None:
        self.last_result = result
        self.run_page.set_running(False)
        self.run_page.on_state(
            result.state.value if hasattr(result.state, "value") else str(result.state)
        )
        self.run_page.show_result(result)
        self.data_page.refresh()
        if result.status == "error":
            QtWidgets.QMessageBox.critical(self, "Measurement error", result.error)

    def _set_conn(self, text: str) -> None:
        self.conn_label.setText(text)

    def _append_log(self, text: str, level: int) -> None:
        color = (
            "#b00020"
            if level >= logging.ERROR
            else "#a05a00"
            if level >= logging.WARNING
            else "#202020"
        )
        self.log_view.appendHtml(
            f'<span style="color:{color}; white-space:pre">{_escape(text)}</span>'
        )

    # ------------------------------------------------------------- close
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        """Same safe shutdown as Abort, also during a run (FR-19)."""
        if self.worker.running:
            log.warning("window closed during a run: aborting")
        self.save_last_config()
        self.statusBar().showMessage("Shutting down instruments safely…")
        QtWidgets.QApplication.processEvents()
        if not self.host.stop():
            log.error("worker thread did not stop in time")
        logging.getLogger().removeHandler(self.log_handler)
        event.accept()


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
