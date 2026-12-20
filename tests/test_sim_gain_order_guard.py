"""The simulator itself refuses a drive whose transmit chain is not declared.

Since RIG_GEN 9 a run that names no chain runs `rig`. A drive (TXGAIN, or a
per-station SIM_TXGAIN_A / SIM_TXGAIN_B) is an absolute gain, calibrated for one
chain: legacy measures a sample peak before the TX filter, rig the RF envelope
peak after it, and the same modem gets a different number from each.
sweep_runner has refused an undeclared drive on a non-legacy chain since the
knob existed, but the simulator did not, so a driver that starts the simulator
itself (bench_pipes.launch_channel_sim, or its own spawn) ran a legacy-calibrated
gain through the rig chain with nothing said (owner ruling 2026-12-20).

The rule, in the simulator: on a non-legacy chain, a station drive other than
1.0 needs SKYW_TXGAIN_CHAIN=<that chain>. It exits with code 3 (a configuration
refusal, as an adapter's is), and launch_channel_sim turns that exit into a
stop instead of handing a dead channel to the stations.

Run:  cd skywave && python3 -m pytest tests/test_sim_gain_order_guard.py -q
"""
import csv
import os
import sys

import pytest

from conftest import load_sim
from skywave import bench_pipes, sweep_runner
from skywave.results_schema import COLUMNS


def _refused(**env):
    with pytest.raises(SystemExit) as ei:
        load_sim(**env)
    return ei.value


def _load_bare(**env):
    """Load the simulator with ONLY `env` of its own settings: no conftest base,
    so TXGAIN is truly absent unless given (a profile is applied with setdefault
    and speaks only then)."""
    import importlib
    for k in list(os.environ):
        if k.startswith("SIM_") or k in ("SIGMA", "TXGAIN", "SEED", "NP_STATS",
                                         "SKYW_TXGAIN_CHAIN"):
            del os.environ[k]
    os.environ.update(env)
    from skywave import channel_sim
    return importlib.reload(channel_sim)


# ---------------------------------------------------------------- the rule itself

def test_undeclared_drive_on_the_default_chain_is_refused(capsys):
    e = _refused(TXGAIN="1.638")
    assert e.code == 3                       # a configuration refusal, not a crash
    said = capsys.readouterr().err
    assert "channel_sim:" in said and "TXGAIN=1.638" in said
    # the message gives both ways out, and says the chain was not the caller's choice
    assert "SKYW_TXGAIN_CHAIN=rig" in said and "SIM_TX_CHAIN=legacy" in said
    assert "default" in said


def test_undeclared_drive_on_a_named_rig_chain_is_refused(capsys):
    e = _refused(TXGAIN="0.8", SIM_TX_CHAIN="rig")
    assert e.code == 3
    assert "SKYW_TXGAIN_CHAIN=rig" in capsys.readouterr().err


def test_declared_drive_runs():
    cs = load_sim(TXGAIN="1.638", SKYW_TXGAIN_CHAIN="rig")
    assert cs.TX_CHAIN == "rig" and cs.GAIN_A == cs.GAIN_B == 1.638
    cs = load_sim(TXGAIN="1.638", SKYW_TXGAIN_CHAIN=" RIG ")     # read as the runner reads it
    assert cs.GAIN == 1.638


def test_a_declaration_for_another_chain_does_not_count(capsys):
    e = _refused(TXGAIN="1.638", SKYW_TXGAIN_CHAIN="legacy")
    assert e.code == 3
    said = capsys.readouterr().err
    assert "SKYW_TXGAIN_CHAIN=legacy" in said and "SKYW_TXGAIN_CHAIN=rig" in said


@pytest.mark.parametrize("env", [
    {},                                              # nothing set at all: unity drive
    {"TXGAIN": "1.0"},                               # what a calibration run exports
    {"TXGAIN": "1"},
    {"TXGAIN": ""},                                  # present but empty = unset
    {"TXGAIN": "1.638", "SIM_TXGAIN_A": "1", "SIM_TXGAIN_B": "1.0"},   # overridden to unity
])
def test_unity_drive_needs_no_declaration(env):
    cs = _load_bare(**env)
    assert cs.TX_CHAIN == "rig" and cs.GAIN_A == cs.GAIN_B == 1.0


@pytest.mark.parametrize("env", [
    {"SIM_TX_CHAIN": "legacy"},
    {"SIM_FM_PORT": "micspk"},                       # an FM-port run keeps legacy
    {"SIM_COMPLIANCE": "1"},                         # so does a compliance run
    {"SIM_TX_CHAIN": "legacy", "SKYW_TXGAIN_CHAIN": "rig"},   # one-directional rule
])
def test_legacy_takes_any_drive_as_it_always_did(env):
    cs = load_sim(TXGAIN="1.638", **env)
    assert cs.TX_CHAIN == "legacy" and cs.GAIN == 1.638


