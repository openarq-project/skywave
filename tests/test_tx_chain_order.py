"""TX chain order (SIM_TX_CHAIN): the legacy pins and the rig-order chain.

The legacy chain is gain -> ALC -> PA (on audio samples) -> rail -> stats ->
keying, with the TX rig filter applied afterwards in deliver_block. Every
baseline in every corpus ran through it, so the first job of this file is to
pin it: a fixed input through a Link built by build_channel_effects() must
reproduce a recorded digest, with the chain NAMED (SIM_TX_CHAIN=legacy). Since
RIG_GEN 9 an unset knob is the rig chain, not this one; the default itself is
pinned by tests/test_default_chain.py.

These pins use the SHIPPED defaults (rig filter `data` ON, 3 ms link delay,
-12 dB RX pad), so they do not go through conftest.load_sim, which pins those
knobs neutral for stage isolation.

The digests were recorded on the tree BEFORE SIM_TX_CHAIN existed (506047d,
numpy 2.4.6 / scipy 1.15.3). They hash int16 output, so a different BLAS or
scipy build could in principle move one LSB; if a pin fails on a tree where
`git diff 506047d -- src/skywave/channel_sim.py` shows the legacy statements
untouched, compare against 506047d on that same box before suspecting the
chain.
"""
import hashlib
import json
import importlib
import os

import numpy as np
import pytest

from conftest import _SIM_ENV, make_link


def load_shipped(**env):
    """Reload channel_sim with ONLY `env` set: everything else at its shipped default."""
    for k in list(os.environ):
        if k.startswith("SIM_") or k in _SIM_ENV:
            del os.environ[k]
    os.environ.update({k: str(v) for k, v in env.items()})
    from skywave import channel_sim
    return importlib.reload(channel_sim)


def built_pair(cs):
    """Both directions, built the way run_rig builds them (same builder, same seeds)."""
    eff = cs.build_channel_effects()
    assert not isinstance(eff, int), "build_channel_effects refused the config"
    keys, ptt = cs.Keys(), cs.PttState()
    ab = make_link(cs, "a", "b", keys, ptt, eff.fade_ab, None, eff.rig_ab_tx,
                   eff.rig_ab_rx, seed=cs.SEED + 11, fx=eff.fx_ab, squelch=eff.sql_ab)
    ba = make_link(cs, "b", "a", keys, ptt, eff.fade_ba, None, eff.rig_ba_tx,
                   eff.rig_ba_rx, seed=cs.SEED + 22, fx=eff.fx_ba, squelch=eff.sql_ba)
    return ab, ba, ptt


def burst_blocks(cs, nblocks, seed, amp=20000, on=(12, 7)):
    """Fixed pseudo-random input: `on[0]` blocks of white int16 at +-amp, then
    `on[1]` blocks of silence, repeating. One mono stream on every cable channel."""
    rng = np.random.default_rng(seed)
    period = on[0] + on[1]
    for k in range(nblocks):
        mono = (rng.integers(-amp, amp + 1, cs.BLOCK) if k % period < on[0]
                else np.zeros(cs.BLOCK, dtype=np.int64))
        x = np.empty(cs.NSAMP, dtype="<i2")
        for c in range(cs.NCH):
            x[c::cs.NCH] = mono
        yield x


def digest_process(cs, nblocks=48, seed=20261214):
    """sha256 of the A->B output over `nblocks`, driven through Link.process()."""
    ab, _ba, _ptt = built_pair(cs)
    h = hashlib.sha256()
    for x in burst_blocks(cs, nblocks, seed):
        ab.xin[:] = x
        ab.process()
        ab.nblocks += 1
        h.update(ab.xout.tobytes())
    return h.hexdigest(), ab


def digest_lockstep(cs, nblocks=48, seed=20261214):
    """sha256 of both directions' output in the lockstep call order (both
    tx_shape, then both deliver_block), with PTT following each burst."""
    ab, ba, ptt = built_pair(cs)
    h = hashlib.sha256()
    a_in = burst_blocks(cs, nblocks, seed, on=(9, 10))
    b_in = burst_blocks(cs, nblocks, seed + 1, on=(1, 0))
    for k, (xa, xb) in enumerate(zip(a_in, b_in)):
        # A sends blocks 0-8 of every 19; B answers in blocks 11-17, inside A's
        # gap. Each station's PTT follows its own audio.
        if not 11 <= k % 19 <= 17:
            xb = np.zeros_like(xb)
        ptt.a = bool(np.any(xa))
        ptt.b = bool(np.any(xb))
        ab.xin[:] = xa
        ba.xin[:] = xb
        w_ab = ab.tx_shape()
        w_ba = ba.tx_shape()
        ab.deliver_block(w_ab)
        ba.deliver_block(w_ba)
        ab.nblocks += 1
        ba.nblocks += 1
        h.update(ab.xout.tobytes())
        h.update(ba.xout.tobytes())
    return h.hexdigest(), ab, ba


