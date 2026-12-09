"""Instrument discovery (FR-1/2/3) and opening of controllers.

GPIB and TCPIP (VXI-11 / HiSLIP / sockets) are only different VISA resource strings:
nothing here depends on the transport. ``SIM::*`` addresses open the simulated bench.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from easypund.instrument.base import Identity, InstrumentController
from easypund.instrument.simulation import (
    AWG_IDN,
    SCOPE_IDN,
    SIM_AWG_ADDRESS,
    SIM_SCOPE_ADDRESS,
    SimBench,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DriverEntry:
    kind: str  # "awg" | "scope"
    vendor: str  # regex on the *IDN? vendor field
    model: str  # regex on the *IDN? model field
    driver: str  # human-readable driver name
    tested: bool = False  # verified on hardware


# vendor/model -> driver registry. Several vendor strings for Keysight (rebranding).
REGISTRY: list[DriverEntry] = [
    DriverEntry("awg", r"(?i)agilent|keysight", r"^81150A$", "Keysight81150A"),
    DriverEntry("awg", r"(?i)agilent|keysight", r"^81160A$", "Keysight81150A (81160A)"),
    DriverEntry("scope", r"(?i)tektronix", r"^MSO4[4-8]B?$", "TektronixMSO4"),
    DriverEntry("scope", r"(?i)tektronix", r"^(MSO|DPO)[56][4-8]B?$", "TektronixMSO4 (5/6 series)"),
]


def lookup(identity: Identity) -> DriverEntry | None:
    for entry in REGISTRY:
        if re.search(entry.vendor, identity.vendor) and re.search(entry.model, identity.model):
            return entry
    return None


@dataclass
class DiscoveredInstrument:
    address: str
    identity: Identity | None = None
    entry: DriverEntry | None = None
    error: str = ""

    @property
    def kind(self) -> str | None:
        return self.entry.kind if self.entry else None

    @property
    def supported(self) -> bool:
        return self.entry is not None

    def describe(self) -> str:
        if self.error:
            return f"{self.address}: {self.error}"
        ident = self.identity
        assert ident is not None
        status = f"driver {self.entry.driver}" if self.entry else "UNSUPPORTED model"
        return (
            f"{self.address}: {ident.vendor} {ident.model} s/n {ident.serial} "
            f"fw {ident.firmware} ({status})"
        )


@dataclass
class Discovery:
    instruments: list[DiscoveredInstrument] = field(default_factory=list)

    def of_kind(self, kind: str) -> list[DiscoveredInstrument]:
        return [i for i in self.instruments if i.kind == kind]


def _resource_manager(backend: str | None = None):
    import pyvisa

    if backend:
        return pyvisa.ResourceManager(backend)
    try:
        return pyvisa.ResourceManager()  # NI-VISA / Keysight VISA if installed
    except (OSError, ValueError):
        log.info("No system VISA library found, falling back to pyvisa-py (@py)")
        return pyvisa.ResourceManager("@py")


def query_idn(rm: Any, address: str, timeout_ms: int = 1500) -> str:
    """Open ``address`` with a short timeout and return its ``*IDN?`` answer."""
    res = rm.open_resource(address, open_timeout=timeout_ms)
    try:
        res.timeout = timeout_ms
        res.read_termination = "\n"
        res.write_termination = "\n"
        return str(res.query("*IDN?")).strip()
    finally:
        res.close()


def discover_instruments(
    rm: Any = None,
    timeout_ms: int = 1500,
    include_simulated: bool = False,
    query: str = "?*::INSTR",
    idn_func: Callable[[Any, str, int], str] = query_idn,
) -> Discovery:
    """List VISA resources, identify each with ``*IDN?`` and match the driver registry."""
    found = Discovery()
    addresses: list[str] = []
    if rm is not None or not include_simulated:
        try:
            rm = rm or _resource_manager()
            addresses = list(rm.list_resources(query))
        except Exception as exc:  # no VISA at all: still allow simulation
            log.warning("VISA resource listing failed: %s", exc)
            found.instruments.append(DiscoveredInstrument("VISA", error=f"listing failed: {exc}"))
    for address in addresses:
        item = DiscoveredInstrument(address)
        try:
            item.identity = Identity.parse(idn_func(rm, address, timeout_ms))
            item.entry = lookup(item.identity)
        except Exception as exc:
            item.error = f"no answer to *IDN? ({exc.__class__.__name__}: {exc})"
        log.info("discovery: %s", item.describe())
        found.instruments.append(item)
    if include_simulated:
        for addr, idn in ((SIM_AWG_ADDRESS, AWG_IDN), (SIM_SCOPE_ADDRESS, SCOPE_IDN)):
            ident = Identity.parse(idn)
            found.instruments.append(DiscoveredInstrument(addr, ident, lookup(ident)))
    return found


# ---------------------------------------------------------------------------- opening
_default_bench: SimBench | None = None


def default_bench() -> SimBench:
    global _default_bench
    if _default_bench is None:
        _default_bench = SimBench()
    return _default_bench


def reset_default_bench(bench: SimBench | None = None) -> SimBench:
    global _default_bench
    _default_bench = bench or SimBench()
    return _default_bench


def make_adapter(address: str, timeout_ms: int, kind: str, bench: SimBench | None = None):
    """PyMeasure adapter for an address (VISA or simulated)."""
    if address.upper().startswith("SIM"):
        from easypund.instrument import simulation

        bench = bench or default_bench()
        if kind == "awg":
            return simulation.SimAWGAdapter(bench)
        return simulation.SimScopeAdapter(bench)  # type: ignore[attr-defined]
    from pymeasure.adapters import VISAAdapter

    return VISAAdapter(
        address,
        timeout=timeout_ms,
        read_termination="\n",
        write_termination="\n",
        chunk_size=1024 * 1024,
    )


def open_awg(address: str, channel: int = 1, timeout_ms: int = 5000, bench=None, on_event=None):
    from easypund.instrument.awg import AwgController
    from easypund.instrument.drivers import Keysight81150A

    driver = Keysight81150A(make_adapter(address, timeout_ms, "awg", bench))
    return AwgController(driver, address, channel=channel, on_event=on_event)


def open_scope(address: str, timeout_ms: int = 5000, bench=None, on_event=None):
    from easypund.instrument.drivers import TektronixMSO4  # type: ignore[attr-defined]
    from easypund.instrument.scope import ScopeController  # type: ignore[import-not-found]

    driver = TektronixMSO4(make_adapter(address, timeout_ms, "scope", bench))
    return ScopeController(driver, address, on_event=on_event)


def check_supported(ctrl: InstrumentController, kind: str) -> str:
    """Return a warning text if the connected model is not in the registry (FR-3)."""
    if ctrl.identity is None:
        return "not identified"
    entry = lookup(ctrl.identity)
    if entry is None or entry.kind != kind:
        return (
            f"{ctrl.identity.vendor} {ctrl.identity.model} is not a supported {kind}; "
            "commands may fail"
        )
    return ""
