"""The default transmit chain (RIG_GEN 9, 2026-12-17).

Since generation 9 a run that does not name a chain gets `rig`, the order of a
real SSB transmitter, EXCEPT an FM-port run (SIM_FM_PORT) and a compliance run
(SIM_COMPLIANCE), which keep the `legacy` chain: `rig` is the SSB power
amplifier model and refuses both.

The switch adds no new signal path, so no new digest is recorded here for it:

  * unset, sideband  == the bytes SIM_TX_CHAIN=rig gave before the switch
  * SIM_TX_CHAIN=legacy == the bytes an unset chain gave before the switch
  * unset, FM port   == unchanged
  * unset, compliance == unchanged

Every digest below was recorded on 0132b93, the last tree whose default was
`legacy` (numpy 2.4.6 / scipy 1.15.3), with tests/test_tx_chain_order.py's
drivers. The same note about BLAS and scipy builds applies as there.
"""
import importlib
import json
import os
import sys

import pytest

from conftest import _SIM_ENV
from test_tx_chain_order import digest_lockstep, digest_process, load_shipped

# name -> (env, driver)
SSB = {
    "shipped": ({"SIGMA": "300", "TXGAIN": "1.7", "SKYW_TXGAIN_CHAIN": "rig"}, "process"),
    "alc_vox_fade": ({"SIGMA": "300", "TXGAIN": "1.7", "SKYW_TXGAIN_CHAIN": "rig", "SIM_ALC_OVERSHOOT_DB": "3",
                      "SIM_HALF_DUPLEX": "1", "SIM_WATTERSON": "poor",
                      "SIM_FADE_DUR_S": "30"}, "process"),
    "lockstep_ptt": ({"SIGMA": "300", "TXGAIN": "1.7", "SKYW_TXGAIN_CHAIN": "rig", "SIM_HALF_DUPLEX": "1",
                      "SIM_PTT": "1", "SIM_ALC_OVERSHOOT_DB": "3"}, "lockstep"),
}
# recorded on 0132b93 with SIM_TX_CHAIN=rig
RIG_AT_0132B93 = {
    "shipped": "c343461e1bf3e9a7dedce4fac088fadf0be2f10d1e5342509d4b06fd2df99be1",
    "alc_vox_fade": "e0d5c43248f6b2f3b8f8cb11852f2ad98cff5fa93e4788ca910bb635a288bb24",
    "lockstep_ptt": "d5fa5530c2fc9a9a62c3f7b6cb71beecc037280b30d9304e3db404b2cd3a2d9b",
}
# recorded on 0132b93 with the chain unset (= legacy there)
LEGACY_AT_0132B93 = {
    "shipped": "443fff3a2de483b7c92b0ea9b75dfc9c87797bee9753624a77d401e66721cc5e",
    "alc_vox_fade": "3547c9ec2d20bd14cedad125bbe2286c7b17fd618b1c8faa9dca6e91892c54fc",
    "lockstep_ptt": "650cee47bd5bf4fa45a4d65ad272273c7e7567fedf63cece122435544f2b6396",
}
# runs that keep the legacy chain: name -> (env, driver, digest on 0132b93, chain unset)
KEEP_LEGACY = {
    "fm_micspk": ({"SIGMA": "300", "TXGAIN": "1.7", "SIM_FM_PORT": "micspk",
                   "SIM_HALF_DUPLEX": "1", "SIM_PTT": "1", "SIM_FM_CTCSS_HZ": "100"},
                  "lockstep",
                  "3cf446e0e9e5393d2ff7e4f05fd7ec01ff93cab613f00d58545f71d9e4efc9e0"),
    "fm_data9600_fade": ({"SIGMA": "300", "TXGAIN": "1.7", "SIM_FM_PORT": "data9600",
                          "SIM_FM_FADE": "ionos:30:1", "SIM_FM_NOISE_BW": "6000"},
                         "process",
                         "01ce6203e3c141ee92028c2d4243cd576bc53399504b37058d817bb20fbecc9e"),
    "compliance_poor": ({"SIGMA": "300", "TXGAIN": "1.7", "SIM_COMPLIANCE": "1",
                         "SIM_WATTERSON": "poor", "SIM_FADE_DUR_S": "30"}, "process",
                        "b23b6edf0a9ece796b89f7c18ccf9f556baae56071a36eef7c50ecd7526d6638"),
}


def _run(env, driver):
    cs = load_shipped(**env)
    out = digest_process(cs) if driver == "process" else digest_lockstep(cs)
    return cs, out[0], out[1]


# ------------------------------------------------------------- the rule itself
def test_the_rule():
    from skywave import txchain
    r = txchain.resolve_tx_chain
    assert txchain.DEFAULT_TX_CHAIN == "rig"
    assert r({}) == "rig"
    assert r({"SIM_TX_CHAIN": ""}) == "rig"            # empty names no chain
    assert r({"SIM_TX_CHAIN": "  "}) == "rig"
    assert r({"SIM_TX_CHAIN": " Legacy "}) == "legacy"
    assert r({"SIM_TX_CHAIN": "RIG"}) == "rig"
    # an FM-port run and a compliance run keep legacy when no chain is named
    assert r({"SIM_FM_PORT": "micspk"}) == "legacy"
    assert r({"SIM_FM_PORT": " Data9600 "}) == "legacy"
    assert r({"SIM_FM_PORT": "off"}) == "rig"
    assert r({"SIM_FM_PORT": ""}) == "rig"
    for on in ("1", "true", "milstd", " MILSTD "):
        assert r({"SIM_COMPLIANCE": on}) == "legacy", on
    for off in ("", "0", "no", "false"):
        assert r({"SIM_COMPLIANCE": off}) == "rig", off
    assert r({"SIM_FM_PORT": "micspk", "SIM_TX_CHAIN": ""}) == "legacy"
    # a named chain always wins; the simulator refuses the combinations it cannot run
    assert r({"SIM_FM_PORT": "micspk", "SIM_TX_CHAIN": "rig"}) == "rig"
    assert r({"SIM_COMPLIANCE": "1", "SIM_TX_CHAIN": "rig"}) == "rig"
    # an unknown name is passed through for the caller to refuse by name
    assert r({"SIM_TX_CHAIN": "tube"}) == "tube"
    assert txchain.chain_is_named({"SIM_TX_CHAIN": "legacy"})
    assert not txchain.chain_is_named({"SIM_TX_CHAIN": " "})
    assert not txchain.chain_is_named({})


