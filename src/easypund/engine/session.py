"""Instrument session: owns the connected controllers (used from one worker thread)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from easypund.config import AppConfig
from easypund.instrument.awg import AwgController
from easypund.instrument.base import InstrumentError
from easypund.instrument.discovery import check_supported, open_awg, open_scope
from easypund.instrument.scope import ScopeController
from easypund.instrument.simulation import SIM_AWG_ADDRESS, SIM_SCOPE_ADDRESS, SimBench

log = logging.getLogger(__name__)


@dataclass
class ConnectReport:
    awg: str = ""
    scope: str = ""
    warnings: list[str] = field(default_factory=list)


class InstrumentSession:
    """Connect / reconnect / disconnect the AWG and scope (FR-1, FR-3, FR-20)."""

    def __init__(self, bench: SimBench | None = None):
        self.awg: AwgController | None = None
        self.scope: ScopeController | None = None
        self.bench = bench

    @property
    def connected(self) -> bool:
        return self.awg is not None and self.scope is not None

    def connect(self, cfg: AppConfig) -> ConnectReport:
        """(Re)open both instruments from the configured addresses and identify them."""
        self.disconnect()
        inst = cfg.instruments
        awg_addr = SIM_AWG_ADDRESS if inst.simulate else inst.awg_address
        scope_addr = SIM_SCOPE_ADDRESS if inst.simulate else inst.scope_address
        if not awg_addr or not scope_addr:
            raise InstrumentError("session", "connect", "AWG and scope addresses must be set")
        if inst.simulate and self.bench is None:
            from easypund.instrument.discovery import default_bench

            self.bench = default_bench()
        bench = self.bench if inst.simulate else None
        report = ConnectReport()
        try:
            self.awg = open_awg(awg_addr, inst.awg_channel, inst.timeout_ms, bench=bench)
            ident = self.awg.connect()
            report.awg = ident.raw
            if w := check_supported(self.awg, "awg"):
                report.warnings.append(w)
            self.scope = open_scope(scope_addr, inst.timeout_ms, bench=bench)
            ident = self.scope.connect()
            report.scope = ident.raw
            if w := check_supported(self.scope, "scope"):
                report.warnings.append(w)
        except Exception:
            self.disconnect()
            raise
        for w in report.warnings:
            log.warning(w)
        return report

    def disconnect(self) -> None:
        for ctrl in (self.awg, self.scope):
            if ctrl is None:
                continue
            ctrl.shutdown_safe()
            ctrl.close()
        self.awg = None
        self.scope = None

    def shutdown_safe(self) -> None:
        if self.awg:
            self.awg.shutdown_safe()
        if self.scope:
            self.scope.shutdown_safe()
