# easyPUND

PUND (Positive-Up-Negative-Down) measurements on ferroelectric capacitors with
a **Keysight 81150A** arbitrary waveform generator and a **Tektronix MSO44**
oscilloscope. Features:

- Design the pulse train and see it before anything touches the hardware.
- Validate it against safety limits.
- Fire it single-shot and capture the response.
- Save everything (raw data, applied settings, derived current and charge) to
  self-describing HDF5 files.

- Specification: [`SPECS.md`](SPECS.md)
- Data format: [`docs/data-format.md`](docs/data-format.md)
- **First session with the instruments: [`docs/hardware-bringup.md`](docs/hardware-bringup.md)**

> Status: developed and tested against a built-in simulated bench (circuit
> model with ferroelectric switching). Not yet run on real hardware: see the
> bring-up checklist.

## Install

### With uv (development, or any PC with Python)

```bash
uv sync                          # creates .venv from uv.lock (Python ≥ 3.10)
uv run easyPUND                  # GUI
uv run easyPUND --simulate       # GUI with the simulated instruments selected
```

### Standalone Windows executables (lab PC without Python)

CI builds `easyPUND.exe` (GUI) and `easyPUND-tools.exe` (console tools) on
every push. Download them from the *easyPUND-windows* artifact of the latest
GitHub Actions run. To build them locally:

```bash
uv run pyinstaller packaging/easyPUND.spec --noconfirm   # -> dist/
```

On the lab PC, install a VISA library (NI-VISA or Keysight IO Libraries; both
are required for GPIB). It is not bundled.

## Wiring

```
 81150A CH1 ──────┬────────────── [ sample ] ──────┬──── R_sense ──── GND
                  │                                │
             scope CH1 (drive,              scope CH2 (sense_resistor,
             1 MΩ, sample node)             across R_sense)

 81150A Trigger Out ───────────────────────────── scope AUX In
```

- **CH1 `drive`** measures the voltage at the top of the sample. The sample
  voltage is `v_sample = v_drive − v_R`.
- **CH2 `sense_resistor`** measures the voltage across `R_sense`, giving
  `I = v_R / R_eff`.
  - At 1 MΩ: `R_eff = R_sense`.
  - At 50 Ω: `R_eff = R_sense ∥ 50 Ω`.
- **CH3 `sense_amp`** (optional) is a transimpedance amplifier output:
  `I = v / gain` (`calibration.sense_amp_gain_v_per_a`). Choose which current
  is used with `calibration.current_source`.
- Channel roles, probes, scales and terminations are set on the Configuration
  page (or in YAML). The CSV export has one column per enabled channel.
- Trigger: the AWG trigger output goes to the scope AUX input. If AUX is not
  available, set `scope.trigger_source: edge` to trigger on the drive channel.

### ⚠ The 2× voltage gotcha

The 81150A levels are calibrated **into the load you configure**
(`calibration.awg_output_load_ohm`, 50 Ω by default). A charged capacitor
draws no current and sees the **open-circuit** voltage, which is **twice the
programmed level**. Programming ±1.5 V puts **±3 V** across the sample.

Validation, the safety limit (`safety.max_abs_voltage_v`) and the red dashed
trace in the preview all use this open-circuit voltage. Set
`awg_output_load_ohm: 1e6` to program the sample voltage directly.

## Using the GUI

1. **Instruments**:
   - *Scan* lists the VISA instruments; pick the AWG and the scope.
   - *Connect* identifies them; *Self-check* reads their error queues.
   - *Simulate* uses the built-in simulated bench.
2. **Configuration**: the waveform, scope channels, acquisition and trigger,
   calibration, safety limits and metadata.
   - Values take SI prefixes (`100n`, `2.5 us`, `1M`).
   - The waveform preview and validation messages update as you type.
   - *Load/Save YAML* is available. The last configuration is restored at
     start.
3. **Run**:
   - *Start* runs one measurement. The first run of every session asks for
     confirmation with a summary of voltages, currents and power.
   - **Esc** or *Abort* stops the run at any time. Closing the window during a
     run does the same safe shutdown.
   - *Step mode* pauses before each state (configure AWG, configure scope, arm,
     run, fetch, save) for hardware bring-up.
