"""Run storage: HDF5 (schema 1.0.0, SPECS.md §8) + CSV + JSON mirror (FR-13..15).

Crash safety: the HDF5 file is written as ``run.h5.part`` and opened/closed once per
stage (begin -> applied settings -> raw channel by channel -> derived -> finish), so a
crash between stages leaves a readable partial file. :meth:`RunWriter.finish` writes the
``/run`` status, renames the file to ``run.h5`` and writes ``run.json`` / ``run.csv``.
"""

from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import h5py
import numpy as np

from easypund import __version__
from easypund.analysis.derived import Derived, RawChannel
from easypund.config import AppConfig
from easypund.waveform import Waveform

log = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0.0"
H5_NAME = "run.h5"
CSV_NAME = "run.csv"
JSON_NAME = "run.json"
STATUSES = ("completed", "aborted", "error")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def sanitize(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip()).strip("-") or "sample"


def make_run_dir(base: str | Path, sample_id: str, when: dt.datetime | None = None) -> Path:
    """``<base>/YYYYMMDD-HHMMSS_<sample-id>/`` (suffixed if it already exists)."""
    when = when or dt.datetime.now()
    name = f"{when:%Y%m%d-%H%M%S}_{sanitize(sample_id)}"
    path = Path(base) / name
    k = 1
    while path.exists():
        k += 1
        path = Path(base) / f"{name}_{k}"
    path.mkdir(parents=True)
    return path


@dataclass
class InstrumentInfo:
    idn: str = ""
    firmware: str = ""
    address: str = ""


@dataclass
class RunInfo:
    """Root-level description of a run."""

    awg: InstrumentInfo = field(default_factory=InstrumentInfo)
    scope: InstrumentInfo = field(default_factory=InstrumentInfo)
    transport: str = ""


def _write_scalar(group: h5py.Group, name: str, value: Any, unit: str | None = None) -> None:
    if value is None:
        return
    if name in group:
        del group[name]
    if isinstance(value, str):
        ds = group.create_dataset(name, data=value, dtype=h5py.string_dtype())
    elif isinstance(value, (list, tuple)):
        ds = group.create_dataset(name, data=json.dumps(list(value)), dtype=h5py.string_dtype())
        ds.attrs["encoding"] = "json"
    else:
        ds = group.create_dataset(name, data=value)
    if unit:
        ds.attrs["unit"] = unit


def _write_section(group: h5py.Group, obj: Any, overrides: dict[str, Any] | None = None) -> None:
    units = getattr(obj, "units", {})
    for f in dataclasses.fields(obj):
        if f.name == "channels":
            continue
        value = (overrides or {}).get(f.name, getattr(obj, f.name))
        _write_scalar(group, f.name, value, units.get(f.name))


def _array(group: h5py.Group, name: str, data: np.ndarray, unit: str | None = None, **attrs):
    if name in group:
        del group[name]
    data = np.asarray(data)
    kwargs = {"compression": "gzip", "compression_opts": 4} if data.size > 4096 else {}
    ds = group.create_dataset(name, data=data, **kwargs)
    if unit:
        ds.attrs["unit"] = unit
    for k, v in attrs.items():
        if v is not None:
            ds.attrs[k] = v
    return ds


