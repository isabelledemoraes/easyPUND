"""Forms generated from the configuration dataclasses (one widget per field)."""

from __future__ import annotations

import dataclasses
import typing
from typing import Any

from PySide6 import QtCore, QtWidgets

from easypund.config import CHANNEL_ROLES
from easypund.units import format_quantity, parse_quantity

CHOICES: dict[str, tuple[str, ...]] = {
    "role": CHANNEL_ROLES,
    "current_source": ("sense_resistor", "sense_amp"),
    "acq_mode": ("sample", "hires", "average"),
    "trigger_source": ("awg_trigger_out", "edge"),
    "trigger_slope": ("RISE", "FALL"),
    "coupling": ("DC", "AC", "DCR"),
    "sign_convention": ("+", "-"),
}

HELP: dict[str, str] = {
    "high_level_v": "Level of the positive pulses (P, U) as programmed on the AWG.",
    "low_level_v": "Level of the negative pulses (N, D) as programmed on the AWG.",
    "pulse_width_s": "Plateau duration of each pulse; edges are added on top.",
    "n_pulse_pairs": "Number of (switching, non-switching) pairs. 2 = classic PUND.",
    "primer_level_v": "Empty = same as the low level (poles the sample negative before P).",
    "sample_rate_sps": "AWG sample rate; the AWG frequency is set to rate / number of points.",
    "awg_output_load_ohm": (
        "OUTP:LOAD setting. With 50 Ω a charged capacitor sees TWICE the programmed level; "
        "use 1M for high-Z so the programmed level is what the sample sees."
    ),
    "termination_ohm": "Scope input termination: 50 or 1M (1e6).",
    "vertical_scale_v": "V/div at the scope input. Empty = automatic from the expected signal.",
    "timebase_s": "s/div. Empty = automatic (pre-trigger + whole train + 5 %).",
    "trigger_source": (
        "awg_trigger_out = scope AUX input from the AWG trigger output; edge = channel."
    ),
    "session_confirmed": "Set by the confirmation dialog before the first run of a session.",
}


def _base_type(t: str) -> tuple[str, bool]:
    optional = "None" in t
    return t.replace("| None", "").strip(), optional


class QuantityEdit(QtWidgets.QLineEdit):
    """Line edit for floats in engineering notation; optional fields accept empty."""

    def __init__(self, optional: bool, parent=None):
        super().__init__(parent)
        self.optional = optional
        self.setPlaceholderText("auto" if optional else "")
        self.setMinimumWidth(90)

    def value(self) -> float | None:
        text = self.text().strip()
        if not text or text.lower() in ("auto", "none"):
            if self.optional:
                return None
            raise ValueError("value required")
        return parse_quantity(text)

    def set_value(self, v: float | None) -> None:
        self.setText(format_quantity(v) if v is not None else "")


class DataclassForm(QtWidgets.QWidget):
    """Edits one dataclass instance; emits ``changed`` on any edit."""

    changed = QtCore.Signal()

    def __init__(self, obj: Any, skip: tuple[str, ...] = (), parent=None):
        super().__init__(parent)
        self.cls = type(obj)
        self.widgets: dict[str, tuple[QtWidgets.QWidget, str, bool]] = {}
        layout = QtWidgets.QFormLayout(self)
        layout.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        units = getattr(obj, "units", {})
        hints = typing.get_type_hints(self.cls)
        for f in dataclasses.fields(obj):
            if f.name in skip or f.name == "channels":
                continue
            tstr = str(f.type)
            base, optional = _base_type(tstr)
            w = self._make_widget(f.name, base, optional, hints.get(f.name))
            unit = units.get(f.name, "")
            label = f.name.replace("_", " ") + (f" [{unit}]" if unit else "")
            if f.name in HELP:
                w.setToolTip(HELP[f.name])
            layout.addRow(label, w)
            self.widgets[f.name] = (w, base, optional)
        self.set_values(obj)

    def _make_widget(self, name: str, base: str, optional: bool, hint) -> QtWidgets.QWidget:
        if base == "bool":
            w = QtWidgets.QCheckBox()
            w.toggled.connect(self.changed)
            return w
        if name in CHOICES or base.startswith("Literal"):
            w = QtWidgets.QComboBox()
            w.addItems(list(CHOICES.get(name) or typing.get_args(hint)))
            w.currentIndexChanged.connect(self.changed)
            return w
        if base == "int":
            w = QtWidgets.QSpinBox()
            w.setRange(0, 1_000_000_000)
            if optional:
                w.setSpecialValueText("auto")  # 0 shows as "auto" and means None
            w.valueChanged.connect(self.changed)
            return w
        if base == "float":
            w = QuantityEdit(optional)
            w.textEdited.connect(self.changed)
            return w
        if base == "list[str]":
            w = QtWidgets.QPlainTextEdit()
            w.setPlaceholderText("one SCPI command per line (bring-up only)")
            w.setFixedHeight(60)
            w.textChanged.connect(self.changed)
            return w
        w = QtWidgets.QLineEdit()
        w.textEdited.connect(self.changed)
        return w

    def set_values(self, obj: Any) -> None:
        for name, (w, _base, _opt) in self.widgets.items():
            v = getattr(obj, name)
            w.blockSignals(True)
            try:
                if isinstance(w, QtWidgets.QCheckBox):
                    w.setChecked(bool(v))
                elif isinstance(w, QtWidgets.QComboBox):
                    w.setCurrentText(str(v))
                elif isinstance(w, QtWidgets.QSpinBox):
                    w.setValue(0 if v is None else int(v))
                elif isinstance(w, QuantityEdit):
                    w.set_value(v)
                elif isinstance(w, QtWidgets.QPlainTextEdit):
                    w.setPlainText("\n".join(v or []))
                else:
                    w.setText("" if v is None else str(v))
            finally:
                w.blockSignals(False)

    def apply_to(self, obj: Any) -> list[str]:
        """Write widget values into ``obj``; returns parse errors (field: message)."""
        errors: list[str] = []
        for name, (w, base, _opt) in self.widgets.items():
            try:
                if isinstance(w, QtWidgets.QCheckBox):
                    v: Any = w.isChecked()
                elif isinstance(w, QtWidgets.QComboBox):
                    v = w.currentText()
                elif isinstance(w, QtWidgets.QSpinBox):
                    v = w.value()
                    if _opt and v == 0:
                        v = None
                elif isinstance(w, QuantityEdit):
                    v = w.value()
                elif isinstance(w, QtWidgets.QPlainTextEdit):
                    v = [ln.strip() for ln in w.toPlainText().splitlines() if ln.strip()]
                else:
                    v = w.text()
                    if base == "float | None":  # pragma: no cover - handled by QuantityEdit
                        v = float(v) if v else None
                setattr(obj, name, v)
                w.setStyleSheet("")
            except ValueError as exc:
                errors.append(f"{name}: {exc}")
                w.setStyleSheet("background: #ffd6d6;")
        return errors


