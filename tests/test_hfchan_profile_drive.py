"""hfchan refuses a PROFILE's drive on the rig chain unless it is declared.

channel_sim refuses a drive that is not declared for its transmit chain
(tests/test_sim_gain_order_guard.py). hfchan reads the same profiles, maps a
profile's `[tx] drive` to its --gain, and runs the rig chain by default, so a
profile the simulator refused still ran in hfchan with nothing said.

Owner ruling 2026-12-20 (option 3): check the profile route only.
  * A drive that comes from a profile is a stored number, chosen for one chain.
    On the rig chain it needs `--drive-chain rig`.
  * A --gain typed on the command line is taken as it is: hfchan is a drop-in
    for codec2's `ch`, --gain is ch's flag, and a typed gain is a choice made
    for that file.

Run:  cd skywave && python3 -m pytest tests/test_hfchan_profile_drive.py -q
"""
import hashlib

import numpy as np
import pytest

from test_hfchan import _run, _tone


def _setup(tmp_path, tx_lines):
    inp = tmp_path / "in.raw"
    _tone(inp, amp=6000.0, secs=0.5)
    prof = tmp_path / "p.toml"
    prof.write_text("[tx]\n" + tx_lines)
    return inp, prof


def _out(tmp_path, name, inp, *args):
    outp = tmp_path / name
    _run(inp, outp, "--sigma", "0", "--quiet", *args)
    return hashlib.sha256(outp.read_bytes()).hexdigest()


def _refused(tmp_path, inp, *args):
    with pytest.raises(SystemExit) as e:
        _run(inp, tmp_path / "refused.raw", "--sigma", "0", "--quiet", *args)
    return str(e.value)


def test_a_profile_drive_on_the_default_chain_is_refused(tmp_path):
    inp, prof = _setup(tmp_path, "drive = 1.5\n")
    said = _refused(tmp_path, inp, "--profile", prof)
    assert said.startswith("hfchan:") and "[tx] drive" in said and "1.5" in said
    # every way out is named, and the chain is said to be the default
    assert "--drive-chain rig" in said and "--tx-chain legacy" in said
    assert "--gain" in said and "default" in said


def test_a_profile_that_names_rig_is_refused_too(tmp_path):
    inp, prof = _setup(tmp_path, 'chain = "rig"\ndrive = 1.5\n')
    said = _refused(tmp_path, inp, "--profile", prof)
    assert "--drive-chain rig" in said
    said = _refused(tmp_path, inp, "--profile", prof, "--tx-chain", "rig")
    assert "--drive-chain rig" in said


def test_declared_it_runs_and_is_the_same_as_typing_the_gain(tmp_path):
    inp, prof = _setup(tmp_path, "drive = 1.5\n")
    declared = _out(tmp_path, "a.raw", inp, "--profile", prof, "--drive-chain", "rig")
    typed = _out(tmp_path, "b.raw", inp, "--gain", "1.5")
    assert declared == typed
    assert declared != _out(tmp_path, "c.raw", inp)          # and the drive did act


def test_a_declaration_for_legacy_does_not_cover_rig(tmp_path):
    inp, prof = _setup(tmp_path, "drive = 1.5\n")
    said = _refused(tmp_path, inp, "--profile", prof, "--drive-chain", "legacy")
    assert "--drive-chain rig" in said


def test_legacy_takes_a_profile_drive_as_it_always_did(tmp_path):
    inp, prof = _setup(tmp_path, "drive = 1.5\n")
    named = _out(tmp_path, "a.raw", inp, "--profile", prof, "--tx-chain", "legacy")
    assert named == _out(tmp_path, "b.raw", inp, "--tx-chain", "legacy", "--gain", "1.5")
    # a profile that names legacy itself
    inp, prof = _setup(tmp_path, 'chain = "legacy"\ndrive = 1.5\n')
    assert _out(tmp_path, "c.raw", inp, "--profile", prof) == named
    # the rule is one-way: a declaration for rig does not stop a legacy run
    assert _out(tmp_path, "d.raw", inp, "--profile", prof, "--drive-chain", "rig") == named


@pytest.mark.parametrize("gain_args", [("--gain", "1.5"), ("--gain=1.5",),
                                       ("--gain", "2.25"), ("--gain", "1")])
def test_a_typed_gain_is_taken_as_it_is(tmp_path, gain_args):
    """Typed over a profile that carries a drive: the typed gain wins, as any
    flag wins over a profile, and it needs no declaration."""
    inp, prof = _setup(tmp_path, "drive = 1.5\n")
    over = _out(tmp_path, "a.raw", inp, "--profile", prof, *gain_args)
    assert over == _out(tmp_path, "b.raw", inp, *gain_args)


def test_a_typed_gain_with_no_profile_is_unchanged(tmp_path):
    """The `ch`-style command line: --gain and nothing else. Never refused."""
    inp, _ = _setup(tmp_path, "")
    assert _out(tmp_path, "a.raw", inp, "--gain", "3.0") != _out(tmp_path, "b.raw", inp)


@pytest.mark.parametrize("drive", ["1", "1.0", "1.0000"])
def test_a_unity_profile_drive_needs_no_declaration(tmp_path, drive):
    inp, prof = _setup(tmp_path, f"drive = {drive}\n")
    assert _out(tmp_path, "a.raw", inp, "--profile", prof) == _out(tmp_path, "b.raw", inp)


def test_a_profile_without_a_drive_is_unchanged(tmp_path):
    inp, prof = _setup(tmp_path, "pa_rapp_p = 2\n")
    _out(tmp_path, "a.raw", inp, "--profile", prof)
    _out(tmp_path, "b.raw", inp, "--profile", prof, "--drive-chain", "rig")   # harmless


def test_the_declaration_is_a_known_chain(tmp_path):
    inp, prof = _setup(tmp_path, "drive = 1.5\n")
    with pytest.raises(SystemExit):
        _run(inp, tmp_path / "o.raw", "--profile", prof, "--drive-chain", "tube")


def test_the_simulator_and_hfchan_agree_about_the_same_profile(tmp_path):
    """One profile, two readers: both refuse it undeclared, both take it declared."""
    from test_sim_gain_order_guard import _load_bare
    inp, prof = _setup(tmp_path, "drive = 1.5\n")
    with pytest.raises(SystemExit) as e:
        _load_bare(SIM_PROFILE=str(prof))
    assert e.value.code == 3
    _refused(tmp_path, inp, "--profile", prof)
    assert _load_bare(SIM_PROFILE=str(prof), SKYW_TXGAIN_CHAIN="rig").GAIN == 1.5
    _out(tmp_path, "ok.raw", inp, "--profile", prof, "--drive-chain", "rig")


def test_the_shipped_profiles_run(tmp_path):
    inp, _ = _setup(tmp_path, "")
    for name in ("clean", "poor"):
        _out(tmp_path, f"{name}.raw", inp, "--profile", name)