class RunWriter:
    """Writes one run directory. Use :meth:`begin`, ..., :meth:`finish`."""

    def __init__(self, run_dir: Path):
        self.run_dir = Path(run_dir)
        self.part_path = self.run_dir / (H5_NAME + ".part")
        self.final_path = self.run_dir / H5_NAME
        self.t_start = utc_now()
        self.raw_channels: list[RawChannel] = []
        self.t: np.ndarray | None = None
        self.derived: Derived | None = None
        self.cfg: AppConfig | None = None
        self.info: RunInfo | None = None
        self.applied: dict[str, Any] = {}
        self.finished = False

    def _open(self, mode: str = "a") -> h5py.File:
        return h5py.File(self.part_path, mode)

    # --------------------------------------------------------------- stage 1
    @classmethod
    def begin(cls, base_dir: str | Path, cfg: AppConfig, info: RunInfo, wf: Waveform) -> RunWriter:
        """Create the run directory and write root attributes, ``/config``, ``/waveform``."""
        w = cls(make_run_dir(base_dir, cfg.metadata.sample_id))
        w.cfg, w.info = cfg, info
        with w._open("w") as f:
            a = f.attrs
            a["schema_version"] = SCHEMA_VERSION
            a["app_version"] = __version__
            a["created_utc"] = w.t_start
            a["operator"] = cfg.metadata.operator
            a["sample_id"] = cfg.metadata.sample_id
            a["notes"] = cfg.metadata.notes
            if cfg.metadata.temperature_k is not None:
                a["temperature_k"] = float(cfg.metadata.temperature_k)
            for kind in ("awg", "scope"):
                inst: InstrumentInfo = getattr(info, kind)
                a[f"{kind}_idn"] = inst.idn
                a[f"{kind}_firmware"] = inst.firmware
                a[f"{kind}_address"] = inst.address
            a["transport"] = info.transport
            a["pulse_sequence"] = cfg.waveform.pulse_sequence_tag

            c = f.create_group("config")
            _write_section(c.create_group("waveform"), cfg.waveform)
            _write_section(c.create_group("calibration"), cfg.calibration)
            _write_section(c.create_group("safety"), cfg.safety)
            w._write_scope_config(c.create_group("scope"), cfg, applied=None)

            g = f.create_group("waveform")
            dp = _array(g, "design_points", wf.design_points, None)
            dp.attrs["sample_rate_sps"] = wf.sample_rate_sps
            dp.attrs["duration_s"] = wf.duration_s
            dp.attrs["units_v"] = "V"
            dp.attrs["units_t"] = "s"
            dp.attrs["columns"] = "t_s,v_V"
            _array(g, "samples_v", wf.v, "V", sample_rate_sps=wf.sample_rate_sps)
            _array(g, "dac_codes", wf.dac, None, high_v=wf.high_v, low_v=wf.low_v)
            g.attrs["pulses"] = json.dumps(
                [
                    dict(
                        zip(
                            ("label", "level_v", "t_start_s", "t_end_s", "switching"),
                            p.as_tuple(),
                            strict=True,
                        )
                    )
                    for p in wf.pulses
                ]
            )
            f.create_group("raw").attrs["partial"] = True
        log.info("run started: %s", w.run_dir)
        return w

    def _write_scope_config(self, g: h5py.Group, cfg: AppConfig, applied: dict | None) -> None:
        s = cfg.scope
        applied = applied or {}
        ch_applied = applied.get("channels", {})
        _write_scalar(g, "n_channels", int(s.n_channels))
        for n, chc in sorted(s.channels.items()):
            cg = g.require_group(f"ch{n}")
            ap = ch_applied.get(n, {})
            vals = {
                "role": chc.role,
                "enabled": bool(chc.enabled),
                "probe_attenuation": float(chc.probe_attenuation),
                "vertical_scale_v": ap.get("scale_v_per_div", chc.vertical_scale_v),
                "offset_v": float(chc.offset_v),
                "coupling": chc.coupling,
                "termination_ohm": float(chc.termination_ohm),
            }
            units = {"vertical_scale_v": "V/div", "offset_v": "V", "termination_ohm": "Ohm"}
            for k, v in vals.items():
                _write_scalar(cg, k, v, units.get(k))
            if chc.vertical_scale_v is None and "vertical_scale_v" in cg:
                cg["vertical_scale_v"].attrs["auto"] = True
        _write_scalar(g, "timebase_s", applied.get("horizontal_scale_s", s.timebase_s), "s/div")
        _write_scalar(g, "acq_mode", s.acq_mode)
        _write_scalar(g, "average_n", int(s.average_n))
        _write_scalar(g, "trigger_source", s.trigger_source)
        _write_scalar(g, "trigger_level_v", float(s.trigger_level_v), "V")
        _write_scalar(g, "pre_trigger_s", applied.get("pre_trigger_s", s.pre_trigger_s), "s")
        _write_scalar(g, "post_trigger_s", applied.get("post_trigger_s", s.post_trigger_s), "s")
        for k, unit in (("sample_rate_sps", "Sa/s"), ("record_length", None)):
            if k in applied:
                _write_scalar(g, k, applied[k], unit)

    # --------------------------------------------------------------- stage 2
    def write_applied(
        self, awg: dict[str, Any] | None, scope: dict[str, Any] | None, scope_settings: str = ""
    ) -> None:
        """Record what the instruments actually applied (read back after configuration)."""
        assert self.cfg is not None
        self.applied = {"awg": awg or {}, "scope": scope or {}}
        with self._open() as f:
            if scope:
                self._write_scope_config(f["config/scope"], self.cfg, scope)
            if awg:
                g = f["config"].require_group("awg_applied")
                units = {
                    "frequency_hz": "Hz",
                    "effective_sample_rate_sps": "Sa/s",
                    "amplitude_v": "V",
                    "offset_v": "V",
                    "high_v": "V",
                    "low_v": "V",
                    "load_ohm": "Ohm",
                }
                for k, v in awg.items():
                    _write_scalar(g, k, v, units.get(k))
            if scope_settings:
                _write_scalar(f["config/scope"], "instrument_settings", scope_settings)

    # --------------------------------------------------------------- stage 3
    def write_raw_channel(self, t: np.ndarray, ch: RawChannel) -> None:
        """Append one digitized channel (called per channel, so earlier ones survive)."""
        with self._open() as f:
            raw = f["raw"]
            if "t" not in raw:
                dx = float(t[1] - t[0]) if t.size > 1 else float("nan")
                _array(raw, "t", t, "s", origin="pre_trigger", x_increment_s=dx)
                self.t = np.asarray(t)
            elif raw["t"].shape != t.shape:
                log.warning(
                    "CH%d has %d points, time axis has %d", ch.number, t.size, raw["t"].shape[0]
                )
            g = raw.require_group(f"ch{ch.number}")
            _array(g, "v", ch.v, "V", role=ch.role, **ch.attrs)
            if ch.codes is not None:
                _array(g, "codes", ch.codes, None, note="raw ADC codes as transferred")
        self.raw_channels.append(ch)

    def write_physical(self, derived: Derived) -> None:
        with self._open() as f:
            for n, (values, quantity, unit) in derived.physical.items():
                g = f["raw"].require_group(f"ch{n}")
                _array(g, "physical", values, unit, quantity=quantity)

    # --------------------------------------------------------------- stage 4
    def write_derived(self, derived: Derived) -> None:
        self.derived = derived
        self.write_physical(derived)
        with self._open() as f:
            g = f.require_group("derived")
            g.attrs["r_sense_effective_ohm"] = derived.r_sense_effective_ohm
            if derived.notes:
                g.attrs["notes"] = "; ".join(derived.notes)
            for name, unit in (
                ("v_sample", "V"),
                ("i_used", "A"),
                ("i_sense_resistor", "A"),
                ("i_sense_amp", "A"),
            ):
                val = getattr(derived, name)
                if val is not None:
                    _array(g, name, val, unit)
            if derived.charge is not None:
                _array(
                    g,
                    "charge",
                    derived.charge,
                    "C",
                    integration_method="cumulative_trapezoid",
                    current_source=derived.current_source,
                    sign_convention=derived.sign_convention,
                )

    # --------------------------------------------------------------- stage 5
    def finish(
        self,
        status: str,
        error_message: str = "",
        abort_state: str = "",
        events: list[dict[str, Any]] | None = None,
    ) -> Path:
        """Write ``/run``, rename ``.part`` -> ``run.h5``, write JSON and CSV mirrors."""
        if status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        t_end = utc_now()
        with self._open() as f:
            f["raw"].attrs["partial"] = status != "completed"
            r = f.require_group("run")
            r.attrs["status"] = status
            r.attrs["t_start_utc"] = self.t_start
            r.attrs["t_end_utc"] = t_end
            if error_message:
                r.attrs["error_message"] = error_message
            if abort_state:
                r.attrs["abort_state"] = abort_state
            _write_scalar(r, "events", json.dumps(events or [], default=str))
            f.flush()
        os.replace(self.part_path, self.final_path)
        self.finished = True
        self._write_json(status, error_message, abort_state, t_end, events or [])
        if self.t is not None and self.raw_channels:
            self._write_csv(status, t_end)
        log.info("run finished (%s): %s", status, self.final_path)
        return self.final_path

    def _root_meta(self) -> dict[str, Any]:
        with h5py.File(self.final_path if self.finished else self.part_path, "r") as f:
            return {k: _plain(v) for k, v in f.attrs.items()}

    def _write_json(self, status, error_message, abort_state, t_end, events) -> None:
        assert self.cfg is not None
        doc = {
            "root": self._root_meta(),
            "run": {
                "status": status,
                "error_message": error_message,
                "abort_state": abort_state,
                "t_start_utc": self.t_start,
                "t_end_utc": t_end,
                "events": events,
            },
            "config": self.cfg.to_dict(),
            "applied": self.applied,
            "files": [H5_NAME, CSV_NAME, JSON_NAME],
        }
        _atomic_text(self.run_dir / JSON_NAME, json.dumps(doc, indent=2, default=_plain))

    def _write_csv(self, status: str, t_end: str) -> None:
        assert self.t is not None
        meta = self._root_meta()
        meta.update({"run_status": status, "t_start_utc": self.t_start, "t_end_utc": t_end})
        cols = ["time_s"] + [f"ch{c.number}_V" for c in self.raw_channels]
        data = [self.t] + [c.v for c in self.raw_channels]
        if self.derived is not None and self.derived.i_used is not None:
            cols += ["i_used_A", "charge_C"]
            data += [self.derived.i_used, self.derived.charge]
        n = min(len(d) for d in data)
        tmp = self.run_dir / (CSV_NAME + ".part")
        with open(tmp, "w", newline="", encoding="utf-8") as fh:
            for k, v in meta.items():
                fh.write(f"# {k}: {v}\n")
            for c in self.raw_channels:
                fh.write(f"# ch{c.number}_role: {c.role}\n")
            writer = csv.writer(fh)
            writer.writerow(cols)
            block = np.column_stack([np.asarray(d[:n], float) for d in data])
            np.savetxt(fh, block, delimiter=",", fmt="%.9g")
        os.replace(tmp, self.run_dir / CSV_NAME)


