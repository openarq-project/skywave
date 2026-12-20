"""Tests for hfchan -- the codec2 `ch`-compatible one-way channel filter.

Correctness: the `--No` bridge (added real-noise level + reported SNR3k), bit-exact
determinism from --seed, ragged-tail handling, near-passthrough baseline, and that
each skywave-extra stage runs. Reference (golden) check: when the codec2 `ch`
binary is present, hfchan's reported SNR3k must match ch's within a tight gate at
matching --No -- ch is the community-standard reference this tool is compatible with.

Run:  cd skywave && python3 -m pytest tests/test_hfchan.py -q
"""
import os
import re
import subprocess

import numpy as np
import pytest

from skywave import hfchan

FS = 8000
CH_BIN = os.path.expanduser("~/tools/mercury/modem/freedv/ch")


def _tone(path, amp=8000.0, freq=1000.0, secs=6.0, fs=FS):
    t = np.arange(int(fs * secs)) / fs
    (amp * np.sin(2 * np.pi * freq * t)).astype("<i2").tofile(path)
    return amp * amp / 2.0                      # real signal power A^2/2


def _run(inp, outp, *args):
    """Call hfchan in-process; return captured stderr stats text."""
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        hfchan.main([str(inp), str(outp), *map(str, args)])
    return buf.getvalue()


def _snr3k(stats_text):
    m = re.search(r"SNR3k\(dB\):\s*([-\d.]+)", stats_text)
    return float(m.group(1)) if m else None


@pytest.mark.parametrize("nodb", [-40.0, -30.0, -20.0])
def test_no_bridge_noise_level(tmp_path, nodb):
    """Added real-noise variance == Fs*No/2, and reported SNR3k == the ch formula
    10log10(2*Psig/(No*3000)). No fade/clip/ssbfilt so out = in + noise exactly."""
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    p_in = _tone(inp)
    # legacy: the difference out - in is only the noise when there is no TX filter delay
    stats = _run(inp, outp, "--tx-chain", "legacy", "--No", nodb, "--ssbfilt", 0, "--seed", 7)

    x = np.fromfile(inp, dtype="<i2").astype(np.float64)
    y = np.fromfile(outp, dtype="<i2").astype(np.float64)
    n = min(len(x), len(y))
    noise = y[:n] - x[:n]
    No = 10.0 ** (nodb / 10.0) * 1e6
    assert np.var(noise) == pytest.approx(FS * No / 2.0, rel=0.05)

    expected_snr = 10.0 * np.log10(2.0 * p_in / (No * 3000.0))
    assert _snr3k(stats) == pytest.approx(expected_snr, abs=0.1)


def test_determinism(tmp_path):
    inp = tmp_path / "in.raw"
    _tone(inp)
    a, b, c = (tmp_path / f"{s}.raw" for s in "abc")
    _run(inp, a, "--No", -15, "--mpp", "--seed", 1, "--quiet")
    _run(inp, b, "--No", -15, "--mpp", "--seed", 1, "--quiet")
    _run(inp, c, "--No", -15, "--mpp", "--seed", 2, "--quiet")
    ya = np.fromfile(a, dtype="<i2")
    yb = np.fromfile(b, dtype="<i2")
    yc = np.fromfile(c, dtype="<i2")
    assert np.array_equal(ya, yb)               # same seed -> bit-identical
    assert not np.array_equal(ya, yc)           # different seed -> different realization


def test_ragged_tail_length(tmp_path):
    """Input length not a multiple of --block yields exactly that many samples out."""
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    n = 8000 * 3 + 137                          # deliberately not a block multiple
    (1000.0 * np.sin(2 * np.pi * 1000 * np.arange(n) / FS)).astype("<i2").tofile(inp)
    _run(inp, outp, "--No", -30, "--block", 1024, "--quiet")
    assert len(np.fromfile(outp, dtype="<i2")) == n


def test_clean_baseline_is_near_passthrough(tmp_path):
    """No=-100, no impairments, ssbfilt off -> output tracks input within LSBs."""
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    _tone(inp)
    # legacy: sample-exact passthrough; the rig chain delays and TX-filters the output
    _run(inp, outp, "--tx-chain", "legacy", "--No", -100, "--ssbfilt", 0, "--quiet")
    x = np.fromfile(inp, dtype="<i2").astype(np.float64)
    y = np.fromfile(outp, dtype="<i2").astype(np.float64)
    assert np.abs(y - x).max() < 16.0


