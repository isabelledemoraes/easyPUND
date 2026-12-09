# Hardware bring-up checklist

The software was developed and tested against a simulated bench only. This
checklist is for the first session with the real Keysight 81150A and Tektronix
MSO44. Work through it top to bottom. Each step uses one of the debugging tools
and says what a good result looks like.

**Before anything else: use a dummy load, not a sample.** For the first steps,
use a 50 Ω through-termination or a known capacitor (for example 100 pF) in
place of the ferroelectric sample.

## Tools

| Tool | What it is for |
|---|---|
| `uv run easyPUND-scpi <address>` | Type single SCPI commands. The error queue is read after every line, so an error shows up next to the command that caused it. `!help` lists the console commands. |
| `uv run easyPUND-smoke ...` | The real measurement engine from the console: config check → connect → self-check → one low-amplitude (±0.5 V) PUND train → file check and per-pulse ΔQ table. `--step` pauses before each state. |
| `uv run easyPUND --debug` | The GUI, with every SCPI command and reply printed to the console. *Run → Step mode* pauses before each state, so you can look at the instrument front panels. |
| Session log | `~/.easypund/logs/easypund.log` (rotating). It always contains the full SCPI traffic at DEBUG level, even when the console is quiet. Long binary blocks are truncated to 400 characters. |
| `instruments.awg_extra_commands` / `scope_extra_commands` | Config escape hatch: raw SCPI lines sent after the normal configuration and before the error check. This lets you fix up a setting at the bench without changing code. Leave these empty in normal use. |

With the standalone Windows build, use `easyPUND-tools.exe smoke ...` and
`easyPUND-tools.exe scpi ...` instead of the `uv run` commands.

## 1. VISA and addresses

```bash
uv run easyPUND-smoke --list
```

Both instruments should appear with their `*IDN?` and `[supported]`.

- GPIB needs NI-VISA or Keysight IO Libraries. pyvisa-py does not do GPIB on
  Windows.
- For the MSO44 over LAN: *Utility → I/O → LAN* shows the IP address. The VISA
  address is `TCPIP0::<ip>::INSTR`.
- If an instrument is listed but `*IDN?` times out, another program (for
  example Keysight Connection Expert or TekScope) may be holding it.

## 2. Connect and self-check

```bash
uv run easyPUND-smoke --awg GPIB0::10::INSTR --scope TCPIP0::<ip>::INSTR --connect-only
```

Expect `OK` for both instruments. Errors already in the queue are printed once
and then cleared; leftovers from front-panel use are common and harmless.

## 3. AWG commands (dummy load, AWG output into the scope at 50 Ω)

Open `uv run easyPUND-scpi GPIB0::10::INSTR` and check these commands. Each was
written from the 81160A SCPI tree and is marked **VERIFY** in the code:

| Check | Commands | Expected |
|---|---|---|
| Load setting | `:OUTP1:LOAD 50` then `:OUTP1:LOAD?` | `5.0E+01`, no error |
| Source impedance | `:OUTP1:IMP?` | `5.0E+01` (VERIFY: command exists on the 81150A) |
| Complement / polarity | `:OUTP1:COMP?`, `:OUTP1:POL?` | `0`, `NORM` (VERIFY) |
| Arm sense | `:ARM:SENS1?` | `EDGE` (VERIFY) |
| Single shot | `:ARM:SOUR1 MAN`, `:TRIG1:COUN 1` | no error |
| **Idle level between triggers** | after a run, measure the output with the scope | **0 V**. If it sits at the first or last sample value, or at the offset, the waveform must start and end at 0 V. It already does: `lead_time_s` and `tail_time_s` add 0 V at both ends. Confirm this on the scope. |
| Arbitrary frequency range | `:FREQ1 64516.129` (default waveform) | no error. Check the limits in `limits.py: AWG_ARB_FREQ_RANGE_HZ`. |
| Amplitude window | try ±5 V into 50 Ω | the AWG may refuse depending on its amplifier option. Note the actual limits in `limits.py`. |

Then run the waveform upload exactly as the engine does it, in step mode:

```bash
uv run easyPUND-smoke --awg ... --scope ... --step
```

At **CONFIG_SCOPE** (the AWG has just been programmed), look at the AWG front
panel: user waveform selected, frequency and levels as printed. At **RUN**,
press Enter and check that the scope triggers.

## 4. Trigger path

The default is `scope.trigger_source = awg_trigger_out`: **AWG Trigger Out →
scope AUX In**. The software does not program the AWG trigger output. It relies
on the 81150A emitting a trigger pulse at the start of each waveform period
(VERIFY on the AWG front panel: *Trigger Out* setting).

