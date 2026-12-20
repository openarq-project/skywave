#!/usr/bin/env python3
"""hfchan -- one-way HF channel filter with a codec2 `ch`-COMPATIBLE CLI, built on
skywave's channel physics.

WHY THIS EXISTS. skywave's
channel physics (`watterson.WattersonChannel`, `rig_effects.*`) is the most complete
open HF station-chain model surveyed, but it
was only reachable through the two-station half-duplex simulator harness. codec2's `ch`
is the community-standard *portable* interface: a raw-int16 stdin->stdout pipe stage
any modem, in any language, can drop into a BER pipeline. This tool gives skywave's
physics that same portable interface -- and adds the four station-chain impairments
NO other simulator ships (Rapp soft-PA, receiver AGC, P.372 impulsive noise, CW QRM)
as opt-in flags on top of a drop-in `ch` command line.

COMMAND-LINE COMPATIBILITY with codec2 `ch` (verified against the ch binary). The
flags, the `--No` bridge and the stderr statistics below are ch's. The SIGNAL PATH
is ch's only under `--tx-chain legacy`: since RIG_GEN 9 the default transmit chain
is `rig` (see TX CHAIN below), which puts a transmit filter and an RF-envelope PA
ahead of the channel. Compared with `--tx-chain legacy`, the default
  * delays the output by the PA's group delay (about 10.5 ms with the default
    transmit filter; the `tx_chain:` stats line prints it), and the output keeps the input's
    length, so that much of the input's tail is not emitted;
  * band-limits the transmitted signal to the transmit filter (150-2900 Hz), so a
    signal with energy outside it reads a lower SNR3k at the same `--No`;
  * applies --clip and --pa-rapp to the RF envelope, and refuses a ceiling above
    full scale (32767), which `ch` and the legacy chain accept;
  * applies a profile's `rig_bpf` as the transmit filter;
  * refuses a profile's `[tx] drive` other than 1 unless `--drive-chain rig` says
    the number was chosen for this chain (channel_sim refuses the same profile
    without its own declaration). A `--gain` typed on the command line is taken
    as it is, on either chain.
Name `--tx-chain legacy` to use hfchan as a drop-in `ch`, to compare its output
sample for sample with its input, or to reproduce output from before RIG_GEN 9.
  * I/O contract:  hfchan IN OUT [opts]   ('-' = stdin/stdout; default both '-')
                   raw int16 mono, `--Fs` default 8000.
  * flags:         --No --Fs --freq --gain --clip --mpg --mpp --mpd
                   --multipath_delay --ssbfilt      (same names; same semantics
                   under --tx-chain legacy)
  * `--No` bridge (EXACT, cross-checked vs ch at No in {-40,-30,-20,-10}):
                   No = 10^(NodB/10)*1e6 ;  real-domain noise variance = Fs*No/2 ;
                   SNR3k = 10*log10(2*Psig/(No*3000)).
  * stderr stats:  SNR3k / C/No / peak / RMS / CPAPR / clipped% / OutClipped% and the
                   ">0.1%%  WARNING output clipping" line, in ch's format, so scripts
                   that scrape ch's stderr keep working.

SKYWAVE EXTRAS (opt-in, except the transmit chain; with --tx-chain legacy and none
of these the baseline is a plain AWGN/fade pipe):
  --pa-rapp P[,VSAT]     Rapp soft-PA (AM/AM): on the RF envelope under rig, on audio
                         samples (channel_sim's legacy tx_shape formula) under legacy
  --tx-chain rig|legacy  rig, the default: the transmit chain of a real SSB rig;
                         legacy: codec2 `ch`'s shape (see TX CHAIN below)
  --agc[=data|voice]     receiver AGC burst-head gain error (rig_effects.RxAgc)
  --impulsive-vd DB[,K]  P.372 Vd-calibrated non-Gaussian noise (rig_effects.ImpulsiveNoise)
  --qrm-occ OCC[,INR]    in-channel CW-Morse QRM (rig_effects.QrmGenerator)
  --noise-env ENV        P.372 man-made noise env (quiet/rural/residential/city) scaling
  --fade NAME            any named preset from watterson.PRESETS (poor, nvis, flutter, ...)
  --doppler HZ --delay MS  explicit two-tap fade geometry
  --seed N               deterministic realization (ch is unseeded; determinism is ours)

The fade is watterson.WattersonChannel -- the SAME engine skywave uses, externally
cross-calibrated to ch within 0.11 dB at the canonical `poor` cell -- so `--mpp` here
and `ch --mpp` are the same channel to within that gate. SNR3k is reported PRE-fade
and PRE-SSB (ch's convention), so the number is defined by --No and the input level
alone. The SSB stage is a Butterworth bandpass (matches channel_sim's RigBPF), not
ch's exact FIR; use --ssbfilt 0 for a filter-free A/B against ch.

TX CHAIN. `--tx-chain rig`, the default since RIG_GEN 9, is the order of a real
SSB transmitter, the same chain as channel_sim's SIM_TX_CHAIN=rig. Under
`--tx-chain legacy` (the default until then) the transmit side is gain, then
--pa-rapp applied to each audio SAMPLE or --clip applied to the analytic magnitude,
with no transmit filter and no ALC (--ssbfilt is the RECEIVE filter). That is the
codec2 `ch` shape, and a memoryless curve on audio samples makes in-band harmonics
(3f, 2f1+f2) an RF power amplifier cannot make. Name `--tx-chain legacy` to compare
the output sample for sample with the input or with `ch`: the rig chain filters
and delays the signal. The rig chain:

    gain -> TX SSB filter -> ALC -> PA on the RF envelope -> stats -> channel

  --tx-ssbfilt LO,HI|off  the exciter's sideband filter [150,2900: the data passband]
  --tx-alc DB[,MS] | modern | legacy   burst-onset ALC overshoot (rig_effects.AlcOvershoot)
  --tx-alc-loop NAME[,DRIVE_DB[,LEVEL_DB[,RELEASE_MS]]]
                          ALC levelling loop inside the PA stage (rig_effects.AlcLoop,
                          channel_sim's SIM_ALC_LOOP): NAME off | ideal | modern |
                          legacy; DRIVE_DB of extra drive into it [3, provisional:
                          measured with one modem]; threshold LEVEL_DB relative to
                          the PA ceiling [-1]. A signal that never reaches the level
                          passes at fixed gain, and the stats say so. Not beside a
                          non-zero --tx-alc: each preset carries its own onset
                          overshoot. Over a --profile, each field given replaces
                          that field of the profile's loop and the rest stay
  --pa-rapp P[,VSAT]      now Rapp on the ENVELOPE (rig_effects.EnvelopePA)
  --clip C                now the PA's hard envelope limit at C (give one or the other;
                          neither = a hard limit at full scale, 32767)
  --tx-sideband ssb|fold  ssb (default) hands on only the wanted sideband of the PA's
                          distortion; fold is the plain real part, as `ch --clip` does
Under rig the stats are taken at the PA output: `peak` is the RF envelope peak (the
PEP, bounded by the PA ceiling), `clipped` counts envelope samples over it, and SNR3k
is post-TX-filter, the power that leaves the rig. The PA delays the signal about
10.5 ms at the default 8 kHz rate, 10.6 ms at 48 kHz (half with fold), or half that when --tx-ssbfilt starts at 300 Hz or above; like
the other Hilbert stages here it does not lengthen the output, so leave that much
silence after a burst. --freq and the fade take the PA's complex output directly
under rig, so they add no delay of their own and are accurate down to the filter
edge (not with fold, where they run their own transformer as before). Note the
order here is ch's, shift then fade; channel_sim fades then shifts. With both on,
the second tap's phase differs between the two front-ends by 2*pi*offset*delay
(0.13 rad at 10 Hz and 2 ms); with either alone they agree sample for sample.
The output file is int16 with no
receive pad, and the wanted-sideband audio of an overdriven PA can exceed the PA's
own ceiling by a dB or two, so put the ceiling below full scale (--pa-rapp 2,16000)
when driving into it; OutClipped reports any output sample that hit the rail.
The RECEIVE filter is still --ssbfilt's fixed 300-2700 Hz: a waveform that uses the
150-2900 Hz transmit passband is cut by it at receive unless --ssbfilt 0.

  echo 'quick pipe:'   modem_tx | hfchan --No -20 --mpp | modem_rx
"""
import argparse
import sys

