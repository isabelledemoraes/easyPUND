# easyPUND — Specification & Build Plan

## 1. Summary

**easyPUND**: a desktop application to run PUND (Positive-Up-Negative-Down) measurements on ferroic capacitor samples. An arbitrary waveform generator (AWG) produces the pulse train; an oscilloscope captures the voltage/current transients, triggered by the AWG. The app auto-detects instruments, configures and executes the measurement, stores raw + derived data in HDF5 with full metadata (plus CSV export with a header), handles errors and aborts gracefully, and later supports feature extraction and analysis.

Repository: `easyPUND` (already created by the team). Code and this spec live there; this document is `SPECS.md`.

## 2. Measurement background (what the software must encode)

- PUND train: 5 pulses — P (switching, from a primed state), UP (non-switching), N (switching, negative), D (non-switching). Switchable polarization comes from `Q(P) − Q(UP)` and `Q(N) − Q(D)`.
- The waveform is built as **one arbitrary waveform segment** uploaded to the AWG (not 5 separate pulses). Parameters: high/low level, pulse width, rise/fall time, inter-pulse spacing, optional primer pulse(s), tail so the train fits one scope record.
- **Default measurement scheme**: series **50 Ω sense resistor**; the scope digitizes (a) the applied voltage across the sample and (b) the voltage across the sense resistor, from which current `i = V_R / R`. A **sense amplifier** (e.g. a transimpedance/current amplifier) may optionally be inserted; its output is a third channel. No high-voltage amplifier is envisioned for now, but amplitude safety limits remain enforced.
- Three potential scope channels: **CH-drive** (applied voltage), **CH-sense** (50 Ω resistor voltage), **CH-amp** (sense-amplifier output). Channels are individually enabled; exactly one current source is used for analysis (`sense_resistor` default, or `sense_amp`).
- **Triggering**: scope triggered by the AWG's trigger-out/sync connector (preferred); edge-trigger-on-signal as fallback. Scope runs single-sequence ("stop after 1") acquisition.

## 3. Hardware assumptions

| Item | Detail |
|---|---|
| AWG | Keysight 81150A pulse/function/arbitrary/noise generator (14-bit, 2 GSa/s, 512 kSa arbitrary memory per channel, 2 channels), SCPI |
| Scope | Tektronix **MSO44** (4 analog channels, 12-bit ADC, per-channel 50 Ω / 1 MΩ termination, rear/front AUX trigger input) |
| Sense circuit | 50 Ω series resistor (default), optional sense amplifier in parallel path |
| Interfaces | GPIB now; LAN (VXI-11/TCPIP) soon. Both via VISA, transport is config not code |
| OS | Windows lab PC primary; code stays cross-platform |

## 4. Technology stack

- **Python ≥ 3.10**, package `easyPUND`, managed with **uv** (`pyproject.toml` + committed `uv.lock` for reproducible environments; no `requirements.txt` drift, no conda needed).
- **PyMeasure** — instrument base classes and `Adapter`/VISA layering. PyMeasure ≥ 0.16 ships `Keysight81160A`, the sibling of the 81150A documented in the same User's Guide with the same SCPI tree, so the AWG driver is `Keysight81150A(Keysight81160A)`, overriding the 81150A limits (10 Vpp into 50 Ω on the high-voltage amplifier, 120 MHz) and adding what PUND needs: user-defined waveform download (binary block), triggered burst mode, Sync Out A configuration for scope triggering, `*OPC` waits, `SYST:ERR?` checks. Scope: PyMeasure has no MSO4-series driver, so a full driver `TektronixMSO4(pymeasure.Instrument)` (channels, acquisition, horizontal, trigger, data transfer, error/event queue) is written from the MSO4/5/6 programmer manual, cross-checked against the command tree in Tektronix's `tm_devices` package. Both drivers follow PyMeasure conventions (`control`/`measurement`, `Channel`, validators, `expected_protocol` tests) so they can be contributed upstream.
- **PyVISA** (NI-VISA backend for GPIB; `pyvisa-py` fallback for LAN), **PySide6** + **pyqtgraph** for the GUI, **h5py** for storage, **numpy**, **pandas**, **pyyaml**.
- **pytest** + PyMeasure mock-adapter pattern for hardware-free tests; **ruff** for lint/format.
- **Standalone**: everything runs via `uv run easyPUND`; a build target produces a **standalone executable** (PyInstaller onefile) so the lab PC needs no Python installation.