@pytest.mark.parametrize("key", ["SIM_TXGAIN_A", "SIM_TXGAIN_B"])
def test_a_per_station_drive_is_a_drive(key, capsys):
    e = _refused(**{key: "0.5"})
    assert e.code == 3
    said = capsys.readouterr().err
    assert f"{key}=0.5" in said and "SKYW_TXGAIN_CHAIN=rig" in said
    cs = load_sim(**{key: "0.5", "SKYW_TXGAIN_CHAIN": "rig"})
    assert 0.5 in (cs.GAIN_A, cs.GAIN_B)


def test_a_profile_drive_is_a_drive(tmp_path, capsys):
    """A SIM_PROFILE's `[tx] drive` and `[reverse] drive` reach the simulator as
    TXGAIN and SIM_TXGAIN_B. They are drives like any other."""
    prof = tmp_path / "hot.toml"
    prof.write_text('[meta]\nname = "hot"\n[tx]\ndrive = 1.5\n')
    with pytest.raises(SystemExit) as ei:
        _load_bare(SIM_PROFILE=str(prof))
    assert ei.value.code == 3
    assert "TXGAIN=1.5" in capsys.readouterr().err
    prof.write_text('[meta]\nname = "weak"\n[reverse]\ndrive = 0.4\n')
    with pytest.raises(SystemExit) as ei:
        _load_bare(SIM_PROFILE=str(prof))
    assert ei.value.code == 3
    assert "SIM_TXGAIN_B=0.4" in capsys.readouterr().err
    cs = _load_bare(SIM_PROFILE=str(prof), SKYW_TXGAIN_CHAIN="rig")
    assert cs.GAIN_A == 1.0 and cs.GAIN_B == 0.4


def test_the_shipped_profiles_still_load():
    """No shipped profile carries a drive, so none needs a declaration."""
    for name in ("clean", "poor", "poor-weak-ack"):
        cs = _load_bare(SIM_PROFILE=name)
        assert cs.GAIN_A == cs.GAIN_B == 1.0, name


def test_conftest_clears_the_declaration_between_loads():
    """load_sim() must not carry one test's declaration into the next load."""
    load_sim(TXGAIN="1.638", SKYW_TXGAIN_CHAIN="rig")
    _refused(TXGAIN="1.638")


# ------------------------------------------- the runner declares for its own cells

class _FakePopen:
    def __init__(self, env):
        self.stdout = iter(["  <- A: CONNECTED X Y 2300\n"])
        self.returncode = None

    def wait(self):
        self.returncode = 0
        return 0


def _cell_env(tmp_path, monkeypatch, gain_file, gain, cell=None):
    """The environment sweep_runner.run_cell hands the adapter (which the
    simulator inherits through bench_pipes.launch_channel_sim)."""
    seen = {}
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir(exist_ok=True)
    (tmp_path / "results" / gain_file).write_text(f"{gain}\n")

    def fake_popen(argv, cwd=None, env=None, **kw):
        seen.update(env)
        return _FakePopen(env)

    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", fake_popen)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        sweep_runner.run_cell("loopback", dict({"sigma": 0, "payload": 512, "timeout": 30},
                                               **(cell or {})), 0, w, f, "spec")
    return seen


def _sim_env_from(cell_env):
    """What the simulator reads of a cell's environment."""
    return {k: v for k, v in cell_env.items()
            if k.startswith("SIM_") or k in ("TXGAIN", "SIGMA", "SEED", "SKYW_TXGAIN_CHAIN")}


def test_a_rig_cell_the_runner_calibrated_carries_the_declaration(tmp_path, monkeypatch):
    for k in ("TXGAIN", "SKYW_TXGAIN_CHAIN", "SIM_TX_CHAIN", "EQUAL_GAIN"):
        monkeypatch.delenv(k, raising=False)
    env = _cell_env(tmp_path, monkeypatch, "loopback_txgain.rig.txt", "1.3297")
    assert env["TXGAIN"] == "1.3297"
    assert env.get("SKYW_TXGAIN_CHAIN") == "rig"
    # and the simulator accepts exactly that environment
    cs = load_sim(**_sim_env_from(env))
    assert cs.TX_CHAIN == "rig" and cs.GAIN == 1.3297
    # while the same gain with no declaration (a direct driver's export) is refused
    bare = {k: v for k, v in _sim_env_from(env).items() if k != "SKYW_TXGAIN_CHAIN"}
    assert _refused(**bare).code == 3