import numpy as np

from skywave import watterson
from skywave.rig_effects import (ALC_LOOP_PRESETS, AlcOvershoot, EnvelopePA,
                                 ImpulsiveNoise, alc_loop_from_preset,
                                 QrmGenerator, RxAgc, _hilbert_fir)

try:
    from scipy.signal import butter, sosfilt
except ImportError:                                    # pragma: no cover
    butter = sosfilt = None

# codec2 ch preset -> (delay_ms, doppler_hz), from ch.c MPG/MPP/MPD_DELAY_MS + help text.
CH_PRESETS = {"mpg": (0.5, 0.1), "mpp": (2.0, 1.0), "mpd": (4.0, 2.0)}

# --tx-alc presets: (overshoot dB, settle ms, re-arm s). The literature pair is
# channel_sim's SIM_ALC_PRESET table; a raw DB[,MS] re-arms after 85 ms of silence,
# which is channel_sim's raw-knob cadence (4 blocks of 1024 at 48 kHz) expressed
# in seconds so it does not change with --block or --Fs.
ALC_PRESETS = {"modern": (0.8, 25.0, None), "legacy": (7.0, 2.0, 5.0)}
ALC_RAW_REARM_S = 4 * 1024 / 48000.0
TX_SSB_DEFAULT = (150.0, 2900.0)

# ITU-R P.372 Part-6 median man-made noise: Fam(dB) = c - d*log10(f_MHz). Same table
# and quiet-rural@7MHz anchor as channel_sim (--No sets the quiet anchor; a busier
# environment scales the floor UP from there, so the reported SNR3k drops accordingly).
# Categories are relative guides (underlying dataset is dated); default off = untouched.
P372_ENV = {"city": (76.8, 27.7), "residential": (72.5, 27.7),
            "rural": (67.2, 27.7), "quiet": (53.6, 28.6)}


def p372_fam_delta(env, band_mhz):
    """Man-made-noise delta (dB) of `env` at `band_mhz` relative to quiet-rural @ 7 MHz."""
    if env not in P372_ENV:
        sys.exit(f"hfchan: unknown --noise-env '{env}' (choices: {', '.join(P372_ENV)})")
    c, d = P372_ENV[env]
    cq, dq = P372_ENV["quiet"]
    return (c - d * np.log10(band_mhz)) - (cq - dq * np.log10(7.0))


