"""skywave.txgain_status: what a launcher outside this package needs to know
before it starts a campaign, and must not work out for itself.

Which transmit chain a cell runs is a rule of this tree (skywave.txchain: a
named chain, a profile, else rig, except an FM-port or a compliance cell). Each
chain has its own calibration file. A launcher that calibrates before it runs
(the bakeoff campaign wrapper) used to look for results/<modem>_txgain.txt and
nothing else; under the rig default it would have calibrated on every start and
recorded no gain. It does not import this package, so the tree tells it:

    python -m skywave.txgain_status <modem> <spec.json> [<spec.json> ...]

One JSON object on stdout. It is its own module, not a sweep_runner flag,
because sweep_runner reads its arguments by position: an older tree handed an
unknown flag would take it for the modem and the spec for the output file. A
tree without the module fails with "No module named", and nothing else happens.

Run:  cd skywave && python3 -m pytest tests/test_txgain_status.py -q
"""
import json
import os
import subprocess
import sys

import pytest

import skywave
from skywave import sweep_runner as sr

SRC = os.path.dirname(os.path.dirname(skywave.__file__))
GAIN_ENV = ("SIM_TX_CHAIN", "SIM_FM_PORT", "SIM_COMPLIANCE", "SIM_PROFILE",
            "SIM_TXGAIN_A", "SIM_TXGAIN_B", "TXGAIN", "EQUAL_GAIN",
            "SKYW_TXGAIN_CHAIN", "SKYW_ALLOW_UNCALIBRATED")


@pytest.fixture
def root(tmp_path, monkeypatch):
    for k in GAIN_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sr, "BENCH_ROOT", str(tmp_path))
    return tmp_path


def _spec(tmp_path, cells, name="spec.json"):
    p = tmp_path / name
    p.write_text(json.dumps(cells))
    return str(p)


def _status(*a, **k):
    from skywave import txgain_status
    return txgain_status.status(*a, **k)


