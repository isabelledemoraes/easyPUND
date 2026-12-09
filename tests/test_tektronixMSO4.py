"""Protocol tests for the MSO4 driver (PyMeasure ``expected_protocol`` style, upstreamable)."""

import numpy as np
import pytest
from pymeasure.test import expected_protocol

from easypund.instrument.drivers.tektronixMSO4 import (
    TektronixMSO4,
    WaveformPreamble,
    _split_events,
)
from easypund.instrument.simulation import SimBench, SimScopeAdapter

PREAMBLE_REPLY = '2;RI;MSB;4;1.0E-9;-2.0E-9;0;1.5259E-5;0;1.0E-1;"s";"V"'


def ieee(data: bytes) -> bytes:
    n = str(len(data))
    return f"#{len(n)}{n}".encode() + data


def test_default_setup_and_session_flags():
    with expected_protocol(
        TektronixMSO4,
        [("HEAD 0", None), ("VERB 1", None), ("*CLS", None), ("HEAD?", "0"), ("BUSY?", "1")],
    ) as inst:
        inst.default_setup()
        assert inst.header_enabled is False
        assert inst.busy is True


@pytest.mark.parametrize(
    "prop, value, cmd",
    [
        ("display_enabled", True, "DIS:GLO:CH2:STATE 1"),
        ("scale", 0.25, "CH2:SCA 0.25"),
        ("offset", -0.1, "CH2:OFFS -0.1"),
        ("position", 7, "CH2:POS 5"),  # truncated to +-5 div
        ("coupling", "DC", "CH2:COUP DC"),
        ("termination", 50, "CH2:TER 50"),
        ("termination", 1e6, "CH2:TER 1.0E+6"),
        ("bandwidth", "FULL", "CH2:BAN FUL"),
        ("bandwidth", 20e6, "CH2:BAN 2e+07"),
        ("invert", False, "CH2:INV 0"),
        ("external_attenuation", 10, "CH2:PROBEF:EXTA 10"),
        ("label", "drive", 'CH2:LAB:NAM "drive"'),
        ("trigger_level", 0.5, "TRIG:A:LEV:CH2 0.5"),
    ],
)
def test_channel_setters(prop, value, cmd):
    with expected_protocol(TektronixMSO4, [(cmd, None)]) as inst:
        setattr(inst.ch_2, prop, value)


def test_channel_getters():
    with expected_protocol(
        TektronixMSO4,
        [
            ("CH1:TER?", "1.0000E+6"),
            ("CH1:COUP?", "DC"),
            ("CH1:PRO:GAIN?", "100.0000E-3"),
            ("CH1:PRO:GAIN?", "100.0000E-3"),
            ("CH1:PROBEF:EXTA?", "1.0000"),
            ("CH1:PRO:ID:TYP?", '"TPP0500B"'),
            ("CH1:CLIPP?", "1"),
            ("DIS:GLO:CH1:STATE?", "ON"),
        ],
    ) as inst:
        assert inst.ch_1.termination == 1e6
        assert inst.ch_1.coupling == "DC"
        assert inst.ch_1.probe_gain == pytest.approx(0.1)
        assert inst.ch_1.total_attenuation == pytest.approx(10)
        assert inst.ch_1.probe_type == "TPP0500B"
        assert inst.ch_1.clipping is True
        assert inst.ch_1.display_enabled is True


def test_invalid_channel_values_rejected():
    with expected_protocol(TektronixMSO4, []) as inst:
        with pytest.raises(ValueError):
            inst.ch_1.termination = 75
        with pytest.raises(ValueError):
            inst.ch_1.coupling = "GND"
        with pytest.raises(ValueError):
            inst.trigger_source = "EXT"


