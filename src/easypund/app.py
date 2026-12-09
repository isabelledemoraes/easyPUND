"""GUI entry point (``uv run easyPUND``)."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    """Start the easyPUND Qt application."""
    from PySide6 import QtWidgets

    from easypund import __version__

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        sys.argv if argv is None else argv
    )
    window = QtWidgets.QMainWindow()
    window.setWindowTitle(f"easyPUND {__version__}")
    window.resize(1200, 800)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
