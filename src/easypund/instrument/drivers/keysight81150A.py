#
# This file is written to the PyMeasure conventions so it can be contributed upstream
# (pymeasure/instruments/keysight/keysight81150A.py). It must not import easypund.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of this
# software and associated documentation files, under the terms of the MIT license.
#
"""Keysight 81150A Pulse Function Arbitrary Noise Generator.

The 81150A and the 81160A share one User's Guide and one SCPI command tree; this driver
subclasses PyMeasure's :class:`~pymeasure.instruments.keysight.Keysight81160A` and changes
what differs:

* 81150A limits (120 MHz, 10 Vpp into 50 Ω on the high-voltage amplifier).
* Waveform scaling uses ``max(abs(data))`` (the 81160A driver divides by ``max(data)``,
  which inverts or saturates waveforms whose largest magnitude is negative).
* Raw DAC-code upload, explicit byte order, complete arbitrary-waveform setup
  (:meth:`Keysight81150AChannel.load_user_waveform`), single-shot triggering and a safe
  shutdown.

SCPI commands marked ``VERIFY`` in the docstrings were not yet checked against the
instrument's programming reference and must be confirmed on hardware.
"""

from __future__ import annotations

import logging

import numpy as np
from pymeasure.instruments import Instrument
from pymeasure.instruments.keysight.keysight81160A import Keysight81160A, Keysight81160AChannel
from pymeasure.instruments.validators import strict_discrete_set, strict_range

log = logging.getLogger(__name__)
log.addHandler(logging.NullHandler())

MAX_DAC_VALUE = 8191
MAX_ARB_POINTS = 524_288
FREQUENCY_SIN_RANGE = [1e-6, 120e6]
FREQUENCY_RANGE = [1e-6, 120e6]
# Programmed values depend on OUTP:LOAD; the instrument enforces the exact window, so the
# client-side validators only reject values that are impossible for any load.
AMPLITUDE_RANGE = [0.05, 20.0]
OFFSET_RANGE = [-10.0, 10.0]
VOLTAGE_HIGH_RANGE = [-9.95, 10.0]
VOLTAGE_LOW_RANGE = [-10.0, 9.95]
LIMIT_HIGH_RANGE = [-10.0, 10.0]
LIMIT_LOW_RANGE = [-10.0, 10.0]


def dac_codes_from_volts(data, high=None, low=None):
    """Convert voltages to 14-bit DAC codes (-8191..+8191).

    With ``high``/``low`` given, ``low`` maps to -8191 and ``high`` to +8191 (use these as
    ``VOLT:HIGH``/``VOLT:LOW``). Without them, the data is scaled by ``max(abs(data))``
    around 0 (the waveform shape is kept, amplitude set separately).
    """
    data = np.asarray(data, dtype=np.float64)
    if high is None or low is None:
        peak = np.max(np.abs(data)) if data.size else 0.0
        if peak == 0:
            raise ValueError("Waveform is all zeros.")
        codes = np.rint(data / peak * MAX_DAC_VALUE)
    else:
        if not high > low:
            raise ValueError("high must be greater than low")
        offset, half = (high + low) / 2, (high - low) / 2
        codes = np.rint((data - offset) / half * MAX_DAC_VALUE)
    return np.clip(codes, -MAX_DAC_VALUE, MAX_DAC_VALUE).astype(np.int16)


