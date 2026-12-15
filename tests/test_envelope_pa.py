"""EnvelopePA (rig_effects): the RF power amplifier acting on the SSB envelope.

The references here are deliberately independent of the stage under test: the
analytic signal comes from an FFT over the whole record (no FIR Hilbert, no
blocks), so a pass means the streaming stage agrees with a second
implementation, not with itself.

Two-tone spectra are read from an exact line spectrum: the test tones repeat
every 0.1 s, so a 1 s steady-state window holds a whole number of periods and
every product sits on its own FFT bin with no window leakage.
"""
import numpy as np
import pytest

from skywave import rig_effects as fxm

FS = 48000
VSAT = 20000.0
# 1000 + 1270 Hz, not the more obvious 1000 + 1200: every odd-order product of a
# pair lies on the comb f1 + k*(f2 - f1). With a 200 Hz spacing that comb passes
# through 2000 Hz (5*f2 - 4*f1, 9th order), 3000 Hz and 3200 Hz, so "no harmonics"
# could not be told from "has high-order intermodulation". With 270 Hz the comb
# (..., 1810, 2080, 2350, ..., 2890, 3160, 3430, ...) and its mirror image
# (..., 1970, 2240, 2510, ..., 3050, 3320, ...) miss every frequency below.
F1, F2 = 1000.0, 1270.0
IMD3 = (2 * F1 - F2, 2 * F2 - F1)                       # 730, 1540
ODD_SUMS = (3 * F1, 2 * F1 + F2, F1 + 2 * F2, 3 * F2)   # 3000, 3270, 3540, 3810
EVEN_SUMS = (2 * F1, F1 + F2, 2 * F2)                   # 2000, 2270, 2540


def run(pa, x, block=1024):
    return np.concatenate([pa.process(x[k:k + block]) for k in range(0, len(x), block)])


def two_tone(pep, fs=FS, seconds=2.0, f1=F1, f2=F2):
    t = np.arange(int(fs * seconds)) / fs
    return (pep / 2) * np.cos(2 * np.pi * f1 * t) + (pep / 2) * np.cos(2 * np.pi * f2 * t + 0.3)


def lines_db(y, freqs, fs=FS):
    """Amplitude (dB re 1.0 peak) of each line in `freqs`, from the last 1 s of y."""
    seg = y[-fs:]
    spec = np.abs(np.fft.rfft(seg)) * 2.0 / len(seg)
    return {f: 20 * np.log10(spec[int(round(f))] + 1e-30) for f in freqs}


