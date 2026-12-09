"""The four GUI pages: Instruments, Configuration, Run, Data."""

from __future__ import annotations

import logging
from pathlib import Path

import pyqtgraph as pg
from PySide6 import QtCore, QtWidgets

from easypund.config import AppConfig
from easypund.gui.forms import ChannelTable, DataclassForm
from easypund.instrument.discovery import Discovery
from easypund.storage.hdf5 import list_runs, read_run, validate_run
from easypund.units import format_quantity
from easypund.validation import ValidationReport, validate

log = logging.getLogger(__name__)

COLORS = {
    "drive": "#1f77b4",
    "sense_resistor": "#d62728",
    "sense_amp": "#2ca02c",
    "charge": "#9467bd",
}


def _group(title: str, widget: QtWidgets.QWidget) -> QtWidgets.QGroupBox:
    box = QtWidgets.QGroupBox(title)
    lay = QtWidgets.QVBoxLayout(box)
    lay.addWidget(widget)
    return box


# ================================================================== Instruments
class InstrumentsPage(QtWidgets.QWidget):
    scan_requested = QtCore.Signal(bool, int)
    connect_requested = QtCore.Signal()
    disconnect_requested = QtCore.Signal()
    self_check_requested = QtCore.Signal()
    changed = QtCore.Signal()

    def __init__(self, cfg: AppConfig, parent=None):
        super().__init__(parent)
        lay = QtWidgets.QVBoxLayout(self)

        scan_row = QtWidgets.QHBoxLayout()
        self.scan_btn = QtWidgets.QPushButton("Scan VISA resources")
        self.include_sim = QtWidgets.QCheckBox("include simulated instruments")
        self.include_sim.setChecked(True)
        scan_row.addWidget(self.scan_btn)
        scan_row.addWidget(self.include_sim)
        scan_row.addStretch()
        lay.addLayout(scan_row)

        self.table = QtWidgets.QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["Address", "Vendor", "Model", "Serial / firmware", "Driver"]
        )
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        lay.addWidget(self.table, 1)

        form = QtWidgets.QFormLayout()
        self.awg_addr = QtWidgets.QComboBox()
        self.awg_addr.setEditable(True)
        self.scope_addr = QtWidgets.QComboBox()
        self.scope_addr.setEditable(True)
        for combo, text in (
            (self.awg_addr, cfg.instruments.awg_address),
            (self.scope_addr, cfg.instruments.scope_address),
        ):
            combo.setEditText(text)
            combo.setToolTip(
                "VISA address, e.g. GPIB0::10::INSTR or TCPIP0::192.168.1.20::inst0::INSTR"
            )
            combo.setMinimumWidth(380)
            combo.editTextChanged.connect(self.changed)
        self.awg_channel = QtWidgets.QSpinBox()
        self.awg_channel.setRange(1, 2)
        self.awg_channel.setValue(cfg.instruments.awg_channel)
        self.timeout = QtWidgets.QSpinBox()
        self.timeout.setRange(500, 120000)
        self.timeout.setSuffix(" ms")
        self.timeout.setValue(cfg.instruments.timeout_ms)
        self.simulate = QtWidgets.QCheckBox("use the simulated bench (no hardware)")
        self.simulate.setChecked(cfg.instruments.simulate)
        self.log_scpi = QtWidgets.QCheckBox("log every SCPI command/response (DEBUG)")
        self.log_scpi.setChecked(cfg.instruments.log_scpi)
        for w in (self.awg_channel, self.timeout):
            w.valueChanged.connect(self.changed)
        for w in (self.simulate, self.log_scpi):
            w.toggled.connect(self.changed)
        form.addRow("AWG address (81150A)", self.awg_addr)
        form.addRow("AWG channel", self.awg_channel)
        form.addRow("Scope address (MSO44)", self.scope_addr)
        form.addRow("I/O timeout", self.timeout)
        form.addRow("", self.simulate)
        form.addRow("", self.log_scpi)
        lay.addLayout(form)

        btns = QtWidgets.QHBoxLayout()
        self.connect_btn = QtWidgets.QPushButton("Connect / Reconnect")
        self.disconnect_btn = QtWidgets.QPushButton("Disconnect")
        self.check_btn = QtWidgets.QPushButton("Self-check (IDN + error queues)")
        for b in (self.connect_btn, self.disconnect_btn, self.check_btn):
            btns.addWidget(b)
        btns.addStretch()
        lay.addLayout(btns)

        self.status = QtWidgets.QLabel("Not connected.")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.status)

        self.scan_btn.clicked.connect(
            lambda: self.scan_requested.emit(self.include_sim.isChecked(), 1500)
        )
        self.connect_btn.clicked.connect(self.connect_requested)
        self.disconnect_btn.clicked.connect(self.disconnect_requested)
        self.check_btn.clicked.connect(self.self_check_requested)
        self.table.itemDoubleClicked.connect(self._use_row)

    def show_discovery(self, found: Discovery) -> None:
        self.table.setRowCount(0)
        for item in found.instruments:
            r = self.table.rowCount()
            self.table.insertRow(r)
            ident = item.identity
            cells = [
                item.address,
                ident.vendor if ident else "",
                ident.model if ident else "",
                f"{ident.serial} / {ident.firmware}" if ident else "",
                item.error or (item.entry.driver if item.entry else "UNSUPPORTED"),
            ]
            for c, text in enumerate(cells):
                self.table.setItem(r, c, QtWidgets.QTableWidgetItem(text))
            combo = {"awg": self.awg_addr, "scope": self.scope_addr}.get(item.kind or "")
            if combo is not None and combo.findText(item.address) < 0:
                combo.addItem(item.address)
                if not combo.currentText():
                    combo.setCurrentText(item.address)
        self.table.resizeColumnsToContents()
        self.status.setText(
            f"{len(found.instruments)} resource(s) found. Double-click a row to use it."
        )

    def _use_row(self, item: QtWidgets.QTableWidgetItem) -> None:
        addr = self.table.item(item.row(), 0).text()
        driver = self.table.item(item.row(), 4).text()
        if "81150A" in driver:
            self.awg_addr.setEditText(addr)
        elif "MSO4" in driver:
            self.scope_addr.setEditText(addr)

    def apply_to(self, cfg: AppConfig) -> None:
        i = cfg.instruments
        i.awg_address = self.awg_addr.currentText().strip()
        i.scope_address = self.scope_addr.currentText().strip()
        i.awg_channel = self.awg_channel.value()
        i.timeout_ms = self.timeout.value()
        i.simulate = self.simulate.isChecked()
        i.log_scpi = self.log_scpi.isChecked()

    def set_busy(self, busy: bool) -> None:
        for b in (self.scan_btn, self.connect_btn, self.disconnect_btn, self.check_btn):
            b.setEnabled(not busy)


