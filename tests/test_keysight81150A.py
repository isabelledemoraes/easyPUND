"""Protocol tests for the 81150A driver (PyMeasure ``expected_protocol`` style, upstreamable)."""

import numpy as np
import pytest
from pymeasure.test import expected_protocol

from easypund.instrument.drivers.keysight81150A import (
    MAX_DAC_VALUE,
    Keysight81150A,
    dac_codes_from_volts,
)


def block(cmd: str, codes, term: bytes = b"\n") -> bytes:
    data = np.asarray(codes, dtype=">i2").tobytes()
    n = str(len(data))
    return cmd.encode() + f"#{len(n)}{n}".encode() + data + term


def test_dac_codes_scale_by_largest_magnitude():
    # upstream 81160A divides by max(data): a train whose largest magnitude is negative
    # would saturate. Here the shape is preserved.
    codes = dac_codes_from_volts([0.0, 1.0, -2.0])
    assert codes.tolist() == [0, round(MAX_DAC_VALUE / 2), -MAX_DAC_VALUE]


def test_dac_codes_with_levels():
    codes = dac_codes_from_volts([-1.0, 0.0, 3.0], high=3.0, low=-1.0)
    assert codes.tolist() == [-MAX_DAC_VALUE, round(-MAX_DAC_VALUE / 2), MAX_DAC_VALUE]
    with pytest.raises(ValueError):
        dac_codes_from_volts([0, 1], high=1, low=1)
    with pytest.raises(ValueError):
        dac_codes_from_volts([0, 0])


def test_upload_dac_codes():
    codes = [0, 8191, -8191, 0]
    with expected_protocol(
        Keysight81150A,
        [(":FORM:BORD NORM", None), (block(":DATA2:DAC VOLATILE,", codes), None)],
    ) as inst:
        inst.ch_2.upload_dac_codes(codes)


@pytest.mark.parametrize("codes", [[0], [0, 9000], np.zeros(524_289, dtype=int)])
def test_upload_dac_codes_rejects_invalid(codes):
    with expected_protocol(Keysight81150A, []) as inst, pytest.raises(ValueError):
        inst.ch_1.upload_dac_codes(codes)


def test_load_user_waveform_sequence():
    codes = [0, 8191, -8191, 0]
    with expected_protocol(
        Keysight81150A,
        [
            ("OUTP1 0", None),
            (":OUTP1:LOAD 5.000000e+01", None),
            (":FORM:BORD NORM", None),
            (block(":DATA1:DAC VOLATILE,", codes), None),
            (":FUNC1:USER VOLATILE", None),
            (":FUNC1 USER", None),
            (":FREQ1 250000000", None),
            (":VOLT1:OFFS 0.000000", None),
            (":VOLT1 4.000000", None),
            (":VOLT1:OFFS 0.500000", None),
        ],
    ) as inst:
        freq = inst.ch_1.load_user_waveform(codes, 1e9, high=2.5, low=-1.5, load=50)
        assert freq == 250e6


def test_load_user_waveform_high_z_load():
    codes = [0, 8191]
    with expected_protocol(
        Keysight81150A,
        [
            ("OUTP1 0", None),
            (":OUTP1:LOAD 1.000000e+06", None),
            (":FORM:BORD NORM", None),
            (block(":DATA1:DAC VOLATILE,", codes), None),
            (":FUNC1:USER VOLATILE", None),
            (":FUNC1 USER", None),
            (":FREQ1 1000", None),
            (":VOLT1:OFFS 0.000000", None),
            (":VOLT1 2.000000", None),
            (":VOLT1:OFFS 0.000000", None),
        ],
    ) as inst:
        inst.ch_1.load_user_waveform(codes, 2e3, high=1.0, low=-1.0, load=float("inf"))


def test_single_shot_trigger_and_shutdown():
    with expected_protocol(
        Keysight81150A,
        [
            (":ARM:SOUR1 MAN", None),
            (":TRIG1:COUN 1", None),
            ("OUTP1 1", None),
            ("*TRG", None),
            ("*OPC?", "1"),
            ("OUTP1 0", None),
            ("OUTP2 0", None),
        ],
    ) as inst:
        inst.ch_1.configure_single_shot()
        inst.ch_1.output = True
        inst.trigger()
        assert inst.wait_until_complete() == "1"
        inst.shutdown()


def test_channel_properties():
    with expected_protocol(
        Keysight81150A,
        [
            (":OUTP1:IMP 50", None),
            (":OUTP1:IMP?", "+5.000000E+01"),
            (":OUTP2:COMP 0", None),
            (":OUTP1:POL INV", None),
            (":OUTP1:POL?", "INV"),
            (":FUNC1:USER?", '"VOLATILE"'),
            (":ARM:SENS1 EDGE", None),
            (":VOLT1:LIM:HIGH 5.000000", None),
        ],
    ) as inst:
        inst.ch_1.output_impedance = 50
        assert inst.ch_1.output_impedance == 50.0
        inst.ch_2.output_complement = False
        inst.ch_1.output_polarity = "INV"
        assert inst.ch_1.output_polarity == "INV"
        assert inst.ch_1.user_waveform == "VOLATILE"
        inst.ch_1.arm_sense = "EDGE"
        inst.ch_1.limit_high = 5.0


def test_volatile_waveform_property_uses_abs_max_scaling():
    wf = [0.0, -2.0, 1.0]
    with expected_protocol(
        Keysight81150A,
        [(block(":DATA1:DAC VOLATILE,", [0, -8191, 4096], term=b""), None)],
    ) as inst:
        inst.ch_1.waveform_volatile = wf