def fft_analytic(x):
    n = len(x)
    h = np.zeros(n)
    h[0] = 1.0
    h[1:n // 2] = 2.0
    h[n // 2] = 1.0
    return np.fft.ifft(np.fft.fft(x) * h)


def wanted_sideband(w):
    """Positive-frequency part of a complex signal: what a receiver on the wanted
    sideband can hear of it."""
    spec = np.fft.fft(w)
    spec[len(w) // 2 + 1:] = 0.0
    return np.fft.ifft(spec)


def am_am(env, vsat, p):
    if p > 0:
        return 1.0 / (1.0 + (env / vsat) ** (2 * p)) ** (1.0 / (2 * p))
    return np.minimum(1.0, vsat / np.maximum(env, 1e-12))


def band_noise(fs, lo, hi, seconds, seed, rms=4000.0):
    n = int(fs * seconds)
    f = np.fft.rfftfreq(n, 1.0 / fs)
    rng = np.random.default_rng(seed)
    spec = np.zeros(len(f), complex)
    m = (f >= lo) & (f <= hi)
    spec[m] = rng.standard_normal(m.sum()) + 1j * rng.standard_normal(m.sum())
    x = np.fft.irfft(spec, n)
    return x / np.sqrt(np.mean(x ** 2)) * rms


def inband_power(y, fs, lo, hi):
    f = np.fft.rfftfreq(len(y), 1.0 / fs)
    m = (f >= lo) & (f <= hi)
    return float(np.sum(np.abs(np.fft.rfft(y)[m]) ** 2))


# ------------------------------------------------------------------ the Hilbert
@pytest.mark.parametrize("fs", [48000, 8000])
def test_hilbert_is_flat_from_the_data_band_edge(fs):
    """The length scales with fs so 150 Hz (where the data passband starts) is
    inside the flat region at any cable rate. 255 taps at 48 kHz, the length the
    fade and FreqShift use, is -2.7 dB there."""
    h, m = fxm._kaiser_hilbert(fxm.envelope_pa_taps(fs))
    n = np.arange(len(h)) - m
    for f in (150.0, 200.0, 300.0, 1000.0, 2900.0):
        gain_db = 20 * np.log10(abs(np.sum(h * np.exp(-2j * np.pi * f / fs * n))))
        assert abs(gain_db) < 0.1, f"Hilbert is {gain_db:+.2f} dB at {f:g} Hz, fs={fs}"
    assert abs(1000.0 * m / fs - 5.3) < 0.1, "first-stage group delay is 5.3 ms"


def test_taps_scale_with_rate_and_stay_odd():
    assert fxm.envelope_pa_taps(48000) == 511
    assert fxm.envelope_pa_taps(8000) == 85
    for fs in (8000, 12000, 16000, 44100, 48000, 96000):
        assert fxm.envelope_pa_taps(fs) % 2 == 1


# ------------------------------------------------------------------ two tones
@pytest.mark.parametrize("p,drive", [(2.0, 1.0), (2.0, 1.4), (0.0, 1.4)],
                         ids=["rapp2@pep", "rapp2+3dB", "hard+3dB"])
@pytest.mark.parametrize("sideband", [True, False], ids=["ssb", "fold"])
def test_two_tone_makes_difference_products_and_no_harmonics(p, drive, sideband):
    """Near VSAT an RF PA makes 2f1-f2 / 2f2-f1 and nothing in the harmonic zones."""
    pa = fxm.EnvelopePA(FS, VSAT, p, sideband=sideband)
    y = run(pa, two_tone(VSAT * drive))
    db = lines_db(y, (F1,) + IMD3 + ODD_SUMS + EVEN_SUMS)
    for f in IMD3:
        assert db[f] - db[F1] > -40.0, f"IMD3 at {f:g} Hz missing ({db[f] - db[F1]:.1f} dB)"
    # -90 dB, not the -80 the brief asks for: the Kaiser window holds every sum
    # product under -95 dB here, a Hamming window of the same length only under
    # -83 to -89 dB, so this bound is also what pins the window.
    for f in ODD_SUMS + EVEN_SUMS:
        assert db[f] - db[F1] < -90.0, (
            f"{f:g} Hz is only {db[f] - db[F1]:.1f} dB below a tone: an RF PA "
            "puts that product at RF, not in the audio band")


def test_audio_sample_rapp_makes_the_harmonics_an_rf_pa_does_not():
    """The contrast: the same Rapp curve on |x| (channel_sim's legacy PA) puts 3f1,
    2f1+f2, f1+2f2 and 3f2 in the audio band, within ~10 dB of its own IMD3. (It is
    an odd function, so it makes no 2f1 or f1+f2 either: the in-band damage of the
    legacy model is the odd sum products.)"""
    x = two_tone(VSAT)
    y = x / (1.0 + (np.abs(x) / VSAT) ** 4.0) ** 0.25
    db = lines_db(y, (F1,) + IMD3 + ODD_SUMS + EVEN_SUMS)
    for f in ODD_SUMS:
        assert db[f] - db[F1] > -45.0
    assert max(db[f] for f in ODD_SUMS) > min(db[f] for f in IMD3) - 10.0
    for f in EVEN_SUMS:
        assert db[f] - db[F1] < -80.0


def test_rapp_p2_imd3_at_two_tone_pep_sits_in_the_measured_rig_band():
    """IMD3 below two-tone PEP (the ARRL/QST convention: each tone is 6.02 dB below
    PEP) with the two-tone PEP driven to exactly VSAT. CHANNEL-MODEL.md 6.3 quotes
    measured rigs at -24 to -46 dBc. Pinned so a change to the curve is visible;
    the model value is reported in the docs, not tuned to a rig."""
    pa = fxm.EnvelopePA(FS, VSAT, 2.0)
    y = run(pa, two_tone(VSAT))
    db = lines_db(y, (F1, F2) + IMD3)
    pep_db = max(db[F1], db[F2]) + 6.02
    imd3_dbc = max(db[f] for f in IMD3) - pep_db
    assert -46.0 < imd3_dbc < -24.0
    assert abs(imd3_dbc - (-31.4)) < 0.3, f"Rapp p=2 IMD3 moved: {imd3_dbc:.2f} dBc"


# ------------------------------------------------------------------ linearity
@pytest.mark.parametrize("sideband", [True, False], ids=["ssb", "fold"])
def test_hard_limit_below_vsat_is_an_exact_delay(sideband):
    pa = fxm.EnvelopePA(FS, VSAT, 0.0, sideband=sideband)
    x = band_noise(FS, 150, 2900, 1.0, seed=3, rms=VSAT / 20)
    assert np.max(np.abs(fft_analytic(x))) < VSAT       # never reaches the ceiling
    y = run(pa, x)
    d = pa.gdelay
    assert np.array_equal(y[d:], x[:-d]), "below VSAT the stage must be a pure delay"
    assert pa.nover == 0


def test_rapp_far_below_vsat_is_linear():
    pa = fxm.EnvelopePA(FS, VSAT, 2.0)
    x = band_noise(FS, 150, 2900, 1.0, seed=3, rms=VSAT / 300)
    y = run(pa, x)
    d = pa.gdelay
    err = np.max(np.abs(y[d:] - x[:-d])) / np.max(np.abs(x))
    assert err < 1e-6, f"-40 dB below VSAT a Rapp PA is linear (max error {err:.1e})"


def test_delay_is_the_sum_of_both_hilberts():
    ssb = fxm.EnvelopePA(FS, VSAT, 2.0)
    fold = fxm.EnvelopePA(FS, VSAT, 2.0, sideband=False)
    assert fold.gdelay == 255 and ssb.gdelay == 255 + 255
    assert abs(ssb.delay_ms - 10.63) < 0.01 and abs(fold.delay_ms - 5.31) < 0.01
    at8k = fxm.EnvelopePA(8000, VSAT, 2.0)
    assert abs(at8k.delay_ms - ssb.delay_ms) < 0.2, "the delay in ms does not depend on fs"


@pytest.mark.parametrize("sideband", [True, False], ids=["ssb", "fold"])
def test_block_size_does_not_change_the_output(sideband):
    x = band_noise(FS, 150, 2900, 1.0, seed=5, rms=VSAT / 2)
    ref = run(fxm.EnvelopePA(FS, VSAT, 2.0, sideband=sideband), x, block=len(x))
    for block in (64, 1000, 1024, 4096):
        pa = fxm.EnvelopePA(FS, VSAT, 2.0, sideband=sideband)
        y = run(pa, x, block=block)
        assert np.max(np.abs(y - ref)) < 1e-6 * VSAT, f"block={block} changed the output"


# ------------------------------------------------------------------ counters
def test_counts_envelope_over_vsat_and_reports_the_rf_peak():
    x = two_tone(VSAT * 1.4, seconds=1.0)
    env = np.abs(fft_analytic(x))
    for p in (0.0, 2.0):
        pa = fxm.EnvelopePA(FS, VSAT, p)
        peaks = []
        for k in range(0, len(x), 1024):
            pa.process(x[k:k + 1024])
            peaks.append(pa.blk_env_peak)
        # the stage sees the input delayed by its first Hilbert; edges aside, the
        # count is the number of samples whose true envelope is over VSAT
        want = int(np.count_nonzero(env[2000:-2000] > VSAT))
        assert abs(pa.nover - np.count_nonzero(env > VSAT)) < 0.02 * want
        if p > 0:
            assert max(peaks) < VSAT                 # Rapp only approaches saturation
        else:
            assert max(peaks) == pytest.approx(VSAT, rel=1e-12)
    # steady state only: a tone that starts at full amplitude is a step, and the
    # envelope of a step overshoots (the first block here reads 1.2x)
    quiet = fxm.EnvelopePA(FS, VSAT, 0.0)
    x = two_tone(VSAT * 0.5, seconds=0.5)
    for k in range(0, len(x), 1024):
        quiet.process(x[k:k + 1024])
    assert quiet.nover == 0 and quiet.blk_env_peak == pytest.approx(VSAT * 0.5, rel=0.01)


def test_rejects_a_nonpositive_vsat():
    with pytest.raises(ValueError):
        fxm.EnvelopePA(FS, 0.0)


def test_describe_names_the_model():
    assert fxm.EnvelopePA(FS, 32767, 2.0).describe() == "env-rapp(p=2)@32767,ssb,delay=10.6ms"
    assert (fxm.EnvelopePA(FS, 16000, 0.0, sideband=False).describe()
            == "env-hard@16000,dsb-fold,delay=5.3ms")


# ------------------------------------------------------------------ the reference
@pytest.mark.parametrize("fs", [48000, 8000])
@pytest.mark.parametrize("p", [0.0, 2.0], ids=["hard", "rapp2"])
def test_matches_an_fft_envelope_pa_on_the_wanted_sideband(fs, p):
    """A wideband signal 3 dB under saturation, against an offline model built
    without the stage's FIRs: z = FFT analytic signal, w = z g(|z|), and the
    receiver's view Re{P+ w}.

    The RF ceiling is |w| <= VSAT. The real audio is NOT bounded by VSAT: the
    opposite-sideband part of w is in the RF waveform but not in the audio the
    wanted-sideband receiver gets, so the audio's own envelope overshoots. That is
    why the ceiling is asserted on w and reported by the stage (`blk_env_peak`)
    rather than read back off the output samples."""
    lo, hi = 150.0, 2900.0
    x = band_noise(fs, lo, hi, 8.0, seed=1)
    z = fft_analytic(x)
    env = np.abs(z)
    vsat = np.sqrt(np.mean(env ** 2)) * 10 ** (3.0 / 20)
    w = z * am_am(env, vsat, p)
    assert np.max(np.abs(w)) <= vsat * (1 + 1e-12)       # the RF ceiling holds
    y_ref = wanted_sideband(w).real
    a = np.dot(y_ref, x) / np.dot(x, x)                  # linear gain through the PA
    dist_ref = inband_power(y_ref - a * x, fs, lo, hi)

    pa = fxm.EnvelopePA(fs, vsat, p)
    peaks = []
    out = []
    for k in range(0, len(x), 1024):
        out.append(pa.process(x[k:k + 1024]))
        peaks.append(pa.blk_env_peak)
    y = np.concatenate(out)
    d = pa.gdelay
    edge = fs // 2                                       # FFT wrap + FIR warm-up
    ya, yr, xa = y[d + edge:-edge], y_ref[edge:-edge - d], x[edge:-edge - d]
    resid = inband_power(ya - yr, fs, lo, hi)
    dist = inband_power(ya - a * xa, fs, lo, hi)
    dist_r = inband_power(yr - a * xa, fs, lo, hi)
    assert 10 * np.log10(resid / dist_r) < -40.0, (
        "streaming output differs from the FFT reference by more than -40 dB of "
        "the distortion itself")
    assert abs(10 * np.log10(dist / dist_r)) < 0.1, "in-band distortion power is off"
    assert dist_ref > 0
    # the stage's own RF peak agrees with the reference's, and respects the ceiling
    assert max(peaks) <= vsat * (1 + 1e-12)
    assert abs(20 * np.log10(max(peaks) / np.max(np.abs(w)))) < 0.1
    # ...while the audio samples and the audio's envelope both exceed VSAT
    assert np.max(np.abs(fft_analytic(y_ref))) > vsat * 1.05


@pytest.mark.parametrize("p", [0.0, 2.0], ids=["hard", "rapp2"])
def test_plain_real_part_overstates_inband_distortion(p):
    """sideband=False (Re{z g}, what codec2 `ch --clip` does) folds the opposite
    sideband's splatter into the passband. Pinned as a floor so the size of the
    bias the default removes stays on record: >= 0.5 dB on a 150-2900 Hz signal."""
    fs, lo, hi = 48000, 150.0, 2900.0
    x = band_noise(fs, lo, hi, 8.0, seed=1)
    z = fft_analytic(x)
    env = np.abs(z)
    vsat = np.sqrt(np.mean(env ** 2)) * 10 ** (3.0 / 20)
    y_ref = wanted_sideband(z * am_am(env, vsat, p)).real
    a = np.dot(y_ref, x) / np.dot(x, x)
    pa = fxm.EnvelopePA(fs, vsat, p, sideband=False)
    y = run(pa, x)
    d, edge = pa.gdelay, fs // 2
    ya, yr, xa = y[d + edge:-edge], y_ref[edge:-edge - d], x[edge:-edge - d]
    over_db = 10 * np.log10(inband_power(ya - a * xa, fs, lo, hi)
                            / inband_power(yr - a * xa, fs, lo, hi))
    assert 0.5 < over_db < 1.2, f"fold bias is {over_db:+.2f} dB"


def test_opposite_sideband_product_is_removed_not_folded():
    """600 + 1500 Hz: 2*f1 - f2 = -300 Hz, below the suppressed carrier. The fold
    shows it as a line at +300 Hz; the default does not. The upper product
    2*f2 - f1 = 2400 Hz is real in both."""
    f1, f2 = 600.0, 1500.0
    x = two_tone(VSAT * 1.2, f1=f1, f2=f2)
    fold = lines_db(run(fxm.EnvelopePA(FS, VSAT, 2.0, sideband=False), x), (f1, 300.0, 2400.0))
    ssb = lines_db(run(fxm.EnvelopePA(FS, VSAT, 2.0, sideband=True), x), (f1, 300.0, 2400.0))
    assert fold[300.0] - fold[f1] > -30.0, "the fold puts the -300 Hz product in band"
    assert ssb[300.0] < fold[300.0] - 35.0, "the wanted-sideband output must not carry it"
    assert abs(ssb[2400.0] - fold[2400.0]) < 0.1
    assert abs(ssb[f1] - fold[f1]) < 0.1


@pytest.mark.parametrize("fs", [48000, 8000])
@pytest.mark.parametrize("p", [0.0, 2.0], ids=["hard", "rapp2"])
def test_distortion_is_right_at_the_low_band_edge(fs, p):
    """The wideband reference test cannot see an error confined to the lowest
    carriers: it dilutes to 0.02 dB. Sub-band by sub-band, the distortion the
    stage puts at the bottom of the data passband must match the FFT model. (A
    255-tap second Hilbert reads 0.7-0.9 dB low in 150-175 Hz.)"""
    x = band_noise(fs, 150.0, 2900.0, 16.0, seed=2)
    z = fft_analytic(x)
    env = np.abs(z)
    vsat = np.sqrt(np.mean(env ** 2)) * 10 ** (3.0 / 20)
    y_ref = wanted_sideband(z * am_am(env, vsat, p)).real
    a = np.dot(y_ref, x) / np.dot(x, x)
    pa = fxm.EnvelopePA(fs, vsat, p)
    y = run(pa, x)
    d, edge = pa.gdelay, fs // 2
    ya, yr, xa = y[d + edge:-edge], y_ref[edge:-edge - d], x[edge:-edge - d]
    for lo, hi in ((150, 175), (175, 200), (200, 250), (250, 300), (300, 2900)):
        err = 10 * np.log10(inband_power(ya - a * xa, fs, lo, hi)
                            / inband_power(yr - a * xa, fs, lo, hi))
        assert abs(err) < 0.1, f"{lo}-{hi} Hz distortion is {err:+.2f} dB off"


def test_input_percentile_ignores_a_short_transient_and_the_duty():
    """in_percentile(q) is the drive level the envelope stays under for a fraction
    q of its ACTIVE time: one sub-millisecond spike does not move it, and neither
    does silence around the burst."""
    t = np.arange(FS * 2) / FS
    x = 8000.0 * np.sin(2 * np.pi * 1000.0 * t)
    x[:1000] = 0.0
    x[-FS // 2:] = 0.0                                   # a quarter of the run silent
    x[FS // 2:FS // 2 + 20] *= 3.0                       # a 0.4 ms spike
    pa = fxm.EnvelopePA(FS, 32767.0, 0.0)
    peaks = []
    for k in range(0, len(x), 1024):
        pa.process(x[k:k + 1024])
        peaks.append(pa.blk_in_peak)
    assert max(peaks) > 8000.0 * 1.5                     # the maximum sees the spike
    # the hard edges and the spike ring for a few ms in all; 1 % of 1.5 s is 15 ms
    assert abs(20 * np.log10(pa.in_percentile(0.99) / 8000.0)) < 0.2
    assert pa.in_percentile(1.0) > 8000.0 * 1.5          # q = 1 is the maximum bin
    assert fxm.EnvelopePA(FS, 32767.0, 0.0).in_percentile(0.999) == 0.0


# ------------------------------------------------------------------ the analytic output
@pytest.mark.parametrize("fs,band", [(48000, (150.0, 2900.0)), (48000, (300.0, 2700.0)),
                                     (8000, (150.0, 2900.0)), (8000, (300.0, 2700.0))],
                         ids=["48k-data", "48k-300", "8k-data", "8k-300"])
@pytest.mark.parametrize("p,backoff_db", [(0.0, 5.0), (2.0, 3.0)], ids=["hard", "rapp2"])
def test_analytic_output_is_the_wanted_sideband_of_the_pa_output(p, backoff_db, fs, band):
    """analytic=True also hands on the complex signal the PA transmits in the wanted
    sideband, for a fade or frequency shift to multiply. Checked as a complex
    signal against the FFT reference: both parts, not a power. Every transformer
    length in use (511/255 at 48 kHz, 85/43 at 8 kHz), each with a signal that
    fills its band."""
    FS = fs
    x = band_noise(FS, band[0], band[1], 4.0, seed=11)
    z = fft_analytic(x)
    vsat = np.percentile(np.abs(z), 99.99) * 10 ** (-backoff_db / 20)
    pa = fxm.EnvelopePA(FS, vsat, p, analytic=True, band=band)
    out, zo = [], []
    for k in range(0, len(x), 1024):
        out.append(pa.process(x[k:k + 1024]))
        zo.append(pa.z_out.copy())
    out, zo = np.concatenate(out), np.concatenate(zo)
    assert np.array_equal(zo.real, out), "the real part is the audio the PA returns"
    ref = wanted_sideband(z * am_am(np.abs(z), vsat, p))
    d, e = pa.gdelay, FS // 2
    got, want = zo[d + e:-e], ref[e:-e - d]
    err_db = 10 * np.log10(np.sum(np.abs(got - want) ** 2) / np.sum(np.abs(want) ** 2))
    assert err_db < -40.0, f"analytic output is {err_db:.1f} dB from the reference"
    # and it IS analytic where a receiver listens: next to nothing in the mirror
    # image of the passband. (What is left below the carrier, 47 to 54 dB down in
    # all, sits between 0 Hz and -lo and, at 8 kHz, next to -fs/2: the two
    # transition bands of the transformer, holding distortion products only.)
    spec = np.abs(np.fft.fft(got * np.hanning(len(got)))) ** 2
    f = np.fft.fftfreq(len(got), 1.0 / FS)
    mirror = spec[(f < -band[0]) & (f > -band[1])].sum() / spec.sum()
    assert 10 * np.log10(mirror) < -60.0
    assert 10 * np.log10(spec[f < 0].sum() / spec.sum()) < -45.0


def test_analytic_output_costs_nothing_unless_asked_for_and_fold_has_none():
    pa = fxm.EnvelopePA(FS, VSAT, 2.0)
    pa.process(two_tone(VSAT)[:1024])
    assert pa.z_out is None and not pa.analytic
    with pytest.raises(ValueError, match="fold"):
        fxm.EnvelopePA(FS, VSAT, 2.0, sideband=False, analytic=True)


# ------------------------------------------------------------------ sized to the TX band
@pytest.mark.parametrize("fs,band,taps", [
    (48000, None, 511), (48000, (150.0, 2900.0), 511), (48000, (300.0, 2700.0), 255),
    (48000, (300.0, 2400.0), 255), (48000, (200.0, 2800.0), 383),
    (48000, (100.0, 2900.0), 511), (48000, (600.0, 2400.0), 255),
    (8000, None, 85), (8000, (150.0, 2900.0), 85), (8000, (300.0, 2700.0), 43),
    (8000, (300.0, 3800.0), 63),            # the HIGH edge is 200 Hz from Nyquist
    (8000, (300.0, 3900.0), 85),            # 100 Hz from Nyquist: full length
])
def test_taps_follow_the_narrower_guard_band(fs, band, taps):
    assert fxm.envelope_pa_taps(fs, band=band) == taps


@pytest.mark.parametrize("fs", [48000, 8000])
@pytest.mark.parametrize("p,backoff_db", [(0.0, 5.0), (2.0, 3.0)], ids=["hard", "rapp2"])
def test_band_sized_pa_is_as_accurate_at_300_hz_as_the_full_one_at_150(fs, p, backoff_db):
    """Half the delay for a 300 Hz band edge must not cost accuracy. Streaming PA
    against the FFT reference, distortion compared per sub-band after the receive
    filter, down to the lowest sixth of an octave above the edge (where a
    too-short transformer reads 1.4 dB low: 127 taps at 48 kHz does)."""
    from scipy.signal import butter, sosfilt
    lo, hi = 300.0, 2700.0
    sos = butter(6, [lo, hi], btype="band", fs=fs, output="sos")
    x = sosfilt(sos, band_noise(fs, 50, 3600, 6.0, seed=5))
    z = fft_analytic(x)
    vsat = np.percentile(np.abs(z), 99.99) * 10 ** (-backoff_db / 20)
    ref = wanted_sideband(z * am_am(np.abs(z), vsat, p)).real
    pa = fxm.EnvelopePA(fs, vsat, p, band=(lo, hi))
    assert abs(pa.delay_ms - 5.3) < 0.1
    y = run(pa, x)
    d, e = pa.gdelay, fs // 2
    ya, yr, xr = y[d + e:-e], ref[e:-e - d], x[e:-e - d]
    da, dr = sosfilt(sos, ya - xr)[e:], sosfilt(sos, yr - xr)[e:]
    f = np.fft.rfftfreq(len(da), 1.0 / fs)
    A, R = np.abs(np.fft.rfft(da)) ** 2, np.abs(np.fft.rfft(dr)) ** 2
    for a, b in ((lo, lo * 7 / 6), (lo * 7 / 6, lo * 4 / 3), (lo * 4 / 3, lo * 2),
                 (lo * 2, hi)):
        m = (f >= a) & (f < b)
        off = 10 * np.log10(A[m].sum() / R[m].sum())
        assert abs(off) < 0.1, f"distortion in {a:.0f}-{b:.0f} Hz is {off:+.2f} dB off"
