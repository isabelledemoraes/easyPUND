import numpy as np
import pytest

from easypund.config import AppConfig, WaveformConfig
from easypund.instrument import limits
from easypund.validation import (
    effective_sense_resistance,
    estimate_signals,
    open_circuit_voltage,
    validate,
)
from easypund.waveform import (
    DAC_MAX,
    build_waveform,
    dac_to_volts,
    design_points,
    n_points_for,
    pulse_labels,
    quantize,
)


def golden_params(**kw) -> WaveformConfig:
    base = dict(
        high_level_v=2.0,
        low_level_v=-2.0,
        pulse_width_s=2e-9,
        rise_time_s=1e-9,
        fall_time_s=1e-9,
        inter_pulse_delay_s=2e-9,
        n_pulse_pairs=2,
        primer_pulses=0,
        lead_time_s=2e-9,
        tail_time_s=2e-9,
        sample_rate_sps=1e9,
    )
    base.update(kw)
    return WaveformConfig(**base)


def test_classic_pund_golden_values():
    wf = build_waveform(golden_params())
    # Hand-computed: lead 0-2 ns, P 2-6, gap, U 8-12, gap, N 14-18, gap, D 20-24, tail to 26
    expected = [0, 0, 0, 2, 2, 2, 0, 0, 0, 2, 2, 2, 0]
    expected += [0, 0, -2, -2, -2, 0, 0, 0, -2, -2, -2, 0, 0]
    np.testing.assert_allclose(wf.v, expected, atol=1e-12)
    np.testing.assert_array_equal(wf.dac, (np.asarray(expected) / 2 * DAC_MAX).astype(int))
    assert wf.dac.dtype == np.int16
    assert wf.n_points == 26
    assert wf.duration_s == pytest.approx(26e-9)
    assert wf.repetition_frequency_hz == pytest.approx(1e9 / 26)
    assert (wf.high_v, wf.low_v) == (2.0, -2.0)
    assert [p.label for p in wf.pulses] == ["P", "U", "N", "D"]
    assert [p.switching for p in wf.pulses] == [True, False, True, False]
    assert wf.pulses[0].t_start_s == pytest.approx(2e-9)
    assert wf.pulses[3].t_end_s == pytest.approx(24e-9)


def test_design_points_are_exact_corners():
    pts, _ = design_points(golden_params())
    assert pts[0].tolist() == [0.0, 0.0]
    assert pts[-1, 0] == pytest.approx(26e-9)
    # 4 pulses x 4 corners + start + end
    assert len(pts) == 18
    assert set(np.round(pts[:, 1], 9)) == {0.0, 2.0, -2.0}


def test_primer_defaults_to_low_level_and_precedes_p():
    wf = build_waveform(golden_params(primer_pulses=2))
    labels = [p.label for p in wf.pulses]
    assert labels == ["primer1", "primer2", "P", "U", "N", "D"]
    assert wf.pulses[0].level_v == -2.0
    wf2 = build_waveform(golden_params(primer_pulses=1, primer_level_v=-1.0))
    assert wf2.pulses[0].level_v == -1.0


def test_pulse_labels_multiple_cycles():
    assert [lab for lab, _, _ in pulse_labels(4)] == ["P", "U", "N", "D", "P2", "U2", "N2", "D2"]


def test_zero_delay_and_zero_lead_remove_duplicate_corners():
    p = golden_params(inter_pulse_delay_s=0.0, lead_time_s=0.0)
    pts, _ = design_points(p)
    assert np.all(np.diff(pts[:, 0]) >= 0)
    assert not np.any(np.all(np.diff(pts, axis=0) == 0, axis=1))
    wf = build_waveform(p)
    assert wf.v[0] == 0.0


def test_quantize_roundtrip_and_clipping():
    dac, v = quantize(np.array([-3.0, -1.0, 0.0, 0.5, 1.0, 5.0]), high_v=1.0, low_v=-1.0)
    assert dac.tolist() == [-DAC_MAX, -DAC_MAX, 0, 4096, DAC_MAX, DAC_MAX]
    np.testing.assert_allclose(v, dac_to_volts(dac, 1.0, -1.0))
    with pytest.raises(ValueError):
        quantize(np.zeros(3), 1.0, 1.0)


def test_unipolar_train_uses_full_dac_range():
    wf = build_waveform(golden_params(low_level_v=0.0, n_pulse_pairs=1))
    assert wf.low_v == 0.0
    assert wf.dac.min() == -DAC_MAX and wf.dac.max() == DAC_MAX


def test_flat_waveform_rejected():
    with pytest.raises(ValueError):
        build_waveform(golden_params(high_level_v=0.0, low_level_v=0.0))


