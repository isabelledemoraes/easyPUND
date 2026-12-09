"""GUI tests (offscreen) against the simulated bench."""

import pytest

pytest.importorskip("pytestqt")

from PySide6 import QtCore

from easypund.config import AppConfig
from easypund.engine.session import InstrumentSession
from easypund.gui.main_window import MainWindow
from easypund.instrument.simulation import SimBench

pytestmark = pytest.mark.gui


@pytest.fixture
def bench():
    return SimBench()


@pytest.fixture
def window(qtbot, tmp_path, bench):
    cfg = AppConfig()
    cfg.output_dir = str(tmp_path / "runs")
    cfg.instruments.simulate = True
    w = MainWindow(
        cfg, InstrumentSession(bench), config_path=tmp_path / "last.yaml", ask_confirmation=False
    )
    w.data_page.dir_edit.setText(cfg.output_dir)
    qtbot.addWidget(w)
    yield w
    if w.host.thread.isRunning():
        w.close()


def record_threads(bench):
    """Record which thread talks to the simulated instruments."""
    seen = set()
    for adapter in (bench.awg, bench.scope):
        if adapter is None:
            continue
        orig = adapter._dispatch

        def wrapped(raw, block, _orig=orig):
            seen.add(QtCore.QThread.currentThread().objectName())
            return _orig(raw, block)

        adapter._dispatch = wrapped
    return seen


# Worker signals are emitted from the I/O thread; tests wait on the GUI-side effect
# (queued slots in the main thread) instead of on the raw signal.
def connect(qtbot, window):
    window.instruments.connect_btn.click()
    qtbot.waitUntil(lambda: window.conn_label.text() == "instruments: connected", timeout=5000)


def run_and_wait(qtbot, window, timeout=20000):
    window.last_result = None
    window.run_page.start_btn.click()
    qtbot.waitUntil(lambda: window.last_result is not None, timeout=timeout)
    return window.last_result


def test_config_page_validates_and_previews(qtbot, window):
    page = window.config_page
    assert page.report is not None and page.report.ok
    assert page.plot.getPlotItem().listDataItems()
    w, _base, _opt = page.forms["waveform"].widgets["high_level_v"]
    w.setText("50")
    w.textEdited.emit("50")
    qtbot.waitUntil(lambda: not page.report.ok, timeout=2000)
    assert any("safety limit" in i.message for i in page.report.errors)
    w.setText("abc")
    w.textEdited.emit("abc")
    qtbot.waitUntil(lambda: bool(page.parse_errors), timeout=2000)
    assert "high_level_v" in page.parse_errors[0]


def test_full_run_through_gui(qtbot, window, bench):
    connect(qtbot, window)
    assert "81150A" in window.instruments.status.text()
    threads = record_threads(bench)
    result = run_and_wait(qtbot, window)
    assert result.status == "completed", result.error
    assert threads == {"instruments"}, threads  # no instrument I/O from the GUI thread
    assert window.run_page.plot_v.getPlotItem().listDataItems()
    assert window.data_page.list.count() == 1
    window.data_page.list.setCurrentRow(0)
    assert window.data_page.plot_q.getPlotItem().listDataItems()
    assert window.data_page.meta.topLevelItem(0).text(1) == "OK"


def test_step_mode_and_abort(qtbot, window, bench, monkeypatch):
    connect(qtbot, window)
    steps = []

    def on_step(state):
        steps.append(state)
        if len(steps) < 3:
            window.worker.continue_step()
        else:
            window.worker.abort()

    monkeypatch.setattr(window, "_on_step", on_step)
    window.worker.step_requested.disconnect()
    window.worker.step_requested.connect(on_step)
    window.run_page.step_mode.setChecked(True)
    assert run_and_wait(qtbot, window).status == "aborted"
    assert steps == ["CONFIG_AWG", "CONFIG_SCOPE", "ARM"]
    assert not bench.awg.ch[1].output


def test_close_during_run_shuts_down_safely(qtbot, window, bench):
    connect(qtbot, window)
    window.session_confirmed = True
    window.worker.step_mode = True  # worker will wait in step mode -> a run "in progress"
    window.worker.step_requested.disconnect()
    started = []
    window.worker.step_requested.connect(started.append)
    window.host.request_run.emit(window.current_config())
    qtbot.waitUntil(lambda: bool(started), timeout=5000)
    assert window.worker.running
    window.close()
    assert not window.host.thread.isRunning()
    assert not bench.awg.ch[1].output and not bench.awg.ch[2].output


def test_scan_shows_simulated_instruments(qtbot, window):
    window.instruments.scan_btn.click()
    qtbot.waitUntil(lambda: window.instruments.table.rowCount() >= 2, timeout=10000)
    models = {
        window.instruments.table.item(r, 2).text()
        for r in range(window.instruments.table.rowCount())
    }
    assert {"81150A", "MSO44"} <= models


def test_last_config_is_saved_on_close(qtbot, window, tmp_path):
    window.config_page.forms["metadata"].widgets["sample_id"][0].setText("HZO-7")
    window.close()
    saved = AppConfig.load(tmp_path / "last.yaml")
    assert saved.metadata.sample_id == "HZO-7"
    assert saved.safety.session_confirmed is False