@pytest.mark.parametrize("env", [
    {}, {"SIM_FM_PORT": "micspk"}, {"SIM_FM_PORT": "data9600"}, {"SIM_FM_PORT": "off"},
    {"SIM_COMPLIANCE": "1"}, {"SIM_COMPLIANCE": "milstd"}, {"SIM_COMPLIANCE": "0"},
    {"SIM_TX_CHAIN": ""}, {"SIM_TX_CHAIN": "legacy"}, {"SIM_TX_CHAIN": "rig"},
], ids=lambda e: ",".join(f"{k[4:]}={v}" for k, v in e.items()) or "unset")
def test_the_simulator_the_runner_and_the_config_agree(env):
    """One rule, four readers. A reader that resolved the chain its own way would
    have the runner calibrate (or demand a gain for) a chain the simulator does
    not run."""
    from skywave import channel_config, sweep_runner, txchain
    want = txchain.resolve_tx_chain(env)
    cs = load_shipped(**env)
    assert cs.TX_CHAIN == want
    assert sweep_runner.resolved_tx_chain(dict(env)) == want
    assert channel_config.ChannelConfig.from_env(dict(env)).tx_chain == want
    # the rule reads FM and compliance exactly as the simulator does
    assert txchain.fm_port_on(env) == (cs.FM_PORT != "off")
    assert txchain.compliance_on(env) == bool(cs.COMPLIANCE)


def test_shipped_default_is_rig():
    cs = load_shipped()
    assert cs.TX_CHAIN == "rig"
    from skywave.channel_config import ChannelConfig
    assert ChannelConfig().tx_chain == "rig"
    assert ChannelConfig().to_env()["SIM_TX_CHAIN"] == "rig"


# ------------------------------------------------ no new signal path: the bytes
@pytest.mark.parametrize("name", sorted(SSB))
@pytest.mark.parametrize("unset", [{}, {"SIM_TX_CHAIN": ""}], ids=["absent", "empty"])
def test_unset_sideband_run_is_the_old_rig_chain(name, unset):
    env, driver = SSB[name]
    cs, got, ab = _run(dict(env, **unset), driver)
    assert cs.TX_CHAIN == "rig" and ab.pa is not None
    assert got == RIG_AT_0132B93[name]


@pytest.mark.parametrize("name", sorted(SSB))
def test_named_rig_is_unchanged(name):
    env, driver = SSB[name]
    _cs, got, ab = _run(dict(env, SIM_TX_CHAIN="rig"), driver)
    assert ab.pa is not None and got == RIG_AT_0132B93[name]


@pytest.mark.parametrize("name", sorted(SSB))
def test_named_legacy_is_the_old_default(name):
    env, driver = SSB[name]
    cs, got, ab = _run(dict(env, SIM_TX_CHAIN="legacy"), driver)
    assert cs.TX_CHAIN == "legacy" and ab.pa is None
    assert got == LEGACY_AT_0132B93[name]


@pytest.mark.parametrize("name", sorted(KEEP_LEGACY))
@pytest.mark.parametrize("unset", [{}, {"SIM_TX_CHAIN": ""}, {"SIM_TX_CHAIN": "legacy"}],
                         ids=["absent", "empty", "legacy"])
def test_fm_and_compliance_runs_are_unchanged(name, unset):
    env, driver, want = KEEP_LEGACY[name]
    cs, got, ab = _run(dict(env, **unset), driver)
    assert cs.TX_CHAIN == "legacy" and ab.pa is None
    assert got == want


@pytest.mark.parametrize("name", sorted(KEEP_LEGACY))
def test_rig_named_with_fm_or_compliance_is_still_refused(name, capsys):
    env, _driver, _want = KEEP_LEGACY[name]
    cs = load_shipped(**dict(env, SIM_TX_CHAIN="rig"))
    assert cs.build_channel_effects() == 2
    err = capsys.readouterr().err
    assert "SIM_TX_CHAIN=rig" in err
    # the live FM path has no deviation limiter; the message must not claim one
    assert "limiter" not in err


def test_stats_name_the_chain_that_ran(tmp_path):
    from skywave import sweep_runner
    for env, want in (({}, "rig"), ({"SIM_FM_PORT": "data9600"}, "legacy"),
                      ({"SIM_TX_CHAIN": "legacy"}, "legacy")):
        cs = load_shipped(SIGMA="300", TXGAIN="1.7", SKYW_TXGAIN_CHAIN="rig", **env)
        from test_tx_chain_order import built_pair
        ab, _ba, _ptt = built_pair(cs)
        ab.stats_path = str(tmp_path / "s.json")
        ab.xin[:] = 1000
        ab.process()
        ab.write_stats()
        # the simulator writes the key only for a chain other than legacy, so an
        # FM run's stats file is unchanged; the runner's reader fills the rest in
        stats = json.load(open(ab.stats_path))
        assert sweep_runner.tx_chain_col(stats) == want, env
        assert ("tx_chain" in stats) == (want != "legacy")


