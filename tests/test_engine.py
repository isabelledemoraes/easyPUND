"""End-to-end engine tests on the simulated bench, incl. abort and fail injection (M4, M7)."""

import threading

import numpy as np
import pytest

from easypund.config import AppConfig
from easypund.engine.runner import EngineCallbacks, PundRun, State
from easypund.engine.session import InstrumentSession
from easypund.instrument.base import InstrumentError
from easypund.instrument.simulation import SimBench
from easypund.storage.hdf5 import read_run, validate_run


@pytest.fixture
def cfg(tmp_path):
    c = AppConfig()
    c.instruments.simulate = True
    c.safety.session_confirmed = True
    c.output_dir = str(tmp_path / "runs")
    return c


@pytest.fixture
def session(cfg):
    s = InstrumentSession(SimBench())
    s.connect(cfg)
    s.awg.retry_delay_s = 0.0
    s.scope.retry_delay_s = 0.0
    yield s
    s.disconnect()


def run(cfg, session):
    states, events = [], []
    callbacks = EngineCallbacks(on_state=states.append, on_event=lambda k, m: events.append((k, m)))
    r = PundRun(cfg, session.awg, session.scope, callbacks).run()
    r.states, r.ev = states, events
    return r


def outputs_off(session) -> bool:
    sim = session.bench.awg
    return not sim.ch[1].output and not sim.ch[2].output


def test_completed_run(cfg, session):
    r = run(cfg, session)
    assert r.status == "completed", r.error
    assert r.states == [
        State.VALIDATE,
        State.CONFIG_AWG,
        State.CONFIG_SCOPE,
        State.ARM,
        State.RUN,
        State.FETCH,
        State.SAVE,
        State.DONE,
    ]
    assert validate_run(r.h5_path) == []
    rd = read_run(r.h5_path)
    q = rd.derived["charge"]
    assert q[-1] == pytest.approx(-2 * 0.2 * (100e-6) ** 2, rel=0.02)
    assert outputs_off(session)
    assert not session.bench.scope.running
    assert any(e["kind"] == "shutdown" for e in rd.run["events"])


def test_sense_amp_and_average_mode(cfg, session):
    cfg.scope.channels[3].enabled = True
    cfg.calibration.current_source = "sense_amp"
    cfg.scope.acq_mode = "average"
    cfg.scope.average_n = 3
    r = run(cfg, session)
    assert r.status == "completed", r.error
    rd = read_run(r.h5_path)
    assert set(rd.raw) == {1, 2, 3}
    np.testing.assert_allclose(rd.derived["i_sense_amp"], rd.derived["i_used"])
    # resistor and amplifier currents agree (same circuit current, different gains)
    assert np.max(np.abs(rd.derived["i_sense_amp"] - rd.derived["i_sense_resistor"])) < 2e-3
    assert session.bench.shots_fired == 3


def test_invalid_config_touches_no_hardware(cfg, session):
    cfg.waveform.high_level_v = 100.0
    n_before = len(session.bench.awg.history)
    r = run(cfg, session)
    assert r.status == "invalid" and "safety limit" in r.error
    assert r.run_dir is None
    # only the safe shutdown commands were sent
    assert all(cmd.startswith("OUTP") for cmd in session.bench.awg.history[n_before:])


def test_first_run_needs_confirmation(cfg, session):
    cfg.safety.session_confirmed = False
    r = run(cfg, session)
    assert r.status == "invalid" and "confirmed" in r.error


@pytest.mark.parametrize(
    "state",
    [State.CONFIG_AWG, State.CONFIG_SCOPE, State.ARM, State.RUN, State.FETCH, State.SAVE],
)
def test_abort_before_each_state(cfg, session, state):
    abort = threading.Event()

    def before(s):
        if s == state:
            abort.set()

    r = PundRun(cfg, session.awg, session.scope, EngineCallbacks(before_state=before), abort).run()
    assert r.status == "aborted"
    assert outputs_off(session)
    assert validate_run(r.h5_path) == []
    rd = read_run(r.h5_path)
    assert rd.run["status"] == "aborted"
    if state == State.SAVE:  # raw already fetched before the abort
        assert set(rd.raw) == {1, 2} and rd.derived == {}


