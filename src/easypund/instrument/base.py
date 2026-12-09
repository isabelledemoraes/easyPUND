"""Common controller layer between easyPUND and the PyMeasure drivers.

Controllers translate an :class:`~easypund.config.AppConfig` into driver calls and add
what a measurement needs on top of a driver: identification, retry-once on timeouts
(FR-16), readable errors naming instrument + command + cause, error-queue checks
(FR-17), abort-aware waits and a ``shutdown_safe()`` that never raises.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

log = logging.getLogger(__name__)
scpi_log = logging.getLogger("easypund.scpi")

T = TypeVar("T")

try:  # pyvisa is a hard dependency, but keep the module importable without a backend
    from pyvisa.errors import VisaIOError
except Exception:  # pragma: no cover
    VisaIOError = OSError  # type: ignore[misc,assignment]


class InstrumentError(RuntimeError):
    """An instrument operation failed (after retry). Carries what/where/why."""

    def __init__(self, instrument: str, command: str, cause: BaseException | str):
        self.instrument = instrument
        self.command = command
        self.cause = cause
        super().__init__(f"{instrument}: '{command}' failed: {cause_text(cause)}")


class InstrumentScpiError(InstrumentError):
    """The instrument's error queue reported errors after a command group."""

    def __init__(self, instrument: str, command: str, errors: list[str]):
        self.errors = errors
        super().__init__(instrument, command, "; ".join(errors))


class AbortRequested(Exception):
    """Raised inside wait loops when the user pressed Abort."""


def cause_text(cause: BaseException | str) -> str:
    if isinstance(cause, BaseException):
        text = str(cause) or cause.__class__.__name__
        return f"{cause.__class__.__name__}: {text}"
    return str(cause)


def is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, VisaIOError):
        return getattr(exc, "error_code", None) == -1073807339  # VI_ERROR_TMO
    return "timeout" in str(exc).lower()


@dataclass(frozen=True)
class Identity:
    """Parsed ``*IDN?`` answer: ``vendor,model,serial,firmware``."""

    raw: str
    vendor: str = ""
    model: str = ""
    serial: str = ""
    firmware: str = ""

    @classmethod
    def parse(cls, idn: str) -> Identity:
        parts = [p.strip() for p in idn.strip().split(",")]
        parts += [""] * (4 - len(parts))
        return cls(idn.strip(), parts[0], parts[1], parts[2], ",".join(parts[3:]).strip(","))


EventSink = Callable[[str, str], None]  # (kind, message) -> None


class InstrumentController:
    """Base class: wraps a PyMeasure driver with retry, error and abort handling."""

    kind = "instrument"
    retry_delay_s = 0.2

    def __init__(self, driver: Any, address: str, on_event: EventSink | None = None):
        self.driver = driver
        self.address = address
        self.identity: Identity | None = None
        self.options = ""
        self.on_event = on_event or (lambda kind, msg: None)

    # ------------------------------------------------------------------ naming
    @property
    def name(self) -> str:
        model = self.identity.model if self.identity else self.kind.upper()
        return f"{model} @ {self.address}"

    @property
    def transport(self) -> str:
        a = self.address.upper()
        if a.startswith("GPIB"):
            return "GPIB"
        if a.startswith("TCPIP"):
            return "TCPIP"
        if a.startswith("SIM"):
            return "SIM"
        return a.split("::")[0] if "::" in a else "UNKNOWN"

    # ------------------------------------------------------------------ I/O helpers
    def io(self, description: str, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run one driver call; retry once on a timeout; wrap failures in InstrumentError."""
        try:
            return fn(*args, **kwargs)
        except InstrumentError:
            raise
        except Exception as exc:
            if not is_timeout(exc):
                raise InstrumentError(self.name, description, exc) from exc
            self.on_event("retry", f"{self.name}: timeout on '{description}', retrying once")
            log.warning("%s: timeout on '%s', retrying once", self.name, description)
            time.sleep(self.retry_delay_s)
            self._recover_after_timeout()
            try:
                return fn(*args, **kwargs)
            except Exception as exc2:
                raise InstrumentError(self.name, description, exc2) from exc2

    def _recover_after_timeout(self) -> None:
        """Best effort: clear the device so a half-read answer does not poison the next one."""
        try:
            conn = getattr(self.driver.adapter, "connection", None)
            if conn is not None and hasattr(conn, "clear"):
                conn.clear()
        except Exception:  # pragma: no cover - best effort
            log.debug("device clear after timeout failed", exc_info=True)

    def write(self, command: str) -> None:
        self.io(command, self.driver.write, command)

    def ask(self, command: str) -> str:
        return self.io(command, self.driver.ask, command).strip()

    def wait(
        self,
        description: str,
        done: Callable[[], bool],
        timeout_s: float,
        abort: Callable[[], bool] | None = None,
        poll_s: float = 0.05,
    ) -> None:
        """Poll ``done()`` until true; raise AbortRequested / InstrumentError(timeout)."""
        t_end = time.monotonic() + timeout_s
        while True:
            if abort and abort():
                raise AbortRequested(description)
            if done():
                return
            if time.monotonic() >= t_end:
                raise InstrumentError(self.name, description, f"not finished after {timeout_s:g} s")
            time.sleep(poll_s)

    # ------------------------------------------------------------------ common SCPI
    def identify(self) -> Identity:
        self.identity = Identity.parse(self.ask("*IDN?"))
        log.info("%s identified as %s", self.address, self.identity.raw)
        return self.identity

    def connect(self) -> Identity:
        """Identify the instrument and read its options (FR-3)."""
        ident = self.identify()
        try:
            self.options = self.ask("*OPT?")
        except InstrumentError as exc:
            log.info("%s: *OPT? not answered (%s)", self.name, exc)
            self.options = ""
        return ident

    def read_error_queue(self) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def check_errors(self, after: str) -> None:
        """Read the error queue; log + report every entry and raise if any (FR-17)."""
        errors = self.read_error_queue()
        for e in errors:
            log.error("%s: SCPI error after '%s': %s", self.name, after, e)
            self.on_event("scpi_error", f"{self.name}: {e} (after {after})")
        if errors:
            raise InstrumentScpiError(self.name, after, errors)

    def self_check(self) -> list[str]:
        """Quick health check: identification + empty error queue. Returns problems."""
        problems: list[str] = []
        try:
            self.identify()
            problems += self.read_error_queue()
        except InstrumentError as exc:
            problems.append(str(exc))
        return problems

    def shutdown_safe(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def close(self) -> None:
        try:
            self.driver.adapter.close()
        except Exception:  # pragma: no cover - best effort
            log.debug("close failed", exc_info=True)
