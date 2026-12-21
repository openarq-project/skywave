"""One corpus file, one harness generation (2026-12-21).

RIG_GEN ties a row to the harness that produced it (skywave.rig_version). Until
now the runner appended to whatever file it was given: a campaign resumed after
the tree moved to a new generation put new-generation rows after the old ones.
Every row was labelled correctly, and the file was no longer one instrument's
corpus. Only one case was caught (a default-rig cell after pre-generation-9
legacy rows), and the way out it offered, naming the chain, still mixed two
generations in one file.

Now the runner refuses, before it runs or writes anything, a file that holds a
row of any other generation, older or newer, whatever chain is named. There is
no setting that continues such a file: a new file is the way on.
"""
import csv
import os
import subprocess
import sys

import pytest

from skywave.results_schema import COLUMNS
from skywave.rig_version import RIG_GEN

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")


def _sr(monkeypatch, tmp_path):
    from skywave import sweep_runner
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir(exist_ok=True)
    for k in ("TXGAIN", "EQUAL_GAIN", "SKYW_ALLOW_UNCALIBRATED", "SKYW_TXGAIN_CHAIN",
              "SIM_TX_CHAIN", "SIM_FM_PORT", "SIM_COMPLIANCE", "SIM_PROFILE",
              "SIM_TXGAIN_A", "SIM_TXGAIN_B"):
        monkeypatch.delenv(k, raising=False)
    return sweep_runner


def _corpus(path, rows, drop=()):
    cols = [c for c in COLUMNS if c not in drop]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        for r in rows:
            w.writerow(dict.fromkeys(cols, "") | {"modem": "vara", "status": "ok"} | r)
    return str(path)


OTHER = [RIG_GEN - 1, RIG_GEN + 1, 1]


@pytest.mark.parametrize("gen", OTHER)
@pytest.mark.parametrize("chain", ["legacy", "rig", ""])
def test_a_file_of_another_generation_is_refused(tmp_path, monkeypatch, gen, chain):
    """Older or newer, and whatever chain its rows ran: the generation is the
    instrument, not the chain."""
    sr = _sr(monkeypatch, tmp_path)
    p = _corpus(tmp_path / "other.csv", [{"rig_gen": str(gen), "tx_chain": chain}])
    with pytest.raises(SystemExit) as ei:
        sr.refuse_other_generation(p)
    msg = str(ei.value)
    assert isinstance(ei.value.code, str)          # a message: the process exits 1
    assert "other.csv" in msg and f"generation {gen}" in msg
    assert f"generation {RIG_GEN}" in msg          # says what this tree is
    assert "new file" in msg
    # no setting continues it, so the message must not offer one
    assert "SIM_TX_CHAIN=" not in msg


def test_this_generation_a_new_file_and_an_empty_file_pass(tmp_path, monkeypatch):
    sr = _sr(monkeypatch, tmp_path)
    g = str(RIG_GEN)
    assert sr.refuse_other_generation(
        _corpus(tmp_path / "same.csv", [{"rig_gen": g, "tx_chain": "rig"},
                                        {"rig_gen": g, "tx_chain": "legacy"},
                                        {"rig_gen": g, "tx_chain": ""}])) is None
    assert sr.refuse_other_generation(str(tmp_path / "absent.csv")) is None
    (tmp_path / "empty.csv").write_text("")
    assert sr.refuse_other_generation(str(tmp_path / "empty.csv")) is None
    assert sr.refuse_other_generation(_corpus(tmp_path / "hdr.csv", [])) is None


def test_one_row_of_another_generation_among_many_is_enough(tmp_path, monkeypatch):
    """A file that is already mixed is refused too, and the message counts both."""
    sr = _sr(monkeypatch, tmp_path)
    g = str(RIG_GEN)
    rows = [{"rig_gen": g, "tx_chain": "rig"}] * 5 + [{"rig_gen": str(RIG_GEN - 1),
                                                       "tx_chain": "rig"}]
    with pytest.raises(SystemExit) as ei:
        sr.refuse_other_generation(_corpus(tmp_path / "mixed.csv", rows))
    msg = str(ei.value)
    assert f"1 row(s) of generation {RIG_GEN - 1}" in msg
    assert f"5 row(s) of generation {RIG_GEN}" in msg


