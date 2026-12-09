import pytest

from easypund.units import format_quantity, parse_quantity


@pytest.mark.parametrize(
    "text, value",
    [
        ("100n", 1e-7),
        ("2.5 us", 2.5e-6),
        ("1e-6", 1e-6),
        ("50 Ω", 50.0),
        ("1M", 1e6),
        ("-1.5", -1.5),
        ("500m", 0.5),
        ("3.3 V", 3.3),
        ("250 MSa/s", 250e6),
        ("0.2 µs", 2e-7),
        ("10x", 10.0),
    ],
)
def test_parse(text, value):
    assert parse_quantity(text) == pytest.approx(value)


@pytest.mark.parametrize("text", ["", "abc", "1 2", "1..2"])
def test_parse_invalid(text):
    with pytest.raises(ValueError):
        parse_quantity(text)


@pytest.mark.parametrize(
    "value, text",
    [
        (1e-7, "100n"),
        (0.5, "500m"),
        (1e6, "1M"),
        (2.5e8, "250M"),
        (50.0, "50"),
        (0, "0"),
        (-1.5e-6, "-1.5u"),
        (None, ""),
    ],
)
def test_format(value, text):
    assert format_quantity(value) == text


def test_roundtrip():
    for v in (1.234e-9, 3.3, 47e3, 6.25e9, 1e-15):
        assert parse_quantity(format_quantity(v)) == pytest.approx(v, rel=1e-3)