def test_fade_changes_signal_preserves_power(tmp_path):
    """--mpp fade alters the waveform but WattersonChannel normalizes average power,
    so clean-vs-faded RMS stays close over a long wideband exposure. A WIDEBAND input
    (not a tone) is used so the frequency-SELECTIVE 2-tap fade averages across the band
    rather than parking the single tone in a comb notch; the residual spread is the
    honest finite-window temporal fading variance (the ensemble normalization itself is
    proven in test_watterson_verify.py). Gate 2 dB, deterministic seed."""
    inp, clean, faded = (tmp_path / f"{s}.raw" for s in ("in", "clean", "faded"))
    rng = np.random.default_rng(0)
    (rng.standard_normal(FS * 20) * 4000.0).astype("<i2").tofile(inp)   # wideband, 20 s
    _run(inp, clean, "--No", -100, "--ssbfilt", 0, "--quiet")
    _run(inp, faded, "--No", -100, "--ssbfilt", 0, "--mpp", "--seed", 3, "--quiet")
    yc = np.fromfile(clean, dtype="<i2").astype(np.float64)
    yf = np.fromfile(faded, dtype="<i2").astype(np.float64)
    assert not np.array_equal(yc.astype("<i2"), yf.astype("<i2"))
    rms_c = np.sqrt(np.mean(yc ** 2))
    rms_f = np.sqrt(np.mean(yf ** 2))
    assert abs(20 * np.log10(rms_f / rms_c)) < 2.0


@pytest.mark.parametrize("extra", [
    ["--agc", "data"], ["--impulsive-vd", "6"], ["--qrm-occ", "0.3,12"],
    ["--pa-rapp", "2"], ["--fade", "poor"], ["--freq", "20"],
])
def test_extras_run(tmp_path, extra):
    """Each skywave-extra stage produces well-formed output of the input length."""
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    _tone(inp)
    n_in = len(np.fromfile(inp, dtype="<i2"))
    _run(inp, outp, "--No", -20, "--quiet", *extra)
    y = np.fromfile(outp, dtype="<i2")
    assert len(y) == n_in
    assert np.all(np.abs(y) <= 32767)


def test_noise_env_scales_floor(tmp_path):
    """--noise-env raises the noise floor by the P.372 man-made delta relative to the
    quiet-rural @7MHz anchor --No sets. City@7MHz should add noise power == the delta
    of the ch table (76.8 vs 53.6 quiet at c, common d) => added-noise std ratio matches
    10^(delta/20); quiet@7MHz is the anchor (~0 dB change)."""
    inp = tmp_path / "in.raw"
    _tone(inp)

    def noise_std_of(env, band=7.0):
        # --No far below the rail so even city (+~24 dB) stays unclipped and the
        # measured (out-in) noise std reflects the injected level, not the int16 rail.
        outp = tmp_path / f"o_{env}_{band}.raw"
        # legacy: out - in is the injected noise only when the chain adds no delay
        args = ["--tx-chain", "legacy", "--No", -55, "--ssbfilt", 0, "--seed", 7]
        if env != "anchor":
            args += ["--noise-env", env, "--band-mhz", band]
        _run(inp, outp, *args)
        x = np.fromfile(inp, dtype="<i2").astype(np.float64)
        y = np.fromfile(outp, dtype="<i2").astype(np.float64)
        n = min(len(x), len(y))
        return np.std(y[:n] - x[:n])

    base = noise_std_of("anchor")
    quiet = noise_std_of("quiet")
    city = noise_std_of("city")
    # quiet @ 7 MHz IS the anchor -> no change
    assert quiet == pytest.approx(base, rel=0.05)
    # city delta at 7 MHz: (76.8 - 27.7*log10(7)) - (53.6 - 28.6*log10(7))
    delta = (76.8 - 27.7 * np.log10(7.0)) - (53.6 - 28.6 * np.log10(7.0))
    assert 20 * np.log10(city / base) == pytest.approx(delta, abs=0.3)
    assert city > base                                   # busier env = higher floor


@pytest.mark.skipif(not os.path.exists(CH_BIN), reason="codec2 ch binary not present")
@pytest.mark.parametrize("nodb", [-40, -30, -20])
def test_cross_check_snr3k_vs_ch_binary(tmp_path, nodb):
    """Golden/reference: reported SNR3k matches codec2 ch within 0.1 dB (ssbfilt off,
    AWGN only -- isolates the --No bridge, the one number that must be drop-in)."""
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    _tone(inp)
    ch = subprocess.run([CH_BIN, str(inp), str(outp), "--No", str(nodb), "--ssbfilt", "0"],
                        capture_output=True, text=True)
    ch_snr = _snr3k(ch.stderr)
    hf_snr = _snr3k(_run(inp, outp, "--No", nodb, "--ssbfilt", 0, "--seed", 7))
    assert ch_snr is not None and hf_snr is not None
    assert hf_snr == pytest.approx(ch_snr, abs=0.1)


# ---------------------------------------------------------------------------
# --tx-chain: the legacy pins, and the rig-order transmit chain (2026-12-14)
# ---------------------------------------------------------------------------
import hashlib                                                   # noqa: E402

F1, F2 = 1000.0, 1270.0          # see tests/test_envelope_pa.py for why not 1200


def _two_tone(path, pep, secs=3.0, fs=FS, f1=F1, f2=F2):
    t = np.arange(int(fs * secs)) / fs
    x = (pep / 2) * np.cos(2 * np.pi * f1 * t) + (pep / 2) * np.cos(2 * np.pi * f2 * t + 0.3)
    np.round(x).astype("<i2").tofile(path)


def _lines_db(path, freqs, fs=FS):
    """Line amplitudes (dB) from the last whole second of an int16 file."""
    y = np.fromfile(path, dtype="<i2").astype(np.float64)[-fs:]
    spec = np.abs(np.fft.rfft(y)) * 2.0 / len(y)
    return {f: 20 * np.log10(spec[int(round(f))] + 1e-30) for f in freqs}


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