class AnalyticClip:
    """Streaming analytic-magnitude clipper (codec2 `ch` --clip): form the analytic
    signal (FIR Hilbert, state across blocks), clip |z| to `clip`, return the real
    part. Off (clip >= 32767) leaves the real path untouched -- the baseline stays a
    plain pipe. Counts samples whose magnitude exceeded the ceiling."""

    def __init__(self, fs, clip, hilbert_taps=255):
        self.clip = float(clip)
        self.h, self.gdelay = _hilbert_fir(hilbert_taps)
        self.hist_len = len(self.h)
        self.hist = np.zeros(self.hist_len)
        self.nclipped = 0

    def process(self, block):
        n = len(block)
        buf = np.concatenate((self.hist, block))
        imag_full = np.convolve(buf, self.h, mode="valid")
        base = self.hist_len - self.gdelay
        re = buf[base:base + n]
        im = imag_full[base - self.gdelay: base - self.gdelay + n]
        mag = np.hypot(re, im)
        over = mag > self.clip
        self.nclipped += int(np.count_nonzero(over))
        scale = np.where(over, self.clip / np.maximum(mag, 1e-9), 1.0)
        out = re * scale
        self.hist[:] = buf[-self.hist_len:]
        return out


class FreqShift:
    """Constant carrier offset (codec2 `ch` --freq): y = Re{z * e^{j2*pi*f*t}}, analytic
    z via streaming FIR Hilbert. Same construction as rig_effects.FreqShift (imported
    separately there for the two-station differential; here it is one-way)."""

    def __init__(self, fs, foff_hz, hilbert_taps=255):
        self.fs = fs
        self.foff = float(foff_hz)
        self.h, self.gdelay = _hilbert_fir(hilbert_taps)
        self.hist_len = len(self.h)
        self.hist = np.zeros(self.hist_len)
        self.t = 0

    def process(self, block):
        n = len(block)
        buf = np.concatenate((self.hist, block))
        imag_full = np.convolve(buf, self.h, mode="valid")
        base = self.hist_len - self.gdelay
        z = buf[base:base + n] + 1j * imag_full[base - self.gdelay: base - self.gdelay + n]
        ph = (2.0 * np.pi * self.foff / self.fs) * (self.t + np.arange(n))
        out = np.real(z * np.exp(1j * ph))
        self.hist[:] = buf[-self.hist_len:]
        self.t += n
        return out

    def process_analytic(self, z):
        """The same shift of a block that is already analytic (complex in and out,
        no Hilbert transformer): --tx-chain rig hands this the PA's complex output."""
        n = len(z)
        ph = (2.0 * np.pi * self.foff / self.fs) * (self.t + np.arange(n))
        self.t += n
        return z * np.exp(1j * ph)


class SsbFilter:
    """Butterworth SSB audio bandpass, second-order sections, state carried across
    blocks -- the same design as channel_sim.RigBPF (order 6, 300-2700 Hz default).
    NOTE: comparable to, not bit-identical with, ch's FIR ssbfilt_coeff; SNR3k is
    reported pre-filter so this choice does not move the reported number."""

    def __init__(self, fs, lo=300.0, hi=2700.0, order=6):
        if butter is None:
            raise RuntimeError("hfchan --ssbfilt needs scipy (pip install scipy)")
        self.sos = butter(order, [lo, hi], btype="band", fs=fs, output="sos")
        self.zi = np.zeros((self.sos.shape[0], 2))

    def process(self, mono):
        y, self.zi = sosfilt(self.sos, mono, zi=self.zi)
        return y


def _pair(s, cast=float):
    """Parse 'A' or 'A,B' -> (A, B|None)."""
    parts = str(s).split(",")
    a = cast(parts[0])
    b = cast(parts[1]) if len(parts) > 1 and parts[1] != "" else None
    return a, b


