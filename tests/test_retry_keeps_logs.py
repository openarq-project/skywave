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
                               "robust_peak": 20000, "tx_chain": "rig"}, f)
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


# --- the retry and the row's keying columns (two branches met in run_cell) ----------
#
# The keying columns (a_bursts, b_bursts, collisions, collision_s) are counted from
# the simulator's log of the attempt the row scores. A retry moves the failed
# attempt's simulator log aside; these pin that the two do not read each other's file.

_HD = ("channel_sim[gen9]: transport=sock(/tmp/x,shim=off) clock=virt_time(max=120s)"
       "  half-duplex keying=PTT hang=80ms=4blk  tr_key=15ms=1blk tr_unkey=25ms=1blk"
       "  fade=off block=1024f/21.3ms  gain=1.4246 sigma=0\n")
_FIRST = (_HD +                                   # attempt 0: 3 + 1 bursts, 1 collision
          "channel_sim: [ptt] t=1.000 a key\nchannel_sim: [ptt] t=2.000 a unkey\n"
          "channel_sim: [ptt] t=3.000 a key\nchannel_sim: [ptt] t=4.000 a unkey\n"
          "channel_sim: [ptt] t=5.000 a key\nchannel_sim: [ptt] t=5.100 b key\n"
          "channel_sim: [collision] t=5.100 start\n"
          "channel_sim: [ptt] t=5.500 a unkey\n"
          "channel_sim: [collision] t=5.500 end dur=0.400\n"
          "channel_sim: [ptt] t=6.000 b unkey\n")
_SECOND = (_HD +                                  # attempt 1: 1 + 2 bursts, none
           "channel_sim: [ptt] t=1.000 a key\nchannel_sim: [ptt] t=2.000 a unkey\n"
           "channel_sim: [ptt] t=3.000 b key\nchannel_sim: [ptt] t=4.000 b unkey\n"
           "channel_sim: [ptt] t=5.000 b key\nchannel_sim: [ptt] t=6.000 b unkey\n")
_KEYS = ("a_bursts", "b_bursts", "collisions", "collision_s")


def _drive_keyed(tmp_path, monkeypatch, outcomes, sim_texts, sim_log=None, root=None):
    """As _drive, but launch N writes sim_texts[N] as its simulator log (None: this
    launch writes no simulator log at all). The fake writes where a real adapter's
    simulator does: at SIM_LOG, relative to the directory it was started in."""
    for k in ("TXGAIN", "EQUAL_GAIN", "SIM_TX_CHAIN", "SIM_LOG", "NP_STATS_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    if sim_log:
        monkeypatch.setenv("SIM_LOG", sim_log)
    if root:
        monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(root))
    launches = []

    class _Fake:
        def __init__(self, argv, cwd=None, env=None, **kw):
            n = len(launches)
            launches.append(n)
            if sim_texts[n] is not None:
                with open(os.path.join(cwd, env["SIM_LOG"]), "w") as f:
                    f.write(sim_texts[n])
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


def test_retried_row_counts_the_keying_of_its_last_attempt_only(tmp_path, monkeypatch):
    row = _drive_keyed(tmp_path, monkeypatch, [NOCONN, OK], [_FIRST, _SECOND])
    assert row["status"] == "ok+retry"
    assert tuple(row[k] for k in _KEYS) == (1, 2, 0, 0.0)
    kept = tmp_path / f"{BASE}.sim.log.att0"
    assert kept.read_text() == _FIRST                 # the failed attempt's, whole
    assert sweep_runner.keying_cols(str(kept)) == {
        "a_bursts": 3, "b_bursts": 1, "collisions": 1, "collision_s": 0.4}


def test_retry_that_writes_no_sim_log_leaves_the_keying_blank(tmp_path, monkeypatch):
    """The kept first-attempt log must not stand in for an attempt that wrote none."""
    row = _drive_keyed(tmp_path, monkeypatch, [NOCONN, OK], [_FIRST, None])
    assert row["status"] == "ok+retry"
    assert tuple(row[k] for k in _KEYS) == ("", "", "", "")
    assert (tmp_path / f"{BASE}.sim.log.att0").read_text() == _FIRST


def test_retry_whose_sim_log_cannot_be_kept_reads_the_second_writing(tmp_path, monkeypatch):
    """When the first attempt's log cannot be moved aside, the simulator truncates
    the same file, and the row still reads the second attempt's lines only."""
    real = os.rename

    def boom(a, b):
        if str(a).endswith(".sim.log"):
            raise OSError("nope")
        return real(a, b)

    monkeypatch.setattr(sweep_runner.os, "rename", boom)
    row = _drive_keyed(tmp_path, monkeypatch, [NOCONN, OK], [_FIRST, _SECOND])
    assert tuple(row[k] for k in _KEYS) == (1, 2, 0, 0.0)