def test_acquisition_horizontal_trigger_long_form_answers():
    with expected_protocol(
        TektronixMSO4,
        [
            ("ACQ:MOD HIR", None),
            ("ACQ:MOD?", "HIRES"),
            ("ACQ:NUMAV 64", None),
            ("ACQ:STOPA SEQ", None),
            ("ACQ:STATE 1", None),
            ("ACQ:STATE?", "0"),
            ("ACQ:NUMAC?", "3"),
            ("HOR:MODE MAN", None),
            ("HOR:MODE?", "MANUAL"),
            ("HOR:MODE:MAN:CONFIG RECORDL", None),
            ("HOR:MODE:MAN:CONFIG?", "RECORDLENGTH"),
            ("HOR:MODE:SCA 2e-06", None),
            ("HOR:MODE:SAMPLER 6.25e+09", None),
            ("HOR:MODE:RECO?", "1.25E+5"),
            ("HOR:POS 10", None),
            ("TRIG:A:TYP EDGE", None),
            ("TRIG:A:MOD NORM", None),
            ("TRIG:A:MOD?", "NORMAL"),
            ("TRIG:A:EDGE:SOU AUX", None),
            ("TRIG:A:EDGE:SOU?", "AUXILIARY"),
            ("TRIG:A:EDGE:SLO RIS", None),
            ("TRIG:A:EDGE:SLO?", "FALL"),
            ("TRIG:A:EDGE:COUP?", "NOISEREJ"),
            ("TRIG:AUXLEV 1.4", None),
            ("TRIG:STATE?", "READY"),
            ("TRIG FORC", None),
        ],
    ) as inst:
        inst.acquisition_mode = "hires"
        assert inst.acquisition_mode == "hires"
        inst.acquisition_average_count = 64
        inst.single_sequence()
        assert inst.wait_for_acquisition(timeout=1) is True
        assert inst.acquisition_count == 3
        inst.horizontal_mode = "manual"
        assert inst.horizontal_mode == "manual"
        inst.horizontal_manual_keeps = "record_length"
        assert inst.horizontal_manual_keeps == "record_length"
        inst.horizontal_scale = 2e-6
        inst.sample_rate = 6.25e9
        assert inst.record_length == 125000
        inst.horizontal_position = 10
        inst.trigger_type = "EDGE"
        inst.trigger_mode = "normal"
        assert inst.trigger_mode == "normal"
        inst.trigger_source = "AUX"
        assert inst.trigger_source == "AUX"
        inst.trigger_slope = "rise"
        assert inst.trigger_slope == "fall"
        assert inst.trigger_coupling == "NOISE"
        inst.aux_trigger_level = 1.4
        assert inst.trigger_state == "READY"
        inst.force_trigger()


def test_wait_for_acquisition_timeout_and_abort():
    with expected_protocol(TektronixMSO4, [("ACQ:STATE?", "1"), ("ACQ:STATE?", "1")]) as inst:
        assert inst.wait_for_acquisition(timeout=5, poll=0, should_stop=lambda: True) is False
        with pytest.raises(TimeoutError):
            inst.wait_for_acquisition(timeout=0, poll=0)


def test_preamble_parse_and_scaling():
    pre = WaveformPreamble.parse(PREAMBLE_REPLY)
    assert pre.dtype == ">i2" and pre.points == 4
    np.testing.assert_allclose(pre.scale([0, 6553]), [0.1, 0.1 + 6553 * 1.5259e-5])
    np.testing.assert_allclose(pre.time_axis(), [-2e-9, -1e-9, 0, 1e-9])
    with pytest.raises(ValueError):
        WaveformPreamble.parse("1;2;3")
    lsb = WaveformPreamble.parse('1;RP;LSB;4;1;0;0;1;0;0;"s";"V"')
    assert lsb.dtype == "<u1"


def test_read_waveform_binary_roundtrip():
    codes = np.array([-32768, -1, 0, 32767], dtype=">i2")
    with expected_protocol(
        TektronixMSO4,
        [
            ("DAT:SOU CH3", None),
            ("DAT:ENC RIB", None),
            ("DAT:WID 2", None),
            ("DAT:STAR 1", None),
            ("DAT:STOP 4", None),
            ("WFMO:" + WaveformPreamble.FIELDS, PREAMBLE_REPLY),
            ("CURV?", ieee(codes.tobytes()) + b"\n"),
        ],
    ) as inst:
        t, y, _pre, got = inst.read_waveform("CH3", stop=4)
    np.testing.assert_array_equal(got, codes)
    np.testing.assert_allclose(y, codes.astype(float) * 1.5259e-5 + 0.1)
    np.testing.assert_allclose(t, [-2e-9, -1e-9, 0.0, 1e-9])