## 5. Architecture (4 layers, strict dependency direction)

```
GUI (PySide6)  →  Measurement Engine (QThread worker, state machine)
                        ↓                    ↓
              Instrument Layer          Persistence Layer
        (drivers over PyMeasure)        (HDF5 + CSV + logging)
```

- **Instrument layer**: `discover_instruments()` scans `pyvisa.ResourceManager().list_resources()`, queries `*IDN?` with short timeout, maps vendor/model → driver via a registry dict. Manual VISA-address override and reconnect supported. Uniform driver interface: `connect()`, `reset()`, `apply_config(dict)`, `self_check()`, `shutdown_safe()`; SCPI error queue (`SYST:ERR?`) checked after critical command groups.
- **Buffered acquisition**: scope configured for single-sequence acquisition; engine arms it, triggers the AWG, polls `*OPC`/`TER?`, and only when the record is complete transfers each channel **in one binary block** (`query_binary_values`, WORD/BIG-endian for Tek, with `WFMOutpre` preamble parsing → x-increment/y-origin/y-scale). No per-sample polling, no ASCII transfers.
- **Engine**: explicit state machine (`IDLE → VALIDATE → CONFIG_AWG → CONFIG_SCOPE → ARM → RUN → FETCH → SAVE → DONE/ABORTED/ERROR`) in a worker thread, emitting Qt signals; Abort checked between every state and inside wait loops.
- **Persistence**: one directory per run `runs/YYYYMMDD-HHMMSS_<sample-id>/` with `run.h5`, `run.csv`, `run.json` (metadata mirror). Atomic writes (temp + rename), flushed even on abort.
- **GUI** pages: *Instruments*, *Configuration*, *Run*, *Data* (v2: *Analysis*). Config load/save as YAML.

## 6. Functional requirements

**Instrument management**
- FR-1 Auto-detect all VISA resources, identify via `*IDN?`, show vendor/model/serial/address; dropdown selection for AWG and scope; manual address entry; reconnect button.
- FR-2 Transparent over GPIB and TCPIP/VXI-11 resource strings.
- FR-3 On connect: identity, options, firmware; clear warning if the model is unsupported.

