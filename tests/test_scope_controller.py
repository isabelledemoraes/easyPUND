import numpy as np
import pytest

from easypund.config import AppConfig
from easypund.instrument.base import AbortRequested, InstrumentError, InstrumentScpiError
from easypund.instrument.discovery import open_awg, open_scope
from easypund.instrument.simulation import SimBench
from easypund.validation import validate


@pytest.fixture
def setup():
    bench = SimBench()
    events = []
    sink = lambda k, m: events.append((k, m))  # noqa: E731
    awg = open_awg("SIM::AWG::INSTR", bench=bench, on_event=sink)
    scope = open_scope("SIM::SCOPE::INSTR", bench=bench, on_event=sink)
    awg.connect()
    scope.connect()
    return bench, awg, scope, events


def capture(cfg, bench, awg, scope, shots=1):
    rep = validate(cfg)
    assert rep.ok, rep.summary()
    wf = rep.waveform
    awg.apply(cfg, wf)
    applied = scope.apply(cfg, rep.estimate, wf.duration_s)
    scope.arm()
    awg.output_on()
    for _ in range(shots):
        awg.fire()
    scope.wait_complete(2.0)
    awg.output_off()
    roles = {n: c.role for n, c in cfg.scope.channels.items() if c.enabled}
    return applied, scope.fetch(sorted(roles), roles)


def test_full_capture_matches_circuit(setup):
    bench, awg, scope, _ = setup
    cfg = AppConfig()
    applied, data = capture(cfg, bench, awg, scope)
    assert set(applied.channels) == {1, 2}
    assert applied.trigger_source == "AUX"
    assert applied.pre_trigger_s == pytest.approx(cfg.scope.pre_trigger_s, rel=0.01)
    drive, sense = data
    assert drive.role == "drive" and sense.role == "sense_resistor"
    # the plateau of the drive channel equals the open-circuit voltage (2 x 1.5 V)
    assert drive.v_input.max() == pytest.approx(3.0, abs=0.02)
    # total charge = primer(-) + P(+) + N(-) = -2 Pr A
    q = np.trapezoid(sense.v_input / cfg.calibration.r_sense_ohm, sense.t)
    assert q == pytest.approx(-2 * 0.2 * (100e-6) ** 2, rel=0.02)
    assert "HOR:MODE" in applied.settings


def test_probe_mismatch_warns(setup):
    bench, awg, scope, events = setup
    bench.scope.ch[1].probe_gain = 0.1
    cfg = AppConfig()
    applied, data = capture(cfg, bench, awg, scope)
    assert applied.channels[1].scope_attenuation == pytest.approx(10)
    assert any("10x probe" in w for w in applied.warnings)
    assert any(k == "warning" for k, _ in events)
    # values are reported at the input connector (scope gain removed)
    assert data[0].v_input.max() == pytest.approx(0.3, abs=0.01)


def test_clipping_warns(setup):
    bench, awg, scope, events = setup
    cfg = AppConfig()
    cfg.scope.channels[2].vertical_scale_v = 0.01
    _, data = capture(cfg, bench, awg, scope)
    assert data[1].clipped
    assert any("clipped" in m for _, m in events)


def test_edge_trigger_on_drive_channel(setup):
    bench, awg, scope, _ = setup
    cfg = AppConfig()
    cfg.scope.trigger_source = "edge"
    cfg.scope.trigger_edge_channel = 1
    cfg.scope.trigger_level_v = 0.5
    cfg.waveform.primer_pulses = 0
    applied, data = capture(cfg, bench, awg, scope)
    assert applied.trigger_source == "CH1"
    drive = data[0]
    # trigger at t = 0: the drive crosses 0.5 V there
    i0 = np.searchsorted(drive.t, 0.0)
    assert drive.v_input[i0 - 5] < 0.5 < drive.v_input[i0 + 5]


def test_average_mode_needs_n_shots(setup):
    _bench, awg, scope, _ = setup
    cfg = AppConfig()
    cfg.scope.acq_mode = "average"
    cfg.scope.average_n = 4
    rep = validate(cfg)
    awg.apply(cfg, rep.waveform)
    scope.apply(cfg, rep.estimate, rep.waveform.duration_s)
    scope.arm()
    awg.output_on()
    for _ in range(3):
        awg.fire()
    assert not scope.is_complete()
    awg.fire()
    assert scope.is_complete()


def test_wait_complete_timeout_and_abort(setup):
    _bench, _awg, scope, _ = setup
    cfg = AppConfig()
    rep = validate(cfg)
    scope.apply(cfg, rep.estimate, rep.waveform.duration_s)
    scope.arm()
    with pytest.raises(InstrumentError, match="not finished"):
        scope.wait_complete(0.05)
    with pytest.raises(AbortRequested):
        scope.wait_complete(5.0, abort=lambda: True)


def test_arm_requires_ready_state(setup):
    bench, _awg, scope, _ = setup
    orig = bench.scope.handle

    def never_ready(header, args, block):
        if header == "TRIG:STATE?":
            return "ARMED"
        return orig(header, args, block)

    bench.scope.handle = never_ready
    with pytest.raises(InstrumentError, match="READY"):
        scope.arm(timeout_s=0.1)


def test_scpi_error_during_configuration(setup):
    bench, _awg, scope, _ = setup
    bench.scope.inject(r"^CH2:SCA$", "scpi_error", message='-222,"Data out of range"')
    cfg = AppConfig()
    rep = validate(cfg)
    with pytest.raises(InstrumentScpiError, match="Data out of range"):
        scope.apply(cfg, rep.estimate, rep.waveform.duration_s)


def test_shutdown_safe_never_raises(setup):
    bench, _awg, scope, events = setup
    bench.scope.connected = False
    scope.shutdown_safe()
    assert any(k == "shutdown_error" for k, _ in events)