def test_default_chain_refusal_says_how_to_get_the_old_chain(capsys):
    """SIM_PA_VSAT above full scale was accepted by the old default (the Rapp
    ceiling on audio samples). The rig chain refuses it; a run that named no
    chain has to be told which chain refused and how to keep the old one."""
    cs = load_shipped(SIM_PA_P="2", SIM_PA_VSAT="40000")
    assert cs.TX_CHAIN == "rig"
    assert cs.build_channel_effects() == 2
    err = capsys.readouterr().err
    assert "SIM_PA_VSAT" in err and "SIM_TX_CHAIN=legacy" in err
    cs = load_shipped(SIM_PA_P="2", SIM_PA_VSAT="40000", SIM_TX_CHAIN="legacy")
    assert not isinstance(cs.build_channel_effects(), int)


# ------------------------------------------------------------------ the runner
def test_runner_reads_the_chain_from_a_profile_then_the_rule(tmp_path, monkeypatch):
    from skywave import sweep_runner
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "leg.toml").write_text('[tx]\nchain = "legacy"\n')
    (tmp_path / "none.toml").write_text('[noise]\nsigma = 300\n')
    r = sweep_runner.resolved_tx_chain
    assert r({"SIM_PROFILE": "leg.toml"}) == "legacy"
    assert r({"SIM_PROFILE": "none.toml"}) == "rig"
    assert r({"SIM_PROFILE": "none.toml", "SIM_FM_PORT": "micspk"}) == "legacy"
    # a SIM_TX_CHAIN that is present wins over the profile, even when it is empty
    # (the simulator applies a profile with setdefault); empty then means the rule
    assert r({"SIM_PROFILE": "leg.toml", "SIM_TX_CHAIN": ""}) == "rig"
    assert r({"SIM_PROFILE": "leg.toml", "SIM_TX_CHAIN": "rig"}) == "rig"
    # a profile that cannot be read: the rule (the simulator refuses it itself)
    assert r({"SIM_PROFILE": "missing.toml"}) == "rig"
    assert r({"SIM_PROFILE": "missing.toml", "SIM_COMPLIANCE": "1"}) == "legacy"


def test_runner_gain_file_follows_the_default(tmp_path, monkeypatch):
    from skywave import sweep_runner
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    res = tmp_path / "results"
    assert sweep_runner.txgain_path("vara", {}) == str(res / "vara_txgain.rig.txt")
    assert sweep_runner.txgain_path("vara", {"SIM_TX_CHAIN": "legacy"}) == \
        str(res / "vara_txgain.txt")
    assert sweep_runner.txgain_path("vara_fm", {"SIM_FM_PORT": "micspk"}) == \
        str(res / "vara_fm_txgain.txt")
    assert sweep_runner.txgain_path("x", {"SIM_COMPLIANCE": "1"}) == \
        str(res / "x_txgain.txt")


def test_missing_gain_under_the_default_names_the_calibration(tmp_path, monkeypatch):
    """Under rig a missing gain file stops the run (never 1.0, never the legacy
    file). The message has to say what to run, and must not tell the user to set
    a chain they did not choose."""
    from skywave import sweep_runner
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "loopback_txgain.txt").write_text("1.5\n")   # legacy file only
    for k in ("TXGAIN", "EQUAL_GAIN", "SKYW_ALLOW_UNCALIBRATED", "SKYW_TXGAIN_CHAIN"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SystemExit) as ei:
        sweep_runner.modem_txgain("loopback", {})
    msg = str(ei.value)
    assert "loopback_txgain.rig.txt" in msg
    assert "--calibrate-pep-stressed loopback" in msg
    assert "SIM_TX_CHAIN=legacy" in msg                 # how to run the old chain instead
    assert "with SIM_TX_CHAIN=rig set" not in msg
    # the legacy chain still reads its own file
    assert sweep_runner.modem_txgain("loopback", {"SIM_TX_CHAIN": "legacy"}) == "1.5"
    # and an FM run still falls back to 1.0 with no file, as before
    assert sweep_runner.modem_txgain("nofile", {"SIM_FM_PORT": "micspk"}) == "1.0"


def test_pinned_txgain_under_the_default_needs_its_chain_named(tmp_path, monkeypatch):
    """Launchers exist that export the LEGACY calibration as TXGAIN. Under the
    new default that number would drive the rig chain; the runner refuses until
    the caller says which chain it was calibrated for."""
    from skywave import sweep_runner
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    monkeypatch.setenv("TXGAIN", "1.2274")
    monkeypatch.delenv("SKYW_TXGAIN_CHAIN", raising=False)
    monkeypatch.delenv("EQUAL_GAIN", raising=False)
    with pytest.raises(SystemExit) as ei:
        sweep_runner.require_txgain_or_die("vara", {})
    msg = str(ei.value)
    assert "SKYW_TXGAIN_CHAIN=rig" in msg and "SIM_TX_CHAIN=legacy" in msg
    sweep_runner.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "legacy"})   # as before
    sweep_runner.require_txgain_or_die("vara_fm", {"SIM_FM_PORT": "micspk"})
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    sweep_runner.require_txgain_or_die("vara", {})


# ---------------------------------------------------------------------- hfchan
def test_hfchan_default_is_the_rig_chain(tmp_path):
    import numpy as np
    from test_hfchan import _run as hf, _sha, _two_tone
    inp = tmp_path / "in.raw"
    _two_tone(inp, 20000.0)
    outs = {}
    for name, extra in (("unset", ()), ("rig", ("--tx-chain", "rig")),
                        ("legacy", ("--tx-chain", "legacy"))):
        outp = tmp_path / f"{name}.raw"
        stats = hf(inp, outp, "--No", "-25", "--seed", "3", *extra)
        outs[name] = (_sha(outp), stats)
    assert outs["unset"][0] == outs["rig"][0]
    assert outs["unset"][0] != outs["legacy"][0]
    assert "tx_chain: rig" in outs["unset"][1]
    assert np.fromfile(tmp_path / "unset.raw", dtype="<i2").size > 0


