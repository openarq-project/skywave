#!/usr/bin/env python3
"""Realism effects for channel_sim.

Every class here is stateful per channel direction, block-stream driven, and OFF
by default in channel_sim (the knob's env var unset/0 keeps the baseline bit-exact
— the classes are not even constructed). 
  FreqShift      SIM_FOFF_HZ           two-station LO mismatch (+iono Doppler)
  ClockSkew      SIM_CLOCK_PPM         soundcard sample-clock drift (per-burst)
  AlcOvershoot   SIM_ALC_OVERSHOOT_DB  TX burst-onset ALC overshoot
  RxAgc          SIM_RX_AGC            receiver AGC (burst-head gain error)
  ImpulsiveNoise SIM_NOISE_VD          P.372 Vd-calibrated non-Gaussian noise
  QrmGenerator   SIM_QRM_OCC           in-channel CW-Morse QRM + swept carrier
"""
import math

import numpy as np

from skywave.watterson import _hilbert_fir


class FreqShift:
    """Carrier-frequency offset on a real passband stream (static, ramped
    and/or sinusoidally wobbled).

    y(t) = Re{ z(t) * e^(j*phi(t)) } with z the analytic signal (FIR Hilbert,
    state carried across blocks; output delayed by the Hilbert group delay, same
    as the Watterson applicator) and phi the integral of the instantaneous
    offset. SIM_FOFF_HZ is the two-station DIFFERENTIAL: channel_sim applies
    +f on A->B and -f on B->A (opposing LO errors). Realistic values: typ
    +-7..15 Hz (TCXO pair), worst ~+-100 Hz (research doc Section 2 axis 10).

    Wobble (wobble_dev_hz/wobble_rate_hz): a sinusoidal term
    dev*sin(2*pi*rate*t) added to the instantaneous offset — the IONOS
    instrument's "FM DEVIATION"/"FM RATE" axes (HFSim_BFD_2_03.ino modes 9/10:
    a VLF sine on the down-mix LO; deck ladder dev 1..200 Hz, rate 0.1..20 Hz,
    usable with all channel types — VHF/UHF Doppler flutter and oscillator
    wobble modeling). Composes with the static offset and the ramp; phase stays
    continuous through the same integral."""

    def __init__(self, fs, foff_hz, hilbert_taps=255, ramp_to_hz=None, ramp_s=600.0,
                 wobble_dev_hz=0.0, wobble_rate_hz=0.0):
        self.fs = fs
        self.foff = float(foff_hz)
        # Optional slow carrier-drift ramp. The
        # instantaneous offset ramps linearly from foff_hz to ramp_to_hz over
        # ramp_s seconds, then holds — the measured ~1-2 Hz greyline drift
        # (magnitude literature-cited; the ramp schedule is ours). The phase is
        # the INTEGRAL of the instantaneous frequency, so a changing offset
        # stays phase-continuous (a per-block constant-freq would step-jump).
        self.ramp_to = None if ramp_to_hz is None else float(ramp_to_hz)
        self.ramp_samp = max(1.0, float(ramp_s) * fs)
        self.wdev = float(wobble_dev_hz)
        self.wrate = float(wobble_rate_hz)
        if self.wdev and self.wrate <= 0.0:
            raise ValueError("FreqShift wobble needs wobble_rate_hz > 0")
        self.h, self.gdelay = _hilbert_fir(hilbert_taps)
        self.hist_len = len(self.h)
        self.hist = np.zeros(self.hist_len, dtype=np.float64)
        self.t = 0
        self.phase = 0.0        # accumulated carrier phase (rad), for ramp continuity

    def _foff_at(self, t_samp):
        """Instantaneous offset (Hz) at absolute sample indices `t_samp`."""
        if self.ramp_to is None:
            f = np.full_like(t_samp, self.foff, dtype=np.float64)
        else:
            frac = np.clip(t_samp / self.ramp_samp, 0.0, 1.0)
            f = self.foff + (self.ramp_to - self.foff) * frac
        if self.wdev:
            f += self.wdev * np.sin((2.0 * np.pi * self.wrate / self.fs) * t_samp)
        return f

    def process(self, block):
        n = len(block)
        buf = np.concatenate((self.hist, block))
        imag_full = np.convolve(buf, self.h, mode="valid")
        base = self.hist_len - self.gdelay
        z = buf[base:base + n] + 1j * imag_full[base - self.gdelay:
                                                base - self.gdelay + n]
        if self.ramp_to is None and not self.wdev:
            # Static path: preserve the original formula EXACTLY (bit-exact
            # baseline — ph[k] = 2*pi*foff*(t+k)/fs).
            ph = (2.0 * np.pi * self.foff / self.fs) * (self.t + np.arange(n))
        else:
            # Ramp path: phase = cumulative integral of the (time-varying)
            # instantaneous frequency, so a changing offset stays
            # phase-continuous. Sampled at t+k+1 so the running accumulator
            # matches a constant-freq integral when ramp_to == foff.
            f = self._foff_at(self.t + np.arange(n) + 1)
            ph = self.phase + np.cumsum(2.0 * np.pi * f / self.fs)
            self.phase = float(ph[-1])
        out = np.real(z * np.exp(1j * ph))
        self.hist[:] = buf[-self.hist_len:]
        self.t += n
        return out

    def process_analytic(self, z):
        """Shift a block that is ALREADY the analytic signal: z * e^(j*phi), complex
        in and out, with the phase law of `process` and no Hilbert transformer (no
        group delay, no image at the band edge). channel_sim uses it under
        SIM_TX_CHAIN=rig, where the envelope PA supplies z; the caller takes the
        real part. Use one entry or the other on an instance."""
        n = len(z)
        if self.ramp_to is None and not self.wdev:
            ph = (2.0 * np.pi * self.foff / self.fs) * (self.t + np.arange(n))
        else:
            f = self._foff_at(self.t + np.arange(n) + 1)
            ph = self.phase + np.cumsum(2.0 * np.pi * f / self.fs)
            self.phase = float(ph[-1])
        self.t += n
        return z * np.exp(1j * ph)


class ClockSkew:
    """Sample-clock mismatch (SIM_CLOCK_PPM): stateful fractional resampler.

    Models the RECEIVER's ADC clock running (1 + ppm*1e-6) relative to the
    sender's DAC — accumulating symbol-timing skew proportional to burst length,
    a distinct mechanism from FreqShift's static tone offset. PER-BURST: the
    resampler clock resets at each burst onset (real modems re-acquire timing on
    every preamble, so inter-burst drift is invisible to them; what stresses the
    tracking loops is INTRA-burst drift = ppm x burst duration). The small slack
    prefill (default 20 ms << the 80 ms HD hangtime, so the HD deliver gate
    stays aligned) absorbs the read-ahead of a fast receiver clock; it bounds
    the max burst length at slack/(ppm*1e-6) (~133 s at 150 ppm) — beyond that
    the read head freezes on the last sample (glitch) rather than crashing.
    Realistic values: typ 10-50 ppm differential, worst ~150-200 (research doc
    axis 11)."""

    def __init__(self, fs, ppm, slack_ms=20.0, act_thresh=200.0, rearm_blocks=4):
        self.fs = fs
        self.rate = 1.0 + float(ppm) * 1e-6
        self.slack = max(2, int(round(slack_ms * 1e-3 * fs)))
        self.thresh = act_thresh
        self.rearm = rearm_blocks
        self.idle = rearm_blocks     # start re-armed
        self._reset()

    def _reset(self):
        self.buf = np.zeros(self.slack, dtype=np.float64)
        self.pos = 0.0

    def process(self, block):
        n = len(block)
        rms = math.sqrt(float(np.dot(block, block)) / n) if n else 0.0
        if rms > self.thresh:
            if self.idle >= self.rearm:
                self._reset()        # new burst: timing re-acquired, drift restarts
            self.idle = 0
        else:
            self.idle += 1
        self.buf = np.concatenate((self.buf, block))
        idx = self.pos + np.arange(n) * self.rate
        i0 = np.minimum(idx.astype(np.int64), len(self.buf) - 2)
        frac = np.minimum(idx - i0, 1.0)
        out = self.buf[i0] * (1.0 - frac) + self.buf[i0 + 1] * frac
        consumed = int(i0[-1]) if n else 0
        self.buf = self.buf[consumed:]
        self.pos = (idx[-1] - consumed) + self.rate if n else self.pos
        return out