# name -> (env, driver, digest recorded at 506047d)
LEGACY_PINS = {
    # shipped defaults: full duplex, hard clip at the rail, data rig filter ON
    "shipped": ({"SIGMA": "300", "TXGAIN": "1.7", "SKYW_TXGAIN_CHAIN": "rig"}, "process",
                "443fff3a2de483b7c92b0ea9b75dfc9c87797bee9753624a77d401e66721cc5e"),
    # Rapp PA + ALC overshoot + VOX half-duplex + a fade, rig filter ON
    "rapp_alc_vox_fade": ({"SIGMA": "300", "TXGAIN": "1.7", "SKYW_TXGAIN_CHAIN": "rig",
                           "SIM_PA_P": "2",
                           "SIM_PA_VSAT": "20000", "SIM_ALC_OVERSHOOT_DB": "3",
                           "SIM_HALF_DUPLEX": "1", "SIM_WATTERSON": "poor",
                           "SIM_FADE_DUR_S": "30"}, "process",
                          "87121d785b331b2cca8c0f223737c525b1e95a81cad935de995a105fc9a23034"),
    # the lockstep call order, PTT keying, T/R latencies at their defaults
    "lockstep_ptt": ({"SIGMA": "300", "TXGAIN": "1.7", "SKYW_TXGAIN_CHAIN": "rig",
                      "SIM_HALF_DUPLEX": "1",
                      "SIM_PTT": "1", "SIM_ALC_OVERSHOOT_DB": "3"}, "lockstep",
                     "650cee47bd5bf4fa45a4d65ad272273c7e7567fedf63cece122435544f2b6396"),
}


def _digest(env, driver):
    cs = load_shipped(**env)
    out = digest_process(cs) if driver == "process" else digest_lockstep(cs)
    return out[0], out[1]


@pytest.mark.parametrize("name", sorted(LEGACY_PINS))
def test_legacy_chain_digest_is_pinned(name):
    """The legacy chain, NAMED, reproduces the recorded digest (it was the unset
    chain before RIG_GEN 9; the unset chain is rig now)."""
    env, driver, want = LEGACY_PINS[name]
    got, ab = _digest(dict(env, SIM_TX_CHAIN="legacy"), driver)
    assert ab.rig_tx is not None, "the pin must run with the TX rig filter ON"
    assert ab.pa is None
    assert got == want, f"legacy TX chain output moved ({name})"


# ============================================================ SIM_TX_CHAIN=rig
from scipy.signal import butter, sosfilt                       # noqa: E402

from test_envelope_pa import (am_am, band_noise, fft_analytic,  # noqa: E402
                              inband_power, wanted_sideband)

RIG = {"SIM_TX_CHAIN": "rig"}
DATA_BAND = (150.0, 2900.0)


def tx_only_link(cs, **kw):
    """A->B link with the TX rig filter and NO RX filter, so the output is the
    transmitted signal itself (sigma 0), through the fade if one is configured."""
    eff = cs.build_channel_effects()
    assert not isinstance(eff, int)
    return make_link(cs, fade=eff.fade_ab, rig_tx=eff.rig_ab_tx, fx=eff.fx_ab, **kw)


def drive(link, cs, mono):
    """Feed a mono float signal block by block; returns the mono output as float."""
    out = []
    for k in range(0, len(mono) - cs.BLOCK + 1, cs.BLOCK):
        blk = np.round(mono[k:k + cs.BLOCK]).astype("<i2")
        for c in range(cs.NCH):
            link.xin[c::cs.NCH] = blk
        link.process()
        link.nblocks += 1
        out.append(link.xout[0::cs.NCH].astype(np.float64))
    return np.concatenate(out)


def rig_reference(cs, x_int, gain, vsat, p, band=DATA_BAND):
    """The rig-order chain written out offline and without the sim's stages:
    gain -> Butterworth data filter -> FFT analytic signal -> AM/AM on the envelope.
    Returns (x_filtered, w) with w the complex PA output (the RF signal at baseband)."""
    sos = butter(cs.RIG_ORDER, band, btype="band", fs=cs.FS, output="sos")
    xf = sosfilt(sos, x_int.astype(np.float64) * gain)
    z = fft_analytic(xf)
    return xf, z * am_am(np.abs(z), vsat, p)


def test_rig_chain_is_filter_then_envelope_pa():
    """The accuracy property the knob exists for. Wideband input, overdriven 6 dB
    into a hard limit at VSAT, data rig filter. The Link's output must match the
    offline rig-order model (filter BEFORE the PA, PA on the envelope), the RF
    envelope must stay at or under VSAT, and the reported peak must be that RF
    envelope."""
    vsat, gain = 16000.0, 2.0
    cs = load_shipped(SKYW_TXGAIN_CHAIN="rig", SIM_TX_CHAIN="rig", SIM_PA_VSAT=vsat, TXGAIN=gain,
                      SIM_RX_PAD_DB="0", SIM_LINK_DELAY_MS="0", SIM_STATS_SKIP_BLOCKS="0")
    link = tx_only_link(cs)
    x = np.round(band_noise(cs.FS, 100, 3400, 4.0, seed=7, rms=4000.0))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    y = drive(link, cs, x)
    _xf, w = rig_reference(cs, x, gain, vsat, 0.0)
    assert np.max(np.abs(w)) <= vsat * (1 + 1e-12)
    assert link.pa.nover > 0.02 * len(x), "the test must actually drive the limiter"
    y_ref = wanted_sideband(w).real
    d, edge = link.pa.gdelay, cs.FS // 2
    ya, yr = y[d + edge:-edge], y_ref[edge:-edge - d]
    err_db = 10 * np.log10(np.sum((ya - yr) ** 2) / np.sum(yr ** 2))
    assert err_db < -40.0, f"Link output is {err_db:.1f} dB from the rig-order model"
    assert link.robust_peak <= vsat * (1 + 1e-12)
    assert abs(20 * np.log10(link.robust_peak / np.max(np.abs(w)))) < 0.1