def test_read_ieee_block_rejects_garbage():
    with expected_protocol(TektronixMSO4, [("CURV?", b"12345")]) as inst:
        inst.write("CURV?")
        with pytest.raises(ValueError):
            inst.read_ieee_block()
        inst.adapter._read_buffer = None  # discard the rest


def test_check_errors_filters_info_events():
    with expected_protocol(
        TektronixMSO4,
        [
            ("*ESR?", "52"),
            (
                "ALLEV?",
                '1,"Power on";-222,"Data out of range; CH1:SCA 100";'
                '2244,"Source waveform is not active"',
            ),
            ("*ESR?", "0"),
            ("ALLEV?", '0,"No events to report - queue empty"'),
            ("*ESR?", "32"),
            ("ALLEV?", '0,"No events to report - queue empty"'),
        ],
    ) as inst:
        errs = inst.check_errors()
        assert errs == [
            '-222,"Data out of range; CH1:SCA 100"',
            '2244,"Source waveform is not active"',
        ]
        assert inst.check_errors() == []
        assert "ESR" in inst.check_errors()[0]


def test_split_events_handles_commas_inside_messages():
    assert _split_events('-222,"a, b";1,"c"') == ['-222,"a, b"', '1,"c"']
    assert _split_events('-222,"a",1,"c"') == ['-222,"a"', '1,"c"']
    assert _split_events("") == []


def test_setup_helpers():
    with expected_protocol(
        TektronixMSO4,
        [
            ("FAC", None),
            ("*OPC?", "1"),
            ("AUTOS EXEC", None),
            ("CLEAR", None),
            ('SAV:SETU "C:/pund.set"', None),
            ("REC:SETU FAC", None),
            ('REC:SETU "C:/pund.set"', None),
            ("ACQ:STOPA RUNST", None),
            ("ACQ:STATE 1", None),
            ("ACQ:STATE 0", None),
        ],
    ) as inst:
        inst.factory_default()
        inst.autoset()
        inst.clear_acquisitions()
        inst.save_setup("C:/pund.set")
        inst.recall_setup()
        inst.recall_setup("C:/pund.set")
        inst.run()
        inst.stop()


# ------------------------------------------------------- simulated scope round trip
@pytest.mark.parametrize("encoding, width", [("RIB", 2), ("SRI", 2), ("RIB", 1)])
def test_simulated_scope_roundtrip(encoding, width):
    bench = SimBench()
    adapter = SimScopeAdapter(bench)
    scope = TektronixMSO4(adapter)
    scope.default_setup()
    scope.ch_1.display_enabled = True
    scope.ch_1.scale = 0.5
    scope.horizontal_mode = "manual"
    scope.horizontal_manual_keeps = "record_length"
    scope.horizontal_scale = 1e-6
    scope.sample_rate = 1.25e9
    source = (np.arange(scope.record_length) % 2000 - 1000).astype(np.int16) * 32
    adapter.ch[1].codes = source.copy()
    t, y, _pre, codes = scope.read_waveform("CH1", encoding=encoding, width=width)
    expected = source if width == 2 else (source.astype(np.int32) >> 8).astype(np.int16)
    np.testing.assert_array_equal(codes.astype(np.int16), expected)
    np.testing.assert_allclose(y, expected * 0.5 * 10 / (65536 if width == 2 else 256))
    assert t.size == scope.record_length
    assert t[1] - t[0] == pytest.approx(1 / 1.25e9)
    assert scope.check_errors() == []


def test_simulated_scope_inactive_channel_reports_error():
    adapter = SimScopeAdapter(SimBench())
    scope = TektronixMSO4(adapter)
    scope.default_setup()
    scope.ch_3.display_enabled = False
    _t, _y, _pre, codes = scope.read_waveform("CH3", stop=100)
    assert codes.size == 0
    assert any("not active" in e for e in scope.check_errors())