def build_parser():
    p = argparse.ArgumentParser(
        prog="hfchan", add_help=True,
        description="One-way HF channel filter (codec2 `ch`-compatible CLI over "
                    "skywave channel physics).")
    p.add_argument("infile", nargs="?", default="-", help="raw int16 in ('-'=stdin)")
    p.add_argument("outfile", nargs="?", default="-", help="raw int16 out ('-'=stdout)")
    # --- codec2 ch-compatible ---
    p.add_argument("--No", type=float, default=-100.0, help="AWGN density dB/Hz (ch default -100)")
    p.add_argument("--Fs", type=int, default=8000, help="sample rate Hz (default 8000)")
    p.add_argument("--freq", "--foff", type=float, default=0.0, dest="freq",
                   help="carrier frequency offset Hz")
    p.add_argument("--gain", type=float, default=1.0, help="linear input gain")
    p.add_argument("--drive-chain", default=None, choices=("legacy", "rig"),
                   help="the transmit chain a --profile's [tx] drive was chosen for. "
                        "A profile's drive other than 1 runs on the rig chain only "
                        "with --drive-chain rig; a --gain typed here needs nothing")
    p.add_argument("--clip", type=float, default=32767.0,
                   help="clip level: the RF envelope ceiling under --tx-chain rig "
                        "(at most 32767), an analytic-magnitude clip under legacy")
    p.add_argument("--mpg", action="store_const", const="mpg", dest="ch_preset")
    p.add_argument("--mpp", action="store_const", const="mpp", dest="ch_preset")
    p.add_argument("--mpd", action="store_const", const="mpd", dest="ch_preset")
    p.add_argument("--multipath_delay", type=float, default=None, help="override fade delay ms")
    p.add_argument("--ssbfilt", type=int, default=1, help="SSB bandpass 0|1 (default 1)")
    # --- skywave extras ---
    p.add_argument("--fade", default=None, help="named preset from watterson.PRESETS")
    p.add_argument("--doppler", type=float, default=None, help="explicit fade Doppler Hz")
    p.add_argument("--delay", type=float, default=None, help="explicit fade delay ms")
    p.add_argument("--seed", type=int, default=1234, help="RNG seed (deterministic)")
    p.add_argument("--dur", type=float, default=1200.0, help="fade pre-gen seconds (wraps after)")
    p.add_argument("--pa-rapp", default=None, metavar="P[,VSAT]", help="Rapp soft-PA")
    p.add_argument("--tx-chain", default=None, choices=("legacy", "rig"),
                   help="transmit chain: rig (TX filter -> ALC -> PA on the RF "
                        "envelope; the default since RIG_GEN 9) or legacy (PA on "
                        "audio samples, no TX filter; the default until then)")
    p.add_argument("--tx-ssbfilt", default=None, metavar="LO,HI|off",
                   help="rig: transmit SSB filter band Hz (default 150,2900)")
    # The rig-chain flags all start --tx-, so they cannot make an abbreviation of
    # an older flag ambiguous (--pa for --pa-rapp, --a for --agc still work).
    p.add_argument("--tx-alc", dest="alc", default=None, metavar="DB[,MS]|modern|legacy",
                   help="rig: burst-onset ALC overshoot ahead of the PA")
    p.add_argument("--tx-alc-loop", dest="alc_loop", default=None,
                   metavar="NAME[,DRIVE_DB[,LEVEL_DB[,RELEASE_MS]]]",
                   help="rig: ALC levelling loop (off, ideal, modern or legacy) in the "
                        "PA stage")
    p.add_argument("--tx-sideband", dest="pa_sideband", default=None,
                   choices=("ssb", "fold"),
                   help="rig: PA audio output, wanted sideband only (ssb, default) "
                        "or the folded real part")
    p.add_argument("--agc", nargs="?", const="data", default=None, metavar="data|voice",
                   help="receiver AGC (burst-head gain error)")
    p.add_argument("--impulsive-vd", default=None, metavar="DB[,K]",
                   help="P.372 impulsive noise (replaces Gaussian)")
    p.add_argument("--qrm-occ", default=None, metavar="OCC[,INR]", help="CW-Morse QRM")
    p.add_argument("--noise-env", default=None, metavar="quiet|rural|residential|city",
                   help="P.372 man-made noise environment (scales the floor from the "
                        "quiet-rural anchor --No sets)")
    p.add_argument("--band-mhz", type=float, default=7.0, help="band MHz for --noise-env")
    p.add_argument("--block", type=int, default=1024, help="processing block samples")
    p.add_argument("--quiet", action="store_true", help="suppress stderr stats")
    # Declarative channel profile (shared with the simulator). CLI flags override it.
    p.add_argument("--profile", default=None, metavar="FILE.toml",
                   help="load a channel_profile (TOML/JSON); flags override it")
    p.add_argument("--sigma", type=float, default=None, metavar="STD",
                   help="per-sample int16 noise std (profile-native; overrides --No)")
    return p


def resolve_fade(a):
    """Return (delay_ms, doppler_hz) or None. Priority: explicit --doppler/--delay >
    --fade NAME > ch --mpg/--mpp/--mpd. --multipath_delay overrides the delay (ch)."""
    fade = None
    if a.doppler is not None or a.delay is not None:
        fade = (a.delay if a.delay is not None else 1.0,
                a.doppler if a.doppler is not None else 1.0)
    elif a.fade:
        preset = watterson.PRESETS.get(a.fade)
        if preset is None:
            sys.exit(f"hfchan: unknown --fade '{a.fade}' "
                     f"(choices: {', '.join(k for k in watterson.PRESETS if k != 'off')})")
        fade = preset
    elif a.ch_preset:
        fade = CH_PRESETS[a.ch_preset]
    if fade is None:
        return None
    delay_ms, doppler_hz = fade
    if a.multipath_delay is not None:
        delay_ms = a.multipath_delay
    return (delay_ms, doppler_hz)


