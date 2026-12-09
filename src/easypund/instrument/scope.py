"""Scope controller: :class:`AppConfig` -> Tektronix MSO4 settings, arming and fetching."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

import numpy as np

from easypund.config import AppConfig
from easypund.instrument import limits
from easypund.instrument.base import InstrumentController, InstrumentError
from easypund.instrument.drivers import TektronixMSO4, WaveformPreamble
from easypund.validation import SignalEstimate, auto_timebase, auto_vertical_scale

log = logging.getLogger(__name__)

ACQ_MODES = {"sample": "sample", "hires": "hires", "average": "average"}


@dataclass
class ChannelApplied:
    number: int
    role: str
    scale_v_per_div: float  # at the scope input connector
    scope_scale: float  # as set on the scope (probe gain included)
    offset_v: float
    termination_ohm: float
    coupling: str
    bandwidth_hz: float
    probe_gain: float
    external_attenuation: float
    scope_attenuation: float  # factor the scope applies: input V -> displayed units
    probe_type: str
    config_probe_attenuation: float


@dataclass
class ScopeApplied:
    channels: dict[int, ChannelApplied] = field(default_factory=dict)
    sample_rate_sps: float = 0.0
    record_length: int = 0
    horizontal_scale_s: float = 0.0
    trigger_position_pct: float = 0.0
    pre_trigger_s: float = 0.0
    post_trigger_s: float = 0.0
    acq_mode: str = "sample"
    average_n: int = 1
    trigger_source: str = ""
    trigger_level_v: float = 0.0
    settings: str = ""  # SET? dump, for debugging
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        d = asdict(self)
        d.pop("settings")
        return d


@dataclass
class ChannelData:
    number: int
    role: str
    t: np.ndarray  # s, relative to the trigger
    v_input: np.ndarray  # V at the scope input connector
    codes: np.ndarray
    preamble: WaveformPreamble
    scope_attenuation: float
    clipped: bool = False


def auto_sample_rate(cfg: AppConfig, window_s: float, max_points: int = 10_000_000) -> float:
    """At least the AWG sample rate and 10 points per edge, within the scope's limits."""
    edge = max(min(cfg.waveform.rise_time_s, cfg.waveform.fall_time_s), 1e-12)
    target = max(cfg.waveform.sample_rate_sps, 10.0 / edge)
    target = min(target, limits.SCOPE_MAX_SAMPLE_RATE_SPS, max_points / window_s)
    return max(target, 1e3)


