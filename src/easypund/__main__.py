"""Allow ``python -m easypund`` (also the PyInstaller entry point)."""

from easypund.app import main

if __name__ == "__main__":
    raise SystemExit(main())
