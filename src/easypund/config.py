"""Configuration model for a PUND run (all sections of ``/config`` in the HDF5 schema).

Every section is a plain dataclass so it can be built in code, loaded from YAML and
written to HDF5 without any Qt or instrument dependency.

Conventions
-----------
* All quantities are SI (V, s, A, Ω, m, m², W, Sa/s) and the field name carries the unit.
* Waveform levels (``high_level_v``/``low_level_v``) are what the AWG is *programmed* to
  output into ``calibration.awg_output_load_ohm``. The voltage really reaching the sample
  is computed by :func:`easypund.validation.open_circuit_voltage`.
"""

from __future__ import annotations

import copy
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal

import yaml

ChannelRole = Literal["drive", "sense_resistor", "sense_amp"]
CurrentSource = Literal["sense_resistor", "sense_amp"]
AcqMode = Literal["sample", "hires", "average"]
TriggerSource = Literal["awg_trigger_out", "edge"]

CHANNEL_ROLES: tuple[str, ...] = ("drive", "sense_resistor", "sense_amp")
N_SCOPE_CHANNELS = 4  # MSO44


@dataclass
class WaveformConfig:
    """PUND pulse train as designed (``/config/waveform``).

    Timeline::

        lead | [primer, delay] x primer_pulses | P, delay, U, delay, N, delay, D | tail

    * ``high_level_v``: level of the positive pulses (P, U), relative to 0 V baseline.
    * ``low_level_v``: level of the negative pulses (N, D); normally negative.
    * ``pulse_width_s``: flat-top (plateau) duration; edges are added on top of it.
    * ``n_pulse_pairs``: number of (switching, non-switching) pairs; 2 = classic PUND
      (P/U then N/D), polarity alternates pair by pair.
    * ``primer_pulses`` are applied before P with level ``primer_level_v``
      (defaults to ``low_level_v`` so the sample is poled negative before P).
    """

    high_level_v: float = 1.5
    low_level_v: float = -1.5
    pulse_width_s: float = 1e-6
    rise_time_s: float = 100e-9
    fall_time_s: float = 100e-9
    inter_pulse_delay_s: float = 2e-6
    n_pulse_pairs: int = 2
    primer_pulses: int = 1
    primer_level_v: float | None = None
    lead_time_s: float = 500e-9
    tail_time_s: float = 1e-6
    sample_rate_sps: float = 250e6

    units: ClassVar[dict[str, str]] = {
        "high_level_v": "V",
        "low_level_v": "V",
        "pulse_width_s": "s",
        "rise_time_s": "s",
        "fall_time_s": "s",
        "inter_pulse_delay_s": "s",
        "n_pulse_pairs": "",
        "primer_pulses": "",
        "primer_level_v": "V",
        "lead_time_s": "s",
        "tail_time_s": "s",
        "sample_rate_sps": "Sa/s",
    }

    @property
    def effective_primer_level_v(self) -> float:
        return self.low_level_v if self.primer_level_v is None else self.primer_level_v

    @property
    def pulse_sequence_tag(self) -> str:
        if self.n_pulse_pairs == 2:
            return "PUND_primer" if self.primer_pulses else "PUND"
        return f"PUND_x{self.n_pulse_pairs}" + ("_primer" if self.primer_pulses else "")


@dataclass
class ScopeChannelConfig:
    """One oscilloscope input (``/config/scope/ch<N>``)."""

    enabled: bool = False
    role: ChannelRole = "drive"
    probe_attenuation: float = 1.0
    vertical_scale_v: float | None = None  # V/div at the scope input; None = auto
    offset_v: float = 0.0
    coupling: Literal["DC", "AC", "DCR"] = "DC"
    termination_ohm: float = 1e6  # 50 or 1e6
    bandwidth_hz: float | None = None  # None = full bandwidth

    units: ClassVar[dict[str, str]] = {
        "probe_attenuation": "",
        "vertical_scale_v": "V/div",
        "offset_v": "V",
        "termination_ohm": "Ohm",
        "bandwidth_hz": "Hz",
    }


def _default_channels() -> dict[int, ScopeChannelConfig]:
    return {
        1: ScopeChannelConfig(enabled=True, role="drive"),
        2: ScopeChannelConfig(enabled=True, role="sense_resistor"),
        3: ScopeChannelConfig(enabled=False, role="sense_amp"),
        4: ScopeChannelConfig(enabled=False, role="drive"),
    }