4. **Data**: browse saved runs, check each file against the schema, and plot
   voltage, current and charge with the P/U/N/D pulses marked.

Each run is saved in `<output_dir>/<timestamp>_<sample_id>/`:

- `run.h5` (the reference format)
- `run.csv` with a `# key: value` header
- `run.json`, a mirror of the metadata

## Debugging at the instrument

| Tool | Use |
|---|---|
| `uv run easyPUND-smoke --list` | What VISA sees, with `*IDN?` and whether the model is supported. |
| `uv run easyPUND-smoke --awg A --scope S [--step]` | Config check → connect → self-check → one low-amplitude (±0.5 V) PUND train → file check and per-pulse ΔQ / peak current table. Exit code 0 OK, 1 run failed, 2 connect failed, 3 invalid config. |
| `uv run easyPUND-scpi ADDRESS` | SCPI console. The error queue is read after every line. `!wave 1` reads a scope channel; `!run file.txt` replays a command file. |
| `uv run easyPUND --debug` | GUI with every SCPI command and reply on the console. |
| `~/.easypund/logs/easypund.log` | Rotating session log. It always contains the full SCPI traffic. |
| `instruments.awg_extra_commands` / `scope_extra_commands` | Raw SCPI lines appended to the configuration, to work around something at the bench without a code change. |

Standalone build: `easyPUND-tools.exe smoke ...` and `easyPUND-tools.exe scpi ...`.

## What happens when something fails

The AWG output is switched off and the scope is stopped after **every** run:
completed, aborted or failed. It is done in a `finally` block, AWG first.

| Failure | Behaviour |
|---|---|
| Invalid configuration (limits, duty cycle, voltage, power, record length) | The run is refused before any instrument is touched; the messages name the field. |
| Output directory not writable | The run stops before the instruments are configured. |
| Timeout on a command | Device clear, one retry, then the run fails with `InstrumentError` naming the instrument, the command and the cause. |
| SCPI error (error queue) | Checked after every configuration group. The run fails and every error-queue entry is logged and saved in the run's event list. |
| No trigger / acquisition never completes | Fails after `scope.timeout_s`. Abort works during the wait. |
| Instrument disconnects | The run ends as `error`. Reconnect from the Instruments page; no restart is needed. |
| Failure while fetching | Channels already fetched are kept in the file. The run is marked `error`. |
| Saving fails (disk full, ...) | Reported as an error. Raw data stays in `run.h5.part`; `easypund.storage.hdf5.recover_partial(run_dir)` turns it into a readable `error` run. |
| Program crash | The same: the `.part` file can be recovered. |

## Development

```bash
uv run pytest                 # 160+ tests, no hardware (GUI tests run offscreen)
uv run ruff check && uv run ruff format --check
uv build                      # wheel + sdist
```

Code layout (`src/easypund/`):

- `instrument/drivers/`: PyMeasure drivers.
  - `Keysight81150A` extends PyMeasure's `Keysight81160A`.
  - `TektronixMSO4` is a new driver for the 4 Series MSO, written in PyMeasure
    style so it can be contributed upstream.
- `instrument/`: controllers (retry, errors, abort), discovery, simulator.
- `waveform.py`, `validation.py`: pure functions; nothing here talks to
  hardware.
- `engine/`: the run state machine and the instrument session.
- `storage/`: HDF5 / CSV / JSON writer and reader. `analysis/`: current,
  charge and per-pulse summary.
- `gui/`: PySide6 + pyqtgraph. All instrument I/O happens in one worker thread.
- `cli/`: the bring-up tools.

### Upstream contributions (PyMeasure)

Candidates to share back once verified on hardware:

- `TektronixMSO4`: there is no 4/5/6 Series MSO driver in PyMeasure yet.
- The 81150A channel extensions: user-waveform upload as DAC codes, output
  impedance/complement/polarity, single-shot arming.
- A fix for `Keysight81160A._preprocess_waveform`, which normalizes by
  `max(data)` instead of `max(abs(data))`.
- Exact-length IEEE 488.2 block reads. The default `read_binary_values` reads
  until timeout on some adapters.
