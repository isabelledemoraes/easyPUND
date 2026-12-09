import json

import h5py
import numpy as np
import pytest

from easypund.analysis.derived import RawChannel, compute_derived, cumulative_trapezoid
from easypund.config import AppConfig
from easypund.storage.hdf5 import (
    SCHEMA_VERSION,
    InstrumentInfo,
    RunInfo,
    RunWriter,
    list_runs,
    make_run_dir,
    read_run,
    recover_partial,
    validate_run,
)
from easypund.waveform import build_waveform

RAW_ATTRS = dict(
    probe_attenuation=1.0,
    coupling="DC",
    termination_ohm=1e6,
    y_origin=0.0,
    y_offset=0.0,
    y_scale=1e-5,
    x_increment=1e-9,
    record_length=100,
    scope_encoding="WORD_BIG_ENDIAN",
    acq_mode="hires",
    average_n=1,
)


def info():
    return RunInfo(
        InstrumentInfo("Agilent,81150A,1,2", "2", "GPIB0::10::INSTR"),
        InstrumentInfo("TEKTRONIX,MSO44,3,FV:2", "FV:2", "GPIB0::1::INSTR"),
        "GPIB",
    )


def channels(t):
    drive = RawChannel(1, "drive", np.sin(t * 1e7), dict(RAW_ATTRS), np.zeros(t.size, np.int16))
    sense = RawChannel(2, "sense_resistor", 0.5 * np.cos(t * 1e7), dict(RAW_ATTRS))
    return [drive, sense]


@pytest.fixture
def cfg(tmp_path):
    c = AppConfig()
    c.output_dir = str(tmp_path / "runs")
    c.metadata.sample_id = "HZO 12/a"
    c.metadata.temperature_k = 295.0
    return c


def full_run(cfg):
    wf = build_waveform(cfg.waveform)
    w = RunWriter.begin(cfg.output_dir, cfg, info(), wf)
    w.write_applied(
        {"frequency_hz": 1e5, "effective_sample_rate_sps": 2.5e8},
        {"sample_rate_sps": 1e9},
        ":HEAD 0",
    )
    t = np.arange(100) * 1e-9
    chans = channels(t)
    for ch in chans:
        w.write_raw_channel(t, ch)
    w.write_derived(compute_derived(cfg, t, chans))
    return w, t, chans


def test_roundtrip_completed(cfg):
    w, _, chans = full_run(cfg)
    path = w.finish("completed", events=[{"kind": "state", "message": "DONE"}])
    assert path.name == "run.h5" and not w.part_path.exists()
    assert validate_run(path) == []
    assert "HZO-12-a" in w.run_dir.name
    rd = read_run(w.run_dir)
    assert rd.attrs["schema_version"] == SCHEMA_VERSION
    assert rd.attrs["temperature_k"] == 295.0
    assert rd.run["status"] == "completed"
    assert rd.run["events"][0]["message"] == "DONE"
    np.testing.assert_allclose(rd.raw[2]["v"], chans[1].v)
    np.testing.assert_allclose(rd.raw[2]["physical"], chans[1].v / 50.0)
    assert rd.raw[2]["unit"] == "A" and rd.raw[1]["unit"] == "V"
    assert [p["label"] for p in rd.pulses][:2] == ["primer1", "P"]
    with h5py.File(path) as f:
        assert f["config/waveform/high_level_v"].attrs["unit"] == "V"
        assert f["config/scope/ch2/role"][()].decode() == "sense_resistor"
        assert f["config/awg_applied/frequency_hz"][()] == 1e5
        assert f["config/scope/sample_rate_sps"][()] == 1e9
        assert f["config/scope/instrument_settings"][()].decode() == ":HEAD 0"
        assert f["derived/charge"].attrs["integration_method"] == "cumulative_trapezoid"
        assert f["raw"].attrs["partial"] == np.False_
        assert "codes" in f["raw/ch1"]
    doc = json.loads((w.run_dir / "run.json").read_text())
    assert (
        doc["run"]["status"] == "completed" and doc["config"]["metadata"]["sample_id"] == "HZO 12/a"
    )


def test_csv_header_and_columns(cfg):
    w, _, chans = full_run(cfg)
    w.finish("completed")
    lines = (w.run_dir / "run.csv").read_text().splitlines()
    header = [ln for ln in lines if ln.startswith("#")]
    assert "# sample_id: HZO 12/a" in header and "# run_status: completed" in header
    cols = lines[len(header)].split(",")
    assert cols == ["time_s", "ch1_V", "ch2_V", "i_used_A", "charge_C"]
    data = np.loadtxt(w.run_dir / "run.csv", delimiter=",", comments="#", skiprows=len(header) + 1)
    assert data.shape == (100, 5)
    np.testing.assert_allclose(data[:, 2], chans[1].v, rtol=1e-6, atol=1e-12)