@dataclass
class ScopeConfig:
    """Oscilloscope acquisition settings (``/config/scope``)."""

    channels: dict[int, ScopeChannelConfig] = field(default_factory=_default_channels)
    timebase_s: float | None = None  # s/div; None = auto from the waveform duration
    record_length: int | None = None  # None = auto (from sample rate x duration)
    scope_sample_rate_sps: float | None = None  # None = auto
    acq_mode: AcqMode = "hires"
    average_n: int = 16
    trigger_source: TriggerSource = "awg_trigger_out"
    trigger_level_v: float = 1.0
    trigger_edge_channel: int = 1  # used when trigger_source == "edge"
    trigger_slope: Literal["RISE", "FALL"] = "RISE"
    pre_trigger_s: float = 200e-9
    post_trigger_s: float | None = None  # None = auto (waveform duration + margin)
    vertical_margin: float = 1.25  # auto scale: expected peak x margin fills 4 div
    timeout_s: float = 10.0  # max wait for the acquisition to complete

    units: ClassVar[dict[str, str]] = {
        "timebase_s": "s/div",
        "scope_sample_rate_sps": "Sa/s",
        "trigger_level_v": "V",
        "pre_trigger_s": "s",
        "post_trigger_s": "s",
        "timeout_s": "s",
    }

    @property
    def n_channels(self) -> int:
        return sum(1 for c in self.channels.values() if c.enabled)

    def channels_with_role(self, role: str) -> list[int]:
        return [n for n, c in sorted(self.channels.items()) if c.enabled and c.role == role]


@dataclass
class CalibrationConfig:
    """Circuit and sample constants (``/config/calibration``)."""

    r_sense_ohm: float = 50.0
    awg_output_load_ohm: float = 50.0  # what OUTP:LOAD is set to
    awg_source_impedance_ohm: float = 50.0  # 81150A output impedance
    sense_amp_gain_v_per_a: float = 100.0  # placeholder: amplifier under construction
    current_source: CurrentSource = "sense_resistor"
    electrode_area_m2: float = (100e-6) ** 2  # 100 µm x 100 µm pad
    film_thickness_m: float = 100e-9
    relative_permittivity: float = 30.0  # only used for signal estimates
    expected_pr_c_per_m2: float = 0.2  # 20 µC/cm², only used for signal estimates
    sign_convention: Literal["+", "-"] = "+"
    trigger_to_pulse_delay_s: float = 0.0  # AWG trigger-out edge -> waveform start

    units: ClassVar[dict[str, str]] = {
        "r_sense_ohm": "Ohm",
        "awg_output_load_ohm": "Ohm",
        "awg_source_impedance_ohm": "Ohm",
        "sense_amp_gain_v_per_a": "V/A",
        "electrode_area_m2": "m^2",
        "film_thickness_m": "m",
        "expected_pr_c_per_m2": "C/m^2",
        "trigger_to_pulse_delay_s": "s",
    }


@dataclass
class SafetyConfig:
    """Hard limits checked before any hardware contact (``/config/safety``)."""

    max_abs_voltage_v: float = 5.0  # at the sample (open-circuit voltage)
    max_pulse_width_s: float = 1e-3
    max_duty_cycle: float = 0.5
    max_resistor_power_w: float = 0.5  # rating of R_sense (placeholder, unconfirmed)
    session_confirmed: bool = False

    units: ClassVar[dict[str, str]] = {
        "max_abs_voltage_v": "V",
        "max_pulse_width_s": "s",
        "max_duty_cycle": "",
        "max_resistor_power_w": "W",
    }


@dataclass
class MetadataConfig:
    """Sample / run description (root attributes)."""

    sample_id: str = "sample"
    operator: str = ""
    notes: str = ""
    temperature_k: float | None = None


@dataclass
class InstrumentsConfig:
    """VISA addresses (GPIB or TCPIP: configuration only) and communication options."""

    awg_address: str = ""
    scope_address: str = ""
    awg_channel: int = 1
    timeout_ms: int = 5000
    log_scpi: bool = True  # SCPI traffic at DEBUG level
    simulate: bool = False  # use the built-in simulated instruments
    # Escape hatch for hardware bring-up: raw SCPI lines sent after the normal
    # configuration (and before the error-queue check). Keep empty in normal use.
    awg_extra_commands: list[str] = field(default_factory=list)
    scope_extra_commands: list[str] = field(default_factory=list)