# args -> sha256 of the output, recorded before --tx-chain existed (506047d)
HFCHAN_LEGACY_PINS = {
    ("--No", "-20", "--pa-rapp", "2,16000", "--seed", "3"): "46263adb2ced45913eb3041f60f3329f536d8a47d7f6c010d89a897f67bf0169",
    ("--No", "-25", "--clip", "12000", "--mpp", "--seed", "3", "--dur", "30"): "d40803205b574390e79038498a61dcf20e849fa3daf01eb42f3f887b1c5abc5b",
    ("--No", "-30", "--agc", "--seed", "3"): "9233d1150732e7501ec6c739adeadfba92d34955b3b55041fe4d502eba6997e8",
}


@pytest.mark.parametrize("args", sorted(HFCHAN_LEGACY_PINS), ids=lambda a: a[2])
def test_legacy_output_is_pinned(tmp_path, args):
    """The legacy chain, NAMED, still gives the recorded bytes. The unset case is
    the rig chain now (tests/test_default_chain.py::test_hfchan_default_is_the_rig_chain)."""
    inp = tmp_path / "in.raw"
    _two_tone(inp, 24000.0)
    for extra in (("--tx-chain", "legacy"),):
        outp = tmp_path / "out.raw"
        _run(inp, outp, *args, *extra, "--quiet")
        assert _sha(outp) == HFCHAN_LEGACY_PINS[args], f"legacy hfchan output moved {extra}"


def test_rig_pa_makes_imd3_and_no_inband_harmonics(tmp_path):
    """The contrast the flag exists for, at hfchan's native 8 kHz: under rig the
    Rapp PA acts on the envelope (2f1-f2 present, 3f1 / 2f1+f2 / f1+2f2 / 3f2
    absent); the legacy --pa-rapp acts on samples and makes all of them. The
    floor here is int16 output quantisation, hence 60 dB and not the 80 dB the
    stage itself meets (tests/test_envelope_pa.py)."""
    inp = tmp_path / "in.raw"
    vsat = 20000.0
    _two_tone(inp, vsat)
    odd_sums = (3 * F1, 2 * F1 + F2, F1 + 2 * F2, 3 * F2)
    freqs = (F1, 2 * F1 - F2, 2 * F2 - F1) + odd_sums
    rig, leg = tmp_path / "rig.raw", tmp_path / "leg.raw"
    _run(inp, rig, "--tx-chain", "rig", "--tx-ssbfilt", "off", "--pa-rapp", f"2,{vsat:g}",
         "--ssbfilt", 0, "--quiet")
    # legacy named: the sample-acting PA is the contrast
    _run(inp, leg, "--tx-chain", "legacy", "--pa-rapp", f"2,{vsat:g}", "--ssbfilt", 0, "--quiet")
    r, l = _lines_db(rig, freqs), _lines_db(leg, freqs)
    assert r[2 * F1 - F2] - r[F1] > -30.0 and r[2 * F2 - F1] - r[F1] > -30.0
    for f in odd_sums:
        assert r[f] - r[F1] < -60.0, f"rig PA made an in-band product at {f:g} Hz"
        assert l[f] - l[F1] > -45.0, f"legacy PA should show {f:g} Hz"


def test_rig_clip_is_a_hard_envelope_limit(tmp_path):
    """--clip under rig is the PA's hard limit: no IMD below the ceiling, IMD above."""
    inp = tmp_path / "in.raw"
    _two_tone(inp, 12000.0)
    under, over = tmp_path / "u.raw", tmp_path / "o.raw"
    common = ("--tx-chain", "rig", "--tx-ssbfilt", "off", "--ssbfilt", 0)
    _run(inp, under, *common, "--clip", 16000, "--quiet")
    stats = _run(inp, over, *common, "--clip", 9000)
    f3 = 2 * F1 - F2
    u, o = _lines_db(under, (F1, f3)), _lines_db(over, (F1, f3))
    assert u[f3] - u[F1] < -60.0
    assert o[f3] - o[F1] > -30.0
    m = re.search(r"peak\.+:\s*([\d.]+)", stats)
    assert float(m.group(1)) <= 9000.0 + 0.01, "the reported peak is the RF envelope"
    assert float(re.search(r"clipped\.:\s*([\d.]+)%", stats).group(1)) > 5.0
    assert "tx_chain: rig" in stats and "env-hard@9000" in stats


