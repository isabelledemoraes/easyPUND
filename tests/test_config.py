import pytest

from easypund.config import AppConfig


def test_yaml_roundtrip(tmp_path):
    cfg = AppConfig()
    cfg.waveform.high_level_v = 1.5
    cfg.scope.channels[3].enabled = True
    cfg.metadata.sample_id = "HZO-12"
    path = tmp_path / "c.yaml"
    cfg.save(path)
    back = AppConfig.load(path)
    assert back.to_dict() == cfg.to_dict()


def test_yaml_scientific_notation_strings_are_converted():
    # PyYAML reads "1e-6" (no dot) as a string
    cfg = AppConfig.from_yaml(
        "waveform:\n  pulse_width_s: 1e-6\n  n_pulse_pairs: 4\n"
        "scope:\n  timebase_s: 2e-7\n  channels:\n    ch3: {enabled: yes, role: sense_amp}\n"
    )
    assert cfg.waveform.pulse_width_s == 1e-6
    assert cfg.waveform.n_pulse_pairs == 4
    assert cfg.scope.timebase_s == 2e-7
    assert cfg.scope.channels[3].enabled and cfg.scope.channels[3].role == "sense_amp"


def test_partial_yaml_keeps_defaults():
    cfg = AppConfig.from_yaml("metadata:\n  operator: Ada\n")
    assert cfg.metadata.operator == "Ada"
    assert cfg.calibration.r_sense_ohm == 50.0


@pytest.mark.parametrize(
    "text",
    [
        "nope: {}\n",
        "waveform:\n  bogus: 1\n",
        "waveform:\n  n_pulse_pairs: 2.5\n",
        "scope:\n  channels:\n    ch9: {enabled: true}\n",
        "scope:\n  channels:\n    1: {role: amplifier}\n",
        "scope:\n  acq_mode: fast\n",
        "waveform:\n  high_level_v: abc\n",
        "waveform:\n  high_level_v: null\n",
        "waveform: 3\n",
    ],
)
def test_invalid_yaml_rejected(text):
    with pytest.raises(ValueError):
        AppConfig.from_yaml(text)


def test_none_values_allowed_for_optional_fields():
    cfg = AppConfig.from_yaml("scope:\n  timebase_s: null\nwaveform:\n  primer_level_v: ~\n")
    assert cfg.scope.timebase_s is None and cfg.waveform.primer_level_v is None
    assert cfg.from_dict({"output_dir": "x"}).output_dir == "x"
