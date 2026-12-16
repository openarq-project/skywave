"""A connect-fail retry must keep the failed attempt's evidence.

The second attempt reuses the first's file paths, so the row log, the simulator log and
the statistics files of a failed first attempt used to be destroyed. They are now
renamed to `<path>.att<N>` (suffix at the very end so `*.log`, `*.sim.log`, `*.csv`
globs do not match). The progress CSV is written once after the attempt loop from the
last attempt's ticks, so it is never a first-attempt file.

Run:  cd skywave && python3 -m pytest tests/test_retry_keeps_logs.py -q
"""
import csv
import json
import os

from skywave import sweep_runner
from skywave.results_schema import COLUMNS

OK = ("RESULT: 512/512 B in 4.0s intact=True goodput=128.0 B/s "
      "| peak_bitrate=0bps | SN_med=-99.0 | connect=0.1s | wall=4.0s\n")
NOCONN = "NOCONN no CONNECT\n"
BASE = "spec_loopback_s0_off_p512_r0"


def _drive(tmp_path, monkeypatch, outcomes, sim_log=None):
    """Run one cell whose Nth launch prints outcomes[N] (a single line)."""
    for k in ("TXGAIN", "EQUAL_GAIN", "SIM_TX_CHAIN", "SIM_LOG", "NP_STATS_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    if sim_log:
        monkeypatch.setenv("SIM_LOG", sim_log)
    launches = []

    class _Fake:
        def __init__(self, argv, cwd=None, env=None, **kw):
            n = len(launches)
            launches.append(n)
            with open(env["SIM_LOG"], "w") as f:
                f.write(f"sim attempt={n}\n")
            for sfx in (".11", ".22"):
                with open(env["NP_STATS"] + sfx, "w") as f:
                    json.dump({"n": 1000, "duty": 1.0, "act_rms": 5000.0 + n,
                               "robust_peak": 20000}, f)
            self.stdout = iter([outcomes[n]])
            self.returncode = None

        def wait(self):
            self.returncode = 0

    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", _Fake)
    monkeypatch.setattr(sweep_runner.time, "sleep", lambda s: None)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        return sweep_runner.run_cell(
            "loopback", {"sigma": 0, "payload": 512, "timeout": 60}, 0, w, f, "spec")


def _att(tmp_path):
    return sorted(p for p in os.listdir(tmp_path) if ".att" in p)


def test_first_attempt_files_are_kept_on_retry(tmp_path, monkeypatch):
    row = _drive(tmp_path, monkeypatch, [NOCONN, OK])
    assert row["status"] == "ok+retry"
    first = (tmp_path / f"{BASE}.log.att0").read_text()
    assert "NOCONN" in first and "attempt=0" in first
    second = (tmp_path / f"{BASE}.log").read_text()
    assert "attempt=1" in second and "NOCONN" not in second
    assert (tmp_path / f"{BASE}.sim.log.att0").read_text() == "sim attempt=0\n"
    assert (tmp_path / f"{BASE}.sim.log").read_text() == "sim attempt=1\n"
    for sfx in (".11", ".22"):
        kept = json.loads((tmp_path / f"{BASE}.npstats{sfx}.att0").read_text())
        assert kept["act_rms"] == 5000.0
        assert (tmp_path / f"{BASE}.npstats{sfx}").exists()
    assert not any(p.endswith(".progress.csv.att0") for p in os.listdir(tmp_path))


def test_no_retry_leaves_no_att_files(tmp_path, monkeypatch):
    row = _drive(tmp_path, monkeypatch, [OK])
    assert row["status"] == "ok"
    assert _att(tmp_path) == []


def test_retry_line_is_greppable_and_names_the_kept_file(tmp_path, monkeypatch, capsys):
    _drive(tmp_path, monkeypatch, [NOCONN, OK])
    lines = [ln for ln in capsys.readouterr().out.splitlines()
             if ln.startswith("    (connect-fail; retry 1/1")]
    assert len(lines) == 1
    assert f"{BASE}.log.att0" in lines[0]


def test_both_attempts_failing_keeps_att0_and_second_at_normal_paths(tmp_path, monkeypatch):
    row = _drive(tmp_path, monkeypatch, [NOCONN, NOCONN])
    assert row["status"] == "fail_connect"
    assert "attempt=0" in (tmp_path / f"{BASE}.log.att0").read_text()
    assert "attempt=1" in (tmp_path / f"{BASE}.log").read_text()
    assert (tmp_path / f"{BASE}.sim.log.att0").exists()
    assert not (tmp_path / f"{BASE}.log.att1").exists()


def test_operator_sim_log_path_is_the_one_kept(tmp_path, monkeypatch):
    other = tmp_path / "elsewhere"
    other.mkdir()
    _drive(tmp_path, monkeypatch, [NOCONN, OK], sim_log=str(other / "my.sim"))
    assert (other / "my.sim.att0").read_text() == "sim attempt=0\n"
    assert (other / "my.sim").read_text() == "sim attempt=1\n"
    assert not (tmp_path / f"{BASE}.sim.log.att0").exists()


def test_a_rename_failure_does_not_abort_the_cell(tmp_path, monkeypatch, capsys):
    real = os.rename

    def boom(a, b):
        if str(a).endswith(".sim.log"):
            raise OSError("nope")
        return real(a, b)

    monkeypatch.setattr(sweep_runner.os, "rename", boom)
    row = _drive(tmp_path, monkeypatch, [NOCONN, OK])
    assert row["status"] == "ok+retry"
    assert (tmp_path / f"{BASE}.log.att0").exists()
    assert ".sim.log" in capsys.readouterr().out


def test_only_regular_files_are_renamed(tmp_path, monkeypatch, capsys):
    """An operator may point SIM_LOG at a device (/dev/null): never rename that."""
    moved = []
    real = os.rename
    monkeypatch.setattr(sweep_runner.os, "rename",
                        lambda a, b: (moved.append(str(a)), real(a, b))[1])
    row = _drive(tmp_path, monkeypatch, [NOCONN, OK], sim_log="/dev/null")
    assert row["status"] == "ok+retry"
    assert "/dev/null" not in moved and (tmp_path / f"{BASE}.log.att0").exists()
    assert "could not keep" not in capsys.readouterr().out
