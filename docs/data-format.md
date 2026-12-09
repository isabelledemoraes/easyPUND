# easyPUND data format (schema 1.0.0)

Each measurement creates one directory:

```
runs/YYYYMMDD-HHMMSS_<sample-id>/
├── run.h5      HDF5, normative (this document)
├── run.csv     the same transients as text, with a "# key: value" header
└── run.json    metadata mirror (config, instrument settings, run events)
```

While a run is in progress the HDF5 file is called `run.h5.part`. It is opened and
closed once per stage, so a crash leaves a readable partial file;
`easypund.storage.hdf5.recover_partial(run_dir)` closes it out with status `error`.

Write order (FR-15): root attributes, `/config` and `/waveform` → what the instruments
applied → `/raw` channel by channel → `/raw/ch<N>/physical` and `/derived` → `/run`.

## Layout

The layout follows SPECS.md §8 exactly. Datasets with a physical meaning carry a
`unit` attribute. Everything marked *(addition)* was added in 1.0.0 without breaking
the §8 schema.

| Path | Content |
|---|---|
| `/` attrs | `schema_version`, `app_version`, `created_utc`, `operator`, `sample_id`, `notes`, `temperature_k` (optional), `awg_idn/firmware/address`, `scope_idn/firmware/address`, `transport` (`GPIB`, `TCPIP`, `SIM`, or e.g. `GPIB/TCPIP`), `pulse_sequence` (`PUND`, `PUND_primer`, `PUND_x4_primer`, …) |
| `/config/waveform/*` | one scalar dataset per `WaveformConfig` field; `primer_level_v` only if set |
| `/config/scope/n_channels` | number of enabled channels |
| `/config/scope/ch<N>/*` | `role`, `enabled`, `probe_attenuation`, `vertical_scale_v` (the value used; attr `auto=True` if computed), `offset_v`, `coupling`, `termination_ohm` |
| `/config/scope/*` | `timebase_s` (as applied), `acq_mode`, `average_n`, `trigger_source`, `trigger_level_v`, `pre_trigger_s`, `post_trigger_s` (as applied); *(addition)* `sample_rate_sps`, `record_length`, `instrument_settings` (the scope's `SET?` answer) |
| `/config/awg_applied/*` | *(addition)* read back from the AWG: `frequency_hz`, `effective_sample_rate_sps`, `amplitude_v`, `offset_v`, `high_v`, `low_v`, `load_ohm`, `n_points`, `channel` |
| `/config/calibration/*` | `r_sense_ohm`, `awg_output_load_ohm`, `awg_source_impedance_ohm`, `sense_amp_gain_v_per_a`, `current_source`, `electrode_area_m2`, `film_thickness_m`, `relative_permittivity`, `expected_pr_c_per_m2`, `sign_convention`, `trigger_to_pulse_delay_s` |
| `/config/safety/*` | `max_abs_voltage_v`, `max_pulse_width_s`, `max_duty_cycle`, `max_resistor_power_w`, `session_confirmed` |
| `/waveform/design_points` | (N, 2) array of `(t [s], v [V])` corner points; attrs `sample_rate_sps`, `duration_s`, `units_v`, `units_t` |
| `/waveform/samples_v`, `/waveform/dac_codes` | *(addition)* the uploaded samples (V, after 14-bit quantization) and DAC codes (attrs `high_v`, `low_v`) |
| `/waveform` attr `pulses` | *(addition)* JSON list of `{label, level_v, t_start_s, t_end_s, switching}` (times from the start of the waveform) |
| `/raw` attr `partial` | `True` unless the run completed |
| `/raw/t` | common time axis [s], 0 = trigger; attrs `origin="pre_trigger"`, `x_increment_s` |
| `/raw/ch<N>/v` | voltage at the scope **input connector** [V]; attrs `role`, `probe_attenuation`, `coupling`, `y_origin`, `y_offset`, `y_scale` (so that `v = (codes − y_offset) · y_scale + y_origin`), `x_increment`, `record_length`, `scope_encoding`, `acq_mode`, `average_n`; *(addition)* `termination_ohm`, `scope_attenuation`, `clipped` |
| `/raw/ch<N>/codes` | *(addition)* raw int16 ADC codes as transferred |
| `/raw/ch<N>/physical` | physical quantity at the sample, attrs `quantity`, `unit`: drive `v × probe_attenuation` [V]; sense_resistor `v × probe_attenuation / R_eff` [A]; sense_amp `v × probe_attenuation / gain` [A] |
| `/derived/v_sample` | `drive − i × R_eff` [V] |
| `/derived/i_used` | the current selected by `current_source`, sign convention applied [A] |
| `/derived/i_sense_resistor`, `/derived/i_sense_amp` | if that channel was acquired [A] |
| `/derived/charge` | cumulative trapezoid of `i_used` from the start of the record [C]; attrs `integration_method`, `current_source`, `sign_convention` |
| `/derived` attrs | *(addition)* `r_sense_effective_ohm`, `notes` |
| `/run` attrs | `status` (`completed`, `aborted`, `error`), `error_message`, `t_start_utc`, `t_end_utc`, `abort_state` |
| `/run/events` | JSON list of `{t_utc, t_mono, kind, state, message, ...}`: state transitions, retries, SCPI errors, warnings, the shutdown, errors with traceback |

`R_eff` is `r_sense_ohm`, in parallel with 50 Ω if the sense channel's scope input is
terminated in 50 Ω.

## Reading

```python
from easypund.storage.hdf5 import read_run, validate_run

problems = validate_run("runs/20261209-101500_HZO-12")   # [] if valid
run = read_run("runs/20261209-101500_HZO-12")
t, q = run.t, run.derived["charge"]
for p in run.pulses:            # P, U, N, D windows
    print(p["label"], p["t_start_s"])
```

Readers must tolerate a missing `/derived` and missing optional channels. Any breaking
change requires a new major `schema_version`.

## CSV

Lines starting with `#` give `key: value` metadata (the root attributes, the run status,
timestamps and channel roles). They are followed by the header row
`time_s, ch<N>_V… (one per enabled channel), i_used_A, charge_C`. The `ch<N>_V`
columns are voltages at the scope input. Load it with
`numpy.loadtxt(path, delimiter=",", comments="#", skiprows=1)` or
`pandas.read_csv(path, comment="#")`.