class AlcOvershoot:
    """TX burst-onset ALC overshoot: gain(t) = 1 + (10^(dB/20)-1)*exp(-t/tau).

    Applied to the post-gain TX signal BEFORE the PA/clip stage, so the
    overshoot drives the existing nonlinearity harder on every burst head —
    exactly the measured behavior (IC-706MKII 130-145 W first-dit regardless of
    power setting; modern DSP rigs ~0.2-1 dB; research doc axis 12). Onset =
    block RMS rising past act_thresh after >= rearm_blocks of idle, so
    intra-burst gaps shorter than the re-arm window do NOT retrigger.
    SIM_ALC_OVERSHOOT_DB: +0.5 modern / +6 legacy. SIM_ALC_SETTLE_MS is the
    exponential time constant tau (settled by ~3*tau; measured range 2-30 ms)."""

    def __init__(self, fs, overshoot_db, settle_ms=10.0, nch=1,
                 act_thresh=200.0, rearm_blocks=4, rearm_s=None, sample_onset=False):
        self.fs = fs
        # sample_onset: start the decay at the burst's first sample instead of at
        # the start of the block it arrives in. Without it (the historical
        # behaviour, kept for the legacy chain so its output does not move) a
        # burst that begins part-way into a block gets only the tail of the
        # overshoot: with the 7 dB / 2 ms preset and 21 ms blocks the gain at the
        # burst's first sample is +7.0 dB when block-aligned, +2.5 dB an eighth
        # of a block in, +0.7 dB a quarter in and +0.05 dB from half a block
        # (measured 2026-12-14). Since bursts are not block-aligned, that is
        # most of the overshoot never reaching the PA.
        self.sample_onset = bool(sample_onset)
        self.amp = 10.0 ** (float(overshoot_db) / 20.0) - 1.0
        self.tau = max(1.0, float(settle_ms) * 1e-3 * fs)   # samples
        self.nch = nch
        self.thresh = act_thresh
        # The `legacy` preset's overshoot re-arms only after a LONG
        # silence (~5 s, IC-706MKII-class QEX measurement) — that cadence
        # matches HD ARQ turnaround, so every fresh burst after a turnaround
        # takes the full spike. rearm_s (samples, block-size-independent)
        # overrides the legacy block-count re-arm when set.
        self.rearm = rearm_blocks
        self.rearm_samp = float(rearm_s) * fs if rearm_s else 0.0  # 0 => block path
        self.idle = rearm_blocks                    # start re-armed (block path)
        self.idle_samp = self.rearm_samp            # start re-armed (sample path)
        self.burst_t = 0

    def process(self, w):
        """In-place on the interleaved float block; returns w."""
        frames = len(w) // self.nch
        rms = math.sqrt(float(np.dot(w, w)) / len(w)) if len(w) else 0.0
        if rms > self.thresh:
            rearmed = (self.idle_samp >= self.rearm_samp if self.rearm_samp > 0
                       else self.idle >= self.rearm)
            k0 = 0
            if rearmed:
                self.burst_t = 0                 # fresh burst: overshoot fires
                if self.sample_onset:            # ...from its first sample
                    hot = np.flatnonzero(np.abs(w[0::self.nch]) > self.thresh)
                    k0 = int(hot[0]) if hot.size else 0
            self.idle = 0
            self.idle_samp = 0
            if self.burst_t < 8.0 * self.tau and self.amp != 0.0:
                t = self.burst_t + np.arange(frames - k0, dtype=np.float64)
                g = np.ones(frames)
                g[k0:] = 1.0 + self.amp * np.exp(-t / self.tau)
                w *= np.repeat(g, self.nch)
            self.burst_t += frames - k0
        else:
            self.idle += 1
            self.idle_samp += frames
        return w