def test_hfchan_chainless_profile_runs_rig_and_a_profiles_chain_wins(tmp_path):
    """A profile that names no chain gets the default, as it does in the simulator
    (SIM_PROFILE). A profile's own `[tx] chain` still beats the default."""
    from test_hfchan import _run as hf, _sha, _two_tone
    inp = tmp_path / "in.raw"
    _two_tone(inp, 20000.0)
    none = tmp_path / "none.toml"
    none.write_text('[noise]\nsigma = 300\n')
    leg = tmp_path / "leg.toml"
    leg.write_text('[noise]\nsigma = 300\n[tx]\nchain = "legacy"\n')
    sha = {}
    for name, args in (("none", ("--profile", none)),
                       ("none_rig", ("--profile", none, "--tx-chain", "rig")),
                       ("none_legacy", ("--profile", none, "--tx-chain", "legacy")),
                       ("leg", ("--profile", leg))):
        outp = tmp_path / f"{name}.raw"
        hf(inp, outp, "--seed", "3", "--quiet", *args)
        sha[name] = _sha(outp)
    assert sha["none"] == sha["none_rig"] != sha["none_legacy"]
    assert sha["leg"] == sha["none_legacy"]


# ------------------------------------------------------------------ generation
def test_rig_gen_is_9():
    from skywave.rig_version import RIG_GEN
    assert RIG_GEN == 9


def test_old_records_without_a_chain_still_read_as_legacy():
    """A stats file or a row written before the chain was recorded ran legacy.
    That reading must not follow the default."""
    from skywave import sweep_runner
    assert sweep_runner.tx_chain_col({"gain": 1.0}) == "legacy"
    assert sweep_runner.tx_chain_col({}) == ""


# ===================================================== fourteenth review (Opus)
# Findings on 0132b93..b54bd08, each with the case that showed it.
def _spec_env(monkeypatch, tmp_path):
    from skywave import sweep_runner
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir(exist_ok=True)
    for k in ("TXGAIN", "EQUAL_GAIN", "SKYW_ALLOW_UNCALIBRATED", "SKYW_TXGAIN_CHAIN",
              "SIM_TX_CHAIN", "SIM_FM_PORT", "SIM_COMPLIANCE", "SIM_PROFILE",
              "SIM_TXGAIN_A", "SIM_TXGAIN_B"):
        monkeypatch.delenv(k, raising=False)
    return sweep_runner


def test_campaign_gate_checks_the_chains_the_cells_run(tmp_path, monkeypatch):
    """The start-up gate used to check the PROCESS environment's chain first. With
    rig the default, a spec whose every cell is an FM cell (or names legacy)
    was refused for want of a rig gain file no cell would read."""
    sr = _spec_env(monkeypatch, tmp_path)
    (tmp_path / "results" / "vara_txgain.txt").write_text("1.5\n")     # legacy file only
    fm = [{"sigma": 0, "env": {"SIM_FM_PORT": "micspk"}},
          {"sigma": 300, "env": {"SIM_FM_PORT": "data9600"}}]
    assert set(sr.require_txgain_for_cells("vara", fm)) == {"legacy"}
    named = [{"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}}]
    assert set(sr.require_txgain_for_cells("vara", named)) == {"legacy"}
    # a cell that inherits the default still needs the rig file
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_for_cells("vara", named + [{"sigma": 0}])
    assert "vara_txgain.rig.txt" in str(ei.value)
    (tmp_path / "results" / "vara_txgain.rig.txt").write_text("1.1\n")
    assert set(sr.require_txgain_for_cells("vara", named + [{"sigma": 0}])) == \
        {"legacy", "rig"}
    # a pinned TXGAIN: refused only if some cell runs a chain it is not declared for
    monkeypatch.setenv("TXGAIN", "1.5")
    sr.require_txgain_for_cells("vara", fm)
    with pytest.raises(SystemExit):
        sr.require_txgain_for_cells("vara", [{"sigma": 0}])


def test_calibration_hint_is_a_command_that_calibrates_that_chain(tmp_path, monkeypatch):
    """The calibration reads the SHELL's environment, never a spec's. The hint
    used to be worked out from the cell's environment: with the shell on legacy
    and a cell naming rig it gave a command that calibrated legacy."""
    sr = _spec_env(monkeypatch, tmp_path)
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")
    cell = dict(os.environ, SIM_TX_CHAIN="rig")
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara", cell)
    assert "`SIM_TX_CHAIN=rig skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)
    # shell with no chain named: the plain command calibrates rig
    monkeypatch.delenv("SIM_TX_CHAIN")
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara", dict(os.environ, SIM_TX_CHAIN="rig"))
    assert "`skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)
    # shell with an FM port (or compliance) on: rig cannot run there at all, so the
    # command has to switch it off; naming rig beside it is refused by the simulator
    # (fifteenth review: the first fold printed exactly that refused command)
    monkeypatch.setenv("SIM_FM_PORT", "micspk")
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara", {"SIM_FM_PORT": "off"})
    assert "`SIM_FM_PORT=off skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)
    monkeypatch.delenv("SIM_FM_PORT")
    monkeypatch.setenv("SIM_COMPLIANCE", "1")
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara", {"SIM_COMPLIANCE": "0"})
    assert "`SIM_COMPLIANCE= skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)
    monkeypatch.delenv("SIM_COMPLIANCE")
    # a profile in the shell that names legacy: rig has to be named over it
    (tmp_path / "leg.toml").write_text('[tx]\nchain = "legacy"\n')
    monkeypatch.setenv("SIM_PROFILE", "leg.toml")
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "rig"})
    assert "`SIM_TX_CHAIN=rig skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)
    monkeypatch.delenv("SIM_PROFILE")
    # the legacy chain gets its command too: from a default shell it must be named
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "legacy"})
    assert "`SIM_TX_CHAIN=legacy skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)
    with pytest.raises(SystemExit) as ei:                 # an FM cell from a default shell
        sr.require_txgain_or_die("vara", {"SIM_FM_PORT": "micspk"})
    assert "`SIM_TX_CHAIN=legacy skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")          # a legacy shell: the plain command
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara")
    assert "`skywave-sweep --calibrate-pep-stressed vara`" in str(ei.value)