def test_rig_tx_filter_is_the_data_passband_by_default(tmp_path):
    inp = tmp_path / "in.raw"
    t = np.arange(FS * 3) / FS
    (6000 * np.sin(2 * np.pi * 200.0 * t) + 6000 * np.sin(2 * np.pi * 3600.0 * t)
     ).astype("<i2").tofile(inp)
    filt, flat = tmp_path / "f.raw", tmp_path / "n.raw"
    _run(inp, filt, "--tx-chain", "rig", "--ssbfilt", 0, "--quiet")
    _run(inp, flat, "--tx-chain", "rig", "--tx-ssbfilt", "off", "--ssbfilt", 0, "--quiet")
    f, n = _lines_db(filt, (200.0, 3600.0)), _lines_db(flat, (200.0, 3600.0))
    assert abs(f[200.0] - n[200.0]) < 1.0, "200 Hz is inside the 150-2900 Hz data filter"
    assert f[3600.0] < n[3600.0] - 20.0, "3600 Hz is outside it"
    narrow = tmp_path / "w.raw"
    _run(inp, narrow, "--tx-chain", "rig", "--tx-ssbfilt", "300,2700", "--ssbfilt", 0,
         "--quiet")
    assert _lines_db(narrow, (200.0,))[200.0] < n[200.0] - 6.0


def test_rig_alc_overshoots_the_burst_head(tmp_path):
    inp = tmp_path / "in.raw"
    _tone(inp, amp=4000.0, secs=2.0)
    base, alc = tmp_path / "b.raw", tmp_path / "a.raw"
    common = ("--tx-chain", "rig", "--tx-ssbfilt", "off", "--ssbfilt", 0, "--quiet")
    _run(inp, base, *common)
    _run(inp, alc, *common, "--tx-alc", "6,10")
    b = np.fromfile(base, dtype="<i2").astype(np.float64)
    a = np.fromfile(alc, dtype="<i2").astype(np.float64)
    head = slice(96, 176)                       # 12-22 ms in: past the 10.6 ms PA delay
    tail = slice(FS, FS + 800)
    assert np.std(a[head]) / np.std(b[head]) > 1.25, "the head carries the overshoot"
    assert np.std(a[tail]) / np.std(b[tail]) == pytest.approx(1.0, abs=0.01)


@pytest.mark.parametrize("args,needle", [
    # rig-only flags are refused under the legacy chain (named: unset is rig now)
    (("--tx-chain", "legacy", "--tx-alc", "3"), "--tx-chain rig"),
    (("--tx-chain", "legacy", "--tx-sideband", "fold"), "--tx-chain rig"),
    (("--tx-chain", "legacy", "--tx-ssbfilt", "300,2700"), "--tx-chain rig"),
    (("--tx-chain", "rig", "--pa-rapp", "2", "--clip", "9000"), "--pa-rapp"),
    (("--tx-chain", "rig", "--tx-ssbfilt", "2900,150"), "--tx-ssbfilt"),
    (("--tx-chain", "rig", "--clip", "40000"), "(0, 32767]"),
    (("--tx-chain", "rig", "--pa-rapp", "2,40000"), "(0, 32767]"),
    (("--tx-chain", "rig", "--pa-rapp", "2,0"), "(0, 32767]"),
    (("--tx-chain", "legacy", "--tx-alc-loop", "modern"), "--tx-chain rig"),
    (("--tx-chain", "rig", "--tx-alc-loop", "modern", "--tx-alc", "3"), "--tx-alc-loop"),
    (("--tx-chain", "rig", "--tx-alc-loop", "vintage"), "--tx-alc-loop"),
    (("--tx-chain", "rig", "--tx-alc-loop", "modern,-1"), "--tx-alc-loop"),
    (("--tx-chain", "rig", "--tx-alc-loop", "modern,3,2"), "--tx-alc-loop"),
    (("--tx-chain", "rig", "--tx-alc-loop", "modern,nan"), "--tx-alc-loop"),
    (("--tx-chain", "rig", "--tx-alc-loop", "modern,3,nan"), "--tx-alc-loop"),
    (("--tx-chain", "rig", "--tx-alc-loop", "modern,inf"), "--tx-alc-loop"),
    (("--tx-chain", "rig", "--tx-alc-loop", "modern,3,-1,inf"), "--tx-alc-loop"),
])
def test_rig_flag_conflicts_exit(tmp_path, args, needle):
    inp = tmp_path / "in.raw"
    _tone(inp, secs=0.2)
    with pytest.raises(SystemExit) as e:
        _run(inp, tmp_path / "o.raw", *args)
    assert needle in str(e.value)


def test_profile_selects_the_rig_chain(tmp_path):
    from skywave import channel_profile
    prof = tmp_path / "rig.toml"
    prof.write_text('[tx]\nchain = "rig"\npa_rapp_p = 2\nalc_db = 3\n')
    d = channel_profile.to_hfchan_defaults(channel_profile.load_profile(str(prof)))
    assert d["tx_chain"] == "rig" and d["alc"] == "3" and d["pa_rapp"] == "2"
    # a profile that names no chain still maps alc_db (--tx-chain rig may be typed);
    # hfchan drops it when the run is legacy
    prof.write_text('[tx]\nalc_db = 3\n')
    d = channel_profile.to_hfchan_defaults(channel_profile.load_profile(str(prof)))
    assert d["alc"] == "3" and "tx_chain" not in d
    inp = tmp_path / "in.raw"
    _tone(inp, secs=0.5)
    prof.write_text('[tx]\nchain = "rig"\nalc_db = 3\n')
    assert "tx_chain: rig" in _run(inp, tmp_path / "o.raw", "--profile", prof)