class AlcLoop:
    """The ALC as a levelling loop on the RF envelope (SIM_TX_CHAIN=rig only).

    A transmitter's ALC detects the PA's forward power and cuts the gain of a
    stage ahead of the PA until the envelope peak sits at the set power. It
    only cuts: a signal under the threshold passes untouched. `gain(mag)` takes
    a block of the envelope |z| and returns the gain a (0 < a <= 1) to put on
    z. EnvelopePA(alc=...) is the caller; the loop has no signal path of its
    own and adds no delay.

    The law, per sample, with cut = -20 log10(a):

        ceiling = level * (1 + (10^(overshoot_db/20) - 1) * exp(-t / settle))
        cut     = max(cut * exp(-1 / release), 20 log10(|z| / ceiling), 0)

      * Attack is instant: no sample passes above the ceiling. That is an
        idealisation. What a real loop lets through before it acts is modelled
        by the ceiling, not by an attack time constant.
      * Release is exponential in dB and runs through silence as well, so a gap
        of a few release times re-arms the loop and the next burst is levelled
        to its own peak. The one measured figure is 750 ms (IC-756Pro3,
        AB4OJ); published ranges run from 100 ms to several seconds.
      * The ceiling is the measured onset overshoot. t counts from a burst's
        first sample above `act_thresh` after at least `rearm_s` of silence
        (default 85 ms, four 1024-sample blocks at 48 kHz, as AlcOvershoot's
        block count). It starts `overshoot_db` above the threshold and decays
        onto it with time constant `settle_ms`: the same envelope as
        AlcOvershoot, as a ceiling instead of a boost. So the overshoot can
        never exceed the cut being applied (a burst 2 dB into the loop cannot
        overshoot by 7), and there is none without ALC action. Cut still held
        from the previous burst counts against it: the onset lets through only
        as much as the new burst needs MORE cut than is held once that cut
        has decayed over the gap (so a burst a little quieter than the last
        one can still overshoot), and never more than `overshoot_db`.

    Not modelled: the loop's AM/PM (the same gap as the PA's), and any gain
    change faster than the envelope. The gain is exact for any block size: the
    recursion is a running maximum, computed per block with no approximation.

    Cumulative statistics, over samples above `act_thresh`: `cut_db_mean`,
    `cut_db_max`. `stats_on = False` leaves blocks out of them (EnvelopePA sets
    it from its own `hist_on`, so both skip the same cold-start blocks)."""

    def __init__(self, fs, level, release_ms=750.0, overshoot_db=0.0, settle_ms=10.0,
                 rearm_s=None, act_thresh=200.0):
        self.fs = fs
        self.level = float(level)
        if self.level <= 0.0:
            raise ValueError("AlcLoop needs level > 0")
        self.release_ms = max(1.0, float(release_ms))
        self.rel = self.release_ms * 1e-3 * fs             # samples
        self.overshoot_db = float(overshoot_db)
        self.settle_ms = float(settle_ms)
        self.amp = 10.0 ** (self.overshoot_db / 20.0) - 1.0
        self.tau = max(1.0, self.settle_ms * 1e-3 * fs)    # samples
        self.rearm_s = rearm_s
        self.rearm = (float(rearm_s) if rearm_s else 4 * 1024 / 48000.0) * fs
        self.thresh = float(act_thresh)
        self.cut = 0.0                  # dB, at the last sample seen
        self.idle = self.rearm          # samples since the last active one: start armed
        self.burst_t = None             # samples since the last onset; None before any
        self.cut_db_max = 0.0
        self._cut_sum = 0.0
        self._cut_n = 0
        self.stats_on = True

    @property
    def cut_db_mean(self):
        return self._cut_sum / self._cut_n if self._cut_n else 0.0

    def describe(self):
        d = f"level@{self.level:.0f},rel={self.release_ms:g}ms"
        if self.amp:
            d += (f",onset=+{self.overshoot_db:g}dB/{self.settle_ms:g}ms"
                  + (f"/rearm{self.rearm_s:g}s" if self.rearm_s else ""))
        return d

    def _ceiling(self, mag):
        """level * the onset factor for each sample; advances the onset clock."""
        n = len(mag)
        active = mag > self.thresh
        idx = np.flatnonzero(active)
        t = None
        if self.amp:
            if self.burst_t is not None:
                t = self.burst_t + np.arange(n, dtype=np.float64)
            if idx.size:
                prev = np.concatenate(([-1.0 - self.idle], idx[:-1]))
                for k in idx[(idx - prev - 1) >= self.rearm]:      # onsets: 0 or 1, usually
                    if t is None:
                        t = np.full(n, np.inf)
                    t[k:] = np.arange(n - k, dtype=np.float64)
            if t is not None:
                self.burst_t = t[-1] + 1.0
        self.idle = (n - 1 - idx[-1]) if idx.size else self.idle + n
        if t is None:
            return self.level, active
        return self.level * (1.0 + self.amp * np.exp(-t / self.tau)), active

    def gain(self, mag):
        n = len(mag)
        if n == 0:
            return np.ones(0)
        ceiling, active = self._ceiling(mag)
        with np.errstate(divide="ignore"):
            need = np.maximum(20.0 * np.log10(np.maximum(mag, 1e-300) / ceiling), 0.0)
        if self.cut == 0.0 and not need.any():
            cut = need                                   # idle: zeros, so a == 1.0 exactly
        else:
            # cut[n] = max(rho * cut[n-1], need[n]) is a running maximum once each
            # term is divided by rho^n. Done in chunks so rho^-n stays in range.
            cut = np.empty(n)
            step = max(1, int(30.0 * self.rel))
            prev = self.cut
            for k0 in range(0, n, step):
                seg = need[k0:k0 + step]
                grow = np.exp(np.arange(1, len(seg) + 1) / self.rel)   # rho^-j
                m = np.maximum.accumulate(np.concatenate(([prev], seg * grow)))[1:]
                cut[k0:k0 + len(seg)] = m / grow
                prev = cut[k0 + len(seg) - 1]
            self.cut = float(prev) if prev > 1e-12 else 0.0
        if self.stats_on and active.any():
            ca = cut[active]
            self._cut_sum += float(ca.sum())
            self._cut_n += int(ca.size)
            self.cut_db_max = max(self.cut_db_max, float(ca.max()))
        return np.power(10.0, -cut / 20.0)


# AlcLoop presets: name -> (onset overshoot dB, settle ms, re-arm s, release ms).
# The onset figures are AlcOvershoot's measured presets (IC-7610-class: 0.8 dB
# over 25 ms; IC-706MKII-class: 7 dB over 2 ms, re-arming after about 5 s). The
# release is measured for one rig only: 750 ms, IC-756Pro3 (AB4OJ). `modern`
# borrows it. `legacy` uses 1700 ms, which is NOT measured: it is the time
# constant that lets 7 dB of cut decay within the 5 s that rig took to re-arm.
# `ideal` is the levelling alone, with no onset overshoot.
ALC_LOOP_PRESETS = {
    "ideal": (0.0, 10.0, None, 750.0),
    "modern": (0.8, 25.0, None, 750.0),
    "legacy": (7.0, 2.0, 5.0, 1700.0),
}


def alc_loop_from_preset(fs, vsat, name, level_db=-1.0, release_ms=None):
    """An AlcLoop from a preset name. `level_db` is the threshold in dB relative
    to the PA ceiling `vsat` (-1: the default equal-PEP calibration target)."""
    over, settle, rearm, rel = ALC_LOOP_PRESETS[name]
    return AlcLoop(fs, vsat * 10.0 ** (level_db / 20.0),
                   release_ms=rel if release_ms is None else release_ms,
                   overshoot_db=over, settle_ms=settle, rearm_s=rearm)


def _kaiser_hilbert(ntaps, beta=5.0):
    """Odd-length type-III FIR Hilbert transformer, Kaiser-windowed. Same ideal
    taps as watterson._hilbert_fir (which the fade and FreqShift keep, Hamming);
    the window differs because a PA is a nonlinearity. A gain error e in the
    quadrature arm puts a ripple of relative size e on |z| at twice each tone
    frequency, and g(|z|) turns that into harmonics a real RF PA does not make.
    Measured 2026-12-14, 511 taps at 48 kHz, 1000 + 1270 Hz at 1.4x VSAT through
    the hard limit: Hamming leaves 3f1 / 2f1+f2 at -86 / -83 dB re one tone,
    Kaiser beta=5 at -107 / -96 dB (tests/test_envelope_pa.py holds every sum
    product under -90 dB, which Hamming fails). Kaiser is also flatter at the
    band edge (-0.04 vs -0.08 dB at 150 Hz).
    Returns (h, group_delay_samples)."""
    if ntaps % 2 == 0:
        ntaps += 1
    m = (ntaps - 1) // 2
    n = np.arange(-m, m + 1)
    h = np.zeros(ntaps)
    odd = n % 2 != 0
    h[odd] = 2.0 / (np.pi * n[odd])
    h *= np.kaiser(ntaps, beta)
    return h, m


PA_EDGE_REF_HZ = 150.0      # the band edge `taps_48k` = 511 is sized for
PA_EDGE_MAX_HZ = 300.0      # the widest guard band a shorter transformer is validated for


def envelope_pa_taps(fs, taps_48k=511, band=None):
    """Hilbert length for EnvelopePA: `taps_48k` at 48 kHz for a 150 Hz band edge,
    scaled with fs so that edge stays inside the transformer's flat region at any
    cable rate (511 -> 85 taps at 8 kHz, 5.3 ms of group delay either way).

    `band` = (lo, hi) of the filter ahead of the PA lets the transformer be
    shorter. A type-III transformer rolls off toward 0 Hz and toward fs/2 alike,
    and its transition width goes as 1/length, so what sets the length is the
    narrower guard band, min(lo, fs/2 - hi). The length scales as 150 Hz over
    that: a 300 Hz edge needs half the taps and half the delay (255 at 48 kHz,
    2.65 ms) for the accuracy 511 gives at 150 Hz. Measured 2026-12-14, streaming
    against an FFT reference, distortion per sub-band after the receive filter,
    Butterworth order 6 and 2, hard limit and Rapp: 300-2700 Hz with 255 taps
    agrees within 0.03 dB in every sub-band, the same as 150-2900 Hz with 511;
    127 taps reads 1.3 to 1.8 dB low just above the edge. The guard band is
    clamped to 150..300 Hz: below 150 the length stays at `taps_48k` (channel_sim
    warns), above 300 nothing shorter has been validated. No band: full length."""
    x = taps_48k * fs / 48000.0
    if band is not None:
        edge = min(float(band[0]), fs / 2.0 - float(band[1]))
        x *= PA_EDGE_REF_HZ / min(max(edge, PA_EDGE_REF_HZ), PA_EDGE_MAX_HZ)
    return max(15, 2 * int(round((x - 1.0) / 2.0)) + 1)       # nearest odd length