def main(argv=None):
    p = build_parser()
    # a --profile supplies argparse defaults; explicitly-passed flags still override
    # (set_defaults changes the default, a passed flag wins). Harness-only profile fields
    # (link/tr/alc/reverse) have no hfchan knob and are ignored.
    prelim, _ = p.parse_known_args(argv)
    from_profile = {}
    if prelim.profile:
        from skywave import channel_profile
        from_profile = channel_profile.to_hfchan_defaults(
            channel_profile.load_profile(prelim.profile))
        p.set_defaults(**from_profile)
    a = p.parse_args(argv)
    if not a.tx_chain:                 # neither the command line nor a profile named one
                                       # (a profile's empty `[tx] chain` names none)
        from skywave import txchain
        a.tx_chain = txchain.DEFAULT_TX_CHAIN
    # set_defaults bypasses argparse's `choices`, so a profile's chain is checked here
    if a.tx_chain not in ("legacy", "rig"):
        sys.exit(f"hfchan: unknown transmit chain '{a.tx_chain}' (profile [tx] chain "
                 "or --tx-chain: use legacy or rig)")
    # A profile's ALC and TX filter belong to the rig chain. When the chain that
    # runs is legacy (the profile names none, or --tx-chain legacy overrode a rig
    # profile), they go unused, as they always did (the same flags typed on the
    # command line are still refused below).
    given = [v.split("=", 1)[0] for v in
             (sys.argv[1:] if argv is None else [str(v) for v in argv])]

    def typed(flag, shortest):                 # argparse accepts unique abbreviations
        return any(len(k) >= len(shortest) and flag.startswith(k) for k in given)
    # A PROFILE's drive on the rig chain must be declared for it. A profile is
    # shared with channel_sim, where `[tx] drive` is TXGAIN: a stored number,
    # chosen for one chain (legacy takes a sample peak before the TX filter,
    # rig the RF envelope peak after it), and the simulator refuses it on a
    # chain it is not declared for. The same profile must not then run here
    # unsaid. Only the profile's drive is asked: a --gain typed on the command
    # line is ch's own flag and a choice made for this file, and is taken as it
    # is (it also replaces the profile's drive, as any flag replaces a default).
    # One-way, like the simulator's rule: legacy takes any drive.
    if (a.tx_chain == "rig" and "gain" in from_profile and not typed("--gain", "--g")
            and float(from_profile["gain"]) != 1.0 and a.drive_chain != "rig"):
        named = typed("--tx-chain", "--tx-c") or bool(from_profile.get("tx_chain"))
        sys.exit(
            f"hfchan: the profile's [tx] drive = {from_profile['gain']:g} is a "
            f"transmit drive, and this run uses the rig transmit chain"
            + ("" if named else " (no chain was named, and rig is the default since "
                                "RIG_GEN 9)")
            + ". A stored drive is valid only for the chain it was chosen for. If it "
              "was chosen for rig, add --drive-chain rig; if it was chosen for the "
              "legacy chain, run --tx-chain legacy; or give --gain yourself (a typed "
              "gain is taken as it is)."
            + (" (--drive-chain legacy declares it for another chain.)"
               if a.drive_chain else ""))
    # The ALC loop, one field at a time, as channel_sim takes it (a profile is
    # applied there with setdefault per knob): the name is --tx-alc-loop's, else
    # the profile's; each number is the flag's if the flag gives it, else the
    # profile's, else the default. So --tx-alc-loop legacy over a profile with
    # alc_loop_drive_db = 6 runs legacy at 6 dB, as SIM_ALC_LOOP=legacy over the
    # same SIM_PROFILE does. From here on a.alc_loop is None or the whole
    # "name,drive,level[,release]".
    prof_nums = dict(getattr(a, "alc_loop_profile", None) or {})
    loop_from_profile = ("alc_loop" in from_profile
                         and not typed("--tx-alc-loop", "--tx-alc-"))
    if a.alc_loop is not None:
        parts = [v.strip() for v in str(a.alc_loop).split(",")]
        head = parts[0].lower()
        if head == "off":                      # said out loud: the numbers are inert
            a.alc_loop, prof_nums = None, {}
        elif head == "" and len(parts) == 1:   # not set, as an empty SIM_ALC_LOOP is
            a.alc_loop = None
        elif head != "":
            merged = [head]
            for n, (key, dflt) in enumerate((("alc_loop_drive_db", "3"),
                                             ("alc_loop_level_db", "-1"),
                                             ("alc_loop_release_ms", None)), start=1):
                merged.append(parts[n] if len(parts) > n
                              else repr(prof_nums[key]) if key in prof_nums else dflt)
            if merged[-1] is None:
                merged.pop()
            a.alc_loop, prof_nums = ",".join(merged + parts[4:]), {}
    if a.alc_loop is None and prof_nums:
        sys.exit(f"hfchan: the profile's [tx] {', '.join(sorted(prof_nums))} only apply "
                 "with a loop named — set [tx] alc_loop (ideal, modern, legacy, or off "
                 "to leave them unused) or give --tx-alc-loop NAME")
    if a.tx_chain != "rig":
        # (--tx-alc is now also the start of --tx-alc-loop, so only the whole
        # flag counts as typed; argparse itself rejects the shorter forms as
        # ambiguous.)
        if "alc" in from_profile and not typed("--tx-alc", "--tx-alc"):
            a.alc = None
        # A profile's ALC LOOP is not dropped: the loop exists only in the rig
        # chain, channel_sim refuses it on the legacy one, and so does this.
        if a.alc_loop is not None and loop_from_profile:
            sys.exit("hfchan: the profile's [tx] alc_loop is part of the rig transmit "
                     "chain — add --tx-chain rig (or [tx] chain = \"rig\"), or "
                     "--tx-alc-loop off")
        if "tx_ssbfilt" in from_profile and not typed("--tx-ssbfilt", "--tx-ss"):
            a.tx_ssbfilt = None
    Fs = a.Fs
    rng = np.random.default_rng(a.seed)

    # Noise floor: --sigma (profile-native per-sample int16 std) wins; else the --No
    # bridge (see module docstring; verified vs the ch binary). SNR3k is reported from
    # measured power either way; under --sigma we back-fill a.No so the banner is honest.
    if a.sigma is not None:
        noise_std = float(a.sigma)
        a.No = (10.0 * np.log10(2.0 * noise_std * noise_std / (Fs * 1e6))
                if noise_std > 0 else -100.0)
    else:
        No = 10.0 ** (a.No / 10.0) * 1e6
        noise_std = np.sqrt(Fs * No / 2.0)
    # P.372 man-made noise: scale the floor before it feeds Gaussian/impulsive/QRM,
    # exactly as channel_sim scales SIGMA (so all noise sources track the environment).
    if a.noise_env is not None:
        noise_std *= 10.0 ** (p372_fam_delta(a.noise_env, a.band_mhz) / 20.0)

    # ---- build the stage chain (each stage: real block -> real block) ----
    rig = a.tx_chain == "rig"
    if not rig:
        for flag, val in (("--tx-ssbfilt", a.tx_ssbfilt), ("--tx-alc", a.alc),
                          ("--tx-alc-loop", a.alc_loop),
                          ("--tx-sideband", a.pa_sideband)):
            if val is not None:
                sys.exit(f"hfchan: {flag} is part of the rig transmit chain — "
                         "add --tx-chain rig")
    clip_stage = AnalyticClip(Fs, a.clip) if a.clip < 32767.0 and not rig else None
    if a.pa_rapp is not None:
        pa_p, pa_vsat = _pair(a.pa_rapp)
        pa_vsat = pa_vsat if pa_vsat is not None else 32767.0
    else:
        pa_p = None
    tx_ssb = alc_stage = env_pa = None
    fade = resolve_fade(a)
    # rig: the frequency shift and the fade take the PA's complex output directly
    # (no Hilbert transformer of their own), unless the PA folds.
    carry = rig and a.pa_sideband != "fold" and bool(a.freq or fade is not None)
    if rig:
        tx_ssb, alc_stage, env_pa = _build_rig_tx(a, Fs, pa_p,
                                                  pa_vsat if pa_p is not None else None,
                                                  analytic=carry)
    foff_stage = FreqShift(Fs, a.freq) if a.freq else None
    fade_stage = (watterson.WattersonChannel(Fs, fade[0], fade[1], a.dur, a.seed)
                  if fade is not None else None)
    impulsive = None
    if a.impulsive_vd is not None:
        vd, kdb = _pair(a.impulsive_vd)
        impulsive = ImpulsiveNoise(noise_std, vd, kdb if kdb is not None else 26.0)
    qrm = None
    if a.qrm_occ is not None:
        occ, inr = _pair(a.qrm_occ)
        qrm = QrmGenerator(Fs, rng, noise_std, occupancy=occ,
                           inr_db=inr if inr is not None else 10.0)
    ssb = SsbFilter(Fs) if a.ssbfilt else None
    env_meter = _Envelope()
    agc = None
    if a.agc is not None:
        rel = 100.0 if a.agc == "data" else 300.0
        agc = RxAgc(Fs, attack_ms=2.0, release_ms=rel)

    fin = sys.stdin.buffer if a.infile == "-" else open(a.infile, "rb")
    fout = sys.stdout.buffer if a.outfile == "-" else open(a.outfile, "wb")

    # ---- ch-compatible stats accumulators ----
    nsamples = 0
    tx_pwr = 0.0            # analytic power of the shaped TX (ch convention: 2x real)
    noise_pwr = 0.0         # complex-equivalent injected-noise power (2x real)
    peak = 0.0
    nclipped = 0
    noutclipped = 0
    alc_in_peak = 0.0          # rig: envelope peak going into the ALC loop

    bytes_per = 2
    while True:
        raw = fin.read(a.block * bytes_per)
        if not raw:
            break
        block = np.frombuffer(raw, dtype="<i2").astype(np.float64)
        n = len(block)
        if n == 0:
            break

        # --- TX shaping: gain -> (Rapp PA | analytic clip) ---
        w = block * a.gain
        if rig:                                        # gain -> TX filter -> ALC -> envelope PA
            if tx_ssb is not None:
                w = tx_ssb.process(w)
            if alc_stage is not None:
                w = alc_stage.process(w)
            if env_pa.alc is not None:
                w = w * env_pa.alc_drive              # the drive into the ALC loop
            w = env_pa.process(w)
            if env_pa.alc is not None and env_pa.blk_alc_in_peak > alc_in_peak:
                alc_in_peak = env_pa.blk_alc_in_peak
            nclipped = env_pa.nover
        elif pa_p is not None:                         # Rapp soft-PA (channel_sim formula)
            ax = np.abs(w) / pa_vsat
            nclipped += int(np.count_nonzero(ax > 1.0))
            w = w / np.power(1.0 + np.power(ax, 2.0 * pa_p), 1.0 / (2.0 * pa_p))
        elif clip_stage is not None:
            w = clip_stage.process(w)

        # --- TX-power / peak stats (analytic magnitude, post-shaping, pre-fade) ---
        za = env_meter.mag(w)
        tx_pwr += float(np.dot(za, za))
        if nsamples > 255:                             # skip HT priming, like ch
            # rig: the PA's own RF envelope peak (the PEP). The audio here is only
            # the wanted sideband of it, whose envelope is a different quantity.
            peak = max(peak, env_pa.blk_env_peak if rig else float(za.max()))

        # --- channel: freq shift -> fade ---
        if carry:
            zc = env_pa.z_out
            if foff_stage is not None:
                zc = foff_stage.process_analytic(zc)
            if fade_stage is not None:
                zc = fade_stage.process_analytic(zc)
            w = zc.real.copy()
        else:
            if foff_stage is not None:
                w = foff_stage.process(w)
            if fade_stage is not None:
                w = fade_stage.process(w)

        # --- additive noise (Gaussian or P.372 impulsive) + optional QRM ---
        noise = np.empty(n)
        if impulsive is not None:
            impulsive.fill(rng, noise)
        else:
            rng.standard_normal(n, out=noise)
            noise *= noise_std
        w = w + noise
        noise_pwr += 2.0 * float(np.dot(noise, noise))
        if qrm is not None:
            qrm.fill(w)                                # in-place add of interference

        # --- RX chain: SSB filter -> AGC ---
        if ssb is not None:
            w = ssb.process(w)
        if agc is not None:
            w = agc.process(w)

        # --- output int16 with rail clipping (ch counts OutClipped) ---
        noutclipped += int(np.count_nonzero((w > 32767.0) | (w < -32767.0)))
        np.clip(w, -32767.0, 32767.0, out=w)
        fout.write(w.astype("<i2").tobytes())
        if fout is sys.stdout.buffer:
            fout.flush()
        nsamples += n

    if fin is not sys.stdin.buffer:
        fin.close()
    if fout is not sys.stdout.buffer:
        fout.close()

    if not a.quiet and nsamples:
        _print_stats(sys.stderr, a, Fs, nsamples, tx_pwr, noise_pwr, peak,
                     nclipped, noutclipped)
        if rig:                                        # an extra line; ch's four are unchanged
            band = (f"{tx_ssb.band[0]:g}-{tx_ssb.band[1]:g}" if tx_ssb is not None
                    else "off")
            alc = (f"loop:{env_pa.alc_name}({env_pa.alc.describe()}),"
                   f"drive=+{env_pa.alc_drive_db + 0.0:g}dB" if env_pa.alc is not None
                   else a.alc if alc_stage is not None else "off")
            print(f"hfchan: tx_chain: rig  tx_ssbfilt: {band}  alc: {alc}  "
                  f"pa: {env_pa.describe()}", file=sys.stderr)
            if env_pa.alc is not None:
                # What the loop did. A signal that never reaches the level passes
                # at fixed gain, and so does one that goes over it only inside an
                # onset allowance: the simulator's rows show both as
                # alc_min_drive_db <= 0, and here it is said outright.
                lp = env_pa.alc
                if lp.cut_db_max > 0 or alc_in_peak <= 0:
                    print(f"hfchan: alc loop cut: mean {lp.cut_db_mean:.2f} dB, "
                          f"max {lp.cut_db_max:.2f} dB", file=sys.stderr)
                elif alc_in_peak < lp.level:
                    print(f"hfchan: alc loop cut: none. The signal never reached the "
                          f"ALC loop's level (peak "
                          f"{20.0 * np.log10(lp.level / alc_in_peak):.2f} dB under it): "
                          f"it passed at fixed gain; raise DRIVE_DB to level it",
                          file=sys.stderr)
                else:
                    print(f"hfchan: alc loop cut: none. The signal went over the "
                          f"ALC loop's level only inside the preset's onset allowance "
                          f"(peak {20.0 * np.log10(alc_in_peak / lp.level):.2f} dB over "
                          f"it): it passed at fixed gain; raise DRIVE_DB to level it",
                          file=sys.stderr)
    return 0


