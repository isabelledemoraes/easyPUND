"""``easyPUND-scpi``: interactive SCPI console with automatic error-queue reading.

For checking single commands against the real instrument while bringing it up::

    easyPUND-scpi GPIB0::10::INSTR
    81150A> :VOLT1:HIGH 1.2
      (no errors)
    81150A> :VOLT1:HIGH?
      1.20000000000E+00                                        [4.1 ms]
    81150A> :FOO
      ERROR: -113,"Undefined header"

Lines ending in ``?`` (or with ``?`` before the arguments) are queries; anything
else is written. After every line the instrument's error queue is read
(``SYST:ERR?`` on the AWG, ``*ESR?`` + ``ALLEV?`` on the scope) so each error is
shown next to the command that caused it. Console commands start with ``!``:

    !help             this text
    !errors           read the error queue now
    !check on|off     automatic error check after each line (default on)
    !timeout <ms>     VISA timeout
    !wave <ch>        scope only: read CH<ch> as a waveform and print statistics
    !run <file>       execute the lines of a text file (``#`` starts a comment)
    !quit             leave (also Ctrl-D)

Non-interactive: ``easyPUND-scpi ADDR -c "*IDN?" -c ":SYST:ERR?"``.
Everything is also written to the session log.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
import time
from pathlib import Path
from typing import Any

from easypund.cli import utf8_console
from easypund.instrument.base import Identity
from easypund.instrument.discovery import lookup, make_adapter
from easypund.logging_setup import setup_logging

log = logging.getLogger("easypund.scpi")


def is_query(line: str) -> bool:
    head = line.strip().split(None, 1)[0] if line.strip() else ""
    return head.endswith("?")


class Console:
    """Talks to one instrument; prints to ``out`` (a callable taking one line)."""

    def __init__(self, address: str, timeout_ms: int = 5000, out=print, kind: str | None = None):
        self.address = address
        self.out = out
        self.check = True
        self.kind = kind or ""
        if not self.kind and address.upper().startswith("SIM"):
            self.kind = "scope" if "SCOPE" in address.upper() else "awg"
        self.adapter = make_adapter(address, timeout_ms, self.kind or "awg")
        self.identity = Identity.parse(self._ask("*IDN?"))
        entry = lookup(self.identity)
        if entry is not None:
            self.kind = entry.kind
        self.prompt = f"{self.identity.model or 'instr'}> "
        self.driver = self._make_driver()

    # ------------------------------------------------------------------ raw I/O
    def _write(self, cmd: str) -> None:
        log.debug("console write: %s", cmd)
        self.adapter.write(cmd)

    def _ask(self, cmd: str) -> str:
        log.debug("console query: %s", cmd)
        self.adapter.write(cmd)
        reply = self.adapter.read().strip()
        log.debug("console reply: %s", reply)
        return reply

    def _make_driver(self) -> Any:
        if self.kind == "scope":
            from easypund.instrument.drivers import TektronixMSO4

            return TektronixMSO4(self.adapter)
        if self.kind == "awg":
            from easypund.instrument.drivers import Keysight81150A

            return Keysight81150A(self.adapter)
        return None

    def set_timeout(self, ms: int) -> None:
        conn = getattr(self.adapter, "connection", None)
        if conn is not None:
            conn.timeout = ms
        self.out(f"  timeout = {ms} ms")

    # ------------------------------------------------------------------ errors
    def read_errors(self) -> list[str]:
        if self.kind == "scope" and self.driver is not None:
            return self.driver.check_errors()  # *ESR? + ALLEV?
        errors = []
        for _ in range(30):
            e = self._ask(":SYST:ERR?")
            if e.startswith(("0,", "+0,")):
                break
            errors.append(e)
        return errors

    def show_errors(self, quiet_if_none: bool = False) -> list[str]:
        errors = self.read_errors()
        for e in errors:
            self.out(f"  ERROR: {e}")
        if not errors and not quiet_if_none:
            self.out("  (no errors)")
        return errors

    # ------------------------------------------------------------------ commands
    def execute(self, line: str) -> bool:
        """Run one line; returns False to quit."""
        line = line.strip()
        if not line or line.startswith("#"):
            return True
        if line.startswith("!"):
            return self._meta(line[1:])
        t0 = time.perf_counter()
        try:
            if is_query(line):
                reply = self._ask(line)
                dt = (time.perf_counter() - t0) * 1e3
                shown = reply if len(reply) <= 300 else reply[:300] + f"... <{len(reply)} chars>"
                self.out(f"  {shown}    [{dt:.1f} ms]")
            else:
                self._write(line)
            if self.check:
                self.show_errors(quiet_if_none=is_query(line))
        except Exception as exc:
            self.out(f"  FAILED: {exc.__class__.__name__}: {exc}")
            self.out("  (a timeout on a query usually means the command does not exist or")
            self.out("   is not a query; the error queue below should say which)")
            try:
                self.show_errors()
            except Exception as exc2:
                self.out(f"  could not read the error queue: {exc2}")
        return True

    def _meta(self, text: str) -> bool:
        # split once only: file paths may contain spaces and Windows backslashes
        parts = text.strip().split(None, 1)
        if not parts:
            return True
        cmd = parts[0].lower()
        args = [parts[1].strip().strip('"')] if len(parts) > 1 else []
        if cmd in ("q", "quit", "exit"):
            return False
        if cmd == "help":
            self.out(__doc__.split("shown next to the command that caused it.")[1].strip())
        elif cmd == "errors":
            self.show_errors()
        elif cmd == "check" and args:
            self.check = args[0].lower() in ("on", "1", "true")
            self.out(f"  automatic error check {'on' if self.check else 'off'}")
        elif cmd == "timeout" and args:
            self.set_timeout(int(args[0]))
        elif cmd == "wave" and args:
            self._wave(int(args[0]))
        elif cmd == "run" and args:
            for ln in Path(args[0]).read_text(encoding="utf-8").splitlines():
                if ln.strip() and not ln.strip().startswith("#"):
                    self.out(f"{self.prompt}{ln.strip()}")
                if not self.execute(ln):
                    return False
        else:
            self.out(f"  unknown console command '!{text}' (try !help)")
        return True

    def _wave(self, ch: int) -> None:
        if self.kind != "scope" or self.driver is None:
            self.out("  !wave works on the scope only")
            return
        try:
            t0 = time.perf_counter()
            t, v, pre, _codes = self.driver.read_waveform(f"CH{ch}")
            dt = time.perf_counter() - t0
            if len(v) == 0:
                self.out(f"  CH{ch}: no data (0 points). Has the scope acquired anything yet?")
                return
            self.out(
                f"  CH{ch}: {len(v)} points in {dt:.2f} s, dt {pre.x_increment:.4g} s, "
                f"t0 {t[0]:.4g} s, min {v.min():.4g}, max {v.max():.4g}, "
                f"mean {v.mean():.4g} {pre.y_unit}"
            )
        except Exception as exc:
            self.out(f"  FAILED: {exc.__class__.__name__}: {exc}")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.adapter.close()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="easyPUND-scpi",
        description="Interactive SCPI console with automatic error-queue reading.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("address", help="VISA address, or SIM::AWG::INSTR / SIM::SCOPE::INSTR")
    p.add_argument("-c", "--command", action="append", default=[], help="run and exit")
    p.add_argument("--timeout-ms", type=int, default=5000)
    p.add_argument("--log-dir", help="directory of the session log")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    utf8_console()
    args = parse_args(sys.argv[1:] if argv is None else argv)
    log_file = setup_logging(args.log_dir, level=logging.WARNING, scpi=True)
    try:
        con = Console(args.address, args.timeout_ms)
    except Exception as exc:
        print(f"Could not open {args.address}: {exc.__class__.__name__}: {exc}")
        return 2
    print(f"Connected: {con.identity.raw}  ({con.kind or 'unknown model'})")
    print(f"Log: {log_file}")
    try:
        if args.command:
            for line in args.command:
                print(f"{con.prompt}{line}")
                if not con.execute(line):
                    break
            return 0
        print("Type SCPI commands; !help for console commands, !quit to leave.")
        with contextlib.suppress(ImportError):  # line editing + history where available
            import readline  # noqa: F401
        while True:
            try:
                line = input(con.prompt)
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not con.execute(line):
                break
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