def test_legacy_chain_emits_more_than_the_peak_it_reports():
    """The same input through the legacy order: clip at the rail, THEN filter. The
    filter regrows the peaks, so the emitted envelope exceeds the clip level while
    the TX stats (taken before the filter) still report the clip level. This is the
    defect: the equal-PEP calibration point is not what leaves the rig."""
    cs = load_shipped(SIM_TX_CHAIN="legacy", TXGAIN="4.0", SIM_RX_PAD_DB="-12",
                      SIM_LINK_DELAY_MS="0", SIM_STATS_SKIP_BLOCKS="0")
    link = tx_only_link(cs)
    x = np.round(band_noise(cs.FS, 100, 3400, 4.0, seed=7, rms=4000.0))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    y = drive(link, cs, x) / cs.RX_PAD                  # undo the pad: the emitted level
    assert link.nrail == 0, "the pad must keep the regrown peaks off the RX rail"
    emitted = np.max(np.abs(fft_analytic(y))[cs.FS // 2:-cs.FS // 2])
    assert link.robust_peak <= 32768.0
    over_db = 20 * np.log10(emitted / link.robust_peak)
    assert over_db > 1.0, f"legacy emitted envelope is only {over_db:+.2f} dB over its report"


def test_rig_filter_runs_once_and_the_linear_chain_is_a_delay():
    """Below VSAT the rig chain is the TX filter followed by the PA's delay,
    exactly: a second pass through the filter, or a PA that is not transparent,
    would both show here."""
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_RX_PAD_DB="0", SIM_LINK_DELAY_MS="0")
    link = tx_only_link(cs)
    x = np.round(band_noise(cs.FS, 100, 3400, 1.0, seed=9, rms=2000.0))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    y = drive(link, cs, x)
    ref = cs.RigBPF(*DATA_BAND, cs.RIG_ORDER, cs.FS)
    xf = np.concatenate([ref.process(x[k:k + cs.BLOCK]) for k in range(0, len(x), cs.BLOCK)])
    d = link.pa.gdelay
    # the output is int16 (truncated toward zero), so allow one LSB
    assert np.max(np.abs(y[d:] - xf[:-d])) <= 1.0
    assert link.nclip == 0


def test_rig_carries_the_signal_past_the_tx_rail():
    """With the PA at full scale and overdriven, the wanted-sideband audio exceeds
    32767 (the RF envelope does not). It must reach the receiver unclipped: the
    legacy int16 clip in tx_shape would put back the sample clipping this chain
    removes. The RX pad brings it under the output rail, as it does a fade-up."""
    gain = 4.0
    cs = load_shipped(SKYW_TXGAIN_CHAIN="rig", SIM_TX_CHAIN="rig", TXGAIN=gain, SIM_LINK_DELAY_MS="0",
                      SIM_STATS_SKIP_BLOCKS="0")
    assert cs.PA_VSAT == 32767.0 and cs.RX_PAD_DB == -12.0
    link = tx_only_link(cs)
    x = np.round(band_noise(cs.FS, 100, 3400, 4.0, seed=7, rms=4000.0))
    assert np.max(np.abs(x)) < 32767                    # the INPUT fits int16
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    y = drive(link, cs, x) / cs.RX_PAD
    _xf, w = rig_reference(cs, x, gain, 32767.0, 0.0)
    y_ref = wanted_sideband(w).real
    d, edge = link.pa.gdelay, cs.FS // 2
    ya, yr = y[d + edge:-edge], y_ref[edge:-edge - d]
    assert np.max(np.abs(yr)) > 32767.0 * 1.05, "the reference must exceed the rail"
    assert link.nrail == 0
    assert 10 * np.log10(np.sum((ya - yr) ** 2) / np.sum(yr ** 2)) < -40.0
    assert link.robust_peak <= 32767.0 * (1 + 1e-12)


def test_rig_stats_report_the_rf_envelope_and_name_the_chain(tmp_path):
    stats = str(tmp_path / "np")
    vsat = 16000.0
    cs = load_shipped(SKYW_TXGAIN_CHAIN="rig", SIM_TX_CHAIN="rig", SIM_PA_VSAT=vsat, SIM_PA_P="2", TXGAIN="2.0",
                      SIM_STATS_SKIP_BLOCKS="0", SIM_NCH="2")
    link = tx_only_link(cs, stats_path=stats)
    x = np.round(band_noise(cs.FS, 300, 2700, 1.0, seed=7, rms=4000.0))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    drive(link, cs, x)
    link.write_stats()
    d = json.load(open(stats))
    assert d["tx_chain"] == "rig"
    assert d["pa"] == "env-rapp(p=2)@16000,ssb,delay=10.6ms"
    assert d["peak_ref"] == "rf_envelope"
    assert d["pa_vsat"] == vsat          # the ceiling the calibration target refers to
    assert 0.9 * vsat < d["robust_peak"] < vsat, "Rapp approaches VSAT, never reaches it"
    # clip_frac is a fraction of samples whatever the cable channel count
    assert d["clip_frac"] == pytest.approx(link.pa.nover / len(x))
    assert 0.0 < d["clip_frac"] < 1.0


def test_legacy_stats_carry_no_rig_keys(tmp_path):
    stats = str(tmp_path / "np")
    cs = load_shipped(SIM_TX_CHAIN="legacy")      # rig stats carry the chain; legacy none
    link = tx_only_link(cs, stats_path=stats)
    drive(link, cs, np.full(cs.BLOCK * 4, 5000.0))
    link.write_stats()
    d = json.load(open(stats))
    assert not {"tx_chain", "pa", "peak_ref", "pa_vsat", "txdump_clipped"} & set(d)


def test_rig_txdump_is_clipped_not_wrapped(tmp_path):
    dump = str(tmp_path / "tx")
    cs = load_shipped(SKYW_TXGAIN_CHAIN="rig", SIM_TX_CHAIN="rig", TXGAIN="4.0", SIM_TXDUMP=dump, SIM_NCH="1")
    link = tx_only_link(cs)
    x = np.round(band_noise(cs.FS, 100, 3400, 2.0, seed=7, rms=4000.0))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    drive(link, cs, x)
    link.txdump.flush()
    got = np.fromfile(dump + ".a", dtype="<i2").astype(np.float64)
    assert link.txdump_clipped > 0, "this drive must exceed the int16 dump range"
    assert int(np.count_nonzero(np.abs(got) >= 32767)) >= link.txdump_clipped
    # a wrap would show as a full-scale sign flip between neighbours
    assert np.max(np.abs(np.diff(got))) < 40000


# ------------------------------------------------------------------ refusals
def test_unknown_tx_chain_refuses_to_load():
    with pytest.raises(SystemExit) as e:
        load_shipped(SIM_TX_CHAIN="rigg")
    assert "SIM_TX_CHAIN" in str(e.value)
    load_shipped()                                     # leave a loadable module behind


def test_unknown_pa_sideband_refuses_to_load():
    with pytest.raises(SystemExit) as e:
        load_shipped(SIM_TX_CHAIN="rig", SIM_PA_SIDEBAND="usb")
    assert "SIM_PA_SIDEBAND" in str(e.value)
    load_shipped()


@pytest.mark.parametrize("env,needle", [
    ({"SIM_TX_CHAIN": "rig", "SIM_FM_PORT": "micspk", "SIM_RIG_BPF": "off"}, "SIM_FM_PORT"),
    ({"SIM_TX_CHAIN": "rig", "SIM_FM_PORT": "data9600"}, "SIM_FM_PORT"),
    ({"SIM_TX_CHAIN": "rig", "SIM_COMPLIANCE": "1"}, "SIM_COMPLIANCE"),
    ({"SIM_TX_CHAIN": "rig", "SIM_PA_VSAT": "0"}, "SIM_PA_VSAT"),
    ({"SIM_TX_CHAIN": "rig", "SIM_PA_VSAT": "-5"}, "SIM_PA_VSAT"),
    ({"SIM_TX_CHAIN": "rig", "SIM_PA_VSAT": "40000"}, "SIM_PA_VSAT"),
    # legacy named: unset is the rig chain now, which takes the sideband setting
    ({"SIM_TX_CHAIN": "legacy", "SIM_PA_SIDEBAND": "fold"}, "SIM_TX_CHAIN=rig"),
    ({"SIM_TX_CHAIN": "legacy", "SIM_PA_SIDEBAND": "ssb"}, "SIM_TX_CHAIN=rig"),
], ids=["fm-micspk", "fm-data9600", "compliance", "vsat-zero", "vsat-negative",
        "vsat-over-full-scale", "sideband-fold-legacy", "sideband-legacy"])
def test_rig_config_conflicts_refuse_to_start(env, needle, capsys):
    cs = load_shipped(**env)
    assert cs.build_channel_effects() == 2
    err = capsys.readouterr().err
    assert needle in err and "SIM_TX_CHAIN" in err


def test_rig_banner_names_the_chain_and_legacy_banner_is_unchanged(capsys):
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_PA_P="2", SIM_PA_SIDEBAND="fold",
                      SIM_ALC_PRESET="modern")
    eff = cs.build_channel_effects()
    assert eff.rig_desc == ("rig_bpf=data(150-2900Hz,ord6) tx_chain=rig(bpf>alc>pa) "
                            "pa=env-rapp(p=2)@32767,dsb-fold,delay=5.3ms")
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_RIG_BPF="off")
    assert cs.build_channel_effects().rig_desc == (
        "rig_bpf=off tx_chain=rig(pa) pa=env-hard@32767,ssb,delay=10.6ms")
    # the legacy banner carries no chain tag, however the chain was chosen
    cs = load_shipped(SIM_TX_CHAIN="legacy")
    assert cs.build_channel_effects().rig_desc == "rig_bpf=data(150-2900Hz,ord6)"
    # unset is the rig chain now, and its banner says so
    cs = load_shipped()
    assert "tx_chain=rig(" in cs.build_channel_effects().rig_desc