class ChannelTable(QtWidgets.QWidget):
    """The 4 scope channels in a grid: enable, role, probe, scale, offset, coupling, termination."""

    changed = QtCore.Signal()
    COLUMNS = (
        "enabled",
        "role",
        "probe_attenuation",
        "vertical_scale_v",
        "offset_v",
        "coupling",
        "termination_ohm",
    )
    HEADERS = ("On", "Role", "Probe ×", "Scale [V/div]", "Offset [V]", "Coupling", "Termination")

    def __init__(self, channels: dict, parent=None):
        super().__init__(parent)
        grid = QtWidgets.QGridLayout(self)
        for c, h in enumerate(("CH", *self.HEADERS)):
            grid.addWidget(QtWidgets.QLabel(f"<b>{h}</b>"), 0, c)
        self.rows: dict[int, dict[str, QtWidgets.QWidget]] = {}
        for r, n in enumerate(sorted(channels), start=1):
            grid.addWidget(QtWidgets.QLabel(f"CH{n}"), r, 0)
            row: dict[str, QtWidgets.QWidget] = {}
            en = QtWidgets.QCheckBox()
            en.toggled.connect(self.changed)
            role = QtWidgets.QComboBox()
            role.addItems(CHANNEL_ROLES)
            role.currentIndexChanged.connect(self.changed)
            probe = QuantityEdit(False)
            probe.textEdited.connect(self.changed)
            scale = QuantityEdit(True)
            scale.textEdited.connect(self.changed)
            offset = QuantityEdit(False)
            offset.textEdited.connect(self.changed)
            coup = QtWidgets.QComboBox()
            coup.addItems(CHOICES["coupling"])
            coup.currentIndexChanged.connect(self.changed)
            term = QtWidgets.QComboBox()
            term.addItems(["1M", "50"])
            term.currentIndexChanged.connect(self.changed)
            term.setToolTip(HELP["termination_ohm"])
            for c, (key, w) in enumerate(
                zip(self.COLUMNS, (en, role, probe, scale, offset, coup, term), strict=True),
                start=1,
            ):
                grid.addWidget(w, r, c)
                row[key] = w
            self.rows[n] = row
        self.set_values(channels)

    def set_values(self, channels: dict) -> None:
        for n, row in self.rows.items():
            ch = channels[n]
            for w in row.values():
                w.blockSignals(True)
            row["enabled"].setChecked(ch.enabled)
            row["role"].setCurrentText(ch.role)
            row["probe_attenuation"].set_value(ch.probe_attenuation)
            row["vertical_scale_v"].set_value(ch.vertical_scale_v)
            row["offset_v"].set_value(ch.offset_v)
            row["coupling"].setCurrentText(ch.coupling)
            row["termination_ohm"].setCurrentText("50" if ch.termination_ohm == 50 else "1M")
            for w in row.values():
                w.blockSignals(False)

    def apply_to(self, channels: dict) -> list[str]:
        errors: list[str] = []
        for n, row in self.rows.items():
            ch = channels[n]
            ch.enabled = row["enabled"].isChecked()
            ch.role = row["role"].currentText()
            ch.coupling = row["coupling"].currentText()
            ch.termination_ohm = 50.0 if row["termination_ohm"].currentText() == "50" else 1e6
            for key in ("probe_attenuation", "vertical_scale_v", "offset_v"):
                w = row[key]
                try:
                    setattr(ch, key, w.value())
                    w.setStyleSheet("")
                except ValueError as exc:
                    errors.append(f"CH{n} {key}: {exc}")
                    w.setStyleSheet("background: #ffd6d6;")
        return errors