def test_the_loop_reports_its_cut_and_says_when_it_did_nothing(tmp_path):
    """A signal that never reaches the loop's level passes at fixed gain. The
    simulator's rows show that (alc_min_drive_db); hfchan says it on stderr."""
    inp = tmp_path / "in.raw"
    common = ("--tx-chain", "rig", "--tx-ssbfilt", "off", "--ssbfilt", 0,
              "--tx-alc-loop", "ideal,3")
    _tone(inp, amp=8000.0)                       # 11300 after the drive; level 29204
    quiet = _run(inp, tmp_path / "q.raw", *common)
    assert "never reached the ALC loop" in quiet
    m = re.search(r"peak ([\d.]+) dB under", quiet)
    # the steady tone is 8.25 dB under; the peak the loop saw includes the hard
    # start of the tone, which the Hilbert envelope overshoots by most of a dB
    assert m and 7.0 < float(m.group(1)) <= 8.26
    _tone(inp, amp=30000.0)                      # 3.2 dB over the level
    loud = _run(inp, tmp_path / "l.raw", *common)
    assert "never reached the ALC loop" not in loud
    m = re.search(r"alc loop cut: mean ([\d.]+) dB, max ([\d.]+) dB", loud)
    # the steady tone sits 3.23 dB over the level; the maximum is the tone's hard start
    assert m and 3.1 < float(m.group(1)) < 3.4 and float(m.group(1)) < float(m.group(2)) < 4.2
    plain = _run(inp, tmp_path / "p.raw", "--tx-chain", "rig", "--tx-ssbfilt", "off",
                 "--ssbfilt", 0)
    assert "alc loop" not in plain
    # modern lets 0.8 dB through at an onset. A tone 0.4 dB under the level whose
    # hard start pokes over it is never cut: fixed gain, and the stats say that too.
    t = np.arange(int(FS * 2.0)) / FS
    x = 29203.6 * 10 ** (-0.4 / 20) * np.sin(2 * np.pi * 1000.0 * t)
    x[-400:] *= np.linspace(1.0, 0.0, 400)
    x.astype("<i2").tofile(inp)
    onset = _run(inp, tmp_path / "n.raw", "--tx-chain", "rig", "--tx-ssbfilt", "off",
                 "--ssbfilt", 0, "--tx-alc-loop", "modern,0")
    assert "alc loop cut: none" in onset and "onset allowance" in onset
    assert "fixed gain" in onset and "never reached" not in onset


def test_profile_loop_follows_the_simulators_rules(tmp_path):
    """The same profile must mean the same thing to hfchan and to channel_sim."""
    prof = tmp_path / "loop.toml"
    inp = tmp_path / "in.raw"
    _tone(inp, secs=0.5)
    out = tmp_path / "o.raw"
    # alc_db = 0 is no onset stage, so it does not conflict with the loop
    prof.write_text('[tx]\nchain = "rig"\nalc_db = 0\nalc_loop = "modern"\n')
    assert "alc: loop:modern(" in _run(inp, out, "--profile", prof)
    # the loop on the legacy chain is refused, whoever asked for it
    # (legacy named on the command line: a chainless profile resolves to rig now)
    prof.write_text('[tx]\nalc_loop = "modern"\n')
    with pytest.raises(SystemExit) as e:
        _run(inp, out, "--profile", prof, "--tx-chain", "legacy")
    # ... and the message names what asked: the profile, not a flag nobody typed
    assert "[tx] alc_loop" in str(e.value) and "--tx-chain rig" in str(e.value)
    with pytest.raises(SystemExit) as e:
        _run(inp, out, "--tx-chain", "legacy", "--tx-alc-loop", "modern")
    assert "--tx-alc-loop" in str(e.value) and "--tx-chain rig" in str(e.value)
    # an explicit off switches a profile's loop off, and off leaves its knobs inert
    prof.write_text('[tx]\nchain = "rig"\nalc_loop = "modern"\nalc_loop_drive_db = 6\n')
    assert "alc: off" in _run(inp, out, "--profile", prof, "--tx-alc-loop", "off")
    prof.write_text('[tx]\nchain = "rig"\nalc_loop = "off"\nalc_loop_drive_db = 6\n')
    assert "alc: off" in _run(inp, out, "--profile", prof)
    # the loop's numbers with no loop named anywhere are the simulator's refusal
    for chain in ('chain = "rig"\n', ''):
        prof.write_text(f'[tx]\n{chain}alc_loop_drive_db = 6\n')
        with pytest.raises(SystemExit) as e:
            _run(inp, out, "--profile", prof)
        assert "alc_loop_drive_db" in str(e.value) and "alc_loop" in str(e.value)
    # every way a profile can say off is off (the simulator gets "off" from each)
    for off in ('false', '"none"', '"0"', '""'):
        prof.write_text(f'[tx]\nchain = "rig"\nalc_loop = {off}\nalc_loop_drive_db = 6\n')
        assert "alc: off" in _run(inp, out, "--profile", prof), off
    # an empty name is "not set" on either chain, as an empty SIM_ALC_LOOP is
    assert "alc: off" in _run(inp, out, "--tx-chain", "rig", "--tx-alc-loop", "")
    assert "tx_chain" not in _run(inp, out, "--tx-chain", "legacy", "--tx-alc-loop", "")
    # -0 is 0
    assert "drive=+0dB" in _run(inp, out, "--tx-chain", "rig", "--tx-alc-loop", "modern,-0.0")