# ------------------------------------------------------------------ keying
def test_rig_ptt_delivers_the_whole_burst_tail():
    """Under PTT the key edge is not delayed but the signal is, by the TX filter
    and the PA (10.6 ms). The hang tail has to carry the burst's last samples. Same
    burst through a half-duplex PTT link and a full-duplex one: once RF is up the
    two outputs must be identical to the end of the tail."""
    burst = np.round(band_noise(48000, 300, 2700, 0.5, seed=11, rms=6000.0))
    outs = {}
    for name, hd in (("hd", "1"), ("fd", "0")):
        cs = load_shipped(SIM_TX_CHAIN="rig", SIM_PA_P="2", SIM_HALF_DUPLEX=hd,
                          SIM_PTT="1", SIM_TR_KEY_MS="0", SIM_RX_PAD_DB="0",
                          SIM_LINK_DELAY_MS="3")
        ab, _ba, ptt = built_pair(cs)
        nb = len(burst) // cs.BLOCK                    # whole blocks of burst
        out = []
        for k in range(nb + 12):
            ptt.a = k < nb                             # PTT drops with the last sample
            blk = burst[k * cs.BLOCK:(k + 1) * cs.BLOCK] if k < nb else np.zeros(cs.BLOCK)
            for c in range(cs.NCH):
                ab.xin[c::cs.NCH] = blk.astype("<i2")
            ab.process()
            ab.nblocks += 1
            out.append(ab.xout[0::cs.NCH].copy())
        outs[name] = np.concatenate(out)
        tail = outs[name][nb * cs.BLOCK:]
        chain_delay = ab.pa.gdelay + cs.LINK_DELAY_SAMP
        assert np.max(np.abs(tail[:chain_delay])) > 500, "the tail carries signal"
    assert np.array_equal(outs["hd"], outs["fd"]), "half-duplex PTT cut the burst"