- The MSO44 AUX input is used with `TRIG:A:EDGE:SOU AUX` and the level from
  `scope.trigger_level_v` (`TRIG:AUXLEV`). VERIFY that AUX is available as an
  edge source on this model and firmware. If not, set `trigger_source: edge`.
  The scope then triggers on the drive channel (`trigger_edge_channel`).
- Measure the delay from the trigger edge to the start of the waveform once.
  Store it in `calibration.trigger_to_pulse_delay_s`. It is only used to place
  the P/U/N/D markers and the per-pulse ΔQ windows; the raw data is not shifted.
- Scope state: the software arms with `ACQ:STOPA SEQ; ACQ:STATE 1` and fires
  only when `TRIG:STATE?` answers `READY`. If arming times out, the pre-trigger
  is not filling up: check the horizontal settings with `easyPUND-scpi` (`SET?`
  is stored in the run file as `/config/scope/instrument_settings`).

## 5. Scope acquisition

With `easyPUND-scpi TCPIP0::<ip>::INSTR` after a run:

- `!wave 1` reads CH1 exactly as the engine does (`DAT:ENC RIB; DAT:WID 2`,
  preamble, `CURV?` block) and prints statistics. The min/max must match the
  screen.
- `CH2:TER?` shows `50` or `1.0E+6` as configured. **50 Ω inputs: 5 V RMS
  maximum** (VERIFY, `limits.py`). Validation refuses configurations that
  would exceed this.
- Probes: the software reads `CH<n>:PRO:GAIN?` and warns if it disagrees with
  `probe_attenuation` in the config. With a probe connected, the scope already
  returns volts at the probe tip.
- Check that a waveform transfer of the default record length takes well under
  the timeout (`!wave` prints the time).

## 6. The voltage-doubling gotcha

The 81150A levels are calibrated *into the load you tell it*
(`calibration.awg_output_load_ohm`, `OUTP:LOAD`). A charged capacitor draws no
current, so it sees the **open-circuit** voltage. With `OUTP:LOAD 50` that is
**twice the programmed level**: programming ±1.5 V puts ±3 V across the sample
once it has charged. The validation, the safety limit
(`safety.max_abs_voltage_v`) and the preview's red dashed trace all use this
open-circuit voltage. To program the voltage at the sample directly, set
`awg_output_load_ohm` to `1e6` (high-Z). The AWG then programs the
open-circuit level.

Check this once with the dummy capacitor: the plateau on the drive channel
(1 MΩ input, at the sample node) should be 2× the programmed level.

## 7. Sense resistor with a 50 Ω scope termination

If the sense channel uses a 50 Ω termination, it sits in parallel with
`R_sense`. The software uses `R_eff = R_sense ∥ 50 Ω` (25 Ω for a 50 Ω
resistor) to compute the current. The value used is stored in the run file
(attribute `r_sense_effective_ohm` of `/derived`). With a 1 MΩ termination, `R_eff ≈ R_sense`.

## 8. First real sample

1. Start with `--amplitude 0.5` (the default): ±1 V at the sample, normally
   below the coercive voltage. P, U, N and D should all show ΔQ ≈ 0.
2. Raise the amplitude in steps. Switching shows up as large ΔQ of opposite
   sign for P and N, while U and D stay near zero. With `sign_convention: "+"`
   the current is positive when it flows from the drive node through the sample
   into R_sense.
3. Then move to the GUI for normal use.

## When something fails

| Symptom | Where to look |
|---|---|
| `InstrumentError: <instr> @ <addr>: '<command>' failed: ...` | The error names the instrument, the exact command and the cause. Try the same command in `easyPUND-scpi`. |
| `SCPI error after '<group>'` | Error-queue entries after a configuration group: the log shows every command of the group just above it. |
| Timeout on one command | It is retried once after a device clear. A second timeout fails the run. Raise `instruments.timeout_ms` for slow waveform transfers. |
| Disconnect during a run | The run ends as `error` and the AWG output is switched off if the AWG is still reachable. Reconnect from the Instruments page or rerun the smoke test; no restart is needed. |
| Crash or kill during a run | `run.h5.part` stays in the run folder. `easypund.storage.hdf5.recover_partial(<run dir>)` closes it out as an `error` run that can be read. |
| Anything else | Attach `~/.easypund/logs/easypund.log` and the run folder. Between them they contain every command, reply and event. |

## VERIFY items in the code

`grep -rn VERIFY src/` lists them. Once confirmed or corrected, remove the
marker:

- `instrument/limits.py`: arbitrary frequency range, minimum points, output
  amplifier window, 50 Ω input maximum, maximum sample rate and record length,
  vertical scale ranges.
- `instrument/drivers/keysight81150A.py`: `OUTP:IMP`, `OUTP:COMP`, `OUTP:POL`,
  `ARM:SENS`, the idle level between single-shot triggers.
- Trigger path: AWG Trigger Out behaviour, MSO44 AUX as an edge source.