def _build_rig_tx(a, Fs, pa_p, pa_vsat, analytic=False):
    """The --tx-chain rig stages: (TX SSB filter | None, ALC | None, EnvelopePA)."""
    spec = (a.tx_ssbfilt or "").strip().lower()
    if spec in ("off", "0"):
        tx_ssb = None
    else:
        try:
            lo, hi = (TX_SSB_DEFAULT if not spec
                      else tuple(float(v) for v in spec.split(",")))
        except ValueError:
            sys.exit(f"hfchan: --tx-ssbfilt wants LO,HI in Hz or 'off' (got '{a.tx_ssbfilt}')")
        if not 0.0 < lo < hi < Fs / 2.0:
            sys.exit(f"hfchan: --tx-ssbfilt {lo:g},{hi:g} must satisfy 0 < LO < HI < "
                     f"Fs/2 ({Fs / 2:g})")
        tx_ssb = SsbFilter(Fs, lo, hi)
        tx_ssb.band = (lo, hi)
    alc_stage = None
    if a.alc is not None:
        name = str(a.alc).strip().lower()
        if name in ALC_PRESETS:
            db, ms, rearm = ALC_PRESETS[name]
        else:
            try:
                db, ms = _pair(name)
            except ValueError:
                sys.exit(f"hfchan: --tx-alc wants DB[,MS] or one of "
                         f"{', '.join(ALC_PRESETS)} (got '{a.alc}')")
            ms, rearm = (10.0 if ms is None else ms), None
        alc_stage = AlcOvershoot(Fs, db, ms, nch=1, sample_onset=True,
                                 rearm_s=rearm if rearm else ALC_RAW_REARM_S)
    if pa_p is not None and a.clip != 32767.0:
        sys.exit("hfchan: under --tx-chain rig give --pa-rapp (Rapp) OR --clip (hard "
                 "limit) for the PA, not both")
    vsat, p = (pa_vsat, pa_p) if pa_p is not None else (a.clip, 0.0)
    if not 0.0 < vsat <= 32767.0:
        sys.exit(f"hfchan: under --tx-chain rig the PA ceiling (--clip, or the VSAT "
                 f"of --pa-rapp) must be in (0, 32767] (got {vsat:g}): the output "
                 "is int16 and full scale is the PEP reference")
    loop = None
    if a.alc_loop is not None:               # main() resolved it: None, or a named loop
        want = "--tx-alc-loop wants NAME[,DRIVE_DB[,LEVEL_DB[,RELEASE_MS]]]"
        if alc_stage is not None and alc_stage.amp != 0.0:
            sys.exit("hfchan: --tx-alc-loop carries its own burst-onset overshoot (the "
                     "preset's); give it OR --tx-alc, not both")
        parts = [v.strip() for v in str(a.alc_loop).strip().lower().split(",")]
        name = parts[0]
        if name not in ALC_LOOP_PRESETS or len(parts) > 4:
            sys.exit(f"hfchan: {want}, NAME off or one of {', '.join(ALC_LOOP_PRESETS)} "
                     f"(got '{a.alc_loop}')")
        try:
            nums = [float(v) for v in parts[1:]]
        except ValueError:
            sys.exit(f"hfchan: {want} (got '{a.alc_loop}')")
        drive_db = nums[0] if len(nums) > 0 else 3.0
        level_db = nums[1] if len(nums) > 1 else -1.0
        release_ms = nums[2] if len(nums) > 2 else None
        if not (0.0 <= drive_db <= 200.0 and -200.0 <= level_db <= 0.0
                and (release_ms is None or 1.0 <= release_ms <= 1e7)):
            # written so that nan and inf fail every comparison
            sys.exit(f"hfchan: --tx-alc-loop needs DRIVE_DB in 0..200 (an ALC only cuts), "
                     f"LEVEL_DB in -200..0 (at or under the PA ceiling) and RELEASE_MS in "
                     f"1..1e+07 (got '{a.alc_loop}')")
        loop = alc_loop_from_preset(Fs, vsat, name, level_db, release_ms)
    pa = EnvelopePA(Fs, vsat, p, sideband=a.pa_sideband != "fold",
                    band=tx_ssb.band if tx_ssb is not None else None,
                    analytic=analytic, alc=loop)
    if loop is not None:
        pa.alc_name, pa.alc_drive_db = name, drive_db
        pa.alc_drive = 10.0 ** (drive_db / 20.0)
    return tx_ssb, alc_stage, pa