def test_rig_warns_when_the_hang_cannot_cover_the_chain_delay(capsys):
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_HALF_DUPLEX="1", SIM_PTT="1",
                      SIM_BLOCK="64", SIM_HANG_MS="2")
    assert not isinstance(cs.build_channel_effects(), int)
    assert "SIM_HANG_MS" in capsys.readouterr().err
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_HALF_DUPLEX="1", SIM_PTT="1")
    cs.build_channel_effects()
    assert "SIM_HANG_MS" not in capsys.readouterr().err
    # VOX keys on the delayed signal itself: no warning however short the hang
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_HALF_DUPLEX="1", SIM_BLOCK="64",
                      SIM_HANG_MS="2")
    cs.build_channel_effects()
    assert "SIM_HANG_MS" not in capsys.readouterr().err


def _ptt_tail_loss_db(hang_ms, block=64, **over):
    """Energy a half-duplex PTT link fails to deliver, in dB re the burst, against
    the same burst through a full-duplex link (which delivers everything)."""
    burst = np.round(band_noise(48000, 300, 2700, 0.25, seed=11, rms=6000.0))
    outs = {}
    for name, hd in (("hd", "1"), ("fd", "0")):
        cs = load_shipped(**dict(dict(
            SIM_TX_CHAIN="rig", SIM_HALF_DUPLEX=hd, SIM_PTT="1", SIM_BLOCK=block,
            SIM_HANG_MS=hang_ms, SIM_TR_KEY_MS="0", SIM_RX_PAD_DB="0",
            SIM_LINK_DELAY_MS="0"), **over))
        ab, _ba, ptt = built_pair(cs)
        nb = len(burst) // cs.BLOCK
        out = []
        for k in range(nb + int(0.1 * cs.FS / cs.BLOCK)):
            ptt.a = k < nb
            blk = burst[k * cs.BLOCK:(k + 1) * cs.BLOCK] if k < nb else np.zeros(cs.BLOCK)
            for c in range(cs.NCH):
                ab.xin[c::cs.NCH] = blk.astype("<i2")
            ab.process()
            ab.nblocks += 1
            out.append(ab.xout[0::cs.NCH].astype(np.float64))
        outs[name] = np.concatenate(out)
    lost = np.sum((outs["fd"] - outs["hd"]) ** 2)
    return 10 * np.log10(lost / np.sum(outs["fd"] ** 2) + 1e-30)


def test_rig_ptt_tail_needs_the_hang_the_warning_asks_for():
    """With 1.3 ms blocks: a hang past the warning threshold (PA delay + filter
    ringing = 27 ms) delivers the tail; a hang shorter than the PA delay cuts
    it, which is what the startup warning is for."""
    assert _ptt_tail_loss_db(hang_ms="28") < -60.0
    assert _ptt_tail_loss_db(hang_ms="8") > -45.0


# One block of hang is 21.3 ms here, two are 42.7. `cut` marks the cells where the
# half-duplex link plainly loses the end of the burst.
@pytest.mark.parametrize("env,warns,cut", [
    ({"SIM_LINK_DELAY_MS": "0"}, True, False),           # PA 10.6 + filter 16.7 > 21.3
    ({"SIM_LINK_DELAY_MS": "15"}, True, True),           # cuts into the signal itself
    ({"SIM_LINK_DELAY_MS": "24"}, True, False),          # 1 block + 2.7 ms: the 2.7 counts
    ({"SIM_LINK_DELAY_MS": "3", "SIM_HANG_MS": "43"}, False, False),
    ({"SIM_LINK_DELAY_MS": "15", "SIM_HANG_MS": "43"}, False, False),
    ({"SIM_LINK_DELAY_MS": "24", "SIM_HANG_MS": "43"}, False, False),
    ({"SIM_RIG_BPF": "default", "SIM_LINK_DELAY_MS": "5"}, False, False),
    ({"SIM_RIG_BPF": "narrow", "SIM_LINK_DELAY_MS": "8"}, True, False),
    ({"SIM_RIG_BPF": "default", "SIM_LINK_DELAY_MS": "20"}, True, True),
    ({"SIM_RIG_BPF": "off", "SIM_LINK_DELAY_MS": "8"}, False, False),
    ({"SIM_RIG_BPF": "off", "SIM_LINK_DELAY_MS": "11"}, True, True),
    ({"SIM_PA_SIDEBAND": "fold", "SIM_LINK_DELAY_MS": "15", "SIM_HANG_MS": "43"}, False, False),
    ({"SIM_PA_SIDEBAND": "fold", "SIM_LINK_DELAY_MS": "20"}, True, True),
    ({"SIM_RIG_ORDER": "12", "SIM_LINK_DELAY_MS": "0"}, True, False),
])
def test_rig_hang_warning_fires_wherever_the_tail_is_cut(capsys, env, warns, cut):
    """The hang has to cover the PA delay, the TX filter's ringing and the part
    of the link delay the gate does not follow. (The warning used to compare the
    hang with twice the PA delay alone: one block of hang never tripped it, and a
    15 ms link delay then cut 5 ms off the end of every burst in silence.)"""
    env = dict({"SIM_HANG_MS": "22"}, **env)
    hang = env.pop("SIM_HANG_MS")
    loss = _ptt_tail_loss_db(hang, block=1024, **env)
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_HALF_DUPLEX="1", SIM_PTT="1",
                      SIM_HANG_MS=hang, **env)
    capsys.readouterr()
    assert not isinstance(cs.build_channel_effects(), int)
    warned = "SIM_HANG_MS" in capsys.readouterr().err
    assert warned == warns
    assert warned or loss < -60.0, f"lost {loss:.1f} dB without a warning"
    if cut:
        assert loss > -40.0, f"this cell is meant to show a cut (lost {loss:.1f} dB)"


