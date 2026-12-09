"""Pre-flight validation and signal estimates (FR-4, FR-5, FR-8).

Everything here is pure computation on an :class:`~easypund.config.AppConfig`; it runs
before any hardware contact and is what the GUI shows in the validation panel.

Circuit model (see README, "Wiring")::

    AWG (Vs, R_src = 50 Ω) ──┬── sample (C) ──┬── R_sense ── GND
                             drive probe       sense probe

* The AWG is programmed for a load ``R_load`` (``OUTP:LOAD``); its internal source
  voltage is ``Vs = V_set · (R_load + R_src) / R_load``. Once the sample capacitor has
  charged (plateau), no current flows and the sample sees the *open-circuit* voltage
  ``Vs`` — e.g. twice the programmed level when ``R_load = 50 Ω``.
* A sense channel terminated in 50 Ω is in parallel with ``R_sense``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from easypund.config import AppConfig
from easypund.instrument import limits
from easypund.units import format_quantity
from easypund.waveform import DAC_MAX, Waveform, build_waveform, design_points, n_points_for

EPS0 = 8.8541878128e-12

Level = Literal["error", "warning", "info"]


@dataclass(frozen=True)
class Issue:
    level: Level
    field: str  # dotted config path, e.g. "waveform.high_level_v"
    message: str

    def __str__(self) -> str:
        return f"[{self.level.upper()}] {self.field}: {self.message}"


@dataclass
class SignalEstimate:
    """Expected signal amplitudes (order-of-magnitude, used for auto-scaling and checks)."""

    open_circuit_high_v: float
    open_circuit_low_v: float
    sample_capacitance_f: float
    r_sense_effective_ohm: float
    r_total_ohm: float
    peak_current_a: float
    switching_charge_c: float
    peak_sense_resistor_v: float
    peak_sense_amp_v: float
    peak_resistor_power_w: float
    worst_case_peak_power_w: float  # sample shorted (breakdown)
    worst_case_mean_power_w: float
    duty_cycle: float
    duration_s: float
    n_points: int


@dataclass
class ValidationReport:
    issues: list[Issue] = field(default_factory=list)
    estimate: SignalEstimate | None = None
    waveform: Waveform | None = None

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, level: Level, where: str, message: str) -> None:
        self.issues.append(Issue(level, where, message))

    def summary(self) -> str:
        return "\n".join(str(i) for i in self.issues) or "No issues."


# ---------------------------------------------------------------------------- circuit
def open_circuit_voltage(level_v: float, load_ohm: float, source_ohm: float = 50.0) -> float:
    """Voltage at an open (fully charged capacitive) load for a programmed level.

    The 81150A scales its source so that ``level_v`` appears across ``load_ohm``.
    A load >= 1 MΩ is treated as high-Z (factor 1).
    """
    if load_ohm >= 1e6 or math.isinf(load_ohm):
        return level_v
    return level_v * (load_ohm + source_ohm) / load_ohm


def effective_sense_resistance(cfg: AppConfig) -> float:
    """``R_sense`` in parallel with a 50 Ω scope termination on the sense channel (if any)."""
    r = cfg.calibration.r_sense_ohm
    for n in cfg.scope.channels_with_role("sense_resistor")[:1]:
        term = cfg.scope.channels[n].termination_ohm
        if term < 1e6:
            r = r * term / (r + term)
    return r


def sample_capacitance(cfg: AppConfig) -> float:
    c = cfg.calibration
    return EPS0 * c.relative_permittivity * c.electrode_area_m2 / c.film_thickness_m


def duty_cycle(cfg: AppConfig) -> float:
    _, pulses = design_points(cfg.waveform)
    pts, _ = design_points(cfg.waveform)
    total = pts[-1, 0]
    on = sum(p.t_end_s - p.t_start_s for p in pulses)
    return float(on / total) if total > 0 else 0.0


def estimate_signals(cfg: AppConfig) -> SignalEstimate:
    w, cal = cfg.waveform, cfg.calibration
    vh = open_circuit_voltage(w.high_level_v, cal.awg_output_load_ohm, cal.awg_source_impedance_ohm)
    vl = open_circuit_voltage(w.low_level_v, cal.awg_output_load_ohm, cal.awg_source_impedance_ohm)
    vmax = max(abs(vh), abs(vl), abs(w.effective_primer_level_v))
    r_eff = effective_sense_resistance(cfg)
    r_tot = cal.awg_source_impedance_ohm + r_eff
    c = sample_capacitance(cfg)
    edge = max(min(w.rise_time_s, w.fall_time_s), 1e-12)
    i_limit = vmax / r_tot
    i_cap = c * vmax / edge
    q_sw = 2 * cal.expected_pr_c_per_m2 * cal.electrode_area_m2
    t_sw = max(edge, 50e-9, r_tot * c)
    i_sw = q_sw / t_sw
    i_peak = min(i_cap + i_sw, i_limit)
    duty = duty_cycle(cfg)
    worst_peak = i_limit**2 * cal.r_sense_ohm
    return SignalEstimate(
        open_circuit_high_v=vh,
        open_circuit_low_v=vl,
        sample_capacitance_f=c,
        r_sense_effective_ohm=r_eff,
        r_total_ohm=r_tot,
        peak_current_a=i_peak,
        switching_charge_c=q_sw,
        peak_sense_resistor_v=i_peak * r_eff,
        peak_sense_amp_v=i_peak * cal.sense_amp_gain_v_per_a,
        peak_resistor_power_w=i_peak**2 * cal.r_sense_ohm,
        worst_case_peak_power_w=worst_peak,
        worst_case_mean_power_w=worst_peak * duty,
        duty_cycle=duty,
        duration_s=float(design_points(w)[0][-1, 0]),
        n_points=n_points_for(w),
    )


def expected_peak_at_input(cfg: AppConfig, ch: int, est: SignalEstimate) -> float:
    """Expected peak voltage at the scope input connector of channel ``ch``."""
    chc = cfg.scope.channels[ch]
    if chc.role == "drive":
        peak = max(abs(est.open_circuit_high_v), abs(est.open_circuit_low_v))
    elif chc.role == "sense_resistor":
        peak = est.peak_sense_resistor_v
    else:
        peak = est.peak_sense_amp_v
    return peak / max(chc.probe_attenuation, 1e-12)


def auto_vertical_scale(cfg: AppConfig, ch: int, est: SignalEstimate) -> float:
    """V/div so that the expected bipolar peak x margin spans +-4 of the 10 divisions."""
    peak = expected_peak_at_input(cfg, ch, est) * cfg.scope.vertical_margin
    lo, hi = (
        limits.SCOPE_VERTICAL_SCALE_RANGE_50
        if cfg.scope.channels[ch].termination_ohm < 1e6
        else limits.SCOPE_VERTICAL_SCALE_RANGE_1M
    )
    return float(min(max(peak / 4.0, lo), hi))


def auto_timebase(cfg: AppConfig, duration_s: float) -> tuple[float, float]:
    """Return ``(post_trigger_s, s/div)`` covering pre-trigger + the whole train + 5 %."""
    post = cfg.scope.post_trigger_s
    if post is None:
        post = (duration_s + cfg.calibration.trigger_to_pulse_delay_s) * 1.05
    scale = (
        cfg.scope.timebase_s or (cfg.scope.pre_trigger_s + post) / limits.SCOPE_HORIZONTAL_DIVISIONS
    )
    return post, scale


# ------------------------------------------------------------------------- validation
def validate(cfg: AppConfig) -> ValidationReport:
    """Check a configuration against safety limits and instrument capabilities."""
    rep = ValidationReport()
    w, s, cal, safe = cfg.waveform, cfg.scope, cfg.calibration, cfg.safety

    # --- basic waveform sanity (errors here make the rest meaningless)
    if w.sample_rate_sps <= 0:
        rep.add("error", "waveform.sample_rate_sps", "must be > 0")
    if w.pulse_width_s <= 0:
        rep.add("error", "waveform.pulse_width_s", "must be > 0")
    for name in ("rise_time_s", "fall_time_s", "inter_pulse_delay_s", "lead_time_s", "tail_time_s"):
        if getattr(w, name) < 0:
            rep.add("error", f"waveform.{name}", "must be >= 0")
    if w.n_pulse_pairs < 1:
        rep.add("error", "waveform.n_pulse_pairs", "must be >= 1 (2 = classic PUND)")
    if w.primer_pulses < 0:
        rep.add("error", "waveform.primer_pulses", "must be >= 0")
    if w.high_level_v <= 0:
        rep.add("error", "waveform.high_level_v", "positive pulse level must be > 0 V")
    if cal.awg_output_load_ohm <= 0:
        rep.add("error", "calibration.awg_output_load_ohm", "must be > 0")
    if cal.r_sense_ohm <= 0:
        rep.add("error", "calibration.r_sense_ohm", "must be > 0")
    if cal.electrode_area_m2 <= 0 or cal.film_thickness_m <= 0:
        rep.add("error", "calibration", "electrode area and film thickness must be > 0")
    if rep.errors:
        return rep

    if w.low_level_v >= 0:
        rep.add("warning", "waveform.low_level_v", "N/D pulses are not negative")
    if w.n_pulse_pairs % 2:
        rep.add("warning", "waveform.n_pulse_pairs", "odd number of pairs: train ends unbalanced")

    # --- waveform feasibility on the 81150A
    n = n_points_for(w)
    if w.sample_rate_sps > limits.AWG_MAX_SAMPLE_RATE_SPS:
        rep.add(
            "error",
            "waveform.sample_rate_sps",
            f"{w.sample_rate_sps:.3g} Sa/s exceeds the 81150A maximum "
            f"{limits.AWG_MAX_SAMPLE_RATE_SPS:.3g} Sa/s",
        )
    if n > limits.AWG_MAX_ARB_POINTS:
        rep.add(
            "error",
            "waveform.sample_rate_sps",
            f"waveform needs {n} points, 81150A memory holds {limits.AWG_MAX_ARB_POINTS}; "
            "lower the sample rate or shorten the train",
        )
    freq = w.sample_rate_sps / n
    fmin, fmax = limits.AWG_ARB_FREQ_RANGE_HZ
    if not fmin <= freq <= fmax:
        rep.add(
            "error",
            "waveform.sample_rate_sps",
            f"repetition frequency {freq:.3g} Hz outside 81150A range",
        )
    dt = 1.0 / w.sample_rate_sps
    for name in ("rise_time_s", "fall_time_s"):
        if getattr(w, name) < 2 * dt:
            rep.add(
                "warning",
                f"waveform.{name}",
                f"shorter than 2 samples ({2 * dt:.3g} s): edge becomes a step",
            )
    if w.pulse_width_s < 4 * dt:
        rep.add("warning", "waveform.pulse_width_s", "plateau shorter than 4 samples")
    if max(w.rise_time_s, w.fall_time_s) >= w.pulse_width_s:
        rep.add(
            "warning",
            "waveform.rise_time_s",
            "edges are as long as the plateau: switching may happen during the edge",
        )
    if w.inter_pulse_delay_s == 0:
        rep.add("warning", "waveform.inter_pulse_delay_s", "0 s delay: P and U are not separated")
    if w.pulse_width_s > safe.max_pulse_width_s:
        rep.add(
            "error", "waveform.pulse_width_s", f"exceeds safety limit {safe.max_pulse_width_s:g} s"
        )

    est = estimate_signals(cfg)
    rep.estimate = est

    # --- voltages
    vmax = max(
        abs(est.open_circuit_high_v),
        abs(est.open_circuit_low_v),
        abs(
            open_circuit_voltage(
                w.effective_primer_level_v, cal.awg_output_load_ohm, cal.awg_source_impedance_ohm
            )
        ),
    )
    if cal.awg_output_load_ohm < 1e6:
        rep.add(
            "info",
            "calibration.awg_output_load_ohm",
            f"AWG programmed for {cal.awg_output_load_ohm:g} Ω: a charged capacitor sees "
            f"{est.open_circuit_high_v:.3g} V / {est.open_circuit_low_v:.3g} V "
            f"(programmed {w.high_level_v:g} V / {w.low_level_v:g} V)",
        )
    if vmax > safe.max_abs_voltage_v:
        rep.add(
            "error",
            "waveform.high_level_v",
            f"sample would see up to {vmax:.3g} V > safety limit {safe.max_abs_voltage_v:g} V",
        )
    vpp_oc = est.open_circuit_high_v - min(est.open_circuit_low_v, 0.0)
    if vmax > limits.AWG_MAX_OPEN_CIRCUIT_ABS_V or vpp_oc > limits.AWG_MAX_OPEN_CIRCUIT_VPP:
        rep.add(
            "error",
            "waveform.high_level_v",
            f"levels exceed the 81150A output range (±{limits.AWG_MAX_OPEN_CIRCUIT_ABS_V:g} V, "
            f"{limits.AWG_MAX_OPEN_CIRCUIT_VPP:g} Vpp open circuit)",
        )

    # --- duty cycle and resistor power
    if est.duty_cycle > safe.max_duty_cycle:
        rep.add(
            "error",
            "waveform.inter_pulse_delay_s",
            f"duty cycle {est.duty_cycle:.2f} exceeds limit {safe.max_duty_cycle:g}",
        )
    if est.worst_case_mean_power_w > safe.max_resistor_power_w:
        rep.add(
            "error",
            "calibration.r_sense_ohm",
            f"if the sample breaks down, mean power in R_sense would be "
            f"{est.worst_case_mean_power_w:.3g} W > rating {safe.max_resistor_power_w:g} W",
        )
    elif est.peak_resistor_power_w > safe.max_resistor_power_w:
        rep.add(
            "warning",
            "calibration.r_sense_ohm",
            f"expected peak power in R_sense {est.peak_resistor_power_w:.3g} W exceeds rating "
            f"{safe.max_resistor_power_w:g} W (short pulses only)",
        )
    rep.add(
        "info",
        "calibration.r_sense_ohm",
        f"expected peak current {est.peak_current_a:.3g} A, "
        f"peak V_R {est.peak_sense_resistor_v:.3g} V, "
        f"sample C ≈ {est.sample_capacitance_f:.3g} F",
    )

    # --- 14-bit quantization vs. smallest level
    try:
        wf = build_waveform(w)
        rep.waveform = wf
        step = wf.quantization_step_v
        smallest = min(abs(w.high_level_v), abs(w.low_level_v) or abs(w.high_level_v))
        rep.add(
            "info",
            "waveform",
            f"{wf.n_points} points, AWG frequency {wf.repetition_frequency_hz:.6g} Hz, "
            f"DAC step {step * 1e3:.3g} mV (±{DAC_MAX} codes)",
        )
        if step > 0.01 * smallest:
            rep.add("warning", "waveform", f"DAC step {step:.3g} V is > 1 % of the smallest level")
    except ValueError as exc:
        rep.add("error", "waveform", str(exc))

    # --- scope channel mapping
    drives = s.channels_with_role("drive")
    if not drives:
        rep.add("error", "scope.channels", "no enabled channel with role 'drive'")
    sources = s.channels_with_role(cal.current_source)
    if not sources:
        rep.add(
            "error",
            "calibration.current_source",
            f"current source '{cal.current_source}' has no enabled scope channel",
        )
    for role in ("drive", "sense_resistor", "sense_amp"):
        chans = s.channels_with_role(role)
        if len(chans) > 1:
            rep.add(
                "warning",
                "scope.channels",
                f"several channels with role '{role}': CH{chans[0]} is used",
            )
    if cal.current_source == "sense_amp" and cal.sense_amp_gain_v_per_a <= 0:
        rep.add(
            "error",
            "calibration.sense_amp_gain_v_per_a",
            "must be > 0 when the sense amplifier is used",
        )
    for ch, chc in sorted(s.channels.items()):
        if not chc.enabled:
            continue
        where = f"scope.channels.{ch}"
        if chc.termination_ohm not in limits.SCOPE_TERMINATIONS_OHM:
            rep.add("error", f"{where}.termination_ohm", "must be 50 or 1e6")
            continue
        if chc.probe_attenuation <= 0:
            rep.add("error", f"{where}.probe_attenuation", "must be > 0")
            continue
        peak_in = expected_peak_at_input(cfg, ch, est)
        if chc.termination_ohm == 50.0:
            if chc.role == "drive":
                rep.add(
                    "warning",
                    f"{where}.termination_ohm",
                    "50 Ω termination on the drive node loads the sample circuit",
                )
            if chc.role == "sense_resistor":
                rep.add(
                    "info",
                    f"{where}.termination_ohm",
                    "50 Ω input in parallel with R_sense: effective "
                    f"{est.r_sense_effective_ohm:g} Ω",
                )
            if peak_in > limits.SCOPE_MAX_INPUT_50OHM_V:
                rep.add(
                    "error",
                    f"{where}.termination_ohm",
                    f"expected {peak_in:.3g} V exceeds the 50 Ω input limit",
                )
        if chc.vertical_scale_v is not None and peak_in > 4.9 * chc.vertical_scale_v:
            rep.add(
                "warning",
                f"{where}.vertical_scale_v",
                f"expected peak {peak_in:.3g} V will clip at {chc.vertical_scale_v:g} V/div",
            )

    if s.trigger_source == "edge" and not (
        s.trigger_edge_channel in s.channels and s.channels[s.trigger_edge_channel].enabled
    ):
        rep.add("error", "scope.trigger_edge_channel", "edge trigger channel is not enabled")
    if s.acq_mode == "average" and s.average_n < 2:
        rep.add("error", "scope.average_n", "average mode needs average_n >= 2")
    if s.acq_mode == "average":
        rep.add(
            "info",
            "scope.acq_mode",
            "average mode re-triggers the AWG average_n times (single sweep each)",
        )
    if s.timeout_s < est.duration_s:
        rep.add("error", "scope.timeout_s", "shorter than the waveform")
    return rep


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