class _Envelope:
    """Streaming analytic-magnitude meter for stats only (does not touch the signal
    path). Carries FIR-Hilbert history across blocks -- same construction as the
    signal stages -- so there is no per-block transient and `peak`/CPAPR match ch's
    own HT-ripple envelope rather than a windowing artifact."""

    def __init__(self, hilbert_taps=255):
        self.h, self.gdelay = _hilbert_fir(hilbert_taps)
        self.hist_len = len(self.h)
        self.hist = np.zeros(self.hist_len)

    def mag(self, block):
        n = len(block)
        buf = np.concatenate((self.hist, block))
        imag_full = np.convolve(buf, self.h, mode="valid")
        base = self.hist_len - self.gdelay
        re = buf[base:base + n]
        im = imag_full[base - self.gdelay: base - self.gdelay + n]
        self.hist[:] = buf[-self.hist_len:]
        return np.hypot(re, im)


def _print_stats(f, a, Fs, nsamples, tx_pwr, noise_pwr, peak, nclipped, noutclipped):
    rms = np.sqrt(tx_pwr / nsamples)
    papr = 10.0 * np.log10(peak * peak / (tx_pwr / nsamples)) if peak > 0 else 0.0
    cno = 10.0 * np.log10(tx_pwr / (noise_pwr / Fs)) if noise_pwr > 0 else float("inf")
    snr3k = cno - 10.0 * np.log10(3000.0)
    outclip_pct = noutclipped * 100.0 / nsamples
    print(f"hfchan: Fs: {Fs} NodB: {a.No:.2f} foff: {a.freq:.2f} Hz "
          f"clip: {a.clip:.2f} ssbfilt: {a.ssbfilt}", file=f)
    print(f"hfchan: SNR3k(dB): {snr3k:8.2f}  C/No....: {cno:8.2f}", file=f)
    print(f"hfchan: peak.....: {peak:8.2f}  RMS.....: {rms:8.2f}   CPAPR.....: {papr:5.2f}",
          file=f)
    print(f"hfchan: Nsamples.: {nsamples:8d}  clipped.: {nclipped * 100.0 / nsamples:8.2f}%  "
          f"OutClipped: {outclip_pct:5.2f}%", file=f)
    if outclip_pct > 0.1:
        print("hfchan: WARNING output clipping", file=f)


if __name__ == "__main__":
    sys.exit(main())
