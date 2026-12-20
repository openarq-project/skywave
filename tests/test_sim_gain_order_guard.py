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
    said = capsys.readouterr().err
    # the drive is named as the profile's, not as a variable the caller could unset
    assert "TXGAIN=1.5" in said and f"SIM_PROFILE={prof}" in said and "[tx] drive" in said
    prof.write_text('[meta]\nname = "weak"\n[reverse]\ndrive = 0.4\n')
    with pytest.raises(SystemExit) as ei:
        _load_bare(SIM_PROFILE=str(prof))
    assert ei.value.code == 3
    said = capsys.readouterr().err
    assert "SIM_TXGAIN_B=0.4" in said and "[reverse] drive" in said
    # a drive the caller set is not blamed on the profile
    with pytest.raises(SystemExit):
        _load_bare(SIM_PROFILE=str(prof), SIM_TXGAIN_B="0.7")
    said = capsys.readouterr().err
    assert "SIM_TXGAIN_B=0.7" in said and "[reverse] drive" not in said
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


def _cell_env(tmp_path, monkeypatch, gain_file, gain, cell=None, extra_env=None):
    """The environment sweep_runner.run_cell hands the adapter (which the
    simulator inherits through bench_pipes.launch_channel_sim). `extra_env` is
    what an adapter registry entry adds for its modem, applied last."""
    seen = {}
    if extra_env is not None:
        cfg = dict(sweep_runner.resolve_adapter("loopback"), extra_env=dict(extra_env))
        monkeypatch.setattr(sweep_runner, "resolve_adapter", lambda *a, **k: cfg)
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


def test_a_leftover_declaration_does_not_reach_a_legacy_cell(tmp_path, monkeypatch):
    """A shell that still has SKYW_TXGAIN_CHAIN=rig and no pinned gain passes the
    runner's checks. The legacy cell's drive is the legacy file's, so the cell
    must not carry a rig declaration: if anything later made the simulator run
    rig (an adapter's own environment), it would take the legacy gain as declared."""
    for k in ("TXGAIN", "SIM_TX_CHAIN", "EQUAL_GAIN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    env = _cell_env(tmp_path, monkeypatch, "loopback_txgain.txt", "1.638",
                    cell={"env": {"SIM_TX_CHAIN": "legacy"}})
    assert env["TXGAIN"] == "1.638" and "SKYW_TXGAIN_CHAIN" not in env


@pytest.mark.parametrize("key", ["TXGAIN", "SIM_TXGAIN_A", "SIM_TXGAIN_B"])
def test_the_runner_does_not_declare_a_drive_it_did_not_check(tmp_path, monkeypatch, key):
    """An adapter registry entry's extra_env is applied after the runner's checks.
    A drive it sets was never checked, so the runner must not declare it: the
    simulator then refuses it unless the entry declares it itself."""
    for k in ("TXGAIN", "SKYW_TXGAIN_CHAIN", "SIM_TX_CHAIN", "EQUAL_GAIN"):
        monkeypatch.delenv(k, raising=False)
    env = _cell_env(tmp_path, monkeypatch, "loopback_txgain.rig.txt", "1.3297",
                    extra_env={key: "1.9"})
    assert env[key] == "1.9" and "SKYW_TXGAIN_CHAIN" not in env
    # the entry can declare its own drive
    own = _cell_env(tmp_path, monkeypatch, "loopback_txgain.rig.txt", "1.3297",
                    extra_env={key: "1.9", "SKYW_TXGAIN_CHAIN": "rig"})
    assert own["SKYW_TXGAIN_CHAIN"] == "rig"
    # (last: loading the simulator rewrites this process's environment)
    assert _refused(**_sim_env_from(env)).code == 3
    assert load_sim(**_sim_env_from(own)).TX_CHAIN == "rig"


@pytest.mark.parametrize("extra", [
    {"SIM_TXGAIN_B": ""},                 # the way to switch a profile's reverse drive off
    {"SIM_TXGAIN_A": " "},
    {"TXGAIN": "1.0"}, {"SIM_TXGAIN_A": "1"},     # unity claims no calibration
], ids=lambda e: ",".join(f"{k}={v!r}" for k, v in e.items()))
def test_an_entry_that_sets_no_real_drive_does_not_cost_the_cell_its_declaration(
        tmp_path, monkeypatch, extra):
    """A drive key in extra_env that is empty or unity is not a drive of the
    entry's own. The cell's other drives are the ones the runner checked, so the
    runner still declares for them; withholding it would have the simulator
    refuse the runner's own gain (SIM_TXGAIN_B="" falls back to TXGAIN there)."""
    for k in ("TXGAIN", "SKYW_TXGAIN_CHAIN", "SIM_TX_CHAIN", "EQUAL_GAIN"):
        monkeypatch.delenv(k, raising=False)
    env = _cell_env(tmp_path, monkeypatch, "loopback_txgain.rig.txt", "1.3297",
                    extra_env=extra)
    assert env.get("SKYW_TXGAIN_CHAIN") == "rig"
    load_sim(**_sim_env_from(env))                   # and the simulator takes it


