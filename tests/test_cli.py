"""Bring-up command-line tools against the simulated bench."""

import pytest

from easypund.cli import scpi_console, smoke
from easypund.instrument.discovery import reset_default_bench


@pytest.fixture(autouse=True)
def fresh_bench():
    reset_default_bench()


def test_smoke_full_run(tmp_path, capsys):
    rc = smoke.main(
        [
            "--simulate",
            "--yes",
            "-q",
            "--amplitude",
            "1.5",
            "--out",
            str(tmp_path / "runs"),
            "--log-dir",
            str(tmp_path / "logs"),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "Result: COMPLETED" in out and "file check: OK" in out
    lines = {ln.split()[0]: ln for ln in out.splitlines() if ln.strip().startswith(("P ", "U "))}
    assert "pC" in lines["P"]
    assert (tmp_path / "logs" / "easypund.log").exists()


def test_smoke_connect_only_and_invalid(tmp_path, capsys):
    args = ["--simulate", "-q", "--log-dir", str(tmp_path / "logs")]
    assert smoke.main([*args, "--connect-only"]) == 0
    assert smoke.main([*args, "--amplitude", "40", "--yes"]) == 3
    assert "Configuration invalid" in capsys.readouterr().out


def test_smoke_not_confirmed_applies_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    rc = smoke.main(["--simulate", "-q", "--log-dir", str(tmp_path), "--out", str(tmp_path)])
    assert rc == 1
    assert "nothing was applied" in capsys.readouterr().out
    assert not list(tmp_path.glob("*/run.h5"))


def test_smoke_step_mode_abort(tmp_path, monkeypatch, capsys):
    answers = iter(["y", "", "a"])  # confirm, continue VALIDATE, abort before CONFIG_AWG
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    rc = smoke.main(
        ["--simulate", "-q", "--step", "--log-dir", str(tmp_path), "--out", str(tmp_path)]
    )
    assert rc == 1
    assert "Result: ABORTED" in capsys.readouterr().out


def test_smoke_connect_failure(tmp_path, capsys):
    rc = smoke.main(["-q", "--log-dir", str(tmp_path)])  # no addresses configured
    assert rc == 2
    assert "FAILED" in capsys.readouterr().out


def test_console_shows_errors_next_to_command(tmp_path):
    lines = []
    con = scpi_console.Console("SIM::AWG::INSTR", out=lines.append)
    assert con.kind == "awg" and con.prompt == "81150A> "
    con.execute(":VOLT1:HIGH 1.2")
    con.execute(":VOLT1:HIGH?")
    assert lines[-1].strip().startswith("1.2")
    con.execute(":NOPE?")
    assert any("ERROR" in ln and "-113" in ln for ln in lines)
    script = tmp_path / "dir with space" / "cmds.txt"
    script.parent.mkdir()
    script.write_text("# comment\n*IDN?\n!check off\n")
    con.execute(f'!run "{script}"')
    assert not con.check
    assert con.execute("!quit") is False


def test_console_scope_wave_and_main(tmp_path, capsys):
    lines = []
    con = scpi_console.Console("SIM::SCOPE::INSTR", out=lines.append)
    con.execute("!wave 1")
    assert "no data" in lines[-1]
    rc = scpi_console.main(["SIM::SCOPE::INSTR", "--log-dir", str(tmp_path), "-c", "*IDN?"])
    assert rc == 0 and "MSO44" in capsys.readouterr().out
    assert scpi_console.is_query("CH1:SCA?") and not scpi_console.is_query("CH1:SCA 1")


def test_utf8_console_on_legacy_codepage(monkeypatch):
    import io
    import sys

    from easypund.cli import utf8_console

    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    utf8_console()
    print("50 Ω, 2 µs")
    sys.stdout.flush()
    assert "Ω".encode() in raw.getvalue()