class ScopeController(InstrumentController):
    """Configures a Tektronix 4 Series MSO for one single-sequence PUND capture."""

    kind = "scope"

    def __init__(self, driver: TektronixMSO4, address: str, on_event=None):
        super().__init__(driver, address, on_event)
        self._acq_count_before = 0
        self.applied: ScopeApplied | None = None

    # ------------------------------------------------------------------ session
    def connect(self):
        self.io("HEAD 0;VERB 1;*CLS", self.driver.default_setup)
        return super().connect()

    def read_error_queue(self) -> list[str]:
        return self.io("*ESR?/ALLEV?", self.driver.check_errors)

    def reset(self) -> None:
        self.io("*RST", self.driver.write, "*RST")
        self.io("*OPC?", self.driver.ask, "*OPC?")
        self.io("HEAD 0;VERB 1;*CLS", self.driver.default_setup)

    # ------------------------------------------------------------------ configuration
    def apply(self, cfg: AppConfig, est: SignalEstimate, duration_s: float) -> ScopeApplied:
        d = self.driver
        s = cfg.scope
        applied = ScopeApplied()
        self.io("HEAD 0;VERB 1;*CLS", d.default_setup)
        self.io("ACQ:STATE 0", setattr, d, "acquisition_running", False)
        self.io("ACQ:FASTA:STATE 0", setattr, d, "fast_acquisition_enabled", False)

        for n in limits.SCOPE_CHANNELS:
            chc = s.channels.get(n)
            ch = d.channels[n]
            enabled = bool(chc and chc.enabled)
            self.io(f"DIS:GLO:CH{n}:STATE {int(enabled)}", setattr, ch, "display_enabled", enabled)
            if not enabled:
                continue
            self.io(f"CH{n}:TER", setattr, ch, "termination", chc.termination_ohm)
            self.io(f"CH{n}:COUP", setattr, ch, "coupling", chc.coupling)
            self.io(f"CH{n}:BAN", setattr, ch, "bandwidth", chc.bandwidth_hz or "FULL")
            self.io(f"CH{n}:PROBEF:EXTA", setattr, ch, "external_attenuation", 1.0)
            gain = self._float(self.io(f"CH{n}:PRO:GAIN?", getattr, ch, "probe_gain"), 1.0) or 1.0
            ptype = str(self.io(f"CH{n}:PRO:ID:TYP?", getattr, ch, "probe_type"))
            scope_att = 1.0 / gain
            if abs(scope_att - 1.0) > 1e-6 and abs(scope_att - chc.probe_attenuation) > 1e-6:
                msg = (
                    f"CH{n}: scope reports a {scope_att:g}x probe ({ptype}) but the configuration "
                    f"says {chc.probe_attenuation:g}x; the configuration is used"
                )
                applied.warnings.append(msg)
                self.on_event("warning", msg)
                log.warning("%s: %s", self.name, msg)
            scale_in = chc.vertical_scale_v or auto_vertical_scale(cfg, n, est)
            self.io(f"CH{n}:SCA", setattr, ch, "scale", scale_in * scope_att)
            self.io(f"CH{n}:OFFS", setattr, ch, "offset", chc.offset_v * scope_att)
            self.io(f"CH{n}:POS", setattr, ch, "position", 0)
            self.io(f"CH{n}:LAB:NAM", setattr, ch, "label", chc.role)
            applied.channels[n] = ChannelApplied(
                number=n,
                role=chc.role,
                scale_v_per_div=scale_in,
                scope_scale=scale_in * scope_att,
                offset_v=chc.offset_v,
                termination_ohm=chc.termination_ohm,
                coupling=chc.coupling,
                bandwidth_hz=float("nan"),
                probe_gain=gain,
                external_attenuation=1.0,
                scope_attenuation=scope_att,
                probe_type=ptype,
                config_probe_attenuation=chc.probe_attenuation,
            )

        # acquisition
        self.io("ACQ:MOD", setattr, d, "acquisition_mode", ACQ_MODES[s.acq_mode])
        if s.acq_mode == "average":
            self.io("ACQ:NUMAV", setattr, d, "acquisition_average_count", s.average_n)

        # horizontal: manual mode, fixed scale + sample rate, record length follows
        _, scale = auto_timebase(cfg, duration_s)
        window = scale * limits.SCOPE_HORIZONTAL_DIVISIONS
        rate = s.scope_sample_rate_sps or auto_sample_rate(cfg, window)
        self.io("HOR:MODE MAN", setattr, d, "horizontal_mode", "manual")
        self.io("HOR:MODE:MAN:CONFIG", setattr, d, "horizontal_manual_keeps", "record_length")
        self.io("HOR:DEL:MOD 0", setattr, d, "horizontal_delay_enabled", False)
        self.io("HOR:MODE:SCA", setattr, d, "horizontal_scale", scale)
        self.io("HOR:MODE:SAMPLER", setattr, d, "sample_rate", rate)
        if s.record_length:
            self.io("HOR:MODE:RECO", setattr, d, "record_length", s.record_length)
        position = 100.0 * s.pre_trigger_s / window
        self.io("HOR:POS", setattr, d, "horizontal_position", position)

        # trigger
        self.io("TRIG:A:TYP EDGE", setattr, d, "trigger_type", "EDGE")
        self.io("TRIG:A:MOD NORM", setattr, d, "trigger_mode", "normal")
        if s.trigger_source == "awg_trigger_out":
            self.io("TRIG:A:EDGE:SOU AUX", setattr, d, "trigger_source", "AUX")
            self.io("TRIG:AUXLEV", setattr, d, "aux_trigger_level", s.trigger_level_v)
            src = "AUX"
        else:
            src = f"CH{s.trigger_edge_channel}"
            self.io(f"TRIG:A:EDGE:SOU {src}", setattr, d, "trigger_source", src)
            ch = d.channels[s.trigger_edge_channel]
            att = applied.channels.get(s.trigger_edge_channel)
            factor = att.scope_attenuation if att else 1.0
            self.io(f"TRIG:A:LEV:{src}", setattr, ch, "trigger_level", s.trigger_level_v * factor)
        self.io("TRIG:A:EDGE:SLO", setattr, d, "trigger_slope", s.trigger_slope.lower())
        self.io("TRIG:A:EDGE:COUP DC", setattr, d, "trigger_coupling", "DC")

        for cmd in cfg.instruments.scope_extra_commands:
            log.warning("%s: sending extra command from config: %s", self.name, cmd)
            self.write(cmd)
        self.io("*OPC?", d.ask, "*OPC?")
        self.check_errors("scope configuration")

        # read back what the scope actually did (it rounds rates/scales)
        applied.sample_rate_sps = self._float(
            self.io("HOR:MODE:SAMPLER?", getattr, d, "sample_rate")
        )
        applied.record_length = int(self.io("HOR:MODE:RECO?", getattr, d, "record_length"))
        applied.horizontal_scale_s = self._float(
            self.io("HOR:MODE:SCA?", getattr, d, "horizontal_scale")
        )
        applied.trigger_position_pct = self._float(
            self.io("HOR:POS?", getattr, d, "horizontal_position")
        )
        acq_window = (
            applied.record_length / applied.sample_rate_sps if applied.sample_rate_sps else 0
        )
        applied.pre_trigger_s = acq_window * applied.trigger_position_pct / 100.0
        applied.post_trigger_s = acq_window - applied.pre_trigger_s
        applied.acq_mode = s.acq_mode
        applied.average_n = s.average_n if s.acq_mode == "average" else 1
        applied.trigger_source = src
        applied.trigger_level_v = s.trigger_level_v
        for n, ca in applied.channels.items():
            ch = d.channels[n]
            ca.scope_scale = self._float(self.io(f"CH{n}:SCA?", getattr, ch, "scale"))
            ca.scale_v_per_div = ca.scope_scale / ca.scope_attenuation
            with contextlib.suppress(InstrumentError):
                ca.bandwidth_hz = self._float(self.io(f"CH{n}:BAN?", getattr, ch, "bandwidth"))
        if applied.post_trigger_s < duration_s:
            msg = (
                f"scope window after trigger ({applied.post_trigger_s:.3g} s) is shorter than "
                f"the waveform ({duration_s:.3g} s)"
            )
            applied.warnings.append(msg)
            self.on_event("warning", msg)
        try:
            applied.settings = str(self.io("SET?", getattr, d, "settings"))
        except InstrumentError as exc:
            log.info("%s: SET? failed (%s)", self.name, exc)
        log.info("%s configured: %s", self.name, applied.summary())
        self.applied = applied
        return applied

    @staticmethod
    def _float(value, default: float = float("nan")) -> float:
        try:
            if isinstance(value, list):
                value = value[0]
            return float(value)
        except (TypeError, ValueError, IndexError):
            return default

    # ------------------------------------------------------------------ acquisition
    def arm(self, abort: Callable[[], bool] | None = None, timeout_s: float = 5.0) -> None:
        """Start one single-sequence acquisition and wait until the trigger is READY."""
        d = self.driver
        self._acq_count_before = int(self.io("ACQ:NUMAC?", getattr, d, "acquisition_count"))
        self.io("ACQ:STOPA SEQ;ACQ:STATE 1", d.single_sequence)
        self.wait(
            "wait for trigger READY",
            # ARMED = pre-trigger buffer still filling: a trigger now would be lost
            lambda: self.io("TRIG:STATE?", getattr, d, "trigger_state") == "READY",
            timeout_s,
            abort,
        )
        log.info("%s armed (acquisitions so far: %d)", self.name, self._acq_count_before)

    def is_complete(self) -> bool:
        return not self.io("ACQ:STATE?", getattr, self.driver, "acquisition_running")

    def wait_complete(self, timeout_s: float, abort: Callable[[], bool] | None = None) -> None:
        self.wait(
            "wait for acquisition complete (ACQ:STATE? = 0)", self.is_complete, timeout_s, abort
        )
        log.info("%s acquisition complete", self.name)

    def fetch(self, channels: list[int], roles: dict[int, str]) -> list[ChannelData]:
        """Transfer each enabled channel as one binary block (FR-10)."""
        d = self.driver
        out: list[ChannelData] = []
        record = int(self.io("HOR:MODE:RECO?", getattr, d, "record_length"))
        for n in channels:
            t0 = time.perf_counter()
            t, y, pre, codes = self.io(f"CURV? CH{n}", d.read_waveform, f"CH{n}", 1, record)
            att = (
                self.applied.channels[n].scope_attenuation
                if self.applied and n in self.applied.channels
                else 1.0
            )
            clipped = bool(self.io(f"CH{n}:CLIPP?", getattr, d.channels[n], "clipping"))
            if clipped:
                msg = f"CH{n} ({roles.get(n, '?')}) clipped: increase its vertical scale"
                self.on_event("warning", msg)
                log.warning("%s: %s", self.name, msg)
            log.info(
                "%s: CH%d %d points in %.2f s (ymult %.3g, xincr %.3g)",
                self.name,
                n,
                codes.size,
                time.perf_counter() - t0,
                pre.y_multiplier,
                pre.x_increment,
            )
            out.append(ChannelData(n, roles.get(n, ""), t, y / att, codes, pre, att, clipped))
        self.check_errors("waveform transfer")
        return out

    def stop(self) -> None:
        self.io("ACQ:STATE 0", self.driver.stop)

    def shutdown_safe(self) -> None:
        try:
            self.driver.stop()
        except Exception:
            log.exception("%s: could not stop acquisition", self.name)
            self.on_event("shutdown_error", f"{self.name}: stop failed")