**Configuration**
- FR-4 PUND waveform parameters: high/low level (V), pulse width, rise/fall time, inter-pulse delay, number of pulse pairs (2 = classic PUND), optional primer pulses, tail time, AWG sample clock. Live preview plot computed in software before any hardware contact. Validation must enforce 81150A limits: sample clock ≤ 2 GSa/s, waveform length ≤ 512 kSa per channel, 14-bit vertical quantization (minimum resolvable step must be checked against expected currents), and output amplitude within the instrument's range for the configured load.
- FR-5 Channel mapping: per-channel enable, role assignment (`drive`, `sense_resistor`, `sense_amp`), probe attenuation, vertical scale (auto-estimated from expected amplitude with margin, or manual), timebase auto-computed to cover the full train, acquisition mode (sample / high-res / average N), trigger source (AWG trigger-out or channel edge) and level.
- FR-6 Calibration parameters: `R_sense = 50 Ω` (default, editable), sense-amplifier transimpedance gain [V/A] (when used), AWG output load setting (`awg_output_load_ohm`, default 50 — the 81150A amplitude is specified into 50 Ω; into a high-impedance load the actual output is larger, so the load assumption must be recorded and the voltage at the sample computed from the actual divider, not from the AWG amplitude setting), scope input termination per channel (`termination_ohm`, 50 Ω or 1 MΩ — a 50 Ω scope input in parallel with the 50 Ω sense resistor halves the sensed voltage, so it is recorded and used in the current calculation), electrode area, film thickness, AWG-trigger-out → pulse-start delay (scope pre/post-trigger), sign conventions.
- FR-7 Sample/run metadata: sample ID, operator, notes, temperature (manual entry in v1), timestamp.
- FR-8 Safety limits: max |voltage|, max pulse width, max duty cycle, and **max power dissipated in the sense resistor** (`P = V_R²/R` — warn/error against the resistor's rating, default 0.5 W). First run of a session requires explicit confirmation; Abort always available.
- FR-9 Save/load configuration as YAML; last-used config auto-restored.

**Execution**
- FR-10 Single-shot run: build waveform → upload to AWG (binary block) → configure scope → arm scope → AWG output ON → trigger → wait for scope completion → bulk-fetch all enabled channels → compute derived signals → save → AWG output OFF.
- FR-11 Abort at any point; `finally`-guaranteed shutdown always turns AWG output OFF and stops the scope (also on exception and window close).
- FR-12 Post-run: auto-load and display the acquired transients.

**Data**
- FR-13 HDF5 layout — see §8 (schema is normative).
- FR-14 CSV export: leading `# key: value` comment block mirroring root + run metadata, then columns `time_s`, one `ch<N>_V` per enabled channel (MSO44: up to 4), `i_used_A, charge_C`.
- FR-15 No data loss on crash: config + raw data written before derived data; HDF5 written to `<name>.h5.part` then renamed.

**Error handling**
- FR-16 Instrument I/O wrapped with timeout + one automatic retry; second failure → `ERROR` state with a readable message (instrument, command, exception); already-fetched data is kept.
- FR-17 SCPI error queue checked after configuration uploads; errors logged and reported, never silently ignored.
- FR-18 Rotating session log file + console; SCPI command logging at DEBUG (toggleable).
- FR-19 GUI never freezes: all I/O in worker threads; window close during a run triggers the same safe shutdown as Abort.
- FR-20 After a communication failure, disconnect/reconnect without app restart; reconnect re-identifies instruments.

## 7. Non-functional requirements

- NFR-1 **uv-managed, reproducible**: project initialized with `uv init --package`; all deps in `pyproject.toml`; `uv.lock` committed; documented commands `uv sync`, `uv run easyPUND`, `uv run pytest`, `uv run ruff check`. No global/pip installs; instructions use uv exclusively.
- NFR-2 **Standalone build**: `uv build` produces an installable wheel; a PyInstaller target produces `dist/easyPUND(.exe)` runnable without Python. Both documented; the GUI entry point must work from both.
- NFR-3 Hardware-free development: full end-to-end run against simulated instruments (mock adapters + simulated scope returning synthetic PUND transients).
- NFR-4 Waveform generation is a pure function `params → numpy array`, unit-tested against golden values.
- NFR-5 Driver methods document the SCPI commands they issue; ruff-clean; type-hinted; ≥80% coverage on non-GUI modules.
- NFR-6 No blocking GUI calls; Abort latency < 1 s (checked between SCPI steps).

## 8. HDF5 schema (normative, `schema_version = "1.0.0"`)

```
/                                    (root)
├─ attrs
│   schema_version        "1.0.0"
│   app_version, created_utc
│   operator, sample_id, notes
│   temperature_k         (float, optional; manual entry in v1)
│   awg_idn, awg_firmware, awg_address
│   scope_idn, scope_firmware, scope_address
│   transport             "GPIB" | "TCPIP"
│   pulse_sequence        "PUND" | "PUND_primer" | custom tag
│
├─ /config                          one dataset per parameter, all with unit attrs
│   ├─ /waveform
│   │     high_level_v, low_level_v, pulse_width_s, rise_time_s,
│   │     fall_time_s, inter_pulse_delay_s, n_pulse_pairs,
│   │     primer_pulses (int), primer_level_v (opt), tail_time_s,
│   │     sample_rate_sps
│   ├─ /scope
│   │     n_channels (int)
│   │     ch<N>/role          "drive" | "sense_resistor" | "sense_amp"
│   │     ch<N>/enabled       (bool)
│   │     ch<N>/probe_attenuation, vertical_scale_v, offset_v, coupling,
│   │     ch<N>/termination_ohm  (50 | 1e6; added in 1.0.0, non-breaking)
│   │     timebase_s, acq_mode ("sample"|"hires"|"average"), average_n
│   │     trigger_source ("awg_trigger_out"|"edge"), trigger_level_v,
│   │     pre_trigger_s, post_trigger_s
│   ├─ /calibration
│   │     r_sense_ohm          default 50.0
│   │     awg_output_load_ohm  default 50.0 (load assumption used for the
│   │                                 AWG amplitude calibration)
│   │     sense_amp_gain_v_per_a   (0/absent if unused)
│   │     current_source       "sense_resistor" | "sense_amp"
│   │     electrode_area_m2, film_thickness_m
│   │     sign_convention      "+"|"-" (drive polarity vs. polarization sign)
│   └─ /safety
│         max_abs_voltage_v, max_pulse_width_s, max_duty_cycle,
│         max_resistor_power_w, session_confirmed (bool)
│
├─ /waveform                        the ideal waveform as designed
│   └─ design_points             (f8) voltage-time points
│       attrs: sample_rate_sps, duration_s, units_v "V", units_t "s"
│
├─ /raw                             exactly as digitized by the scope
│   ├─ t                        (f8) common time axis [s]
│   │     attrs: origin ("pre_trigger"), x_increment_s
│   └─ ch<N>/
│       ├─ v                    (f8) voltage as measured at the scope input [V]
│       │     attrs: role, probe_attenuation, coupling,
│       │            y_origin, y_offset, y_scale, x_increment,
│       │            record_length, scope_encoding ("WORD_BIG_ENDIAN"),
│       │            acq_mode, average_n
│       └─ physical             (f8) physical quantity at the sample
│             attrs: quantity "voltage"|"current", unit "V"|"A"
│             (drive: V×attenuation; sense_resistor: v/R; sense_amp: v/gain)
│
├─ /derived                          computed post-acquisition
│   ├─ v_sample                 (f8) [V]  = drive_v − i_used × R_sense
│   │                                     (drive probe on the AWG side of the
│   │                                      sample + R_sense pair, see README)
│   ├─ i_used                   (f8) [A]  the current selected by
│   │                                     /config/calibration/current_source
│   ├─ i_sense_resistor         (f8) [A]  (only if that channel enabled)
│   ├─ i_sense_amp              (f8) [A]  (only if that channel enabled)
│   └─ charge                   (f8) [C]  cumulative integral of i_used
│       attrs: integration_method "cumulative_trapezoid",
│              current_source, sign_convention
│
└─ /run                              run bookkeeping
    ├─ attrs: status "completed"|"aborted"|"error", error_message (opt),
    │         t_start_utc, t_end_utc, abort_state (state at abort, opt)
    └─ events                    (JSON string) state-machine transitions with
                                  timestamps, incl. retries and SCPI errors
```

Rules: every dataset carries `unit` attrs where physical; `/raw` must exist even if the run aborted (partial); readers must tolerate missing `/derived` and missing optional channels; `schema_version` bump required for any breaking change (additions are non-breaking).

## 9. Roadmap

- **v1 (this spec)**: single-shot PUND, auto-detect, HDF5/CSV, GUI, robust errors, standalone build.
- **v2**: parameter sweeps (amplitude, pulse width, cycling → fatigue runs), one dataset per point + HDF5 run index; live plotting of each transient as it completes; *Analysis* page: Q–V loops, `2Pr = Q(P) − Q(UP)` extraction, coercive-field estimate from current peaks, leakage background subtraction, batch comparison and export.

## 10. Open questions

1. **Exact scope model** (user confirming Monday) → decides whether PyMeasure's Tek drivers fit or a new driver is needed; M3 has a checkpoint => After checking, the oscilloscope model is a Tektronix MSO44 which is not implemented in pymeasure. Two options possible: re-implement an instrument in pymeasure to offer full control of that oscilloscope, or use tektronix python libraries, i.e. tm_devices+tm_data_types or TekHSI.
   **Decision:** write a full PyMeasure driver for the MSO4 series (GPIB-compatible, fits the driver registry and mock testing, upstreamable to PyMeasure), using `tm_devices`' generated command tree as a syntax reference. TekHSI is LAN-only and is not used.
2. 50 Ω resistor power rating (default assumed 0.5 W for safety validation).
3. Sense amplifier model and its gain setting (fixed or programmable? affects metadata and possibly a driver). -> The amplifier is still getting built but we target roughly a x100 transimpedance amplifier gain.
4. Probe types/attenuation factors in use.
5. Expected voltage/pulse-width ranges (drives scope defaults and AWG sample-rate decisions).
6. Required sample voltage vs. 81150A output limits (amplitude is specified into 50 Ω; with the 50 Ω sense resistor in series, the field across the sample depends on the sample impedance) → decides whether a voltage amplifier becomes necessary later; safety-limit defaults depend on it.

---

# Part 2 — Step-by-step build plan

Work in milestones; each has deliverables and acceptance criteria; commit per milestone; never start a milestone before the previous one's criteria pass.

**M0 — Scaffold (uv)**
- `uv init --package easyPUND` (src layout): `instrument/`, `engine/`, `storage/`, `gui/`, `analysis/` (empty); add deps with `uv add` (pymeasure, pyvisa, pyvisa-py, PySide6, pyqtgraph, h5py, numpy, pandas, pyyaml); dev deps `uv add --dev pytest ruff`; commit `uv.lock`; ruff + pytest config; CI running `uv sync && uv run ruff check && uv run pytest`.
- ✅ `uv sync`, `uv run pytest`, `uv run ruff check` pass; `uv run easyPUND` opens an empty Qt window.

**M1 — Waveform model (pure, no hardware)**
- `PundParams` dataclass + validation (safety limits, 81150A feasibility: sample clock ≤ 2 GSa/s, ≤ 512 kSa points, amplitude range for the configured load; resistor power check); `build_waveform(params) → numpy array` (pure function, 14-bit-aware rounding); preview plotting.
- Unit tests: golden values for classic 5-pulse train; edge cases (rise ≥ width, delay 0, max points).
- ✅ Tests pass; preview renders the expected train.

## M2 — Instrument layer: discovery + AWG driver
- `discover_instruments()` with `*IDN?` and driver registry; new `Keysight81150A(pymeasure.Instrument)` driver (no upstream driver exists — write from the 81150A User Guide programming reference): user-defined waveform upload (`SOURce:FUNC:USER` + binary block download), sample clock, amplitude/offset with load setting, triggered burst mode (NCycle = 1), output ON/OFF, Sync Out A routed to the scope trigger, `*OPC` waits, `SYST:ERR?` checks, `shutdown_safe()`.
- Unit tests with a mock adapter recording SCPI; `SimulatedAWG` for integration tests.
- ✅ SCPI sequence matches the 81150A programming reference; discovery test passes with simulated resources.

**M3 — Instrument layer: oscilloscope driver**
- Scope model confirmed: MSO44 → write `TektronixMSO4(Instrument)`: single-sequence acquisition, trigger/channel/probe config, timebase, `WFMOutpre` setup, preamble parsing, binary `CURVe?` fetch → `(t, v)` arrays, `shutdown_safe()`.
- Mock adapter + `SimulatedScope` returning synthetic PUND transients (switching current + capacitive spike).
- ✅ Round-trip test (simulated scope → driver → arrays identical to source); binary encode/decode explicitly tested.

**M4 — Measurement engine**
- `PundWorker(QThread)` implementing the FR-10 state machine with signals (`state_changed`, `progress`, `error`, `finished`); Abort checked between states and in waits; `finally` = safe shutdown; retry-once-on-timeout wrapper.
- End-to-end test with `SimulatedAWG` + `SimulatedScope`; abort mid-run leaves instruments safe and writes partial `/raw`.
- ✅ Simulated run completes; abort and injected-failure paths tested.

**M5 — Persistence**
- `RunWriter` implementing §8 exactly + FR-14/15 (CSV header block, atomic writes, run directory naming). Include a `validate_run(path)` utility checking the schema (used by tests and by the Analysis page later).
- Tests: reopen and verify schema, units, metadata; kill-mid-write leaves a valid file.
- ✅ Round-trip tests pass; `docs/data-format.md` documents the schema.

**M6 — GUI v1**
- Pages: Instruments (scan/connect/IDN), Configuration (grouped params incl. the 3-channel mapping, YAML load/save, live waveform preview, validation with safety limits incl. resistor power), Run (start/confirm/abort, state + progress, post-run plot), Data (list runs, load HDF5, plot transients).
- All instrument access via the worker thread; error dialogs wired to engine errors; close-event triggers safe shutdown.
- ✅ `docs/manual-testing.md` checklist executes against simulated instruments; no direct instrument calls from GUI slots.

**M7 — Robustness hardening**
- Fail-injection: disconnect mid-run, SCPI error, timeout on fetch, window closed mid-run; session log rotation; reconnect flow (FR-20); config edge cases.
- ✅ All fail-injection tests pass; README documents behavior per failure mode.

**M8 — Packaging, docs, hardware bring-up**
- `uv build` (wheel) + PyInstaller standalone target (`uv run pyinstaller` spec → `dist/easyPUND(.exe)`); verify the GUI launches from the executable on a clean machine.
- README: uv install instructions, wiring diagram (81150A ch1 → sample → 50 Ω → scope; optional sense amplifier branch; 81150A Sync Out A → scope ext. trig), calibration procedure (incl. the load/divider correction), troubleshooting.
- CLI `uv run easyPUND-smoke`: connects, uploads a low-amplitude train, triggers, fetches, prints a summary — first-contact script for real hardware at safe amplitude.
- ✅ Wheel + standalone executable build; smoke-test procedure documented for the first lab session.

**M9 — v2 (sweeps, live view, analysis)** — only after v1 is validated on hardware:
- Sweep engine looping the v1 state machine over amplitude/pulse-width/repetition; one dataset per point + run index; live pyqtgraph plots from worker signals.
- `analysis/`: `extract_features(run.h5)` → switched charge per pulse, 2Pr, coercive-field estimate, leakage estimate; Analysis page with plots and CSV/figure export; fatigue comparison view.

**Execution notes for the agent**
- Confirm the scope model before M3; keep all model-specific SCPI inside `instrument/`.
- Prefer extending PyMeasure drivers over reimplementing; upstream worthwhile driver fixes.
- Never put SCPI strings outside `instrument/`; never do instrument I/O outside the engine thread.
- GPIB vs LAN is configuration only (VISA resource strings) — the LAN migration must not require code changes.


## 11. Implementation notes (agreed during build)

- **81150A arbitrary sample rate**: the instrument has no direct sample-clock command for user waveforms; the waveform is played at `FREQ = sample_rate / n_points`. The app sets the frequency from the requested sample rate and records the effective sample rate (`n_points × FREQ?`) actually applied.
- **81150A DAC scaling**: the designed waveform is mapped to the full ±8191 DAC range with `VOLT:HIGH = max(v)`, `VOLT:LOW = min(v)` so the whole 14-bit range is used; the quantization step `(high − low)/16382` is reported by validation.
- **Wiring convention**: the `drive` channel probes the node between the AWG output and the sample; the sample's other electrode goes to `R_sense` to ground, which the `sense_resistor` channel probes. Hence `v_sample = drive_v − i × R_sense`.
- **Hardware debugging**: every SCPI command/response is logged (DEBUG, toggleable); `easyPUND-smoke` runs the measurement step by step with optional pauses; `easyPUND-scpi` is an interactive SCPI console with error-queue display. Commands not yet verified on hardware are listed in `docs/hardware-bringup.md`.