class EnvelopePA:
    """RF power amplifier acting on the ENVELOPE of an SSB signal (SIM_TX_CHAIN=rig).

    An SSB transmitter's audio x(t) leaves the exciter as the RF signal
    Re{z(t) e^(j wc t)}, with z the analytic signal of x. The PA compresses the
    RF envelope |z|: its output in the fundamental zone is Re{z g(|z|) e^(j wc t)},
    with g the AM/AM curve. Back at audio that is Re{z g(|z|)}:

        z = x + j H[x]        (FIR Hilbert, state carried across blocks)
        hard limit (p <= 0):  g = min(1, VSAT / |z|)
        Rapp (p > 0):         g = 1 / (1 + (|z| / VSAT)^(2p))^(1/(2p))

    This is what channel_sim's legacy PA and hfchan's legacy --pa-rapp are not:
    they apply the same curve to |x|, sample by sample. A memoryless curve on a
    real waveform makes every odd harmonic and sum product (3f, 2f1+f2, ...)
    INSIDE the audio band, where an RF PA puts them near 3*wc and the output
    network removes them. Only the difference products around the carrier
    (2f1-f2, 3f1-2f2, ...) are real; this stage makes those and nothing else.
    AM/PM is not modelled (the same acknowledged gap as the ALC).

    The output is delayed by `gdelay` samples: 10.6 ms with the default
    sideband=True and a 150 Hz band edge, 5.3 ms without the projection, and half
    of either when `band` says the filter ahead of the PA starts at 300 Hz or
    above (see envelope_pa_taps).
    Far below VSAT the stage is a pure delay: with the hard limit the output is
    the delayed input bit for bit.

    sideband=True (default) keeps only the WANTED sideband of the distortion.
    z g(|z|) is not analytic: difference products below the suppressed carrier
    (2f1-f2 < 0 whenever f2 > 2 f1) are real RF splatter in the OPPOSITE
    sideband, which the far receiver's sideband filter rejects. Taking a plain
    real part folds them back onto positive audio frequencies, inside the
    passband. Measured 2026-12-14 (band-limited noise, four seeds, 3-8 dB input
    backoff): the fold overstates the in-band distortion power by 0.7 dB (Rapp
    p=2) to 0.8-1.4 dB (hard limit) for a 150-2900 Hz signal, but by 0.1 dB
    (Rapp) to 0.2-0.7 dB (hard) for a 500-2500 Hz one, so it is a bias that
    depends on the waveform under test. With sideband=True
    the compression term d = z (1 - g) is projected onto positive frequencies
    by a second Hilbert (`taps2`) and subtracted from the delayed input:

        y[n] = x[n - D1 - D2] - (Re d[n - D2] - H2[Im d][n]) / 2

    Only d passes through the second transformer, so the linear signal is still
    an exact delay. The second transformer is the same length as the first. A
    shorter one (255 taps at 48 kHz, 2.6 ms less delay) was tried first and is
    not good enough at the band edge: distortion landing in 150-175 Hz read
    0.7-0.9 dB low and in 175-200 Hz 0.5-0.6 dB low, against under 0.02 dB
    everywhere at full length (measured 2026-12-14, independent review).
    sideband=False is the plain Re{z g} (codec2 `ch --clip` and hfchan's
    AnalyticClip do this).

    analytic=True (sideband only) also leaves the COMPLEX output of each block in
    `z_out`: the wanted-sideband signal z - P+[d], whose real part is the audio
    returned. A fade or a frequency shift multiplies a complex signal, so it can
    take this one (their `process_analytic`) and need no Hilbert transformer of
    its own. It costs one more convolution (H2 on Re d), so it is off unless a
    stage will use it. `z_out` is None otherwise, and with sideband=False always:
    z g is not an analytic signal (that is the fold), so there is nothing to
    hand on that a second stage could treat as one.

    alc=AlcLoop(...) puts an ALC levelling loop ahead of the AM/AM curve: z is
    multiplied by the loop's gain a (0 < a <= 1), the curve acts on |a z|, and the
    compression term becomes d = z (1 - a g), so the loop's gain changes go
    through the same wanted-sideband projection as the PA's. With the loop idle
    a is exactly 1 and the output is bit-identical to the stage without it.
    `blk_in_peak`, the percentiles and `nover` then describe the envelope AFTER
    the loop (what the PA saw); `blk_alc_in_peak` is the envelope before it.

    Counters (cumulative): `nover` = samples whose input envelope exceeded VSAT.
    Per block: `blk_env_peak` = peak of the PA's output RF envelope |z| g, the
    PEP of that block. It is bounded by VSAT by construction; the peak of the
    real audio samples is only ever a lower bound on it. `blk_in_peak` = peak of
    the INPUT envelope |z|, the drive: unlike the output it scales linearly with
    the gain ahead of the PA, which is what a drive calibration needs.
    """

    def __init__(self, fs, vsat, p=0.0, taps=None, sideband=True, taps2=None,
                 band=None, analytic=False, alc=None):
        self.fs = fs
        # Optional AlcLoop: a gain on the complex envelope, between the first
        # Hilbert and the AM/AM curve, sensed on that same envelope. None (the
        # default) leaves every line below as it was.
        self.alc = alc
        self.blk_alc_in_peak = 0.0     # per block: envelope peak BEFORE the loop
        self.vsat = float(vsat)
        if self.vsat <= 0.0:
            raise ValueError("EnvelopePA needs VSAT > 0")
        self.p = float(p)
        self.h, self.gdelay1 = _kaiser_hilbert(taps or envelope_pa_taps(fs, band=band))
        self.hist = np.zeros(len(self.h), dtype=np.float64)
        self.sideband = bool(sideband)
        self.analytic = bool(analytic)
        if self.analytic and not self.sideband:
            raise ValueError("EnvelopePA: the fold (sideband=False) has no analytic "
                             "output to hand on")
        self.z_out = None
        self.gdelay2 = 0
        if self.sideband:
            self.h2, self.gdelay2 = _kaiser_hilbert(taps2 or len(self.h))
            n2 = len(self.h2)
            self.hist_di = np.zeros(n2, dtype=np.float64)   # Im d, the H2 input
            self.hist_dr = np.zeros(n2, dtype=np.float64)   # Re d, delayed by D2
            self.hist_x = np.zeros(n2, dtype=np.float64)    # x(n - D1), delayed by D2
            self.hist_q = np.zeros(n2, dtype=np.float64)    # H1[x], delayed by D2 (analytic)
        self.gdelay = self.gdelay1 + self.gdelay2
        self.nover = 0
        self.blk_env_peak = 0.0
        self.blk_in_peak = 0.0
        # Input-envelope histogram, 0.05 dB bins from -70 to +30 dB re VSAT, for
        # in_percentile(). Counts every sample; the percentile is taken over the
        # samples above a floor, so it does not move with the transmit duty.
        # `hist_on` lets the owner leave blocks out (channel_sim: the cold-start
        # blocks its robust peak skips).
        self._hbins = np.zeros(2001, dtype=np.int64)
        self.hist_on = True

    @property
    def delay_ms(self):
        return 1000.0 * self.gdelay / self.fs

    def in_percentile(self, q, floor=200.0):
        """The level the INPUT envelope stays under for a fraction `q` of the
        time it is above `floor` (the same activity gate as the TX stats), to
        0.05 dB. 0.0 with no active samples. A drive statistic that, unlike the
        single largest sample, does not hang on one sub-millisecond transient
        and moves little with the data sent."""
        lo = int(np.clip(np.ceil((20.0 * np.log10(max(floor, 1e-9) / self.vsat)
                                  + 70.0) * 20.0), 0, 2000))
        h = self._hbins[lo:]
        total = int(h.sum())
        if total == 0:
            return 0.0
        k = int(np.searchsorted(np.cumsum(h), q * total))
        return self.vsat * 10.0 ** (((min(k, len(h) - 1) + lo) / 20.0 - 70.0) / 20.0)

    def describe(self):
        kind = f"rapp(p={self.p:g})" if self.p > 0 else "hard"
        return (f"env-{kind}@{self.vsat:g},"
                + ("ssb" if self.sideband else "dsb-fold")
                + f",delay={self.delay_ms:.1f}ms")

    def process(self, block):
        """One mono float block in, the same length out (a new array)."""
        n = len(block)
        nh = len(self.h)
        buf = np.concatenate((self.hist, block))
        imag_full = np.convolve(buf, self.h, mode="valid")
        base = nh - self.gdelay1
        re = buf[base:base + n]
        im = imag_full[base - self.gdelay1: base - self.gdelay1 + n]
        self.hist[:] = buf[-nh:]
        mag = np.hypot(re, im)
        a = None
        if self.alc is not None:
            self.blk_alc_in_peak = float(mag.max()) if n else 0.0
            self.alc.stats_on = self.hist_on
            a = self.alc.gain(mag)               # exactly 1.0 while the loop is idle
            mag = mag * a                        # the envelope the PA sees
        over = mag > self.vsat
        self.nover += int(np.count_nonzero(over))
        if self.p > 0:
            g = np.power(1.0 + np.power(mag / self.vsat, 2.0 * self.p),
                         -1.0 / (2.0 * self.p))
        else:
            g = np.where(over, self.vsat / np.maximum(mag, 1e-9), 1.0)
        self.blk_env_peak = float((mag * g).max()) if n else 0.0
        self.blk_in_peak = float(mag.max()) if n else 0.0
        if n and self.hist_on:
            idx = np.clip(np.rint((20.0 * np.log10(np.maximum(mag, 1e-9) / self.vsat)
                                   + 70.0) * 20.0), 0, 2000).astype(np.int64)
            self._hbins += np.bincount(idx, minlength=2001)
        if a is not None:
            g = a * g                            # the loop's cut and the PA's, on z
        if not self.sideband:
            return re * g
        c = 1.0 - g                              # compression: exactly 0 where linear
        n2 = len(self.h2)
        b_i = np.concatenate((self.hist_di, im * c))
        b_r = np.concatenate((self.hist_dr, re * c))
        b_x = np.concatenate((self.hist_x, re))
        hd_i = np.convolve(b_i, self.h2, mode="valid")
        base2 = n2 - self.gdelay2
        out = (b_x[base2:base2 + n]
               - 0.5 * (b_r[base2:base2 + n]
                        - hd_i[base2 - self.gdelay2: base2 - self.gdelay2 + n]))
        if self.analytic:
            # The quadrature of the same signal. P+[d] = (d + j H[d]) / 2, so
            #   Re = (Re d - H2[Im d]) / 2     (used above)
            #   Im = (Im d + H2[Re d]) / 2
            # and the linear part is Im z = H1[x], delayed by D2 like x.
            b_q = np.concatenate((self.hist_q, im))
            hd_r = np.convolve(b_r, self.h2, mode="valid")
            self.z_out = out + 1j * (
                b_q[base2:base2 + n]
                - 0.5 * (b_i[base2:base2 + n]
                         + hd_r[base2 - self.gdelay2: base2 - self.gdelay2 + n]))
            self.hist_q[:] = b_q[-n2:]
        self.hist_di[:] = b_i[-n2:]
        self.hist_dr[:] = b_r[-n2:]
        self.hist_x[:] = b_x[-n2:]
        return out


