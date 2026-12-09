"""PUND waveform construction: a pure function ``WaveformConfig -> Waveform`` (NFR-4).

The train is first described exactly by its corner points (``design_points``: a
piecewise-linear voltage-time path), then sampled at ``sample_rate_sps`` and quantized
to the 81150A's 14-bit DAC (codes -8191..+8191, see :func:`quantize`).
No hardware access, no Qt.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from easypund.config import WaveformConfig

DAC_MAX = 8191  # 81150A: 14-bit signed DAC codes are -8191..+8191


@dataclass(frozen=True)
class PulseWindow:
    """One pulse of the train (times relative to the start of the waveform)."""

    label: str  # "primer1", "P", "U", "N", "D", "P2", ...
    level_v: float
    t_start_s: float  # start of the rising edge
    t_end_s: float  # end of the falling edge
    switching: bool  # True for P/N (first pulse of a pair)

    @property
    def t_plateau_start_s(self) -> float:  # convenience for analysis
        return self.t_start_s

    def as_tuple(self) -> tuple[str, float, float, float, bool]:
        return (self.label, self.level_v, self.t_start_s, self.t_end_s, self.switching)


@dataclass(frozen=True)
class Waveform:
    """Result of :func:`build_waveform`."""

    t: np.ndarray  # sample times [s], t[i] = i / sample_rate
    v: np.ndarray  # quantized voltages [V], exactly what the DAC will output
    dac: np.ndarray  # int16 DAC codes, -8191..+8191
    design_points: np.ndarray  # (N, 2) array of (t, v) corner points
    sample_rate_sps: float
    high_v: float  # AWG VOLT:HIGH that maps to DAC +8191
    low_v: float  # AWG VOLT:LOW that maps to DAC -8191
    pulses: tuple[PulseWindow, ...] = field(default_factory=tuple)

    @property
    def n_points(self) -> int:
        return int(self.v.size)

    @property
    def duration_s(self) -> float:
        return self.n_points / self.sample_rate_sps

    @property
    def repetition_frequency_hz(self) -> float:
        """Frequency the AWG must be set to so it plays the samples at ``sample_rate_sps``."""
        return self.sample_rate_sps / self.n_points

    @property
    def quantization_step_v(self) -> float:
        return (self.high_v - self.low_v) / (2 * DAC_MAX)


def pulse_labels(n_pulse_pairs: int) -> list[tuple[str, bool, int]]:
    """Labels of the main train: (label, switching, polarity) for each pulse.

    >>> [label for label, _, _ in pulse_labels(2)]
    ['P', 'U', 'N', 'D']
    """
    out: list[tuple[str, bool, int]] = []
    for k in range(n_pulse_pairs):
        polarity = 1 if k % 2 == 0 else -1
        cycle = k // 2 + 1
        suffix = "" if cycle == 1 else str(cycle)
        a, b = ("P", "U") if polarity > 0 else ("N", "D")
        out.append((a + suffix, True, polarity))
        out.append((b + suffix, False, polarity))
    return out


def design_points(params: WaveformConfig) -> tuple[np.ndarray, tuple[PulseWindow, ...]]:
    """Exact corner points of the PUND train and the pulse windows.

    Each pulse is a trapezoid: rise (``rise_time_s``), plateau (``pulse_width_s``),
    fall (``fall_time_s``). Pulses are separated by ``inter_pulse_delay_s`` at 0 V.
    """
    pts: list[tuple[float, float]] = [(0.0, 0.0)]
    pulses: list[PulseWindow] = []
    t = params.lead_time_s

    sequence: list[tuple[str, float, bool]] = [
        (f"primer{i + 1}", params.effective_primer_level_v, False)
        for i in range(params.primer_pulses)
    ]
    for label, switching, polarity in pulse_labels(params.n_pulse_pairs):
        level = params.high_level_v if polarity > 0 else params.low_level_v
        sequence.append((label, level, switching))

    for i, (label, level, switching) in enumerate(sequence):
        if i > 0:
            t += params.inter_pulse_delay_s
        t0 = t
        t1 = t0 + params.rise_time_s
        t2 = t1 + params.pulse_width_s
        t3 = t2 + params.fall_time_s
        pts += [(t0, 0.0), (t1, level), (t2, level), (t3, 0.0)]
        pulses.append(PulseWindow(label, level, t0, t3, switching))
        t = t3
    t += params.tail_time_s
    pts.append((t, 0.0))

    arr = np.asarray(pts, dtype=float)
    # Remove consecutive duplicates (zero lead time, zero delay, ...)
    keep = np.ones(len(arr), dtype=bool)
    keep[1:] = np.any(np.diff(arr, axis=0) != 0, axis=1)
    return arr[keep], tuple(pulses)


def n_points_for(params: WaveformConfig) -> int:
    """Number of samples of the waveform at ``params.sample_rate_sps``."""
    pts, _ = design_points(params)
    return max(2, round(pts[-1, 0] * params.sample_rate_sps))


def quantize(v: np.ndarray, high_v: float, low_v: float) -> tuple[np.ndarray, np.ndarray]:
    """Map voltages to DAC codes: ``low_v`` -> -8191, ``high_v`` -> +8191.

    Returns ``(dac_codes[int16], quantized_voltages)``.
    """
    if not high_v > low_v:
        raise ValueError(f"high level ({high_v} V) must be above low level ({low_v} V)")
    offset = (high_v + low_v) / 2
    half = (high_v - low_v) / 2
    dac = np.clip(np.rint((np.asarray(v, float) - offset) / half * DAC_MAX), -DAC_MAX, DAC_MAX)
    dac = dac.astype(np.int16)
    return dac, dac_to_volts(dac, high_v, low_v)


def dac_to_volts(dac: np.ndarray, high_v: float, low_v: float) -> np.ndarray:
    offset = (high_v + low_v) / 2
    half = (high_v - low_v) / 2
    return np.asarray(dac, float) / DAC_MAX * half + offset


def build_waveform(params: WaveformConfig) -> Waveform:
    """Build the sampled, DAC-quantized PUND train (pure function).

    The AWG levels are chosen so that the full DAC range is used:
    ``high_v = max(design)``, ``low_v = min(design)`` (the 0 V baseline is included).
    """
    pts, pulses = design_points(params)
    n = n_points_for(params)
    t = np.arange(n, dtype=float) / params.sample_rate_sps
    v_ideal = np.interp(t, pts[:, 0], pts[:, 1])
    high_v = float(max(pts[:, 1].max(), 0.0))
    low_v = float(min(pts[:, 1].min(), 0.0))
    if high_v == low_v:
        raise ValueError("Waveform is flat (all levels are 0 V)")
    dac, v = quantize(v_ideal, high_v, low_v)
    return Waveform(
        t=t,
        v=v,
        dac=dac,
        design_points=pts,
        sample_rate_sps=float(params.sample_rate_sps),
        high_v=high_v,
        low_v=low_v,
        pulses=pulses,
    )
