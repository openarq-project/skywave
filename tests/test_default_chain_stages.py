"""Four simulator stage properties, proven on the DEFAULT (rig) transmit chain.

When the default chain became `rig` (RIG_GEN 9), the legacy-chain tests below were
pinned to `SIM_TX_CHAIN=legacy` because they assert sample-exact or block-exact
legacy behaviour. That left the default chain without a test of the same physics.
Each test here mirrors one of them and names no chain: it loads the simulator with
nothing set and asserts that what it got is the rig chain with an envelope PA.

How the rig chain differs, and what these tests do about it:

  * The envelope PA delays the signal by `link.pa.gdelay` samples (510 at 48 kHz:
    10.6 ms). Every test reads that number from the PA, never hard-codes it, and
    compares against a reference delayed by it (or reads the output that far on).
  * The PA works on the analytic signal and is accurate only from 150 Hz up, so the
    stimuli are tones (and a 1500 Hz BPSK carrier) well inside 300-2700 Hz, never
    DC or constant blocks.
  * There is no int16 clip on the TX side and the PA limits the RF envelope at
    SIM_PA_VSAT (32767 by default). Every drive level here is far below that, so
    the PA is a pure delay and the expectation is the delayed input, exactly.
  * The rig filter is left at the harness's SIM_RIG_BPF=off, which keeps each test
    about one stage (the same isolation conftest._BASE gives every stage test).
    With it off the PA's delay is the full 10.6 ms; the filter's own delay would
    add to `link.pa` only through its band, which is why nothing is hard-coded.
"""
import math

import numpy as np

from conftest import load_sim, make_link, feed, interleave, tone_block


def _load_default(**env):
    """Load the simulator naming NO chain, and prove the link under test is rig."""
    assert "SIM_TX_CHAIN" not in env
    cs = load_sim(**env)
    assert cs.TX_CHAIN == "rig", f"an unset chain must resolve to rig, got {cs.TX_CHAIN}"
    return cs


def _rig_link(cs, **kw):
    link = make_link(cs, **kw)
    assert link.pa is not None, "the default chain must have an envelope PA"
    assert link.pa.gdelay > 0
    return link


def _mono(cs, y):
    return y[0::cs.NCH].astype(np.float64)


def _delayed_tone(cs, link, n, amp, freq):
    """What the PA delivers for a sine fed from sample 0: zero until the PA delay has
    passed, then the same sine shifted by that delay (pure delay far below VSAT)."""
    d = link.pa.gdelay
    return np.where(n >= d, amp * np.sin(2 * np.pi * freq * (n - d) / cs.FS), 0.0)


def test_ber_vs_ebn0_anchor_on_default_chain():
    """Mirrors test_noise_calibration.py::test_ber_vs_ebn0_anchor.

    Same claim, same numbers: 500 baud BPSK on a 1500 Hz carrier through the FULL
    chain must hit textbook BER = Q(z), z = 2.33, within +-25% of theory (0.0099).
    The one change of form: the original's symbol-aligned matched filter assumed no
    TX-chain delay, and the rig chain delays the signal by the PA's `gdelay`, so the
    detector starts reading `gdelay` samples later, and a block of silence is fed
    at the end to flush the tail. The noise is injected after the PA, so its level
    is unaffected. Fixed seeds throughout (data 6, link 42): the result is the same
    number on every run.
    """
    sigma = 2000.0
    T = 96                      # samples/symbol @ 48k = 500 baud
    z = 2.33
    A = z * sigma / math.sqrt(T / 2.0)          # ~672.6 LSB, far below VSAT
    nsym = 60000
    cs = _load_default(SIGMA=sigma)
    link = _rig_link(cs, seed=42)
    d = link.pa.gdelay
    assert d < cs.BLOCK       # one flushing block of silence covers the delay
    rng = np.random.default_rng(6)
    bits = rng.integers(0, 2, nsym)
    n = np.arange(nsym * T)
    carrier = np.sin(2 * np.pi * 1500.0 * n / cs.FS)
    tx = (A * np.where(np.repeat(bits, T) == 1, 1.0, -1.0) * carrier).astype("<i2")
    tx = np.concatenate([tx, np.zeros(cs.BLOCK, dtype="<i2")])

    out = []
    blk = cs.BLOCK
    for k in range(0, len(tx), blk):
        chunk = tx[k:k + blk]
        if len(chunk) < blk:
            chunk = np.concatenate([chunk, np.zeros(blk - len(chunk), dtype="<i2")])
        out.append(_mono(cs, feed(link, interleave(cs, chunk))))
    y = np.concatenate(out)[d:d + nsym * T]       # skip the PA delay: symbols line up again
    assert len(y) == nsym * T

    corr = y.reshape(nsym, T) @ carrier[:T]
    errs = int(np.count_nonzero((corr > 0).astype(int) != bits))
    ber = errs / nsym
    theory = 0.5 * math.erfc(z / math.sqrt(2.0))
    assert theory * 0.75 < ber < theory * 1.25, (
        f"BER {ber:.5f} vs theory {theory:.5f} ({errs} errors) on the rig chain — "
        "SIGMA axis calibration drifted")