def _atomic_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _plain(v: Any) -> Any:
    if isinstance(v, bytes):
        return v.decode(errors="replace")
    if isinstance(v, np.generic):
        return v.item()
    if isinstance(v, np.ndarray):
        return v.tolist()
    return v


# ============================================================================ reading
@dataclass
class RunData:
    path: Path
    attrs: dict[str, Any]
    run: dict[str, Any]
    t: np.ndarray | None
    raw: dict[int, dict[str, Any]]  # ch -> {"v", "physical", "role", "attrs"}
    derived: dict[str, np.ndarray]
    pulses: list[dict[str, Any]]
    design_points: np.ndarray | None
    trigger_to_pulse_delay_s: float = 0.0  # /raw/t of the waveform start


def read_run(path: str | Path) -> RunData:
    """Load a run (``run.h5``, a ``.part`` file, or the run directory)."""
    path = _resolve(path)
    with h5py.File(path, "r") as f:
        attrs = {k: _plain(v) for k, v in f.attrs.items()}
        run = (
            {k: _plain(v) for k, v in f["run"].attrs.items()}
            if "run" in f
            else {"status": "incomplete"}
        )
        if "run/events" in f:
            run["events"] = json.loads(_plain(f["run/events"][()]))
        raw: dict[int, dict[str, Any]] = {}
        t = None
        if "raw" in f:
            if "t" in f["raw"]:
                t = f["raw/t"][()]
            for name, g in f["raw"].items():
                if not name.startswith("ch") or not isinstance(g, h5py.Group) or "v" not in g:
                    continue
                n = int(name[2:])
                raw[n] = {
                    "v": g["v"][()],
                    "role": _plain(g["v"].attrs.get("role", "")),
                    "attrs": {k: _plain(v) for k, v in g["v"].attrs.items()},
                }
                if "physical" in g:
                    raw[n]["physical"] = g["physical"][()]
                    raw[n]["unit"] = _plain(g["physical"].attrs.get("unit", ""))
        derived = {k: v[()] for k, v in f["derived"].items()} if "derived" in f else {}
        pulses = (
            json.loads(_plain(f["waveform"].attrs.get("pulses", "[]"))) if "waveform" in f else []
        )
        dp = f["waveform/design_points"][()] if "waveform/design_points" in f else None
        key = "config/calibration/trigger_to_pulse_delay_s"
        delay = float(f[key][()]) if key in f else 0.0
    return RunData(path, attrs, run, t, raw, derived, pulses, dp, delay)