# ------------------------------------------------------------------------ validation
def cfg_with(**wkw) -> AppConfig:
    cfg = AppConfig()
    for k, v in wkw.items():
        setattr(cfg.waveform, k, v)
    return cfg


def test_default_config_is_valid():
    rep = validate(AppConfig())
    assert rep.ok, rep.summary()
    assert rep.waveform is not None and rep.estimate is not None


def test_rise_longer_than_width_warns():
    rep = validate(cfg_with(rise_time_s=2e-6, pulse_width_s=1e-6))
    assert any("edges are as long" in i.message for i in rep.warnings)


def test_zero_delay_warns():
    rep = validate(cfg_with(inter_pulse_delay_s=0.0))
    assert any(i.field == "waveform.inter_pulse_delay_s" for i in rep.warnings)


def test_max_points_boundary():
    w = golden_params(lead_time_s=0.0)
    # pad the tail so the waveform has exactly the maximum number of points
    pts, _ = design_points(w)
    w.tail_time_s += (limits.AWG_MAX_ARB_POINTS - round(pts[-1, 0] * 1e9)) * 1e-9
    assert n_points_for(w) == limits.AWG_MAX_ARB_POINTS
    cfg = AppConfig(waveform=w)
    cfg.safety.max_duty_cycle = 1.0
    assert not [e for e in validate(cfg).errors if "memory" in e.message]
    w.tail_time_s += 1e-9
    assert [e for e in validate(cfg).errors if "memory" in e.message]


def test_sample_rate_limit():
    rep = validate(cfg_with(sample_rate_sps=3e9))
    assert any("exceeds the 81150A maximum" in e.message for e in rep.errors)


def test_open_circuit_voltage_doubles_into_50_ohm_setting():
    assert open_circuit_voltage(1.0, 50.0) == pytest.approx(2.0)
    assert open_circuit_voltage(1.0, 1e6) == 1.0


def test_safety_voltage_uses_open_circuit_voltage():
    cfg = cfg_with(high_level_v=3.0, low_level_v=-3.0)  # 6 V at the sample with 50 Ω load
    cfg.safety.max_abs_voltage_v = 5.0
    assert any("safety limit" in e.message for e in validate(cfg).errors)
    cfg.calibration.awg_output_load_ohm = 1e6
    assert not any("safety limit" in e.message for e in validate(cfg).errors)


def test_awg_output_range():
    cfg = cfg_with(high_level_v=6.0, low_level_v=-6.0)
    cfg.safety.max_abs_voltage_v = 100
    assert any("81150A output range" in e.message for e in validate(cfg).errors)


def test_resistor_power_and_duty_cycle():
    cfg = cfg_with(
        high_level_v=4.0, low_level_v=-4.0, inter_pulse_delay_s=1e-9, lead_time_s=0, tail_time_s=0
    )
    cfg.safety.max_abs_voltage_v = 10
    cfg.safety.max_duty_cycle = 1.0
    cfg.safety.max_resistor_power_w = 0.1
    rep = validate(cfg)
    assert any("breaks down" in e.message for e in rep.errors)
    cfg.safety.max_duty_cycle = 0.5
    assert any("duty cycle" in e.message for e in validate(cfg).errors)


def test_effective_sense_resistance_with_50_ohm_termination():
    cfg = AppConfig()
    assert effective_sense_resistance(cfg) == 50.0
    cfg.scope.channels[2].termination_ohm = 50.0
    assert effective_sense_resistance(cfg) == pytest.approx(25.0)
    assert estimate_signals(cfg).r_sense_effective_ohm == pytest.approx(25.0)


def test_channel_mapping_errors():
    cfg = AppConfig()
    cfg.scope.channels[2].enabled = False
    assert any(e.field == "calibration.current_source" for e in validate(cfg).errors)
    cfg = AppConfig()
    cfg.calibration.current_source = "sense_amp"
    assert any(e.field == "calibration.current_source" for e in validate(cfg).errors)
    cfg.scope.channels[3].enabled = True
    assert validate(cfg).ok
    cfg.scope.channels[1].enabled = False
    assert any("drive" in e.message for e in validate(cfg).errors)


def test_drive_termination_50_warns_and_clip_warning():
    cfg = AppConfig()
    cfg.scope.channels[1].termination_ohm = 50.0
    cfg.scope.channels[2].vertical_scale_v = 1e-3
    rep = validate(cfg)
    assert any("loads the sample" in w.message for w in rep.warnings)
    assert any("clip" in w.message for w in rep.warnings)


def test_basic_sanity_errors_short_circuit():
    rep = validate(cfg_with(pulse_width_s=0.0, n_pulse_pairs=0))
    assert len(rep.errors) == 2 and rep.estimate is None