MIXED = [
    {"sigma": 0, "reps": 3},                                          # default: rig
    {"sigma": 0, "reps": 2, "env": {"SIM_FM_PORT": "micspk"}},        # FM: legacy
    {"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}},                  # named
    {"sigma": 0, "env": {"SIM_TX_CHAIN": "rig"}},                     # named
    {"sigma": 0, "env": {"SIM_COMPLIANCE": "1"}},                     # App E: legacy
]


def test_each_chain_the_cells_run_with_its_gain_file(root):
    (root / "results").mkdir()
    (root / "results" / "loopback_txgain.rig.txt").write_text("1.4268\n")
    (root / "results" / "loopback_txgain.rig.json").write_text("{}\n")
    st = _status("loopback", [_spec(root, MIXED)])
    assert st["schema"] == 1 and st["modem"] == "loopback"
    assert st["rig_gen"] == sr.RIG_GEN
    assert st["bench_root"] == str(root)
    assert [c["chain"] for c in st["chains"]] == ["legacy", "rig"]
    leg, rig = st["chains"]
    assert (leg["cells"], leg["runs"]) == (3, 4)
    assert (rig["cells"], rig["runs"]) == (2, 4)
    assert leg["why"] == {"default": 2, "named": 1}
    assert rig["why"] == {"default": 1, "named": 1}
    # the paths are the runner's own, per chain
    assert leg["gain_file"] == sr.txgain_path("loopback", {"SIM_TX_CHAIN": "legacy"})
    assert rig["gain_file"] == sr.txgain_path("loopback", {"SIM_TX_CHAIN": "rig"})
    assert (leg["exists"], leg["gain"]) == (False, None)
    assert (rig["exists"], rig["gain"]) == (True, "1.4268")
    # a rig calibration writes a record beside its gain; legacy writes none
    assert rig["record_file"] == sr.txgain_record_path("loopback",
                                                       {"SIM_TX_CHAIN": "rig"})
    assert rig["record_exists"] is True
    assert leg["record_file"] is None and leg["record_exists"] is False
    assert st["problems"] == []


def test_the_chain_is_the_one_the_runner_resolves_for_each_cell(root):
    """Not a second copy of the rule: every cell agrees with resolved_tx_chain."""
    spec = _spec(root, MIXED)
    st = _status("loopback", [spec])
    want = {}
    for c in MIXED:
        chain = sr.resolved_tx_chain(sr.cell_env(c))
        want[chain] = want.get(chain, 0) + 1
    assert {c["chain"]: c["cells"] for c in st["chains"]} == want


def test_an_inherited_chain_names_every_cell_that_names_none(root, monkeypatch):
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")
    st = _status("loopback", [_spec(root, [{"sigma": 0}, {"sigma": 5, "reps": 2}])])
    assert [(c["chain"], c["cells"], c["runs"], c["why"]) for c in st["chains"]] == \
        [("legacy", 2, 3, {"named": 2})]


def test_several_specs_in_one_call(root):
    """A launcher calibrates once per modem, before all its tiers."""
    a = _spec(root, [{"sigma": 0}], "a.json")
    b = _spec(root, [{"sigma": 0, "env": {"SIM_FM_PORT": "data9600"}},
                     {"sigma": 1}], "b.json")
    st = _status("loopback", [a, b])
    assert {c["chain"]: c["cells"] for c in st["chains"]} == {"legacy": 1, "rig": 2}
    assert st["specs"] == [{"spec": a, "cells": 1, "chains": {"rig": 1}},
                           {"spec": b, "cells": 2, "chains": {"legacy": 1, "rig": 1}}]


def test_how_to_calibrate_each_chain_from_this_environment(root, monkeypatch):
    """The calibration reads its process environment, never a cell's. The
    overrides are the ones calibration_command prints, as data."""
    spec = _spec(root, MIXED)
    by = {c["chain"]: c for c in _status("loopback", [spec])["chains"]}
    assert by["rig"]["calibrate_env"] == {}                  # the default already
    assert by["legacy"]["calibrate_env"] == {"SIM_TX_CHAIN": "legacy"}
    assert by["rig"]["calibrate_argv"] == ["--calibrate-pep-stressed", "loopback"]
    assert by["legacy"]["calibrate_argv"] == ["--calibrate-pep-stressed", "loopback"]

    monkeypatch.setenv("SIM_FM_PORT", "micspk")              # an FM shell
    monkeypatch.setenv("SIM_TXGAIN_B", "0.5")
    assert sr.calibration_env("rig") == {"SIM_TXGAIN_B": "", "SIM_FM_PORT": "off"}
    assert sr.calibration_env("legacy") == {"SIM_TXGAIN_B": ""}


@pytest.mark.parametrize("shell", [{}, {"SIM_FM_PORT": "micspk"},
                                   {"SIM_COMPLIANCE": "1"}, {"SIM_TX_CHAIN": "legacy"},
                                   {"SIM_TX_CHAIN": "rig"}, {"SIM_TXGAIN_A": "0.7"}])
@pytest.mark.parametrize("chain", ["legacy", "rig"])
def test_calibration_command_is_built_from_the_same_overrides(root, monkeypatch,
                                                              shell, chain):
    for k, v in shell.items():
        monkeypatch.setenv(k, v)
    over = sr.calibration_env(chain)
    text = " ".join([f"{k}={v}" for k, v in over.items()]
                    + ["skywave-sweep --calibrate-pep-stressed loopback"])
    assert sr.calibration_command("loopback", chain) == text
    # and applying them does select that chain
    env = dict(os.environ)
    env.update(over)
    assert sr.resolved_tx_chain(env) == chain


def test_cells_the_simulator_would_refuse_are_problems_not_chains(root):
    spec = _spec(root, [
        {"sigma": 0},
        {"sigma": 0, "env": {"SIM_TX_CHAIN": "rig", "SIM_FM_PORT": "micspk"}},
        {"sigma": 0, "env": {"SIM_TX_CHAIN": "rig", "SIM_COMPLIANCE": "milstd"}},
        {"sigma": 0, "env": {"SIM_TX_CHAIN": "rigg"}},
    ])
    st = _status("loopback", [spec])
    assert [(c["chain"], c["cells"]) for c in st["chains"]] == [("rig", 1)]
    assert len(st["problems"]) == 3
    assert "cell 1" in st["problems"][0] and "SIM_FM_PORT" in st["problems"][0]
    assert "cell 2" in st["problems"][1] and "SIM_COMPLIANCE" in st["problems"][1]
    assert "cell 3" in st["problems"][2] and "'rigg'" in st["problems"][2]
    assert all(os.path.basename(spec) in p for p in st["problems"])


def test_a_station_drive_the_runner_would_refuse_is_a_problem(root):
    """sweep_runner's start gate refuses a per-station drive on a non-legacy
    chain unless SKYW_TXGAIN_CHAIN declares it; the launcher should hear that
    before it calibrates, in the runner's own words."""
    spec = _spec(root, [{"sigma": 0, "env": {"SIM_TXGAIN_B": "0.5"}}])
    st = _status("loopback", [spec])
    assert len(st["problems"]) == 1
    assert "cell 0" in st["problems"][0] and "SIM_TXGAIN_B=0.5" in st["problems"][0]
    assert [c["chain"] for c in st["chains"]] == ["rig"]   # it still resolves


@pytest.mark.parametrize("env,source", [({}, "file"), ({"TXGAIN": "0.9"}, "TXGAIN"),
                                        ({"EQUAL_GAIN": "1"}, "EQUAL_GAIN"),
                                        ({"EQUAL_GAIN": "1", "TXGAIN": "0.9"}, "TXGAIN")])
def test_where_the_runner_will_take_the_gain_from(root, monkeypatch, env, source):
    """A TXGAIN the caller pinned, or EQUAL_GAIN=1, means the files are not read:
    a launcher that records the file's number would record the wrong one.
    (run_cell: a TXGAIN in the environment wins; else modem_txgain, where
    EQUAL_GAIN=1 comes before the file.)"""
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    st = _status("loopback", [_spec(root, [{"sigma": 0}])])
    assert st["gain_source"] == source


def _cli(args, root, extra_env=None, cwd=None):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SIM_", "SKYW_")) and k not in GAIN_ENV}
    env["PYTHONPATH"] = SRC
    env["BENCH_ROOT"] = str(root)
    env.update(extra_env or {})
    return subprocess.run([sys.executable, "-m", "skywave.txgain_status", *args],
                          env=env, cwd=str(cwd or root), capture_output=True,
                          text=True, timeout=60)


def test_the_command_prints_one_json_object_and_changes_nothing(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    spec = _spec(elsewhere, MIXED)
    r = _cli(["loopback", spec], root, cwd=elsewhere)
    assert r.returncode == 0, r.stderr      # missing gain files are data, not an error
    assert r.stderr == ""
    lines = r.stdout.splitlines()
    assert len(lines) == 1
    st = json.loads(lines[0])
    assert [c["chain"] for c in st["chains"]] == ["legacy", "rig"]
    assert not any(c["exists"] for c in st["chains"])
    assert st["bench_root"] == str(root)
    # read-only: not even the logs directory the runner makes when it is imported
    assert os.listdir(root) == []
    assert os.listdir(elsewhere) == ["spec.json"]


def test_a_bench_root_that_does_not_exist_is_not_created(tmp_path):
    """A launcher's dry run asks before the campaign root exists."""
    root = tmp_path / "not" / "yet"
    spec = _spec(tmp_path, [{"sigma": 0}])
    r = _cli(["loopback", spec], root, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    st = json.loads(r.stdout)
    assert st["bench_root"] == str(root) and st["chains"][0]["exists"] is False
    assert sorted(os.listdir(tmp_path)) == ["spec.json"]


def test_the_fields_a_launcher_reads(root):
    """The bakeoff wrapper parses this object without importing the package, so
    a renamed or dropped field breaks it silently on the next pin. Changing this
    list means changing `schema` and the wrapper together."""
    st = _status("loopback", [_spec(root, MIXED)])
    assert sorted(st) == ["bench_root", "chains", "gain_source", "modem", "problems",
                          "rig_gen", "schema", "specs"]
    for c in st["chains"]:
        assert sorted(c) == ["calibrate_argv", "calibrate_env", "cells", "chain",
                             "exists", "gain", "gain_file", "record_exists",
                             "record_file", "runs", "why"]
    for s in st["specs"]:
        assert sorted(s) == ["cells", "chains", "spec"]


def test_the_command_leaves_an_existing_logs_directory_alone(tmp_path):
    root = tmp_path / "root"
    (root / "logs").mkdir(parents=True)
    r = _cli(["loopback", _spec(tmp_path, [{"sigma": 0}])], root)
    assert r.returncode == 0, r.stderr
    assert os.listdir(root) == ["logs"]


def test_status_starts_nothing(root, monkeypatch):
    """It must never reach the runner's process cleanup, a calibration or a cell."""
    def never(*a, **k):
        raise AssertionError("txgain_status started or stopped a process")
    monkeypatch.setattr(sr.sp, "run", never)
    monkeypatch.setattr(sr.sp, "Popen", never)
    monkeypatch.setattr(sr, "between_cell_cleanup", never)
    monkeypatch.setattr(sr, "calibrate_pep", never)
    monkeypatch.setattr(sr, "run_cell", never)
    _status("loopback", [_spec(root, MIXED)])


@pytest.mark.parametrize("args,says", [
    ([], "usage"),
    (["loopback"], "usage"),
    (["no-such-modem", "SPEC"], "no-such-modem"),
    (["loopback", "/nowhere/missing.json"], "missing.json"),
    (["loopback", "NOTJSON"], "not valid JSON"),
    (["loopback", "NOTLIST"], "a list of cells"),
])
def test_what_it_cannot_read_is_an_error_not_a_guess(tmp_path, args, says):
    spec = _spec(tmp_path, [{"sigma": 0}])
    (tmp_path / "bad.json").write_text("{not json")
    (tmp_path / "obj.json").write_text('{"sigma": 0}')
    args = [{"SPEC": spec, "NOTJSON": str(tmp_path / "bad.json"),
             "NOTLIST": str(tmp_path / "obj.json")}.get(a, a) for a in args]
    root = tmp_path / "root"
    root.mkdir()
    r = _cli(args, root)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert r.stdout == ""                    # no half answer for a parser to read
    assert says in r.stderr
    assert "Traceback" not in r.stderr


# ---- the nineteenth review (Opus, main..713c158) ------------------------------

def test_a_pinned_gain_the_start_gate_refuses_is_a_problem(root, monkeypatch):
    """require_txgain_or_die refuses a TXGAIN pinned by the caller on a
    non-legacy chain unless SKYW_TXGAIN_CHAIN declares it for that chain. A
    launcher that did not hear this would calibrate (airtime), and then every
    tier would stop at load."""
    spec = _spec(root, [{"sigma": 0}])
    monkeypatch.setenv("TXGAIN", "0.9")
    st = _status("loopback", [spec])
    assert st["gain_source"] == "TXGAIN"
    assert len(st["problems"]) == 1, st["problems"]
    assert "TXGAIN=0.9" in st["problems"][0]
    assert "SKYW_TXGAIN_CHAIN=rig" in st["problems"][0]
    # the runner's own words: it refuses the same run
    with pytest.raises(SystemExit) as e:
        sr.require_txgain_or_die("loopback")
    assert str(e.value) in st["problems"][0]


def test_a_gain_declared_for_one_chain_is_a_problem_for_the_other(root, monkeypatch):
    spec = _spec(root, [{"sigma": 0}, {"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}}])
    monkeypatch.setenv("TXGAIN", "0.9")
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    st = _status("loopback", [spec])
    assert len(st["problems"]) == 1, st["problems"]
    assert "legacy" in st["problems"][0] and "SKYW_TXGAIN_CHAIN=rig" in st["problems"][0]


def test_a_pinned_gain_the_start_gate_accepts_is_not_a_problem(root, monkeypatch):
    monkeypatch.setenv("TXGAIN", "0.9")
    legacy = _spec(root, [{"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}}], "l.json")
    assert _status("loopback", [legacy])["problems"] == []      # legacy: as always
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    assert _status("loopback", [_spec(root, [{"sigma": 0}])])["problems"] == []


def test_a_registry_the_runner_cannot_load_is_exit_2_and_leaves_nothing(tmp_path):
    """sweep_runner refuses a malformed adapters.json when it is IMPORTED. That
    is still "cannot answer": exit 2, nothing on stdout, and the logs directory
    the import made is taken away like any other."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "adapters.json").write_text("{not json")
    r = _cli(["loopback", _spec(tmp_path, [{"sigma": 0}])], root)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert r.stdout == "" and "adapters.json" in r.stderr
    assert "Traceback" not in r.stderr
    assert os.listdir(root) == ["adapters.json"]


def test_a_root_the_runner_cannot_use_is_exit_2_not_a_traceback(tmp_path):
    """sweep_runner makes BENCH_ROOT/logs when imported; where it cannot (here a
    plain file is in the way) the import raises OSError. Still "cannot answer"."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "logs").write_text("not a directory")
    r = _cli(["loopback", _spec(tmp_path, [{"sigma": 0}])], root)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert r.stdout == "" and "Traceback" not in r.stderr
    assert os.listdir(root) == ["logs"]