def test_messages_say_where_the_chain_came_from(tmp_path, monkeypatch):
    sr = _spec_env(monkeypatch, tmp_path)
    (tmp_path / "rig.toml").write_text('[tx]\nchain = "rig"\n')
    assert sr.tx_chain_source({}) == ("rig", "default")
    assert sr.tx_chain_source({"SIM_TX_CHAIN": ""}) == ("rig", "default")
    assert sr.tx_chain_source({"SIM_TX_CHAIN": "rig"}) == ("rig", "named")
    assert sr.tx_chain_source({"SIM_PROFILE": "rig.toml"}) == ("rig", "profile")
    assert sr.tx_chain_source({"SIM_FM_PORT": "micspk"}) == ("legacy", "default")
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_or_die("vara", {"SIM_PROFILE": "rig.toml"})
    msg = str(ei.value)
    assert "rig.toml" in msg and "the default when no" not in msg


def test_default_chain_run_will_not_extend_a_corpus_from_before_the_switch(tmp_path, monkeypatch):
    """A campaign resumed with its old command line would append rig rows after
    its legacy rows. The rows would be labelled correctly and the corpus would be
    mixed without a word. Refused unless the chain is named."""
    sr = _spec_env(monkeypatch, tmp_path)
    import csv
    from skywave.results_schema import COLUMNS
    out = tmp_path / "old.csv"
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, COLUMNS)
        w.writeheader()
        w.writerow(dict.fromkeys(COLUMNS, "") | {"modem": "vara", "rig_gen": "8",
                                                 "tx_chain": "legacy", "status": "ok"})
    unnamed = [{"sigma": 0}]
    with pytest.raises(SystemExit) as ei:
        sr.refuse_default_chain_on_older_corpus(str(out), unnamed)
    msg = str(ei.value)
    assert "old.csv" in msg and "SIM_TX_CHAIN=legacy" in msg and "SIM_TX_CHAIN=rig" in msg
    # naming the chain, either one, is the caller's word: allowed
    sr.refuse_default_chain_on_older_corpus(str(out), [{"sigma": 0, "env": {"SIM_TX_CHAIN": "rig"}}])
    sr.refuse_default_chain_on_older_corpus(str(out), [{"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}}])
    # an FM cell resolves to legacy by the rule: the same instrument as the old rows
    sr.refuse_default_chain_on_older_corpus(str(out), [{"sigma": 0, "env": {"SIM_FM_PORT": "micspk"}}])
    # a corpus of this generation, a new file and an empty file are not refused
    new = tmp_path / "new.csv"
    with open(new, "w", newline="") as f:
        w = csv.DictWriter(f, COLUMNS)
        w.writeheader()
        w.writerow(dict.fromkeys(COLUMNS, "") | {"modem": "vara", "rig_gen": "9",
                                                 "tx_chain": "rig", "status": "ok"})
    sr.refuse_default_chain_on_older_corpus(str(new), unnamed)
    sr.refuse_default_chain_on_older_corpus(str(tmp_path / "absent.csv"), unnamed)
    (tmp_path / "empty.csv").write_text("")
    sr.refuse_default_chain_on_older_corpus(str(tmp_path / "empty.csv"), unnamed)


def test_per_station_gain_on_a_rig_cell_must_name_its_chain(tmp_path, monkeypatch):
    """SIM_TXGAIN_A / SIM_TXGAIN_B replace TXGAIN for one station in the simulator.
    They are absolute drives, calibrated for one chain like a pinned TXGAIN, and
    the runner never looked at them: an asymmetric spec written for legacy drove
    rig with its legacy number."""
    sr = _spec_env(monkeypatch, tmp_path)
    (tmp_path / "results" / "vara_txgain.rig.txt").write_text("1.1\n")
    (tmp_path / "results" / "vara_txgain.txt").write_text("1.5\n")
    (tmp_path / "qrp.toml").write_text('[reverse]\ndrive = 0.6\n')
    for env in ({"SIM_TXGAIN_B": "0.6"}, {"SIM_TXGAIN_A": "1.2", "SIM_TX_CHAIN": "rig"},
                {"SIM_PROFILE": "qrp.toml"}):
        with pytest.raises(SystemExit) as ei:
            sr.require_txgain_or_die("vara", env)
        assert "SKYW_TXGAIN_CHAIN=rig" in str(ei.value), env
        assert "SIM_TXGAIN_" in str(ei.value) or "[reverse] drive" in str(ei.value)
    sr.require_txgain_or_die("vara", {"SIM_TXGAIN_B": ""})            # empty = not set
    sr.require_txgain_or_die("vara", {"SIM_TXGAIN_B": "0.6", "SIM_TX_CHAIN": "legacy"})
    sr.require_txgain_or_die("vara", {"SIM_TXGAIN_B": "0.6", "SIM_FM_PORT": "micspk"})
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    sr.require_txgain_or_die("vara", {"SIM_TXGAIN_B": "0.6"})
    sr.require_txgain_or_die("vara", {"SIM_PROFILE": "qrp.toml"})


@pytest.mark.parametrize("env, knob", [
    ({"SIM_FM_PORT": "micspk", "SIM_ALC_LOOP": "ideal"}, "SIM_ALC_LOOP"),
    ({"SIM_COMPLIANCE": "1", "SIM_PA_SIDEBAND": "ssb"}, "SIM_PA_SIDEBAND"),
])
def test_fm_and_compliance_refusals_do_not_advise_the_refused_chain(env, knob, capsys):
    """An FM-port or compliance run cannot take SIM_TX_CHAIN=rig, so a refusal of
    a rig-only knob there must not tell the user to set it."""
    cs = load_shipped(**env)
    assert cs.build_channel_effects() == 2
    err = capsys.readouterr().err
    assert knob in err and "set SIM_TX_CHAIN=rig" not in err and "unset" in err


def test_hfchan_empty_profile_chain_names_no_chain(tmp_path):
    """`[tx] chain = ""` names no chain: the default, as in the simulator."""
    from test_hfchan import _run as hf, _sha, _two_tone
    inp = tmp_path / "in.raw"
    _two_tone(inp, 20000.0)
    (tmp_path / "e.toml").write_text('[noise]\nsigma = 300\n[tx]\nchain = ""\n')
    (tmp_path / "n.toml").write_text('[noise]\nsigma = 300\n')
    hf(inp, tmp_path / "e.raw", "--profile", tmp_path / "e.toml", "--seed", "3", "--quiet")
    hf(inp, tmp_path / "n.raw", "--profile", tmp_path / "n.toml", "--seed", "3", "--quiet")
    assert _sha(tmp_path / "e.raw") == _sha(tmp_path / "n.raw")


def test_campaign_start_line_names_each_chain_and_its_source(tmp_path, monkeypatch):
    """A spec arm labelled "legacy" that sets no chain runs rig since RIG_GEN 9.
    The start of the run says which chain each group of cells resolved to and
    why, so that is visible before the first row."""
    sr = _spec_env(monkeypatch, tmp_path)
    cells = [{"sigma": 0, "label": "clean-legacy"}, {"sigma": 300},
             {"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}},
             {"sigma": 0, "env": {"SIM_FM_PORT": "micspk"}}]
    lines = sr.tx_chain_summary(cells)
    text = "\n".join(lines)
    assert "rig" in text and "2 cell" in text and "no SIM_TX_CHAIN named" in text
    assert "legacy" in text and "named" in text and "FM port" in text
    # the old-spec hazard itself: a label that names the chain the cell does not run
    warned = [ln for ln in lines if "WARNING" in ln]
    assert len(warned) == 1 and "clean-legacy" in warned[0] and "rig" in warned[0]
    assert not [ln for ln in sr.tx_chain_summary([{"sigma": 0, "label": "trigger-original"}])
                if "WARNING" in ln]


# ====================================================== fifteenth review (Opus)
# A narrow read of b54bd08..7c2c1b9, the fold above.
def _corpus(path, rows):
    import csv
    from skywave.results_schema import COLUMNS
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow(dict.fromkeys(COLUMNS, "") | {"modem": "vara", "status": "ok"} | r)
    return str(path)


def test_older_corpus_check_reads_the_chain_the_rows_ran(tmp_path, monkeypatch):
    """The first version looked at rig_gen alone. It refused a gen-8 corpus whose
    rows had NAMED rig, refused on a truncated last row and on rig_gen written as
    9.0, and crashed on a file that is not UTF-8."""
    sr = _spec_env(monkeypatch, tmp_path)
    unnamed = [{"sigma": 0}]
    refuse = sr.refuse_default_chain_on_older_corpus
    # gen-8 rows that named rig: the resumed run continues the same chain
    assert refuse(_corpus(tmp_path / "g8rig.csv", [{"rig_gen": "8", "tx_chain": "rig"}]),
                  unnamed) == []
    # gen-8 legacy rows, and rows from before the column existed: refused
    for rows in ([{"rig_gen": "8", "tx_chain": "legacy"}],
                 [{"rig_gen": "8.0", "tx_chain": "legacy"}]):
        with pytest.raises(SystemExit):
            refuse(_corpus(tmp_path / "old.csv", rows), unnamed)
    # a generation-9 corpus, with rig_gen as a float string and a cut-short last row
    p = _corpus(tmp_path / "g9.csv", [{"rig_gen": "9.0", "tx_chain": "rig"}])
    with open(p, "a") as f:
        f.write("vara,sw,0")                                  # a killed campaign's last line
    assert refuse(p, unnamed) == []
    # bytes that are not UTF-8: a refusal or a pass, never a traceback
    with open(p, "ab") as f:
        f.write(b"\n\xff\xfe broken\n")
    assert refuse(p, unnamed) == []
    # a header and nothing else
    assert refuse(_corpus(tmp_path / "hdr.csv", []), unnamed) == []


def test_default_rig_cell_after_only_legacy_rows_is_announced(tmp_path, monkeypatch):
    """A generation-9 corpus that holds only legacy rows (legacy was named, or
    they are FM rows) and a resumed run that names no chain: not the generation
    boundary, so not refused, but said out loud."""
    sr = _spec_env(monkeypatch, tmp_path)
    p = _corpus(tmp_path / "g9leg.csv", [{"rig_gen": "9", "tx_chain": "legacy"}])
    notes = sr.refuse_default_chain_on_older_corpus(p, [{"sigma": 0}])
    assert len(notes) == 1 and "WARNING" in notes[0] and "legacy" in notes[0]
    # once the corpus holds rig rows too, it is a mixed corpus by design: silent
    p = _corpus(tmp_path / "g9mix.csv", [{"rig_gen": "9", "tx_chain": "legacy"},
                                         {"rig_gen": "9", "tx_chain": "rig"}])
    assert sr.refuse_default_chain_on_older_corpus(p, [{"sigma": 0}]) == []


def test_station_drive_declaration_is_checked_both_ways(tmp_path, monkeypatch):
    """A per-station drive declared for rig must not drive a legacy cell either,
    as a pinned TXGAIN may not. And a drive on the SECOND cell of a chain is
    caught at the gate, not at that cell."""
    sr = _spec_env(monkeypatch, tmp_path)
    (tmp_path / "results" / "vara_txgain.rig.txt").write_text("1.1\n")
    (tmp_path / "results" / "vara_txgain.txt").write_text("1.5\n")
    monkeypatch.setenv("SIM_TXGAIN_B", "0.3")
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    sr.require_txgain_for_cells("vara", [{"sigma": 0}])
    legacy = {"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}}
    for cells in ([legacy], [{"sigma": 0}, legacy]):
        with pytest.raises(SystemExit) as ei:
            sr.require_txgain_for_cells("vara", cells)
        assert "SIM_TXGAIN_B" in str(ei.value) and "SKYW_TXGAIN_CHAIN" in str(ei.value)
    # no declaration at all: legacy takes a station drive as it always did
    monkeypatch.delenv("SKYW_TXGAIN_CHAIN")
    sr.require_txgain_for_cells("vara", [legacy])
    monkeypatch.delenv("SIM_TXGAIN_B")
    with pytest.raises(SystemExit):                     # the second rig cell carries it
        sr.require_txgain_for_cells(
            "vara", [{"sigma": 0}, {"sigma": 300, "env": {"SIM_TXGAIN_A": "0.5"}}])


@pytest.mark.parametrize("chain", ["rig", "legacy"])
def test_calibration_refuses_a_per_station_drive(tmp_path, monkeypatch, chain, capsys):
    """The calibration measures both stations at TXGAIN=1.0 and takes the larger
    peak. A per-station drive left in the shell (or a profile's [reverse] drive)
    scales one station, and the gain written for every later campaign with it."""
    sr = _spec_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sr, "between_cell_cleanup", lambda: None)
    ran = []
    monkeypatch.setattr(sr.sp, "run", lambda *a, **k: ran.append(a) or
                        type("P", (), {"returncode": 0})())
    monkeypatch.setenv("SIM_TX_CHAIN", chain)
    monkeypatch.setenv("SIM_TXGAIN_B", "2")
    assert sr.calibrate_pep("vara", conditions=sr.STRESS_LADDER) == 2
    assert not ran, "no modem may run"
    out = capsys.readouterr()
    assert "SIM_TXGAIN_B" in out.out + out.err
    assert not list((tmp_path / "results").glob("vara_txgain*"))
    monkeypatch.delenv("SIM_TXGAIN_B")
    (tmp_path / "qrp.toml").write_text('[reverse]\ndrive = 0.6\n')
    monkeypatch.setenv("SIM_PROFILE", "qrp.toml")
    assert sr.calibrate_pep("vara", conditions=sr.STRESS_LADDER) == 2
    assert not ran


def test_label_warning_is_only_for_a_legacy_label_on_a_default_rig_cell(tmp_path, monkeypatch):
    """`rig` is also the word for the radio: rig_cal, rig-bpf-narrow, legacy-vs-rig."""
    sr = _spec_env(monkeypatch, tmp_path)

    def warns(cell):
        return [ln for ln in sr.tx_chain_summary([cell]) if "WARNING" in ln]
    assert warns({"sigma": 0, "label": "clean-legacy"})
    assert warns({"sigma": 0, "label": "LEGACY_poor"})
    assert not warns({"sigma": 0, "label": "legacy-vs-rig"})
    assert not warns({"sigma": 0, "label": "rig_cal", "env": {"SIM_TX_CHAIN": "legacy"}})
    assert not warns({"sigma": 0, "label": "rig-bpf-narrow", "env": {"SIM_FM_PORT": "micspk"}})
    assert not warns({"sigma": 0, "label": "legacy", "env": {"SIM_TX_CHAIN": "rig"}})  # named
    assert not warns({"sigma": 0, "label": None}) and not warns({"sigma": 0, "label": 7})
    assert not warns({"sigma": 0, "env": None})


def test_main_refuses_the_older_corpus_before_it_writes_anything(tmp_path, monkeypatch, capsys):
    """The wiring in main(): the gate, the corpus check and the start lines."""
    from test_sweep_spec import _write_spec
    sr = _spec_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sr, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sr, "between_cell_cleanup", lambda: None)
    monkeypatch.setattr(sr, "run_cell", lambda *a, **k: None)
    monkeypatch.setattr(sr.time, "sleep", lambda s: None)
    (tmp_path / "results" / "loopback_txgain.rig.txt").write_text("1.2\n")
    spec = _write_spec(tmp_path, [{"sigma": 0, "payload": 512, "reps": 1,
                                   "label": "clean-legacy"}])
    old = _corpus(tmp_path / "old.csv", [{"rig_gen": "8", "tx_chain": "legacy"}])
    before = open(old, "rb").read()
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, old, "t"])
    with pytest.raises(SystemExit) as ei:
        sr.main()
    assert "generation 8" in str(ei.value)
    assert open(old, "rb").read() == before
    assert not os.path.exists(old + ".manifest.json")
    fresh = str(tmp_path / "fresh.csv")
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, fresh, "t"])
    sr.main()
    out = capsys.readouterr().out
    assert "transmit chain rig for 1 cell(s)" in out and "WARNING cell 0" in out