def test_rig_hang_warning_counts_a_fades_path_delay_and_fold_stage_delays(capsys):
    """A fade's second path arrives its path delay later; under fold the fade and
    the frequency shift also add their own Hilbert delays."""
    def need(**env):
        cs = load_shipped(SIM_TX_CHAIN="rig", SIM_HALF_DUPLEX="1", SIM_PTT="1", **env)
        eff = cs.build_channel_effects()
        capsys.readouterr()
        return cs.rig_ptt_tail_ms(cs.make_envelope_pa(eff.rig_ab_tx.band),
                                  eff.rig_ab_tx.band, eff.fade_ab, eff.fx_ab.foff)[0]
    base = need(SIM_LINK_DELAY_MS="0")
    assert abs(base - (10.625 + 2500.0 / 150)) < 0.01
    assert abs(need(SIM_LINK_DELAY_MS="3") - base - 3.0) < 0.01
    assert abs(need(SIM_LINK_DELAY_MS="0", SIM_WATTERSON="poor") - base - 2.0) < 0.01
    assert abs(need(SIM_LINK_DELAY_MS="0", SIM_FOFF_HZ="10") - base) < 0.01
    fold = need(SIM_LINK_DELAY_MS="0", SIM_PA_SIDEBAND="fold")
    assert abs(fold - (5.3125 + 2500.0 / 150)) < 0.01
    both = need(SIM_LINK_DELAY_MS="0", SIM_PA_SIDEBAND="fold", SIM_WATTERSON="poor",
                SIM_FOFF_HZ="10")
    assert abs(both - fold - (2.0 + 2 * 127 * 1000.0 / 48000)) < 0.01


def test_rig_vox_keys_later_by_the_pa_delay():
    """VOX reads the PA output, so the key edge trails the legacy one by the PA's
    delay (510 samples = 8 blocks of 64). No TX filter here, to isolate the PA."""
    first = {}
    for chain in ("legacy", "rig"):
        cs = load_shipped(SIM_TX_CHAIN=chain, SIM_HALF_DUPLEX="1", SIM_BLOCK="64",
                          SIM_RIG_BPF="off", SIM_TR_KEY_MS="0")
        ab, _ba, _ptt = built_pair(cs)
        t = np.arange(cs.BLOCK * 60)
        x = 8000.0 * np.sin(2 * np.pi * 1000.0 * t / cs.FS)
        x[:cs.BLOCK * 20] = 0.0
        for k in range(60):
            for c in range(cs.NCH):
                ab.xin[c::cs.NCH] = x[k * cs.BLOCK:(k + 1) * cs.BLOCK].astype("<i2")
            ab.process()
            ab.nblocks += 1
            if ab.keyed and chain not in first:
                first[chain] = k
    assert first["legacy"] == 20
    assert 7 <= first["rig"] - first["legacy"] <= 9


def test_rig_vox_keys_on_the_pa_output():
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_HALF_DUPLEX="1")
    ab, _ba, _ptt = built_pair(cs)
    x = np.round(band_noise(cs.FS, 300, 2700, 0.5, seed=11, rms=6000.0))
    for k in range(0, len(x) - cs.BLOCK + 1, cs.BLOCK):
        for c in range(cs.NCH):
            ab.xin[c::cs.NCH] = x[k:k + cs.BLOCK].astype("<i2")
        ab.process()
        ab.nblocks += 1
    assert ab.key_bursts == 1 and ab.keyed_blocks >= 20


def test_rig_runs_in_the_lockstep_order_and_repeats():
    env = dict(LEGACY_PINS["lockstep_ptt"][0], **RIG)
    d1, ab, ba = digest_lockstep(load_shipped(**env))
    d2, _, _ = digest_lockstep(load_shipped(**env))
    assert d1 == d2 and d1 != LEGACY_PINS["lockstep_ptt"][2]
    assert ab.pa is not None and ba.pa is not None and ab.pa is not ba.pa


