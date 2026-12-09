import numpy as np
import pytest

from easypund.config import AppConfig
from easypund.instrument.base import Identity, InstrumentError, InstrumentScpiError
from easypund.instrument.discovery import (
    check_supported,
    discover_instruments,
    lookup,
    open_awg,
)
from easypund.instrument.simulation import SIM_AWG_ADDRESS, SimBench
from easypund.waveform import build_waveform


@pytest.fixture
def bench():
    return SimBench()


@pytest.fixture
def awg(bench):
    events = []
    ctrl = open_awg(SIM_AWG_ADDRESS, bench=bench, on_event=lambda k, m: events.append((k, m)))
    ctrl.retry_delay_s = 0.0
    ctrl.events = events
    return ctrl


def test_identity_parse():
    ident = Identity.parse("Agilent Technologies,81150A,MY123,2.0.0.0-2.0\n")
    assert (ident.vendor, ident.model, ident.serial, ident.firmware) == (
        "Agilent Technologies",
        "81150A",
        "MY123",
        "2.0.0.0-2.0",
    )
    assert Identity.parse("ODD").model == ""


def test_apply_programs_and_reads_back(awg, bench):
    cfg = AppConfig()
    wf = build_waveform(cfg.waveform)
    awg.connect()
    assert awg.identity.model == "81150A"
    assert check_supported(awg, "awg") == ""
    applied = awg.apply(cfg, wf)
    assert applied.n_points == wf.n_points
    assert applied.effective_sample_rate_sps == pytest.approx(cfg.waveform.sample_rate_sps)
    assert applied.high_v == pytest.approx(wf.high_v)
    assert applied.low_v == pytest.approx(wf.low_v)
    sim = bench.awg
    np.testing.assert_array_equal(sim.ch[1].dac, wf.dac)
    assert sim.ch[1].output is False  # apply never switches the output on
    awg.output_on()
    awg.fire()
    assert bench.shots_fired == 1
    awg.shutdown_safe()
    assert not sim.ch[1].output and not sim.ch[2].output


def test_extra_commands_are_sent(awg, bench):
    cfg = AppConfig()
    cfg.instruments.awg_extra_commands = [":OUTP1:POL NORM"]
    awg.apply(cfg, build_waveform(cfg.waveform))
    assert ":OUTP1:POL NORM" in bench.awg.history


def test_scpi_error_after_apply_is_raised(awg, bench):
    bench.awg.inject(r"^FREQ1$", "scpi_error", message='-222,"Data out of range"')
    cfg = AppConfig()
    with pytest.raises(InstrumentScpiError) as ei:
        awg.apply(cfg, build_waveform(cfg.waveform))
    assert "Data out of range" in str(ei.value)
    assert any(k == "scpi_error" for k, _ in awg.events)


def test_level_window_violation_reported(awg):
    cfg = AppConfig()
    cfg.waveform.high_level_v = 6.0  # 12 V open circuit with a 50 Ω load setting
    with pytest.raises(InstrumentScpiError):
        awg.apply(cfg, build_waveform(cfg.waveform))


def test_timeout_is_retried_once(awg, bench):
    bench.awg.inject(r"^\*IDN\?$", "timeout", count=1)
    assert awg.identify().model == "81150A"
    assert any(k == "retry" for k, _ in awg.events)
    bench.awg.inject(r"^\*IDN\?$", "timeout", count=2)
    with pytest.raises(InstrumentError) as ei:
        awg.identify()
    assert "*IDN?" in str(ei.value) and "81150A" in str(ei.value)


def test_disconnect_is_not_retried(awg, bench):
    bench.awg.inject(r"^OUTP1$", "disconnect")
    with pytest.raises(InstrumentError):
        awg.output_on()
    awg.shutdown_safe()  # must not raise even though the instrument is gone
    assert any(k == "shutdown_error" for k, _ in awg.events)


def test_self_check(awg, bench):
    assert awg.self_check() == []
    bench.awg.push_error('-100,"Command error"')
    assert awg.self_check() == ['-100,"Command error"']


class FakeRM:
    def __init__(self, idns):
        self.idns = idns

    def list_resources(self, query):
        return tuple(self.idns)


def fake_idn(rm, address, timeout_ms):
    reply = rm.idns[address]
    if reply is None:
        raise TimeoutError("no reply")
    return reply


def test_discovery_matches_registry():
    rm = FakeRM(
        {
            "GPIB0::10::INSTR": "Agilent Technologies,81150A,MY1,1.0",
            "TCPIP0::192.168.0.5::inst0::INSTR": "TEKTRONIX,MSO44,C01,CF:91.1CT FV:2.0",
            "GPIB0::3::INSTR": "KEITHLEY INSTRUMENTS,MODEL 2400,1,1",
            "GPIB0::4::INSTR": None,
        }
    )
    found = discover_instruments(rm, idn_func=fake_idn)
    kinds = {i.address: i.kind for i in found.instruments}
    assert kinds["GPIB0::10::INSTR"] == "awg"
    assert kinds["TCPIP0::192.168.0.5::inst0::INSTR"] == "scope"
    assert kinds["GPIB0::3::INSTR"] is None
    bad = next(i for i in found.instruments if i.address == "GPIB0::4::INSTR")
    assert "no answer" in bad.error and "no answer" in bad.describe()
    assert (
        "UNSUPPORTED"
        in next(i for i in found.instruments if i.address == "GPIB0::3::INSTR").describe()
    )
    assert [i.address for i in found.of_kind("awg")] == ["GPIB0::10::INSTR"]


def test_discovery_includes_simulated_without_visa():
    found = discover_instruments(include_simulated=True)
    assert {i.kind for i in found.instruments} == {"awg", "scope"}


def test_discovery_listing_failure_is_reported():
    class BrokenRM:
        def list_resources(self, q):
            raise OSError("no VISA")

    found = discover_instruments(BrokenRM())
    assert "listing failed" in found.instruments[0].error


def test_lookup_variants():
    assert lookup(Identity.parse("Keysight Technologies,81150A,X,1")).kind == "awg"
    assert lookup(Identity.parse("TEKTRONIX,MSO46B,X,1")).kind == "scope"
    assert lookup(Identity.parse("TEKTRONIX,TDS2024,X,1")) is None