@dataclass
class AppConfig:
    """Complete configuration of one measurement."""

    waveform: WaveformConfig = field(default_factory=WaveformConfig)
    scope: ScopeConfig = field(default_factory=ScopeConfig)
    calibration: CalibrationConfig = field(default_factory=CalibrationConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    metadata: MetadataConfig = field(default_factory=MetadataConfig)
    instruments: InstrumentsConfig = field(default_factory=InstrumentsConfig)
    output_dir: str = "runs"

    # ------------------------------------------------------------------ dict / YAML
    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["scope"]["channels"] = {
            int(k): v for k, v in sorted(d["scope"]["channels"].items(), key=lambda kv: kv[0])
        }
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> AppConfig:
        """Build a config from a (possibly partial) dict; unknown keys raise ``ValueError``."""
        data = copy.deepcopy(data or {})
        cfg = cls()
        for section, value in data.items():
            if section == "output_dir":
                cfg.output_dir = str(value)
                continue
            if not hasattr(cfg, section):
                raise ValueError(f"Unknown configuration section '{section}'")
            target = getattr(cfg, section)
            if not isinstance(value, dict):
                raise ValueError(f"Section '{section}' must be a mapping")
            if section == "scope" and "channels" in value:
                channels = value.pop("channels") or {}
                for key, ch in channels.items():
                    n = int(str(key).lower().removeprefix("ch"))
                    if not 1 <= n <= N_SCOPE_CHANNELS:
                        raise ValueError(f"Scope channel {key} out of range 1..{N_SCOPE_CHANNELS}")
                    target.channels[n] = _update(ScopeChannelConfig(), ch, f"scope.channels.{n}")
            _update(target, value, section)
        return cfg

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True)

    @classmethod
    def from_yaml(cls, text: str) -> AppConfig:
        return cls.from_dict(yaml.safe_load(text))

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(self.to_yaml(), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: str | Path) -> AppConfig:
        return cls.from_yaml(Path(path).read_text(encoding="utf-8"))

    def copy(self) -> AppConfig:
        return copy.deepcopy(self)


def _update(obj: Any, values: dict[str, Any], where: str) -> Any:
    names = {f.name: f for f in dataclasses.fields(obj)}
    for key, val in values.items():
        if key not in names:
            raise ValueError(f"Unknown key '{key}' in '{where}'")
        setattr(obj, key, _coerce(str(names[key].type), val, f"{where}.{key}"))
    return obj


def _coerce(type_str: str, val: Any, where: str) -> Any:
    """Convert a YAML value to the field's declared type (PyYAML reads ``1e-6`` as str)."""
    optional = "None" in type_str
    base = type_str.replace("| None", "").strip()
    if base == "str":
        return "" if val is None else str(val)
    if base == "list[str]":
        if val is None:
            return []
        if not isinstance(val, (list, tuple)):
            raise ValueError(f"'{where}' must be a list of strings")
        return [str(v) for v in val]
    if val is None or (isinstance(val, str) and val.strip().lower() in ("", "none", "null")):
        if optional:
            return None
        raise ValueError(f"'{where}' must not be empty")
    try:
        if base == "bool":
            if isinstance(val, str):
                return val.strip().lower() in ("1", "true", "yes", "on")
            return bool(val)
        if base == "int":
            f = float(val)
            if not f.is_integer():
                raise ValueError(f"'{where}' must be an integer, got {val}")
            return int(f)
        if base == "float":
            return float(val)
        if base == "str":
            return str(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"'{where}': cannot convert {val!r} to {base}") from exc
    if base.startswith("Literal["):
        allowed = [a.strip().strip("'\"") for a in base[len("Literal[") : -1].split(",")]
        if str(val) not in allowed:
            raise ValueError(f"'{where}' must be one of {allowed}, got {val!r}")
        return str(val)
    if base in ("ChannelRole", "CurrentSource", "AcqMode", "TriggerSource"):
        allowed = {
            "ChannelRole": CHANNEL_ROLES,
            "CurrentSource": ("sense_resistor", "sense_amp"),
            "AcqMode": ("sample", "hires", "average"),
            "TriggerSource": ("awg_trigger_out", "edge"),
        }[base]
        if str(val) not in allowed:
            raise ValueError(f"'{where}' must be one of {list(allowed)}, got {val!r}")
        return str(val)
    return val


def default_config_path() -> Path:
    """Where the last-used configuration is stored (FR-9)."""
    return Path.home() / ".easypund" / "last_config.yaml"