def test_pad_scales_delivered_signal_on_default_chain():
    """Mirrors test_rx_pad.py::test_pad_scales_delivered_signal.

    SIM_RX_PAD_DB=-12 must scale the delivered signal by 10^(-12/20) on the rig
    chain. Changes of form, forced by the chain: the input is a 1500 Hz tone, not
    the original's constant 10000 (the PA is inaccurate below 150 Hz, DC is outside
    its range); the expectation is that tone delayed by the PA's `gdelay` samples,
    within 1.5 LSB (the cast to int16 truncates, so 1 LSB is the floor; the original
    compared a rounded constant at atol 1); and the level is also read as a fitted
    amplitude, within 0.01 dB, so the dB claim is explicit. The pad is SNR-invariant
    too: with noise on, the same seed delivers noise scaled by the same factor.
    """
    amp, freq, pad_db = 10000.0, 1500.0, -12.0
    pad = 10 ** (pad_db / 20)
    cs = _load_default(SIM_RX_PAD_DB=pad_db)
    link = _rig_link(cs)
    y = np.concatenate([_mono(cs, feed(link, tone_block(cs, amp, freq, k)))
                        for k in range(6)])
    n = np.arange(len(y))
    err = np.abs(y - pad * _delayed_tone(cs, link, n, amp, freq)).max()
    assert err <= 1.5, f"delivered tone off the delayed, padded reference by {err:.3f} LSB"
    # amplitude, from a least-squares fit over whole cycles once the PA delay has flushed
    s = slice(link.pa.gdelay + 32 * 8, None)
    s = slice(s.start, s.start + 32 * ((len(y) - s.start) // 32))
    basis = np.stack([np.sin(2 * np.pi * freq * n[s] / cs.FS),
                      np.cos(2 * np.pi * freq * n[s] / cs.FS)], axis=1)
    coef = np.linalg.lstsq(basis, y[s], rcond=None)[0]
    got_db = 20 * math.log10(math.hypot(*coef) / amp)
    assert abs(got_db - pad_db) < 0.01, f"pad {got_db:.4f} dB vs configured {pad_db}"

    # same seed, pad -12 vs pad 0: the noise scales with the signal, sample for sample
    quiet = np.zeros(cs.NSAMP, dtype="<i2")
    ys = []
    for db in (0.0, pad_db):
        csn = _load_default(SIGMA=300, SIM_RX_PAD_DB=db, SEED=7)
        ln = _rig_link(csn, seed=7)
        ys.append(np.concatenate([feed(ln, quiet).astype(np.float64) for _ in range(4)]))
    assert np.max(np.abs(ys[1] - ys[0] * pad)) <= 1.0, "noise must scale by the same pad"


def test_tr_unkey_recovery_costs_exact_blocks_on_default_chain():
    """Mirrors test_hd_gate.py::test_tr_unkey_recovery_costs_exact_blocks.

    After a station unkeys it is deaf for exactly SIM_TR_UNKEY_MS (2 blocks here):
    both deaf blocks deliver nothing and the next block delivers. Same count, same
    sequence as the original. Two changes of form: (1) what "delivers" means. The
    original compared the block with the input bit for bit; on the rig chain the
    delivered block is the tone delayed by the PA's `gdelay` samples, so it is
    compared with that delayed tone (within 1.5 LSB), and the silent blocks are
    still exactly zero. (2) The receiver's PA is kept warm by the deaf blocks it
    transmits, so the first block after recovery carries the full tone, not the
    PA's start-up silence. Keying is by SIM_PTT, which comes from the modem's PTT
    line and not from the PA output, so the delayed signal does not move the gate.
    """
    blocks = 2
    amp, freq = 5000.0, 1500.0
    cs = _load_default(SIM_HALF_DUPLEX=1, SIM_PTT=1,
                       SIM_TR_UNKEY_MS=blocks * (1000.0 * 1024 / 48000))
    assert cs.TR_UNKEY_BLOCKS == blocks
    keys, ptt = cs.Keys(), cs.PttState()
    ab = _rig_link(cs, src="a", sink="b", keys=keys, ptt=ptt)
    ba = _rig_link(cs, src="b", sink="a", keys=keys, ptt=ptt)
    silence = np.zeros(cs.NSAMP, dtype="<i2")
    # a transmits one burst, then unkeys; b starts transmitting immediately
    ptt.a = True
    feed(ab, tone_block(cs, amp, freq, 0))
    ptt.a = False
    ptt.b = True
    for i in range(blocks):
        feed(ab, silence)                    # advances a's recovery countdown
        assert not feed(ba, tone_block(cs, amp, freq, i)).any(), \
            f"a must still be deaf in recovery block {i}"
    feed(ab, silence)
    k = blocks                                # b's PA has now seen `blocks` tone blocks
    y = _mono(cs, feed(ba, tone_block(cs, amp, freq, k)))
    n = np.arange(len(y)) + k * cs.BLOCK
    ref = _delayed_tone(cs, ba, n, amp, freq)
    assert np.abs(y - ref).max() <= 1.5, "a must hear b again after recovery"
    assert np.abs(y).max() > 0.9 * amp, "the recovered block must carry the tone"


def test_atten_schedule_steps_at_the_boundary_and_holds_on_default_chain(capsys):
    """Mirrors test_atten.py::test_atten_schedule_steps_at_the_boundary_and_holds.

    A scheduled path loss of 6 dB from block 3 on: blocks before are clean, the
    block that crosses the boundary and every later one are 6.00 dB down, and the
    transition is logged once. The attenuation sits AFTER the PA in deliver_block,
    so it steps at the delivered stream's block boundary whatever the PA delay; what
    the delay changes is the signal, which starts `gdelay` samples late. Changes of
    form: the per-block RMS comparison skips block 0 (the PA's start-up silence
    occupies its first `gdelay` samples), and the step is additionally proven at
    sample level: the delivered stream is the delayed tone times 1 up to sample
    3*1024-1 and times 10^(-6/20) from sample 3*1024 on, within 1.5 LSB, so the step
    is exactly at the boundary, not one PA delay earlier or later.
    """
    amp, freq, nblk, step_blk = 8000.0, 1500.0, 8, 3
    cs = _load_default(SIGMA="0", SIM_ATTEN_SCHEDULE="0:{:.6f},6:0".format(
        step_blk * 1024 / 48000))
    assert cs.ATTEN_SCHEDULE == [(0.0, step_blk * 1024 / 48000), (6.0, 0.0)]
    link = _rig_link(cs)
    outs = []
    for k in range(nblk):
        link.nblocks = k                 # run()/lockstep advance this after each block
        outs.append(_mono(cs, feed(link, tone_block(cs, amp, freq, k))))
    rms = [float((o ** 2).mean()) ** 0.5 for o in outs]
    assert abs(20 * math.log10(rms[1] / rms[2])) < 0.05             # clean lead
    assert abs(20 * math.log10(rms[1] / rms[step_blk]) - 6.0) < 0.05  # boundary block
    assert abs(20 * math.log10(rms[step_blk] / rms[nblk - 1])) < 0.05  # holds

    y = np.concatenate(outs)
    n = np.arange(len(y))
    g = np.where(n < step_blk * cs.BLOCK, 1.0, 10 ** (-6.0 / 20))
    err = np.abs(y - g * _delayed_tone(cs, link, n, amp, freq)).max()
    assert err <= 1.5, f"delivered stream off the delayed, stepped reference by {err:.3f} LSB"
    logged = capsys.readouterr().err
    assert "[atten-schedule" in logged and "0 -> 6" in logged, logged