def test_retry_keeps_a_relative_sim_log_where_the_sim_wrote_it(tmp_path, monkeypatch):
    """The adapter, and so the simulator, runs in BENCH_ROOT: a relative SIM_LOG is a
    file under it, wherever the runner was started. The retry keeps THAT file, and
    leaves alone a file of the same name in the runner's own directory."""
    root, elsewhere = tmp_path / "bench", tmp_path / "elsewhere"
    root.mkdir(); elsewhere.mkdir()
    (elsewhere / "rel.sim.log").write_text("not this run's\n")
    monkeypatch.chdir(elsewhere)
    row = _drive_keyed(tmp_path, monkeypatch, [NOCONN, OK], [_FIRST, _SECOND],
                       sim_log="rel.sim.log", root=root)
    assert row["status"] == "ok+retry"
    assert (root / "rel.sim.log.att0").read_text() == _FIRST
    assert (root / "rel.sim.log").read_text() == _SECOND
    assert tuple(row[k] for k in _KEYS) == (1, 2, 0, 0.0)
    assert (elsewhere / "rel.sim.log").read_text() == "not this run's\n"
    assert not (elsewhere / "rel.sim.log.att0").exists()


def test_retry_line_names_every_file_it_kept(tmp_path, monkeypatch, capsys):
    _drive(tmp_path, monkeypatch, [NOCONN, OK])
    line = [ln for ln in capsys.readouterr().out.splitlines()
            if ln.startswith("    (connect-fail; retry 1/1")][0]
    for name in (f"{BASE}.log.att0", f"{BASE}.sim.log.att0",
                 f"{BASE}.npstats.11.att0", f"{BASE}.npstats.22.att0"):
        assert str(tmp_path / name) in line, line          # whole paths


def test_retry_does_not_keep_a_sim_log_the_attempt_did_not_write(tmp_path, monkeypatch):
    """A simulator log already at the path (an earlier run's, or the operator's
    own SIM_LOG) is not this attempt's evidence: an attempt that fails before its
    simulator opens the file must not move that file aside under its own name."""
    stale = tmp_path / f"{BASE}.sim.log"
    stale.write_text("an earlier run\n")
    row = _drive_keyed(tmp_path, monkeypatch, [NOCONN, OK], [None, _SECOND])
    assert row["status"] == "ok+retry"
    assert not (tmp_path / f"{BASE}.sim.log.att0").exists()
    assert (tmp_path / f"{BASE}.log.att0").exists()       # the row log is its own
    assert tuple(row[k] for k in _KEYS) == (1, 2, 0, 0.0)


def test_unkept_first_log_does_not_stand_in_for_a_silent_retry(tmp_path, monkeypatch):
    """The log's signature is taken per attempt: when the first attempt's log
    cannot be moved aside and the second writes none, the row is blank."""
    real = os.rename

    def boom(a, b):
        if str(a).endswith(".sim.log"):
            raise OSError("nope")
        return real(a, b)

    monkeypatch.setattr(sweep_runner.os, "rename", boom)
    row = _drive_keyed(tmp_path, monkeypatch, [NOCONN, OK], [_FIRST, None])
    assert row["status"] == "ok+retry"
    assert tuple(row[k] for k in _KEYS) == ("", "", "", "")


def test_relative_stats_dir_is_under_bench_root(tmp_path, monkeypatch):
    """The simulator runs in BENCH_ROOT, so a relative NP_STATS_DIR is a directory
    under it. The runner must hand over, remove, read and keep THOSE files, not
    files of the same name where it was itself started."""
    root, elsewhere = tmp_path / "bench", tmp_path / "elsewhere"
    (root / "st").mkdir(parents=True); (elsewhere / "st").mkdir(parents=True)
    mine = elsewhere / "st" / "loopback_s0_r0.11"
    mine.write_text("not this run's")
    for k in ("TXGAIN", "EQUAL_GAIN", "SIM_TX_CHAIN", "SIM_LOG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    monkeypatch.setenv("NP_STATS_DIR", "st")
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(root))
    seen = []

    class _Fake:
        def __init__(self, argv, cwd=None, env=None, **kw):
            seen.append(env["NP_STATS"])
            for sfx in (".11", ".22"):
                with open(os.path.join(cwd, env["NP_STATS"] + sfx), "w") as f:
                    json.dump({"n": 1000, "duty": 1.0, "act_rms": 5000.0,
                               "robust_peak": 20000, "tx_chain": "rig"}, f)
            self.stdout = iter([OK])
            self.returncode = None

        def wait(self):
            self.returncode = 0

    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", _Fake)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        row = sweep_runner.run_cell(
            "loopback", {"sigma": 0, "payload": 512, "timeout": 60}, 0, w, f, "spec")
    assert seen == [str(root / "st" / "loopback_s0_r0")]
    assert row["act_rms"] not in ("", None)               # this run's statistics
    assert mine.read_text() == "not this run's"           # the runner's own dir: untouched
