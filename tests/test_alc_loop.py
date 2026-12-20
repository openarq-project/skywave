"""AlcLoop (rig_effects): the ALC as a levelling loop on the RF envelope.

A transmitter's ALC detects the PA's forward power and cuts the gain of a stage
ahead of the PA until the envelope peak sits at the set power. It only ever cuts.
The stage under test is that gain: instant attack, exponential release (of the
cut in dB), and optionally a ceiling that starts raised at a burst's onset and
decays to the threshold (the measured onset overshoot).

The references here are written out sample by sample in plain Python, and the
analytic signals come from an FFT over the whole record, so a pass means the
vectorised, block-wise stage agrees with a second implementation.
"""
import math

import numpy as np
import pytest

from skywave import rig_effects as fxm
from test_envelope_pa import (FS, F1, F2, am_am, band_noise, fft_analytic, lines_db,
                              run, two_tone, wanted_sideband)

LEVEL = 10000.0


def reference_gain(mag, fs, level, release_ms, overshoot_db=0.0, settle_ms=10.0,
                   rearm_s=None, act_thresh=200.0):
    """The loop, one sample at a time. Returns (gain, cut_db) arrays."""
    rho = math.exp(-1.0 / (release_ms * 1e-3 * fs))
    tau = settle_ms * 1e-3 * fs
    amp = 10.0 ** (overshoot_db / 20.0) - 1.0
    rearm = (rearm_s if rearm_s is not None else 4 * 1024 / 48000.0) * fs
    cut, idle, t = 0.0, rearm, None
    a = np.ones(len(mag))
    cuts = np.zeros(len(mag))
    for n, m in enumerate(mag):
        if m > act_thresh:
            if idle >= rearm:
                t = 0                              # a fresh burst raises the ceiling
            idle = 0
        else:
            idle += 1
        ceiling = level * (1.0 + (amp * math.exp(-t / tau) if t is not None else 0.0))
        need = 20.0 * math.log10(m / ceiling) if m > ceiling else 0.0
        cut = max(cut * rho, need)
        a[n] = 10.0 ** (-cut / 20.0)
        cuts[n] = cut
        if t is not None:
            t += 1
    return a, cuts


def blockwise(loop, mag, sizes):
    out, k, i = [], 0, 0
    while k < len(mag):
        n = sizes[i % len(sizes)]
        out.append(loop.gain(mag[k:k + n]))
        k += n
        i += 1
    return np.concatenate(out)


def bursty_envelope(seed=3, seconds=6.0):
    """Noise-like bursts at different levels with gaps of different lengths: some
    shorter than the re-arm time, some longer than the release."""
    x = band_noise(FS, 300, 2700, seconds, seed, rms=4000.0)
    mag = np.abs(fft_analytic(x))
    t = np.arange(len(mag)) / FS
    shape = np.zeros(len(mag))
    for t0, t1, g in ((0.10, 0.90, 1.0), (0.93, 1.60, 2.0), (2.40, 3.10, 0.6),
                      (3.15, 3.20, 3.0), (5.00, 5.90, 1.5)):
        shape[(t >= t0) & (t < t1)] = g
    return mag * shape


# ------------------------------------------------------------------ the law
@pytest.mark.parametrize("kw", [
    dict(release_ms=750.0),
    dict(release_ms=100.0),
    dict(release_ms=1700.0, overshoot_db=7.0, settle_ms=2.0, rearm_s=1.0),
    dict(release_ms=750.0, overshoot_db=0.8, settle_ms=25.0),
    dict(release_ms=5.0),
], ids=["750ms", "100ms", "legacy-like", "modern-like", "5ms"])
@pytest.mark.parametrize("sizes", [(1024,), (64,), (4800,), (1, 7, 333, 2048, 5),
                                   (10 ** 7,)],
                         ids=["1024", "64", "4800", "ragged", "one-block"])
def test_gain_is_the_per_sample_recursion_at_any_block_size(kw, sizes):
    mag = bursty_envelope()
    ref, _ = reference_gain(mag, FS, LEVEL, **kw)
    got = blockwise(fxm.AlcLoop(FS, LEVEL, **kw), mag, sizes)
    assert np.max(np.abs(got - ref)) < 1e-9
    assert got.max() <= 1.0 and got.min() > 0.0, "the loop only ever cuts"
    assert got.min() < 0.9, "the test signal must drive the loop"


def test_below_the_threshold_the_gain_is_exactly_one():
    mag = bursty_envelope() * (0.5 * LEVEL / bursty_envelope().max())
    loop = fxm.AlcLoop(FS, LEVEL, overshoot_db=7.0, settle_ms=2.0)
    a = blockwise(loop, mag, (1024,))
    assert np.array_equal(a, np.ones(len(mag)))
    assert loop.cut_db_max == 0.0 and loop.cut_db_mean == 0.0


def test_release_is_exponential_in_db_and_runs_through_silence():
    tau = 0.2
    n = int(0.05 * FS)
    mag = np.concatenate((np.full(n, 2.0 * LEVEL),            # 6.02 dB into the loop
                          np.full(int(tau * FS), 0.5 * LEVEL),  # quiet, still keyed
                          np.zeros(int(5 * tau * FS)),           # silence
                          np.full(n, 0.5 * LEVEL)))
    a = blockwise(fxm.AlcLoop(FS, LEVEL, release_ms=1000 * tau), mag, (1024,))
    cut = -20 * np.log10(a)
    assert cut[n - 1] == pytest.approx(6.0206, abs=1e-3)
    assert cut[n + int(tau * FS) - 1] == pytest.approx(6.0206 / math.e, rel=1e-3)
    assert cut[-1] == pytest.approx(6.0206 * math.exp(-6.25), rel=1e-2)
    assert cut[-1] < 0.02, "a gap of several release times re-arms the loop"


