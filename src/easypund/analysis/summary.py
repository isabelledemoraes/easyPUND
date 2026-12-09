"""Per-pulse numbers for quick sanity checks (smoke test, logs)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from easypund.storage.hdf5 import RunData


@dataclass
class PulseSummary:
    label: str
    level_v: float
    delta_q_c: float  # charge change from pulse start to the next pulse start (or record end)
    peak_current_a: float  # largest current in the pulse's own polarity (not the discharge)


def pulse_summaries(rd: RunData) -> list[PulseSummary]:
    """ΔQ and peak current for every pulse of a saved run (empty if not computable)."""
    if rd.t is None or "charge" not in rd.derived:
        return []
    t = np.asarray(rd.t, float) - rd.trigger_to_pulse_delay_s
    q = np.asarray(rd.derived["charge"], float)
    i = rd.derived.get("i_used")
    pulses = sorted(rd.pulses, key=lambda p: float(p["t_start_s"]))
    out: list[PulseSummary] = []
    for k, p in enumerate(pulses):
        t0 = float(p["t_start_s"])
        t1 = float(pulses[k + 1]["t_start_s"]) if k + 1 < len(pulses) else t[-1]
        a, b = np.searchsorted(t, [t0, t1])
        b = min(max(b, a + 1), len(t)) - 1
        if a >= len(t):
            continue
        peak = float("nan")
        if i is not None and b > a:
            # the discharge at the falling edge has the opposite sign: look along the pulse
            sign = 1.0 if float(p["level_v"]) >= 0 else -1.0
            seg = np.asarray(i[a : b + 1], float)
            peak = float(seg[np.argmax(seg * sign)])
        out.append(PulseSummary(str(p["label"]), float(p["level_v"]), float(q[b] - q[a]), peak))
    return out


def format_summaries(rows: list[PulseSummary]) -> str:
    if not rows:
        return "(no charge data)"
    lines = [f"{'pulse':<9}{'level':>9}{'ΔQ':>13}{'peak I':>13}"]
    for r in rows:
        lines.append(
            f"{r.label:<9}{r.level_v:>8.3f}V{r.delta_q_c * 1e12:>10.1f} pC"
            f"{r.peak_current_a * 1e3:>10.3f} mA"
        )
    return "\n".join(lines)
