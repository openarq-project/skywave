"""TX chain order (SIM_TX_CHAIN): the legacy pins and the rig-order chain.

The legacy chain is gain -> ALC -> PA (on audio samples) -> rail -> stats ->
keying, with the TX rig filter applied afterwards in deliver_block. Every
baseline in every corpus ran through it, so the first job of this file is to
pin it: a fixed input through a Link built by build_channel_effects() must
reproduce a recorded digest, with the knob unset AND with it set to `legacy`.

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
    "shipped": ({"SIGMA": "300", "TXGAIN": "1.7"}, "process",
                "443fff3a2de483b7c92b0ea9b75dfc9c87797bee9753624a77d401e66721cc5e"),
    # Rapp PA + ALC overshoot + VOX half-duplex + a fade, rig filter ON
    "rapp_alc_vox_fade": ({"SIGMA": "300", "TXGAIN": "1.7", "SIM_PA_P": "2",
                           "SIM_PA_VSAT": "20000", "SIM_ALC_OVERSHOOT_DB": "3",
                           "SIM_HALF_DUPLEX": "1", "SIM_WATTERSON": "poor",
                           "SIM_FADE_DUR_S": "30"}, "process",
                          "87121d785b331b2cca8c0f223737c525b1e95a81cad935de995a105fc9a23034"),
    # the lockstep call order, PTT keying, T/R latencies at their defaults
    "lockstep_ptt": ({"SIGMA": "300", "TXGAIN": "1.7", "SIM_HALF_DUPLEX": "1",
                      "SIM_PTT": "1", "SIM_ALC_OVERSHOOT_DB": "3"}, "lockstep",
                     "650cee47bd5bf4fa45a4d65ad272273c7e7567fedf63cece122435544f2b6396"),
}


def _digest(env, driver):
    cs = load_shipped(**env)
    out = digest_process(cs) if driver == "process" else digest_lockstep(cs)
    return out[0], out[1]


@pytest.mark.parametrize("name", sorted(LEGACY_PINS))
def test_legacy_chain_digest_is_pinned(name):
    env, driver, want = LEGACY_PINS[name]
    got, ab = _digest(env, driver)
    assert ab.rig_tx is not None, "the pin must run with the TX rig filter ON"
    assert got == want, f"legacy TX chain output moved ({name})"