def test_a_legacy_cell_gets_no_declaration_and_runs(tmp_path, monkeypatch):
    for k in ("TXGAIN", "SKYW_TXGAIN_CHAIN", "SIM_TX_CHAIN", "EQUAL_GAIN"):
        monkeypatch.delenv(k, raising=False)
    env = _cell_env(tmp_path, monkeypatch, "loopback_txgain.txt", "1.638",
                    cell={"env": {"SIM_TX_CHAIN": "legacy"}})
    assert env["TXGAIN"] == "1.638" and "SKYW_TXGAIN_CHAIN" not in env
    cs = load_sim(**_sim_env_from(env))
    assert cs.TX_CHAIN == "legacy" and cs.GAIN == 1.638


# --------------------------------------------------- the launcher makes it a stop

def _real_sim_env(tmp_path, **extra):
    return dict(SIM_TRANSPORT="sock", SIM_SOCK_DIR=str(tmp_path / "s"),
                SIM_SOCK_ACCEPT_S="2", SIM_LOG=str(tmp_path / "sim.log"),
                SIM_PTT="0", **extra)


def _clean_parent_env(monkeypatch):
    """A SIM_-free parent: launch_channel_sim's child inherits os.environ, and an
    earlier load_sim() in this process has rewritten it."""
    for k in list(os.environ):
        if k.startswith("SIM_") or k in ("TXGAIN", "SIGMA", "SEED", "NP_STATS",
                                         "SKYW_TXGAIN_CHAIN"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("PYTHONPATH", os.path.dirname(os.path.dirname(bench_pipes.__file__))
                       + os.pathsep + os.environ.get("PYTHONPATH", ""))


def _kill(p):
    try:
        os.killpg(os.getpgid(p.pid), 9)
    except (OSError, ProcessLookupError):
        pass


def test_launcher_stops_on_the_simulators_refusal(tmp_path, monkeypatch, capsys):
    """A real simulator, started the way every adapter and direct driver starts
    it, with a legacy-style gain and no declaration: the launcher exits 3 and
    quotes the simulator, instead of returning a dead channel."""
    _clean_parent_env(monkeypatch)
    with pytest.raises(SystemExit) as ei:
        p = bench_pipes.launch_channel_sim(_real_sim_env(tmp_path, TXGAIN="1.638"))
        _kill(p)
    assert ei.value.code == 3
    out = capsys.readouterr().out
    assert "SIM_CONFIG FAIL:" in out and "SKYW_TXGAIN_CHAIN=rig" in out
    assert "TXGAIN=1.638" in out


def test_launcher_runs_a_declared_drive(tmp_path, monkeypatch):
    _clean_parent_env(monkeypatch)
    p = bench_pipes.launch_channel_sim(_real_sim_env(
        tmp_path, TXGAIN="1.638", SKYW_TXGAIN_CHAIN="rig"))
    try:
        p.wait(60)                           # no station connects: the accept times out
    finally:
        _kill(p)
    log = open(tmp_path / "sim.log").read()
    assert "channel_sim: READY" in log, log[-2000:]


def test_launcher_leaves_other_early_exits_to_the_caller(tmp_path, monkeypatch):
    """Only the refusal code is a stop. A simulator that dies some other way
    before READY is returned to the caller, as before (tests/test_sim_ready.py)."""
    fake = tmp_path / "fake_sim.py"
    fake.write_text("import sys\nsys.exit(2)\n")
    monkeypatch.setattr(bench_pipes, "SIM", str(fake))
    p = bench_pipes.launch_channel_sim(dict(SIM_LOG=str(tmp_path / "f.log"), SIM_PTT="0"))
    assert p.wait(5) == 2


# ------------------------------------------- every route in can say the declaration

def test_channel_config_carries_the_declaration():
    from skywave.channel_config import ChannelConfig
    cfg = ChannelConfig(gain=1.638, gain_chain="rig")
    assert cfg.to_env()["SKYW_TXGAIN_CHAIN"] == "rig"
    assert ChannelConfig.from_env(cfg.to_env()).gain_chain == "rig"
    assert ChannelConfig().to_env()["SKYW_TXGAIN_CHAIN"] == ""


def test_in_process_channel_refuses_and_accepts():
    from skywave.channel import Channel, ChannelConfigError
    from skywave.channel_config import ChannelConfig
    with pytest.raises(ChannelConfigError) as ei:
        Channel(ChannelConfig(gain=1.638))
    assert "3" in str(ei.value)
    Channel(ChannelConfig(gain=1.638, gain_chain="rig"))
    # a declaration does not outlive the config that made it
    with pytest.raises(ChannelConfigError):
        Channel(ChannelConfig(gain=1.638))


def test_command_line_has_a_flag_for_it():
    from skywave import channel_cli
    from skywave.sim_knobs import KNOBS
    assert "SKYW_TXGAIN_CHAIN" in [k[0] for k in KNOBS]
    assert channel_cli.flag_name("SKYW_TXGAIN_CHAIN") == "--skyw-txgain-chain"
