#
# This file is written to the PyMeasure conventions so it can be contributed upstream
# (pymeasure/instruments/tektronix/mso4.py). It must not import easypund.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of this
# software and associated documentation files, under the terms of the MIT license.
#
"""Tektronix 4 Series MSO (MSO44, MSO46, MSO44B, MSO46B, ...) oscilloscopes.

Commands follow the "4/5/6 Series MSO Programmer Manual"; syntax was cross-checked
against the command tree generated from that manual in Tektronix' ``tm_devices`` package.
Short forms are used throughout. The driver assumes ``HEADer OFF`` and ``VERBose ON``
(see :meth:`TektronixMSO4.default_setup`), so query answers carry no header.

Waveform transfer uses signed 16-bit big-endian binary (``DATa:ENCdg RIBinary``,
``DATa:WIDth 2``) read as one IEEE 488.2 definite-length block of exactly the announced
size (no read-until-timeout).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import numpy as np
from pymeasure.instruments import Channel, Instrument, SCPIMixin
from pymeasure.instruments.validators import (
    strict_discrete_set,
    strict_range,
    truncated_range,
)

log = logging.getLogger(__name__)
log.addHandler(logging.NullHandler())

BOOL = {True: 1, False: 0}
TRIGGER_SOURCES = ["CH1", "CH2", "CH3", "CH4", "CH5", "CH6", "CH7", "CH8", "AUX", "LINE"]
ACQUISITION_MODES = {
    "sample": "SAM",
    "peak": "PEAK",
    "hires": "HIR",
    "average": "AVE",
    "envelope": "ENV",
}
ENCODINGS = {
    # encoding -> (numpy dtype for width 1, width 2)
    "RIB": (">i1", ">i2"),
    "RPB": (">u1", ">u2"),
    "SRI": ("<i1", "<i2"),
    "SRP": ("<u1", "<u2"),
}


def _first_word(value: str) -> str:
    return str(value).strip().strip('"').split()[0].upper() if str(value).strip() else ""


def _to_bool(value) -> bool:
    """'1', 'ON', 1.0 (PyMeasure casts numeric answers to float first) -> True."""
    if isinstance(value, (int, float)):
        return value != 0
    v = str(value).strip().upper()
    try:
        return float(v) != 0
    except ValueError:
        return v in ("ON", "TRUE", "RUN")


def _map_prefix(mapping: dict[str, str]):
    """get_process normalizing long-form answers (``HIRES``) to the short form (``HIR``)
    used in ``mapping``'s values; ``map_values`` then maps it back to the key."""
    shorts = sorted(mapping.values(), key=len, reverse=True)

    def process(value):
        word = _first_word(value)
        for short in shorts:
            if word.startswith(short):
                return short
        return word

    return process


@dataclass(frozen=True)
class WaveformPreamble:
    """Scaling information of a waveform transfer (``WFMOutpre`` fields)."""

    bytes_per_point: int
    binary_format: str  # RI | RP | FP
    byte_order: str  # MSB | LSB
    points: int
    x_increment: float
    x_zero: float
    point_offset: float
    y_multiplier: float
    y_offset: float
    y_zero: float
    x_unit: str
    y_unit: str

    FIELDS = "BYT_N?;BN_F?;BYT_O?;NR_P?;XIN?;XZE?;PT_O?;YMU?;YOF?;YZE?;XUN?;YUN?"

    @classmethod
    def parse(cls, reply: str) -> WaveformPreamble:
        parts = [p.strip().strip('"') for p in reply.strip().split(";")]
        if len(parts) != 12:
            raise ValueError(f"Unexpected WFMOutpre reply ({len(parts)} fields): {reply!r}")
        return cls(
            bytes_per_point=int(parts[0]),
            binary_format=parts[1].upper(),
            byte_order=parts[2].upper(),
            points=int(float(parts[3])),
            x_increment=float(parts[4]),
            x_zero=float(parts[5]),
            point_offset=float(parts[6]),
            y_multiplier=float(parts[7]),
            y_offset=float(parts[8]),
            y_zero=float(parts[9]),
            x_unit=parts[10],
            y_unit=parts[11],
        )

    @property
    def dtype(self) -> str:
        endian = ">" if self.byte_order == "MSB" else "<"
        kind = {"RI": "i", "RP": "u", "FP": "f"}[self.binary_format]
        return f"{endian}{kind}{self.bytes_per_point}"

    def scale(self, codes: np.ndarray) -> np.ndarray:
        """Codes -> y values: ``(code - YOFf) * YMUlt + YZEro``."""
        return (
            np.asarray(codes, dtype=np.float64) - self.y_offset
        ) * self.y_multiplier + self.y_zero

    def time_axis(self, n: int | None = None, start: int = 1) -> np.ndarray:
        """``XZEro + XINcr * (k - PT_Off)`` for the transferred points."""
        n = self.points if n is None else n
        k = np.arange(n, dtype=np.float64) + (start - 1)
        return self.x_zero + self.x_increment * (k - self.point_offset)