class RxAgc:
    """Receiver AGC: asymmetric envelope follower + bounded make-up gain.

    Applied at the very end of the receive chain (after noise and the RX BPF) —
    what it models is the burst-HEAD gain error: after a quiet gap the gain sits
    at max (pinned by the noise floor), so the first symbols of a burst arrive
    over-amplified (and clip at the int16 rail) until the attack settles — the
    real cost a fixed-gain sim never charges (research doc axis 13). Envelope
    tracks sub-block peaks (sub=64 samples = 1.3 ms resolution, well under the
    2 ms attack), attack when the peak exceeds the envelope, release otherwise.
    Presets: attack 2 ms; release 100 ms ~= a rig's FAST AGC (IC-7300 0.1 s)."""

    def __init__(self, fs, attack_ms=2.0, release_ms=100.0, target=8000.0,
                 max_gain_db=30.0, sub=64):
        self.sub = sub
        self.ca = math.exp(-sub / (fs * attack_ms * 1e-3))
        self.cr = math.exp(-sub / (fs * release_ms * 1e-3))
        self.target = float(target)
        self.gmax = 10.0 ** (max_gain_db / 20.0)
        self.env = self.target                     # unity gain at start

    def process(self, mono):
        n = len(mono)
        nsub = n // self.sub
        m = mono[: nsub * self.sub].reshape(nsub, self.sub)
        pk = np.abs(m).max(axis=1)
        gains = np.empty(nsub)
        env = self.env
        for i in range(nsub):                      # 16 iterations/block: cheap
            # gain applies from the PREVIOUS loop state — the real AGC reacts
            # AFTER the audio passes, which is exactly the burst-head gain
            # error this models (fresh burst after a quiet gap hits max gain
            # for the first sub-blocks until the attack catches up)
            gains[i] = min(self.gmax, self.target / max(env, 1e-6))
            c = self.ca if pk[i] > env else self.cr
            env = c * env + (1.0 - c) * pk[i]
        self.env = env
        out = (m * gains[:, None]).reshape(-1)
        if nsub * self.sub < n:                    # ragged tail (non-multiple block)
            out = np.concatenate([out, mono[nsub * self.sub:] * gains[-1]])
        return out