# ================================================================== Configuration
class ConfigPage(QtWidgets.QWidget):
    changed = QtCore.Signal()
    validated = QtCore.Signal(object)  # ValidationReport

    def __init__(self, cfg: AppConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        outer = QtWidgets.QHBoxLayout(self)
        split = QtWidgets.QSplitter()
        outer.addWidget(split)

        left = QtWidgets.QWidget()
        llay = QtWidgets.QVBoxLayout(left)
        fbtn = QtWidgets.QHBoxLayout()
        self.load_btn = QtWidgets.QPushButton("Load YAML…")
        self.save_btn = QtWidgets.QPushButton("Save YAML…")
        self.defaults_btn = QtWidgets.QPushButton("Defaults")
        for b in (self.load_btn, self.save_btn, self.defaults_btn):
            fbtn.addWidget(b)
        fbtn.addStretch()
        llay.addLayout(fbtn)

        self.forms = {
            "metadata": DataclassForm(cfg.metadata),
            "waveform": DataclassForm(cfg.waveform),
            "scope": DataclassForm(cfg.scope),
            "calibration": DataclassForm(cfg.calibration),
            "safety": DataclassForm(cfg.safety, skip=("session_confirmed",)),
            "instruments": DataclassForm(
                cfg.instruments,
                skip=(
                    "awg_address",
                    "scope_address",
                    "awg_channel",
                    "timeout_ms",
                    "log_scpi",
                    "simulate",
                ),
            ),
        }
        self.channels = ChannelTable(cfg.scope.channels)
        toolbox = QtWidgets.QToolBox()
        titles = {
            "metadata": "Sample / run metadata",
            "waveform": "PUND waveform",
            "channels": "Scope channels (role, probe, scale, termination)",
            "scope": "Scope acquisition and trigger",
            "calibration": "Calibration (R_sense, AWG load, sample)",
            "safety": "Safety limits",
            "instruments": "Bring-up: extra SCPI commands",
        }
        for key, title in titles.items():
            w = self.channels if key == "channels" else self.forms[key]
            scroll = QtWidgets.QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(w)
            toolbox.addItem(scroll, title)
        toolbox.setCurrentIndex(1)
        llay.addWidget(toolbox, 1)
        split.addWidget(left)

        right = QtWidgets.QWidget()
        rlay = QtWidgets.QVBoxLayout(right)
        self.plot = pg.PlotWidget(
            title="Waveform preview (programmed levels, before any hardware contact)"
        )
        self.plot.setLabel("bottom", "time", units="s")
        self.plot.setLabel("left", "AWG level", units="V")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self.plot.addLegend()
        rlay.addWidget(self.plot, 2)
        self.issues = QtWidgets.QListWidget()
        rlay.addWidget(QtWidgets.QLabel("<b>Validation</b>"))
        rlay.addWidget(self.issues, 1)
        split.addWidget(right)
        split.setSizes([520, 680])

        self._timer = QtCore.QTimer(self, singleShot=True, interval=250)
        self._timer.timeout.connect(self.refresh)
        for f in self.forms.values():
            f.changed.connect(self._timer.start)
        self.channels.changed.connect(self._timer.start)
        self.load_btn.clicked.connect(self._load)
        self.save_btn.clicked.connect(self._save)
        self.defaults_btn.clicked.connect(lambda: self.set_config(AppConfig()))
        self.report: ValidationReport | None = None
        self.parse_errors: list[str] = []
        QtCore.QTimer.singleShot(0, self.refresh)

    def set_config(self, cfg: AppConfig) -> None:
        keep = self.cfg.instruments
        self.cfg = cfg
        if not cfg.instruments.awg_address:
            cfg.instruments = keep
        for name, form in self.forms.items():
            form.set_values(getattr(cfg, name))
        self.channels.set_values(cfg.scope.channels)
        self.refresh()
        self.changed.emit()

    def apply_to(self, cfg: AppConfig) -> list[str]:
        errors: list[str] = []
        for name, form in self.forms.items():
            errors += form.apply_to(getattr(cfg, name))
        errors += self.channels.apply_to(cfg.scope.channels)
        return errors

    def refresh(self) -> None:
        self.parse_errors = self.apply_to(self.cfg)
        self.report = validate(self.cfg)
        self.issues.clear()
        for e in self.parse_errors:
            self._issue("error", f"input: {e}")
        for i in self.report.issues:
            self._issue(i.level, f"{i.field}: {i.message}")
        if self.report.ok and not self.parse_errors:
            self._issue("ok", "Configuration valid.")
        self._plot()
        self.validated.emit(self.report)
        self.changed.emit()

    def _issue(self, level: str, text: str) -> None:
        item = QtWidgets.QListWidgetItem(f"{level.upper():8s} {text}")
        color = {"error": "#b00020", "warning": "#a05a00", "info": "#444444", "ok": "#006400"}[
            level
        ]
        item.setForeground(pg.mkColor(color))
        self.issues.addItem(item)

    def _plot(self) -> None:
        self.plot.clear()
        rep = self.report
        if rep is None or rep.waveform is None:
            return
        wf = rep.waveform
        self.plot.plot(
            wf.t, wf.v, pen=pg.mkPen("#1f77b4", width=1.5), name="programmed (quantized)"
        )
        est = rep.estimate
        if est is not None and self.cfg.calibration.awg_output_load_ohm < 1e6:
            factor = est.open_circuit_high_v / self.cfg.waveform.high_level_v
            self.plot.plot(
                wf.t,
                wf.v * factor,
                pen=pg.mkPen("#d62728", width=1, style=QtCore.Qt.PenStyle.DashLine),
                name=f"at a charged sample (×{factor:g})",
            )
        for p in wf.pulses:
            text = pg.TextItem(p.label, anchor=(0.5, 1.2), color="#333")
            text.setPos((p.t_start_s + p.t_end_s) / 2, p.level_v if p.level_v > 0 else 0)
            self.plot.addItem(text)

    def _load(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Load configuration", "", "YAML (*.yaml *.yml)"
        )
        if path:
            try:
                self.set_config(AppConfig.load(path))
            except Exception as exc:
                QtWidgets.QMessageBox.critical(self, "Load failed", str(exc))

    def _save(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save configuration", "pund.yaml", "YAML (*.yaml)"
        )
        if path:
            self.apply_to(self.cfg)
            self.cfg.save(path)


# ================================================================== Run
def plot_transients(
    plot_v: pg.PlotWidget, plot_i: pg.PlotWidget, t, raw: dict, derived: dict
) -> None:
    plot_v.clear()
    plot_i.clear()
    if t is None:
        return
    for n, ch in sorted(raw.items()):
        role = ch.get("role", "")
        if role == "drive":
            y = ch.get("physical", ch["v"])
            plot_v.plot(t, y, pen=pg.mkPen(COLORS["drive"], width=1.2), name=f"CH{n} drive")
    if "v_sample" in derived:
        plot_v.plot(t, derived["v_sample"], pen=pg.mkPen("#ff7f0e", width=1), name="v_sample")
    if "i_used" in derived:
        plot_i.plot(
            t, derived["i_used"], pen=pg.mkPen(COLORS["sense_resistor"], width=1.2), name="i_used"
        )
    else:
        for n, ch in sorted(raw.items()):
            if ch.get("role") != "drive":
                plot_i.plot(
                    t, ch["v"], pen=pg.mkPen(COLORS.get(ch.get("role"), "k")), name=f"CH{n} [V]"
                )


def _make_plot(title: str, left: str, unit: str) -> pg.PlotWidget:
    p = pg.PlotWidget(title=title)
    p.setLabel("bottom", "time", units="s")
    p.setLabel("left", left, units=unit)
    p.showGrid(x=True, y=True, alpha=0.3)
    p.addLegend()
    return p


class RunPage(QtWidgets.QWidget):
    start_requested = QtCore.Signal(bool)  # step mode
    abort_requested = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        self.start_btn = QtWidgets.QPushButton("▶ Start measurement")
        self.abort_btn = QtWidgets.QPushButton("■ ABORT")
        self.abort_btn.setStyleSheet(
            "QPushButton { background: #c62828; color: white; font-weight: bold; "
            "padding: 6px 18px; }"
        )
        self.abort_btn.setEnabled(False)
        self.step_mode = QtWidgets.QCheckBox(
            "Step mode (pause before each state: for hardware bring-up)"
        )
        top.addWidget(self.start_btn)
        top.addWidget(self.abort_btn)
        top.addWidget(self.step_mode)
        top.addStretch()
        lay.addLayout(top)

        state_row = QtWidgets.QHBoxLayout()
        self.state = QtWidgets.QLabel("IDLE")
        self.state.setStyleSheet("font-size: 16px; font-weight: bold;")
        self.progress = QtWidgets.QProgressBar()
        state_row.addWidget(self.state)
        state_row.addWidget(self.progress, 1)
        lay.addLayout(state_row)

        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        plots = QtWidgets.QWidget()
        play = QtWidgets.QVBoxLayout(plots)
        self.plot_v = _make_plot("Voltage", "V", "V")
        self.plot_i = _make_plot("Current", "I", "A")
        self.plot_i.setXLink(self.plot_v)
        play.addWidget(self.plot_v)
        play.addWidget(self.plot_i)
        split.addWidget(plots)
        self.events = QtWidgets.QListWidget()
        split.addWidget(self.events)
        split.setSizes([600, 160])
        lay.addWidget(split, 1)
        self.result_label = QtWidgets.QLabel("")
        self.result_label.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.result_label.setWordWrap(True)
        lay.addWidget(self.result_label)

        self.start_btn.clicked.connect(
            lambda: self.start_requested.emit(self.step_mode.isChecked())
        )
        self.abort_btn.clicked.connect(self.abort_requested)

    def set_running(self, running: bool) -> None:
        self.start_btn.setEnabled(not running)
        self.abort_btn.setEnabled(running)
        if running:
            self.events.clear()
            self.result_label.setText("")
            self.progress.setValue(0)

    def on_state(self, state: str) -> None:
        self.state.setText(state)

    def on_progress(self, pct: int, msg: str) -> None:
        self.progress.setValue(pct)
        self.progress.setFormat(f"%p %  {msg}")

    def on_event(self, kind: str, msg: str) -> None:
        item = QtWidgets.QListWidgetItem(f"{kind:18s} {msg}")
        if kind in ("error", "scpi_error", "shutdown_error"):
            item.setForeground(pg.mkColor("#b00020"))
        elif kind in ("warning", "retry", "validation_warning", "abort"):
            item.setForeground(pg.mkColor("#a05a00"))
        self.events.addItem(item)
        self.events.scrollToBottom()

    def show_result(self, result) -> None:
        text = f"<b>{result.status.upper()}</b>"
        if result.error:
            text += f" — {result.error}"
        if result.h5_path:
            text += f"<br>Saved: {result.h5_path}"
        self.result_label.setText(text)
        if result.h5_path and Path(result.h5_path).exists():
            rd = read_run(result.h5_path)
            plot_transients(self.plot_v, self.plot_i, rd.t, rd.raw, rd.derived)


# ================================================================== Data
class DataPage(QtWidgets.QWidget):
    def __init__(self, base_dir: str, parent=None):
        super().__init__(parent)
        lay = QtWidgets.QHBoxLayout(self)
        split = QtWidgets.QSplitter()
        lay.addWidget(split)
        left = QtWidgets.QWidget()
        llay = QtWidgets.QVBoxLayout(left)
        row = QtWidgets.QHBoxLayout()
        self.dir_edit = QtWidgets.QLineEdit(base_dir)
        browse = QtWidgets.QPushButton("…")
        refresh = QtWidgets.QPushButton("Refresh")
        row.addWidget(self.dir_edit, 1)
        row.addWidget(browse)
        row.addWidget(refresh)
        llay.addLayout(row)
        self.list = QtWidgets.QListWidget()
        llay.addWidget(self.list, 1)
        self.meta = QtWidgets.QTreeWidget()
        self.meta.setHeaderLabels(["Key", "Value"])
        llay.addWidget(self.meta, 1)
        split.addWidget(left)
        right = QtWidgets.QWidget()
        rlay = QtWidgets.QVBoxLayout(right)
        self.plot_v = _make_plot("Voltage", "V", "V")
        self.plot_i = _make_plot("Current", "I", "A")
        self.plot_q = _make_plot("Charge", "Q", "C")
        for p in (self.plot_i, self.plot_q):
            p.setXLink(self.plot_v)
        for p in (self.plot_v, self.plot_i, self.plot_q):
            rlay.addWidget(p)
        split.addWidget(right)
        split.setSizes([360, 840])
        browse.clicked.connect(self._browse)
        refresh.clicked.connect(self.refresh)
        self.list.currentItemChanged.connect(self._load)
        self.refresh()

    def _browse(self) -> None:
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Runs directory", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)
            self.refresh()

    def refresh(self) -> None:
        self.list.clear()
        for path in list_runs(self.dir_edit.text()):
            item = QtWidgets.QListWidgetItem(path.name)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, str(path))
            self.list.addItem(item)

    def _load(self, item, _prev=None) -> None:
        if item is None:
            return
        path = Path(item.data(QtCore.Qt.ItemDataRole.UserRole))
        self.meta.clear()
        try:
            rd = read_run(path)
        except Exception as exc:
            QtWidgets.QTreeWidgetItem(self.meta, ["error", str(exc)])
            return
        problems = validate_run(path)
        QtWidgets.QTreeWidgetItem(
            self.meta, ["schema check", "OK" if not problems else "; ".join(problems)]
        )
        for k, v in {**rd.run, **rd.attrs}.items():
            if k == "events":
                continue
            QtWidgets.QTreeWidgetItem(self.meta, [k, str(v)])
        events = QtWidgets.QTreeWidgetItem(
            self.meta, ["events", str(len(rd.run.get("events", [])))]
        )
        for e in rd.run.get("events", []):
            QtWidgets.QTreeWidgetItem(events, [e.get("kind", ""), e.get("message", "")])
        plot_transients(self.plot_v, self.plot_i, rd.t, rd.raw, rd.derived)
        self.plot_q.clear()
        if rd.t is not None and "charge" in rd.derived:
            self.plot_q.plot(
                rd.t, rd.derived["charge"], pen=pg.mkPen(COLORS["charge"], width=1.2), name="charge"
            )
            for p in rd.pulses:
                t0 = p["t_start_s"] + rd.trigger_to_pulse_delay_s
                self.plot_q.addItem(
                    pg.InfiniteLine(
                        t0,
                        angle=90,
                        pen=pg.mkPen("#999", style=QtCore.Qt.PenStyle.DotLine),
                        label=p["label"],
                        labelOpts={"position": 0.9},
                    )
                )


def summary_text(cfg: AppConfig, rep: ValidationReport) -> str:
    """Human-readable summary for the first-run confirmation dialog."""
    est = rep.estimate
    w = cfg.waveform
    lines = [
        f"Sample: {cfg.metadata.sample_id}",
        f"AWG levels programmed: {w.high_level_v:+g} V / {w.low_level_v:+g} V into "
        f"{format_quantity(cfg.calibration.awg_output_load_ohm)}Ω",
    ]
    if est:
        vmax = max(abs(est.open_circuit_high_v), abs(est.open_circuit_low_v))
        lines += [
            f"Voltage at a charged sample: up to {vmax:.3g} V "
            f"(limit {cfg.safety.max_abs_voltage_v:g} V)",
            f"Pulse width {format_quantity(w.pulse_width_s)}s, duty cycle {est.duty_cycle:.2f}",
            f"Expected peak current {format_quantity(est.peak_current_a)}A, "
            f"R_sense peak power {format_quantity(est.peak_resistor_power_w)}W "
            f"(rating {cfg.safety.max_resistor_power_w:g} W)",
        ]
    lines += [f"Warnings: {len(rep.warnings)}"] + [f"  • {x.message}" for x in rep.warnings]
    return "\n".join(lines)