def test_aborted_run_keeps_partial_raw(cfg):
    wf = build_waveform(cfg.waveform)
    w = RunWriter.begin(cfg.output_dir, cfg, info(), wf)
    t = np.arange(100) * 1e-9
    w.write_raw_channel(t, channels(t)[0])
    w.finish("aborted", abort_state="FETCH")
    assert validate_run(w.final_path) == []  # derived missing is tolerated
    rd = read_run(w.final_path)
    assert rd.run["status"] == "aborted" and rd.run["abort_state"] == "FETCH"
    assert list(rd.raw) == [1] and rd.derived == {}
    with h5py.File(w.final_path) as f:
        assert f["raw"].attrs["partial"] == np.True_


def test_abort_before_any_data_still_has_raw_group(cfg):
    w = RunWriter.begin(cfg.output_dir, cfg, info(), build_waveform(cfg.waveform))
    w.finish("error", error_message="scope did not answer")
    assert validate_run(w.final_path) == []
    assert not (w.run_dir / "run.csv").exists()
    assert read_run(w.run_dir).run["error_message"] == "scope did not answer"


def test_crash_mid_run_leaves_readable_part_file(cfg):
    w = RunWriter.begin(cfg.output_dir, cfg, info(), build_waveform(cfg.waveform))
    t = np.arange(100) * 1e-9
    w.write_raw_channel(t, channels(t)[0])
    del w  # "crash": finish() never called
    run_dir = list_runs(cfg.output_dir)[0]
    part = run_dir / "run.h5.part"
    assert part.exists()
    problems = validate_run(run_dir)
    assert any("did not finish" in p for p in problems)
    assert read_run(run_dir).run["status"] == "incomplete"
    final = recover_partial(run_dir)
    assert validate_run(final) == []
    assert read_run(final).run["status"] == "error"


def test_validate_detects_schema_problems(cfg, tmp_path):
    w, *_ = full_run(cfg)
    path = w.finish("completed")
    with h5py.File(path, "a") as f:
        del f["config/waveform/high_level_v"].attrs["unit"]
        del f["raw/ch1/v"].attrs["y_scale"]
        f.attrs["schema_version"] = "2.0.0"
        del f["derived/charge"].attrs["unit"]
    problems = validate_run(path)
    assert any("high_level_v has no unit" in p for p in problems)
    assert any("y_scale" in p for p in problems)
    assert any("schema_version" in p for p in problems)
    assert any("/derived/charge has no unit" in p for p in problems)
    assert validate_run(tmp_path / "nope.h5")[0].startswith("cannot open")


def test_finish_rejects_bad_status(cfg):
    w = RunWriter.begin(cfg.output_dir, cfg, info(), build_waveform(cfg.waveform))
    with pytest.raises(ValueError):
        w.finish("weird")


def test_run_dir_names_are_unique(tmp_path):
    import datetime as dt

    when = dt.datetime(2026, 1, 2, 3, 4, 5)
    a = make_run_dir(tmp_path, "s", when)
    b = make_run_dir(tmp_path, "s", when)
    assert a.name == "20260102-030405_s" and b.name == "20260102-030405_s_2"
    assert list_runs(tmp_path / "missing") == []


def test_cumulative_trapezoid():
    t = np.linspace(0, 1, 101)
    np.testing.assert_allclose(cumulative_trapezoid(np.ones_like(t), t), t)
    np.testing.assert_allclose(cumulative_trapezoid(2 * t, t)[-1], 1.0)


def test_derived_with_sense_amp_and_sign(cfg):
    t = np.arange(10) * 1e-9
    cfg.calibration.current_source = "sense_amp"
    cfg.calibration.sign_convention = "-"
    amp = RawChannel(3, "sense_amp", np.full(10, 1.0))
    drive = RawChannel(1, "drive", np.full(10, 2.0))
    d = compute_derived(cfg, t, [drive, amp])
    np.testing.assert_allclose(d.i_used, -1.0 / 100.0)
    np.testing.assert_allclose(d.v_sample, 2.0 - 0.01 * 50.0)
    assert d.i_sense_resistor is None
    d2 = compute_derived(cfg, t, [drive])
    assert d2.charge is None and d2.notes
