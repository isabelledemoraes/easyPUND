"""easyPUND: PUND measurements with a Keysight 81150A AWG and a Tektronix MSO4-series scope."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("easypund")
except PackageNotFoundError:  # running from a source tree / frozen without metadata
    __version__ = "0.1.0"

__all__ = ["__version__"]
