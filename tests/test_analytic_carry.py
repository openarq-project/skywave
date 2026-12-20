"""SIM_TX_CHAIN=rig: the analytic signal is formed once, in the PA, and carried.

The envelope PA already holds the complex (analytic) signal of what it transmits.
The fade and the frequency shift multiply a complex signal, so under `rig` they
take the PA's directly (`process_analytic`) rather than each running a Hilbert
transformer of its own on the real part. Two things follow, and both are tested
here against references that do not use the stages under test:

  * no extra delay: 2.65 ms per stage at 48 kHz goes away;
  * no band-edge error: the 255-tap transformer those stages use is -2.7 dB at
    150 Hz at 48 kHz, which shows as a faded carrier 1.1 dB low and a frequency
    shift with its image only 16 dB down. The PA's transformer is flat there.

The legacy chain and `SIM_PA_SIDEBAND=fold` keep the real-signal path.
"""
import numpy as np
import pytest

from skywave import rig_effects as fxm
from skywave import watterson

from conftest import make_link
from test_envelope_pa import band_noise, fft_analytic, run, wanted_sideband
from test_tx_chain_order import drive, load_shipped, rig_reference

FS = 48000
OLD_D = 127                 # group delay of the 255-tap Hilbert in the real-signal stages


def delayed(z, d):
    return np.concatenate((np.zeros(d, dtype=z.dtype), z[:len(z) - d]))


def err_db(got, ref):
    return 10 * np.log10(np.sum(np.abs(got - ref) ** 2) / np.sum(np.abs(ref) ** 2))


def gains(ch, n):
    """The two tap-gain processes at the audio rate, by np.interp on the stored
    low-rate realization (not the applicator's own interpolation code)."""
    t = np.arange(n) * (ch.low_fs / ch.fs)
    k = np.arange(ch.n_low)
    return tuple(np.interp(t, k, p.real) + 1j * np.interp(t, k, p.imag)
                 for p in (ch.p1, ch.p2))


def tone(f, seconds, amp=5000.0, fs=FS):
    return amp * np.cos(2 * np.pi * f * np.arange(int(fs * seconds)) / fs)


def line_db(y, f, fs=FS):
    seg = y[-fs:]
    return 20 * np.log10(np.abs(np.fft.rfft(seg))[int(round(f))] * 2.0 / len(seg) + 1e-30)


# ------------------------------------------------------------------ the fade
def test_fade_analytic_applies_the_two_taps_to_the_signal_it_is_given():
    ch = watterson.WattersonChannel(FS, 2.0, 1.0, dur_s=30, seed=5)
    z = fft_analytic(band_noise(FS, 150, 2900, 4.0, seed=1))
    out = run_z(ch.process_analytic, z)
    assert np.iscomplexobj(out)
    g1, g2 = gains(ch, len(z))
    ref = ch.hf_gain * (g1 * z + g2 * delayed(z, ch.delay))
    assert ch.delay == 96
    assert np.max(np.abs(out - ref)) < 1e-9 * np.max(np.abs(ref))


def run_z(stage, z, block=1024):
    return np.concatenate([stage(z[k:k + block]) for k in range(0, len(z), block)])


def test_fade_analytic_is_the_real_path_minus_its_hilbert_delay():
    """Mid-band, where the real path's own transformer is accurate, the two must
    agree sample for sample once the 127-sample delay is put back. A conjugate, a
    sign or a misaligned tap would show here; a power statistic would not see it."""
    x = band_noise(FS, 600, 2400, 4.0, seed=2)
    old = run(watterson.WattersonChannel(FS, 2.0, 1.0, dur_s=30, seed=5), x)
    new = run_z(watterson.WattersonChannel(FS, 2.0, 1.0, dur_s=30, seed=5).process_analytic,
                delayed(fft_analytic(x), OLD_D)).real
    e = FS // 2
    assert err_db(new[e:-e], old[e:-e]) < -45.0