class MSO4Channel(Channel):
    """An analog input channel (``CH<x>``)."""

    display_enabled = Channel.control(
        "DIS:GLO:CH{ch}:STATE?",
        "DIS:GLO:CH{ch}:STATE %d",
        """Control whether the channel is displayed (and acquired) (bool).
        ``DISplay:GLObal:CH<x>:STATE``""",
        validator=strict_discrete_set,
        map_values=True,
        values=BOOL,
        get_process=lambda v: int(_to_bool(v)),
    )

    scale = Channel.control(
        "CH{ch}:SCA?",
        "CH{ch}:SCA %g",
        """Control the vertical scale in units per division, probe gain included (float).
        ``CH<x>:SCAle``""",
        validator=strict_range,
        values=[1e-6, 1e4],
    )

    offset = Channel.control(
        "CH{ch}:OFFS?",
        "CH{ch}:OFFS %g",
        """Control the vertical offset in units (float). ``CH<x>:OFFSet``""",
    )

    position = Channel.control(
        "CH{ch}:POS?",
        "CH{ch}:POS %g",
        """Control the vertical position in divisions, -5 to 5 (float). ``CH<x>:POSition``""",
        validator=truncated_range,
        values=[-5, 5],
    )

    coupling = Channel.control(
        "CH{ch}:COUP?",
        "CH{ch}:COUP %s",
        """Control the input coupling (str, 'DC', 'AC' or 'DCR' = DC reject).
        ``CH<x>:COUPling``""",
        validator=strict_discrete_set,
        values=["DC", "AC", "DCR"],
        get_process=_first_word,
    )

    termination = Channel.control(
        "CH{ch}:TER?",
        "CH{ch}:TER %s",
        """Control the input termination in Ohm (float, 50 or 1e6). ``CH<x>:TERmination``""",
        validator=strict_discrete_set,
        values=[50, 1e6],
        set_process=lambda v: "50" if float(v) == 50 else "1.0E+6",
        get_process=lambda v: float(v),
    )

    bandwidth = Channel.control(
        "CH{ch}:BAN?",
        "CH{ch}:BAN %s",
        """Control the bandwidth limit in Hz (float), or 'FULL' for no limit. The instrument
        rounds to an available filter. ``CH<x>:BANdwidth``""",
        set_process=lambda v: "FUL" if str(v).upper().startswith("FUL") else f"{float(v):g}",
        get_process=lambda v: float(v),
    )

    invert = Channel.control(
        "CH{ch}:INV?",
        "CH{ch}:INV %d",
        """Control whether the channel is inverted (bool). ``CH<x>:INVert``""",
        validator=strict_discrete_set,
        map_values=True,
        values=BOOL,
        get_process=lambda v: int(_to_bool(v)),
    )

    deskew = Channel.control(
        "CH{ch}:DESK?",
        "CH{ch}:DESK %g",
        """Control the deskew time in s (float). ``CH<x>:DESKew``""",
    )

    external_attenuation = Channel.control(
        "CH{ch}:PROBEF:EXTA?",
        "CH{ch}:PROBEF:EXTA %g",
        """Control the external attenuation factor applied on top of the probe (float,
        e.g. 10 for a 10x non-identified probe). ``CH<x>:PROBEFunc:EXTAtten``""",
        validator=strict_range,
        values=[1e-6, 1e10],
    )

    probe_gain = Channel.measurement(
        "CH{ch}:PRO:GAIN?",
        """Get the gain of the attached probe (float, e.g. 0.1 for a 10x probe).
        ``CH<x>:PRObe:GAIN``""",
    )

    probe_type = Channel.measurement(
        "CH{ch}:PRO:ID:TYP?",
        """Get the type of the attached probe (str). ``CH<x>:PRObe:ID:TYPe``""",
        get_process=lambda v: str(v).strip().strip('"'),
    )

    probe_units = Channel.measurement(
        "CH{ch}:PRO:UNI?",
        """Get the units of the attached probe (str). ``CH<x>:PRObe:UNIts``""",
        get_process=lambda v: str(v).strip().strip('"'),
    )

    label = Channel.control(
        "CH{ch}:LAB:NAM?",
        'CH{ch}:LAB:NAM "%s"',
        """Control the channel label shown on screen (str). ``CH<x>:LABel:NAMe``""",
        get_process=lambda v: str(v).strip().strip('"'),
    )

    clipping = Channel.measurement(
        "CH{ch}:CLIPP?",
        """Get whether the last acquisition clipped (bool). ``CH<x>:CLIPping``""",
        get_process=_to_bool,
    )

    trigger_level = Channel.control(
        "TRIG:A:LEV:CH{ch}?",
        "TRIG:A:LEV:CH{ch} %g",
        """Control the A-trigger level for this channel in units (float).
        ``TRIGger:A:LEVel:CH<x>``""",
    )

    @property
    def total_attenuation(self) -> float:
        """Factor the scope applies to the input voltage: ``external_attenuation /
        probe_gain`` (1.0 for a bare BNC cable)."""
        gain = float(self.probe_gain) or 1.0
        return float(self.external_attenuation) / gain


