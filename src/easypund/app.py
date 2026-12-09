"""GUI entry point (``uv run easyPUND``)."""

from __future__ import annotations

import argparse
import logging
import sys


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="easyPUND", description="PUND measurements (GUI)")
    p.add_argument(
        "--simulate", action="store_true", help="start with the simulated bench selected"
    )
    p.add_argument("--config", help="YAML configuration to load instead of the last-used one")
    p.add_argument("--log-dir", help="directory for the rotating session log")
    p.add_argument(
        "--debug", action="store_true", help="show DEBUG messages (incl. SCPI) on the console"
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Start the easyPUND Qt application."""
    args = parse_args(sys.argv[1:] if argv is None else argv)

    from PySide6 import QtWidgets

    from easypund.config import AppConfig
    from easypund.gui.main_window import MainWindow
    from easypund.logging_setup import setup_logging

    log_file = setup_logging(args.log_dir, level=logging.DEBUG if args.debug else logging.INFO)
    logging.getLogger(__name__).info("easyPUND starting, log file %s", log_file)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
    app.setApplicationName("easyPUND")
    cfg = AppConfig.load(args.config) if args.config else None
    window = MainWindow(cfg)
    if args.simulate:
        window.instruments.simulate.setChecked(True)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