class Keysight81150AChannel(Keysight81160AChannel):
    """A channel of the Keysight 81150A (``{ch}`` is the channel number appended to the root)."""

    frequency_values = FREQUENCY_SIN_RANGE
    amplitude_values = AMPLITUDE_RANGE
    offset_values = OFFSET_RANGE
    voltage_high_values = VOLTAGE_HIGH_RANGE
    voltage_low_values = VOLTAGE_LOW_RANGE

    limit_high = Instrument.control(
        ":VOLT{ch}:LIM:HIGH?",
        ":VOLT{ch}:LIM:HIGH %f",
        """Control the high-level voltage limit in Volts (float).""",
        validator=strict_range,
        values=LIMIT_HIGH_RANGE,
        dynamic=True,
    )

    limit_low = Instrument.control(
        ":VOLT{ch}:LIM:LOW?",
        ":VOLT{ch}:LIM:LOW %f",
        """Control the low-level voltage limit in Volts (float).""",
        validator=strict_range,
        values=LIMIT_LOW_RANGE,
        dynamic=True,
    )

    output_impedance = Instrument.control(
        ":OUTP{ch}:IMP?",
        ":OUTP{ch}:IMP %g",
        """Control the source impedance in Ohms (float, 5 or 50). ``:OUTP<n>:IMP`` (VERIFY)""",
        validator=strict_discrete_set,
        values=[5, 50],
        get_process=lambda v: float(v),
    )

    output_complement = Instrument.control(
        ":OUTP{ch}:COMP?",
        ":OUTP{ch}:COMP %d",
        """Control whether the complementary (inverted) output is enabled (bool).
        ``:OUTP<n>:COMP`` (VERIFY)""",
        validator=strict_discrete_set,
        map_values=True,
        values={True: 1, False: 0},
    )

    output_polarity = Instrument.control(
        ":OUTP{ch}:POL?",
        ":OUTP{ch}:POL %s",
        """Control the output polarity (str, 'NORM' or 'INV'). ``:OUTP<n>:POL`` (VERIFY)""",
        validator=strict_discrete_set,
        values=["NORM", "INV"],
        get_process=lambda v: v.strip()[:4].upper(),
    )

    user_waveform = Instrument.control(
        ":FUNC{ch}:USER?",
        ":FUNC{ch}:USER %s",
        """Control which user waveform is played when :attr:`shape` is 'USER'
        (str, 'VOLATILE' or the name of a stored waveform). ``:FUNC<n>:USER``""",
        get_process=lambda v: v.strip().strip('"'),
    )

    arm_sense = Instrument.control(
        ":ARM:SENS{ch}?",
        ":ARM:SENS{ch} %s",
        """Control whether the arm input reacts to edges or levels (str, 'EDGE' or 'LEV').
        ``:ARM:SENS<n>`` (VERIFY)""",
        validator=strict_discrete_set,
        values=["EDGE", "LEV"],
        get_process=lambda v: v.strip()[:4].upper().replace("LEVE", "LEV"),
    )

    def upload_dac_codes(self, codes):
        """Write raw DAC codes (-8191..+8191) to the channel's volatile memory.

        Issues ``:FORM:BORD NORM`` (big-endian) then ``:DATA<n>:DAC VOLATILE,#<block>``
        with 16-bit signed integers.

        :param codes: array-like of int, 2 to 524288 values in -8191..+8191.
        """
        codes = np.asarray(codes)
        if not 2 <= codes.size <= MAX_ARB_POINTS:
            raise ValueError(f"Waveform length {codes.size} outside 2..{MAX_ARB_POINTS}")
        if codes.min() < -MAX_DAC_VALUE or codes.max() > MAX_DAC_VALUE:
            raise ValueError("DAC codes must be within -8191..+8191")
        self.write(":FORM:BORD NORM")
        self.write_binary_values(
            command=f":DATA{self.id}:DAC VOLATILE,",
            values=codes.astype(np.int16),
            datatype="h",
            is_big_endian=True,
            termination="\n",
        )

    def _preprocess_waveform(self, data):
        """Scale by the largest magnitude (upstream divides by ``max(data)``)."""
        return dac_codes_from_volts(data)

    def load_user_waveform(self, codes, sample_rate, high, low, load=None):
        """Upload DAC codes and configure the channel to play them as a user waveform.

        The 81150A has no sample-clock command for user waveforms: the whole waveform is
        played once per period, so the frequency is set to ``sample_rate / len(codes)``.

        Command sequence::

            :OUTP<n> 0                      (output off while reprogramming)
            :OUTP<n>:LOAD <load>            (if given; >= 1 MΩ is sent as 1E+06)
            :FORM:BORD NORM
            :DATA<n>:DAC VOLATILE,#<block>
            :FUNC<n>:USER VOLATILE
            :FUNC<n> USER
            :FREQ<n> <sample_rate / N>
            :VOLT<n>:OFFS 0                 (avoid transient level-window conflicts)
            :VOLT<n> <high - low>
            :VOLT<n>:OFFS <(high + low) / 2>

        :param codes: DAC codes as from :func:`dac_codes_from_volts` with ``high``/``low``.
        :param sample_rate: desired sample rate in Sa/s.
        :param high: voltage corresponding to code +8191 (into ``load``).
        :param low: voltage corresponding to code -8191 (into ``load``).
        :param load: expected load in Ohm for ``:OUTP:LOAD`` (None keeps the setting).
        :return: the repetition frequency that was set (Hz).
        """
        codes = np.asarray(codes)
        frequency = float(sample_rate) / codes.size
        self.output = False
        if load is not None:
            self.output_load = float(min(load, 1e6))  # 1 MΩ = high-Z
        self.upload_dac_codes(codes)
        self.user_waveform = "VOLATILE"
        self.shape = "USER"
        self.write(f":FREQ{self.id} {frequency:.10g}")
        self.offset = 0.0
        self.amplitude = high - low
        self.offset = (high + low) / 2
        return frequency

    def configure_single_shot(self, count=1):
        """Play ``count`` periods per trigger, triggered by software (``*TRG``).

        Issues ``:ARM:SOUR<n> MAN`` and ``:TRIG<n>:COUN <count>`` (VERIFY: idle level
        between triggers).
        """
        self.trigger_mode = "MAN"
        self.trigger_count = count


class Keysight81150A(Keysight81160A):
    """Keysight 81150A Pulse Function Arbitrary Noise Generator (2 channels, 120 MHz,
    2 GSa/s 14-bit arbitrary, 512 kSa per channel).

    .. code-block:: python

        awg = Keysight81150A("GPIB0::10::INSTR")
        ch = awg.ch_1
        codes = dac_codes_from_volts(volts, high=2.0, low=-2.0)
        ch.load_user_waveform(codes, sample_rate=250e6, high=2.0, low=-2.0, load=50)
        ch.configure_single_shot()
        ch.output = True
        awg.trigger()                    # one shot of the waveform
        awg.shutdown()                   # outputs off
    """

    ch_1 = Instrument.ChannelCreator(Keysight81150AChannel, 1)
    ch_2 = Instrument.ChannelCreator(Keysight81150AChannel, 2)

    frequency_values = FREQUENCY_SIN_RANGE
    amplitude_values = AMPLITUDE_RANGE
    offset_values = OFFSET_RANGE
    voltage_high_values = VOLTAGE_HIGH_RANGE
    voltage_low_values = VOLTAGE_LOW_RANGE

    def __init__(self, adapter, name="Keysight 81150A", **kwargs):
        super().__init__(adapter, name, **kwargs)

    def trigger(self):
        """Send a software trigger (``*TRG``)."""
        self.write("*TRG")

    def wait_until_complete(self):
        """Block until all pending operations finished (``*OPC?``)."""
        return self.ask("*OPC?").strip()

    def shutdown(self):
        """Switch both outputs (and their complements) off, then close the connection."""
        for ch in (self.ch_1, self.ch_2):
            try:
                ch.output = False
            except Exception:  # pragma: no cover - best effort on shutdown
                log.exception("Could not switch off channel %s", ch.id)
        super().shutdown()