def test_how_the_generation_is_read(tmp_path, monkeypatch):
    """A float string is its integer. A cut-short last line, a blank value, a
    value that is no finite number and bytes that are not UTF-8 are rows that
    say nothing: never a refusal by themselves, never a traceback."""
    sr = _sr(monkeypatch, tmp_path)
    p = _corpus(tmp_path / "g.csv", [{"rig_gen": f"{RIG_GEN}.0", "tx_chain": "rig"},
                                     {"rig_gen": "", "tx_chain": ""},
                                     {"rig_gen": "inf", "tx_chain": "rig"},
                                     {"rig_gen": "nan", "tx_chain": "rig"},
                                     {"rig_gen": "nine", "tx_chain": "rig"}])
    with open(p, "a") as f:
        f.write("vara,sw,0")                        # a killed campaign's last line
    with open(p, "ab") as f:
        f.write(b"\n\xff\xfe broken\n")
    assert sr.refuse_other_generation(p) is None
    # and the float form of another generation is still another generation
    p = _corpus(tmp_path / "f.csv", [{"rig_gen": f"{RIG_GEN - 1}.0", "tx_chain": "rig"}])
    with pytest.raises(SystemExit):
        sr.refuse_other_generation(p)


def test_a_file_with_rows_and_no_generation_column_is_refused(tmp_path, monkeypatch):
    """Rows that cannot say which harness produced them are not this
    generation's rows. A header alone (nothing recorded yet) passes."""
    sr = _sr(monkeypatch, tmp_path)
    p = _corpus(tmp_path / "pre.csv", [{"tx_chain": "legacy"}], drop={"rig_gen"})
    with pytest.raises(SystemExit) as ei:
        sr.refuse_other_generation(p)
    msg = str(ei.value)
    assert "pre.csv" in msg and "no rig_gen column" in msg and "new file" in msg
    assert sr.refuse_other_generation(
        _corpus(tmp_path / "prehdr.csv", [], drop={"rig_gen"})) is None


def _main_env(sr, monkeypatch, tmp_path):
    monkeypatch.setattr(sr, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sr, "between_cell_cleanup", lambda: None)
    ran = []
    monkeypatch.setattr(sr, "run_cell", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(sr.time, "sleep", lambda s: None)
    return ran


@pytest.mark.parametrize("named", [None, "legacy", "rig"])
def test_main_refuses_before_it_runs_or_writes_anything(tmp_path, monkeypatch, named):
    """The wiring in main(): no cell runs, the file is untouched and no manifest
    is written, whether the chain is named or not. Naming the chain used to be
    the way past the one older-corpus check there was."""
    from test_sweep_spec import _write_spec
    sr = _sr(monkeypatch, tmp_path)
    ran = _main_env(sr, monkeypatch, tmp_path)
    (tmp_path / "results" / "loopback_txgain.rig.txt").write_text("1.2\n")
    (tmp_path / "results" / "loopback_txgain.txt").write_text("1.5\n")
    cell = {"sigma": 0, "payload": 512, "reps": 1}
    if named:
        cell["env"] = {"SIM_TX_CHAIN": named}
    spec = _write_spec(tmp_path, [cell])
    old = _corpus(tmp_path / "old.csv",
                  [{"rig_gen": str(RIG_GEN - 1), "tx_chain": named or "legacy"}])
    before = open(old, "rb").read()
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, old, "t"])
    with pytest.raises(SystemExit) as ei:
        sr.main()
    assert f"generation {RIG_GEN - 1}" in str(ei.value)
    assert ran == []
    assert open(old, "rb").read() == before
    assert not os.path.exists(old + ".manifest.json")


