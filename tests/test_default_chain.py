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

import pytest

from conftest import _SIM_ENV
from test_tx_chain_order import digest_lockstep, digest_process, load_shipped

# name -> (env, driver)
SSB = {
    "shipped": ({"SIGMA": "300", "TXGAIN": "1.7"}, "process"),
    "alc_vox_fade": ({"SIGMA": "300", "TXGAIN": "1.7", "SIM_ALC_OVERSHOOT_DB": "3",
                      "SIM_HALF_DUPLEX": "1", "SIM_WATTERSON": "poor",
                      "SIM_FADE_DUR_S": "30"}, "process"),
    "lockstep_ptt": ({"SIGMA": "300", "TXGAIN": "1.7", "SIM_HALF_DUPLEX": "1",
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
        cs = load_shipped(SIGMA="300", TXGAIN="1.7", **env)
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