class ImpulsiveNoise:
    """P.372 Vd-calibrated non-Gaussian noise (research doc axis 6/7).

    Gaussian core + Bernoulli-gated Gaussian impulses (a two-component
    Middleton-Class-A-like mixture), with the per-sample impulse probability p
    solved AT INIT (fixed calibration RNG, deterministic) so the ENVELOPE
    voltage deviation Vd = 20*log10(env_rms/env_mean) hits the requested target
    (P.372's own impulsiveness metric: Gaussian = 1.05 dB; temperate-latitude HF
    typically 2-8 dB). Total power is exactly sigma^2, so the SNR axis is
    unchanged — only the amplitude STATISTICS move. k_db sets the impulse-to-
    core power ratio (26 dB default; bounds the max reachable Vd)."""

    def __init__(self, sigma, vd_db, k_db=26.0):
        from scipy.signal import hilbert
        self.sigma = float(sigma)
        k2 = 10.0 ** (float(k_db) / 10.0)
        cal = np.random.default_rng(202607)        # fixed: calibration is deterministic
        ncal = 100000
        g = cal.standard_normal(ncal)
        imp = cal.standard_normal(ncal) * math.sqrt(k2)
        u = cal.random(ncal)

        def vd_of(p):
            x = g + (u < p) * imp
            env = np.abs(hilbert(x / x.std()))
            return 20.0 * math.log10(
                math.sqrt(float((env ** 2).mean())) / float(env.mean()))

        grid = np.logspace(-5, math.log10(0.3), 40)
        vds = np.array([vd_of(p) for p in grid])
        target = float(vd_db)
        if target > vds.max() + 0.5:
            raise ValueError(f"SIM_NOISE_VD={target} dB unreachable with "
                             f"k_db={k_db} (max ~{vds.max():.1f} dB) — raise "
                             f"SIM_NOISE_VD_K_DB")
        self.p = float(grid[int(np.argmin(np.abs(vds - target)))])
        self.vd_realized = float(vds[int(np.argmin(np.abs(vds - target)))])
        # power split: sigma^2 = sb^2 * (1 + p*k2)
        self.sb = self.sigma / math.sqrt(1.0 + self.p * k2)
        self.si = self.sb * math.sqrt(k2)

    def fill(self, rng, out):
        """Fill `out` (preallocated float array) with one block of noise, using
        the LINK's rng (seed-deterministic like the Gaussian path)."""
        n = len(out)
        rng.standard_normal(n, out=out)
        out *= self.sb
        mask = rng.random(n) < self.p
        k = int(mask.sum())
        if k:
            out[mask] += rng.standard_normal(k) * self.si


# "PARIS" — the standard 50-unit WPM reference word — as (keyed, units) runs:
# dit=1 on, dah=3 on, intra-char gap 1, inter-char gap 3, inter-word gap 7.
# 22 of 50 units keyed => 44% duty.
_PARIS = ((1, 1), (0, 1), (1, 3), (0, 1), (1, 3), (0, 1), (1, 1), (0, 3),  # P
          (1, 1), (0, 1), (1, 3), (0, 3),                                  # A
          (1, 1), (0, 1), (1, 3), (0, 1), (1, 1), (0, 3),                  # R
          (1, 1), (0, 1), (1, 1), (0, 3),                                  # I
          (1, 1), (0, 1), (1, 1), (0, 1), (1, 1), (0, 7))                  # S


