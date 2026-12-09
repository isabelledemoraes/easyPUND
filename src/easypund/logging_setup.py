"""Session logging (FR-18): rotating log file + console, SCPI traffic toggleable.

SCPI traffic is logged by PyMeasure's adapters (``WRITE:...`` / ``READ:...`` at DEBUG on
the ``pymeasure.adapters`` loggers) and by easyPUND's own ``easypund.scpi`` logger.
Binary blocks are shortened so a 512 kSa waveform upload does not flood the log.
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(threadName)-12s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
SCPI_LOGGERS = ("pymeasure.adapters", "easypund.scpi")
MAX_MESSAGE_CHARS = 400


class TruncateFilter(logging.Filter):
    """Shorten very long log messages (binary waveform blocks)."""

    def __init__(self, max_chars: int = MAX_MESSAGE_CHARS):
        super().__init__()
        self.max_chars = max_chars

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - malformed record, let logging report it
            return True
        if len(msg) > self.max_chars:
            record.msg = f"{msg[: self.max_chars]}... <{len(msg)} chars total>"
            record.args = None
        return True


def default_log_dir() -> Path:
    return Path.home() / ".easypund" / "logs"


def setup_logging(
    log_dir: str | Path | None = None,
    level: int = logging.INFO,
    scpi: bool = True,
    console: bool = True,
    max_bytes: int = 5_000_000,
    backup_count: int = 10,
) -> Path:
    """Configure the root logger; returns the log file path. Safe to call twice."""
    log_dir = Path(log_dir) if log_dir else default_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "easypund.log"

    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_easypund", False):
            root.removeHandler(h)
            h.close()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter(LOG_FORMAT, DATE_FORMAT)
    trunc = TruncateFilter()

    fh = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    fh.addFilter(trunc)
    fh._easypund = True  # type: ignore[attr-defined]
    root.addHandler(fh)

    if console and sys.stderr is not None:  # None in a windowed (no console) build
        ch = logging.StreamHandler()
        ch.setLevel(level)
        ch.setFormatter(fmt)
        ch.addFilter(trunc)
        ch._easypund = True  # type: ignore[attr-defined]
        root.addHandler(ch)

    set_scpi_logging(scpi)
    for noisy in ("matplotlib", "PIL", "h5py"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return log_file


def set_scpi_logging(enabled: bool) -> None:
    """Turn logging of every SCPI command/response (DEBUG) on or off."""
    for name in SCPI_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG if enabled else logging.INFO)