def test_cut_statistics_cover_the_keyed_samples_only():
    n = FS // 10
    mag = np.concatenate((np.full(n, 2.0 * LEVEL), np.zeros(3 * n)))
    loop = fxm.AlcLoop(FS, LEVEL, release_ms=1e6)
    blockwise(loop, mag, (1024,))
    assert loop.cut_db_max == pytest.approx(6.0206, abs=1e-3)
    assert loop.cut_db_mean == pytest.approx(6.0206, abs=1e-3), \
        "the mean is over samples above the activity threshold, not over silence"


# ------------------------------------------------------------------ onset ceiling
def test_onset_overshoot_is_a_ceiling_that_decays_to_the_threshold():
    """A burst 6 dB into the loop, with a 3 dB / 5 ms onset: the envelope that
    reaches the PA starts 3 dB over the threshold and settles onto it."""
    tau_ms, over_db = 5.0, 3.0
    mag = np.concatenate((np.zeros(FS // 2), np.full(FS // 2, 2.0 * LEVEL)))
    a = blockwise(fxm.AlcLoop(FS, LEVEL, overshoot_db=over_db, settle_ms=tau_ms),
                  mag, (1024,))
    out = (mag * a)[FS // 2:]
    for ms in (0.0, 1.0, 5.0, 15.0):
        want = LEVEL * (1 + (10 ** (over_db / 20) - 1) * math.exp(-ms / tau_ms))
        assert out[int(ms * 1e-3 * FS)] == pytest.approx(want, rel=1e-6)
    assert out[-1] == pytest.approx(LEVEL, rel=1e-9)
    assert out.max() == pytest.approx(LEVEL * 10 ** (over_db / 20), rel=1e-9)


def test_overshoot_cannot_exceed_the_cut_being_applied():
    """7 dB of onset ceiling on a burst only 2 dB into the loop passes the burst as
    it came: an ALC cannot overshoot by more gain than it is taking off."""
    drive = LEVEL * 10 ** (2 / 20)
    mag = np.concatenate((np.zeros(FS // 2), np.full(FS // 2, drive)))
    a = blockwise(fxm.AlcLoop(FS, LEVEL, overshoot_db=7.0, settle_ms=2.0), mag, (1024,))
    out = (mag * a)[FS // 2:]
    assert out.max() == pytest.approx(drive, rel=1e-12)
    assert out[-1] == pytest.approx(LEVEL, rel=1e-9)


def test_onset_after_a_short_gap_is_bounded_by_the_extra_cut_the_burst_needs():
    """Re-arm (85 ms) is much shorter than release (750 ms) in the modern preset,
    so a new burst often starts with cut still held. The onset then lets through
    at most the preset's overshoot, and only as far as the new burst needs MORE
    cut than is held AFTER ITS DECAY over the gap. So it is not "louder overshoots,
    quieter does not": a burst a little quieter than the last one still overshoots
    once the held cut has decayed below what it needs."""
    kw = dict(release_ms=750.0, overshoot_db=0.8, settle_ms=25.0)
    gap = np.zeros(int(0.1 * FS))

    def second_burst_peak(db_first, db_second):
        first = np.full(FS // 2, LEVEL * 10 ** (db_first / 20))
        second = np.full(FS // 2, LEVEL * 10 ** (db_second / 20))
        mag = np.concatenate((np.zeros(FS // 2), first, gap, second))
        a = blockwise(fxm.AlcLoop(FS, LEVEL, **kw), mag, (1024,))
        return 20 * np.log10((mag * a)[-len(second)] / LEVEL)       # its first sample
    assert second_burst_peak(2.0, 6.0) == pytest.approx(0.8, abs=1e-6)
    # 6 dB of cut decays to 5.25 dB in 100 ms: more than the 2 dB burst needs
    assert second_burst_peak(6.0, 2.0) == pytest.approx(2.0 - 6.0 * math.exp(-0.1 / 0.75),
                                                        abs=0.01)
    # the rule, for a quieter, an equal and a louder second burst (seventh review)
    for first, second in ((6.0, 5.5), (3.0, 3.0), (2.0, 2.3)):
        want = min(second - first * math.exp(-0.1 / 0.75), 0.8)
        assert want > 0.2
        assert second_burst_peak(first, second) == pytest.approx(want, abs=0.01)


def test_an_empty_block_changes_nothing():
    loop = fxm.AlcLoop(FS, LEVEL, overshoot_db=3.0)
    loop.gain(np.full(1000, 2.0 * LEVEL))
    before = (loop.cut, loop.idle, loop.burst_t, loop.cut_db_max, loop.cut_db_mean)
    assert len(loop.gain(np.zeros(0))) == 0
    assert (loop.cut, loop.idle, loop.burst_t, loop.cut_db_max, loop.cut_db_mean) == before


def test_statistics_can_be_gated_like_the_pa_histogram():
    """channel_sim leaves its cold-start blocks out of the drive percentiles; the
    loop's cut statistics must cover the same samples."""
    x = band_noise(FS, 300, 2700, 1.0, seed=2, rms=9000.0)
    loop = fxm.AlcLoop(FS, LEVEL)
    pa = _pa(loop)
    pa.hist_on = False
    for k in range(0, len(x), 1024):
        pa.process(x[k:k + 1024])
    assert loop.cut > 0.0, "the loop itself keeps running"
    assert loop.cut_db_max == 0.0 and loop.cut_db_mean == 0.0


def test_a_gap_shorter_than_the_rearm_time_brings_no_new_overshoot():
    burst, gap = np.full(FS // 4, 2.0 * LEVEL), np.zeros(int(0.05 * FS))
    mag = np.concatenate((np.zeros(FS // 2), burst, gap, burst))
    a = blockwise(fxm.AlcLoop(FS, LEVEL, release_ms=100.0, overshoot_db=3.0,
                              settle_ms=5.0, rearm_s=0.2), mag, (1024,))
    second = (mag * a)[-len(burst):]
    assert second.max() == pytest.approx(LEVEL, rel=1e-9), \
        "50 ms of silence is not a new first transmission"


# ------------------------------------------------------------------ in the PA
def _pa(alc=None, vsat=32767.0, **kw):
    return fxm.EnvelopePA(FS, vsat, 0.0, alc=alc, **kw)


@pytest.mark.parametrize("kw", [dict(), dict(sideband=False), dict(analytic=True)],
                         ids=["ssb", "fold", "analytic"])
def test_an_idle_loop_leaves_the_pa_output_bit_identical(kw):
    """With the drive under the threshold the loop's gain is exactly 1, and the PA
    (here driven into its own limit) must not move by one bit."""
    x = band_noise(FS, 150, 2900, 2.0, seed=5, rms=9000.0)
    plain, looped = _pa(vsat=20000.0, **kw), _pa(fxm.AlcLoop(FS, 1e6), vsat=20000.0, **kw)
    for k in range(0, len(x), 1024):
        y0, y1 = plain.process(x[k:k + 1024]), looped.process(x[k:k + 1024])
        assert np.array_equal(y0, y1)
        if kw.get("analytic"):
            assert np.array_equal(plain.z_out, looped.z_out)
    assert plain.nover == looped.nover > 0


def test_two_tone_is_levelled_without_being_clipped():
    """A two-tone 3.5 dB over the threshold comes out with its envelope peak on the
    threshold and its shape intact. A limiter at the same level (the PA alone)
    reaches the same peak by clipping, and shows it in third-order products."""
    x = two_tone(1.5 * LEVEL, seconds=3.0)
    y = run(_pa(fxm.AlcLoop(FS, LEVEL)), x)
    env = np.abs(fft_analytic(y))[-FS - 4800:-4800]     # clear of the record's end
    assert 20 * np.log10(env.max() / LEVEL) == pytest.approx(0.0, abs=0.05)
    tones = lines_db(y, (F1, F2))
    imd = lines_db(y, (2 * F1 - F2, 2 * F2 - F1))
    assert max(imd.values()) - tones[F1] < -45.0
    clipped = run(_pa(vsat=LEVEL), x)
    imd_c, tones_c = lines_db(clipped, (2 * F1 - F2,)), lines_db(clipped, (F1,))
    assert imd_c[2 * F1 - F2] - tones_c[F1] > -25.0


def test_two_waveforms_with_one_sample_peak_both_reach_the_threshold():
    """What the loop is for. A modem that normalises its SAMPLE peak sends modes
    whose RF envelope peaks differ (armstrong on bench4: 1.44 dB). At a fixed gain
    only the hottest reaches the set power; with the loop every burst does."""
    def envelope_peak(sig):
        return np.abs(fft_analytic(sig)).max()
    a = two_tone(1.0, seconds=1.0)
    # A waveform limited to its sample peak: flat-topped samples, an envelope
    # that overshoots them (the regrowth a peak-limited mode shows after a filter).
    b = np.clip(band_noise(FS, 300, 2700, 1.0, seed=11, rms=1.0), -0.7, 0.7)
    a, b = a / np.abs(a).max(), b / np.abs(b).max()            # equal sample peak
    assert 20 * np.log10(envelope_peak(b) / envelope_peak(a)) > 1.0
    scale = 1.4 * LEVEL / min(envelope_peak(a), envelope_peak(b))   # both over
    gap = np.zeros(3 * FS)
    x = np.concatenate((a * scale, gap, b * scale, gap))
    pa = _pa(fxm.AlcLoop(FS, LEVEL))
    blk = []
    for k in range(0, len(x), 1024):
        pa.process(x[k:k + 1024])
        blk.append(pa.blk_in_peak)
    blk = np.array(blk)
    at = np.arange(len(blk)) * 1024 - pa.gdelay1       # input time of each block's envelope
    for seg0, seg1 in ((0, FS), (4 * FS, 5 * FS)):
        pk = blk[(at >= seg0) & (at < seg1)].max()
        assert 20 * np.log10(pk / LEVEL) == pytest.approx(0.0, abs=0.01)


def test_pa_reports_the_envelope_before_and_after_the_loop():
    x = band_noise(FS, 300, 2700, 2.0, seed=2, rms=6000.0)
    loop = fxm.AlcLoop(FS, LEVEL)
    pa = _pa(loop)
    pre = post = 0.0
    for k in range(0, len(x), 1024):
        pa.process(x[k:k + 1024])
        pre, post = max(pre, pa.blk_alc_in_peak), max(post, pa.blk_in_peak)
    assert pre == pytest.approx(np.abs(fft_analytic(x)).max(), rel=0.01)
    assert post == pytest.approx(LEVEL, rel=1e-9), "blk_in_peak is what the PA saw"
    assert pa.nover == 0, "levelled under VSAT, the PA never limits"
    assert pa.in_percentile(0.9999) <= LEVEL * 1.006


def test_levelled_output_is_the_wanted_sideband_of_the_gained_signal():
    """Against an offline reference: FFT analytic signal, the per-sample loop on its
    envelope, the PA's AM/AM on the result, the wanted sideband of that."""
    vsat, level = 20000.0, 15000.0
    x = band_noise(FS, 150, 2900, 3.0, seed=9, rms=12000.0)
    kw = dict(release_ms=300.0, overshoot_db=4.0, settle_ms=30.0)  # reaches VSAT at onset
    pa = _pa(fxm.AlcLoop(FS, level, **kw), vsat=vsat)
    y = run(pa, x)
    z = fft_analytic(x)
    a, _ = reference_gain(np.abs(z), FS, level, **kw)
    w = z * a
    y_ref = wanted_sideband(w * am_am(np.abs(w), vsat, 0.0)).real
    d, edge = pa.gdelay, FS // 2
    ya, yr = y[d + edge:-edge], y_ref[edge:-edge - d]
    assert np.abs(w).max() > vsat, "the onset must reach the PA's limit"
    assert 10 * np.log10(np.sum((ya - yr) ** 2) / np.sum(yr ** 2)) < -40.0


@pytest.mark.parametrize("sideband", [True, False], ids=["ssb", "fold"])
def test_active_loop_in_the_fold_and_in_the_analytic_output(sideband):
    x = band_noise(FS, 150, 2900, 3.0, seed=4, rms=9000.0)
    kw = dict(release_ms=300.0)
    pa = fxm.EnvelopePA(FS, 20000.0, 0.0, sideband=sideband, analytic=sideband,
                        alc=fxm.AlcLoop(FS, 15000.0, **kw))
    ys, zs = [], []
    for k in range(0, len(x), 1024):
        ys.append(pa.process(x[k:k + 1024]))
        zs.append(pa.z_out)
    y = np.concatenate(ys)
    assert pa.alc.cut_db_max > 3.0
    if sideband:
        assert np.array_equal(np.concatenate(zs).real, y), "z_out is the output's own twin"
        return
    z = fft_analytic(x)
    a, _ = reference_gain(np.abs(z), FS, 15000.0, **kw)
    w = z * a
    y_ref = (w * am_am(np.abs(w), 20000.0, 0.0)).real          # the fold: plain real part
    d, edge = pa.gdelay, FS // 2
    ya, yr = y[d + edge:-edge], y_ref[edge:-edge - d]
    assert 10 * np.log10(np.sum((ya - yr) ** 2) / np.sum(yr ** 2)) < -40.0


def test_describe_names_what_was_built():
    assert fxm.AlcLoop(FS, 29203.0).describe() == "level@29203,rel=750ms"
    assert fxm.AlcLoop(FS, 29203.0, release_ms=1700.0, overshoot_db=7.0, settle_ms=2.0,
                       rearm_s=5.0).describe() == \
        "level@29203,rel=1700ms,onset=+7dB/2ms/rearm5s"


# ====================================================================== in the sim
import json                                                          # noqa: E402

from skywave import sweep_runner                                     # noqa: E402
from skywave.results_schema import COLUMNS                           # noqa: E402
from test_tx_chain_order import (LEGACY_PINS, digest_lockstep, drive,  # noqa: E402
                                 load_shipped, tx_only_link)

TARGET = 32767.0 * 10 ** (-1 / 20)          # -1 dB re the default PA ceiling


def _two_bursts(cs, peak_a, peak_b):
    """Two 1 s bursts 3 s apart (a two-tone, then noise), each scaled to a given RF
    envelope peak as it sits in the record. The edges are ramped over 20 ms so the
    peak belongs to the waveform and not to a keying click."""
    n, total = cs.FS, 6 * cs.FS
    ramp = int(0.02 * cs.FS)
    win = np.ones(n)
    win[:ramp] = 0.5 - 0.5 * np.cos(np.pi * np.arange(ramp) / ramp)
    win[-ramp:] = win[:ramp][::-1]

    def placed(sig, at, peak):
        x = np.zeros(total)
        x[at:at + n] = sig * win
        return x * (peak / np.abs(fft_analytic(x)).max())
    x = (placed(two_tone(1.0, fs=cs.FS, seconds=1.0), cs.FS // 2, peak_a)
         + placed(band_noise(cs.FS, 300, 2700, 1.0, seed=11, rms=1.0),
                  4 * cs.FS + cs.FS // 2, peak_b))
    return np.round(x[:len(x) // cs.BLOCK * cs.BLOCK])


def _burst_peaks(link, cs, x):
    """Drive the link; return the PA-input envelope peak seen during each burst."""
    blk = []
    for k in range(0, len(x), cs.BLOCK):
        drive(link, cs, x[k:k + cs.BLOCK])
        blk.append(link.pa.blk_in_peak)
    blk = np.array(blk)
    at = np.arange(len(blk)) * cs.BLOCK
    first = blk[at < 2 * cs.FS].max()
    second = blk[at >= 3 * cs.FS].max()
    return first, second


def test_off_is_the_default_and_builds_no_loop():
    for env in ({}, {"SIM_ALC_LOOP": "off"}, {"SIM_ALC_LOOP": ""}):
        cs = load_shipped(SIM_TX_CHAIN="rig", **env)
        link = tx_only_link(cs)
        assert link.pa.alc is None


def test_every_burst_is_levelled_to_the_set_power():
    """Fixed gain: the cooler burst runs 1.5 dB under the hot one (the bench4
    armstrong picture). With the loop and its default 3 dB of extra drive, both
    reach the threshold, 1 dB under the PA ceiling, and the PA never limits."""
    env = dict(SIM_TX_CHAIN="rig", SIM_RIG_BPF="off", SIM_STATS_SKIP_BLOCKS="0")
    cool = TARGET * 10 ** (-1.5 / 20)
    cs = load_shipped(**env)
    x = _two_bursts(cs, TARGET, cool)
    fixed = _burst_peaks(tx_only_link(cs), cs, x)
    assert 20 * np.log10(fixed[1] / fixed[0]) == pytest.approx(-1.5, abs=0.05)
    cs = load_shipped(SIM_ALC_LOOP="ideal", **env)
    link = tx_only_link(cs)
    looped = _burst_peaks(link, cs, x)
    for pk in looped:
        assert 20 * np.log10(pk / TARGET) == pytest.approx(0.0, abs=0.01)
    assert link.pa.alc.cut_db_max == pytest.approx(3.0, abs=0.05)
    assert link.pa.nover == 0 and link.nclip == 0


def test_drive_and_level_knobs():
    env = dict(SIM_TX_CHAIN="rig", SIM_RIG_BPF="off", SIM_STATS_SKIP_BLOCKS="0",
               SIM_ALC_LOOP="ideal", SIM_ALC_LOOP_DRIVE_DB="6", SIM_ALC_LOOP_LEVEL_DB="-4",
               SIM_ALC_LOOP_RELEASE_MS="200")
    cs = load_shipped(**env)
    link = tx_only_link(cs)
    assert link.pa.alc.release_ms == 200.0
    x = _two_bursts(cs, TARGET, TARGET)
    for pk in _burst_peaks(link, cs, x):
        assert 20 * np.log10(pk / 32767.0) == pytest.approx(-4.0, abs=0.01)
    # 6 dB of drive on a signal 1 dB under the ceiling, levelled to 4 dB under it
    assert link.pa.alc.cut_db_max == pytest.approx(9.0, abs=0.05)


def test_legacy_preset_overshoots_into_the_pa_at_each_first_transmission():
    """The IC-706MKII picture: the set power is held, but the first milliseconds
    of a transmission after a long silence go out at whatever the PA can give."""
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_RIG_BPF="off", SIM_STATS_SKIP_BLOCKS="0",
                      SIM_ALC_LOOP="legacy", SIM_ALC_LOOP_DRIVE_DB="7")
    link = tx_only_link(cs)
    t = np.arange(cs.FS) / cs.FS
    burst = TARGET * np.cos(2 * np.pi * 1000 * t)
    x = np.round(np.concatenate((np.zeros(cs.FS // 2), burst, np.zeros(6 * cs.FS), burst,
                                 np.zeros(cs.FS // 2))))
    x = x[:len(x) // cs.BLOCK * cs.BLOCK]
    drive(link, cs, x)
    assert link.pa.nover > 0, "the onset reaches the PA ceiling"
    assert link.pa.nover < 0.02 * cs.FS * 2, "for milliseconds, not for the burst"
    assert link.pa_in_peak > 32767.0


def test_loop_config_conflicts_refuse_to_start(capsys):
    for env in ({"SIM_TX_CHAIN": "legacy", "SIM_ALC_LOOP": "modern"},     # legacy chain named
                {"SIM_TX_CHAIN": "rig", "SIM_ALC_LOOP": "modern", "SIM_ALC_PRESET": "modern"},
                {"SIM_TX_CHAIN": "rig", "SIM_ALC_LOOP": "ideal", "SIM_ALC_OVERSHOOT_DB": "3"},
                {"SIM_TX_CHAIN": "rig", "SIM_ALC_LOOP": "ideal", "SIM_ALC_LOOP_LEVEL_DB": "1"},
                {"SIM_TX_CHAIN": "rig", "SIM_ALC_LOOP": "ideal", "SIM_ALC_LOOP_DRIVE_DB": "-2"},
                {"SIM_TX_CHAIN": "rig", "SIM_ALC_LOOP": "ideal",
                 "SIM_ALC_LOOP_RELEASE_MS": "0"}):
        cs = load_shipped(**env)
        assert cs.build_channel_effects() == 2, env
        assert "SIM_ALC_LOOP" in capsys.readouterr().err
    # the loop's own knobs without the loop are a mistake too, not a silent no-op
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP_DRIVE_DB="6")
    assert cs.build_channel_effects() == 2
    assert "SIM_ALC_LOOP" in capsys.readouterr().err
    # values no loop can run with are refused at start, not met as a crash later
    for bad in ({"SIM_ALC_LOOP_DRIVE_DB": "inf"}, {"SIM_ALC_LOOP_LEVEL_DB": "-inf"},
                {"SIM_ALC_LOOP_RELEASE_MS": "inf"}, {"SIM_ALC_LOOP_DRIVE_DB": "nan"}):
        cs = load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="ideal", **bad)
        assert cs.build_channel_effects() == 2, bad
        assert "SIM_ALC_LOOP" in capsys.readouterr().err


def test_an_explicit_off_leaves_the_loops_knobs_inert():
    """SIM_ALC_LOOP=off, said out loud, switches the loop off over whatever else
    is set: a calibration does that over the caller's environment, a spec cell
    over a profile, and ChannelConfig.to_env() writes every field. Only knobs
    with NO SIM_ALC_LOOP at all are the mistake that is refused."""
    for chain in ("rig", "legacy"):
        cs = load_shipped(SIM_TX_CHAIN=chain, SIM_ALC_LOOP="off", SIM_ALC_LOOP_DRIVE_DB="6",
                          SIM_ALC_LOOP_LEVEL_DB="-3", SIM_ALC_LOOP_RELEASE_MS="200")
        assert not isinstance(cs.build_channel_effects(), int)
        link = tx_only_link(cs)
        assert link.pa is None or (link.pa.alc is None and link._alc_drive == 1.0)


def test_an_explicit_off_also_covers_values_that_do_not_parse():
    """Inert means inert: under an explicit off the loop's numbers are not read, so
    a value that is not a number cannot stop the run (a calibration passes the
    caller's knobs through under its own off)."""
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="off", SIM_ALC_LOOP_DRIVE_DB="3dB",
                      SIM_ALC_LOOP_LEVEL_DB="banana", SIM_ALC_LOOP_RELEASE_MS="0x3")
    assert not isinstance(cs.build_channel_effects(), int)
    assert tx_only_link(cs).pa.alc is None
    with pytest.raises(ValueError):                     # with the loop on they are read
        load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="modern", SIM_ALC_LOOP_DRIVE_DB="3dB")
    load_shipped()                                      # leave a loadable module behind


def test_the_range_refusal_names_the_range(capsys):
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="ideal", SIM_ALC_LOOP_DRIVE_DB="200.5")
    assert cs.build_channel_effects() == 2
    err = capsys.readouterr().err
    assert "0..200" in err and "-200..0" in err and "1..1e+07" in err


def test_a_profile_can_say_off_in_any_of_the_usual_ways(tmp_path):
    """`alc_loop = false` (or "none", "0", "") in a profile is off, to the simulator
    as it is to hfchan: it used to reach the simulator as an unknown preset name."""
    from skywave import channel_profile
    prof = tmp_path / "p.toml"
    for off in ('false', '"none"', '"0"', '""', '"Off"'):
        prof.write_text(f'[tx]\nchain = "rig"\nalc_loop = {off}\nalc_loop_drive_db = 6\n')
        env = channel_profile.to_sim_env(channel_profile.load_profile(str(prof)))
        assert env["SIM_ALC_LOOP"] == "off", off
        cs = load_shipped(SIM_PROFILE=str(prof))
        assert not isinstance(cs.build_channel_effects(), int), off
        assert tx_only_link(cs).pa.alc is None


def test_a_profile_number_must_be_a_number_whatever_the_loop_says(tmp_path):
    """SIM_ALC_LOOP=off in the ENVIRONMENT leaves the loop's knobs unread. A profile
    is a typed file: a string where a number belongs is an error for every key, the
    loop's included, and the simulator and hfchan fail the same way."""
    from skywave import channel_profile
    prof = tmp_path / "p.toml"
    prof.write_text('[tx]\nchain = "rig"\nalc_loop = "off"\nalc_loop_drive_db = "3dB"\n')
    loaded = channel_profile.load_profile(str(prof))
    with pytest.raises(ValueError):
        channel_profile.to_sim_env(loaded)
    with pytest.raises(ValueError):
        channel_profile.to_hfchan_defaults(loaded)


def test_a_calibration_can_switch_off_a_loop_that_a_profile_sets(tmp_path):
    """The simulator applies a profile with setdefault, so a knob the calibration
    removed would come straight back from the profile. Saying off is enough."""
    prof = tmp_path / "p.toml"
    prof.write_text('[tx]\nchain = "rig"\nalc_loop = "modern"\nalc_loop_drive_db = 4.5\n')
    cs = load_shipped(SIM_PROFILE=str(prof), SIM_ALC_LOOP="off")
    assert cs.TX_CHAIN == "rig"
    assert not isinstance(cs.build_channel_effects(), int)
    assert tx_only_link(cs).pa.alc is None
    cs = load_shipped(SIM_PROFILE=str(prof))                    # and without it, the loop
    link = tx_only_link(cs)
    assert link.pa.alc is not None and link._alc_drive == pytest.approx(10 ** (4.5 / 20))


def test_unknown_loop_name_refuses_to_load():
    with pytest.raises(SystemExit) as e:
        load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="vintage")
    assert "SIM_ALC_LOOP" in str(e.value)
    load_shipped()                                     # leave a loadable module behind


def test_banner_names_the_loop_and_is_unchanged_without_it():
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="modern")
    assert cs.build_channel_effects().rig_desc == (
        "rig_bpf=data(150-2900Hz,ord6) tx_chain=rig(bpf>alc-loop>pa) "
        "pa=env-hard@32767,ssb,delay=10.6ms "
        "alc-loop=modern(level@29204,rel=750ms,onset=+0.8dB/25ms),drive=+3dB")
    cs = load_shipped(SIM_TX_CHAIN="rig")
    assert cs.build_channel_effects().rig_desc == (
        "rig_bpf=data(150-2900Hz,ord6) tx_chain=rig(bpf>pa) "
        "pa=env-hard@32767,ssb,delay=10.6ms")


def test_stats_report_the_loop_and_only_when_it_runs(tmp_path):
    keys = {"alc_loop", "alc_level_db", "alc_drive_db", "alc_cut_db_mean",
            "alc_cut_db_max"}
    stats = str(tmp_path / "np")
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="modern", SIM_STATS_SKIP_BLOCKS="0")
    link = tx_only_link(cs, stats_path=stats)
    x = np.round(band_noise(cs.FS, 300, 2700, 2.0, seed=7, rms=8000.0))
    drive(link, cs, x[:len(x) // cs.BLOCK * cs.BLOCK])
    link.write_stats()
    d = json.load(open(stats))
    assert d["alc_loop"] == "modern(level@29204,rel=750ms,onset=+0.8dB/25ms)"
    assert d["alc_level_db"] == -1.0 and d["alc_drive_db"] == 3.0
    assert 0.0 < d["alc_cut_db_mean"] <= d["alc_cut_db_max"]
    # what reached the PA: the threshold, or up to 0.8 dB over it at the onset
    assert -1.0 <= 20 * np.log10(d["pa_in_robust_peak"] / d["pa_vsat"]) <= -0.2 + 0.01
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_STATS_SKIP_BLOCKS="0")
    link = tx_only_link(cs, stats_path=stats)
    drive(link, cs, x[:len(x) // cs.BLOCK * cs.BLOCK])
    link.write_stats()
    assert not keys & set(json.load(open(stats)))


def test_loop_runs_in_the_lockstep_order_and_repeats():
    env = dict(LEGACY_PINS["lockstep_ptt"][0], SIM_TX_CHAIN="rig", SKYW_TXGAIN_CHAIN="rig",
               SIM_ALC_LOOP="legacy")
    del env["SIM_ALC_OVERSHOOT_DB"]            # the loop carries its own onset
    d1, ab, ba = digest_lockstep(load_shipped(**env))
    d2, _, _ = digest_lockstep(load_shipped(**env))
    plain, _, _ = digest_lockstep(load_shipped(**dict(env, SIM_ALC_LOOP="off")))
    assert d1 == d2 and d1 != plain
    assert ab.pa.alc is not None and ab.pa.alc is not ba.pa.alc
    assert ab.pa.alc.cut_db_max > 0


# ====================================================================== the runner
def test_row_carries_the_mean_cut():
    assert "alc_cut_db" in COLUMNS
    assert sweep_runner.drive_cols({})["alc_cut_db"] == ""
    assert sweep_runner.drive_cols({"tx_chain": "rig", "pa_in_robust_peak": 29204,
                                    "clip_frac": 0.0})["alc_cut_db"] == ""
    d = sweep_runner.drive_cols({"tx_chain": "rig", "pa_in_robust_peak": 29204,
                                 "pa_vsat": 32767.0, "clip_frac": 0.0,
                                 "alc_loop": "ideal(level@29204,rel=750ms)",
                                 "alc_cut_db_mean": 2.3456})
    assert d["alc_cut_db"] == 2.35 and d["pa_drive_db"] == -1.0


def _loop_stats(cut_max, peak, level_db=-1.0, n=4360192, duty=0.5, **more):
    return dict({"tx_chain": "rig", "n": n, "duty": duty, "pa_vsat": 32767.0,
                 "pa_in_robust_peak": peak, "alc_loop": "ideal(level@29204,rel=750ms)",
                 "alc_level_db": level_db, "alc_drive_db": 1.5,
                 "alc_cut_db_mean": cut_max / 3.0, "alc_cut_db_max": cut_max}, **more)


def test_row_says_how_far_the_least_driven_station_got():
    """alc_cut_db is the data-heavy direction's. A station that never reaches the
    loop's level runs at fixed gain, and only the other statistics file showed it
    (bench4, 2026-12-15: the acknowledging station at 1.5 dB of drive)."""
    col = sweep_runner.alc_reach_col
    assert COLUMNS[-5] == "alc_min_drive_db"      # the keying columns follow it
    data, ack = _loop_stats(1.479, 29203), _loop_stats(0.0, 28641, duty=0.08)
    # the bench pair: the sender is cut 1.48 dB at its peaks, the other station's
    # peak stays 0.17 dB under the level and the loop never touches it
    assert col([(".11", data), (".22", ack)]) == {"alc_min_drive_db": -0.17}
    assert col([(".22", ack), (".11", data)]) == {"alc_min_drive_db": -0.17}
    # both levelled: the smaller of the two deepest cuts
    assert col([(".11", _loop_stats(4.2, 29204)),
                (".22", _loop_stats(1.33, 29204))]) == {"alc_min_drive_db": 1.33}
    # no loop, or no statistics at all: blank
    plain = {"tx_chain": "rig", "n": 1000, "duty": 0.5, "pa_in_robust_peak": 29204}
    assert col([(".11", plain), (".22", plain)]) == {"alc_min_drive_db": ""}
    assert col([]) == {"alc_min_drive_db": ""}
    # one file missing: the other one answers
    assert col([(".11", data)]) == {"alc_min_drive_db": 1.48}
    # a station that never keyed (a failed connect) is not an unlevelled station:
    # its "peak" is whatever sat under the activity gate
    silent = _loop_stats(0.0, 150, duty=0.0)
    assert col([(".11", data), (".22", silent)]) == {"alc_min_drive_db": 1.48}
    assert col([(".11", silent), (".22", silent)]) == {"alc_min_drive_db": ""}
    # the level is the cell's own, relative to the ceiling the cell ran
    low = _loop_stats(0.0, 10000, level_db=-6.0, pa_vsat=20000.0)
    assert col([(".11", low)]) == {"alc_min_drive_db": round(
        20 * np.log10(10000 / (20000.0 * 10 ** (-6.0 / 20))), 2)}
    # no "-0.0" in a results file
    assert str(col([(".11", _loop_stats(0.0, 29203))])["alc_min_drive_db"]) == "0.0"
    # positive means cut, always: a cut too small for two decimals is still not 0.00
    assert col([(".11", _loop_stats(0.003, 29204))]) == {"alc_min_drive_db": 0.01}
    # statistics no simulator writes drop that station; they do not raise
    for bad in ({"alc_level_db": None}, {"alc_cut_db_max": "abc"}, {"pa_vsat": "0"},
                {"n": "many"}):
        assert col([(".11", data), (".22", dict(ack, **bad))]) == \
            {"alc_min_drive_db": 1.48}, bad


def test_a_peak_inside_the_onset_allowance_is_not_a_levelled_station():
    """`modern` and `legacy` let the first milliseconds of a transmission through
    above the level (0.8 and 7 dB). A station whose only excursions fall inside
    that allowance is never cut: it ran at fixed gain, so the column must not read
    positive (it first read the peak over the level)."""
    onset = _loop_stats(0.0, 32767, alc_loop="legacy(level@29204,rel=1700ms,"
                                             "onset=+7dB/2ms/rearm5s)")
    assert sweep_runner.alc_reach_col([(".11", onset)]) == {"alc_min_drive_db": 0.0}
    msg = sweep_runner.alc_unlevelled_warning([(".11", onset)])
    assert "was never cut by the ALC loop" in msg and "onset allowance" in msg
    assert "1.00 dB over" in msg


def test_an_onset_inside_the_allowance_reads_zero_in_the_simulator(tmp_path):
    """The same through the real link: `modern`, bursts whose body sits 1 dB under
    the level and whose hard start pokes over it inside the 0.8 dB allowance."""
    stats = str(tmp_path / "s")
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_ALC_LOOP="modern", SIM_ALC_LOOP_DRIVE_DB="0")
    link = tx_only_link(cs, stats_path=stats)
    level = 32767.0 * 10 ** (-1 / 20)
    t = np.arange(int(cs.FS * 0.5)) / cs.FS
    burst = level * 10 ** (-1 / 20) * np.sin(2 * np.pi * 1000.0 * t)
    burst[-480:] *= np.linspace(1.0, 0.0, 480)           # soft stop, hard start
    x = np.concatenate([np.concatenate((np.zeros(int(cs.FS * 0.5)), burst))
                        for _ in range(20)])
    drive(link, cs, x[:len(x) // cs.BLOCK * cs.BLOCK])
    link.write_stats()
    d = json.load(open(stats))
    assert d["alc_cut_db_max"] == 0.0 and d["pa_in_robust_peak"] > level
    assert sweep_runner.alc_reach_col([(".11", d)]) == {"alc_min_drive_db": 0.0}
    assert "onset allowance" in sweep_runner.alc_unlevelled_warning([(".11", d)])


def test_both_statistics_files_are_read(tmp_path):
    pre = str(tmp_path / "cell.npstats")
    assert sweep_runner.read_np_stats_both(pre) == []
    json.dump(_loop_stats(0.0, 28641), open(pre + ".22", "w"))
    assert [s for s, _ in sweep_runner.read_np_stats_both(pre)] == [".22"]
    json.dump(_loop_stats(1.479, 29203), open(pre + ".11", "w"))
    open(pre + ".22", "w").write("{not json")
    assert [s for s, _ in sweep_runner.read_np_stats_both(pre)] == [".11"]


def test_the_unlevelled_station_is_named():
    data, ack = _loop_stats(1.479, 29203), _loop_stats(0.0, 28641, duty=0.08)
    msg = sweep_runner.alc_unlevelled_warning([(".11", data), (".22", ack)])
    assert ".22" in msg and "0.17 dB under" in msg and "SIM_ALC_LOOP_DRIVE_DB=1.5" in msg
    assert ".11" not in msg and "was never cut by the ALC loop" in msg
    # exactly on the level with no cut is still a station the loop never touched
    touch = _loop_stats(0.0, 32767.0 * 10 ** (-1 / 20))
    assert sweep_runner.alc_reach_col([(".11", touch)]) == {"alc_min_drive_db": 0.0}
    assert "0.00 dB under" in sweep_runner.alc_unlevelled_warning([(".11", touch)])
    # the smallest cut is a cut: no warning, and no "-0.00"
    assert sweep_runner.alc_unlevelled_warning([(".11", _loop_stats(0.003, 29204))]) == ""
    assert "-0.00" not in sweep_runner.alc_unlevelled_warning(
        [(".11", _loop_stats(0.0, 29203.59))])
    assert sweep_runner.alc_unlevelled_warning(
        [(".11", data), (".22", _loop_stats(1.33, 29204))]) == ""
    assert sweep_runner.alc_unlevelled_warning([]) == ""


def _fake_ladder(monkeypatch, tmp_path, stats, seen_env):
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path / "logs"))
    monkeypatch.setattr(sweep_runner, "between_cell_cleanup", lambda: None)
    (tmp_path / "logs").mkdir(exist_ok=True)

    def fake_run(argv, cwd=None, env=None, **kw):
        if argv and argv[0] == "timeout":
            seen_env.append(dict(env))
            with open(env["NP_STATS"] + ".11", "w") as f:
                json.dump(stats, f)
        return type("P", (), {"returncode": 0})()
    monkeypatch.setattr(sweep_runner.sp, "run", fake_run)


RIG_STATS = {"tx_chain": "rig", "robust_peak": 22173, "pa_in_robust_peak": 22173,
             "pa_vsat": 32767.0, "papr_robust_db": 8.8}


def test_calibration_runs_with_the_loop_off(tmp_path, monkeypatch):
    """The calibration measures the envelope the exciter presents at TXGAIN=1. A
    levelled envelope no longer scales with the gain, so the loop is turned off
    for the calibration runs whatever the caller's environment says."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    monkeypatch.setenv("SIM_ALC_LOOP", "modern")
    monkeypatch.setenv("SIM_ALC_LOOP_DRIVE_DB", "6")
    seen = []
    _fake_ladder(monkeypatch, tmp_path, RIG_STATS, seen)
    assert sweep_runner.calibrate_pep("loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    assert len(seen) == 3
    for env in seen:
        assert env["SIM_ALC_LOOP"] == "off"       # its other knobs are inert under off
    assert (tmp_path / "results" / "loopback_txgain.rig.txt").read_text() == "1.3171\n"


def test_calibration_says_off_on_the_legacy_chain_too(tmp_path, monkeypatch):
    """The loop's knobs in the caller's environment with no SIM_ALC_LOOP beside
    them would be refused by the simulator; the calibration's own off makes them
    inert on either chain (the fold of the sixth review stopped removing them)."""
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")      # the legacy chain, named (unset is rig now)
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    monkeypatch.delenv("SIM_ALC_LOOP", raising=False)
    monkeypatch.setenv("SIM_ALC_LOOP_DRIVE_DB", "6")
    seen = []
    _fake_ladder(monkeypatch, tmp_path, {"robust_peak": 17232, "papr_robust_db": 11.4}, seen)
    assert sweep_runner.calibrate_pep("loopback") == 0
    assert seen and all(env["SIM_ALC_LOOP"] == "off" for env in seen)


def test_calibration_refuses_statistics_from_a_levelled_run(tmp_path, monkeypatch, capsys):
    """An adapter's own environment can turn the loop back on. The sim says so in
    its statistics, and a peak taken after the loop must not set a gain."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _fake_ladder(monkeypatch, tmp_path,
                 dict(RIG_STATS, alc_loop="ideal(level@29204,rel=750ms)"), [])
    assert sweep_runner.calibrate_pep("loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    assert not (tmp_path / "results").exists() or not list((tmp_path / "results").iterdir())
    assert "SIM_ALC_LOOP" in capsys.readouterr().out


# ====================================================================== profiles
def test_profile_selects_the_loop(tmp_path):
    from skywave import channel_profile
    prof = tmp_path / "p.toml"
    prof.write_text('[tx]\nchain = "rig"\nalc_loop = "modern"\nalc_loop_drive_db = 4.5\n')
    loaded = channel_profile.load_profile(str(prof))
    env = channel_profile.to_sim_env(loaded)
    assert env["SIM_ALC_LOOP"] == "modern" and float(env["SIM_ALC_LOOP_DRIVE_DB"]) == 4.5
    # hfchan gets the name and the numbers apart, so a typed name keeps the numbers
    d = channel_profile.to_hfchan_defaults(loaded)
    assert d["alc_loop"] == "modern" and d["alc_loop_profile"] == {"alc_loop_drive_db": 4.5}


def test_a_start_up_transient_is_not_a_station_the_loop_missed():
    """On the ALSA path a station that never transmitted still reports a peak: the
    loopback's cold-start transient, at a duty near 1e-6 (the calibration's
    floor, CALIB_MIN_DUTY, exists for the same reason). On a row whose answerer
    never keyed, that peak read as a station the loop never cut."""
    cut = _loop_stats(1.33, 29204)
    transient = _loop_stats(0.0, 32767, duty=6.8e-07, n=9600000)
    assert sweep_runner.alc_reach(transient) is None
    both = [(".11", cut), (".22", transient)]
    assert sweep_runner.alc_reach_col(both) == {"alc_min_drive_db": 1.33}
    assert sweep_runner.alc_unlevelled_warning(both) == ""
    # a station that did transmit, however briefly against the cell, still counts
    brief = _loop_stats(0.0, 28641, duty=0.002)
    assert sweep_runner.alc_reach_col([(".11", cut), (".22", brief)]) == {
        "alc_min_drive_db": -0.17}