def _resolve(path: str | Path) -> Path:
    path = Path(path)
    if path.is_dir():
        for name in (H5_NAME, H5_NAME + ".part"):
            if (path / name).exists():
                return path / name
        raise FileNotFoundError(f"no {H5_NAME} in {path}")
    return path


def list_runs(base: str | Path) -> list[Path]:
    """Run directories under ``base`` (newest first), including unfinished ones."""
    base = Path(base)
    if not base.exists():
        return []
    dirs = [
        p
        for p in base.iterdir()
        if p.is_dir() and ((p / H5_NAME).exists() or (p / (H5_NAME + ".part")).exists())
    ]
    return sorted(dirs, key=lambda p: p.name, reverse=True)


REQUIRED_ROOT = (
    "schema_version",
    "app_version",
    "created_utc",
    "operator",
    "sample_id",
    "notes",
    "awg_idn",
    "awg_firmware",
    "awg_address",
    "scope_idn",
    "scope_firmware",
    "scope_address",
    "transport",
    "pulse_sequence",
)
REQUIRED_CONFIG = {
    "waveform": (
        "high_level_v",
        "low_level_v",
        "pulse_width_s",
        "rise_time_s",
        "fall_time_s",
        "inter_pulse_delay_s",
        "n_pulse_pairs",
        "primer_pulses",
        "tail_time_s",
        "sample_rate_sps",
    ),
    "scope": (
        "n_channels",
        "acq_mode",
        "average_n",
        "trigger_source",
        "trigger_level_v",
        "pre_trigger_s",
    ),
    "calibration": (
        "r_sense_ohm",
        "awg_output_load_ohm",
        "sense_amp_gain_v_per_a",
        "current_source",
        "electrode_area_m2",
        "film_thickness_m",
        "sign_convention",
    ),
    "safety": (
        "max_abs_voltage_v",
        "max_pulse_width_s",
        "max_duty_cycle",
        "max_resistor_power_w",
        "session_confirmed",
    ),
}
RAW_V_ATTRS = (
    "role",
    "unit",
    "probe_attenuation",
    "coupling",
    "y_origin",
    "y_offset",
    "y_scale",
    "x_increment",
    "record_length",
    "scope_encoding",
    "acq_mode",
    "average_n",
)
UNITLESS = {
    "n_pulse_pairs",
    "primer_pulses",
    "n_channels",
    "average_n",
    "acq_mode",
    "trigger_source",
    "current_source",
    "sign_convention",
    "session_confirmed",
    "role",
    "enabled",
    "coupling",
    "max_duty_cycle",
    "record_length",
    "instrument_settings",
    "relative_permittivity",
    "pulse_sequence",
    "channel",
    "n_points",
    "awg_extra_commands",
}


