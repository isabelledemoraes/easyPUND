"""Instrument capability limits used by validation (no SCPI here, no I/O).

Values marked ``VERIFY`` come from the data sheets as remembered during development and
must be confirmed against the 81150A / MSO44 documentation during hardware bring-up
(see ``docs/hardware-bringup.md``).
"""

from __future__ import annotations

# ----------------------------------------------------------------------------- 81150A
AWG_MAX_SAMPLE_RATE_SPS = 2e9  # 2 GSa/s arbitrary sample rate
AWG_MAX_ARB_POINTS = 524_288  # 512 kSa per channel (volatile memory)
AWG_MIN_ARB_POINTS = 2  # VERIFY
AWG_ARB_FREQ_RANGE_HZ = (1e-6, 120e6)  # VERIFY: repetition frequency of a user waveform
AWG_DAC_BITS = 14
# High-voltage output amplifier: 10 Vpp into 50 Ω = 20 Vpp open circuit, ±10 V window
# (open circuit). VERIFY: depends on the selected output amplifier.
AWG_MAX_OPEN_CIRCUIT_ABS_V = 10.0
AWG_MAX_OPEN_CIRCUIT_VPP = 20.0
AWG_SOURCE_IMPEDANCE_OHM = 50.0
AWG_CHANNELS = (1, 2)

# ----------------------------------------------------------------------------- MSO44
SCOPE_CHANNELS = (1, 2, 3, 4)
SCOPE_TERMINATIONS_OHM = (50.0, 1e6)
SCOPE_MAX_INPUT_50OHM_V = 5.0  # VERIFY: 5 V RMS max on the 50 Ω input path
SCOPE_VERTICAL_DIVISIONS = 10
SCOPE_HORIZONTAL_DIVISIONS = 10
SCOPE_MAX_SAMPLE_RATE_SPS = 6.25e9  # VERIFY: MSO44 single channel
SCOPE_MAX_RECORD_LENGTH = 62_500_000  # VERIFY: standard memory
SCOPE_VERTICAL_SCALE_RANGE_1M = (500e-6, 10.0)  # V/div at 1 MΩ (VERIFY)
SCOPE_VERTICAL_SCALE_RANGE_50 = (500e-6, 1.0)  # V/div at 50 Ω (VERIFY)