def test_abort_while_waiting_for_trigger(cfg, session):
    """The AWG fires but the scope never triggers: Abort must end the wait quickly."""
    cfg.scope.timeout_s = 30
    session.bench.listeners.clear()  # scope no longer sees AWG shots
    abort = threading.Event()
    timer = threading.Timer(0.3, abort.set)
    timer.start()
    import time

    t0 = time.monotonic()
    r = PundRun(cfg, session.awg, session.scope, None, abort).run()
    assert r.status == "aborted" and r.abort_state == "RUN"
    assert time.monotonic() - t0 < 2.0
    assert outputs_off(session)


def test_scope_timeout_without_trigger_is_error(cfg, session):
    cfg.scope.timeout_s = 0.2
    session.bench.listeners.clear()
    r = run(cfg, session)
    assert r.status == "error" and "not finished" in r.error
    assert outputs_off(session)
    assert read_run(r.h5_path).run["status"] == "error"


def test_fetch_failure_keeps_already_fetched_channels(cfg, session):
    # the cable is pulled while CH2 is being transferred
    calls = {"n": 0}
    orig = session.bench.scope.handle

    def flaky(header, args, block):
        if header == "DAT:SOU":
            calls["n"] += 1
            if calls["n"] == 2:
                session.bench.scope.connected = False
                raise ConnectionError("simulated cable pulled")
        return orig(header, args, block)

    session.bench.scope.handle = flaky
    r = run(cfg, session)
    assert r.status == "error" and "cable pulled" in r.error
    rd = read_run(r.h5_path)
    assert list(rd.raw) == [1]  # CH1 survived
    assert validate_run(r.h5_path) == []
    assert outputs_off(session)


def test_timeout_on_fetch_is_retried(cfg, session):
    session.bench.scope.inject(r"^CURV\?$", "timeout", count=1)
    r = run(cfg, session)
    assert r.status == "completed", r.error
    assert any(k == "retry" for k, _ in r.ev)
    rd = read_run(r.h5_path)
    assert any(e["kind"] == "retry" for e in rd.run["events"])


def test_scpi_error_after_awg_upload_stops_run(cfg, session):
    session.bench.awg.inject(r"^DATA1:DAC$", "scpi_error", message='-222,"Data out of range"')
    r = run(cfg, session)
    assert r.status == "error" and "Data out of range" in r.error
    assert any(k == "scpi_error" for k, _ in r.ev)
    assert outputs_off(session)


def test_awg_disconnect_mid_run_then_reconnect(cfg, session):
    session.bench.awg.inject(r"^\*TRG$", "disconnect")
    r = run(cfg, session)
    assert r.status == "error" and "disconnect" in r.error
    # FR-20: reconnect without restarting; the simulated instrument comes back
    session.bench.awg.connected = True
    session.bench.awg.faults.clear()
    rep = session.connect(cfg)
    assert "81150A" in rep.awg
    r2 = run(cfg, session)
    assert r2.status == "completed", r2.error


def test_unexpected_exception_is_reported(cfg, session, monkeypatch):
    import easypund.engine.runner as runner

    def boom(*a, **k):
        raise ZeroDivisionError("bug")

    monkeypatch.setattr(runner, "compute_derived", boom)
    r = run(cfg, session)
    assert r.status == "error" and "ZeroDivisionError" in r.error
    rd = read_run(r.h5_path)
    assert set(rd.raw) == {1, 2}  # raw written before derived (FR-15)
    assert any("traceback" in e for e in rd.run["events"])


def test_session_requires_addresses(cfg):
    cfg.instruments.simulate = False
    with pytest.raises(InstrumentError, match="addresses"):
        InstrumentSession().connect(cfg)


def test_save_failure_reported_and_partial_file_recoverable(cfg, session, monkeypatch):
    from easypund.storage.hdf5 import RunWriter, recover_partial

    def disk_full(self, *a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RunWriter, "finish", disk_full)
    r = run(cfg, session)
    assert r.status == "error" and "saving failed" in r.error and "No space" in r.error
    assert outputs_off(session)
    assert r.h5_path is None
    # the raw data is still on disk in the .part file and can be closed out afterwards
    path = recover_partial(r.run_dir)
    assert validate_run(path) == []
    rd = read_run(path)
    assert rd.run["status"] == "error" and set(rd.raw) == {1, 2}


def test_unwritable_output_dir_touches_no_hardware(cfg, session, tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    cfg.output_dir = str(blocker / "runs")
    before = len(session.bench.awg.history)
    r = run(cfg, session)
    assert r.status == "error"
    assert State.CONFIG_AWG not in r.states
    new = session.bench.awg.history[before:]
    assert all(("OUTP" in c and c.rstrip().endswith("0")) or "?" in c for c in new), new