def _paris_word_env(dot):
    """Keying envelope of ONE "PARIS" word (50*dot samples) with raised-cosine
    rise/fall of dot/10 on every keyed segment (Mendieta-Otero eqs. 18-19).
    The interferer tiles it by modular indexing — the paper's model is PARIS
    repeated for the whole QSO, and one word keeps the spawn cost O(50*dot)
    (real-time block-loop headroom; see test_perf_headroom)."""
    edge = max(1, dot // 10)
    ramp = 0.5 - 0.5 * np.cos(np.pi * (np.arange(edge) + 0.5) / edge)   # 0 -> 1
    env = np.zeros(50 * dot)
    pos = 0
    for on, units in _PARIS:
        seg = units * dot
        if on:
            e = np.ones(seg)
            r = min(edge, seg // 2)
            if r:
                e[:r] = ramp[:r]
                e[seg - r:] = ramp[:r][::-1]
            env[pos:pos + seg] = e
        pos += seg
    return env


class QrmGenerator:
    """In-channel amateur-band QRM: occupancy-driven CW-Morse interferer +
    optional swept carrier.

    Timing and keying follow Mendieta-Otero et al. (IEEE Trans. EMC, DOI
    10.1109/TEMC.2014.2313064; arXiv:2402.04742): Poisson onsets,
    exponential durations (mean 10 s), the "PARIS" CW envelope with
    dot = duration/331 (clamped 10-60 WPM) and raised-cosine edges of
    dot/10. Density and level are re-keyed to skywave's axes:

    - `occupancy` is the IN-CHANNEL busy fraction. The paper's whole-band
      contest-peak lambda (6.68/s over ~3.8 MHz of amateur allocations)
      scales to ~0.04 occupancy in one 2.4 kHz passband. At most ONE
      interferer is active (Erlang-loss M/G/1/1; P(>=2 in-channel) is
      negligible at any realistic occupancy), so the spawn rate is
      lambda = occ / (mean_dur * (1 - occ)).
    - each interferer draws its level ONCE from Normal(inr_db,
      inr_spread_db) dB over the channel noise POWER sigma^2 (INR),
      truncated at inr_max_db — the caller's rail-headroom budget
      (channel_sim computes it from the RX pad).

    The sweeper is an OTHR-ish sawtooth chirp at sweep_rate sweeps/s
    (IARUMS: 10/s; not from the paper) over a VIRTUAL span of
    sweep_band_hz — real swept-carrier systems chirp tens of kHz to MHz,
    so a 2.4 kHz passband sees only the crossing: a short chirp burst
    sweep_rate times per second, in-channel duty = passband/sweep_band_hz
    (10% at the 24 kHz default). Only the in-passband crossing is
    rendered. sweep_inr_db is the PEAK (while-crossing) level; the
    average in-channel INR is sweep_inr_db + 10*log10(duty). The
    pre-redesign model confined the whole sweep to the passband (100%
    duty = a continuous +INR broadband jammer, the same
    whole-band-phenomenon-in-passband mis-scaling as the retired lambda
    model — v4 smoke: -5 dB effective SINR, deterministic transfer
    loss). Deterministic per Link rng."""

    def __init__(self, fs, rng, sigma, occupancy=0.0, inr_db=10.0,
                 inr_spread_db=6.0, inr_max_db=16.0, band=(300.0, 2700.0),
                 mean_dur_s=10.0, sweep=False, sweep_inr_db=10.0,
                 sweep_rate=10.0, sweep_band_hz=24000.0):
        if not 0.0 <= float(occupancy) < 1.0:
            raise ValueError(f"QRM occupancy {occupancy} outside [0, 1)")
        if sweep and float(sweep_band_hz) < band[1] - band[0]:
            raise ValueError(
                f"QRM sweep_band_hz {sweep_band_hz:g} narrower than the "
                f"passband ({band[1] - band[0]:g} Hz) — the virtual sweep "
                "span must cover the channel")
        self.fs = fs
        self.rng = rng
        self.sigma = float(sigma)
        self.occ = float(occupancy)
        self.mean_dur = float(mean_dur_s)
        self.lam_spawn = (self.occ / (self.mean_dur * (1.0 - self.occ))
                          if self.occ > 0.0 else 0.0)
        self.inr_db = float(inr_db)
        self.inr_spread = float(inr_spread_db)
        self.inr_cap = float(inr_max_db)
        self.band = band
        self.active = None                            # at most one (M/G/1/1)
        self.sweep = bool(sweep)
        self.sweep_amp = self.sigma * (10.0 ** (float(sweep_inr_db) / 20.0)) * math.sqrt(2.0)
        self.sweep_rate = float(sweep_rate)
        self.sweep_band = float(sweep_band_hz)
        self.sweep_phase = 0.0
        self.t = 0

    def _spawn(self):
        """One interferer: frequency/phase/duration/level draws + one PARIS
        word envelope (tiled in fill(); spawn stays O(50*dot) for the
        real-time block loop)."""
        f = float(self.rng.uniform(*self.band))
        ph0 = float(self.rng.uniform(0, 2 * np.pi))
        dur_s = min(max(float(self.rng.exponential(self.mean_dur)), 0.1), 120.0)
        inr = min(float(self.rng.normal(self.inr_db, self.inr_spread)),
                  self.inr_cap)
        dot_s = min(max(dur_s / 331.0, 0.02), 0.12)   # eq. 18, 10-60 WPM clamp
        wenv = _paris_word_env(max(1, int(round(dot_s * self.fs))))
        return {"f": f, "ph0": ph0, "inr_db": inr,
                "amp": self.sigma * (10.0 ** (inr / 20.0)) * math.sqrt(2.0),
                "wenv": wenv, "wlen": len(wenv),
                "pos": 0, "n": int(round(dur_s * self.fs))}

    def fill(self, out):
        """ADD interference into `out` (mono float block)."""
        n = len(out)
        if self.active is None and self.lam_spawn > 0.0:
            if self.rng.random() < self.lam_spawn * n / self.fs:
                self.active = self._spawn()
        it = self.active
        if it is not None:
            m = min(n, it["n"] - it["pos"])
            t = it["pos"] + np.arange(m)
            out[:m] += (it["amp"] * it["wenv"][t % it["wlen"]]
                        * np.sin(it["ph0"] + (2 * np.pi * it["f"] / self.fs) * t))
            it["pos"] += m
            if it["pos"] >= it["n"]:
                self.active = None
        if self.sweep:
            # Virtual sweep lo -> lo+sweep_band; render only the passband
            # crossing (frac < duty). Out-of-band fvec exceeds Nyquist but is
            # masked to zero; phase continuity across bursts is arbitrary,
            # as for a real chirp re-entering the passband.
            lo, hi = self.band
            frac = ((self.t + np.arange(n)) * self.sweep_rate / self.fs) % 1.0
            fvec = lo + self.sweep_band * frac
            ph = self.sweep_phase + np.cumsum(2 * np.pi * fvec / self.fs)
            self.sweep_phase = float(ph[-1] % (2 * np.pi))
            out += self.sweep_amp * np.sin(ph) * (frac < (hi - lo) / self.sweep_band)
        self.t += n


class QrmReplay:
    """Recorded-environment QRM: a KiwiSDR IQ capture IS the channel's additive
    term (noise floor + every interferer in it), replayed exactly.

    Pre-registered as the module's replay mode (openarq
    reviews/QRM-KIWI-PILOT-PREREG-2026-09-09.md §7; built after the pilot's D3
    REPLACE ruling, 2026-09-21). Interference ADDS, so a recording replays
    exactly: the ONE free parameter is the level. Here the recording REPLACES
    the simulator's white noise — it is scaled so that its own measured noise
    floor (per-Hz mean, the pilot scorer's estimator: per-bin p10 over time
    /0.1054, then p25 across bins) equals the white-noise density SIGMA
    defines (sigma^2 over the fs/2 Nyquist band). The cell's SNR axis is then
    unchanged by construction (in-band noise power = sigma^2 * bw/(fs/2), the
    same 3 kHz-band fraction the AWGN calibration test pins) and every
    interferer in the recording rides along at its TRUE INR over that floor.
    `replaces_noise` tells the Link to skip its AWGN fill.

    Slice: a USB receiver at a dial inside the capture's baseband — the
    audio is the real part of the analytic band [dial, dial + bw] (positive IQ
    frequency = above the capture centre; verified on the pilot corpus by the
    FT8 15 s cadence sitting on the + side of a 30 m parking capture). The
    capture's own Kiwi passband is flat to ±5 kHz, so the slice must sit in
    [-5000, +5000]: dial >= -5000 and dial + bw <= 5000 (the first version
    tested |dial| + bw <= 5000, which wrongly refused the 20 m gateway slice
    at -2100 and the -5000 parking slice; fixed 2026-10-03).
    The dial is PER FILE: an entry of `files` is a path (played at `dial_hz`)
    or a (path, dial) pair, so one playlist can mix slices whose gateway or
    parking channel sits at different offsets (a scenario stratum drawn
    across bands and sites; 2026-10-03). The same capture at two dials is two
    entries — two different slices.
    Bins are mapped by FREQUENCY (a negative dial straddles the 0 Hz wrap of
    the FFT layout; review 2026-09-21 finding 1). Resampling to `fs` is exact
    band-limited interpolation (spectrum zero-pad). Files play back-to-back
    in a seeded random order, looping, with a short equal-power crossfade (no
    gap, no step). Each file is normalised to ITS OWN floor, so a
    non-stationary corpus keeps the cell's floor fixed while the QRM
    statistics come from the recordings.

    Real-time path: `fill()` never renders. Construction renders each file
    ONCE for its floor and true peak (~0.6 s per 2-min capture; the
    sigma-independent result is cached across the two directions), the first
    file is rendered for playback, and every NEXT file is rendered on a
    background thread while the current one plays, so a file boundary is a
    buffer swap (review finding 2: the first version re-rendered the whole
    file inside the audio callback). A run faster than ~30x real time can
    reach a boundary before the render finishes; `renders_in_fill` counts
    those stalls (0 at real time).

    Provenance: `describe()` names the files, the dial, the per-file floor in
    dBm/Hz when the capture's sidecar carries the S-meter anchor
    (`rssi_min_dbm` over 3 kHz), and `peak_amp` — a conservative UPPER BOUND
    on the streamed peak (the rendered slice's peak x 1.5 for the
    equal-power crossfade of two correlated peaks, review finding 3) for the
    rail-budget gate; `peak_seen` tracks the actual streamed peak. The bound
    is the rendered slice's true peak x 1.5, not the full-band capture peak
    (a broadcast carrier outside the slice would make that 5x too loose)."""

    EXP_P10 = -math.log(0.9)          # p10 of an exponential in units of its mean
    PEAK_MARGIN = 1.5                 # crossfade worst case (two equal peaks in phase: sqrt2 = 1.41)
    _CACHE = {}                       # (path, dial, bw, fs) -> (n0_rec, fs_rec, seconds, peak/gain): sigma-independent

    def __init__(self, fs, rng, sigma, files, dial_hz=0.0, bw_hz=3000.0,
                 xfade_s=0.25, frame_s=1.0):
        import json, os, threading
        if not files:
            raise ValueError("QrmReplay: no files")
        if sigma <= 0.0:
            raise ValueError("QrmReplay: sigma must be > 0 (the level anchor)")
        self.entries = [(os.fspath(f), float(dial_hz)) if isinstance(f, (str, os.PathLike))
                        else (os.fspath(f[0]), float(f[1])) for f in files]
        for p, d in self.entries:
            if not math.isfinite(d) or d < -5000.0 - 1e-9 or d + float(bw_hz) > 5000.0 + 1e-9:
                raise ValueError(f"QrmReplay: {p}: dial {d:g} + bw {bw_hz:g} Hz outside the "
                                 "capture's flat +-5 kHz passband")
        self.fs = int(fs)
        self.rng = rng
        self.sigma = float(sigma)
        self.files = [p for p, _ in self.entries]
        self.bw = float(bw_hz)
        self.xfade = int(round(xfade_s * self.fs))
        self.frame_s = float(frame_s)
        self.target_n0 = self.sigma ** 2 / (self.fs / 2.0)       # per-Hz, one-sided
        self._threading = threading
        # per-file stats at construction: floor + gain + the rendered slice's TRUE peak (one render per
        # file; the sigma-independent part is cached across directions, so B's construction is free)
        self.stats = []
        for p, dial in self.entries:
            key = (p, dial, self.bw, self.fs)
            if key not in self._CACHE:
                audio, n0_rec, fs_rec = self._render(p, dial, want_meta=True)
                self._CACHE[key] = (n0_rec, fs_rec, len(audio) / self.fs,
                                    float(np.max(np.abs(audio))) / math.sqrt(self.target_n0 / n0_rec))
                del audio
            n0_rec, fs_rec, secs, peak_per_gain = self._CACHE[key]
            gain = math.sqrt(self.target_n0 / n0_rec)
            side = {}
            js = p[:-4] + ".json"
            if os.path.exists(js):
                try:
                    side = json.load(open(js))
                except Exception:
                    side = {}
            self.stats.append({
                "file": p, "dial": dial, "fs_rec": fs_rec, "seconds": secs, "n0_rec": n0_rec, "gain": gain,
                "peak_bound": float(peak_per_gain * gain * self.PEAK_MARGIN),
                "anchor_dbm_hz": (side["rssi_min_dbm"] - 10 * math.log10(3000.0)
                                  if side.get("rssi_min_dbm") is not None else None),
                "station": side.get("station", "")})
        self.peak_amp = max(st["peak_bound"] for st in self.stats)
        self.peak_seen = 0.0
        self.renders_in_fill = 0          # diagnostic: synchronous renders forced inside fill() (should stay 0)
        # playlist: seeded permutation, looping
        self.order = list(self.rng.permutation(len(self.files)))
        self.idx = 0
        self.cur = self._render(*self.entries[self.order[0]])
        self.pos = 0
        self.tail = None
        self._next = None                 # (thread, holder) rendering the next file
        self._prefetch()

    # ----------------------------------------------------------------- render
    def _read_iq(self, path):
        import wave
        with wave.open(path) as w:
            fs_rec, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
            if ch != 2:
                raise ValueError(f"QrmReplay: {path} is not a 2-channel IQ wav")
            x = np.frombuffer(w.readframes(n), dtype="<i2").reshape(-1, 2).astype(np.float64)
        return fs_rec, x[:, 0] + 1j * x[:, 1]

    def _floor_gain(self, z, fs_rec, dial):
        """Slice floor density (recording units^2/Hz) and the gain taking it to target_n0."""
        seg = int(round(self.frame_s * fs_rec))
        nfr = len(z) // seg
        if nfr < 5:
            raise ValueError("QrmReplay: capture shorter than 5 frames")
        win = np.hanning(seg)
        fr = np.fft.fftfreq(seg, 1.0 / fs_rec)
        sel = (fr >= dial) & (fr < dial + self.bw)
        pw = np.empty((nfr, int(sel.sum())))
        for i in range(nfr):
            X = np.fft.fft(z[i * seg:(i + 1) * seg] * win)
            pw[i] = np.abs(X[sel]) ** 2
        dens = pw / (np.sum(win ** 2) * fs_rec)                 # periodogram density per bin
        per_bin = np.percentile(dens, 10, axis=0) / self.EXP_P10
        n0_rec = float(np.percentile(per_bin, 25))
        return n0_rec, math.sqrt(self.target_n0 / n0_rec)

    def _render(self, path, dial, want_meta=False):
        """USB slice at `dial` -> real audio at the sim rate, scaled so the slice's
        noise floor density equals target_n0 (float64, whole file). The dial is a
        parameter, never instance state: this runs on the prefetch thread."""
        fs_rec, z = self._read_iq(path)
        n = len(z)
        n0_rec, gain = self._floor_gain(z, fs_rec, dial)
        Z = np.fft.fft(z)
        f = np.fft.fftfreq(n, 1.0 / fs_rec)
        keep = (f >= dial) & (f < dial + self.bw)
        k = np.flatnonzero(keep)
        m = int(round(n * self.fs / fs_rec))                     # samples at the sim rate
        S = np.zeros(m, dtype=complex)
        dst = np.round((f[k] - dial) * n / fs_rec).astype(int)   # by FREQUENCY: survives the 0 Hz wrap
        S[dst] = Z[k] * (m / n)
        audio = math.sqrt(2.0) * np.real(np.fft.ifft(S)) * gain  # Re() halves the analytic band's power; sqrt2 restores it
        return (audio, n0_rec, fs_rec) if want_meta else audio

    def _prefetch(self):
        """Render the NEXT playlist file on a background thread."""
        j = (self.idx + 1) % len(self.order)
        if j == 0:
            self._next_order = list(self.rng.permutation(len(self.files)))
            path, dial = self.entries[self._next_order[0]]
        else:
            self._next_order = None
            path, dial = self.entries[self.order[j]]
        holder = {}

        def work():
            holder["audio"] = self._render(path, dial)
        t = self._threading.Thread(target=work, name="qrm-replay-prefetch", daemon=True)
        t.start()
        self._next = (t, holder)

    def _advance(self):
        """Swap to the prefetched file (crossfading the reserved tail in) and prefetch the one after."""
        t, holder = self._next
        if t.is_alive():
            self.renders_in_fill += 1     # the prefetch had not finished: a real-time stall, counted
        t.join()
        self.idx = (self.idx + 1) % len(self.order)
        if self.idx == 0:
            self.order = self._next_order
        self.cur = holder["audio"]
        self.pos = 0
        if self.tail is not None and self.xfade > 0:
            k = min(self.xfade, len(self.cur), len(self.tail))
            # equal-POWER crossfade (sin/cos): two uncorrelated noise streams
            # blended with linear amplitude ramps dip 3 dB at the midpoint
            x = np.linspace(0.0, 1.0, k, endpoint=False)
            self.cur[:k] = self.cur[:k] * np.sin(0.5 * np.pi * x) + self.tail[:k] * np.cos(0.5 * np.pi * x)
            self.tail = None
        self._prefetch()

    # ------------------------------------------------------------------- run
    def fill(self, out):
        """ADD the replayed environment into `out` (mono float block). Never renders."""
        n = len(out)
        got = 0
        while got < n:
            avail = len(self.cur) - self.pos - self.xfade
            take = min(n - got, max(avail, 0))
            if take > 0:
                seg = self.cur[self.pos:self.pos + take]
                out[got:got + take] += seg
                pk = float(np.max(np.abs(seg)))
                if pk > self.peak_seen:
                    self.peak_seen = pk
                self.pos += take
                got += take
            else:
                # end of this file: its last xfade samples become the tail blended into the next file's head
                self.tail = self.cur[self.pos:self.pos + self.xfade].copy() if self.xfade else None
                self._advance()

    replaces_noise = True

    def describe(self):
        anchors = [st["anchor_dbm_hz"] for st in self.stats if st["anchor_dbm_hz"] is not None]
        anc = (f"anchor {np.median(anchors):.1f} dBm/Hz (n={len(anchors)})" if anchors else "no S-meter anchor")
        dials = sorted(set(d for _, d in self.entries))
        dtxt = (f"dial {dials[0]:+.0f} Hz" if len(dials) == 1
                else "dials " + "/".join(f"{d:+.0f}" for d in dials) + " Hz")
        return (f"qrm=replay({len(self.files)} files, {sum(st['seconds'] for st in self.stats):.0f} s, "
                f"{dtxt}, bw {self.bw:.0f}, {anc}, peak_bound/sigma {self.peak_amp / self.sigma:.1f})")