@pytest.mark.parametrize("profile,sim_env,args", [
    # the name is overridden, the profile's drive stays (the simulator applies a
    # profile one knob at a time)
    ('chain = "rig"\nalc_loop = "modern"\nalc_loop_drive_db = 6\n',
     {"SIM_ALC_LOOP": "legacy"}, ("--tx-alc-loop", "legacy")),
    ('chain = "rig"\nalc_loop = "modern"\nalc_loop_drive_db = 6\n',
     {"SIM_ALC_LOOP": "modern"}, ("--tx-alc-loop", "modern")),
    # a profile's off loop still supplies its numbers to a loop named over it
    ('chain = "rig"\nalc_loop = "off"\nalc_loop_drive_db = 8\n',
     {"SIM_ALC_LOOP": "legacy"}, ("--tx-alc-loop", "legacy")),
    # a typed number replaces that number only
    ('chain = "rig"\nalc_loop = "modern"\nalc_loop_drive_db = 6\nalc_loop_level_db = -3\n'
     'alc_loop_release_ms = 300\n',
     {"SIM_ALC_LOOP": "legacy", "SIM_ALC_LOOP_DRIVE_DB": "4"}, ("--tx-alc-loop", "legacy,4")),
    # the profile alone
    ('chain = "rig"\nalc_loop = "modern"\nalc_loop_drive_db = 6\nalc_loop_level_db = -3\n',
     {}, ()),
], ids=["name-over", "same-name", "over-off", "one-number", "profile-only"])
def test_profile_loop_with_an_override_matches_the_simulator(tmp_path, profile, sim_env, args):
    """A profile's loop plus an override on top: hfchan and channel_sim run the same
    loop and transmit the same samples. (hfchan used to replace the profile's whole
    loop with the typed flag, so the profile's drive was lost: seventh review.)"""
    from test_tx_chain_order import load_shipped, tx_only_link, drive
    from test_envelope_pa import band_noise
    prof = tmp_path / "p.toml"
    prof.write_text("[tx]\n" + profile)
    x = np.zeros(8000 * 2)
    x[3000:] = np.round(band_noise(8000, 300, 2700, 2.0, seed=4, rms=5000.0))[3000:]
    x = x[:len(x) // 1024 * 1024]
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    x.astype("<i2").tofile(inp)
    _run(inp, outp, "--profile", prof, "--pa-rapp", "2,16000", "--gain", "2.0",
         "--sigma", "0", "--ssbfilt", "0", "--quiet", *args)
    got = np.fromfile(outp, dtype="<i2").astype(np.float64)
    cs = load_shipped(SIM_PROFILE=str(prof), SIM_FS="8000", SIM_NCH="1", SIM_PA_P="2",
                      SIM_PA_VSAT="16000", TXGAIN="2.0", SKYW_TXGAIN_CHAIN="rig",
                      SIM_RX_PAD_DB="0",
                      SIM_LINK_DELAY_MS="0", **sim_env)
    link = tx_only_link(cs)
    assert link.pa.alc is not None
    want = drive(link, cs, x)
    assert np.max(np.abs(got)) > 8000
    assert np.max(np.abs(got - want)) <= 1.0, "the two front-ends disagree"


def test_profile_chain_typo_is_refused(tmp_path):
    """argparse's choices do not see a profile default; channel_sim refuses the same
    profile, so hfchan must not quietly run legacy."""
    prof = tmp_path / "typo.toml"
    prof.write_text('[tx]\nchain = "rigg"\n')
    inp = tmp_path / "in.raw"
    _tone(inp, secs=0.2)
    with pytest.raises(SystemExit) as e:
        _run(inp, tmp_path / "o.raw", "--profile", prof)
    assert "rigg" in str(e.value)


def test_rig_profile_overridden_to_legacy_drops_its_alc(tmp_path):
    """--tx-chain legacy over a rig profile with alc_db: the ALC goes with the chain
    (it used to exit blaming an --tx-alc the user never typed). A typed --tx-alc under
    legacy is still refused."""
    prof = tmp_path / "rig.toml"
    prof.write_text('[tx]\nchain = "rig"\nalc_db = 3\n')
    inp = tmp_path / "in.raw"
    _tone(inp, secs=0.5)
    stats = _run(inp, tmp_path / "o.raw", "--profile", prof, "--tx-chain", "legacy")
    assert "tx_chain: rig" not in stats
    with pytest.raises(SystemExit):
        _run(inp, tmp_path / "o.raw", "--profile", prof, "--tx-chain", "legacy",
             "--tx-alc", "3")


def test_abbreviated_alc_under_legacy_is_still_refused(tmp_path):
    prof = tmp_path / "rig.toml"
    prof.write_text('[tx]\nchain = "rig"\nalc_db = 3\n')
    inp = tmp_path / "in.raw"
    _tone(inp, secs=0.2)
    with pytest.raises(SystemExit):
        _run(inp, tmp_path / "o.raw", "--profile", prof, "--tx-chain", "legacy",
             "--tx-a", "5")


def test_base_flag_abbreviations_still_resolve(tmp_path):
    """The rig flags are all --tx-*: --pa (for --pa-rapp) and --a (for --agc) were
    unambiguous before them and must stay so."""
    inp = tmp_path / "in.raw"
    _tone(inp, secs=0.2)
    _run(inp, tmp_path / "o.raw", "--pa", "2,16000", "--a", "--quiet")


def test_profile_rig_bpf_is_the_tx_filter_under_rig_and_agc_off_is_off(tmp_path):
    from skywave import channel_profile
    from conftest import load_sim
    assert channel_profile.RIG_BPF_BANDS == load_sim().RIG_BPF_PRESETS
    prof = tmp_path / "p.toml"
    prof.write_text('[tx]\nchain = "rig"\n[rx]\nrig_bpf = "narrow"\nagc = "off"\n')
    d = channel_profile.to_hfchan_defaults(channel_profile.load_profile(str(prof)))
    assert d["tx_ssbfilt"] == "300,2400" and "agc" not in d
    prof.write_text('[tx]\nchain = "rig"\n[rx]\nrig_bpf = "off"\n')
    d = channel_profile.to_hfchan_defaults(channel_profile.load_profile(str(prof)))
    assert d["tx_ssbfilt"] == "off"
    prof.write_text('[rx]\nrig_bpf = "narrow"\n')            # no chain named: still mapped
    d = channel_profile.to_hfchan_defaults(channel_profile.load_profile(str(prof)))
    assert d["tx_ssbfilt"] == "300,2400" and "tx_chain" not in d


@pytest.mark.parametrize("extra_env,extra_args", [
    ({}, ()),
    ({"SIM_ALC_OVERSHOOT_DB": "3", "SIM_ALC_SETTLE_MS": "10"}, ("--tx-alc", "3,10")),
    ({"SIM_PA_SIDEBAND": "fold"}, ("--tx-sideband", "fold")),
    # the stages after the PA: both front-ends hand them the PA's complex output
    ({"SIM_WATTERSON": "poor", "SIM_FADE_SEED": "1223", "SIM_FADE_DUR_S": "30"},
     ("--fade", "poor", "--seed", "1234", "--dur", "30")),
    ({"SIM_FOFF_HZ": "10"}, ("--freq", "10")),
    ({"SIM_RIG_BPF": "default", "SIM_WATTERSON": "poor", "SIM_FADE_SEED": "1223",
      "SIM_FADE_DUR_S": "30"},
     ("--tx-ssbfilt", "300,2700", "--fade", "poor", "--seed", "1234", "--dur", "30")),
    # ... and with the fold, where both run the fade on the folded real signal
    ({"SIM_PA_SIDEBAND": "fold", "SIM_WATTERSON": "poor", "SIM_FADE_SEED": "1223",
      "SIM_FADE_DUR_S": "30"},
     ("--tx-sideband", "fold", "--fade", "poor", "--seed", "1234", "--dur", "30")),
    # the ALC levelling loop, inside the PA stage in both
    ({"SIM_ALC_LOOP": "modern"}, ("--tx-alc-loop", "modern")),
    ({"SIM_ALC_LOOP": "legacy", "SIM_ALC_LOOP_DRIVE_DB": "6", "SIM_ALC_LOOP_LEVEL_DB": "-3",
      "SIM_WATTERSON": "poor", "SIM_FADE_SEED": "1223", "SIM_FADE_DUR_S": "30"},
     ("--tx-alc-loop", "legacy,6,-3", "--fade", "poor", "--seed", "1234", "--dur", "30")),
], ids=["rapp", "alc", "fold", "fade", "foff", "band300+fade", "fold+fade",
        "alc-loop", "alc-loop+fade"])
def test_rig_chain_matches_the_simulators(tmp_path, extra_env, extra_args):
    """Same input, same knobs: hfchan --tx-chain rig and channel_sim SIM_TX_CHAIN=rig
    transmit the same samples (8 kHz mono, Rapp p=2 into compression, data filter).
    The simulator seeds its A->B fade with SIM_FADE_SEED + 11."""
    from test_tx_chain_order import load_shipped, tx_only_link, drive
    from test_envelope_pa import band_noise
    x = np.zeros(8000 * 2)
    x[3000:] = np.round(band_noise(8000, 300, 2700, 2.0, seed=4, rms=5000.0))[3000:]
    x = x[:len(x) // 1024 * 1024]
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    x.astype("<i2").tofile(inp)
    _run(inp, outp, "--tx-chain", "rig", "--pa-rapp", "2,16000", "--gain", "2.0",
         "--sigma", "0", "--ssbfilt", "0", "--quiet", *extra_args)
    got = np.fromfile(outp, dtype="<i2").astype(np.float64)
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_FS="8000", SIM_NCH="1", SIM_PA_P="2",
                      SIM_PA_VSAT="16000", TXGAIN="2.0", SKYW_TXGAIN_CHAIN="rig",
                      SIM_RX_PAD_DB="0",
                      SIM_LINK_DELAY_MS="0", **extra_env)
    want = drive(tx_only_link(cs), cs, x)
    assert np.max(np.abs(got)) > 8000
    assert np.max(np.abs(got - want)) <= 1.0, "the two front-ends disagree"


def test_rig_typed_over_a_chainless_profile_takes_the_profiles_alc_and_filter(tmp_path):
    """A profile that names no chain, run with --tx-chain rig: hfchan runs the ALC
    and the TX filter the simulator runs from the same profile under
    SIM_TX_CHAIN=rig. (It used to take them only when the PROFILE said rig, and
    quietly ran 150-2900 Hz with no ALC here.)"""
    from skywave import channel_profile
    from test_tx_chain_order import load_shipped, tx_only_link, drive
    from test_envelope_pa import band_noise
    prof = tmp_path / "p.toml"
    prof.write_text('[tx]\nalc_db = 3\n[rx]\nrig_bpf = "default"\n')
    x = np.zeros(8000 * 2)
    x[3000:] = np.round(band_noise(8000, 300, 2700, 2.0, seed=4, rms=5000.0))[3000:]
    x = x[:len(x) // 1024 * 1024]
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    x.astype("<i2").tofile(inp)
    stats = _run(inp, outp, "--profile", prof, "--tx-chain", "rig", "--pa-rapp",
                 "2,16000", "--gain", "2.0", "--sigma", "0", "--ssbfilt", "0")
    assert "tx_ssbfilt: 300-2700  alc: 3 " in stats
    got = np.fromfile(outp, dtype="<i2").astype(np.float64)
    env = channel_profile.to_sim_env(channel_profile.load_profile(str(prof)))
    assert env["SIM_RIG_BPF"] == "default" and env["SIM_ALC_OVERSHOOT_DB"] == "3"
    cs = load_shipped(SIM_TX_CHAIN="rig", SIM_FS="8000", SIM_NCH="1", SIM_PA_P="2",
                      SIM_PA_VSAT="16000", TXGAIN="2.0", SKYW_TXGAIN_CHAIN="rig",
                      SIM_RX_PAD_DB="0",
                      SIM_LINK_DELAY_MS="0", **env)
    want = drive(tx_only_link(cs), cs, x)
    assert np.max(np.abs(got)) > 8000
    assert np.max(np.abs(got - want)) <= 1.0, "the two front-ends disagree"
    # the same profile with the legacy chain NAMED is the legacy run it always was
    # (with no flag the chainless profile now runs rig too)
    legacy = _run(inp, outp, "--profile", prof, "--tx-chain", "legacy", "--sigma", "0",
                  "--ssbfilt", "0")
    assert "tx_chain" not in legacy
    plain = tmp_path / "plain.raw"
    _run(inp, plain, "--tx-chain", "legacy", "--sigma", "0", "--ssbfilt", "0")
    assert outp.read_bytes() == plain.read_bytes()


def test_rig_shift_adds_no_delay_and_the_pa_follows_the_tx_filter(tmp_path):
    """--tx-chain rig: a +10 Hz shift moves 1000 Hz to 1010 Hz, the output is late
    by the PA's delay and nothing more (the legacy shift adds its own Hilbert
    delay), and a TX filter that starts at 300 Hz halves the PA delay. (The fade
    is covered sample for sample by test_rig_chain_matches_the_simulators.)"""
    fs = 48000
    t = np.arange(fs * 3) / fs
    x = np.zeros(len(t))
    x[fs:] = 8000.0 * np.sin(2 * np.pi * 1000.0 * t[:-fs])      # starts at exactly 1.0 s
    inp, outp = tmp_path / "in.raw", tmp_path / "out.raw"
    x.astype("<i2").tofile(inp)

    def onset_ms(*args):
        stats = _run(inp, outp, "--Fs", fs, "--sigma", "0", "--ssbfilt", "0", *args)
        y = np.fromfile(outp, dtype="<i2").astype(np.float64)
        first = int(np.argmax(np.abs(y) > 2000.0))
        return 1000.0 * (first - fs) / fs, y, stats

    base, _y, stats = onset_ms("--tx-chain", "rig", "--tx-ssbfilt", "off")
    assert "delay=10.6ms" in stats
    shifted, y, _ = onset_ms("--tx-chain", "rig", "--tx-ssbfilt", "off", "--freq", "10")
    assert abs(shifted - base) < 0.1, "the shift must not add a delay under rig"
    spec = np.abs(np.fft.rfft(y[-fs:]))
    assert int(np.argmax(spec)) == 1010
    # legacy named: its Hilbert delay is the subject
    legacy0, _y, _ = onset_ms("--tx-chain", "legacy")
    legacy1, _y, _ = onset_ms("--tx-chain", "legacy", "--freq", "10")
    assert 2.0 < legacy1 - legacy0 < 3.2, "the legacy shift carries its 2.65 ms Hilbert delay"
    _d, _y, stats = onset_ms("--tx-chain", "rig", "--tx-ssbfilt", "300,2700")
    assert "delay=5.3ms" in stats