def test_main_refuses_before_it_asks_for_a_calibration(tmp_path, monkeypatch):
    """The generation check comes before the gain-file gate: a resumed campaign
    is told about its file first, not sent to calibrate for rows it cannot add."""
    from test_sweep_spec import _write_spec
    sr = _sr(monkeypatch, tmp_path)
    _main_env(sr, monkeypatch, tmp_path)               # no gain file at all
    spec = _write_spec(tmp_path, [{"sigma": 0, "payload": 512, "reps": 1}])
    old = _corpus(tmp_path / "old.csv", [{"rig_gen": str(RIG_GEN - 1), "tx_chain": "rig"}])
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, old, "t"])
    with pytest.raises(SystemExit) as ei:
        sr.main()
    assert "generation" in str(ei.value) and "txgain" not in str(ei.value).lower()


def test_main_continues_a_file_of_this_generation(tmp_path, monkeypatch, capsys):
    """No false alarm: the ordinary resume still runs its cells."""
    from test_sweep_spec import _write_spec
    sr = _sr(monkeypatch, tmp_path)
    ran = _main_env(sr, monkeypatch, tmp_path)
    (tmp_path / "results" / "loopback_txgain.rig.txt").write_text("1.2\n")
    spec = _write_spec(tmp_path, [{"sigma": 0, "payload": 512, "reps": 2}])
    same = _corpus(tmp_path / "same.csv", [{"rig_gen": str(RIG_GEN), "tx_chain": "rig"}])
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, same, "t"])
    sr.main()
    assert len(ran) == 2
    assert "DONE" in capsys.readouterr().out


def test_the_command_exits_1_with_the_reason_on_stderr(tmp_path):
    """As a command: exit status 1 (the runner's own refusals all are), the
    reason on stderr, the file untouched. No modem and no gain file is needed
    to get this answer."""
    spec = tmp_path / "spec.json"
    spec.write_text('[{"sigma": 0, "payload": 512, "reps": 1}]')
    old = _corpus(tmp_path / "old.csv", [{"rig_gen": str(RIG_GEN - 1), "tx_chain": "rig"}])
    before = open(old, "rb").read()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SIM_", "SKYW_")) and k not in ("TXGAIN", "EQUAL_GAIN")}
    env.update(PYTHONPATH=SRC, BENCH_ROOT=str(tmp_path), PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, "-m", "skywave.sweep_runner", "loopback",
                        str(spec), old, "t"], env=env, capture_output=True, text=True,
                       timeout=120)
    assert p.returncode == 1, (p.returncode, p.stderr[-400:])
    assert f"generation {RIG_GEN - 1}" in p.stderr and "new file" in p.stderr
    assert "Traceback" not in p.stderr
    assert open(old, "rb").read() == before
    assert not os.path.exists(old + ".manifest.json")


def test_the_legacy_only_note_is_still_given_within_a_generation(tmp_path, monkeypatch):
    """What is left of the older-corpus check: a file of THIS generation that
    holds only legacy rows, and a cell that runs rig because no chain is named.
    Not refused (one generation), but said out loud."""
    sr = _sr(monkeypatch, tmp_path)
    g = str(RIG_GEN)
    p = _corpus(tmp_path / "leg.csv", [{"rig_gen": g, "tx_chain": "legacy"},
                                       {"rig_gen": g, "tx_chain": ""}])
    notes = sr.legacy_only_corpus_notes(p, [{"sigma": 0}])
    assert len(notes) == 1 and "WARNING" in notes[0] and "legacy" in notes[0]
    # a named chain is the caller's word; a mixed file is mixed by design
    assert sr.legacy_only_corpus_notes(p, [{"sigma": 0, "env": {"SIM_TX_CHAIN": "rig"}}]) == []
    p = _corpus(tmp_path / "mix.csv", [{"rig_gen": g, "tx_chain": "legacy"},
                                       {"rig_gen": g, "tx_chain": "rig"}])
    assert sr.legacy_only_corpus_notes(p, [{"sigma": 0}]) == []
    assert sr.legacy_only_corpus_notes(str(tmp_path / "absent.csv"), [{"sigma": 0}]) == []