def test_needs_rig_wording(capsys):
    cs = load_shipped(SIM_COMPLIANCE="1", SIM_PA_SIDEBAND="ssb")
    assert cs.build_channel_effects() == 2
    assert "this is a SIM_COMPLIANCE run" in capsys.readouterr().err


# ====================================================== sixteenth review (Opus)
# The last narrow read, 096cfc0..ac4b01d. Must-fix items only.
def _corpus_without(path, drop, rows):
    """A corpus whose HEADER lacks the columns in `drop` (a file started before
    they existed)."""
    import csv
    from skywave.results_schema import COLUMNS
    cols = [c for c in COLUMNS if c not in drop]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        for r in rows:
            w.writerow(dict.fromkeys(cols, "") | {"modem": "vara", "status": "ok"} | r)
    return str(path)


def test_blank_chain_in_a_file_with_the_column_is_a_row_that_never_ran(tmp_path, monkeypatch):
    """The column and the rule "blank = the row never reached the simulator" came
    in together, during generation 8. So a blank chain means legacy only in a file
    whose header has no tx_chain column. Read as legacy everywhere, one failed row
    in a generation-8 rig corpus refused the resume and advised SIM_TX_CHAIN=legacy,
    which would have appended legacy rows to a rig corpus."""
    sr = _spec_env(monkeypatch, tmp_path)
    unnamed = [{"sigma": 0}]
    refuse = sr.refuse_default_chain_on_older_corpus
    p = _corpus(tmp_path / "g8.csv", [{"rig_gen": "8", "tx_chain": "rig"},
                                      {"rig_gen": "8", "tx_chain": "", "status": "fail_connect"},
                                      {"rig_gen": "8", "tx_chain": "rig"}])
    assert refuse(p, unnamed) == []
    # and a failed row does not hide the legacy-only warning on a generation-9 file
    p = _corpus(tmp_path / "g9.csv", [{"rig_gen": "9", "tx_chain": "legacy"},
                                      {"rig_gen": "9", "tx_chain": ""}])
    assert len(refuse(p, unnamed)) == 1
    # a file from before the column: every row ran legacy
    p = _corpus_without(tmp_path / "pre.csv", {"tx_chain"}, [{"rig_gen": "7"}])
    with pytest.raises(SystemExit) as ei:
        refuse(p, unnamed)
    msg = str(ei.value)
    # naming rig cannot work on such a file (open_corpus refuses it for want of
    # the column), so the message must not offer it
    assert "SIM_TX_CHAIN=legacy" in msg and "new file" in msg
    assert "SIM_TX_CHAIN=rig" not in msg and "tx_chain column tells" not in msg
    # a value that is not a finite number is not a traceback
    p = _corpus(tmp_path / "inf.csv", [{"rig_gen": "inf", "tx_chain": "rig"},
                                       {"rig_gen": "nan", "tx_chain": "rig"}])
    assert refuse(p, unnamed) == []