def validate_run(path: str | Path) -> list[str]:
    """Check a run file against schema 1.0.0. Returns a list of problems (empty = valid).

    Tolerates a missing ``/derived`` and missing optional channels, as the spec requires.
    """
    problems: list[str] = []
    try:
        path = _resolve(path)
        f = h5py.File(path, "r")
    except Exception as exc:
        return [f"cannot open: {exc}"]
    with f:
        for k in REQUIRED_ROOT:
            if k not in f.attrs:
                problems.append(f"missing root attribute '{k}'")
        if _plain(f.attrs.get("schema_version", "")).split(".")[0] != SCHEMA_VERSION.split(".")[0]:
            problems.append(f"unsupported schema_version {_plain(f.attrs.get('schema_version'))!r}")
        for sec, keys in REQUIRED_CONFIG.items():
            if f"config/{sec}" not in f:
                problems.append(f"missing group /config/{sec}")
                continue
            for k in keys:
                if k not in f[f"config/{sec}"]:
                    problems.append(f"missing /config/{sec}/{k}")
        for sec in ("waveform", "calibration", "safety"):
            if f"config/{sec}" in f:
                for k, ds in f[f"config/{sec}"].items():
                    if (
                        isinstance(ds, h5py.Dataset)
                        and k not in UNITLESS
                        and ds.dtype.kind == "f"
                        and "unit" not in ds.attrs
                    ):
                        problems.append(f"/config/{sec}/{k} has no unit attribute")
        if "waveform/design_points" not in f:
            problems.append("missing /waveform/design_points")
        if "raw" not in f:
            problems.append("missing /raw (must exist even for aborted runs)")
        else:
            raw = f["raw"]
            chans = [k for k in raw if k.startswith("ch")]
            if chans and "t" not in raw:
                problems.append("missing /raw/t")
            if "t" in raw and raw["t"].attrs.get("unit") != "s":
                problems.append("/raw/t unit must be 's'")
            for c in chans:
                g = raw[c]
                if "v" not in g:
                    problems.append(f"missing /raw/{c}/v")
                    continue
                for a in RAW_V_ATTRS:
                    if a not in g["v"].attrs:
                        problems.append(f"/raw/{c}/v missing attribute '{a}'")
                if "t" in raw and g["v"].shape != raw["t"].shape:
                    problems.append(f"/raw/{c}/v length differs from /raw/t")
                if "physical" in g:
                    for a in ("quantity", "unit"):
                        if a not in g["physical"].attrs:
                            problems.append(f"/raw/{c}/physical missing attribute '{a}'")
        if "derived" in f:
            for k, ds in f["derived"].items():
                if "unit" not in ds.attrs:
                    problems.append(f"/derived/{k} has no unit attribute")
            if "charge" in f["derived"]:
                for a in ("integration_method", "current_source", "sign_convention"):
                    if a not in f["derived/charge"].attrs:
                        problems.append(f"/derived/charge missing attribute '{a}'")
        if "run" not in f:
            problems.append("missing /run (run did not finish)")
        else:
            st = _plain(f["run"].attrs.get("status", ""))
            if st not in STATUSES:
                problems.append(f"/run status {st!r} invalid")
            for a in ("t_start_utc", "t_end_utc"):
                if a not in f["run"].attrs:
                    problems.append(f"/run missing attribute '{a}'")
            if "events" not in f["run"]:
                problems.append("missing /run/events")
    return problems


def recover_partial(run_dir: str | Path, message: str = "writer did not finish (crash?)") -> Path:
    """Close out a leftover ``run.h5.part`` as an 'error' run so it can be validated/read."""
    run_dir = Path(run_dir)
    part = run_dir / (H5_NAME + ".part")
    with h5py.File(part, "a") as f:
        r = f.require_group("run")
        r.attrs["status"] = "error"
        r.attrs["error_message"] = message
        r.attrs.setdefault("t_start_utc", _plain(f.attrs.get("created_utc", "")))
        r.attrs["t_end_utc"] = utc_now()
        if "events" not in r:
            _write_scalar(r, "events", "[]")
    final = run_dir / H5_NAME
    os.replace(part, final)
    return final
