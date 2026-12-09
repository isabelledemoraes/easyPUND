"""Entry point of the console tools executable: ``easyPUND-tools smoke|scpi ...``."""

import sys

USAGE = """usage: easyPUND-tools <tool> [options]

tools:
  smoke   bring-up test: connect, self-check, one low-amplitude PUND run
  scpi    interactive SCPI console with automatic error-queue reading

Run 'easyPUND-tools <tool> --help' for the options of a tool."""


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(USAGE)
        return 0 if len(sys.argv) >= 2 else 1
    tool, args = sys.argv[1], sys.argv[2:]
    if tool == "smoke":
        from easypund.cli.smoke import main as run
    elif tool == "scpi":
        from easypund.cli.scpi_console import main as run
    else:
        print(f"unknown tool '{tool}'\n\n{USAGE}")
        return 1
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