def test_faded_power_at_the_band_edge_is_right_only_on_the_carried_signal():
    """A 150 Hz carrier through a `poor` fade. The reference is the power the two
    taps give that carrier. The real path loses about 1.1 dB to its transformer;
    the carried signal (through a linear PA) does not."""
    f, secs = 150.0, 20.0
    x = tone(f, secs)
    ch = watterson.WattersonChannel(FS, 2.0, 1.0, dur_s=30, seed=5)
    g1, g2 = gains(ch, len(x))
    h = ch.hf_gain * (g1 + g2 * np.exp(-2j * np.pi * f * ch.delay / FS))
    e = FS
    want = np.mean(np.abs(h[e:-e]) ** 2) * 5000.0 ** 2 / 2

    old = run(watterson.WattersonChannel(FS, 2.0, 1.0, dur_s=30, seed=5), x)
    pa = fxm.EnvelopePA(FS, 32767.0, 0.0, analytic=True)
    twin = watterson.WattersonChannel(FS, 2.0, 1.0, dur_s=30, seed=5)
    new = np.concatenate([twin.process_analytic(pa_z(pa, x[k:k + 1024])).real
                          for k in range(0, len(x), 1024)])
    old_db = 10 * np.log10(np.mean(old[e:-e] ** 2) / want)
    new_db = 10 * np.log10(np.mean(new[e:-e] ** 2) / want)
    assert old_db < -0.7, f"the real path used to read {old_db:+.2f} dB here"
    assert abs(new_db) < 0.1, f"carried signal reads {new_db:+.2f} dB"


def pa_z(pa, block):
    pa.process(block)
    return pa.z_out


