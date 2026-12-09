"""``easyPUND-smoke``: hardware bring-up from the command line.

Runs the same engine as the GUI, step by step and loudly, with a low-amplitude
waveform by default, so that every SCPI command and every instrument answer
ends up in the console / log file. Typical first session at the bench::

    easyPUND-smoke --list                                   # what does VISA see?
    easyPUND-smoke --awg GPIB0::10::INSTR --scope TCPIP0::192.168.1.20::INSTR --connect-only
    easyPUND-smoke --awg ... --scope ... --step             # pause before each state
    easyPUND-smoke --awg ... --scope ... --amplitude 1.0    # then raise the level

Exit codes: 0 OK, 1 run failed or aborted, 2 could not connect, 3 invalid configuration.
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
from pathlib import Path

from easypund.cli import utf8_console
from easypund.config import AppConfig
from easypund.engine.runner import EngineCallbacks, PundRun, State
from easypund.engine.session import InstrumentSession
from easypund.instrument.base import InstrumentError
from easypund.instrument.discovery import discover_instruments
from easypund.logging_setup import setup_logging
from easypund.validation import summary_text, validate

log = logging.getLogger("easypund.smoke")

SMOKE_AMPLITUDE_V = 0.5


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="easyPUND-smoke",
        description="Bring-up test: connect, check, fire one low-amplitude PUND train, report.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("\n\n", 1)[1] if __doc__ else None,
    )
    p.add_argument("--list", action="store_true", help="list VISA instruments and exit")
    p.add_argument("--awg", help="AWG VISA address (overrides the config)")
    p.add_argument("--scope", help="scope VISA address (overrides the config)")
    p.add_argument("--config", help="YAML configuration (default: built-in defaults)")
    p.add_argument("--simulate", action="store_true", help="use the simulated bench")
    p.add_argument(
        "--amplitude",
        type=float,
        default=SMOKE_AMPLITUDE_V,
        help=f"pulse level in V, programmed (default {SMOKE_AMPLITUDE_V}); "
        "use --keep-levels to use the levels from --config",
    )
    p.add_argument("--keep-levels", action="store_true", help="do not override the levels")
    p.add_argument("--connect-only", action="store_true", help="connect, self-check, exit")
    p.add_argument("--step", action="store_true", help="pause before each engine state")
    p.add_argument("--yes", action="store_true", help="do not ask before applying pulses")
    p.add_argument("--out", help="output directory for the run (default: config output_dir)")
    p.add_argument("--timeout-ms", type=int, help="VISA timeout")
    p.add_argument("--log-dir", help="directory of the session log")
    p.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="console shows warnings only (the log file still has everything)",
    )
    return p.parse_args(argv)


def say(text: str = "") -> None:
    print(text, flush=True)


def build_config(args: argparse.Namespace) -> AppConfig:
    cfg = AppConfig.load(args.config) if args.config else AppConfig()
    inst = cfg.instruments
    if args.awg:
        inst.awg_address = args.awg
    if args.scope:
        inst.scope_address = args.scope
    if args.timeout_ms:
        inst.timeout_ms = args.timeout_ms
    inst.simulate = bool(args.simulate)
    if args.out:
        cfg.output_dir = args.out
    if not args.keep_levels:
        a = abs(args.amplitude)
        cfg.waveform.high_level_v, cfg.waveform.low_level_v = a, -a
        cfg.waveform.primer_level_v = None
    cfg.metadata.notes = (cfg.metadata.notes + " [smoke test]").strip()
    return cfg


def list_instruments(timeout_ms: int, simulate: bool) -> int:
    found = discover_instruments(timeout_ms=timeout_ms, include_simulated=simulate)
    if not found.instruments:
        say("No VISA instruments found. Check cables/LAN, the VISA library (NI-VISA or")
        say("pyvisa-py) and that the instruments are switched on.")
        return 2
    for item in found.instruments:
        say(item.describe())
    return 0


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip().lower()
    except EOFError:
        return "a"


def main(argv: list[str] | None = None) -> int:
    utf8_console()
    args = parse_args(sys.argv[1:] if argv is None else argv)
    log_file = setup_logging(
        args.log_dir, level=logging.WARNING if args.quiet else logging.DEBUG, scpi=True
    )
    say(f"Session log: {log_file}")
    cfg = build_config(args)

    if args.list:
        return list_instruments(args.timeout_ms or 1500, args.simulate)

    # 1. offline validation: nothing has touched the hardware yet
    report = validate(cfg)
    say("\n== 1. Configuration check (no hardware contact) ==")
    for issue in report.issues:
        say(f"  {issue}")
    if not report.ok:
        say("Configuration invalid: fix it (or use --amplitude) and retry.")
        return 3

    # 2. connect + identify + error queues
    say("\n== 2. Connect ==")
    session = InstrumentSession()
    try:
        rep = session.connect(cfg)
    except InstrumentError as exc:
        say(f"FAILED: {exc}")
        say("Hints: check the address (easyPUND-smoke --list), the GPIB/LAN cable, that no")
        say("other program holds the instrument, and try a longer --timeout-ms.")
        return 2
    say(f"  AWG  : {rep.awg}")
    say(f"  Scope: {rep.scope}")
    for w in rep.warnings:
        say(f"  WARNING: {w}")
    assert session.awg is not None and session.scope is not None
    say(f"  AWG options  : {session.awg.options or '-'}")
    say(f"  Scope options: {session.scope.options or '-'}")

    try:
        say("\n== 3. Self-check (identification + error queue) ==")
        healthy = True
        for ctrl in (session.awg, session.scope):
            problems = ctrl.self_check()
            say(f"  {ctrl.name}: {'OK' if not problems else '; '.join(problems)}")
            healthy &= not problems
        if not healthy:
            say("  (errors listed above were already in the queue: often harmless leftovers")
            say("   from earlier sessions; they are now cleared)")
        if args.connect_only:
            return 0 if healthy else 1
        return run_once(cfg, session, args, report)
    finally:
        session.disconnect()
        say("\nInstruments released (AWG outputs off, scope stopped).")


def run_once(cfg: AppConfig, session: InstrumentSession, args, report) -> int:
    say("\n== 4. Measurement ==")
    say(summary_text(cfg, report))
    if not args.yes and ask("\nApply these pulses to the sample? [y/N] ") not in ("y", "yes"):
        say("Not confirmed: nothing was applied.")
        return 1
    cfg.safety.session_confirmed = True

    abort = threading.Event()

    def before_state(state: State) -> None:
        if not args.step:
            return
        answer = ask(f"\n-- next: {state.value}. [Enter] continue, [a] abort: ")
        if answer.startswith("a"):
            abort.set()

    callbacks = EngineCallbacks(
        on_state=lambda s: say(f"-> {s.value}"),
        on_event=lambda kind, msg: kind != "state" and say(f"   [{kind}] {msg}"),
        before_state=before_state,
    )
    assert session.awg is not None and session.scope is not None
    try:
        result = PundRun(cfg, session.awg, session.scope, callbacks, abort).run()
    except KeyboardInterrupt:  # pragma: no cover - interactive
        abort.set()
        say("Interrupted: outputs switched off.")
        return 1

    say(f"\n== 5. Result: {result.status.upper()} ==")
    if result.error:
        say(f"  error: {result.error}")
    if result.h5_path:
        say(f"  saved: {result.h5_path}")
        print_file_summary(Path(result.h5_path))
    elif result.run_dir:
        say(f"  partial data in: {result.run_dir}")
    return 0 if result.status == "completed" else 1


def print_file_summary(path: Path) -> None:
    from easypund.analysis.summary import format_summaries, pulse_summaries
    from easypund.storage.hdf5 import read_run, validate_run

    problems = validate_run(path)
    say(f"  file check: {'OK' if not problems else '; '.join(problems)}")
    rd = read_run(path)
    for ch, data in sorted(rd.raw.items()):
        v = data["v"]
        say(
            f"  CH{ch} ({data['role']}): {len(v)} points, "
            f"min {float(v.min()):.4g} V, max {float(v.max()):.4g} V at the scope input"
        )
    say("")
    for line in format_summaries(pulse_summaries(rd)).splitlines():
        say("  " + line)
    say("  Expect: P and N show a large ΔQ of opposite sign, U and D close to zero.")


if __name__ == "__main__":
    raise SystemExit(main())