def test_the_runner_says_where_an_entrys_declaration_goes(tmp_path, monkeypatch, capsys):
    """The simulator's refusal says to set SKYW_TXGAIN_CHAIN. For a drive that an
    adapter entry sets, the shell is the wrong place (the runner takes the
    shell's declaration out of such a cell): the runner says so, by key."""
    for k in ("SIM_TX_CHAIN", "EQUAL_GAIN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TXGAIN", "1.3")
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")       # covers the shell's TXGAIN only
    env = _cell_env(tmp_path, monkeypatch, "loopback_txgain.rig.txt", "1.3297",
                    extra_env={"SIM_TXGAIN_B": "0.5"})
    assert "SKYW_TXGAIN_CHAIN" not in env
    said = capsys.readouterr().out
    assert "SIM_TXGAIN_B=0.5" in said and "extra_env" in said
    assert "SKYW_TXGAIN_CHAIN=rig" in said
    # nothing is said when the entry declares for itself
    _cell_env(tmp_path, monkeypatch, "loopback_txgain.rig.txt", "1.3297",
              extra_env={"SIM_TXGAIN_B": "0.5", "SKYW_TXGAIN_CHAIN": "rig"})
    assert "extra_env" not in capsys.readouterr().out


def test_the_runner_never_judges_its_own_shell_by_the_simulators_rule(tmp_path, monkeypatch):
    """The runner allows a pinned, undeclared TXGAIN when every cell runs legacy.
    Building the row for a cell with an attenuation schedule used to import the
    simulator module into the RUNNER's process, where the module reads the
    shell (default chain rig, TXGAIN pinned, nothing declared) and would refuse
    it: exit 3 after the cell had run, the row lost."""
    # Not from the module cache: an earlier test in this process has loaded the
    # simulator, and an import of it here would find that copy and never run
    # its checks, which is how this test could pass on the code it is about.
    monkeypatch.delitem(sys.modules, "skywave.channel_sim", raising=False)
    for k in ("SKYW_TXGAIN_CHAIN", "SIM_TX_CHAIN", "EQUAL_GAIN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TXGAIN", "1.19")
    env = _cell_env(tmp_path, monkeypatch, "loopback_txgain.txt", "1.638",
                    cell={"env": {"SIM_TX_CHAIN": "legacy",
                                  "SIM_ATTEN_SCHEDULE": "0:5,12:0"}})
    assert env["TXGAIN"] == "1.19" and env["SIM_TX_CHAIN"] == "legacy"
    rows = list(csv.DictReader(open(tmp_path / "row.csv")))
    # the row is written, and carries the schedule's hold value (the parser ran)
    assert len(rows) == 1 and float(rows[0]["atten_db"]) == 12.0


def test_the_runner_does_not_import_the_simulator():
    """sweep_runner must not import channel_sim: the module reads its settings
    from the importing process's environment, and refuses some."""
    import re
    src = open(sweep_runner.__file__).read()
    assert not re.search(r"^\s*(from skywave\.channel_sim import|from skywave import [^\n]*"
                         r"\bchannel_sim\b|import skywave\.channel_sim)", src, re.M)


# --------------------------------------------------- the launcher makes it a stop

def _real_sim_env(tmp_path, sock_dir, **extra):
    return dict(SIM_TRANSPORT="sock", SIM_SOCK_DIR=sock_dir,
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


def test_launcher_stops_on_the_simulators_refusal(tmp_path, sock_dir, monkeypatch, capsys):
    """A real simulator, started the way every adapter and direct driver starts
    it, with a legacy-style gain and no declaration: the launcher exits 3 and
    quotes the simulator, instead of returning a dead channel."""
    _clean_parent_env(monkeypatch)
    with pytest.raises(SystemExit) as ei:
        p = bench_pipes.launch_channel_sim(_real_sim_env(tmp_path, sock_dir, TXGAIN="1.638"))
        _kill(p)
    assert ei.value.code == 3
    out = capsys.readouterr().out
    assert "SIM_CONFIG FAIL:" in out and "SKYW_TXGAIN_CHAIN=rig" in out
    assert "TXGAIN=1.638" in out


def test_launcher_runs_a_declared_drive(tmp_path, sock_dir, monkeypatch):
    _clean_parent_env(monkeypatch)
    p = bench_pipes.launch_channel_sim(_real_sim_env(
        tmp_path, sock_dir, TXGAIN="1.638", SKYW_TXGAIN_CHAIN="rig"))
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
    # the in-process route cannot set the variable (Channel clears it): the
    # error names the field that does
    assert "gain_chain" in str(ei.value) and "rig" in str(ei.value)
    Channel(ChannelConfig(gain=1.638, gain_chain="rig"))
    # a declaration does not outlive the config that made it
    with pytest.raises(ChannelConfigError):
        Channel(ChannelConfig(gain=1.638))


def test_command_line_has_a_flag_for_it():
    from skywave import channel_cli
    from skywave.sim_knobs import KNOBS
    assert "SKYW_TXGAIN_CHAIN" in [k[0] for k in KNOBS]
    assert channel_cli.flag_name("SKYW_TXGAIN_CHAIN") == "--skyw-txgain-chain"
