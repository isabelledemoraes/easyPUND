# easyPUND

PUND (Positive-Up-Negative-Down) measurements on ferroic capacitors with a
Keysight 81150A arbitrary waveform generator and a Tektronix MSO44 oscilloscope.

See [`SPECS.md`](SPECS.md) for the specification and build plan.

## Quick start (uv)

```bash
uv sync                 # create .venv from uv.lock
uv run easyPUND         # start the GUI
uv run pytest           # run the tests (no hardware needed)
uv run ruff check       # lint
```
