"""Engineering-notation parsing/formatting for the GUI (``100n`` -> 1e-7)."""

from __future__ import annotations

import math
import re

PREFIXES = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "M": 1e6,
    "G": 1e9,
}
_RE = re.compile(
    r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([fpnuµμmkMG]?)\s*((?:[A-Za-zΩ][A-Za-zΩ/²^0-9]*)?)\s*$"
)


def parse_quantity(text: str) -> float:
    """Parse ``'100n'``, ``'2.5 us'``, ``'1e-6'``, ``'50 Ω'``, ``'1M'`` to a float.

    A trailing unit is ignored. Note ``m`` is milli and ``M`` is mega.
    """
    m = _RE.match(text)
    if not m:
        raise ValueError(f"cannot parse {text!r} as a number (e.g. 100n, 2.5u, 1e-6)")
    value, prefix, _unit = m.groups()
    return float(value) * PREFIXES[prefix]


def format_quantity(value: float | None, digits: int = 4) -> str:
    """Format with an SI prefix: 1e-7 -> '100n', 0.5 -> '500m', 1e6 -> '1M'."""
    if value is None:
        return ""
    if value == 0 or not math.isfinite(value):
        return f"{value:g}"
    exp3 = int(math.floor(math.log10(abs(value)) / 3) * 3)
    exp3 = max(-15, min(9, exp3))
    prefix = {-15: "f", -12: "p", -9: "n", -6: "u", -3: "m", 0: "", 3: "k", 6: "M", 9: "G"}[exp3]
    mant = value / 10.0**exp3
    text = f"{mant:.{digits}g}"
    return f"{text}{prefix}"