@pytest.mark.parametrize("fs,nch", [(8000, 1), (48000, 1), (48000, 2)])
def test_rig_runs_at_each_cable_rate(fs, nch):
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_FS=fs, SIM_NCH=nch, SIM_PA_P="2")
    link = tx_only_link(cs)
    x = np.round(band_noise(fs, 300, 2700, 2.0, seed=3, rms=6000.0))
    y = drive(link, cs, x[:len(x) // cs.BLOCK * cs.BLOCK])
    assert abs(link.pa.delay_ms - 10.6) < 0.2
    assert np.std(y[fs // 2:]) > 100


def test_channel_api_builds_the_rig_chain():
    from skywave.channel import Channel
    from skywave.channel_config import ChannelConfig
    ch = Channel(ChannelConfig(tx_chain="rig", pa_p=2.0))
    assert ch._link.pa is not None and ch._link.pa.p == 2.0
    ch.process(np.zeros(ch.nsamp, dtype="<i2"))
    assert Channel(ChannelConfig(tx_chain="legacy"))._link.pa is None   # legacy named


def test_rig_calibration_reads_the_drive_at_the_pa_input(tmp_path):
    """A modem whose envelope already reaches VSAT at TXGAIN=1.0: the PA OUTPUT
    peak reads exactly VSAT however far over the modem is, so a gain computed from
    it over-drives. The stats also carry the PA INPUT peak, which is linear in the
    drive; calibrating on it puts the emitted peak on the target."""
    from skywave import sweep_runner
    x = band_noise(48000, 300, 2700, 2.0, seed=5)
    x = np.round(x / np.max(np.abs(x)) * 31800.0)       # sample peak -0.26 dBFS
    x = x[:len(x) // 1024 * 1024]
    target = 32767.0 * 10 ** (-1.0 / 20)

    def measure(gain, vsat="32767"):
        stats = str(tmp_path / f"np_{gain}_{vsat}")
        cs = load_shipped(SKYW_TXGAIN_CHAIN="rig", SIM_TX_CHAIN="rig", TXGAIN=gain, SIM_PA_VSAT=vsat,
                          SIM_STATS_SKIP_BLOCKS="0")
        link = tx_only_link(cs, stats_path=stats)
        drive(link, cs, x)
        link.write_stats()
        return json.load(open(stats))

    d = measure("1.0")
    assert d["clip_frac"] > 0 and d["robust_peak"] == 32767     # capped at VSAT
    assert d["pa_in_robust_peak"] > 32767 * 1.03                # the truth
    gain = target / sweep_runner.calib_peak(d)
    after = measure(f"{gain:.6f}")
    assert after["clip_frac"] == 0
    assert abs(20 * np.log10(after["robust_peak"] / target)) < 0.01
    # the gain a capped output peak would have given leaves the modem over target
    naive = measure(f"{target / d['robust_peak']:.6f}")
    assert 20 * np.log10(naive["pa_in_robust_peak"] / target) > 0.25


def test_rig_warns_when_nothing_keeps_low_frequencies_from_the_pa(capsys):
    for env in ({"SIM_RIG_BPF": "off"}, {"SIM_RIG_LO": "50", "SIM_RIG_HI": "2900"}):
        cs = load_shipped(SIM_TX_CHAIN="rig", **env)
        assert not isinstance(cs.build_channel_effects(), int)
        assert "accurate from 150 Hz" in capsys.readouterr().err
    cs = load_shipped(SIM_TX_CHAIN="rig")
    cs.build_channel_effects()
    assert "150 Hz" not in capsys.readouterr().err
    # the transformer rolls off toward half the cable rate too
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_FS="8000", SIM_RIG_LO="300", SIM_RIG_HI="3900")
    assert not isinstance(cs.build_channel_effects(), int)
    assert "accurate up to 3850 Hz" in capsys.readouterr().err
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_FS="8000", SIM_RIG_LO="300", SIM_RIG_HI="3800")
    cs.build_channel_effects()
    assert "WARNING SIM_TX_CHAIN" not in capsys.readouterr().err
    cs = load_shipped(SIM_TX_CHAIN="legacy", SIM_RIG_BPF="off")   # legacy: no such warning
    cs.build_channel_effects()
    assert "150 Hz" not in capsys.readouterr().err


def test_rig_stats_carry_envelope_percentiles(tmp_path):
    stats = str(tmp_path / "np")
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_STATS_SKIP_BLOCKS="0")
    link = tx_only_link(cs, stats_path=stats)
    x = np.round(band_noise(cs.FS, 300, 2700, 4.0, seed=7, rms=4000.0))
    drive(link, cs, x[:len(x) // cs.BLOCK * cs.BLOCK])
    link.write_stats()
    d = json.load(open(stats))
    assert 0 < d["pa_in_p999"] < d["pa_in_p9999"] <= d["pa_in_peak"] * 1.01
    # Gaussian-like signal: the 99.9 % envelope point is 3.7 x its sigma (Rayleigh)
    sigma = d["act_rms"]
    assert abs(20 * np.log10(d["pa_in_p999"] / (3.717 * sigma))) < 0.5


def test_rig_ptt_head_at_the_default_settle_time():
    """With the shipped SIM_TR_KEY_MS (one block) the settle gate removes the first
    block after key-up in both chains. The rig signal arrives later by the PA and
    filter delay, so less of the BURST is lost: a difference between the chains
    that is not the PA model, and matters to preamble-sensitive modems."""
    lost = {}
    for chain in ("legacy", "rig"):
        cs = load_shipped(SIM_TX_CHAIN=chain, SIM_HALF_DUPLEX="1", SIM_PTT="1",
                          SIM_RIG_BPF="off", SIM_RX_PAD_DB="0", SIM_LINK_DELAY_MS="0")
        assert cs.TR_KEY_BLOCKS == 1
        ab, _ba, ptt = built_pair(cs)
        out = []
        for k in range(8):
            ptt.a = True
            ab.xin[:] = 8000                           # a burst that starts with PTT
            ab.process()
            ab.nblocks += 1
            out.append(ab.xout[0::cs.NCH].astype(np.float64))
        y = np.concatenate(out)
        first = int(np.flatnonzero(np.abs(y) > 4000)[0])
        delay = ab.pa.gdelay if ab.pa is not None else 0
        lost[chain] = (first - delay) * 1000.0 / cs.FS    # ms of the burst not delivered
    assert lost["legacy"] == pytest.approx(21.3, abs=0.1)
    assert lost["rig"] == pytest.approx(21.3 - 10.6, abs=0.3)


def _threaded_pair_outputs(cs, a_in, b_in, stats=None):
    """Both directions through `Link.run`, each on its own thread, as the real-time
    ALSA path runs them (`run_rig`: one thread per direction). The cable is
    replaced by lists: `read_block` takes the next input block, `write_block`
    keeps a copy of the output."""
    import threading
    ab, ba, _ptt = built_pair(cs)
    outs = {}
    for link, blocks in ((ab, a_in), (ba, b_in)):
        it, got = iter(blocks), []
        outs[link.name] = got

        def read_block(link=link, it=it):
            x = next(it, None)
            if x is None:
                return False
            link.xin[:] = x
            return True

        def write_block(link=link, got=got):
            got.append(link.xout.copy())
            return True

        link.read_block, link.write_block = read_block, write_block
        if stats:
            link.stats_path = stats + (".11" if link is ab else ".22")
    # `run` sets the shared stop event when one direction's input ends, so give
    # each direction its own: both must drain their whole input here.
    ab.stop, ba.stop = threading.Event(), threading.Event()
    errs = []

    def go(link):
        try:
            link.run()
        except BaseException as e:           # a thread's exception is otherwise lost
            errs.append((link.name, repr(e)))

    ts = [threading.Thread(target=go, args=(l,)) for l in (ab, ba)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not any(t.is_alive() for t in ts), "a direction's thread did not finish"
    assert not errs, errs
    return outs, ab, ba


RIG_THREADED = {
    "plain": {},
    "fade+offset": {"SIM_WATTERSON": "poor", "SIM_FREQ_OFFSET_HZ": "37"},
    "loop": {"SIM_ALC_LOOP": "modern"},
    "loop+fade": {"SIM_ALC_LOOP": "ideal", "SIM_ALC_LOOP_DRIVE_DB": "6",
                  "SIM_WATTERSON": "moderate"},
}


@pytest.mark.parametrize("name", sorted(RIG_THREADED))
def test_rig_on_two_threads_is_the_same_signal_as_on_one(name):
    """The real-time ALSA path runs each direction's `Link.run` on its own thread;
    `rig` had only run in the single-threaded lockstep loop. Full duplex, so the
    two directions share nothing they should: each direction's output must be bit
    for bit what that direction gives when it runs alone. A PA, loop, fade or
    filter state shared between the directions would show here."""
    env = dict(SIM_TX_CHAIN="rig", SIGMA="700", TXGAIN="1.3", SKYW_TXGAIN_CHAIN="rig", SIM_PA="rapp",
               SIM_PA_VSAT="24000", **RIG_THREADED[name])
    n = 60
    cs = load_shipped(**env)
    a_in = list(burst_blocks(cs, n, 31, on=(9, 4)))
    b_in = list(burst_blocks(cs, n, 32, on=(5, 6)))
    outs, _ab, _ba = _threaded_pair_outputs(cs, a_in, b_in)
    cs = load_shipped(**env)
    ab, ba, _ptt = built_pair(cs)
    for link, blocks in ((ab, a_in), (ba, b_in)):
        alone = []
        for x in blocks:
            link.xin[:] = x
            link.process()
            link.nblocks += 1
            alone.append(link.xout.copy())
        got = outs[link.name]
        assert len(got) == n
        assert all(np.array_equal(g, w) for g, w in zip(got, alone)), link.name
        assert any(np.any(g) for g in got)


def test_rig_half_duplex_runs_on_two_threads(tmp_path):
    """Half duplex (keyed by VOX) on the threaded path: the
    delivery gate reads the other direction's key state, so the output is not
    one fixed signal, but both directions must run to the end, deliver signal
    in each direction and write statistics that name the chain."""
    cs = load_shipped(SKYW_TXGAIN_CHAIN="rig", SIM_TX_CHAIN="rig", SIGMA="300", TXGAIN="1.3",
                      SIM_HALF_DUPLEX="1", SIM_PTT="0", SIM_ALC_LOOP="modern",
                      NP_STATS=str(tmp_path / "np"))
    n = 76
    a_in = list(burst_blocks(cs, n, 41, on=(9, 10)))
    b_in = [x if 11 <= k % 19 <= 17 else np.zeros_like(x)
            for k, x in enumerate(burst_blocks(cs, n, 42, on=(1, 0)))]
    outs, ab, ba = _threaded_pair_outputs(cs, a_in, b_in, stats=str(tmp_path / "np"))
    assert [len(v) for v in outs.values()] == [n, n]
    # each direction delivered signal, not only the noise floor (sigma 300)
    for name, got in outs.items():
        assert max(int(np.max(np.abs(g.astype(np.int64)))) for g in got) > 3000, name
    for link, sfx in ((ab, ".11"), (ba, ".22")):
        st = json.loads((tmp_path / ("np" + sfx)).read_text())
        assert st["tx_chain"] == "rig" and st["alc_loop"].startswith("modern")
        assert st["act_rms"] > 0 and st["duty"] > 0