def test_scheduled_fade_analytic():
    """An `off` segment hands the signal on untouched, a fading one is its
    WattersonChannel, `blackout` is silence, the crossfades blend the two
    neighbours, and none of them adds a delay (on the real path a fading segment
    is 127 samples later than an `off` one)."""
    xf = FS // 4
    z = fft_analytic(band_noise(FS, 300, 2700, 3.5, seed=3))
    z = z[:len(z) // 1024 * 1024]
    sf = watterson.ScheduledFade(FS, [("off", 1.0), ("poor", 1.0), ("blackout", 0)],
                                 30, seed=9, xfade_s=0.25)
    out = run_z(sf.process_analytic, z)
    # a segment becomes current at the first block starting at or after its time
    b0 = -(-FS // 1024) * 1024
    b1 = -(-2 * FS // 1024) * 1024
    assert np.array_equal(out[:b0], z[:b0]), "`off` must be the signal itself"
    twin = watterson.WattersonChannel(FS, 2.0, 1.0, 30, 9 + 100)
    ref = np.zeros(len(z), dtype=complex)
    ref[b0:] = run_z(twin.process_analytic, z[b0:])
    t = np.arange(len(z))
    a1 = np.clip((t - FS) / xf, 0.0, 1.0)            # off -> poor
    a2 = np.clip((t - 2 * FS) / xf, 0.0, 1.0)        # poor -> blackout
    want = np.where(t < b1, a1 * ref + (1.0 - a1) * z, (1.0 - a2) * ref)
    assert np.allclose(out[b0:], want[b0:], rtol=0, atol=1e-9)
    assert np.any(out[b1:b1 + xf // 2]) and not np.any(out[b1 + xf + 1024:])


# ------------------------------------------------------------------ the frequency shift
def test_shift_analytic_moves_the_carrier_up_by_a_positive_offset():
    sh = fxm.FreqShift(FS, 10.0)
    y = run_z(sh.process_analytic, fft_analytic(tone(1000.0, 3.0))).real
    assert line_db(y, 1010.0) > 20 * np.log10(5000.0) - 0.01
    assert line_db(y, 990.0) < line_db(y, 1010.0) - 100.0


def test_shift_at_the_band_edge_has_an_image_only_on_the_real_path():
    """150 Hz shifted +10 Hz. The real path's transformer is 2.7 dB short at 150 Hz,
    so part of the carrier goes the other way and lands at 140 Hz, 16 dB down. The
    PA's analytic signal is flat there: the image is the PA transformer's residual."""
    x = tone(150.0, 4.0)
    old = run(fxm.FreqShift(FS, 10.0), x)
    pa, sh = fxm.EnvelopePA(FS, 32767.0, 0.0, analytic=True), fxm.FreqShift(FS, 10.0)
    new = np.concatenate([sh.process_analytic(pa_z(pa, x[k:k + 1024])).real
                          for k in range(0, len(x), 1024)])
    assert line_db(old, 140.0) - line_db(old, 160.0) > -20.0
    assert line_db(new, 140.0) - line_db(new, 160.0) < -45.0
    assert abs(line_db(new, 160.0) - 20 * np.log10(5000.0)) < 0.05


def test_shift_analytic_keeps_the_phase_law_of_the_real_path():
    """Ramp and wobble: the same phase, sample for sample (mid-band, delay put back)."""
    kw = dict(ramp_to_hz=8.0, ramp_s=2.0, wobble_dev_hz=3.0, wobble_rate_hz=2.0)
    x = band_noise(FS, 600, 2400, 4.0, seed=4)
    old = run(fxm.FreqShift(FS, 5.0, **kw), x)
    new = run_z(fxm.FreqShift(FS, 5.0, **kw).process_analytic,
                delayed(fft_analytic(x), OLD_D)).real
    e = FS // 2
    assert err_db(new[e:-e], old[e:-e]) < -45.0


# ------------------------------------------------------------------ through a built Link
def carry_link(cs):
    """(A->B link with TX filter, fade and effects but no RX filter, a twin set of
    the same stages for the reference)."""
    eff, twin = cs.build_channel_effects(), cs.build_channel_effects()
    assert not isinstance(eff, int)
    return make_link(cs, fade=eff.fade_ab, rig_tx=eff.rig_ab_tx, fx=eff.fx_ab), twin


POOR = {"SIM_WATTERSON": "poor"}
SCHED = {"SIM_FADE_SCHEDULE": "off:1,poor:1.5,good:0"}
FOFF = {"SIM_FOFF_HZ": "10"}


@pytest.mark.parametrize("chan", [POOR, {**POOR, **FOFF}, FOFF, SCHED, {**SCHED, **FOFF},
                                  {**POOR, "SIM_RIG_BPF": "default"}],
                         ids=["fade", "fade+foff", "foff", "schedule", "schedule+foff",
                              "fade,300Hz-filter"])
def test_link_fades_and_shifts_the_pa_output_with_no_delay_of_their_own(chan):
    """The whole wiring: filter -> PA -> fade -> (shift) in a built Link against the
    offline model. The fade's gains are a function of time, so one sample of extra
    delay in the Link (let alone the old 127 per stage) fails this."""
    vsat, gain = 16000.0, 2.0
    foff = "SIM_FOFF_HZ" in chan
    env = dict(SIM_TX_CHAIN="rig", SIM_PA_VSAT=vsat, TXGAIN=gain, SKYW_TXGAIN_CHAIN="rig", SIM_LINK_DELAY_MS="0",
               SIM_FADE_DUR_S="30", SIM_STATS_SKIP_BLOCKS="0", **chan)
    cs = load_shipped(**env)
    link, twin = carry_link(cs)
    x = np.round(band_noise(cs.FS, 100, 3400, 4.0, seed=7, rms=4000.0))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    y = drive(link, cs, x) / cs.RX_PAD
    assert link.nrail == 0
    assert link.pa.nover > 0.02 * len(x), "the PA must be in compression"
    _xf, w = rig_reference(cs, x, gain, vsat, 0.0, band=link.rig_tx.band)
    zr = delayed(wanted_sideband(w), link.pa.gdelay)
    if twin.fade_ab is not None:
        zr = run_z(twin.fade_ab.process_analytic, zr, cs.BLOCK)
    if foff:
        zr = run_z(twin.fx_ab.foff.process_analytic, zr, cs.BLOCK)
    e = cs.FS // 2
    assert err_db(y[e:-e], zr.real[e:-e]) < -40.0


def test_link_without_a_fade_or_shift_does_not_pay_for_the_quadrature():
    cs = load_shipped(SIM_TX_CHAIN="rig")
    link, _ = carry_link(cs)
    assert link.fade is None and not link.pa.analytic
    drive(link, cs, np.full(cs.BLOCK * 2, 3000.0))
    assert link.pa.z_out is None


def test_fold_keeps_the_real_signal_path():
    """z g is not an analytic signal (that is what `fold` means), so there is
    nothing to carry: the fade runs its own transformer on the folded real part,
    as it does for the legacy chain."""
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_PA_SIDEBAND="fold", SIM_WATTERSON="poor",
                      SIM_FADE_DUR_S="30", SIM_LINK_DELAY_MS="0", SIM_RX_PAD_DB="0")
    link, twin = carry_link(cs)
    assert not link.pa.analytic
    x = np.round(band_noise(cs.FS, 600, 2400, 2.0, seed=7, rms=2000.0))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    y = drive(link, cs, x)
    ref_tx = cs.RigBPF(150.0, 2900.0, cs.RIG_ORDER, cs.FS)
    xf = run(ref_tx, x, cs.BLOCK)
    ref = run(twin.fade_ab, delayed(xf, link.pa.gdelay), cs.BLOCK)
    e = cs.FS // 4
    assert err_db(y[e:-e], ref[e:-e]) < -40.0


def test_deliver_block_refuses_a_block_the_pa_did_not_make():
    """Under the carried path the fade input is the PA's complex block. A
    deliver_block with no tx_shape before it has none, and quietly fading the real
    samples would move the signal 127 samples mid-stream."""
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_WATTERSON="poor", SIM_FADE_DUR_S="30")
    link, _ = carry_link(cs)
    link.deliver_block(link.tx_shape())
    with pytest.raises(RuntimeError, match="tx_shape"):
        link.deliver_block(link.work)


# ------------------------------------------------------------------ the PA sized to the band
@pytest.mark.parametrize("env,taps,ms", [
    ({}, 511, 10.6),                                         # data, 150-2900 (shipped)
    ({"SIM_RIG_BPF": "default"}, 255, 5.3),                  # 300-2700
    ({"SIM_RIG_BPF": "narrow"}, 255, 5.3),                   # 300-2400
    ({"SIM_RIG_BPF": "off"}, 511, 10.6),                     # no filter: full length
    ({"SIM_RIG_LO": "200", "SIM_RIG_HI": "2800"}, 383, 8.0),
    ({"SIM_RIG_LO": "100", "SIM_RIG_HI": "2900"}, 511, 10.6),   # never longer
    ({"SIM_RIG_LO": "600", "SIM_RIG_HI": "2400"}, 255, 5.3),    # never shorter
    ({"SIM_FS": "8000", "SIM_RIG_BPF": "default"}, 43, 5.3),
    ({"SIM_FS": "8000"}, 85, 10.6),
], ids=["data", "default", "narrow", "off", "custom200", "low100", "high600",
        "8k-default", "8k-data"])
def test_link_sizes_the_pa_from_the_filter_in_its_tx_slot(env, taps, ms):
    cs = load_shipped(SIM_TX_CHAIN="rig", **env)
    link, twin = carry_link(cs)
    assert len(link.pa.h) == taps and len(link.pa.h2) == taps
    assert link.pa.delay_ms == pytest.approx(ms, abs=0.15)
    # the banner describes the same PA the Links run
    assert f"delay={link.pa.delay_ms:.1f}ms" in twin.rig_desc


def test_drive_percentiles_skip_the_cold_start_blocks_like_the_robust_peak():
    """A loud first block (inside SIM_STATS_SKIP_BLOCKS) must not set pa_in_p9999
    any more than it sets pa_in_robust_peak."""
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_STATS_SKIP_BLOCKS="2", SIM_RIG_BPF="off")
    link, _ = carry_link(cs)
    t = np.arange(cs.BLOCK * 12) / cs.FS
    x = 2000.0 * np.cos(2 * np.pi * 1000.0 * t)
    x[:cs.BLOCK] *= 8.0
    drive(link, cs, x)
    assert link.pa_in_peak > 15000.0 and link.pa_in_robust_peak < 2100.0
    assert link.pa.in_percentile(0.9999) < 2100.0
