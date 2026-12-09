"""Derived signals of one PUND acquisition (``/raw/ch<N>/physical`` and ``/derived``)."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from easypund.config import AppConfig
from easypund.validation import effective_sense_resistance


@dataclass
class RawChannel:
    """One digitized channel, values at the scope input connector [V]."""

    number: int
    role: str
    v: np.ndarray
    attrs: dict = field(default_factory=dict)
    codes: np.ndarray | None = None


@dataclass
class Derived:
    physical: dict[int, tuple[np.ndarray, str, str]]  # ch -> (values, quantity, unit)
    i_used: np.ndarray | None = None
    v_sample: np.ndarray | None = None
    i_sense_resistor: np.ndarray | None = None
    i_sense_amp: np.ndarray | None = None
    charge: np.ndarray | None = None
    current_source: str = ""
    sign_convention: str = "+"
    r_sense_effective_ohm: float = float("nan")
    notes: list[str] = field(default_factory=list)


def cumulative_trapezoid(y: np.ndarray, t: np.ndarray) -> np.ndarray:
    """Cumulative trapezoidal integral starting at 0 (same length as ``y``)."""
    y = np.asarray(y, float)
    t = np.asarray(t, float)
    out = np.zeros_like(y)
    if y.size > 1:
        out[1:] = np.cumsum((y[1:] + y[:-1]) * np.diff(t) / 2.0)
    return out


def physical_value(cfg: AppConfig, ch: RawChannel) -> tuple[np.ndarray, str, str]:
    """Scope-input voltage -> physical quantity at the sample.

    drive: V x probe attenuation; sense_resistor: V / R_eff; sense_amp: V / gain.
    """
    chc = cfg.scope.channels[ch.number]
    v = np.asarray(ch.v, float) * chc.probe_attenuation
    if ch.role == "drive":
        return v, "voltage", "V"
    if ch.role == "sense_resistor":
        return v / effective_sense_resistance(cfg), "current", "A"
    gain = cfg.calibration.sense_amp_gain_v_per_a
    return v / gain, "current", "A"


def compute_derived(cfg: AppConfig, t: np.ndarray, channels: list[RawChannel]) -> Derived:
    """Compute physical channels, the current used, sample voltage and switched charge."""
    by_role: dict[str, RawChannel] = {}
    for ch in channels:
        by_role.setdefault(ch.role, ch)  # first channel of each role (validation warns)
    physical = {ch.number: physical_value(cfg, ch) for ch in channels}
    sign = -1.0 if cfg.calibration.sign_convention == "-" else 1.0
    d = Derived(
        physical=physical,
        current_source=cfg.calibration.current_source,
        sign_convention=cfg.calibration.sign_convention,
        r_sense_effective_ohm=effective_sense_resistance(cfg),
    )
    if "sense_resistor" in by_role:
        d.i_sense_resistor = sign * physical[by_role["sense_resistor"].number][0]
    if "sense_amp" in by_role:
        d.i_sense_amp = sign * physical[by_role["sense_amp"].number][0]
    d.i_used = d.i_sense_resistor if d.current_source == "sense_resistor" else d.i_sense_amp
    if d.i_used is None:
        d.notes.append(f"current source '{d.current_source}' not acquired: no charge computed")
        return d
    d.charge = cumulative_trapezoid(d.i_used, t)
    if "drive" in by_role:
        drive_v = physical[by_role["drive"].number][0]
        # v_sample uses the physical current (without sign flip) through R_sense
        d.v_sample = drive_v - sign * d.i_used * d.r_sense_effective_ohm
    else:
        d.notes.append("no drive channel: v_sample not computed")
    return d