def test_calibration_command_clears_a_shell_station_drive(tmp_path, monkeypatch):
    """The calibration refuses to run with a per-station drive in force, so the
    command printed for a shell that has one must switch it off, or it is a
    command that does nothing."""
    sr = _spec_env(monkeypatch, tmp_path)
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")
    monkeypatch.setenv("SIM_TXGAIN_A", "0.4")
    assert sr.calibration_command("vara", "legacy") == \
        "SIM_TXGAIN_A= skywave-sweep --calibrate-pep-stressed vara"
    monkeypatch.delenv("SIM_TXGAIN_A")
    (tmp_path / "qrp.toml").write_text('[reverse]\ndrive = 0.6\n')
    monkeypatch.setenv("SIM_PROFILE", "qrp.toml")
    assert sr.calibration_command("vara", "rig") == \
        "SIM_TXGAIN_B= SIM_TX_CHAIN=rig skywave-sweep --calibrate-pep-stressed vara"
    # and with those assignments applied, the calibration's own gate is satisfied
    assert sr._station_gains(dict(os.environ, SIM_TXGAIN_B="")) == []


def test_a_cells_own_station_drive_is_chosen_for_that_cells_chain(tmp_path, monkeypatch):
    """A spec with a rig cell and an FM cell, each with its own per-station drive
    in its `env`, and SKYW_TXGAIN_CHAIN=rig in the shell for the rig cell (it cannot
    go in a cell's `env`, which takes SIM_* keys only). The legacy-side rule is
    about a drive INHERITED from the shell; one the cell sets itself is its own."""
    sr = _spec_env(monkeypatch, tmp_path)
    (tmp_path / "results" / "vara_txgain.rig.txt").write_text("1.1\n")
    (tmp_path / "results" / "vara_txgain.txt").write_text("1.5\n")
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    cells = [{"sigma": 0, "env": {"SIM_TXGAIN_B": "0.3"}},
             {"sigma": 0, "env": {"SIM_FM_PORT": "micspk", "SIM_TXGAIN_B": "0.8"}}]
    assert set(sr.require_txgain_for_cells("vara", cells)) == {"rig", "legacy"}
    # inherited from the shell: still refused, and the remedy offered is possible
    monkeypatch.setenv("SIM_TXGAIN_B", "0.3")
    fm = {"sigma": 0, "env": {"SIM_FM_PORT": "micspk"}}
    with pytest.raises(SystemExit) as ei:
        sr.require_txgain_for_cells("vara", [fm])
    assert "SKYW_TXGAIN_CHAIN" not in str(ei.value).split("declared for")[0]
    # the remedy: the cell blanks or replaces the drive in its own env
    sr.require_txgain_for_cells("vara", [{"sigma": 0, "env": {"SIM_FM_PORT": "micspk",
                                                              "SIM_TXGAIN_B": ""}}])
    sr.require_txgain_for_cells("vara", [{"sigma": 0, "env": {"SIM_FM_PORT": "micspk",
                                                              "SIM_TXGAIN_B": "0.8"}}])


def test_main_prints_the_corpus_warning(tmp_path, monkeypatch, capsys):
    from test_sweep_spec import _write_spec
    sr = _spec_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sr, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sr, "between_cell_cleanup", lambda: None)
    monkeypatch.setattr(sr, "run_cell", lambda *a, **k: None)
    monkeypatch.setattr(sr.time, "sleep", lambda s: None)
    (tmp_path / "results" / "loopback_txgain.rig.txt").write_text("1.2\n")
    spec = _write_spec(tmp_path, [{"sigma": 0, "payload": 512, "reps": 1}])
    out = _corpus(tmp_path / "g9leg.csv", [{"rig_gen": "9", "tx_chain": "legacy"}])
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, out, "t"])
    sr.main()
    assert "holds only legacy-chain rows" in capsys.readouterr().out
