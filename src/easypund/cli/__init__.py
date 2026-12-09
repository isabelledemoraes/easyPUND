"""Command-line bring-up tools."""

import contextlib
import sys


def utf8_console() -> None:
    """Never crash on 'Ω', 'µ', 'Δ' on a legacy Windows console (cp1252/cp437)."""
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")
