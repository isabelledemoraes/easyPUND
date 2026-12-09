"""Simulated instruments (NFR-3): SCPI-speaking PyMeasure adapters + a circuit model.

The real drivers run unchanged on top of these adapters, so a simulated run exercises
the same SCPI strings, binary blocks and parsing as a run on hardware.

* :class:`SimBench` models the circuit (AWG source + 50 Ω, ferroelectric capacitor with
  switching, leakage, R_sense, optional sense amplifier) and links the simulated AWG to
  the simulated scope: ``*TRG`` on the AWG produces the transients the scope captures.
* Fault injection (M7): every adapter can be told to time out, disconnect, or push SCPI
  errors on a given command (:meth:`SimScpiAdapter.inject`).
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from pymeasure.adapters import Adapter

log = logging.getLogger(__name__)

AWG_IDN = "Agilent Technologies,81150A,SIM00001,2.0.0.0-2.0"
SCOPE_IDN = "TEKTRONIX,MSO44,SIM00002,CF:91.1CT FV:2.4.1.1234"
SIM_AWG_ADDRESS = "SIM::AWG::INSTR"
SIM_SCOPE_ADDRESS = "SIM::SCOPE::INSTR"


class SimulatedDisconnect(ConnectionError):
    pass


@dataclass
class Fault:
    """One injected fault: ``kind`` is 'timeout', 'disconnect' or 'scpi_error'."""

    pattern: str  # regex matched against the normalized command header
    kind: str
    count: int = 1  # how many times it fires (-1 = forever)
    message: str = '-222,"Data out of range"'


class SimScpiAdapter(Adapter):
    """Minimal SCPI instrument: subclasses implement :meth:`handle`."""

    idn = "SIM,INSTRUMENT,0,0"

    def __init__(self, bench: SimBench | None = None, **kwargs):
        super().__init__(**kwargs)
        self.bench = bench or SimBench()
        self.state: dict[str, str] = {}
        self.errors: list[str] = []
        self.faults: list[Fault] = []
        self.connected = True
        self._out: bytes = b""
        self.lock = threading.RLock()
        self.history: list[str] = []

    # ----------------------------------------------------------- fault injection
    def inject(
        self, pattern: str, kind: str = "timeout", count: int = 1, message: str = ""
    ) -> None:
        f = Fault(pattern, kind, count)
        if message:
            f.message = message
        self.faults.append(f)

    def _check_faults(self, header: str) -> None:
        if not self.connected:
            raise SimulatedDisconnect(f"simulated instrument disconnected ({header})")
        for f in self.faults:
            if f.count != 0 and re.search(f.pattern, header):
                if f.count > 0:
                    f.count -= 1
                if f.kind == "timeout":
                    raise TimeoutError(f"simulated timeout on {header}")
                if f.kind == "disconnect":
                    self.connected = False
                    raise SimulatedDisconnect(f"simulated disconnect on {header}")
                if f.kind == "scpi_error":
                    self.errors.append(f.message)

    # ----------------------------------------------------------- adapter interface
    def _write(self, command: str, **kwargs) -> None:
        with self.lock:
            replies: list[str | bytes] = []
            for part in split_commands(command):
                reply = self._dispatch(part.encode(), None)
                if reply is not None:
                    replies.append(reply)
            if not replies:
                return
            if len(replies) == 1 and isinstance(replies[0], bytes):
                self._out += replies[0]
            else:  # compound query: one line, answers separated by ';'
                text = ";".join(r.decode() if isinstance(r, bytes) else str(r) for r in replies)
                self._out += (text + "\n").encode()

    def _write_bytes(self, content: bytes, **kwargs) -> None:
        with self.lock:
            m = re.match(rb"([^#]*?)\s*,?\s*(#(\d)(\d+))", content)
            if m and b"#" in content:
                head = m.group(1).strip().rstrip(b",")
                ndig = int(m.group(3))
                start = m.start(2) + 2
                length = int(content[start : start + ndig])
                data = content[start + ndig : start + ndig + length]
                reply = self._dispatch(head, data)
                if reply is not None:
                    self._out += reply if isinstance(reply, bytes) else (str(reply) + "\n").encode()
            else:
                self._write(content.decode().strip())

    def _read(self, **kwargs) -> str:
        with self.lock:
            if not self.connected:
                raise SimulatedDisconnect("simulated instrument disconnected (read)")
            out, self._out = self._out, b""
            return out.decode(errors="replace").rstrip("\n")

    def _read_bytes(self, count: int, break_on_termchar: bool = False, **kwargs) -> bytes:
        with self.lock:
            if not self.connected:
                raise SimulatedDisconnect("simulated instrument disconnected (read)")
            if count < 0:
                count = len(self._out)
            out, self._out = self._out[:count], self._out[count:]
            if len(out) < count:
                raise TimeoutError("simulated timeout: not enough bytes to read")
            return out

    def flush_read_buffer(self) -> None:
        self._out = b""

    def close(self) -> None:
        pass

    # ----------------------------------------------------------- dispatch
    def _dispatch(self, raw: bytes, block: bytes | None) -> str | bytes | None:
        text = raw.decode(errors="replace").strip()
        if not text:
            return None
        header, _, args = text.partition(" ")
        header = header.lstrip(":").upper()
        self.history.append(text if block is None else f"{text} <{len(block)} bytes>")
        self._check_faults(header)
        return self.handle(header, args.strip(), block)

    def handle(self, header: str, args: str, block: bytes | None) -> str | bytes | None:
        """Common IEEE 488.2 commands + a generic settings store."""
        if header == "*IDN?":
            return self.idn
        if header == "*OPT?":
            return "0"
        if header == "*OPC?":
            return "1"
        if header in ("*CLS",):
            self.errors.clear()
            return None
        if header == "*RST":
            self.state.clear()
            self.on_reset()
            return None
        if header.endswith("?"):
            key = header[:-1]
            if key in self.state:
                return self.state[key]
            return self.default_query(key, args)
        self.state[header] = args
        return None

    def on_reset(self) -> None:
        pass

    def default_query(self, key: str, args: str) -> str:
        self.errors.append(f'-113,"Undefined header; {key}?"')
        return "0"

    def push_error(self, err: str) -> None:
        log.debug("%s: simulated error %s", type(self).__name__, err)
        self.errors.append(err)


def split_commands(command: str) -> list[str]:
    """Split a ';'-joined SCPI message (no quoted-string support needed here)."""
    parts = [p.strip() for p in command.split(";")]
    out: list[str] = []
    prefix = ""
    for p in parts:
        if not p:
            continue
        if p.startswith((":", "*")) or not prefix:
            out.append(p)
        else:  # relative to the previous header's parent node
            out.append(prefix + p)
        head = out[-1].split(" ")[0]
        prefix = head.rsplit(":", 1)[0] + ":" if ":" in head.lstrip(":") else ""
    return out


# =============================================================================== bench
@dataclass
class SampleModel:
    """Ferroelectric capacitor model used by the simulator."""

    area_m2: float = (100e-6) ** 2
    thickness_m: float = 100e-9
    eps_r: float = 30.0
    pr_c_per_m2: float = 0.2  # remanent polarization
    coercive_v: float = 1.2
    switching_tau_s: float = 40e-9
    leakage_ohm: float = 5e8
    initial_polarization_sign: int = 1

    @property
    def capacitance_f(self) -> float:
        return 8.8541878128e-12 * self.eps_r * self.area_m2 / self.thickness_m


@dataclass
class Shot:
    """One simulated output of the AWG through the circuit (times from the trigger)."""

    t: np.ndarray
    signals: dict[str, np.ndarray]  # 'drive', 'sense_resistor', 'sense_amp', 'current'


@dataclass
class SimBench:
    """The simulated wiring: AWG channel -> sample -> R_sense, probed by the scope."""

    r_sense_ohm: float = 50.0
    source_ohm: float = 50.0
    sense_amp_gain_v_per_a: float = 100.0
    sample: SampleModel = field(default_factory=SampleModel)
    trigger_to_pulse_delay_s: float = 20e-9
    noise_v: float = 1e-3
    # scope channel -> signal name ('drive', 'sense_resistor', 'sense_amp' or None)
    wiring: dict[int, str | None] = field(
        default_factory=lambda: {1: "drive", 2: "sense_resistor", 3: "sense_amp", 4: None}
    )
    max_steps: int = 400_000
    seed: int = 1234

    def __post_init__(self) -> None:
        self.awg: SimAWGAdapter | None = None
        self.scope = None  # SimScopeAdapter, set by the scope adapter
        self.polarization = self.sample.initial_polarization_sign * self.sample.pr_c_per_m2
        self.shots_fired = 0
        self.last_shot: Shot | None = None
        self.rng = np.random.default_rng(self.seed)
        self.listeners: list[Callable[[Shot], None]] = []

    # ------------------------------------------------------------------ AWG side
    def fire(self, source_v: np.ndarray, sample_rate: float) -> Shot:
        """Propagate one shot of the AWG source voltage through the circuit."""
        shot = self.simulate(source_v, sample_rate)
        self.shots_fired += 1
        self.last_shot = shot
        for cb in list(self.listeners):
            cb(shot)
        return shot

    def sense_termination_ohm(self) -> float:
        if self.scope is None:
            return 1e6
        for ch, sig in self.wiring.items():
            if sig == "sense_resistor":
                return self.scope.termination(ch)
        return 1e6

    def simulate(self, source_v: np.ndarray, sample_rate: float) -> Shot:
        """Implicit-Euler solution of the series circuit (stable for any time step)."""
        m = self.sample
        n_src = source_v.size
        sub = max(1, min(8, self.max_steps // max(n_src, 1)))
        dt = 1.0 / (sample_rate * sub)
        vs = np.repeat(source_v, sub)
        term = self.sense_termination_ohm()
        r_eff = (
            self.r_sense_ohm if term >= 1e6 else self.r_sense_ohm * term / (self.r_sense_ohm + term)
        )
        r_tot = self.source_ohm + r_eff
        c = m.capacitance_f
        a_area = m.area_m2
        ps = m.pr_c_per_m2
        v_samp = 0.0
        p = self.polarization
        n = vs.size
        i_out = np.empty(n)
        vsamp_out = np.empty(n)
        denom = c / dt + 1.0 / r_tot + 1.0 / m.leakage_ohm
        k_sw = dt / m.switching_tau_s
        for k in range(n):
            # switching current from the previous step's sample voltage (explicit)
            dp = 0.0
            if v_samp > m.coercive_v and p < ps:
                dp = (ps - p) * (1 - math.exp(-k_sw))
            elif v_samp < -m.coercive_v and p > -ps:
                dp = (-ps - p) * (1 - math.exp(-k_sw))
            p += dp
            i_sw = a_area * dp / dt
            v_samp = (c * v_samp / dt + vs[k] / r_tot - i_sw) / denom
            i = (vs[k] - v_samp) / r_tot
            i_out[k] = i
            vsamp_out[k] = v_samp
        self.polarization = p
        i_out = i_out.reshape(n_src, sub).mean(axis=1)
        vs_c = source_v
        t = np.arange(n_src) / sample_rate + self.trigger_to_pulse_delay_s
        signals = {
            "drive": vs_c - i_out * self.source_ohm,
            "sense_resistor": i_out * r_eff,
            "sense_amp": i_out * self.sense_amp_gain_v_per_a,
            "current": i_out,
        }
        return Shot(t=t, signals=signals)


# ================================================================================ AWG
@dataclass
class _AwgChannel:
    output: bool = False
    load: float = 50.0
    shape: str = "SIN"
    user: str = "VOLATILE"
    frequency: float = 1e3
    amplitude: float = 1.0
    offset: float = 0.0
    arm_source: str = "IMM"
    count: int = 1
    dac: np.ndarray | None = None


class SimAWGAdapter(SimScpiAdapter):
    """Simulated Keysight 81150A (the subset of SCPI used by the driver)."""

    idn = AWG_IDN

    def __init__(self, bench: SimBench | None = None, **kwargs):
        super().__init__(bench, **kwargs)
        self.bench.awg = self
        self.ch = {1: _AwgChannel(), 2: _AwgChannel()}
        self.byte_order = "NORM"

    def on_reset(self) -> None:
        self.ch = {1: _AwgChannel(), 2: _AwgChannel()}

    def handle(self, header, args, block):
        m = re.fullmatch(r"([A-Z*:]+?)(\d?)((?::[A-Z]+)*)(\?)?", header)
        if header in ("SYST:ERR?", "SYSTEM:ERROR?"):
            return self.errors.pop(0) if self.errors else '0,"No error"'
        if header == "*TRG":
            self.trigger()
            return None
        if header == "FORM:BORD":
            self.byte_order = args.upper()
            return None
        if not m:
            return super().handle(header, args, block)
        root, num, sub, q = m.group(1), m.group(2), m.group(3), m.group(4)
        # roots with the channel number in the middle, e.g. ARM:SOUR1 / TRIG1:COUN
        mm = re.fullmatch(r"(ARM:SOUR|ARM:SENS)(\d?)(\?)?", header)
        if mm:
            c = self.ch[int(mm.group(2) or 1)]
            if mm.group(3):
                return c.arm_source if mm.group(1) == "ARM:SOUR" else "EDGE"
            if mm.group(1) == "ARM:SOUR":
                c.arm_source = args.upper()
            return None
        c = self.ch.get(int(num or 1))
        if c is None:
            self.push_error('-114,"Header suffix out of range"')
            return None
        key = root + sub
        if key == "OUTP":
            if q:
                return "1" if c.output else "0"
            c.output = args.strip().upper() in ("1", "ON")
            return None
        if key == "OUTP:LOAD":
            if q:
                return f"{c.load:+.6E}"
            c.load = float(args)
            return None
        if key == "DATA:DAC":
            if block is None:
                self.push_error('-161,"Invalid block data"')
                return None
            dtype = ">i2" if self.byte_order == "NORM" else "<i2"
            codes = np.frombuffer(block, dtype=dtype).astype(np.int16)
            if codes.min() < -8191 or codes.max() > 8191:
                self.push_error('-222,"Data out of range"')
                return None
            c.dac = codes
            return None
        if key == "FUNC:USER":
            if q:
                return c.user
            c.user = args.strip().strip('"').upper()
            return None
        if key == "FUNC":
            if q:
                return c.shape
            c.shape = args.strip().upper()
            return None
        if key == "FREQ":
            if q:
                return f"{c.frequency:+.10E}"
            f = float(args)
            if not 1e-6 <= f <= 120e6:
                self.push_error('-222,"Data out of range; FREQ"')
                return None
            c.frequency = f
            return None
        if key == "VOLT":
            if q:
                return f"{c.amplitude:+.6E}"
            self._set_levels(c, float(args), c.offset)
            return None
        if key == "VOLT:OFFS":
            if q:
                return f"{c.offset:+.6E}"
            self._set_levels(c, c.amplitude, float(args))
            return None
        if key == "TRIG:COUN":
            if q:
                return str(c.count)
            c.count = int(float(args))
            return None
        return super().handle(header, args, block)

    def _set_levels(self, c: _AwgChannel, amplitude: float, offset: float) -> None:
        """Enforce the output window for the configured load (open-circuit ±10 V)."""
        factor = 1.0 if c.load >= 1e6 else (c.load + 50.0) / c.load
        hi = (offset + amplitude / 2) * factor
        lo = (offset - amplitude / 2) * factor
        if amplitude * factor > 20.0 + 1e-9 or max(abs(hi), abs(lo)) > 10.0 + 1e-9:
            self.push_error('-222,"Data out of range; level window"')
            return
        c.amplitude, c.offset = amplitude, offset

    def source_voltage(self, ch: int = 1) -> tuple[np.ndarray, float]:
        """Open-circuit source voltage of one period of the user waveform."""
        c = self.ch[ch]
        if c.dac is None:
            raise RuntimeError("no user waveform loaded")
        v_prog = c.dac.astype(float) / 8191 * c.amplitude / 2 + c.offset
        factor = 1.0 if c.load >= 1e6 else (c.load + 50.0) / c.load
        return v_prog * factor, c.frequency * c.dac.size

    def trigger(self) -> None:
        for n, c in self.ch.items():
            if c.output and c.shape == "USER" and c.dac is not None and c.arm_source == "MAN":
                vs, fs = self.source_voltage(n)
                vs = np.tile(vs, max(c.count, 1))
                self.bench.fire(vs, fs)
                return
        log.info("SimAWG: *TRG ignored (no output in triggered USER mode)")


def make_sim_awg(bench: SimBench | None = None):
    from easypund.instrument.drivers import Keysight81150A

    return Keysight81150A(SimAWGAdapter(bench))


# ============================================================================== scope
SCOPE_RATES = sorted({m * 10.0**e for e in range(0, 10) for m in (1, 1.25, 2, 2.5, 3.125, 5, 6.25)})
SCOPE_MAX_RATE = 6.25e9


@dataclass
class _ScopeChannel:
    display: bool = False
    scale: float = 0.1
    offset: float = 0.0
    position: float = 0.0
    coupling: str = "DC"
    termination: float = 1e6
    bandwidth: float = 1.5e9
    exta: float = 1.0
    trig_level: float = 0.0
    label: str = ""
    probe_gain: float = 1.0  # 0.1 simulates an identified 10x probe
    clipped: bool = False
    codes: np.ndarray | None = None


class SimScopeAdapter(SimScpiAdapter):
    """Simulated Tektronix MSO44 (the subset of SCPI used by the driver)."""

    idn = SCOPE_IDN

    def __init__(self, bench: SimBench | None = None, **kwargs):
        super().__init__(bench, **kwargs)
        self.bench.scope = self
        self.bench.listeners.append(self.on_shot)
        self.on_reset()

    def on_reset(self) -> None:
        self.ch = {n: _ScopeChannel(display=(n == 1)) for n in (1, 2, 3, 4)}
        self.s = {
            "HEAD": "1",
            "VERB": "1",
            "ACQ:MOD": "SAMPLE",
            "ACQ:NUMAV": "16",
            "ACQ:STOPA": "RUNSTOP",
            "ACQ:FASTA:STATE": "0",
            "HOR:MODE": "AUTO",
            "HOR:MODE:MAN:CONFIG": "HORIZONTALSCALE",
            "HOR:POS": "50",
            "HOR:DEL:MOD": "0",
            "HOR:DEL:TIM": "0",
            "TRIG:A:TYP": "EDGE",
            "TRIG:A:MOD": "AUTO",
            "TRIG:A:EDGE:SOU": "CH1",
            "TRIG:A:EDGE:SLO": "RISE",
            "TRIG:A:EDGE:COUP": "DC",
            "TRIG:AUXLEV": "0",
            "DAT:SOU": "CH1",
            "DAT:ENC": "RIBINARY",
            "DAT:WID": "1",
            "DAT:STAR": "1",
            "DAT:STOP": "10000",
        }
        self.scale = 1e-6
        self.rate = 1.25e9
        self.record = 12500
        self.running = False
        self.sequence = False
        self.trig_state = "SAVE"
        self.numacq = 0
        self.avg_count = 0
        self._avg: dict[int, np.ndarray] = {}

    def termination(self, ch: int) -> float:
        return self.ch[ch].termination

    # ------------------------------------------------------------------ helpers
    def _bool(self, args: str) -> bool:
        return args.strip().upper() in ("1", "ON", "RUN")

    def _update_record(self) -> None:
        divs = 10
        if self.s["HOR:MODE"].startswith("MAN"):
            self.record = round(self.scale * divs * self.rate)
        else:
            self.record = 12500
            self.rate = self.record / (self.scale * divs)
        self.record = max(1000, min(self.record, 62_500_000))

    def _x_zero(self) -> float:
        duration = self.record / self.rate
        return -float(self.s["HOR:POS"]) / 100.0 * duration

    def _mode(self) -> str:
        return self.s["ACQ:MOD"][:3].upper()

    # ------------------------------------------------------------------ dispatch
    def handle(self, header, args, block):
        q = header.endswith("?")
        h = header[:-1] if q else header
        if h in ("*ESR",) and q:
            return "16" if self.errors else "0"
        if h == "ALLEV" and q:
            if not self.errors:
                return '0,"No events to report - queue empty"'
            out = ",".join(self.errors)
            self.errors.clear()
            return out
        if h == "BUSY" and q:
            return "1" if self.running else "0"
        if h == "SET" and q:
            return ";".join(f":{k} {v}" for k, v in self.s.items())
        if h == "FAC":
            self.on_reset()
            return None
        if h == "CLEAR":
            for c in self.ch.values():
                c.codes = None
            return None
        if h == "TRIG" and args.upper().startswith("FORC"):
            self.on_shot(None)
            return None
        if h == "TRIG:STATE" and q:
            return self.trig_state
        if h == "ACQ:STATE":
            if q:
                return "1" if self.running else "0"
            if self._bool(args):
                self.running = True
                self.sequence = self.s["ACQ:STOPA"].upper().startswith("SEQ")
                self.trig_state = "READY"
                self.avg_count = 0
                self._avg = {}
            else:
                self.running = False
                self.trig_state = "SAVE"
            return None
        if h == "ACQ:NUMAC" and q:
            return str(self.numacq)
        if h == "ACQ:MAXS" and q:
            return f"{SCOPE_MAX_RATE:.4E}"
        if h == "HOR:MODE:SCA":
            if q:
                return f"{self.scale:.4E}"
            self.scale = float(args)
            self._update_record()
            return None
        if h == "HOR:MODE:SAMPLER":
            if q:
                return f"{self.rate:.4E}"
            want = min(float(args), SCOPE_MAX_RATE)
            self.rate = min(SCOPE_RATES, key=lambda r: abs(math.log(r / want)))
            self._update_record()
            return None
        if h == "HOR:MODE:RECO":
            if q:
                return str(self.record)
            self.record = int(float(args))
            return None
        if h == "HOR:ACQDURATION" and q:
            return f"{self.record / self.rate:.4E}"
        if h == "HOR:DIV" and q:
            return "10"
        if h.startswith("WFMO:") and q:
            return self._preamble_field(h[5:])
        if h == "CURV" and q:
            return self._curve()
        m = re.fullmatch(r"(?:DIS:GLO:)?CH(\d)(?::(.*))?", h)
        if m:
            return self._channel(int(m.group(1)), m.group(2) or "", q, args)
        m = re.fullmatch(r"TRIG:A:LEV:CH(\d)", h)
        if m:
            c = self.ch[int(m.group(1))]
            if q:
                return f"{c.trig_level:.4E}"
            c.trig_level = float(args)
            return None
        if h in self.s:
            if q:
                return self.s[h]
            self.s[h] = args.strip().strip('"').upper()
            if h == "HOR:MODE":
                self._update_record()
            return None
        if h in ("HEAD", "VERB", "AUTOS", "SAV:SETU", "REC:SETU"):
            return None
        return super().handle(header, args, block)

    def _channel(self, n: int, sub: str, q: bool, args: str):
        c = self.ch.get(n)
        if c is None:
            self.push_error('-114,"Header suffix out of range"')
            return None
        sub = sub.upper()
        num = {
            "SCA": "scale",
            "OFFS": "offset",
            "POS": "position",
            "DESK": None,
            "PROBEF:EXTA": "exta",
            "TER": "termination",
        }
        if sub == "STATE":
            if q:
                return "1" if c.display else "0"
            c.display = self._bool(args)
            return None
        if sub in num:
            attr = num[sub]
            if attr is None:
                return "0" if q else None
            if q:
                return f"{getattr(c, attr):.6E}"
            val = float(args)
            if sub == "TER" and val not in (50.0, 1e6):
                self.push_error('-222,"Data out of range; termination"')
                return None
            if sub == "SCA" and not 500e-6 <= val / c.exta <= (10.0 if c.termination > 50 else 1.0):
                self.push_error('-222,"Data out of range; vertical scale"')
                return None
            setattr(c, attr, val)
            return None
        if sub == "COUP":
            if q:
                return c.coupling
            c.coupling = args.upper()
            return None
        if sub == "BAN":
            if q:
                return f"{c.bandwidth:.4E}"
            c.bandwidth = 1.5e9 if args.upper().startswith("FUL") else float(args)
            return None
        if sub == "INV":
            return "0" if q else None
        if sub == "PRO:GAIN" and q:
            return f"{c.probe_gain:.4E}"
        if sub == "PRO:ID:TYP" and q:
            return '"No Probe Detected"'
        if sub == "PRO:UNI" and q:
            return '"V"'
        if sub == "LAB:NAM":
            if q:
                return f'"{c.label}"'
            c.label = args.strip('"')
            return None
        if sub == "CLIPP" and q:
            return "1" if c.clipped else "0"
        self.push_error(f'-113,"Undefined header; CH{n}:{sub}"')
        return "0" if q else None

    # ------------------------------------------------------------------ acquisition
    def _source_channel(self) -> int:
        src = self.s["DAT:SOU"].upper()
        try:
            return int(src.replace("CH", ""))
        except ValueError:
            return 0

    def _preamble_field(self, f: str) -> str:
        n = self._source_channel()
        c = self.ch.get(n)
        width = int(self.s["DAT:WID"])
        enc = self.s["DAT:ENC"][:3]
        start, stop = int(self.s["DAT:STAR"]), min(int(self.s["DAT:STOP"]), self.record)
        npts = max(0, stop - start + 1) if c is not None and c.codes is not None else 0
        ymult = (c.scale if c else 1.0) * 10 / (65536 if width == 2 else 256)
        table = {
            "BYT_N": str(width),
            "BN_F": "RI" if enc in ("RIB", "SRI") else "RP",
            "BYT_O": "LSB" if enc.startswith("S") else "MSB",
            "NR_P": str(npts),
            "XIN": f"{1.0 / self.rate:.6E}",
            "XZE": f"{self._x_zero():.6E}",
            "PT_O": "0",
            "YMU": f"{ymult:.6E}",
            "YOF": "0.0E+0",
            "YZE": f"{(c.offset if c else 0.0):.6E}",
            "XUN": '"s"',
            "YUN": '"V"',
        }
        if f not in table:
            self.push_error(f'-113,"Undefined header; WFMO:{f}"')
            return "0"
        return table[f]

    def _curve(self) -> bytes:
        n = self._source_channel()
        c = self.ch.get(n)
        if c is None or c.codes is None:
            self.push_error('2244,"Source waveform is not active"')
            return b"#10\n"
        width = int(self.s["DAT:WID"])
        enc = self.s["DAT:ENC"][:3]
        start, stop = int(self.s["DAT:STAR"]), min(int(self.s["DAT:STOP"]), self.record)
        codes = c.codes[start - 1 : stop]
        if width == 1:
            codes = (codes.astype(np.int32) >> 8).astype(np.int16)
        endian = "<" if enc.startswith("S") else ">"
        data = codes.astype(f"{endian}i{width}").tobytes()
        n_s = str(len(data))
        return f"#{len(n_s)}{n_s}".encode() + data + b"\n"

    def on_shot(self, shot: Shot | None) -> None:
        """Called by the bench for every AWG shot (``None`` = forced trigger)."""
        with self.lock:
            if not self.running:
                return
            src = self.s["TRIG:A:EDGE:SOU"].upper()
            t_trig = 0.0
            if shot is not None and src.startswith("CH"):
                ch = int(src[2:])
                sig_name = self.bench.wiring.get(ch)
                if sig_name is None:
                    return
                y = shot.signals[sig_name] * self.ch[ch].exta
                lvl = self.ch[ch].trig_level
                rising = not self.s["TRIG:A:EDGE:SLO"].upper().startswith("FALL")
                cross = (
                    np.flatnonzero((y[:-1] < lvl) & (y[1:] >= lvl))
                    if rising
                    else np.flatnonzero((y[:-1] > lvl) & (y[1:] <= lvl))
                )
                if cross.size == 0:
                    return  # no trigger on this shot
                t_trig = float(shot.t[cross[0] + 1])
            elif shot is not None and not src.startswith("AUX"):
                return
            self.trig_state = "TRIGGER"
            t_rec = self._x_zero() + np.arange(self.record) / self.rate + t_trig
            self.avg_count += 1
            for n, c in self.ch.items():
                if not c.display:
                    c.codes = None
                    continue
                sig_name = self.bench.wiring.get(n)
                if shot is None or sig_name is None:
                    v = np.zeros_like(t_rec)
                else:
                    v = np.interp(t_rec, shot.t, shot.signals[sig_name], left=0.0, right=0.0)
                v = v + self.bench.rng.normal(0.0, self.bench.noise_v, v.size)
                y = v * c.exta
                if self._mode() == "AVE":
                    self._avg[n] = self._avg.get(n, 0.0) + y
                    y = self._avg[n] / self.avg_count
                codes = np.rint((y - c.offset) / (c.scale * 10) * 65536)
                c.clipped = bool(np.any(np.abs(codes) > 32767))
                codes = np.clip(codes, -32768, 32767)
                if self._mode() == "SAM":
                    codes = np.rint(codes / 256) * 256
                    codes = np.clip(codes, -32768, 32512)
                c.codes = codes.astype(np.int16)
            needed = int(self.s["ACQ:NUMAV"]) if self._mode() == "AVE" else 1
            if self.avg_count >= needed:
                self.numacq += 1
                if self.sequence:
                    self.running = False
                    self.trig_state = "SAVE"
                else:
                    self.trig_state = "READY"
            else:
                self.trig_state = "READY"


def make_sim_scope(bench: SimBench | None = None):
    from easypund.instrument.drivers import TektronixMSO4

    return TektronixMSO4(SimScopeAdapter(bench))
