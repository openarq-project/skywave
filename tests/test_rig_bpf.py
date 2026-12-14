"""Rig SSB passband filter pins (RigBPF): response correctness + block continuity."""
import numpy as np
import pytest
from scipy.signal import sosfilt, sosfreqz

from conftest import load_sim, make_link, feed, interleave


def test_blockwise_equals_oneshot():
    """State must carry across blocks: chunked filtering == whole-signal filtering."""
    cs = load_sim(SIM_RIG_BPF="default")
    bpf = cs.RigBPF(300.0, 2700.0, 6, cs.FS)
    rng = np.random.default_rng(8)
    x = rng.standard_normal(48000)
    y_chunks = np.concatenate([bpf.process(x[k:k + 1024]) for k in range(0, len(x), 1024)])
    zi = np.zeros((bpf.sos.shape[0], 2))
    y_full, _ = sosfilt(bpf.sos, x, zi=zi)
    assert np.allclose(y_chunks, y_full, atol=1e-9)


@pytest.mark.parametrize("freq", [1000.0, 1500.0, 2400.0, 100.0, 3500.0])
def test_tone_gains_match_designed_response(freq):
    """Measured steady-state tone gain == the designed Butterworth magnitude."""
    cs = load_sim(SIM_RIG_BPF="default")
    bpf = cs.RigBPF(300.0, 2700.0, 6, cs.FS)
    n = np.arange(48000)
    x = np.sin(2 * np.pi * freq * n / cs.FS)
    y = bpf.process(x)
    meas = np.sqrt(np.mean(y[24000:] ** 2)) / np.sqrt(0.5)   # skip transient
    w, h = sosfreqz(bpf.sos, worN=[freq], fs=cs.FS)
    want = float(np.abs(h[0]))
    assert meas == pytest.approx(want, abs=max(0.02, 0.05 * want)), (
        f"{freq} Hz: measured {meas:.4f} vs designed {want:.4f}")


def test_end_to_end_link_band_limits():
    """With the rig profile on, an out-of-band carrier must not survive the link."""
    cs = load_sim(SIM_RIG_BPF="default")
    band = cs._resolve_rig_band()
    assert band == (300.0, 2700.0)
    rig_tx = cs.RigBPF(*band, cs.RIG_ORDER, cs.FS)
    rig_rx = cs.RigBPF(*band, cs.RIG_ORDER, cs.FS)
    link = make_link(cs, rig_tx=rig_tx, rig_rx=rig_rx)
    n_blocks = 40
    inband = outband = 0.0
    for k in range(n_blocks):
        n = np.arange(cs.BLOCK) + k * cs.BLOCK
        mono = 5000 * np.sin(2 * np.pi * 1000 * n / cs.FS)
        y = feed(link, interleave(cs, mono))[0::cs.NCH].astype(float)
        if k >= 4:
            inband += float(np.dot(y, y))
    link2 = make_link(cs, rig_tx=cs.RigBPF(*band, cs.RIG_ORDER, cs.FS),
                      rig_rx=cs.RigBPF(*band, cs.RIG_ORDER, cs.FS))
    for k in range(n_blocks):
        n = np.arange(cs.BLOCK) + k * cs.BLOCK
        mono = 5000 * np.sin(2 * np.pi * 3600 * n / cs.FS)
        y = feed(link2, interleave(cs, mono))[0::cs.NCH].astype(float)
        if k >= 4:
            outband += float(np.dot(y, y))
    assert inband > 100 * outband, "3.6 kHz must be crushed vs 1 kHz through TX+RX filters"


# ---- an unknown passband must not mean "no filter" (2026-12-14) ----------------
def test_unknown_rig_bpf_preset_refuses_to_start(capsys):
    """SIM_RIG_BPF=voice (or any typo) used to resolve to no filter at all, with a
    banner reading rig_bpf=off: a run that believed it had the rig passband ran
    flat to Nyquist."""
    cs = load_sim(SIM_RIG_BPF="voice")
    assert cs.build_channel_effects() == 2
    err = capsys.readouterr().err
    assert "SIM_RIG_BPF='voice'" in err and "narrow" in err


def test_half_a_custom_rig_band_refuses_to_start(capsys):
    """SIM_RIG_LO without SIM_RIG_HI was ignored in silence (the preset ran)."""
    for env in ({"SIM_RIG_LO": "200"}, {"SIM_RIG_HI": "2800"}):
        cs = load_sim(SIM_RIG_BPF="data", **env)
        assert cs.build_channel_effects() == 2
        assert "SIM_RIG_LO and SIM_RIG_HI" in capsys.readouterr().err


def test_off_empty_and_custom_bands_still_build():
    for env, want in (({"SIM_RIG_BPF": "off"}, None), ({"SIM_RIG_BPF": ""}, None),
                      ({"SIM_RIG_BPF": "0"}, None), ({"SIM_RIG_BPF": "none"}, None),
                      ({"SIM_RIG_BPF": "False"}, None),
                      ({"SIM_RIG_BPF": "NARROW"}, (300.0, 2400.0)),
                      ({"SIM_RIG_BPF": "off", "SIM_RIG_LO": "200", "SIM_RIG_HI": "2800"},
                       (200.0, 2800.0))):
        cs = load_sim(**env)
        eff = cs.build_channel_effects()
        assert not isinstance(eff, int), env
        assert (eff.rig_ab_tx is None) == (want is None), env
        assert cs._resolve_rig_band() == want