class TektronixMSO4(SCPIMixin, Instrument):
    """Tektronix 4 Series mixed signal oscilloscope (MSO44/46, also the B variants).

    .. code-block:: python

        scope = TektronixMSO4("TCPIP0::192.168.1.10::inst0::INSTR")
        scope.default_setup()                     # HEADer OFF, VERBose ON, *CLS
        scope.ch_1.display_enabled = True
        scope.ch_1.scale = 0.5
        scope.ch_1.termination = 1e6
        scope.trigger_source = "AUX"
        scope.aux_trigger_level = 1.0
        scope.single_sequence()                   # arm one acquisition
        scope.wait_for_acquisition(timeout=10)
        t, v, pre = scope.read_waveform("CH1")    # numpy arrays in s and V
    """

    ch_1 = Instrument.ChannelCreator(MSO4Channel, 1)
    ch_2 = Instrument.ChannelCreator(MSO4Channel, 2)
    ch_3 = Instrument.ChannelCreator(MSO4Channel, 3)
    ch_4 = Instrument.ChannelCreator(MSO4Channel, 4)

    def __init__(self, adapter, name="Tektronix 4 Series MSO", **kwargs):
        kwargs.setdefault("timeout", 10000)
        super().__init__(adapter, name, **kwargs)

    # ------------------------------------------------------------------ session
    header_enabled = Instrument.control(
        "HEAD?",
        "HEAD %d",
        """Control whether query answers include the command header (bool). ``HEADer``""",
        validator=strict_discrete_set,
        map_values=True,
        values=BOOL,
        get_process=lambda v: int(_to_bool(v)),
    )

    verbose_enabled = Instrument.control(
        "VERB?",
        "VERB %d",
        """Control whether headers are returned in long form (bool). ``VERBose``""",
        validator=strict_discrete_set,
        map_values=True,
        values=BOOL,
        get_process=lambda v: int(_to_bool(v)),
    )

    busy = Instrument.measurement(
        "BUSY?",
        """Get whether the instrument is busy with an acquisition or command (bool).
        ``BUSY``""",
        get_process=_to_bool,
    )

    event_status = Instrument.measurement(
        "*ESR?",
        """Get (and clear) the standard event status register (int). ``*ESR``""",
        cast=int,
    )

    settings = Instrument.measurement(
        "SET?",
        """Get all settings as a sequence of commands (str, can be several kB). ``SET``""",
        get_process=lambda v: ";".join(v) if isinstance(v, list) else str(v),
        separator="\x00",  # do not split the answer
    )

    def default_setup(self):
        """Prepare the session: ``HEADer OFF``, ``VERBose ON``, ``*CLS``."""
        self.write("HEAD 0")
        self.write("VERB 1")
        self.write("*CLS")

    def factory_default(self):
        """Restore factory settings (``FACtory``) and wait for completion."""
        self.write("FAC")
        self.ask("*OPC?")

    def autoset(self):
        """Run autoset (``AUTOS EXEC``)."""
        self.write("AUTOS EXEC")

    def clear_acquisitions(self):
        """Clear acquisitions, measurements and waveforms (``CLEAR``)."""
        self.write("CLEAR")

    def save_setup(self, path):
        """Save the instrument setup to a file on the scope (``SAVe:SETUp "<path>"``)."""
        self.write(f'SAV:SETU "{path}"')

    def recall_setup(self, path="FACTORY"):
        """Recall a setup file, or 'FACTORY' (``RECAll:SETUp``)."""
        arg = "FAC" if str(path).upper().startswith("FAC") else f'"{path}"'
        self.write(f"REC:SETU {arg}")

    # ------------------------------------------------------------------ errors
    def check_errors(self):
        """Read the event queue (``*ESR?`` then ``ALLEv?``) and return error entries.

        Event codes 0 (no events) and 1 (status/info) are not errors.

        :return: list of ``'<code>,"<message>"'`` strings.
        """
        esr = self.event_status
        reply = self.ask("ALLEV?").strip()
        errors = []
        for entry in _split_events(reply):
            code = entry.split(",", 1)[0].strip()
            try:
                if int(code) in (0, 1):
                    continue
            except ValueError:
                pass
            log.error("%s: %s", self.name, entry)
            errors.append(entry)
        if esr & 0b0011_1100 and not errors:
            errors.append(f'{esr},"*ESR? reports an error (command/execution/device/query)"')
        return errors

    # ------------------------------------------------------------------ acquisition
    acquisition_mode = Instrument.control(
        "ACQ:MOD?",
        "ACQ:MOD %s",
        """Control the acquisition mode (str: 'sample', 'peak', 'hires', 'average',
        'envelope'). ``ACQuire:MODe``""",
        validator=strict_discrete_set,
        map_values=True,
        values=ACQUISITION_MODES,
        get_process=_map_prefix(ACQUISITION_MODES),
    )

    acquisition_average_count = Instrument.control(
        "ACQ:NUMAV?",
        "ACQ:NUMAV %d",
        """Control the number of acquisitions averaged in 'average' mode (int).
        ``ACQuire:NUMAVg``""",
        validator=strict_range,
        values=[2, 10240],
        cast=int,
    )

    acquisition_stop_after = Instrument.control(
        "ACQ:STOPA?",
        "ACQ:STOPA %s",
        """Control whether acquisition stops after one sequence (str: 'sequence' or
        'run_stop'). ``ACQuire:STOPAfter``""",
        validator=strict_discrete_set,
        map_values=True,
        values={"sequence": "SEQ", "run_stop": "RUNST"},
        get_process=_map_prefix({"sequence": "SEQ", "run_stop": "RUNST"}),
    )

    acquisition_running = Instrument.control(
        "ACQ:STATE?",
        "ACQ:STATE %d",
        """Control whether acquisitions are running (bool). In single-sequence mode this
        reads False once the sequence is complete. ``ACQuire:STATE``""",
        validator=strict_discrete_set,
        map_values=True,
        values=BOOL,
        get_process=lambda v: int(_to_bool(v)),
    )

    acquisition_count = Instrument.measurement(
        "ACQ:NUMAC?",
        """Get the number of acquisitions since the last start (int). ``ACQuire:NUMACq``""",
        cast=int,
    )

    max_sample_rate = Instrument.measurement(
        "ACQ:MAXS?",
        """Get the maximum real-time sample rate (float). ``ACQuire:MAXSamplerate``""",
    )

    fast_acquisition_enabled = Instrument.control(
        "ACQ:FASTA:STATE?",
        "ACQ:FASTA:STATE %d",
        """Control FastAcq (bool); must be off for waveform transfers. ``ACQuire:FASTAcq``""",
        validator=strict_discrete_set,
        map_values=True,
        values=BOOL,
        get_process=lambda v: int(_to_bool(v)),
    )

    def single_sequence(self):
        """Arm one single-sequence acquisition (``ACQ:STOPA SEQ``, ``ACQ:STATE 1``)."""
        self.acquisition_stop_after = "sequence"
        self.acquisition_running = True

    def run(self):
        """Continuous acquisition (``ACQ:STOPA RUNST``, ``ACQ:STATE 1``)."""
        self.acquisition_stop_after = "run_stop"
        self.acquisition_running = True

    def stop(self):
        """Stop acquiring (``ACQ:STATE 0``)."""
        self.acquisition_running = False

    def wait_for_acquisition(self, timeout=10.0, poll=0.05, should_stop=lambda: False):
        """Poll ``ACQ:STATE?`` until a single sequence is complete.

        :return: True when complete, False if ``should_stop()`` became True.
        :raises TimeoutError: if not complete after ``timeout`` seconds.
        """
        t_end = time.monotonic() + timeout
        while self.acquisition_running:
            if should_stop():
                return False
            if time.monotonic() >= t_end:
                raise TimeoutError(f"Acquisition not complete after {timeout} s")
            time.sleep(poll)
        return True

    # ------------------------------------------------------------------ horizontal
    horizontal_mode = Instrument.control(
        "HOR:MODE?",
        "HOR:MODE %s",
        """Control the horizontal mode (str: 'auto' or 'manual'). ``HORizontal:MODe``""",
        validator=strict_discrete_set,
        map_values=True,
        values={"auto": "AUTO", "manual": "MAN"},
        get_process=_map_prefix({"auto": "AUTO", "manual": "MAN"}),
    )

    horizontal_manual_keeps = Instrument.control(
        "HOR:MODE:MAN:CONFIG?",
        "HOR:MODE:MAN:CONFIG %s",
        """Control what follows a sample-rate change in manual mode (str:
        'scale' -> the horizontal scale changes, 'record_length' -> the record length
        changes). ``HORizontal:MODe:MANual:CONFIGure``""",
        validator=strict_discrete_set,
        map_values=True,
        values={"scale": "HORIZ", "record_length": "RECORDL"},
        get_process=_map_prefix({"scale": "HORIZ", "record_length": "RECORDL"}),
    )

    horizontal_scale = Instrument.control(
        "HOR:MODE:SCA?",
        "HOR:MODE:SCA %g",
        """Control the horizontal scale in s/div (float). ``HORizontal:MODe:SCAle``""",
        validator=strict_range,
        values=[1e-12, 1e3],
    )

    sample_rate = Instrument.control(
        "HOR:MODE:SAMPLER?",
        "HOR:MODE:SAMPLER %g",
        """Control the sample rate in Sa/s (float, manual mode).
        ``HORizontal:MODe:SAMPLERate``""",
        validator=strict_range,
        values=[1e-3, 1e12],
    )

    record_length = Instrument.control(
        "HOR:MODE:RECO?",
        "HOR:MODE:RECO %d",
        """Control the record length in points (int, manual mode).
        ``HORizontal:MODe:RECOrdlength``""",
        validator=strict_range,
        values=[1000, 1e9],
        set_process=lambda v: int(v),
        get_process=lambda v: int(float(v)),
    )

    horizontal_position = Instrument.control(
        "HOR:POS?",
        "HOR:POS %g",
        """Control the trigger position in percent of the record, 0-100 (float).
        ``HORizontal:POSition``""",
        validator=truncated_range,
        values=[0, 100],
    )

    horizontal_delay_enabled = Instrument.control(
        "HOR:DEL:MOD?",
        "HOR:DEL:MOD %d",
        """Control whether horizontal delay mode is on (bool). ``HORizontal:DELay:MODe``""",
        validator=strict_discrete_set,
        map_values=True,
        values=BOOL,
        get_process=lambda v: int(_to_bool(v)),
    )

    horizontal_delay = Instrument.control(
        "HOR:DEL:TIM?",
        "HOR:DEL:TIM %g",
        """Control the horizontal delay in s (float). ``HORizontal:DELay:TIMe``""",
    )

    acquisition_duration = Instrument.measurement(
        "HOR:ACQDURATION?",
        """Get the duration of one acquisition in s (float). ``HORizontal:ACQDURATION``""",
    )

    horizontal_divisions = Instrument.measurement(
        "HOR:DIV?",
        """Get the number of horizontal divisions (float). ``HORizontal:DIVisions``""",
    )

    # ------------------------------------------------------------------ trigger
    trigger_type = Instrument.control(
        "TRIG:A:TYP?",
        "TRIG:A:TYP %s",
        """Control the A-trigger type (str: 'EDGE', 'WID', 'TIMEO', 'RUN', 'WIN', 'LOGI',
        'SETH', 'TRAN', 'BUS'). ``TRIGger:A:TYPe``""",
        validator=strict_discrete_set,
        values=["EDGE", "WID", "TIMEO", "RUN", "WIN", "LOGI", "SETH", "TRAN", "BUS"],
        get_process=_first_word,
    )

    trigger_mode = Instrument.control(
        "TRIG:A:MOD?",
        "TRIG:A:MOD %s",
        """Control the trigger mode (str: 'auto' or 'normal'). ``TRIGger:A:MODe``""",
        validator=strict_discrete_set,
        map_values=True,
        values={"auto": "AUTO", "normal": "NORM"},
        get_process=_map_prefix({"auto": "AUTO", "normal": "NORM"}),
    )

    trigger_source = Instrument.control(
        "TRIG:A:EDGE:SOU?",
        "TRIG:A:EDGE:SOU %s",
        """Control the edge trigger source (str: 'CH1'..'CH8', 'AUX', 'LINE').
        ``TRIGger:A:EDGE:SOUrce``""",
        validator=strict_discrete_set,
        values=TRIGGER_SOURCES,
        get_process=lambda v: _first_word(v)[:4].replace("AUXI", "AUX"),
    )

    trigger_slope = Instrument.control(
        "TRIG:A:EDGE:SLO?",
        "TRIG:A:EDGE:SLO %s",
        """Control the edge slope (str: 'rise', 'fall', 'either'). ``TRIGger:A:EDGE:SLOpe``""",
        validator=strict_discrete_set,
        map_values=True,
        values={"rise": "RIS", "fall": "FALL", "either": "EIT"},
        get_process=_map_prefix({"rise": "RIS", "fall": "FALL", "either": "EIT"}),
    )

    trigger_coupling = Instrument.control(
        "TRIG:A:EDGE:COUP?",
        "TRIG:A:EDGE:COUP %s",
        """Control the edge trigger coupling (str: 'DC', 'HFR', 'LFR', 'NOISE').
        ``TRIGger:A:EDGE:COUPling``""",
        validator=strict_discrete_set,
        values=["DC", "HFR", "LFR", "NOISE"],
        get_process=_map_prefix({k: k for k in ("DC", "HFR", "LFR", "NOISE")}),
    )

    aux_trigger_level = Instrument.control(
        "TRIG:AUXLEV?",
        "TRIG:AUXLEV %g",
        """Control the AUX input trigger level in V (float). ``TRIGger:AUXLevel``""",
    )

    trigger_state = Instrument.measurement(
        "TRIG:STATE?",
        """Get the trigger system state (str: 'ARMED', 'AUTO', 'READY', 'SAVE' or
        'TRIGGER'). ``TRIGger:STATE``""",
        get_process=_first_word,
    )

    def force_trigger(self):
        """Force a trigger event (``TRIG FORC``)."""
        self.write("TRIG FORC")

    # ------------------------------------------------------------------ data transfer
    data_source = Instrument.control(
        "DAT:SOU?",
        "DAT:SOU %s",
        """Control the waveform source for ``CURVe?`` (str, e.g. 'CH1'). ``DATa:SOUrce``""",
        get_process=_first_word,
    )

    data_encoding = Instrument.control(
        "DAT:ENC?",
        "DAT:ENC %s",
        """Control the transfer encoding (str: 'RIB' signed MSB first, 'RPB' unsigned MSB
        first, 'SRI'/'SRP' LSB first, 'ASCI'). ``DATa:ENCdg``""",
        validator=strict_discrete_set,
        values=["RIB", "RPB", "SRI", "SRP", "FPB", "SFP", "ASCI"],
        get_process=_map_prefix({k: k for k in ("RIB", "RPB", "SRI", "SRP", "FPB", "SFP", "ASCI")}),
    )

    data_width = Instrument.control(
        "DAT:WID?",
        "DAT:WID %d",
        """Control the bytes per point (int, 1 or 2). ``DATa:WIDth``""",
        validator=strict_discrete_set,
        values=[1, 2],
        cast=int,
    )

    data_start = Instrument.control(
        "DAT:STAR?",
        "DAT:STAR %d",
        """Control the first point transferred, 1-based (int). ``DATa:STARt``""",
        cast=int,
    )

    data_stop = Instrument.control(
        "DAT:STOP?",
        "DAT:STOP %d",
        """Control the last point transferred (int). ``DATa:STOP``""",
        cast=int,
    )

    available_sources = Instrument.measurement(
        "DAT:SOU:AVAIL?",
        """Get the waveforms available for transfer (list of str). ``DATa:SOUrce:AVAILable``""",
        get_process=lambda v: [s.strip().strip('"') for s in (v if isinstance(v, list) else [v])],
    )

    def waveform_preamble(self):
        """Read the scaling of the next transfer with one compound ``WFMOutpre`` query.

        :return: :class:`WaveformPreamble`
        """
        reply = self.ask(f"WFMO:{WaveformPreamble.FIELDS}")
        return WaveformPreamble.parse(reply)

    def read_ieee_block(self):
        """Read one IEEE 488.2 definite-length block (``#<n><len><data>``) exactly.

        The trailing message terminator is consumed if present.

        :return: the data bytes.
        """
        head = self.read_bytes(2)
        if head[:1] != b"#":
            raise ValueError(f"Expected IEEE block, got {head!r}")
        ndigits = int(head[1:2])
        if ndigits == 0:
            raise ValueError("Indefinite-length blocks are not supported")
        length = int(self.read_bytes(ndigits))
        data = self.read_bytes(length)
        try:
            self.read_bytes(1)  # LF terminator
        except Exception:  # pragma: no cover - some adapters strip it
            log.debug("no terminator after binary block")
        return data

    def read_waveform(self, source="CH1", start=1, stop=None, encoding="RIB", width=2):
        """Transfer one waveform in binary and scale it.

        Command sequence::

            DAT:SOU <source>; DAT:ENC <encoding>; DAT:WID <width>
            DAT:STAR <start>; DAT:STOP <stop or record length>
            WFMO:BYT_N?;BN_F?;BYT_O?;NR_P?;XIN?;XZE?;PT_O?;YMU?;YOF?;YZE?;XUN?;YUN?
            CURV?                           -> #<n><len><data>

        :return: ``(t, y, preamble, codes)`` with ``t`` in s and ``y`` in the source's
            units (volts at the probe tip, probe gain and external attenuation applied).
        """
        if stop is None:
            stop = self.record_length
        self.write(f"DAT:SOU {source}")
        self.write(f"DAT:ENC {encoding}")
        self.write(f"DAT:WID {int(width)}")
        self.write(f"DAT:STAR {int(start)}")
        self.write(f"DAT:STOP {int(stop)}")
        pre = self.waveform_preamble()
        self.write("CURV?")
        raw = self.read_ieee_block()
        codes = np.frombuffer(raw, dtype=pre.dtype)
        if pre.points and codes.size != pre.points:
            log.warning("%s: expected %d points, received %d", self.name, pre.points, codes.size)
        y = pre.scale(codes)
        t = pre.time_axis(codes.size, start)
        return t, y, pre, codes

    def shutdown(self):
        """Stop acquisitions and close the connection."""
        try:
            self.stop()
        except Exception:  # pragma: no cover - best effort
            log.exception("Could not stop acquisition")
        super().shutdown()


def _split_events(reply: str) -> list[str]:
    """Split an ``ALLEv?`` answer ``1,"a";2,"b"`` or ``1,"a",2,"b"`` into entries."""
    entries: list[str] = []
    buf = ""
    in_quotes = False
    for ch in reply:
        if ch == '"':
            in_quotes = not in_quotes
        if ch in ",;" and not in_quotes and buf.count('"') == 2:
            entries.append(buf.strip())
            buf = ""
            continue
        buf += ch
    if buf.strip():
        entries.append(buf.strip())
    return [e for e in entries if e]
