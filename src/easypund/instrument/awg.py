"""AWG controller: :class:`AppConfig` + :class:`Waveform` -> Keysight 81150A settings."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from easypund.config import AppConfig
from easypund.instrument.base import InstrumentController, InstrumentError
from easypund.instrument.drivers import Keysight81150A
from easypund.waveform import Waveform

log = logging.getLogger(__name__)


@dataclass
class AwgApplied:
    """What was actually programmed (read back from the instrument)."""

    channel: int
    frequency_hz: float
    effective_sample_rate_sps: float
    amplitude_v: float
    offset_v: float
    high_v: float
    low_v: float
    load_ohm: float
    n_points: int


class AwgController(InstrumentController):
    """Drives one channel of a Keysight 81150A for single-shot PUND trains."""

    kind = "awg"

    def __init__(self, driver: Keysight81150A, address: str, channel: int = 1, on_event=None):
        super().__init__(driver, address, on_event)
        self.channel_no = channel

    @property
    def channel(self):
        return self.driver.channels[self.channel_no]

    # -------------------------------------------------------------------- errors
    def read_error_queue(self) -> list[str]:
        """Drain ``SYST:ERR?`` (format ``<code>,"<message>"``; 0 = no error)."""
        errors: list[str] = []
        for _ in range(50):
            reply = self.ask(":SYST:ERR?")
            code = reply.split(",", 1)[0].strip()
            try:
                if int(code) == 0:
                    break
            except ValueError:
                errors.append(f"unparsable error reply: {reply!r}")
                break
            errors.append(reply)
        return errors

    # -------------------------------------------------------------------- setup
    def reset(self) -> None:
        self.write("*RST")
        self.write("*CLS")
        self.io("*OPC?", self.driver.wait_until_complete)

    def apply(self, cfg: AppConfig, wf: Waveform) -> AwgApplied:
        """Upload the waveform and configure single-shot triggering; output stays OFF."""
        ch = self.channel
        load = cfg.calibration.awg_output_load_ohm
        self.write("*CLS")
        self.io("output off", setattr, ch, "output", False)
        self.io(
            f"upload {wf.n_points} points + user waveform setup",
            ch.load_user_waveform,
            wf.dac,
            wf.sample_rate_sps,
            wf.high_v,
            wf.low_v,
            load,
        )
        self.io("single-shot trigger setup", ch.configure_single_shot, 1)
        for cmd in cfg.instruments.awg_extra_commands:
            log.warning("%s: sending extra command from config: %s", self.name, cmd)
            self.write(cmd)
        self.io("*OPC?", self.driver.wait_until_complete)
        self.check_errors("waveform upload / configuration")
        return self.read_back(wf.n_points)

    def read_back(self, n_points: int) -> AwgApplied:
        ch = self.channel
        freq = float(self.ask(f":FREQ{self.channel_no}?"))
        amp = float(self.ask(f":VOLT{self.channel_no}?"))
        off = float(self.ask(f":VOLT{self.channel_no}:OFFS?"))
        try:
            load = float(self.ask(f":OUTP{self.channel_no}:LOAD?"))
        except (InstrumentError, ValueError):
            load = float("nan")
        applied = AwgApplied(
            channel=ch.id,
            frequency_hz=freq,
            effective_sample_rate_sps=freq * n_points,
            amplitude_v=amp,
            offset_v=off,
            high_v=off + amp / 2,
            low_v=off - amp / 2,
            load_ohm=load,
            n_points=n_points,
        )
        log.info("%s programmed: %s", self.name, applied)
        return applied

    # -------------------------------------------------------------------- run
    def output_on(self) -> None:
        self.io("output on", setattr, self.channel, "output", True)

    def output_off(self) -> None:
        self.io("output off", setattr, self.channel, "output", False)

    def fire(self) -> None:
        """Software trigger: one shot of the waveform."""
        self.io("*TRG", self.driver.trigger)

    def shutdown_safe(self) -> None:
        """Turn every output off; never raises (FR-11)."""
        for ch in (self.driver.ch_1, self.driver.ch_2):
            try:
                ch.output = False
            except Exception:
                log.exception("%s: could not switch output %s off", self.name, ch.id)
                self.on_event("shutdown_error", f"{self.name}: output {ch.id} off failed")
