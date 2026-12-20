#!/usr/bin/env python3
"""Shared half-duplex HF channel simulator.

ONE process replaces the two `arecord | noise_pipe_gain.py | aplay` relays. It owns
all four snd-aloop devices, reading both stations' TX captures and writing both RX
playbacks, and applies the on-air transform in between:

    A_TX (cap plughw:2,0) --\\                 /-> B_RX (play plughw:5,1)
                             >--[ channel ]--<
    B_TX (cap plughw:4,1) --/                 \\-> A_RX (play plughw:3,0)

Per direction the channel is:  level(gain->PEP clip) -> [fade] -> [delay] -> +AWGN.
(That line is the older `legacy` transmit order. The transmit side in full, and
its two orders -- `rig`, the real-transmitter order and the default for a sideband
run, and `legacy` -- are described at SIM_TX_CHAIN below.)
Half-duplex keying/collision, link delay and Watterson fade are added in later phases;
PHASE 0 is a behavior-equivalent passthrough of the current dual-pipe AWGN rig
(B_RX = clip(gain*A_TX)+noise, A_RX = clip(gain*B_TX)+noise), so it is a pure regression.

The two directions run on INDEPENDENT THREADS — faithfully mirroring the original two
separate pipes. This matters: a half-duplex modem stops driving its TX output stream when
it switches to receive, which stalls that capture's blocking read; coupling the two reads
in one loop would let an idle capture freeze the *other* direction and deadlock the ARQ
handshake (observed: Mercury hung at PENDING). Independent threads keep each direction
flowing on its own clock, exactly as the two pipes did.

Env:
  TXGAIN   transmitter drive (sets the drive level); applied before the PEP clip [1.0]
  SKYW_TXGAIN_CHAIN  the transmit chain TXGAIN / SIM_TXGAIN_A / SIM_TXGAIN_B were
           calibrated for. On a chain other than legacy (rig is the default) a
           drive other than 1.0 is refused, exit code 3, unless this names that
           chain. See the note at GAIN_CHAIN.
  SIGMA    fixed channel noise std (int16 LSBs), added after the peak clip.
           Specified AT THE REFERENCE CABLE RATE (SIM_SIGMA_REF_FS): the injected
           per-sample std is scaled by sqrt(FS/REF), keeping the modem-passband
           noise density -- and so the cell's SNR -- invariant across cable
           rates. 48 kHz-calibrated cell values stay valid verbatim at any FS. [0.0]
  SIM_SIGMA_REF_FS  reference rate for the SIGMA semantics above; 0 = disable
           (SIGMA is then the raw per-sample std at the cable rate)         [48000]
  SIM_ATTEN_DB  path-loss attenuation applied to the signal only, after fade/foff/skew
           and before the delay line and AWGN (level(gain->clip)->[fade]->ATTEN->
           [delay]->+AWGN). Reaches deeper SNR than SIGMA alone can (SIGMA vs int16
           rails), and every modem takes the same dB so equal-PEP fairness is preserved.
  SIM_ATTEN_SCHEDULE  stepped path loss on the same stage: "<db>:<seconds>,<db>:<seconds>,
           ...", last seconds 0 = hold for the rest (the SIM_FADE_SCHEDULE grammar).
           Steps at a block boundary on the per-direction audio clock and logs each
           transition to stderr ("[atten-schedule A->B] t=40.00s 0 -> 6") as scoring
           ground truth. Mutually exclusive with SIM_ATTEN_DB (exit 2). The wrongness-arm
           construction for a rate walk: a clean lead, then the channel pulled out from
           under a placement (FM cell B2.1, 2026-09-03).
           Does NOT touch TXGAIN or the TX-stats accumulator (_accum runs pre-ATTEN, in
           tx_shape()) — a consumer of act_rms must subtract SIM_ATTEN_DB from any SNR it
           derives from act_rms/SIGMA, or its SNR will read high by exactly this amount.
           [0.0]
  SEED     base RNG seed; per-direction seeds = SEED+11 (A->B), SEED+22 (B->A)      [1234]
  NP_STATS if set, write per-direction signal stats JSON to <path>.11 / <path>.22
           (incl. key_duty aggregate airtime and key_bursts, the keyed-burst /
           T-R-switch count for per-run turnaround accounting)
  SIM_BLOCK    pipe block size in frames/channel                                    [1024]
  SIM_FS       cable sample rate in Hz. 48000 (default) is the validated soundcard
               rate; 8000 runs the cable at a modem's native rate for device-free
               sock transports (e.g. mercury -x sock, 8 kHz mono, no resampler).
               All channel physics (rig BPF, Watterson, rig effects, noise BW,
               link delay) re-derive from FS.                                      [48000]
  SIM_VERBOSE  if "1", print per-direction block-time health (p99/worst) on exit

The block loop is allocation-free in the core path incl. link delay + QRM (preallocated numpy buffers, rng.standard_normal(out=)); the optional fx AGC/skew/BPF process() internals still allocate per block (SIM_VERBOSE p99/worst block-time is the canary)
so GC/jitter can't starve the ALSA callbacks during long fading soaks. The real-time-
critical ALSA I/O stays in arecord/aplay (C); Python only keeps the pipes drained.

TRANSPORT:
  SIM_TRANSPORT=alsa (default)  the four arecord/aplay aloop endpoints above.
  SIM_TRANSPORT=sock            framed unix-domain sockets (sock_frames.py), one per
    station at <SIM_SOCK_DIR>/a.sock + b.sock. The channel transform, keying, stats
    and the two independent direction threads are IDENTICAL — only the block I/O
    changes. Station frames may carry PTT in-band (block-exact edges); a frame with
    ptt=255 leaves keying to the stdin PTT relay, unchanged. Wall clock is retained
    in stage 1: pacing comes from whatever paces the stations (the sock<->ALSA shim
    at real time, later the lockstep virtual clock of stage 2).
  SIM_SOCK_DIR     socket directory                       [/tmp/simsock-<pid>]
  SIM_SOCK_SHIM=1  spawn sock_alsa_shim.py for both stations (the stage-1
                   regression topology: real binaries on the aloop cable, sim on
                   sockets; harnesses need no change beyond the two SIM_* keys)
  SIM_SOCK_ACCEPT_S  accept timeout waiting for both stations                [30]
  SIM_SOCK_BUF     SO_SNDBUF/SO_RCVBUF per socket, bytes — sized to mirror the
                   old sim->aplay pipe capacity, keeping transport buffering (and
                   thus turnaround latency) comparable                    [65536]
  SIM_LISTEN=[HOST:]PORT | HOST   serve the stations over TCP instead: the same
    frames on one port, so they can run on other machines. The first station
    to connect is A, the second B; a third is turned away while a pair runs;
    when either station leaves, the pair ends and the sim waits for the next
    two (fresh rig, virtual clock from zero). armstrong stations connect with
    `--relay HOST[:PORT]`: this is armstrong-relay's role and wire, with the
    channel added. Stations must send in-band PTT (no stdin relay). A bare PORT
    binds loopback only; give 0.0.0.0 (or an address) to serve other machines,
    and a bare HOST takes port 8340. There is no authentication. It defaults
    SIM_TRANSPORT=sock SIM_CLOCK=virt_time SIM_HALF_DUPLEX=1 SIM_PTT=1
    SIM_VIRT_MAX_RATIO=1 (setdefault: explicit env and profiles win). Each
    block is a round trip to both stations, so a path slower than a block
    (21 ms at the defaults) runs slower than real time; what the modems see is
    unchanged.
  SIM_LISTEN_STALL_S  end a pair whose station answers nothing this long;
                   0 = wait forever                                          [60]
  SIM_LISTEN_ONCE=1   exit after the first pair ends
"""
import os
import sys
import json
import math
import time
import signal
import socket
import threading
import subprocess as sp
import gc
import numpy as np

from skywave import sock_frames
from skywave import _platform

try:
    from skywave.rig_version import RIG_GEN
except ImportError:  # run outside the skywave source dir
    RIG_GEN = -1

# `python -m skywave.channel_sim --sigma 300 ...` takes the same command line as
# skywave-channel (channel_cli.py): each flag is written into its environment
# variable here, before any setting below is read. Imports never parse argv.
if __name__ == "__main__" and len(sys.argv) > 1:
    from skywave import channel_cli
    channel_cli.apply_argv(sys.argv[1:])

# FS is read below, AFTER the profiles apply (so a channel/transport profile can
# set SIM_FS like any other SIM_* knob).
# SIM_PROFILE=<file.toml|.json> pre-populates the SIM_* channel knobs
# from a declarative channel_profile BEFORE the reads below. setdefault semantics: any
# SIM_* already in the environment (campaign/operator) OVERRIDES the profile (explicit env wins).
from skywave import channel_profile as _channel_profile
# which drives the CALLER set, before a profile adds its own with setdefault: the
# drive refusal below names a profile's drive as the profile's
_DRIVES_SET_BY_CALLER = {_k for _k in ("TXGAIN", "SIM_TXGAIN_A", "SIM_TXGAIN_B")
                         if _k in os.environ}
_PROFILE_NAME = _channel_profile.apply_to_environ()
# SIM_TRANSPORT_PROFILE=<file.toml|.json> pre-populates the transport
# knobs (SIM_TRANSPORT/SIM_SOCK_*/SIM_CLOCK) from a declarative transport_profile BEFORE
# the TRANSPORT reads below. Orthogonal to the channel profile above; same setdefault
# semantics (explicit env wins). Portable, aloop-free selection in one shareable file.
from skywave import transport_profile as _transport_profile
_TRANSPORT_PROFILE_NAME = _transport_profile.apply_to_environ()
# SIM_LISTEN serves the stations over TCP (see TRANSPORT in the header). It is
# an operator mode, so it fills in what a person running two modems by hand
# needs: the sock transport, the lockstep clock, half-duplex with in-band PTT,
# and wall-clock pace. Applied AFTER the profiles and with the same setdefault
# semantics, so a profile or an explicit env var still wins over these.
LISTEN = os.environ.get("SIM_LISTEN", "").strip()
if LISTEN:
    for _k, _v in (("SIM_TRANSPORT", "sock"), ("SIM_CLOCK", "virt_time"),
                   ("SIM_HALF_DUPLEX", "1"), ("SIM_PTT", "1"),
                   ("SIM_VIRT_MAX_RATIO", "1")):
        os.environ.setdefault(_k, _v)
# Cable sample rate. 48 kHz is the validated soundcard default; SIM_FS=8000 runs
# the cable at a modem's native rate for device-free sock transports (see the
# module docstring). Everything downstream (rig BPF, Watterson, rig effects,
# noise, link delay, virtual time) derives from FS.
FS = int(os.environ.get("SIM_FS", "48000").strip() or "48000")
# Cable channel count. Default 2 (the validated setup for VARA/Mercury/ARDOP,
# which open via plughw and adapt). FreeDATA opens the RAW snd-aloop hw device at mono and
# cannot adapt, so its harness sets SIM_NCH=1 (a mono cable matches FreeDATA's native mono
# open). channel_sim treats samples as a flat array, so it is channel-count agnostic.
NCH = int(os.environ.get("SIM_NCH", "2").strip() or "2")
GAIN = float(os.environ.get("TXGAIN", "1.0").strip() or "1.0")
SIGMA = float(os.environ.get("SIGMA", "0.0").strip() or "0.0")
# SIM_ATTEN_DB: path-loss on the signal only (post-fade, pre-delay/noise). Lets deep-fringe
# cells reach SNRs SIGMA alone cannot (a large SIGMA clips the int16 sum instead of lowering
# SNR further). Every modem takes the same dB, so equal-PEP fairness is preserved — do NOT
# fold this into TXGAIN. See module docstring for the correctness trap on derived SNR.
ATTEN_DB = float(os.environ.get("SIM_ATTEN_DB", "0.0").strip() or "0.0")
ATTEN = 10.0 ** (-ATTEN_DB / 20.0)


# The parser lives in its own module so sweep_runner can use it without importing
# this one (which reads, and can refuse, the importing process's environment).
from skywave.atten_schedule import parse_atten_schedule  # noqa: E402,F401


_atten_sched = os.environ.get("SIM_ATTEN_SCHEDULE", "").strip()
if _atten_sched and ATTEN_DB != 0.0:
    sys.exit("channel_sim: SIM_ATTEN_SCHEDULE and SIM_ATTEN_DB are mutually exclusive "
             "(the schedule's first segment is the static value)")
try:
    ATTEN_SCHEDULE = parse_atten_schedule(_atten_sched) if _atten_sched else None
except ValueError as e:
    sys.exit(f"channel_sim: {e}")
SEED = int(os.environ.get("SEED", "1234").strip() or "1234")
STATS = os.environ.get("NP_STATS", "").strip()
# SIM_TXDUMP: if set, dump each direction's post-gain, pre-noise TX stream (the exact bytes the
# act_rms/PAPR stats are computed over) as raw int16 to <SIM_TXDUMP>.<src_name> for offline PAPR
# decomposition (the 13.3 dB-source investigation). Interleaved at SIM_NCH channels.
TXDUMP = os.environ.get("SIM_TXDUMP", "").strip()
# Blocks to skip before tracking robust_peak (the fair PEP), excluding the snd-aloop cold-start
# transient. Default 8 (~170 ms at 21 ms/block) — well before any real burst, well after the glitch.
STATS_SKIP_BLOCKS = int(os.environ.get("SIM_STATS_SKIP_BLOCKS", "8").strip() or "8")
# SIM_PA_P: Rapp soft-PA smoothness. 0 (default) = the historical HARD clip at PEP (bit-exact baseline).
# >0 models a real power amp's AM/AM compression: y = x / (1+(|x|/Vsat)^2p)^(1/2p), so over-driving a
# HIGH-PAPR waveform splatters/distorts sooner than a low-PAPR one (the realism the hard clip misses).
# Drive it via TXGAIN (the drive calibration sets the operating point). SIM_PA_VSAT = PA saturation (LSBs).
# NOTE: real-sample model (adequate for the goodput decode); the spectral/ACPR drive-calibration uses
# the accurate complex-envelope model in `phy::occupied_bandwidth::pa_limited_operating_point` (which
# finds each waveform's max average power within the 2.8 kHz mask). p≈2-3 ≈ a typical SSB PA.
PA_P = float(os.environ.get("SIM_PA_P", "0").strip() or "0")
PA_VSAT = float(os.environ.get("SIM_PA_VSAT", "32767").strip() or "32767")
# SIM_TX_CHAIN: the ORDER of the transmit chain, and which PA model runs in it.
#   rig               gain -> TX rig filter -> ALC -> envelope PA -> TX stats ->
#                     keying. The order of a real SSB transmitter: the exciter's
#                     sideband filter comes first, the ALC acts on the filtered
#                     signal, the PA is last. See Link._tx_shape_rig.
#   legacy            gain -> ALC -> PA on audio samples -> int16 rail -> TX stats
#                     -> keying, and only then the TX rig filter (in deliver_block).
#                     Every corpus before RIG_GEN 9 ran this, and SIM_TX_CHAIN=legacy
#                     still reproduces it byte for byte.
# Unset (or empty), the chain is rig, EXCEPT for an FM-port run (SIM_FM_PORT) and a
# compliance run (SIM_COMPLIANCE), which keep legacy: rig is the SSB power-amplifier
# chain and is refused with either. That rule lives in skywave.txchain, which the
# runner, ChannelConfig and hfchan read too. Until RIG_GEN 9 unset meant legacy.
# What legacy gets wrong (found 2026-12-14): its PA sees peaks the filter would have
# removed, the filter then removes the PA's distortion and regrows the peaks past the
# PA ceiling, so the TX stats (the equal-PEP calibration point) report a peak the rig
# does not emit; and its PA curve acts on |sample|, which makes in-band harmonics and
# sum products an RF PA cannot make. Under `rig`:
#   * SIM_PA_P=0 is a hard limit of the RF ENVELOPE at SIM_PA_VSAT; >0 is Rapp on the
#     envelope (rig_effects.EnvelopePA). SIM_PA_VSAT is honoured in both cases
#     (legacy ignores it when SIM_PA_P=0 and clips at the int16 rail).
#   * the PA delays the signal 10.6 ms (two FIR Hilbert transformers; 5.3 ms with
#     SIM_PA_SIDEBAND=fold). The transformers are sized from the TX rig filter, so
#     a filter that starts at 300 Hz (SIM_RIG_BPF=default|narrow) halves both
#     figures (rig_effects.envelope_pa_taps). VOX keying follows the delayed
#     signal; a PTT edge is not delayed, and the hang tail (SIM_HANG_MS) carries
#     the burst's last samples.
#   * the fade and the frequency offset take the PA's complex (analytic) output
#     directly, so neither adds the 2.65 ms Hilbert delay it has under legacy
#     (15.9 ms at SIM_FS=8000), and both are accurate from the TX filter's low edge
#     up, where the legacy transformer is 2.7 dB short at 150 Hz at 48 kHz. (Not
#     with SIM_PA_SIDEBAND=fold: a folded signal is not analytic, and those stages
#     run their own transformer on it as under legacy.)
#   * the TX stats peak/robust_peak are the RF envelope peak at the PA output (the
#     PEP), not a sample peak, and clip_frac counts envelope samples over VSAT. A
#     TXGAIN calibrated under legacy is not a calibration for rig, and vice versa.
#   * there is no int16 clip on the TX side: the audio of the wanted sideband may
#     exceed VSAT (the RF envelope cannot), and is carried in float like a fade-up.
# Refused with the FM port (its audio path takes the TX filter slot; the live FM
# path has no deviation limiter of its own, see fm_rig.FmDeviationLimit) and with
# SIM_COMPLIANCE (the reference channel has no radio filters). Neither is ever
# reached by the default: both resolve to legacy when no chain is named.
from skywave import txchain as _txchain
TX_CHAINS = _txchain.TX_CHAINS
TX_CHAIN = _txchain.resolve_tx_chain(os.environ)      # after the profiles' setdefaults above
# For messages: a run that named no chain did not choose the one refusing or
# warning, so it is told which chain that is and how to run the other.
_CHAIN_NAMED = bool(os.environ.get("SIM_TX_CHAIN", "").strip())
_RIG_BY_DEFAULT = ("" if _CHAIN_NAMED else
                   " (no SIM_TX_CHAIN was named, and rig is the default chain since "
                   "RIG_GEN 9: SIM_TX_CHAIN=legacy runs the older order)")


def _needs_rig(knobs):
    """What to tell a run that set a rig-only knob on the legacy chain. An
    FM-port or compliance run cannot take SIM_TX_CHAIN=rig (it is refused there),
    so it is told to drop the knob, not to name the chain."""
    if FM_PORT != "off" or COMPLIANCE:
        return (f"unset {knobs}: this is "
                + ("an FM-port" if FM_PORT != "off" else "a SIM_COMPLIANCE")
                + " run, which uses the legacy chain and cannot run rig")
    return f"set SIM_TX_CHAIN=rig, or unset {knobs}"
if TX_CHAIN not in TX_CHAINS:
    raise SystemExit(f"channel_sim: unknown SIM_TX_CHAIN='{TX_CHAIN}' "
                     f"(use {'|'.join(TX_CHAINS)})")
# SIM_PA_SIDEBAND (rig only): what the envelope PA hands on as audio.
#   ssb (default)  only the wanted sideband of the PA's distortion. Products that
#                  fall below the suppressed carrier are splatter in the opposite
#                  sideband: transmitted, but rejected by the far receiver.
#   fold           the plain real part Re{z g}, which folds those products back
#                  into the passband (codec2 `ch --clip` does this). It overstates
#                  in-band distortion by 0.1-1.4 dB, more for a wider waveform;
#                  kept for comparison with instruments that fold.
PA_SIDEBANDS = ("ssb", "fold")
PA_SIDEBAND = os.environ.get("SIM_PA_SIDEBAND", "").strip().lower()
if PA_SIDEBAND and PA_SIDEBAND not in PA_SIDEBANDS:
    raise SystemExit(f"channel_sim: unknown SIM_PA_SIDEBAND='{PA_SIDEBAND}' "
                     f"(use {'|'.join(PA_SIDEBANDS)})")


def rig_ptt_tail_ms(pa, rig_band, fade, foff):
    """How long after a PTT edge a SIM_TX_CHAIN=rig burst is still arriving at the
    half-duplex deliver gate, in ms, and the breakdown as text. The hang tail has
    to cover it. Four things keep the signal behind its PTT edge:

    - the PA's delay;
    - the TX filter's ringing: 2500/f_low ms for the order-6 filter (17 ms from
      150 Hz, 8 ms from 300 Hz), scaled with the order. Measured, the energy
      still to come falls 60 dB under a 250 ms burst at 1250/f_low ms for a
      burst that stays inside the passband, and at up to 2400/f_low ms for one
      that is wider than the filter (100-3200 Hz noise into 300-2400 Hz);
    - the part of the link delay the gate does not follow. The gate is delayed
      by the link delay's whole blocks (Link._rfq), the signal by all of it;
    - the fade's longest path delay, and under SIM_PA_SIDEBAND=fold the fade's
      and the frequency shift's own Hilbert delays (otherwise they take the PA's
      complex output and add none).

    The legacy chain has the last three too and never warned; its tail is
    shorter by the PA delay and the default 80 ms hang covers both."""
    parts = [("PA", pa.delay_ms)]
    if rig_band is not None:
        parts.append(("TX filter", 2500.0 / max(rig_band[0], 1.0) * RIG_ORDER / 6.0))
    if LINK_DELAY_SAMP % BLOCK:
        parts.append(("link delay", 1000.0 * (LINK_DELAY_SAMP % BLOCK) / FS))
    carried = PA_SIDEBAND != "fold"
    samp = 0
    if fade is not None:
        chans = ([ch for _n, ch, _a, _b in fade.segs if ch is not None]
                 if hasattr(fade, "segs") else [fade])
        samp += max([int(getattr(ch, "delay", 0)) for ch in chans] or [0])
        if not carried:
            samp += max([int(getattr(ch, "gdelay", 0)) for ch in chans] or [0])
    if foff is not None and not carried:
        samp += int(foff.gdelay)
    if samp:
        parts.append(("fade/offset", 1000.0 * samp / FS))
    return (sum(ms for _n, ms in parts),
            " + ".join(f"{n} {ms:.1f}" for n, ms in parts))


def make_envelope_pa(band=None, analytic=False):
    """One direction's envelope PA for SIM_TX_CHAIN=rig, from the PA knobs. `band`
    = (lo, hi) of the TX rig filter ahead of it, or None without one: it sizes the
    PA's Hilbert transformers, and so its delay. The Links and the startup banner
    all come through here, so they describe the same PA."""
    from skywave import rig_effects
    alc = (rig_effects.alc_loop_from_preset(FS, PA_VSAT, ALC_LOOP, ALC_LOOP_LEVEL_DB,
                                            ALC_LOOP_RELEASE_MS)
           if ALC_LOOP != "off" else None)
    return rig_effects.EnvelopePA(FS, PA_VSAT, PA_P, sideband=PA_SIDEBAND != "fold",
                                  band=band, analytic=analytic, alc=alc)


def alc_loop_desc(pa):
    """How the banner and the statistics name the loop a PA carries."""
    return f"{ALC_LOOP}({pa.alc.describe()})"
# RX pad: fixed gain applied to signal+noise
# TOGETHER immediately before the int16 cast. Models the real practice of
# setting RX audio output with headroom below ADC full scale; SNR-invariant by
# construction (applied after noise injection). Default −12 dB clears the
# measured worst-case Watterson fade-up (+10 dB over mean in 10 min, all
# presets) with 2 dB margin. SIM_RX_PAD_DB=0 restores the legacy levels.
RX_PAD_DB = float(os.environ.get("SIM_RX_PAD_DB", "-12").strip() or "-12")
RX_PAD = 10.0 ** (RX_PAD_DB / 20.0)
# Active clipping detector (mirrors codec2 `ch`'s "WARNING output
# clipping" at >0.1%). rail_frac is the passive counter; this makes it
# self-announcing so a level regression can't slip past an operator who forgot
# to grep the stats. A nonzero rail_frac on a no-AGC cell means the RX pad is
# not clearing the fade-ups — an instrument level bug (STOP). On an AGC cell
# burst-head clipping is expected, so the warning is advisory there.
RAIL_WARN_FRAC = float(os.environ.get("SIM_RAIL_WARN_FRAC", "0.001").strip()
                       or "0.001")
BLOCK = int(os.environ.get("SIM_BLOCK", "1024").strip() or "1024")  # frames per channel
VERBOSE = os.environ.get("SIM_VERBOSE", "0").strip() == "1"
# VOX keying + half-duplex gate (default OFF => full-duplex passthrough)
HALF_DUPLEX = os.environ.get("SIM_HALF_DUPLEX", "0").strip() == "1"
KEY_THRESH = float(os.environ.get("SIM_KEY_THRESH", "800").strip() or "800")   # TX RMS to key
# Hangtime holds the key through intra-burst gaps but MUST stay under the modem TX->RX
# turnaround: too long (e.g. 400 ms) keeps a just-finished station "keyed" into the peer's
# next burst -> false collision -> zero goodput (observed). 60-100 ms works for these
# continuous-burst OFDM modems; this is a known-risky VOX tuning parameter.
HANG_MS = float(os.environ.get("SIM_HANG_MS", "80").strip() or "80")           # key hold-over
KEYLOG = os.environ.get("SIM_KEYLOG", "").strip()   # if set, log VOX key transitions to <path>.a/.b
# SIM_PTT: gate on REAL PTT (each modem's host PTT ON/OFF, relayed by the harness onto our
# stdin as "a 1"/"a 0"/"b 1"/"b 0") instead of audio-energy VOX — exact key edges, no
# leading-edge clip. The hangtime tail still applies (covers the audio-pipeline latency on
# key-off). Half-duplex must be on for keying to matter.
SIM_PTT = os.environ.get("SIM_PTT", "0").strip() == "1"
# Watterson multipath fade (ITU-R F.1487 Gaussian-scatter, 2-path Rayleigh; see
# watterson.py). SIM_WATTERSON names a channel (good/moderate/poor/nvis/nvis-max/disturbed/
# nvis-disturbed/high-lat) or "off" (default => no fade). SIM_FADE_DOPPLER_HZ +
# SIM_FADE_DELAY_MS override the named preset. Fading is INDEPENDENT per direction and
# power-normalized, so the AWGN SNR3k axis is unchanged on average. SIM_FADE_DUR_S sizes the
# pre-generated gain sequence (cycled if a run is longer). NOTE (F.1487 Annex 3 §6): a fading
# run must last >= 3000/Doppler_Hz s OR average many seeded repeats, else a single short
# transfer is high-variance noise, not a result.
WATTERSON = (os.environ.get("SIM_WATTERSON", "off").strip().lower() or "off")
FADE_DOPPLER = os.environ.get("SIM_FADE_DOPPLER_HZ", "").strip()
FADE_DELAY = os.environ.get("SIM_FADE_DELAY_MS", "").strip()
FADE_DUR_S = float(os.environ.get("SIM_FADE_DUR_S", "3600").strip() or "3600")
FADE_SEED = int(os.environ.get("SIM_FADE_SEED", str(SEED)).strip() or str(SEED))
# Scheduled fading: a time sequence of
# presets within ONE session, the missing instrument for ADAPTIVE rate-control
# logic (static presets never exercise mode switching). Syntax:
#   SIM_FADE_SCHEDULE="good:120,poor:180,good:0"   (name:seconds, last 0 = rest
# of run; names from watterson.PRESETS or "off"). Segments crossfade linearly
# over SIM_FADE_XFADE_S (default 1 s — a real channel transitions continuously;
# a hard swap would inject an artificial phase/gain step). Each transition is
# logged to stderr with its virtual/wall block time as ground truth for
# scoring mode-switch latency. Per-segment fade processes are independently
# seeded (FADE_SEED + 100*index + direction), so paired-seed A/Bs still see
# identical channel realizations. Overrides SIM_WATTERSON when set.
FADE_SCHEDULE = os.environ.get("SIM_FADE_SCHEDULE", "").strip()
FADE_XFADE_S = float(os.environ.get("SIM_FADE_XFADE_S", "1.0").strip() or "1.0")
# Doppler-shaping filter convention (adjudicated 2026-07-28; see watterson.py
# _doppler_gain_lowrate). "milstd" (default since RIG_GEN 8) = MIL-STD-188-110C
# App E time-domain Gaussian taps: realized spread = nominal (the F.1487
# power-spectrum convention). "codec2-2016" (alias "codec2") = the frozen
# legacy realization with SPREAD-DEPENDENT mislabeling (6.03x/1.33x/0.91x/
# 0.79x realized at 0.1/0.5/1/>=2 Hz) — reproduce pre-gen-8 corpora only.
FADE_FILTER = (os.environ.get("SIM_FADE_FILTER", "milstd").strip().lower()
               or "milstd")
# One-flag App-E-reference-channel mode: forces the milstd filter, strips the
# rig SSB BPF (E.4.3: radio filters disabled in a compliance simulator), and
# refuses AGC/ALC composition. Individual knobs explicitly set AGAINST it are
# a config conflict, not a silent override (provenance doctrine).
COMPLIANCE = os.environ.get("SIM_COMPLIANCE", "").strip().lower() in ("1", "true", "milstd")
if COMPLIANCE:
    FADE_FILTER = "milstd"       # explicit contradictions rejected in build_channel_effects
# Rig SSB audio passband (TX + RX). A real SSB transceiver band-limits the audio
# to ~2.4-2.9 kHz on BOTH transmit and receive, so a wide mode's edge carriers (FD-OFDM-2438
# spans ~281-2719 Hz) hit the filter skirt + edge group delay. The flat-to-Nyquist sim
# OVERSTATES the wide modes; this is the "realistic rig" profile (research basis:
# docs/BANDWIDTH.md). Default: `data` (the realistic-profile
# default; SIM_RIG_BPF=off restores the legacy flat-to-Nyquist baseline).
# SIM_RIG_BPF = off | default(300-2700) | data(150-2900) | narrow(300-2400); or set
# SIM_RIG_LO / SIM_RIG_HI (Hz) explicitly. SIM_RIG_ORDER = Butterworth order (default 6).
RIG_BPF_PRESETS = {"default": (300.0, 2700.0), "data": (150.0, 2900.0),
                   "narrow": (300.0, 2400.0)}
RIG_BPF = (os.environ.get("SIM_RIG_BPF", "data").strip().lower() or "off")
RIG_LO = os.environ.get("SIM_RIG_LO", "").strip()
RIG_HI = os.environ.get("SIM_RIG_HI", "").strip()
RIG_ORDER = int(os.environ.get("SIM_RIG_ORDER", "6").strip() or "6")
# skywave's FM port profiles (the FM port design; classes in
# fm_rig.py). SIM_FM_PORT = off (default) | micspk | data9600. When set, the FM
# port shaping REPLACES the SSB rig BPF stage in the rig_tx/rig_rx slots
# (micspk: pre/de-emphasis + 300-3000 Hz voice BPF + gated squelch; data9600:
# flat discriminator tap) — an EXPLICIT SIM_RIG_BPF or any Watterson fade knob
# alongside it is a config conflict (exit 2): the FM fade axis is SIM_FM_FADE
# (fm_channel.py, Phase 1 Tier A), never the HF knobs. Squelch (micspk only, default
# 'gated'; SIM_FM_SQL=off disables): carrier attack SIM_FM_SQL_OPEN_MS
# (TIA-603 carrier-detect class, default 30) + CTCSS decode SIM_FM_SQL_TONE_MS
# (default 120, applied only when SIM_FM_CTCSS_HZ is set) + optional closing
# tail burst SIM_FM_SQL_TAIL_MS at SIM_FM_SQL_TAIL_AMP. Carrier source = the
# transmitter's delayed rf_up under SIM_HALF_DUPLEX (PTT keys the carrier
# regardless of audio); full-duplex runs fall back to block-RMS energy detect
# at SIM_FM_SQL_THRESH. CTCSS: SIM_FM_CTCSS_HZ tone at SIM_FM_CTCSS_AMP
# (int16 units, default 3277 ~= 10% full scale) summed onto the TX path after
# the voice filter (the sub-300 Hz path-sharing case from the research doc).
FM_PORT = (os.environ.get("SIM_FM_PORT", "off").strip().lower() or "off")
FM_ORDER = int(os.environ.get("SIM_FM_ORDER", "6").strip() or "6")
FM_SQL = (os.environ.get("SIM_FM_SQL", "gated").strip().lower() or "gated")
FM_SQL_OPEN_MS = float(os.environ.get("SIM_FM_SQL_OPEN_MS", "30").strip() or "30")
FM_SQL_TONE_MS = float(os.environ.get("SIM_FM_SQL_TONE_MS", "120").strip() or "120")
FM_SQL_TAIL_MS = float(os.environ.get("SIM_FM_SQL_TAIL_MS", "0").strip() or "0")
FM_SQL_TAIL_AMP = float(os.environ.get("SIM_FM_SQL_TAIL_AMP", "2000").strip() or "2000")
FM_SQL_THRESH = float(os.environ.get("SIM_FM_SQL_THRESH", "800").strip() or "800")
FM_CTCSS_HZ = float(os.environ.get("SIM_FM_CTCSS_HZ", "0").strip() or "0")
FM_CTCSS_AMP = float(os.environ.get("SIM_FM_CTCSS_AMP", "3277").strip() or "3277")
# skywave's FM port: Tier A flat fade + shadowing + IONOS noise shaping
# (fm_channel.py; see the FM port design "Tier A"). All require SIM_FM_PORT.
#   SIM_FM_FADE   = off | fixed|pedestrian|mobile-urban|mobile-highway (regime
#                   presets, Doppler picked by SIM_FM_BAND per the
#                   preset table) | ionos:<depth_db>:<rate_hz> (deterministic
#                   IONOS periodic fade; the published VARA-FM cells are
#                   ionos:30:0.1|1|3) | rayleigh:<fD> | rice:<fD>[:<K_dB>] |
#                   static. Per-direction independent realizations seeded
#                   FADE_SEED+11/+22 (Watterson convention).
#   SIM_FM_BAND   = 2m (default) | 70cm — preset Doppler column.
#   SIM_FM_SHADOW = off | <sigma_db>:<tau_s> — Suzuki log-normal shadowing
#                   (median 0 dB, NOT power-normalized: shadow loss is real),
#                   AR(1) with tau_s e-folding; sigma cites P.1546-6 A5 sec.12.
#                   Composes onto any SIM_FM_FADE (incl. fixed/static).
#   SIM_FM_NOISE_BW = off | 3000 | 6000 — band-limit the noise stream to the
#                   IONOS instrument's 3/6 kHz shaped-WGN bandwidths (FIR per
#                   the manual's passband/stopband spec, re-derived at FS).
#                   The published VARA-FM methodology is 6000.
FM_FADE = (os.environ.get("SIM_FM_FADE", "off").strip().lower() or "off")
FM_BAND = (os.environ.get("SIM_FM_BAND", "2m").strip().lower() or "2m")
FM_SHADOW = (os.environ.get("SIM_FM_SHADOW", "off").strip().lower() or "off")
FM_NOISE_BW = (os.environ.get("SIM_FM_NOISE_BW", "off").strip().lower() or "off")
# Fixed one-way link delay (propagation + sequencer turnaround), ms. Applied to the
# faded TX signal BEFORE the half-duplex deliver gate, so deafness stays evaluated at the
# signal's ARRIVAL time (the receiver is deaf NOW while IT transmits, hearing what was sent
# LINK_DELAY_MS ago). Default: 3 ms (the realistic profile; SIM_LINK_DELAY_MS=0
# restores the legacy zero-delay baseline).
LINK_DELAY_MS = float(os.environ.get("SIM_LINK_DELAY_MS", "3").strip() or "0")
LINK_DELAY_SAMP = int(round(LINK_DELAY_MS * 1e-3 * FS))

BUF = ["--buffer-time=60000", "--period-time=15000"]
NSAMP = BLOCK * NCH           # interleaved int16 samples per block
NBYTES = NSAMP * 2
BLOCK_MS = 1000.0 * BLOCK / FS
HANG_BLOCKS = max(1, int(round(HANG_MS / BLOCK_MS)))
# Real-radio T/R (transmit<->receive) switch latency, the environment-relative axis.
# SIM_TR_KEY_MS: PTT-assert -> RF-actually-out settle (relay/PA). While settling, the
#   transmitter's signal does NOT reach the peer (the burst's leading edge is clipped) ->
#   this sets the FLOOR on how short the modem's TX lead-in silence can safely be.
# SIM_TR_UNKEY_MS: TX-end -> RX-ready recovery. The station is DEAF this long after it
#   stops keying (relay release + RX unmute), on top of the deaf-while-emitting rule.
# Defaults: 15/25 ms (the realistic profile, relay-keyed class; ~tens of ms relay,
# SDR/CAT faster, slow sequencers more). Set both to 0 for the legacy no-latency baseline.
TR_KEY_MS = float(os.environ.get("SIM_TR_KEY_MS", "15").strip() or "0")
TR_UNKEY_MS = float(os.environ.get("SIM_TR_UNKEY_MS", "25").strip() or "0")
TR_KEY_BLOCKS = int(round(TR_KEY_MS / BLOCK_MS))
TR_UNKEY_BLOCKS = int(round(TR_UNKEY_MS / BLOCK_MS))
# T/R-latency JITTER (the SUT sits 1-2
# blocks from a T/R cliff, and fixed constants phase-lock every keydown to
# the same grid offset). SIM_TR_JITTER_MS=J draws each settle latency PER KEY
# EDGE as uniform nominal±J ms (clamped >= 0, then block-quantized) instead
# of the fixed constant. SEEDED per direction (Link seed + 700 — a dedicated
# stream, so the noise/fade draw sequences are untouched and paired-seed
# A/Bs see identical jitter). Default 0 = OFF: nothing is constructed and
# the keying path stays bit-exact to the fixed constants.
TR_JITTER_MS = float(os.environ.get("SIM_TR_JITTER_MS", "0").strip() or "0")
# Realism knobs. ALL default OFF: nothing is constructed and the baseline
# stays bit-exact. Differential knobs (foff/ppm) apply +x on A->B, -x on B->A
# (two stations' opposing LO / sample-clock errors).
FOFF_HZ = float(os.environ.get("SIM_FOFF_HZ", "0").strip() or "0")
# Slow carrier-drift ramp: |f| ramps linearly from
# FOFF_HZ to SIM_FOFF_RAMP_HZ over SIM_FOFF_RAMP_S seconds, then holds. Models
# the measured ~1–2 Hz greyline drift (magnitude literature-cited; the ramp
# schedule is OURS, documented as such). Differential like FOFF_HZ (+ on A->B,
# − on B->A). Unset = static offset (bit-exact legacy path).
FOFF_RAMP_HZ = os.environ.get("SIM_FOFF_RAMP_HZ", "").strip()
FOFF_RAMP_S = float(os.environ.get("SIM_FOFF_RAMP_S", "600").strip() or "600")
# Sinusoidal LO wobble (the IONOS instrument's FM DEVIATION / FM RATE axes,
# firmware modes 9/10: a VLF sine on the down-mix LO; deck ladder deviation
# 1..200 Hz, rate 0.1..20 Hz; usable with all channel types — VHF/UHF Doppler
# flutter / oscillator-wobble modeling). Adds dev*sin(2*pi*rate*t) to the
# instantaneous offset; composes with SIM_FOFF_HZ and the ramp, differential
# like them (+dev A->B, -dev B->A — a half-period phase flip, kept for
# convention consistency). SIM_FOFF_DEV_HZ requires SIM_FOFF_RATE_HZ > 0.
FOFF_DEV_HZ = float(os.environ.get("SIM_FOFF_DEV_HZ", "0").strip() or "0")
FOFF_RATE_HZ = float(os.environ.get("SIM_FOFF_RATE_HZ", "0").strip() or "0")
CLOCK_PPM = float(os.environ.get("SIM_CLOCK_PPM", "0").strip() or "0")
CLOCK_SLACK_MS = float(os.environ.get("SIM_CLOCK_SLACK_MS", "20").strip() or "20")
ALC_DB = float(os.environ.get("SIM_ALC_OVERSHOOT_DB", "0").strip() or "0")
ALC_SETTLE_MS = float(os.environ.get("SIM_ALC_SETTLE_MS", "10").strip() or "10")
# Literature ALC presets:
# SIM_ALC_PRESET=modern -> 0.8 dB / 25 ms (IC-7610-class bench measurement);
#                =legacy -> 7 dB / 2 ms with a ~5 s re-arm-after-silence
# (IC-706MKII-class QEX measurement; the re-arm cadence matches HD ARQ
# turnaround). Preset overrides the raw knobs above when set.
ALC_PRESETS = {"modern": (0.8, 25.0, None), "legacy": (7.0, 2.0, 5.0)}
ALC_PRESET = (os.environ.get("SIM_ALC_PRESET", "off").strip().lower() or "off")
if ALC_PRESET != "off":
    if ALC_PRESET not in ALC_PRESETS:
        raise SystemExit(f"channel_sim: unknown SIM_ALC_PRESET='{ALC_PRESET}' "
                         f"(use {list(ALC_PRESETS)})")
    ALC_DB, ALC_SETTLE_MS, _alc_rearm_s = ALC_PRESETS[ALC_PRESET]
else:
    _alc_rearm_s = None
# SIM_ALC_LOOP: the ALC as a levelling loop on the RF envelope (rig_effects.AlcLoop),
# SIM_TX_CHAIN=rig only. off | ideal | modern | legacy. It holds every
# transmission's envelope peak at SIM_ALC_LOOP_LEVEL_DB (dB re SIM_PA_VSAT; the
# default -1 is the calibration target), given SIM_ALC_LOOP_DRIVE_DB of audio drive
# on top of the calibrated gain to work with. It replaces the burst-onset stage
# above (each preset carries that stage's onset figures), so the two are refused
# together. SIM_ALC_LOOP_RELEASE_MS overrides the preset's release time.
ALC_LOOP = (os.environ.get("SIM_ALC_LOOP", "off").strip().lower() or "off")
ALC_LOOP_NAMES = ("ideal", "modern", "legacy")       # rig_effects.ALC_LOOP_PRESETS
if ALC_LOOP != "off" and ALC_LOOP not in ALC_LOOP_NAMES:
    raise SystemExit(f"channel_sim: unknown SIM_ALC_LOOP='{ALC_LOOP}' "
                     f"(use off, {', '.join(ALC_LOOP_NAMES)})")
# The loop's own knobs with no SIM_ALC_LOOP at all are a mistake and are refused.
# Under an explicit SIM_ALC_LOOP=off they are inert instead: that is how a
# calibration, a spec cell or ChannelConfig.to_env() switches the loop off over
# a profile or an environment that also carries them (the profile is applied
# with setdefault, so a knob merely removed would come back).
_ALC_LOOP_SAID_OFF = os.environ.get("SIM_ALC_LOOP", "").strip().lower() == "off"
_ALC_LOOP_SET = ([] if _ALC_LOOP_SAID_OFF else
                 [k for k in ("SIM_ALC_LOOP_DRIVE_DB", "SIM_ALC_LOOP_LEVEL_DB",
                              "SIM_ALC_LOOP_RELEASE_MS")
                  if os.environ.get(k, "").strip()])


def _alc_loop_num(v, default):
    """One of the loop's numbers, from its environment string. Under an explicit
    off it is inert, so a value that is not a number falls back to the default
    there instead of stopping the run; anywhere else it is the ValueError every
    other numeric knob gives."""
    v = v.strip()
    try:
        return float(v) if v else default
    except ValueError:
        if _ALC_LOOP_SAID_OFF:
            return default
        raise


ALC_LOOP_DRIVE_DB = _alc_loop_num(os.environ.get("SIM_ALC_LOOP_DRIVE_DB", ""), 3.0)
ALC_LOOP_LEVEL_DB = _alc_loop_num(os.environ.get("SIM_ALC_LOOP_LEVEL_DB", ""), -1.0)
ALC_LOOP_RELEASE_MS = _alc_loop_num(os.environ.get("SIM_ALC_LOOP_RELEASE_MS", ""), None)
# Literature AGC presets: SIM_RX_AGC=1 keeps the legacy
# 2/100 ms follower; =data -> 10/25 ms (MIL-STD-188-141C data service);
# =voice -> 30/1000 ms (141C non-data — the mode MIL-STD-188-110B App C
# recommends for QAM data, with documented burst-onset pumping).
AGC_PRESETS = {"data": (10.0, 25.0), "voice": (30.0, 1000.0)}
RX_AGC_MODE = (os.environ.get("SIM_RX_AGC", "0").strip().lower() or "0")
RX_AGC = RX_AGC_MODE not in ("0", "", "off")
RX_AGC_ATTACK_MS = float(os.environ.get("SIM_RX_AGC_ATTACK_MS", "2").strip() or "2")
RX_AGC_RELEASE_MS = float(os.environ.get("SIM_RX_AGC_RELEASE_MS", "100").strip() or "100")
if RX_AGC_MODE in AGC_PRESETS:
    RX_AGC_ATTACK_MS, RX_AGC_RELEASE_MS = AGC_PRESETS[RX_AGC_MODE]
elif RX_AGC and RX_AGC_MODE != "1":
    raise SystemExit(f"channel_sim: unknown SIM_RX_AGC='{RX_AGC_MODE}' "
                     f"(use 1|data|voice)")
RX_AGC_TARGET = float(os.environ.get("SIM_RX_AGC_TARGET", "8000").strip() or "8000")
RX_AGC_MAXGAIN_DB = float(os.environ.get("SIM_RX_AGC_MAXGAIN_DB", "30").strip() or "30")
NOISE_VD = float(os.environ.get("SIM_NOISE_VD", "0").strip() or "0")
NOISE_VD_K_DB = float(os.environ.get("SIM_NOISE_VD_K_DB", "26").strip() or "26")
# QRM: occupancy-keyed in-channel CW-Morse +
# sweeper, levels as INR (dB over the in-channel noise power sigma^2). The
# retired lambda/SNR knobs HARD-ERROR so a stale driver fails loud instead of
# silently re-running the mis-scaled model (env doctrine): the old whole-band
# lambda applied in-passband was ~250x contest density and blew the RX-pad
# rail budget.
_QRM_RETIRED = [k for k in ("SIM_QRM_CW_LAMBDA", "SIM_QRM_CW_SNR_DB",
                            "SIM_QRM_SWEEP_SNR_DB")
                if os.environ.get(k, "").strip()]
if _QRM_RETIRED:
    raise SystemExit(
        f"channel_sim: {'/'.join(_QRM_RETIRED)} retired by "
        "use SIM_QRM_OCC (in-channel occupancy) "
        "/ SIM_QRM_INR_DB / SIM_QRM_INR_SPREAD_DB / SIM_QRM_INR_MAX_DB / "
        "SIM_QRM_SWEEP_INR_DB")
QRM_OCC = float(os.environ.get("SIM_QRM_OCC", "0").strip() or "0")
QRM_INR_DB = float(os.environ.get("SIM_QRM_INR_DB", "10").strip() or "10")
QRM_INR_SPREAD_DB = float(os.environ.get("SIM_QRM_INR_SPREAD_DB", "6").strip() or "6")
QRM_INR_MAX_DB = float(os.environ.get("SIM_QRM_INR_MAX_DB", "16").strip() or "16")
QRM_SWEEP = os.environ.get("SIM_QRM_SWEEP", "0").strip() == "1"
QRM_SWEEP_INR_DB = float(os.environ.get("SIM_QRM_SWEEP_INR_DB", "10").strip() or "10")
QRM_SWEEP_RATE = float(os.environ.get("SIM_QRM_SWEEP_RATE", "10").strip() or "10")
# Virtual sweep span (Hz): the OTHR chirps this wide; the passband sees only
# the crossing, so in-channel duty = 2400/span (10% at the 24 kHz default).
QRM_SWEEP_BAND_HZ = float(os.environ.get("SIM_QRM_SWEEP_BAND_HZ", "24000").strip() or "24000")
if not 0.0 <= QRM_OCC < 1.0:
    raise SystemExit(f"channel_sim: SIM_QRM_OCC={QRM_OCC:g} outside [0, 1)")
if QRM_SWEEP and QRM_SWEEP_BAND_HZ < 2400.0:
    raise SystemExit(
        f"channel_sim: SIM_QRM_SWEEP_BAND_HZ={QRM_SWEEP_BAND_HZ:g} narrower "
        "than the 2400 Hz passband — the virtual sweep span must cover the "
        "channel (24000 default; 2400 = the retired continuous-jammer shape)")
# QRM REPLAY mode (pre-reg §7, built 2026-09-21 after the pilot's D3 REPLACE):
# SIM_QRM_REPLAY = comma-separated KiwiSDR IQ captures or globs (the pilot's
# 2-min ±6 kHz fixed-gain wavs with .json sidecars), each optionally suffixed
# `@<dial Hz>` — that entry's own USB dial (a glob's suffix applies to every
# match; 2026-10-03, so one stratum can mix gateway/parking slices at different
# offsets). The recording REPLACES the
# white noise: each file is scaled so its own measured noise floor equals the
# density SIGMA defines, so the SNR axis is unchanged and every interferer in it
# rides at its true INR (rig_effects.QrmReplay). SIM_QRM_REPLAY_DIAL_HZ = USB dial
# offset for entries WITHOUT a suffix (default 0 = the capture centre, i.e. the gateway
# cluster the pilot centred on); SIM_QRM_REPLAY_BW_HZ = slice width (3000).
# Mutually exclusive with SIM_QRM_OCC/SWEEP (generative) and SIM_NOISE_VD (the
# recording carries its own impulsiveness) — a conflict fails loud.
QRM_REPLAY = os.environ.get("SIM_QRM_REPLAY", "").strip()
# SIM_QRM_REPLAY_BA (2026-10-03, B6) = a SEPARATE list (same grammar) for the
# B->A direction, i.e. what station A's receiver hears; unset = both directions
# draw from SIM_QRM_REPLAY (seeds 33/44 pick different files). SIM_QRM_REPLAY is
# then the A->B list: station B's receiver site. Lets a cell be a two-site link
# (an Ohio end and a North Carolina end), each end hearing its own band.
QRM_REPLAY_BA = os.environ.get("SIM_QRM_REPLAY_BA", "").strip()
QRM_REPLAY_DIAL_HZ = float(os.environ.get("SIM_QRM_REPLAY_DIAL_HZ", "0").strip() or "0")
QRM_REPLAY_BW_HZ = float(os.environ.get("SIM_QRM_REPLAY_BW_HZ", "3000").strip() or "3000")
if QRM_REPLAY and (QRM_OCC or QRM_SWEEP):
    raise SystemExit("channel_sim: SIM_QRM_REPLAY and SIM_QRM_OCC/SIM_QRM_SWEEP are mutually exclusive "
                     "(replay vs generative QRM — one environment per cell)")
if QRM_REPLAY_BA and not QRM_REPLAY:
    raise SystemExit("channel_sim: SIM_QRM_REPLAY_BA needs SIM_QRM_REPLAY (the A->B list); a replay "
                     "environment on one direction only is not a supported cell")


def qrm_replay_files(spec, default_dial=0.0):
    """Expand SIM_QRM_REPLAY (comma-separated paths/globs, each optionally `@<dial Hz>`) to a sorted,
    de-duplicated [(path, dial)] list. A suffix that does not parse as a number is part of the path. The
    same capture at two dials is two entries (two slices). An item that yields no existing .wav (a typo'd
    suffix such as `@-2100Hz`, a missing file, an empty glob) raises ValueError: a hand-edited cell must
    never play a silently shorter playlist (review 2026-10-03)."""
    import glob as _glob
    out = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        dial = float(default_dial)
        head, at, tail = item.rpartition("@")
        if at:
            try:
                dial = float(tail)
                item = head
            except ValueError:
                pass
        item = os.path.expanduser(item)
        hits = sorted(_glob.glob(item)) if any(ch in item for ch in "*?[") else [item]
        hits = [h for h in hits if h.endswith(".wav") and os.path.exists(h)]
        if not hits:
            raise ValueError(f"SIM_QRM_REPLAY item {item!r} matches no existing .wav")
        out.extend((h, dial) for h in hits)
    return sorted(dict.fromkeys(out))


def qrm_rail_room_amp(sigma, rx_pad, fading):
    """Linear amplitude headroom available to QRM under the pre-pad rail
    threshold, alongside worst-case signal and noise peaks. May be <= 0: no room.

        thr = 32768/rx_pad;  room = thr - sig_peak - 4.9*sigma
        sig_peak = 32767 (x10^(10/20) when the channel fades: the measured
        constructive Watterson fade-up the RX pad budget was sized for)
    """
    thr = 32768.0 / rx_pad
    sig_peak = 32767.0 * (10.0 ** 0.5 if fading else 1.0)
    return thr - sig_peak - 4.9 * sigma


def rail_fading():
    """True when a Watterson fade is configured by any of its three knobs (preset,
    schedule, or the custom SIM_FADE_DOPPLER_HZ + SIM_FADE_DELAY_MS pair): the rail
    gates must then budget the +10 dB constructive fade-up. The custom pair was
    missed until 2026-10-03 (the real-world campaign's 40 m short-path cell runs
    0.05 Hz / 0.5 ms), which left the QRM gates ~10 dB too loose there. The FM port's
    fades (SIM_FM_FADE/SHADOW) are NOT covered: no cell combines FM with QRM; a
    future one must extend this first."""
    return WATTERSON != "off" or bool(FADE_SCHEDULE) or bool(FADE_DOPPLER and FADE_DELAY)


def qrm_amp(sigma, inr_db):
    """Carrier peak amplitude at inr_db over the noise power sigma^2."""
    return sigma * (10.0 ** (inr_db / 20.0)) * math.sqrt(2.0)
# P.372 man-made environment scaling: when set, SIGMA is
# re-interpreted as the QUIET-RURAL @ 7 MHz anchor and scaled by the P.372
# Part-6 median man-made noise delta for the chosen environment and band:
# Fam(dB) = c − d·log10(f_MHz) (city 76.8/27.7, residential 72.5/27.7, rural
# 67.2/27.7, quiet 53.6/28.6). Categories are RELATIVE guides (the underlying
# dataset is dated — 2024 gap analysis); default off leaves SIGMA untouched.
P372_ENV = {"city": (76.8, 27.7), "residential": (72.5, 27.7),
            "rural": (67.2, 27.7), "quiet": (53.6, 28.6)}
NOISE_ENV = (os.environ.get("SIM_NOISE_ENV", "off").strip().lower() or "off")
BAND_MHZ = float(os.environ.get("SIM_BAND_MHZ", "7").strip() or "7")
if NOISE_ENV != "off":
    if NOISE_ENV not in P372_ENV:
        raise SystemExit(f"channel_sim: unknown SIM_NOISE_ENV='{NOISE_ENV}' "
                         f"(use {list(P372_ENV)})")
    _c, _d = P372_ENV[NOISE_ENV]
    _cq, _dq = P372_ENV["quiet"]
    _fam_delta = (_c - _d * math.log10(BAND_MHZ)) - (_cq - _dq * math.log10(7.0))
    SIGMA *= 10.0 ** (_fam_delta / 20.0)
# --- Per-direction / per-station ASYMMETRY overrides (2026-07-19) ---------------------
# Default = the symmetric globals, so an UNSET knob reproduces the current symmetric
# channel byte-for-byte. Noise is a per-DIRECTION (receiver) property; audio drive is a
# per-STATION (transmitter) property. A->B carries (drive=TXGAIN_A, noise=SIGMA_AB); B->A
# carries (drive=TXGAIN_B, noise=SIGMA_BA). Use case: asymmetric ARQ paths (weak ACK
# path), QRP<->QRO imbalance (an SNR effect here), one station over-driving (a drive/
# distortion effect). NOTE: RF power in watts is NOT a distinct axis in an audio-domain
# sim — it collapses to SNR (SIGMA); SIM_TXGAIN_* is the transmit AUDIO drive, the
# nonlinear-distortion axis. SIM_SIGMA_* override the post-noise-env SIGMA absolutely.
# --- Reference-rate noise semantics (2026-07-22) --------------------------------------
# SIGMA / SIM_SIGMA_AB/BA are specified at the reference cable rate (SIM_SIGMA_REF_FS,
# default 48000). White noise is per-sample, so a given sigma packs 6x (7.8 dB) more
# power into the modem passband at 8 kHz than at 48 kHz; scaling the injected std by
# sqrt(FS/REF) keeps the IN-BAND density -- and therefore the cell's SNR -- invariant,
# so every 48 kHz-calibrated cell/profile value is valid verbatim on any cable (e.g.
# the 8 kHz mercury -x sock rig). It also keeps the documented SNR3k conversion
# (test_noise_calibration.py) FS-independent: the density shift and the narrower
# Nyquist band cancel exactly. QRM (INR is sigma-relative) and impulsive noise
# (sigma-relative) inherit the scale consistently by construction. Set
# SIM_SIGMA_REF_FS=0 for raw per-sample std at the cable rate.
SIGMA_REF_FS = float(os.environ.get("SIM_SIGMA_REF_FS", "48000").strip() or "48000")
SIGMA_SCALE = math.sqrt(FS / SIGMA_REF_FS) if SIGMA_REF_FS > 0 else 1.0
SIGMA_SPEC = SIGMA                     # as specified (reference-rate units), for the banner
SIGMA *= SIGMA_SCALE                   # the global is the injected per-sample std (Link default)
_sab = os.environ.get("SIM_SIGMA_AB", "").strip()
_sba = os.environ.get("SIM_SIGMA_BA", "").strip()
SIGMA_AB = float(_sab) * SIGMA_SCALE if _sab else SIGMA
SIGMA_BA = float(_sba) * SIGMA_SCALE if _sba else SIGMA
GAIN_A = float(os.environ.get("SIM_TXGAIN_A", "").strip() or GAIN)
GAIN_B = float(os.environ.get("SIM_TXGAIN_B", "").strip() or GAIN)
ASYM = (SIGMA_AB != SIGMA_BA) or (GAIN_A != GAIN_B)
# A drive belongs to the chain it was calibrated for (see SIM_TX_CHAIN above:
# legacy takes a sample peak before the TX filter, rig the RF envelope peak after
# it, and one modem gets a different gain from each). sweep_runner refuses an
# undeclared drive on a non-legacy chain; so does the simulator, because not
# every launcher is the runner: a driver that reads results/<modem>_txgain.txt
# itself and exports it would otherwise run that legacy number through rig, the
# default chain since RIG_GEN 9, with nothing said.
#   * SKYW_TXGAIN_CHAIN=<chain> declares the drive(s) in this environment for
#     that chain. The runner sets it for the cells whose gain it chose itself.
#   * Only a station drive other than 1.0 needs it: unity is no calibration, and
#     it is what a bare simulator and a calibration run use.
#   * Legacy needs none, as before, and ignores one given for another chain.
#   * A rig chain named beside the FM port or SIM_COMPLIANCE is not asked: the
#     simulator refuses that run by name (build_channel_effects), and telling
#     it to declare a drive first would send the caller the wrong way.
# Exit code 3: a configuration refusal (as an adapter's is), which
# bench_pipes.launch_channel_sim turns into a stop for its caller.
GAIN_CHAIN = os.environ.get("SKYW_TXGAIN_CHAIN", "").strip().lower()
if (TX_CHAIN != "legacy" and GAIN_CHAIN != TX_CHAIN and (GAIN_A != 1.0 or GAIN_B != 1.0)
        and FM_PORT == "off" and not COMPLIANCE):
    _prof = os.environ.get("SIM_PROFILE", "").strip()
    _from_profile = {"TXGAIN": "[tx] drive", "SIM_TXGAIN_B": "[reverse] drive"}
    _drives, _in_profile = [], False
    for _k in ("TXGAIN", "SIM_TXGAIN_A", "SIM_TXGAIN_B"):
        if not os.environ.get(_k, "").strip() or float(os.environ[_k]) == 1.0:
            continue
        _d = f"{_k}={os.environ[_k].strip()}"
        if _k not in _DRIVES_SET_BY_CALLER and _prof and _k in _from_profile:
            _d += f" (the `{_from_profile[_k]}` of SIM_PROFILE={_prof})"
            _in_profile = True
        _drives.append(_d)
    print(f"channel_sim: {' and '.join(_drives)} "
          f"{'sets' if len(_drives) == 1 else 'set'} a transmit drive, and this run "
          f"uses the {TX_CHAIN} transmit chain{_RIG_BY_DEFAULT}. A drive is an "
          f"absolute gain, valid only for the chain it was calibrated for: a number "
          f"from results/<modem>_txgain.txt is a legacy calibration. If this drive "
          f"was chosen for {TX_CHAIN} (from results/<modem>_txgain.{TX_CHAIN}.txt, "
          f"or on purpose), set SKYW_TXGAIN_CHAIN={TX_CHAIN}; if it was calibrated "
          f"for the legacy chain, run with SIM_TX_CHAIN=legacy, or take the drive "
          f"out"
          + (" (an empty value for the variable switches a profile's drive off)"
             if _in_profile else "") + "."
          + (f" (SKYW_TXGAIN_CHAIN={GAIN_CHAIN} declares it for another chain.)"
             if GAIN_CHAIN else ""),
          file=sys.stderr, flush=True)
    raise SystemExit(3)
# One-way blackout ONSET (V2DP-1 G2 wrongness cell, 2026-08-15): with
# SIM_SIGMA_BA set, SIM_SIGMA_BA_ONSET_S=<seconds> delays it — the B->A
# link runs the symmetric base SIGMA until `onset` audio-clock seconds
# (block-quantized, switched at the next block boundary; the transition is
# logged to stderr as scoring ground truth, like the fade schedule's). A
# from-t=0 blackout kills the HANDSHAKE, so the cell it was built for never
# exercised its mechanism — the onset lets the session establish on a
# two-way channel first. Unset = byte-identical to before. Composition with
# SIM_NOISE_VD is REFUSED at fx build (the Vd mixture is calibrated per
# sigma; a mid-run swap would silently change the realization).
_sba_onset = os.environ.get("SIM_SIGMA_BA_ONSET_S", "").strip()
SIGMA_BA_ONSET_S = float(_sba_onset) if _sba_onset else None
if SIGMA_BA_ONSET_S is not None and not _sba:
    sys.exit("channel_sim: SIM_SIGMA_BA_ONSET_S requires SIM_SIGMA_BA "
             "(nothing to delay)")
# Virtual-rig stage 1 — framed unix-socket transport (see TRANSPORT in the header).
TRANSPORT = (os.environ.get("SIM_TRANSPORT", "alsa").strip().lower() or "alsa")
SOCK_DIR = os.environ.get("SIM_SOCK_DIR", "").strip() or f"/tmp/simsock-{os.getpid()}"
SOCK_SHIM = os.environ.get("SIM_SOCK_SHIM", "0").strip() == "1"
SOCK_ACCEPT_S = float(os.environ.get("SIM_SOCK_ACCEPT_S", "30").strip() or "30")
SOCK_BUF = int(os.environ.get("SIM_SOCK_BUF", "65536").strip() or "65536")
# AF_UNIX addresses are OS-capped: sockaddr_un.sun_path holds 108 bytes on Linux,
# 104 on macOS/BSD (the last is the NUL terminator). A socket path over the limit
# fails bind()/connect() with a cryptic "AF_UNIX path too long" -- easy to hit on
# macOS, where a deep SIM_SOCK_DIR (or a long system tempdir) overflows fast.
_SUN_PATH_MAX = 108 if sys.platform.startswith("linux") else 104
# armstrong-relay's port, so an armstrong station's `--relay HOST` needs no port.
LISTEN_DEFAULT_PORT = 8340


def parse_listen(spec):
    """SIM_LISTEN -> (host, port). A bare PORT binds loopback only, like
    armstrong-relay's default --bind: serving another machine is a deliberate
    choice (there is no authentication). A bare HOST takes the default port;
    HOST:PORT and [IPv6]:PORT are explicit."""
    s = spec.strip()
    if s.isdigit():
        host, port = "127.0.0.1", int(s)
    elif s.startswith("["):
        end = s.find("]")
        rest = s[end + 1:] if end > 0 else None
        if rest is None or (rest and (rest[0] != ":" or not rest[1:].isdigit())):
            raise ValueError(f"SIM_LISTEN={spec!r}: expected [ADDR]:PORT")
        host, port = s[1:end], int(rest[1:]) if rest else LISTEN_DEFAULT_PORT
    elif s.count(":") == 1:
        host, p = s.split(":")
        if not p.isdigit():
            raise ValueError(f"SIM_LISTEN={spec!r}: port {p!r} is not a number")
        host, port = host or "127.0.0.1", int(p)
    else:
        host, port = s, LISTEN_DEFAULT_PORT     # a bare host, or a bare IPv6 literal
    if not 0 < port < 65536:
        raise ValueError(f"SIM_LISTEN={spec!r}: port {port} out of range")
    return host, port


try:
    LISTEN_ADDR = parse_listen(LISTEN) if LISTEN else None
except ValueError as e:
    sys.exit(f"channel_sim: {e}")
# A paired station that answers nothing for this long ends its pair, so a
# station that vanished without closing (a laptop asleep, a dropped network)
# cannot hold the simulator forever. 0 waits forever. armstrong-relay's value.
LISTEN_STALL_S = float(os.environ.get("SIM_LISTEN_STALL_S", "60").strip() or "60")
LISTEN_ONCE = os.environ.get("SIM_LISTEN_ONCE", "0").strip() == "1"
# Virtual-rig stage 2 — block-lockstep virtual clock.
# SIM_CLOCK=virt_time (requires SIM_TRANSPORT=sock, a station's `--audio sock` backend):
# the sim is the clock master — per block it sends both stations their RX frame
# (header virtual_now_ms = the block's END time), BARRIERS on both TX replies
# (neither station computes ahead of the other), applies the per-direction
# transform chain unchanged, and loops immediately: no wall pacing anywhere, the
# run goes as fast as the slower station computes. PTT comes from the in-band
# header field (block-exact); SIM_MAX_VIRTUAL_S bounds the run in VIRTUAL seconds
# (a TO=900 cell means 900 virtual seconds), exiting with a VIRTUAL-TIMEOUT
# marker; 0 = unbounded (the driver's wall timeout is the hang backstop).
SIM_CLOCK = (os.environ.get("SIM_CLOCK", "real_time").strip().lower() or "real_time")
MAX_VIRTUAL_S = float(os.environ.get("SIM_MAX_VIRTUAL_S", "0").strip() or "0")
# SIM_VIRT_MAX_RATIO: cap the virtual clock at N x wall time (0 = unlimited,
# the default). For a modem whose protocol timers are virtual but whose
# internal thread handoffs are wall-scheduled (mercury: cond-waits between the
# ARQ loop, TX worker, and demod), an unbounded pace amplifies every wall
# scheduling delay into virtual seconds — at 100x, a 5 ms handoff is half a
# second of signal time, larger than the modem's own channel guards. Capping
# keeps wall latencies negligible in virtual terms while still running far
# faster than real time. Sans-io stations (armstrong) don't need it.
VIRT_MAX_RATIO = float(os.environ.get("SIM_VIRT_MAX_RATIO", "0").strip() or "0")
# Virtual now (seconds) for stats in lockstep mode; module-level so write_stats
# can report it (drivers score virtual goodput off this).
VIRT_NOW_S = 0.0

# device map (matches the per-harness relay convention):
#   A TX -> B RX : cap plughw:2,0  play plughw:5,1
#   B TX -> A RX : cap plughw:4,1  play plughw:3,0
CAP_A, PLAY_B = "plughw:2,0", "plughw:5,1"   # direction A->B
CAP_B, PLAY_A = "plughw:4,1", "plughw:3,0"   # direction B->A

ACT_THRESH = 200.0   # ~0.6% FS; excludes silence/gaps between bursts (matches noise_pipe_gain)


# arecord/aplay inherit this process's group (no setsid) so the harness can tear the whole
# rig down with one killpg on the channel_sim handle (which bench_pipes makes a session leader).
def arecord(dev):
    return sp.Popen(["arecord", "-D", dev, "-f", "S16_LE", "-r", str(FS), "-c", str(NCH),
                     *BUF], stdout=sp.PIPE, stderr=sp.DEVNULL, bufsize=0)


def aplay(dev):
    return sp.Popen(["aplay", "-D", dev, "-f", "S16_LE", "-r", str(FS), "-c", str(NCH),
                     *BUF], stdin=sp.PIPE, stderr=sp.DEVNULL, bufsize=0)


def read_exact(f, mv):
    """Fill mv from f (raw pipe may short-read). Returns bytes read; < len(mv) means EOF."""
    n, L = 0, len(mv)
    while n < L:
        k = f.readinto(mv[n:])
        if not k:
            return n
        n += k
    return n


def write_all(fd, buf):
    mv = memoryview(buf)
    while mv:
        try:
            k = os.write(fd, mv)
        except (BrokenPipeError, OSError):
            return False
        mv = mv[k:]
    return True


class PttState:
    """External per-station PTT (SIM_PTT mode): set by the stdin listener from the harness's
    relay of each modem's host PTT ON/OFF, read by `_update_key` as the `active` source in
    place of the VOX RMS threshold. Bool attr read/write is atomic under the GIL.

    inband_a/inband_b: latched once a station reports real in-band PTT on a sock
    frame. From then on the stdin relay is IGNORED for that station: the relay
    rides the wall-paced host protocol, so under a fast virtual clock its lines
    arrive many virtual seconds stale and would fight the block-exact in-band
    edges (observed: stale re-keys breaking the half-duplex data phase)."""

    def __init__(self):
        self.a = False
        self.b = False
        self.inband_a = False
        self.inband_b = False


def ptt_listener(ptt):
    """Read 'a 1'/'a 0'/'b 1'/'b 0' lines from stdin (written by the harness) and update the
    shared PttState. Exits on EOF (harness closed the pipe). Run as a daemon thread.
    Lines for a station that reports in-band PTT are dropped (see PttState)."""
    for line in sys.stdin:
        p = line.split()
        if len(p) >= 2 and p[0] in ("a", "b"):
            if getattr(ptt, "inband_" + p[0], False):
                continue
            setattr(ptt, p[0], p[1] == "1")


class Keys:
    """Shared half-duplex keying state. Each direction's thread writes its OWN source
    station's flag and reads the PEER's; bool attr read/write is atomic under the GIL,
    so no lock is needed (single writer per attribute)."""

    def __init__(self):
        self.a = False           # raw 'active' (emitting RF this block) — peer deafness
        self.b = False
        # T/R model: RF actually up (past key settle) and station switched back to RX (past
        # unkey recovery). Default mirrors the no-latency case (rf_up==keyed, rx_ready==idle).
        self.a_rf_up = False
        self.b_rf_up = False
        self.a_rx_ready = True
        self.b_rx_ready = True
        # Both-keyed overlap accounting (WDP-REALPATH 2026-09-02: a bench session
        # ending in a sender retry-budget timeout with the receiver having heard
        # only a handful of bursts could not be attributed to fade vs. mutual
        # keying — the sim kept no keying timeline and no collision count).
        # Read/written from `Link._check_collision`, called from BOTH directions'
        # `_update_key` off this one shared `Keys` instance (see `Link.keys`), so
        # `.a`/`.b` here are always the freshest published raw-active flags.
        self.collision = False          # currently inside an overlap window
        self.collision_start_t = 0.0    # audio-clock seconds the overlap started
        self.collision_last_block = -1  # dedup: last nblocks counted into collision_blocks
        self.collisions = 0             # count of distinct overlap episodes
        self.collision_blocks = 0       # count of blocks with both stations keyed


try:
    from scipy.signal import butter as _butter, sosfilt as _sosfilt
except ImportError:  # scipy is only needed when fading or the rig BPF is enabled
    _butter = _sosfilt = None
# The public sosfilt wrapper spends ~2/3 of its per-call time on argument
# validation/axis handling — at one 1024-sample block per call, 4 calls per
# block-pair, that overhead dominated the whole transform chain (profiled
# 2026-07-27). The compiled kernel takes (sos, x(n_signals, n), zi(n_signals,
# n_sections, 2)) in-place and is bit-identical to the wrapper (verified);
# private scipy API, so fall back to the wrapper if it moves.
try:
    from scipy.signal._sosfilt import _sosfilt as _sosfilt_kernel
except ImportError:
    _sosfilt_kernel = None


def _resolve_rig_band():
    """(lo_hz, hi_hz) for the rig passband, or None when disabled (the default)."""
    if RIG_LO and RIG_HI:
        return (float(RIG_LO), float(RIG_HI))
    return RIG_BPF_PRESETS.get(RIG_BPF)  # None for 'off' (an unknown name is refused
                                         # in build_channel_effects)


class RigBPF:
    """Stateful SSB audio bandpass (Butterworth, second-order-sections). Applied once on
    TX (the transmitting rig's filter, before the channel) and once on RX (the receiving
    rig's filter, after noise). Carries filter state across blocks so there is no
    per-block edge artifact; operates on the mono path (broadcast to NCH by the caller)."""

    def __init__(self, lo_hz, hi_hz, order, fs):
        if _butter is None:
            raise RuntimeError("SIM_RIG_BPF / SIM_RIG_LO needs scipy (pip install scipy)")
        self.band = (float(lo_hz), float(hi_hz))
        self.sos = np.ascontiguousarray(
            _butter(order, [lo_hz, hi_hz], btype="band", fs=fs, output="sos"))
        self.zi = np.zeros((self.sos.shape[0], 2))
        self._zi3 = self.zi.reshape(1, -1, 2)   # kernel-shaped view of the SAME state
        self._x = None                          # persistent (1, n) kernel work buffer

    def process(self, mono):
        if _sosfilt_kernel is None:             # scipy moved the kernel: slow path
            y, self.zi = _sosfilt(self.sos, mono, zi=self.zi)
            self._zi3 = self.zi.reshape(1, -1, 2)
            return y
        n = mono.shape[0]
        x = self._x
        if x is None or x.shape[1] != n:
            self._x = x = np.empty((1, n))
        x[0] = mono                             # also the contiguous copy the kernel needs
        _sosfilt_kernel(self.sos, x, self._zi3)
        return x[0].copy()                      # callers may hold results across calls


class Link:
    """One direction of the channel: source TX capture -> transform -> sink RX playback.
    Runs on its own thread so an idle capture can't stall the other direction."""

    def __init__(self, name, src_proc, sink_fd, seed, stats_path, stop,
                 src_name, sink_name, keys, ptt=None, fade=None, link_delay_samp=0,
                 rig_tx=None, rig_rx=None, fx=None, squelch=None, gain=None, sigma=None,
                 sigma_onset_blocks=None, sigma_pre=None):
        self.name = name
        # Per-direction/per-station asymmetry (default = the symmetric globals, so an
        # unset knob is byte-identical to the earlier single-global behavior).
        self.gain = GAIN if gain is None else gain    # this station's TX audio drive
        self.sigma = SIGMA if sigma is None else sigma  # this direction's noise floor (RX)
        # Delayed sigma (SIM_SIGMA_BA_ONSET_S): before block `sigma_onset_blocks`
        # the link runs `sigma_pre` (the symmetric base); from that block on, the
        # constructed sigma. None = static — all three fields inert, behavior
        # byte-identical to before.
        self.sigma_onset_blocks = sigma_onset_blocks
        self.sigma_pre = sigma_pre
        self.sigma_post = self.sigma
        self._atten_db_cur = None                 # SIM_ATTEN_SCHEDULE segment in force
        if sigma_onset_blocks is not None:
            self.sigma = sigma_pre
        self.fade = fade                          # WattersonChannel or None (per-direction)
        self.rig_tx = rig_tx                      # RigBPF / fm_rig.FmPortTx or None
        self.rig_rx = rig_rx                      # RigBPF / fm_rig.FmPortRx or None
        self.squelch = squelch                    # fm_rig.SquelchGate or None (micspk RX)
        self.noise_lpf = None                     # fm_channel.NoiseShaper or None
                                                  # (assigned post-construction; FM Tier A)
        # Effects bundle (SimpleNamespace with alc/foff/skew/agc/imp/qrm,
        # each None when its knob is off) — see rig_effects.py.
        self.fx = fx
        # Interleaved bulk link delay (LINK_DELAY_SAMP per channel -> *NCH interleaved).
        self.dl = np.zeros(link_delay_samp * NCH, dtype=np.float64)
        # persistent FIFO scratch so the delay path is
        # allocation-free (was a per-block np.concatenate).
        self._dlscratch = np.empty(self.dl.size + NSAMP, dtype=np.float64)
        # persistent QRM block buffer (was a per-block np.zeros).
        self._qrmbuf = np.empty(BLOCK, dtype=np.float64)
        # HD deliver-gate alignment: the TX side of the gate is evaluated at
        # TRANSMIT time (a block leaving the delay line left the transmitter
        # link_delay_samp ago), so rf_up is FIFO-delayed by the same whole
        # blocks. The sub-block residual (< 1 block, gate leads the signal) is
        # masked by the hangtime tail, exactly as the pre-fix <= HANG_MS case
        # was. An empty FIFO (delay < 1 block) degenerates to "rf_up at now" —
        # the prior rule, bit-identical at the default delay 0.
        self._rfq = [False] * (link_delay_samp // BLOCK)
        self.src = src_proc.stdout
        self.sink_fd = sink_fd
        self.rng = np.random.default_rng(seed)
        # T/R jitter stream (SIM_TR_JITTER_MS; None when off => fixed constants)
        self.trj = np.random.default_rng(seed + 700) if TR_JITTER_MS > 0 else None
        self.stats_path = stats_path
        self.stop = stop
        self.src_name = src_name      # 'a' or 'b' — this direction's transmitter
        self.sink_name = sink_name    # the receiver served by this direction
        self.keys = keys
        self.ptt = ptt                # PttState (SIM_PTT mode); None => VOX keying
        self.keyed = False            # transmission in progress (raw active OR within hangtime)
        self.active = False           # emitting RF THIS block (raw, no hangtime) -> deafness
        self.hang = 0
        self._prev_active = False     # for T/R rising/falling-edge detection
        self.rf_settle = 0            # blocks until RF up after key-on (SIM_TR_KEY_MS)
        self.rx_recover = 0           # blocks until RX ready after key-off (SIM_TR_UNKEY_MS)
        self.rf_up = False            # RF actually transmitting (keyed AND past key settle)
        self.keyed_blocks = 0         # count of keyed blocks -> key duty (VOX validation)
        self.key_bursts = 0           # count of keyed rising edges -> TX bursts / T-R switches
        self._prev_keyed = False
        self._prev_keyed_ptt = False  # edge tracker for the [ptt] audio-clock log (independent
                                       # of _prev_keyed above, which only advances when SIM_KEYLOG
                                       # is set)
        self.keylog = open(KEYLOG + "." + src_name, "w", buffering=1) if KEYLOG else None
        self.txdump = open(TXDUMP + "." + src_name, "wb") if TXDUMP else None
        # SIM_TX_CHAIN=rig: this direction's envelope PA (None = the legacy chain).
        # Built here rather than passed in, so every way of making a Link (run_rig,
        # SockLink, the in-process Channel, tests) gets the chain the knob names.
        # It is sized from the filter actually in this Link's TX slot. When a fade
        # or a frequency offset follows, it also hands them its complex output
        # (`_carry`; see deliver_block), unless it folds.
        self._carry = (TX_CHAIN == "rig" and PA_SIDEBAND != "fold"
                       and (fade is not None or getattr(fx, "foff", None) is not None)
                       and (fade is None or hasattr(fade, "process_analytic")))
        self._txz = None              # the PA's complex block, tx_shape -> deliver_block
        self.pa = (make_envelope_pa(getattr(rig_tx, "band", None), self._carry)
                   if TX_CHAIN == "rig" else None)
        # The operator's extra audio drive into the ALC loop, on top of the
        # calibrated gain. 1.0 without a loop, so nothing moves.
        self._alc_drive = (10.0 ** (ALC_LOOP_DRIVE_DB / 20.0)
                           if self.pa is not None and self.pa.alc is not None else 1.0)
        self.txdump_clipped = 0       # rig: dump samples clipped to int16 (see _tx_shape_rig)
        self.pa_in_peak = 0.0         # rig: RF envelope peak at the PA INPUT (the drive)
        self.pa_in_robust_peak = 0.0  # ... excluding the cold-start blocks, like robust_peak
        # preallocated, reused every block (no per-block allocation in the hot loop)
        self.inbuf = bytearray(NBYTES)
        self.inmv = memoryview(self.inbuf)
        self.xin = np.frombuffer(self.inbuf, dtype="<i2")     # int16 view onto inbuf
        self.work = np.empty(NSAMP, dtype=np.float64)
        self.noise = np.empty(NSAMP, dtype=np.float64)
        self.outbuf = bytearray(NBYTES)
        self.xout = np.frombuffer(self.outbuf, dtype="<i2")   # int16 view onto outbuf
        # stats accumulators (transmitted = post-gain, pre-noise), mirror noise_pipe_gain.py
        self.peak = 0.0
        self.robust_peak = 0.0     # peak excluding the cold-start transient (fair PEP; see _accum)
        self._accum_blocks = 0
        self.sumsq = 0.0
        self.nsamp = 0
        self.act_sumsq = 0.0
        self.act_n = 0
        self.nclip = 0
        self.nrail = 0     # post-channel rail hits (fade peaks over int16 full scale)
        self._rail_warned = False   # active clipping warning fires once per direction
        self.last_stats = 0.0
        # health
        self.nblocks = 0
        self.worst = 0.0
        self.times = []

    def read_block(self):
        """Fill self.inbuf with one source block; False on EOF/error (wind down)."""
        return read_exact(self.src, self.inmv) == NBYTES

    def write_block(self):
        """Deliver self.outbuf to the sink; False on EOF/error (wind down)."""
        return write_all(self.sink_fd, self.outbuf)

    def run(self):
        last = 0.0
        while not self.stop.is_set():
            if not self.read_block():
                break                       # capture ended
            if self.nblocks == 0:
                # AUDIO-CLOCK ANCHOR. This block is t=0 for every per-block clock in
                # this direction -- above all the fade schedule's, whose transition
                # timestamps are audio seconds. Nothing else in the log related that
                # clock to anything an ADAPTER measures, so the transition ground truth
                # and the modem's own events had no common axis and "switch latency"
                # could not actually be computed from a cell's artifacts.
                # Emitted from the first block rather than beside the startup banner:
                # the banner precedes ALSA capture startup by an unbounded amount, and
                # that gap would land directly in every latency number.
                # Not needed on the SIM_CLOCK=virt_time path (run_lockstep, which does
                # not come through here): there the adapter's bench_time IS this sim's
                # virt_now_ms, so audio time and adapter time already share an origin.
                # Single write for the same reason as the fade-schedule logger below:
                # both directions emit this from their own thread, on their first block.
                sys.stderr.write(f"channel_sim: [audio-clock {self.name}] t=0.000s "
                                 f"wall={time.time():.3f}\n")
                sys.stderr.flush()
            t0 = time.monotonic()
            self.process()
            if not self.write_block():
                break                       # playback ended
            dt = (time.monotonic() - t0) * 1000.0
            if dt > self.worst:
                self.worst = dt
            self.nblocks += 1
            if VERBOSE and len(self.times) < 400000:
                self.times.append(dt)
            if STATS:
                now = time.monotonic()
                if now - last > 2.0:
                    self.write_stats()
                    last = now
        self.stop.set()                     # tell the peer direction to wind down too
        self.write_stats()
        if self.txdump is not None:
            self.txdump.flush()
            self.txdump.close()

    def process(self):
        """Transform self.xin (filled) into self.outbuf.
        PHASE 0 (full-duplex): gain->clip(PEP)->+noise, always delivered.
        PHASE 1 (half-duplex): the receiver hears the transmitted signal ONLY when this
        direction's station is keyed (hangtime-bridged) AND the receiver is not ACTIVELY
        transmitting this block (deaf only while it actually emits, incl. the both-active
        collision); otherwise it hears the noise floor only."""
        self.deliver_block(self.tx_shape())

    def tx_shape(self):
        """First half of `process`: shape the transmitted signal (gain -> ALC ->
        PA/clip), accumulate TX stats, and publish this station's keying/T-R
        state. Returns the shaped float work buffer. Split from `deliver_block`
        so the lockstep sim (SIM_CLOCK=virt_time) can run BOTH directions'
        keying updates before either deliver gate reads the peer's flags — a
        consistent same-block snapshot instead of the wall rig's benign
        thread-race interleaving. Single-transport callers see the exact
        statement order the old monolithic process() had.

        This is the LEGACY order (SIM_TX_CHAIN=legacy, and every FM-port and
        compliance run): the TX rig filter runs later, in deliver_block. The rig
        chain, the default for a sideband run, takes `_tx_shape_rig`."""
        if self.pa is not None:
            return self._tx_shape_rig()
        w = self.work
        np.multiply(self.xin, self.gain, out=w)       # int16 * per-station drive -> float TX signal
        if self.fx is not None and self.fx.alc is not None:
            self.fx.alc.process(w)                    # burst-onset ALC overshoot drives the PA harder
        if PA_P > 0:                                  # Rapp soft PA: compress the envelope, not a hard clip
            ax = np.abs(w) / PA_VSAT
            # nclip under Rapp = samples driven past Vsat (the >=1.5 dB compression region);
            # under the hard clip below it counts actual ceiling hits. Feeds stats clip_frac.
            self.nclip += int(np.count_nonzero(ax > 1.0))
            np.divide(w, np.power(1.0 + np.power(ax, 2.0 * PA_P), 1.0 / (2.0 * PA_P)), out=w)
        else:
            self.nclip += int(np.count_nonzero((w > 32767.0) | (w < -32768.0)))
        np.clip(w, -32768.0, 32767.0, out=w)          # PEP ceiling (no-op under Rapp; hard clip when PA off)
        self._accum(w)                                # TX-level stats (the drive calibration), as before
        if self.txdump is not None:
            self.txdump.write(w.astype("<i2").tobytes())  # exact pre-noise TX stream the stats see
        if HALF_DUPLEX:
            self._update_key(w)                       # publish this station's keying + T/R state
        return w

    def _tx_shape_rig(self):
        """`tx_shape` in the order of a real SSB transmitter (SIM_TX_CHAIN=rig):

            gain -> TX rig filter -> ALC -> envelope PA -> TX stats -> txdump -> keying

        One RF path: the filter and the PA run on the mono signal (cable channel 0,
        as deliver_block's stages do) and the result goes to every cable channel.
        `deliver_block` skips the TX rig filter for this chain, so it runs once.

        No int16 clip here. The PA bounds the RF ENVELOPE at VSAT; the audio of the
        wanted sideband is a different thing and may exceed it (the opposite
        sideband's splatter is part of the RF waveform but not of this audio), so
        clipping samples at the rail would put back the artifact this chain
        removes. The float signal goes on to the channel as a fade-up does, and the
        RX pad + rail guard at the far end are the only int16 boundary.

        The stats see the PA output: `peak`/`robust_peak` are the RF envelope peak
        the PA reports (the PEP), rms/act_rms are of the transmitted audio."""
        w = self.work
        np.multiply(self.xin, self.gain, out=w)       # int16 * per-station drive -> float TX signal
        if self.rig_tx is not None:                   # the exciter's sideband filter comes first
            m = self.rig_tx.process(w[0::NCH])
            for c in range(NCH):
                w[c::NCH] = m
        if self.fx is not None and self.fx.alc is not None:
            self.fx.alc.process(w)                    # burst-onset overshoot, into the PA
        if self._alc_drive != 1.0:
            w *= self._alc_drive                      # drive into the ALC loop (in the PA stage)
        # the drive percentiles skip the cold-start blocks, as robust_peak does
        self.pa.hist_on = self._accum_blocks >= STATS_SKIP_BLOCKS
        m = self.pa.process(w[0::NCH])                # AM/AM on the RF envelope
        for c in range(NCH):
            w[c::NCH] = m
        self._txz = self.pa.z_out                     # complex twin of m, for the fade/offset
        self.nclip = self.pa.nover * NCH              # envelope samples over VSAT, per cable sample
        # The drive: the envelope peak going INTO the PA. The output peak below is
        # capped at VSAT, so it cannot tell a calibration how far over the modem is.
        if self.pa.blk_in_peak > self.pa_in_peak:
            self.pa_in_peak = self.pa.blk_in_peak
        if (self._accum_blocks >= STATS_SKIP_BLOCKS
                and self.pa.blk_in_peak > self.pa_in_robust_peak):
            self.pa_in_robust_peak = self.pa.blk_in_peak
        self._accum(w, self.pa.blk_env_peak)
        if self.txdump is not None:
            # int16 file: clip the COPY (a bare cast would wrap) and count it, so a
            # dump that is not the float signal says so in the stats.
            self.txdump_clipped += int(np.count_nonzero((w > 32767.0) | (w < -32768.0)))
            self.txdump.write(np.clip(w, -32768.0, 32767.0).astype("<i2").tobytes())
        if HALF_DUPLEX:
            self._update_key(w)                       # VOX follows the PA output (delayed with it)
        return w

    def _atten_now(self):
        """The scheduled path-loss factor for THIS block (SIM_ATTEN_SCHEDULE), on the
        same per-direction audio clock as the sigma onset and the fade schedule
        (`nblocks`; the block that crosses a boundary takes the new value). Logs each
        transition once, one write (two directions log from two threads)."""
        t_s = self.nblocks * BLOCK / FS           # this block's start (run() bumps after)
        db, elapsed = ATTEN_SCHEDULE[-1][0], 0.0
        for seg_db, secs in ATTEN_SCHEDULE:
            if secs <= 0.0 or t_s < elapsed + secs:
                db = seg_db
                break
            elapsed += secs
        if db != self._atten_db_cur:
            was = self._atten_db_cur
            self._atten_db_cur = db
            if was is not None:
                sys.stderr.write(f"channel_sim: [atten-schedule {self.name}] "
                                 f"t={t_s:.2f}s {was:g} -> {db:g}\n")
                sys.stderr.flush()
        return 10.0 ** (-db / 20.0)

    def _apply_sigma_onset(self):
        """Delayed per-direction sigma (SIM_SIGMA_BA_ONSET_S): switch at the
        block boundary, on the same audio clock both run() and lockstep
        advance (`nblocks`). Logged once as scoring ground truth (like the
        fade schedule's transitions). No-op when the link is static."""
        if self.sigma_onset_blocks is None:
            return
        was = self.sigma
        self.sigma = (self.sigma_post
                      if self.nblocks >= self.sigma_onset_blocks
                      else self.sigma_pre)
        if self.sigma != was:
            sys.stderr.write(
                f"channel_sim: [{self.name}] sigma-onset at block "
                f"{self.nblocks} (t={self.nblocks * BLOCK / FS:.1f}s): "
                f"{was:g} -> {self.sigma:g}\n")
            sys.stderr.flush()

    def deliver_block(self, w):
        """Second half of `process`: the half-duplex deliver gate + the channel
        chain (fade/foff/skew/delay/noise/BPF/AGC) into self.outbuf."""
        self._apply_sigma_onset()
        deliver = True
        carrier_at_tx = None                      # FM squelch carrier (HD keying); None => energy detect
        if HALF_DUPLEX:
            # Deliver only when the transmitter's RF was up AT TRANSMIT TIME (past the key
            # settle, FIFO-delayed by the link delay's whole blocks — the block leaving the
            # delay line below left the transmitter LINK_DELAY_MS ago) AND the receiver is
            # RX-ready NOW, at arrival (not emitting, and past its unkey recovery). With
            # SIM_TR_*_MS == 0 and delay 0 this reduces to the prior rule
            # (deliver = keyed AND peer-not-active).
            rf_up_at_tx = self.rf_up
            if self._rfq:
                self._rfq.append(self.rf_up)
                rf_up_at_tx = self._rfq.pop(0)
            deliver = rf_up_at_tx and getattr(self.keys, self.sink_name + "_rx_ready")
            carrier_at_tx = rf_up_at_tx
        # Channel impairments on the TRANSMITTED signal (after keying, before noise). Keying
        # is read off the PRE-fade signal above; the Doppler clock advances every block (the
        # channel fades whether or not this block is delivered). Fade the deinterleaved mono
        # modem signal once and broadcast to all cable channels (one RF path), then bulk-delay.
        # Rig TX audio filter (the transmitting rig's SSB passband) shapes the signal BEFORE
        # the channel impairments, attenuating any carriers outside the rig's passband.
        # (SIM_TX_CHAIN=rig already ran it, ahead of the ALC and PA, in _tx_shape_rig.)
        if self.rig_tx is not None and self.pa is None:
            m = self.rig_tx.process(w[0::NCH])
            for c in range(NCH):
                w[c::NCH] = m
        if self._carry:
            # SIM_TX_CHAIN=rig: the fade and the frequency offset multiply the
            # analytic signal, and the PA has just made it. They take that complex
            # block and the real part is taken once, after both: no Hilbert
            # transformer per stage (2.65 ms each, and -2.7 dB at 150 Hz at 48 kHz).
            # The block is the one _tx_shape_rig left for THIS call; there is no
            # falling back to the real samples, which would move the signal by a
            # Hilbert delay mid-stream.
            zc, self._txz = self._txz, None
            if zc is None:
                raise RuntimeError("Link.deliver_block: SIM_TX_CHAIN=rig carries the "
                                   "PA's complex output to the fade/offset; call "
                                   "tx_shape() once before each deliver_block()")
            if self.fade is not None:
                zc = self.fade.process_analytic(zc)
            if self.fx is not None and self.fx.foff is not None:
                zc = self.fx.foff.process_analytic(zc)
            m = zc.real
            for c in range(NCH):                      # linear stages: no clip (see below)
                w[c::NCH] = m
        elif self.fade is not None:
            f0 = self.fade.process(w[0::NCH])
            # The channel is LINEAR — no clip here. A constructive Watterson fade-up legitimately exceeds
            # int16 full scale (measured +10 dB over mean); it is carried in
            # float and brought back under the rail by the RX pad before the
            # cast. An earlier rail clip here was the silent distortion that
            # collapsed the fading cells. Rail
            # excursions are counted ONCE, at the final guard below (the single
            # int16 boundary) — counting here too would double-count now that
            # this stage no longer clips.
            for c in range(NCH):
                w[c::NCH] = f0
        if not self._carry and self.fx is not None and self.fx.foff is not None:
            m = self.fx.foff.process(w[0::NCH])       # LO offset (one RF path -> all channels)
            for c in range(NCH):                      # linear stage: no clip
                w[c::NCH] = m
        if self.fx is not None and self.fx.skew is not None:
            m = self.fx.skew.process(np.ascontiguousarray(w[0::NCH]))
            for c in range(NCH):
                w[c::NCH] = m
        if ATTEN_SCHEDULE is not None:
            np.multiply(w, self._atten_now(), out=w)  # scheduled path loss, linear
        elif ATTEN_DB != 0.0:
            np.multiply(w, ATTEN, out=w)              # path loss, linear (no clip)
        if self.dl.size:
            s = self._dlscratch                       # [dl | w], allocation-free
            m = self.dl.size
            s[:m] = self.dl
            s[m:] = w
            w = s[:NSAMP]                             # signal delayed by the link delay
            self.dl[:] = s[NSAMP:]
            # The HD deliver gate above is aligned to this delay: its TX side uses
            # rf_up_at_tx (rf_up FIFO-delayed by the delay's whole blocks), its RX side
            # rx_ready at arrival = now. Sub-block residual masked by the hangtime
            # (pinned in tests/test_link_delay.py at 150 ms > HANG_MS).
        # Additive noise + QRM: linear, NO clip (the channel adds noise
        # to the signal, it does not saturate; the RX pad + guard below is the
        # only int16-boundary clip).
        qrm = self.fx.qrm if self.fx is not None else None
        # QRM replay REPLACES the white noise (the recording is the floor + QRM,
        # scaled to sigma's density): skip the AWGN fill, keep everything else.
        awgn = self.sigma > 0.0 and not getattr(qrm, "replaces_noise", False)
        # FM ionosnc: the fade carries a complementary per-block noise-gain
        # track (the IONOS instrument raises the noise as the signal fades;
        # fm_channel docstring). None on every other fade kind — the baseline
        # noise path stays byte-identical.
        ngain = getattr(self.fade, "noise_gain", None)
        if deliver:
            if awgn:
                self._fill_noise(self.noise)
                if ngain is not None:
                    for c in range(NCH):
                        self.noise[c::NCH] *= ngain
                w += self.noise
            if qrm is not None:
                self._add_qrm(w, qrm, ngain)
        else:
            # receiver hears the noise floor (and any QRM — an independent
            # transmitter) only; no peer signal reaches it
            if awgn:
                self._fill_noise(w)
                if ngain is not None:
                    for c in range(NCH):
                        w[c::NCH] *= ngain
            else:
                w[:] = 0.0
            if qrm is not None:
                self._add_qrm(w, qrm, ngain)
        # Rig RX audio filter (the receiving rig's SSB passband) band-limits the
        # delivered signal AND the in-band noise — linear, no clip.
        if self.rig_rx is not None:
            m = self.rig_rx.process(w[0::NCH])
            for c in range(NCH):
                w[c::NCH] = m
        # FM gated squelch (fm_rig.SquelchGate): time-gated mute on the RX audio
        # AFTER de-emphasis (the speaker mute), before the receiver AGC. Under
        # HD the carrier is the transmitter's delayed rf_up (a keyed FM carrier
        # is up regardless of audio content); otherwise the gate energy-detects.
        # A closed squelch mutes the idle noise floor too — that IS its job.
        if self.squelch is not None:
            m = self.squelch.process(w[0::NCH], carrier_at_tx)
            for c in range(NCH):
                w[c::NCH] = m
        if self.fx is not None and self.fx.agc is not None:
            # Receiver AGC gain (no internal clip here): the burst-head
            # over-amplification is carried in float; the pad then the guard
            # below model the audio-level pot + ADC rail where that
            # over-amplification actually clips. For an AGC cell rail_frac is
            # therefore EXPECTED nonzero — it IS the modeled burst-head damage,
            # not an instrument fault.
            w = self.fx.agc.process(np.ascontiguousarray(w))
        # RX pad: fixed audio-level headroom on
        # signal AND noise together, immediately before the int16 boundary.
        # SNR-invariant (both scaled identically, after all noise). This is the
        # real station's RX-audio-out setting that keeps fade-up peaks off the
        # ADC rail. RX_PAD == 1.0 (SIM_RX_PAD_DB=0) restores the legacy levels.
        if RX_PAD != 1.0:
            np.multiply(w, RX_PAD, out=w)
        # Final rail guard = the ONE int16-boundary clip. After the pad a
        # no-AGC cell must read rail_frac ≈ 0 (fade +10 dB − pad 12 dB ⇒ −2 dB
        # peak); a nonzero value there flags an instrument level problem
        # (mirrors codec2 `ch`'s >0.1% output-clipping warning). Also converts
        # any residual overflow (e.g. the never-clipped skew path) from a
        # cast-WRAP to a clip.
        self.nrail += int(np.count_nonzero((w > 32767.0) | (w < -32768.0)))
        np.clip(w, -32768.0, 32767.0, out=w)
        np.copyto(self.xout, w, casting="unsafe")     # float -> int16 into outbuf (no alloc)

    def _fill_noise(self, out):
        """Noise floor into `out`: Gaussian (baseline, bit-exact path) or the
        Vd-calibrated impulsive mixture when SIM_NOISE_VD is set."""
        imp = self.fx.imp if self.fx is not None else None
        if imp is not None:
            imp.fill(self.rng, out)
        else:
            self.rng.standard_normal(NSAMP, out=out)
            np.multiply(out, self.sigma, out=out)
        if self.noise_lpf is not None:
            # FM Tier A: IONOS-equivalent noise bandwidth shaping (stateful
            # per-channel FIR; SIGMA stays the in-band per-sample sigma).
            self.noise_lpf.process(out)

    def _add_qrm(self, w, qrm, ngain=None):
        """One RF interference path, broadcast to all cable channels. A replay
        stream IS the noise floor, so the FM noise-gain track applies to it."""
        q = self._qrmbuf                              # persistent buffer
        q.fill(0.0)
        qrm.fill(q)
        if ngain is not None and getattr(qrm, "replaces_noise", False):
            q *= ngain
        for c in range(NCH):
            w[c::NCH] += q

    def _tr_blocks(self, nominal_ms):
        """Per-edge jittered T/R settle latency, in blocks (SIM_TR_JITTER_MS):
        uniform nominal±J ms, clamped at 0, block-quantized exactly like the
        fixed-constant path. One draw per key edge from the dedicated seeded
        stream (`self.trj`)."""
        ms = nominal_ms + self.trj.uniform(-TR_JITTER_MS, TR_JITTER_MS)
        return max(0, int(round(ms / BLOCK_MS)))

    def _update_key(self, w):
        """VOX keying on the transmitted signal RMS. `active` = emitting RF this block (raw);
        `keyed` = active OR within the hangtime tail. We publish the RAW `active` for the peer's
        deafness check: a station is deaf ONLY while actually emitting, NOT during its hangtime
        tail — so the hangtime bridges THIS transmitter's intra-burst gaps without ever forcing a
        false collision on a peer that has already stopped (a real turnaround-stall failure mode: a
        false collision against a peer at ~80 ms hangtime, which tight windowed-ARQ modems hit
        and looser stop-and-wait modems do not)."""
        rms = (np.dot(w, w) / NSAMP) ** 0.5 if NSAMP else 0.0
        # SIM_PTT: `active` comes from the modem's real PTT (no leading-edge clip); else VOX RMS.
        self.active = getattr(self.ptt, self.src_name) if SIM_PTT else rms > KEY_THRESH
        if self.active:
            if not self.keyed:
                self.key_bursts += 1  # keyed rising edge: one burst (hangtime bridges gaps)
            self.keyed = True
            self.hang = HANG_BLOCKS
        elif self.hang > 0:
            self.hang -= 1                            # hold the key through intra-burst gaps
        else:
            self.keyed = False
        if self.keyed != self._prev_keyed_ptt:
            # Audio-clock-stamped PTT edge (WDP-REALPATH 2026-09-02): the sim kept no
            # keying timeline, so a bench session that timed out after the receiver
            # heard only a handful of the sender's bursts could not distinguish
            # "missed" (fade) from "masked" (both stations keyed at once, HD). Same
            # audio clock as the [audio-clock]/[sigma-onset] lines above (nblocks *
            # BLOCK / FS), same channel_sim: stderr stream the harness already
            # redirects into the cell's .sim.log.
            sys.stderr.write(
                f"channel_sim: [ptt] t={self.nblocks * BLOCK / FS:.3f} "
                f"{self.src_name} {'key' if self.keyed else 'unkey'}\n")
            sys.stderr.flush()
            self._prev_keyed_ptt = self.keyed
        if self.keyed:
            self.keyed_blocks += 1
        # T/R switch model. Rising edge -> start RF-up settle; falling edge -> start RX
        # recovery. rf_up gates whether OUR signal reaches the peer (leading-edge clip while
        # the relay/PA settles); rx_ready gates whether we can HEAR the peer (deaf while
        # emitting OR recovering). With TR_*_BLOCKS == 0 this reduces to the prior rule.
        if self.active and not self._prev_active:
            self.rf_settle = (TR_KEY_BLOCKS if self.trj is None
                              else self._tr_blocks(TR_KEY_MS))
        elif (not self.active) and self._prev_active:
            self.rx_recover = (TR_UNKEY_BLOCKS if self.trj is None
                               else self._tr_blocks(TR_UNKEY_MS))
        # Gates are evaluated BEFORE the countdown decrements so SIM_TR_*_MS of one block
        # really costs one block (decrement-first made TR_KEY_BLOCKS=1 a no-op: the edge
        # block set 1, decremented to 0, and rf_up came up the same block — off-by-one).
        self.rf_up = self.keyed and self.rf_settle == 0
        rx_ready = (not self.active) and self.rx_recover == 0
        if self.active:
            if self.rf_settle > 0:
                self.rf_settle -= 1
        elif self.rx_recover > 0:
            self.rx_recover -= 1
        self._prev_active = self.active
        if self.keylog is not None and self.keyed != self._prev_keyed:
            self.keylog.write(f"{time.time():.4f} {int(self.keyed)} {rms:.0f}\n")
            self._prev_keyed = self.keyed
        setattr(self.keys, self.src_name, self.active)   # peer reads RAW active for deafness
        setattr(self.keys, self.src_name + "_rf_up", self.rf_up)
        setattr(self.keys, self.src_name + "_rx_ready", rx_ready)
        self._check_collision()

    def _check_collision(self):
        """Both-keyed (mutual RF) overlap accounting, read off the shared `Keys.a`/
        `Keys.b` raw-active flags this station just published above -- the same
        flags `deliver_block`'s peer-deafness gate reads, so "both keyed" here means
        the same thing it means there. Works unmodified on both transports that call
        `_update_key` (via `tx_shape`):
          - the single-threaded `run_lockstep` (SIM_CLOCK=virt_time): it calls BOTH
            directions' `tx_shape()` before either `deliver_block()`, so this sees a
            consistent same-block snapshot, and `self.nblocks` is identical for `ab`
            and `ba` at call time (both bumped once per loop iteration) -- the
            `collision_last_block` dedup below is exact there.
          - the threaded real-time/ALSA path (`Link.run`, one thread per direction):
            the two threads' calls race on `self.keys.collision*`, same class of
            benign interleaving as the existing peer-deafness read/write race on
            `Keys` documented on the class -- an edge can land up to one block off,
            acceptable for a diagnostic counter, not a correctness gate.
        """
        both = self.keys.a and self.keys.b
        t = self.nblocks * BLOCK / FS
        if both and self.nblocks != self.keys.collision_last_block:
            self.keys.collision_last_block = self.nblocks
            self.keys.collision_blocks += 1
        if both and not self.keys.collision:
            self.keys.collision = True
            self.keys.collision_start_t = t
            self.keys.collisions += 1
            sys.stderr.write(f"channel_sim: [collision] t={t:.3f} start\n")
            sys.stderr.flush()
        elif (not both) and self.keys.collision:
            self.keys.collision = False
            dur = t - self.keys.collision_start_t
            sys.stderr.write(f"channel_sim: [collision] t={t:.3f} end dur={dur:.3f}\n")
            sys.stderr.flush()

    def _accum(self, w, rf_peak=None):
        """TX-level stats over one block. `rf_peak` (SIM_TX_CHAIN=rig) is the RF
        envelope peak the PA reports for the block; it replaces the sample peak,
        which is only a lower bound on the PEP."""
        a = np.abs(w)
        m = float(a.max()) if a.size else 0.0
        if rf_peak is not None:
            m = rf_peak
        if m > self.peak:
            self.peak = m
        # robust_peak EXCLUDES the first STATS_SKIP_BLOCKS blocks: the snd-aloop/ALSA loopback
        # cold-start emits a deterministic full-scale transient (~0.2 ms) BEFORE the modem's first
        # real burst (verified byte-identical across runs; the modem's own TX is silence at startup).
        # That transient becomes the session-global peak and makes peak-normalization anchor on a
        # glitch, understating a codec2 modem's mean power by ~5 dB. robust_peak is the fair PEP.
        if self._accum_blocks >= STATS_SKIP_BLOCKS and m > self.robust_peak:
            self.robust_peak = m
        self._accum_blocks += 1
        self.sumsq += float(np.dot(w, w))
        self.nsamp += w.size
        act = w[a > ACT_THRESH]
        if act.size:
            self.act_sumsq += float(np.dot(act, act))
            self.act_n += act.size

    def write_stats(self):
        # Active clipping detector (fires once per direction, independent of
        # whether NP_STATS is set — it is a safety alarm, not a stats feature).
        if self.nsamp and not self._rail_warned:
            frac = self.nrail / self.nsamp
            if frac > RAIL_WARN_FRAC:
                self._rail_warned = True
                print(f"channel_sim: WARNING output clipping on {self.name}: "
                      f"rail_frac={frac:.2e} (>{RAIL_WARN_FRAC:.1e}) — the RX "
                      f"pad is not clearing fade-ups; instrument level bug "
                      f"unless this is an AGC cell", file=sys.stderr, flush=True)
        if not self.stats_path or self.nsamp == 0:
            return
        rms = (self.sumsq / self.nsamp) ** 0.5
        act_rms = (self.act_sumsq / self.act_n) ** 0.5 if self.act_n else 0.0
        rpeak = self.robust_peak if self.robust_peak > 0 else self.peak
        # act_rms_at_pep: the modem's active mean power if peak-normalized to full scale off the
        # FAIR (transient-excluded) peak — the number the cross-modem calibration should compare.
        act_rms_at_pep = act_rms * (32768.0 / rpeak) if rpeak > 0 else act_rms
        tmp = self.stats_path + ".tmp"
        stats = {"peak": int(self.peak), "robust_peak": int(rpeak), "rms": rms,
                 "act_rms": act_rms, "act_rms_at_pep": act_rms_at_pep,
                 "duty": self.act_n / self.nsamp, "n": int(self.nsamp),
                 "clip_frac": self.nclip / self.nsamp,
                 # sigma echoes the CURRENT value — post-onset that is the
                 # blackout floor (what a validity check should read).
                 "rail_frac": self.nrail / self.nsamp, "gain": self.gain, "sigma": self.sigma,
                 "papr_db": (20.0 * np.log10(self.peak / act_rms) if act_rms > 0 else 0.0),
                 "papr_robust_db": (20.0 * np.log10(rpeak / act_rms) if act_rms > 0 else 0.0),
                 "half_duplex": HALF_DUPLEX, "keyed_now": self.keyed, "rig_gen": RIG_GEN,
                 "key_duty": (self.keyed_blocks / self.nblocks if self.nblocks else 0.0),
                 "key_bursts": int(self.key_bursts),
                 # Keying-mode provenance: which gate actually ran, and the two
                 # VOX parameters. A driver must read its arm back from HERE
                 # rather than from the env it believes it set — the failure
                 # mode is real (a ladder driver once declared HD+PTT while
                 # running FD/VOX). key_duty/key_bursts differ between arms only
                 # by inference, which is not provenance.
                 "sim_ptt": SIM_PTT, "hang_ms": HANG_MS, "key_thresh": KEY_THRESH,
                 # ...and the resolved clock, for the same reason: it is the
                 # third knob that used to mis-resolve in silence.
                 "clock": SIM_CLOCK,
                 # T/R switch geometry: the REQUESTED ms AND the APPLIED block
                 # count, because every one of these knobs is block-quantized
                 # (`round(ms / BLOCK_MS)`) and the two can differ a lot. One
                 # block is 21.3 ms at the 48 kHz/1024 default but 128 ms at
                 # SIM_FS=8000, where a sweep over 40/80/160 ms of hang collapses
                 # to a single block — three rungs in the CSV, one physics. A
                 # driver that reads back only the ms cannot see that; emit what
                 # was applied so the collapse is visible in the corpus.
                 "tr_key_ms": TR_KEY_MS, "tr_unkey_ms": TR_UNKEY_MS,
                 "tr_jitter_ms": TR_JITTER_MS,
                 "tr_key_blocks": TR_KEY_BLOCKS,
                 "tr_unkey_blocks": TR_UNKEY_BLOCKS,
                 "hang_blocks": HANG_BLOCKS, "block_ms": BLOCK_MS}
        if SIM_CLOCK == "virt_time":
            stats["virtual_s"] = VIRT_NOW_S    # drivers score virtual goodput off this
        if self.pa is not None:
            # Chain provenance (keys present only under SIM_TX_CHAIN=rig, so a
            # legacy run's stats JSON stays byte-identical; a reader treats a
            # missing tx_chain as "legacy"). peak_ref says what peak/robust_peak
            # /papr_* are measured on: the calibration is not portable between
            # the two chains.
            stats["tx_chain"] = TX_CHAIN
            stats["pa"] = self.pa.describe()
            stats["pa_delay_ms"] = self.pa.delay_ms
            stats["peak_ref"] = "rf_envelope"
            # The ceiling the PA limits the envelope at. The rig calibration
            # target is dB below THIS, and the runner reads it from here: an
            # adapter's extra_env can set SIM_PA_VSAT behind the runner's back.
            stats["pa_vsat"] = PA_VSAT
            # The PA INPUT envelope peak (the drive). --calibrate-pep scales THIS
            # to its target: robust_peak above is the PA output, capped at VSAT.
            stats["pa_in_peak"] = int(self.pa_in_peak)
            stats["pa_in_robust_peak"] = int(self.pa_in_robust_peak
                                             if self.pa_in_robust_peak > 0
                                             else self.pa_in_peak)
            # The same drive as a percentile of the active envelope (0.05 dB
            # bins): the level it stays under 99.9 % / 99.99 % of the time. The
            # peak above is ONE sample, so it depends on the data sent (0.7 dB
            # std across different Gaussian-noise signals, against 0.13 and 0.08
            # dB for these; less for a modem that limits its own peak; the same
            # input samples repeat all three exactly, but two sessions of a real
            # modem are not the same samples: EQUAL-PEP.md) and a
            # hard-keyed burst's sub-millisecond edge spike sets it. The rig
            # calibration prints the gain each would give and writes the peak's.
            stats["pa_in_p999"] = round(self.pa.in_percentile(0.999, ACT_THRESH), 1)
            stats["pa_in_p9999"] = round(self.pa.in_percentile(0.9999, ACT_THRESH), 1)
            if self.pa.alc is not None:
                # The ALC loop (keys present only when it runs). With it the
                # pa_in_* figures above are the envelope AFTER the loop: they sit
                # on the threshold and no longer scale with the gain, which is
                # why a calibration refuses statistics that carry `alc_loop`.
                # The cut is over keyed samples: 0 means the loop never acted.
                stats["alc_loop"] = alc_loop_desc(self.pa)
                stats["alc_level_db"] = ALC_LOOP_LEVEL_DB
                stats["alc_drive_db"] = ALC_LOOP_DRIVE_DB
                stats["alc_cut_db_mean"] = round(self.pa.alc.cut_db_mean, 3)
                stats["alc_cut_db_max"] = round(self.pa.alc.cut_db_max, 3)
            if self.txdump is not None:
                stats["txdump_clipped"] = int(self.txdump_clipped)
        if self.sigma_onset_blocks is not None:
            # Onset provenance (keys present only on the delayed link, so
            # every other link's stats JSON stays byte-identical).
            stats["sigma_onset_s"] = self.sigma_onset_blocks * BLOCK / FS
            stats["sigma_pre"] = self.sigma_pre
        with open(tmp, "w") as f:
            json.dump(stats, f)
        os.replace(tmp, self.stats_path)


class _NoSrc:
    """Placeholder src_proc for transports that don't read a subprocess pipe."""
    stdout = None


class SockLink(Link):
    """One channel direction over the framed unix-socket transport
    (SIM_TRANSPORT=sock). The transform, keying and stats are the parent's,
    untouched; only block I/O differs: station->sim TX frames are read from the
    source station's socket (PTT in-band when the station provides it), sim->
    station RX frames are written to the sink station's socket. Across the two
    directions each socket has exactly one reader and one writer thread, so no
    lock is needed — the same single-writer discipline as the pipe transport."""

    def __init__(self, name, src_sock, sink_sock, seed, stats_path, stop,
                 src_name, sink_name, keys, ptt=None, fade=None,
                 link_delay_samp=0, rig_tx=None, rig_rx=None, fx=None,
                 squelch=None, gain=None, sigma=None,
                 sigma_onset_blocks=None, sigma_pre=None):
        super().__init__(name, _NoSrc(), -1, seed, stats_path, stop,
                         src_name, sink_name, keys, ptt, fade, link_delay_samp,
                         rig_tx, rig_rx, fx, squelch, gain=gain, sigma=sigma,
                         sigma_onset_blocks=sigma_onset_blocks,
                         sigma_pre=sigma_pre)
        self.src_file = src_sock.makefile("rb")
        self.sink_sock = sink_sock
        self.tx_seq = 0

    def read_block(self):
        try:
            hdr = sock_frames.recv_into(self.src_file, sock_frames.HDR_STA, self.inmv)
        except (EOFError, ValueError, OSError) as e:
            print(f"channel_sim {self.name}: sock read: {e}", file=sys.stderr, flush=True)
            return False
        if hdr is None:
            return False                    # station closed cleanly
        _seq, ptt_v, n = hdr
        if n != BLOCK:
            print(f"channel_sim {self.name}: frame n={n} != BLOCK={BLOCK}",
                  file=sys.stderr, flush=True)
            return False
        # Block-exact in-band PTT (the virtual-rig replacement for the stdin
        # relay). ptt=255 = station can't see the modem's PTT (the stage-1
        # shim): leave PttState to the stdin listener, exactly as before.
        if ptt_v != sock_frames.PTT_UNKNOWN and self.ptt is not None:
            setattr(self.ptt, self.src_name, ptt_v == 1)
            setattr(self.ptt, "inband_" + self.src_name, True)
        return True

    def write_block(self):
        # Stage 1 keeps wall time in the clock field; stage 2 replaces this
        # with the lockstep virtual clock.
        now_ms = int(time.time() * 1000)
        try:
            self.sink_sock.sendall(
                sock_frames.pack_sim(self.tx_seq, now_ms, BLOCK, self.outbuf))
        except OSError:
            return False
        self.tx_seq += 1
        return True


def _sock_rig(procs):
    """SIM_TRANSPORT=sock: bind + accept both station sockets (spawning the
    sock<->ALSA shims first when SIM_SOCK_SHIM=1, so the existing harnesses run
    unchanged). Returns (conn_a, conn_b, closeables)."""
    os.makedirs(SOCK_DIR, exist_ok=True)
    lst = {}
    for st in ("a", "b"):
        path = os.path.join(SOCK_DIR, st + ".sock")
        if len(os.fsencode(path)) >= _SUN_PATH_MAX:
            raise RuntimeError(
                f"socket path too long: '{path}' is {len(os.fsencode(path))} "
                f"bytes but this platform caps AF_UNIX paths at "
                f"{_SUN_PATH_MAX - 1}; set SIM_SOCK_DIR to a shorter directory "
                f"(default /tmp/simsock-<pid>)")
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.listen(1)
        s.settimeout(SOCK_ACCEPT_S)
        lst[st] = s
    if SOCK_SHIM:
        import skywave
        here = os.path.dirname(os.path.abspath(__file__))
        shim = os.path.join(here, "sock_alsa_shim.py")
        cenv = skywave.child_env()          # src root on PYTHONPATH for a source checkout
        for st in ("a", "b"):
            # inherits our process group -> the harness's killpg teardown
            # reaches the shims and their arecord/aplay children, as before
            procs.append(sp.Popen(
                [sys.executable, "-u", shim, "--station", st,
                 "--sock", os.path.join(SOCK_DIR, st + ".sock")],
                env=cenv, stderr=sys.stderr))
    conns = {}
    for st in ("a", "b"):
        try:
            c, _ = lst[st].accept()
        except socket.timeout:
            raise RuntimeError(
                f"station '{st}' did not connect within {SOCK_ACCEPT_S:.0f}s "
                f"(sock dir {SOCK_DIR}, shim={'on' if SOCK_SHIM else 'off'})")
        # Modest kernel buffers: mirror the old sim->aplay pipe capacity so the
        # transport adds comparable (not unbounded) buffering/latency.
        c.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCK_BUF)
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCK_BUF)
        conns[st] = c
    return conns["a"], conns["b"], list(lst.values()) + [conns["a"], conns["b"]]


def _still_waiting(conn):
    """True while an unpaired station is still connected. A station sends
    nothing until the sim's first frame, so a readable socket means EOF."""
    try:
        conn.setblocking(False)
        try:
            return conn.recv(1, socket.MSG_PEEK) != b""
        except (BlockingIOError, InterruptedError):
            return True
        finally:
            conn.setblocking(True)
    except OSError:
        return False


def _await_pair(lst, quit_):
    """SIM_LISTEN: accept stations until two are connected at once; the first
    is station A, the second B (armstrong-relay's rule). A station that hangs
    up while waiting is dropped, not paired. Returns (conn_a, conn_b), or None
    once quit_ is set."""
    waiting = []
    while not quit_.is_set():
        try:
            c, addr = lst.accept()
        except (socket.timeout, InterruptedError):
            continue
        except OSError as e:
            # A handshake aborted under us, or out of descriptors: never
            # fatal for a long-running server, and never a tight loop.
            print(f"channel_sim: accept: {e}", file=sys.stderr, flush=True)
            time.sleep(0.5)
            continue
        for w, waddr in list(waiting):
            if not _still_waiting(w):
                print(f"channel_sim: station {waddr[0]}:{waddr[1]} left before pairing",
                      file=sys.stderr, flush=True)
                w.close()
                waiting.remove((w, waddr))
        waiting.append((c, addr))
        if len(waiting) == 2:
            (a, aaddr), (b, baddr) = waiting
            for conn in (a, b):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCK_BUF)
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCK_BUF)
                conn.settimeout(LISTEN_STALL_S if LISTEN_STALL_S > 0 else None)
            print(f"channel_sim: paired A={aaddr[0]}:{aaddr[1]} B={baddr[0]}:{baddr[1]}",
                  file=sys.stderr, flush=True)
            return a, b
        print(f"channel_sim: station {addr[0]}:{addr[1]} connected; waiting for a second",
              file=sys.stderr, flush=True)
    for w, _ in waiting:
        w.close()
    return None


def _turn_away(lst, done):
    """SIM_LISTEN: while a pair runs, close any other station at once, so it
    redials instead of sitting in the accept backlog believing it is paired."""
    seen = set()
    while not done.is_set():
        try:
            c, addr = lst.accept()
        except (socket.timeout, InterruptedError):
            continue
        except OSError:
            break                           # listener closed under us
        c.close()
        if addr[0] not in seen:
            seen.add(addr[0])
            print(f"channel_sim: turned away {addr[0]}: a pair is already running",
                  file=sys.stderr, flush=True)


def serve():
    """SIM_LISTEN: serve pairs of stations over TCP until SIGINT/SIGTERM. Each
    pair gets a fresh rig (channel state, seeds, virtual clock from zero);
    when either station leaves, the pair ends and the next two are paired."""
    if TRANSPORT != "sock" or SIM_CLOCK != "virt_time" or SOCK_SHIM:
        print("channel_sim: SIM_LISTEN needs SIM_TRANSPORT=sock and SIM_CLOCK=virt_time "
              "without SIM_SOCK_SHIM (they are its defaults; an explicit override "
              "conflicts)", file=sys.stderr, flush=True)
        return 2
    host, port = LISTEN_ADDR
    quit_ = threading.Event()
    current = [threading.Event()]

    def _stop(_sig, _frm):
        quit_.set()
        current[0].set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        family = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][0]
        lst = socket.create_server((host, port), family=family)
    except OSError as e:
        print(f"channel_sim: cannot listen on {host}:{port}: {e}",
              file=sys.stderr, flush=True)
        return 2
    lst.settimeout(0.5)
    os.makedirs(SOCK_DIR, exist_ok=True)    # the virt_now_ms status file
    print(f"channel_sim: listening on {host}:{port} for two stations "
          f"(armstrong: --relay <this host>:{port})", file=sys.stderr, flush=True)
    if host not in ("127.0.0.1", "::1", "localhost"):
        print("channel_sim: no authentication; anyone who can reach this port can "
              "take a station slot", file=sys.stderr, flush=True)
    rc = 0
    try:
        while not quit_.is_set():
            pair = _await_pair(lst, quit_)
            if pair is None:
                break
            stop = threading.Event()
            current[0] = stop
            if quit_.is_set():
                stop.set()
            done = threading.Event()
            guard = threading.Thread(target=_turn_away, args=(lst, done),
                                     name="turn-away", daemon=True)
            guard.start()
            try:
                rc = run_rig(stop, conns=pair)
            finally:
                done.set()
                guard.join(timeout=2.0)
                gc.enable()                 # run_rig disables it for the block loop
                gc.collect()
            print("channel_sim: pair ended", file=sys.stderr, flush=True)
            if rc != 0 or LISTEN_ONCE:
                break
    finally:
        lst.close()
    return rc


def run_lockstep(ab, ba, ptt, stop):
    """SIM_CLOCK=virt_time block-lockstep loop (single thread, no wall pacing).

    Per block: send both stations their RX frame, BARRIER on both TX replies,
    set PttState from the in-band header, run both directions' keying updates
    (tx_shape) and THEN both deliver gates — a consistent same-block keying
    snapshot. The two Links' transform chains, stats, and rng streams are the
    wall rig's, untouched. Returns 0 on a clean end (station EOF or virtual
    timeout)."""
    global VIRT_NOW_S
    silence = bytes(NBYTES)
    out_a, out_b = silence, silence      # next RX block for each station
    max_v_ms = int(MAX_VIRTUAL_S * 1000) if MAX_VIRTUAL_S > 0 else None
    wall_t0 = time.monotonic()
    # Signal-time status file: <SIM_SOCK_DIR>/virt_now_ms, refreshed every
    # ~500 ms of virtual time (atomic rename). Harnesses read it to time
    # transfers in SIGNAL seconds, so goodput is pace-invariant (real-time
    # equivalent) instead of silently scaling with the virtual pace.
    virt_status = os.path.join(SOCK_DIR, "virt_now_ms")
    last_status_ms = -10**9
    last_stats_ms = -10**9
    k = 0
    while not stop.is_set():
        vnow_ms = ((k + 1) * BLOCK * 1000) // FS     # block END time, exact
        # Pace cap (SIM_VIRT_MAX_RATIO): never let signal time run more than
        # RATIO x wall. Sleeping only ever slows the sim down — determinism
        # (no starvation, no missed real-time deadline) is unaffected.
        if VIRT_MAX_RATIO > 0:
            ahead_s = (vnow_ms / 1000.0) / VIRT_MAX_RATIO - (time.monotonic() - wall_t0)
            if ahead_s > 0:
                time.sleep(ahead_s)
        if vnow_ms - last_status_ms >= 500:
            try:
                with open(virt_status + ".tmp", "w") as f:
                    f.write(str(vnow_ms))
                os.replace(virt_status + ".tmp", virt_status)
                last_status_ms = vnow_ms
            except OSError:
                pass                     # status is best-effort, never fatal
        if max_v_ms is not None and vnow_ms > max_v_ms:
            print(f"channel_sim: VIRTUAL-TIMEOUT at {vnow_ms / 1000.0:.1f}s "
                  f"(SIM_MAX_VIRTUAL_S={MAX_VIRTUAL_S:g})", file=sys.stderr, flush=True)
            break
        try:
            ba.sink_sock.sendall(sock_frames.pack_sim(k, vnow_ms, BLOCK, out_a))
            ab.sink_sock.sendall(sock_frames.pack_sim(k, vnow_ms, BLOCK, out_b))
        except OSError as e:
            print(f"channel_sim: lockstep send: {e}", file=sys.stderr, flush=True)
            break
        # Barrier: both stations must answer block k before time advances.
        died = False
        for L in (ab, ba):
            try:
                hdr = sock_frames.recv_into(L.src_file, sock_frames.HDR_STA, L.inmv)
            except (EOFError, ValueError, OSError) as e:
                print(f"channel_sim: lockstep {L.name}: {e}", file=sys.stderr, flush=True)
                died = True
                break
            if hdr is None or hdr[2] != BLOCK:
                print(f"channel_sim: lockstep {L.name}: station ended "
                      f"(hdr={hdr})", file=sys.stderr, flush=True)
                died = True
                break
            if hdr[1] != sock_frames.PTT_UNKNOWN:
                setattr(ptt, L.src_name, hdr[1] == 1)
                setattr(ptt, "inband_" + L.src_name, True)
        if died:
            break
        # Keying for BOTH directions first, then both deliver gates.
        w_ab = ab.tx_shape()
        w_ba = ba.tx_shape()
        ab.deliver_block(w_ab)
        ba.deliver_block(w_ba)
        out_b = bytes(ab.outbuf)             # A->B output is B's next RX
        out_a = bytes(ba.outbuf)             # B->A output is A's next RX
        ab.nblocks += 1
        ba.nblocks += 1
        k += 1
        VIRT_NOW_S = vnow_ms / 1000.0
        # Same 500 virtual-ms cadence as the virt_now_ms status file: nothing
        # in-tree reads npstats mid-run faster than that (sweep_runner reads it
        # once post-run; adapters time off virt_now_ms), and the two
        # open+json+rename calls PER BLOCK were ~30% of the lockstep loop.
        if STATS and vnow_ms - last_stats_ms >= 500:
            last_stats_ms = vnow_ms
            ab.write_stats()
            ba.write_stats()
    VIRT_NOW_S = (k * BLOCK * 1000) // FS / 1000.0   # end of the last completed block
    ab.write_stats()
    ba.write_stats()
    return 0


def build_channel_effects():
    """Build the per-direction fade / rig / fx / squelch objects from the module
    config -- the exact construction main() used inline, extracted so the in-process
    Channel API shares ONE builder with the subprocess. Reads
    module globals only (no args). Returns a SimpleNamespace of the built objects plus
    the banner descs, OR the int 2 on a config error (already printed to stderr exactly
    as main() did inline), so main() propagates the exit code unchanged."""
    # Resolve the Watterson fade: SIM_FADE_SCHEDULE beats an explicit
    # doppler/delay override beats the named preset.
    fade_ab = fade_ba = None
    fdelay = fdop = None
    fade_desc = "fade=off"
    from skywave import watterson as _watt
    _fade_filter = _watt.FILTER_ALIASES.get(FADE_FILTER, FADE_FILTER)
    if _fade_filter not in _watt.FILTER_MODES:
        print(f"channel_sim: unknown SIM_FADE_FILTER='{FADE_FILTER}' "
              f"(use {'|'.join(_watt.FILTER_MODES)})", file=sys.stderr, flush=True)
        return 2
    if PA_SIDEBAND and TX_CHAIN != "rig":
        print("channel_sim: SIM_PA_SIDEBAND only applies to the envelope PA — "
              + _needs_rig("SIM_PA_SIDEBAND"), file=sys.stderr, flush=True)
        return 2
    if TX_CHAIN == "rig" and COMPLIANCE:
        print("channel_sim: SIM_TX_CHAIN=rig is the SSB transmitter chain (TX "
              "filter, ALC, PA); the SIM_COMPLIANCE reference channel has no "
              "radio filters (App E E.4.3) — unset one of them",
              file=sys.stderr, flush=True)
        return 2
    if (ALC_LOOP != "off" or _ALC_LOOP_SET) and TX_CHAIN != "rig":
        print("channel_sim: SIM_ALC_LOOP is the ALC loop of the rig transmit chain, "
              "inside its envelope PA stage — "
              + _needs_rig("SIM_ALC_LOOP" + (f" and {', '.join(_ALC_LOOP_SET)}"
                                             if _ALC_LOOP_SET else "")),
              file=sys.stderr, flush=True)
        return 2
    if ALC_LOOP == "off" and _ALC_LOOP_SET:
        print(f"channel_sim: {', '.join(_ALC_LOOP_SET)} only apply with SIM_ALC_LOOP "
              "set to ideal, modern or legacy — set it, or unset them",
              file=sys.stderr, flush=True)
        return 2
    if ALC_LOOP != "off" and ALC_DB:
        print("channel_sim: SIM_ALC_LOOP carries its own burst-onset overshoot (the "
              "preset's); SIM_ALC_PRESET / SIM_ALC_OVERSHOOT_DB is the separate "
              "onset-only stage — unset one of them", file=sys.stderr, flush=True)
        return 2
    if ALC_LOOP != "off" and not (
            -200.0 <= ALC_LOOP_LEVEL_DB <= 0.0 and 0.0 <= ALC_LOOP_DRIVE_DB <= 200.0
            and (ALC_LOOP_RELEASE_MS is None or 1.0 <= ALC_LOOP_RELEASE_MS <= 1e7)):
        # written so that nan and inf fail every comparison and are refused here
        print("channel_sim: SIM_ALC_LOOP needs SIM_ALC_LOOP_LEVEL_DB in -200..0 (the "
              "threshold is at or under the PA ceiling), SIM_ALC_LOOP_DRIVE_DB in 0..200 "
              "(an ALC only cuts) and SIM_ALC_LOOP_RELEASE_MS in 1..1e+07 (got "
              f"{ALC_LOOP_LEVEL_DB:g}, {ALC_LOOP_DRIVE_DB:g}, "
              f"{'preset' if ALC_LOOP_RELEASE_MS is None else format(ALC_LOOP_RELEASE_MS, 'g')})",
              file=sys.stderr, flush=True)
        return 2
    if TX_CHAIN == "rig" and not 0.0 < PA_VSAT <= 32767.0:
        # Full scale is the PEP reference everything downstream is budgeted
        # against (RX pad, QRM rail room); a PA ceiling above it would let the
        # transmitted envelope past that reference with nothing to announce it.
        print(f"channel_sim: SIM_TX_CHAIN=rig needs 0 < SIM_PA_VSAT <= 32767 "
              f"(got {PA_VSAT:g}): the PA ceiling is the RF envelope limit, and "
              "full scale is the PEP reference — for headroom, lower the drive"
              + _RIG_BY_DEFAULT, file=sys.stderr, flush=True)
        return 2
    if TX_CHAIN == "rig" and FM_PORT != "off":
        print("channel_sim: SIM_TX_CHAIN=rig is the SSB transmitter chain; "
              "SIM_FM_PORT puts the FM port's audio path in the TX filter slot — "
              "unset one of them (an FM-port run with no chain named keeps the "
              "legacy chain)", file=sys.stderr, flush=True)
        return 2
    if COMPLIANCE:
        # App E reference-channel mode: explicit contradictions are config
        # errors; the DEFAULT rig BPF is superseded (with a banner note below).
        _explicit_ff = os.environ.get("SIM_FADE_FILTER", "").strip().lower()
        if _explicit_ff and _watt.FILTER_ALIASES.get(_explicit_ff, _explicit_ff) != "milstd":
            print("channel_sim: SIM_COMPLIANCE requires the milstd fade filter "
                  f"— unset SIM_FADE_FILTER (got '{_explicit_ff}')",
                  file=sys.stderr, flush=True)
            return 2
        _explicit_bpf = os.environ.get("SIM_RIG_BPF", "").strip().lower()
        if (_explicit_bpf not in ("", "off")) or (RIG_LO and RIG_HI):
            print("channel_sim: SIM_COMPLIANCE disables radio filters in the "
                  "reference channel (App E E.4.3) — unset SIM_RIG_BPF/"
                  "SIM_RIG_LO/SIM_RIG_HI", file=sys.stderr, flush=True)
            return 2
        if ALC_DB or RX_AGC:
            print("channel_sim: SIM_COMPLIANCE forbids AGC/ALC in the "
                  "reference channel (App E / Furman item 7) — unset "
                  "SIM_ALC_OVERSHOOT_DB / SIM_RX_AGC", file=sys.stderr, flush=True)
            return 2
    if FADE_SCHEDULE:
        from skywave import watterson
        segs = []
        for tok in FADE_SCHEDULE.split(","):
            name, _, secs = tok.strip().partition(":")
            name = name.strip().lower()
            # "blackout" = total signal loss for the segment (zeros through the
            # standard crossfade) -- the GEN2 stall-wrongness cell's mechanism.
            # Deliberately NOT a Watterson preset: it has no delay/Doppler and
            # is schedule-only (a static SIM_WATTERSON=blackout stays rejected).
            if name not in watterson.PRESETS and name != "blackout":
                print(f"channel_sim: unknown fade segment '{name}' in "
                      f"SIM_FADE_SCHEDULE (use "
                      f"{list(watterson.PRESETS) + ['blackout']})",
                      file=sys.stderr, flush=True)
                return 2
            segs.append((name, float(secs) if secs.strip() else 0.0))

        def _mk_transition_logger(direction):
            def _log(t_s, frm, to):
                # ONE write, not print()'s write(message)+write(newline) pair. The two
                # directions log from separate threads and hit the same boundary within
                # microseconds of each other, so print() interleaved mid-line in ~12% of
                # runs -- the peer's record landing INSIDE this one's `to` field
                # ("good -> poorchannel_sim: [fade-schedule ...") and corrupting the
                # ground truth this line exists to be. Measured 2026-07-29.
                sys.stderr.write(f"channel_sim: [fade-schedule {direction}] "
                                 f"t={t_s:.2f}s {frm} -> {to}\n")
                sys.stderr.flush()
            return _log
        fade_ab = watterson.ScheduledFade(FS, segs, FADE_DUR_S, FADE_SEED + 11,
                                          FADE_XFADE_S, _mk_transition_logger("A->B"),
                                          filter_mode=FADE_FILTER)
        fade_ba = watterson.ScheduledFade(FS, segs, FADE_DUR_S, FADE_SEED + 22,
                                          FADE_XFADE_S, _mk_transition_logger("B->A"),
                                          filter_mode=FADE_FILTER)
        fade_desc = ("fade=schedule[" + ",".join(f"{n}:{s:g}" for n, s in segs)
                     + f"]xf={FADE_XFADE_S:g}s")
    elif FADE_DOPPLER and FADE_DELAY:
        fdelay, fdop = float(FADE_DELAY), float(FADE_DOPPLER)
        fade_name = "custom"
    elif WATTERSON != "off":
        from skywave import watterson
        p = watterson.PRESETS.get(WATTERSON)
        if p is None:
            print(f"channel_sim: unknown SIM_WATTERSON='{WATTERSON}' (use {list(watterson.PRESETS)})",
                  file=sys.stderr, flush=True)
            return 2
        fdelay, fdop = p
        fade_name = WATTERSON
    if fdop is not None:
        from skywave import watterson
        fade_ab = watterson.WattersonChannel(FS, fdelay, fdop, FADE_DUR_S,
                                             FADE_SEED + 11, filter_mode=FADE_FILTER)
        fade_ba = watterson.WattersonChannel(FS, fdelay, fdop, FADE_DUR_S,
                                             FADE_SEED + 22, filter_mode=FADE_FILTER)
        fade_desc = f"fade={fade_name}({fdelay}ms/{fdop}Hz)"
        # F.1487 Annex 3 s6: an ensemble-converged ABSOLUTE result needs
        # ~3000 independent fade states (channel seconds x Doppler). If one
        # full realization can't reach that, say so up front with the rep
        # count that would (paired-seed A/B orderings are exempt — channel
        # variance cancels between arms). fade_units in the corpus carries
        # the per-row arithmetic.
        _units_per_real = FADE_DUR_S * fdop
        if _units_per_real < 3000.0:
            print(f"channel_sim: note — {fade_name}({fdop:g}Hz) yields "
                  f"{_units_per_real:.0f} fade units per {FADE_DUR_S:g}s "
                  f"realization; ensemble convergence for ABSOLUTE numbers "
                  f"needs ~3000 (≈{int(np.ceil(3000.0 / _units_per_real))} "
                  "independent-seed reps at full dwell, or virt_time dwell; "
                  "paired-seed A/B orderings are unaffected)",
                  file=sys.stderr, flush=True)
    if fade_ab is not None:
        # Provenance: the Doppler-filter convention is part of the cell —
        # printed unconditionally (canonical name) since the gen-8 flip so
        # mixed-generation corpora stay self-describing.
        fade_desc += f" fade_filter={_fade_filter}"

    # Resolve the rig SSB passband. Each direction gets its OWN stateful TX + RX filter
    # (4 total; the state must not be shared across legs). Same band both ends (symmetric
    # link); a real link cascades the transmitter's TX filter and the receiver's RX filter.
    rig_band = _resolve_rig_band()
    rig_desc = "rig_bpf=off"
    # Fail loud on a passband that does not resolve: an unknown preset name, or one
    # edge of a custom band without the other, used to mean "no filter" / "the
    # preset" in silence (provenance doctrine: never a quiet default).
    if bool(RIG_LO) != bool(RIG_HI):
        print("channel_sim: SIM_RIG_LO and SIM_RIG_HI set a custom rig passband "
              "together — set both, or neither", file=sys.stderr, flush=True)
        return 2
    if rig_band is None and RIG_BPF not in ("off", "0", "none", "false"):
        print(f"channel_sim: unknown SIM_RIG_BPF='{RIG_BPF}' "
              f"(use off|{'|'.join(RIG_BPF_PRESETS)}, or SIM_RIG_LO + SIM_RIG_HI)",
              file=sys.stderr, flush=True)
        return 2
    if COMPLIANCE:
        # Reference channel: the DEFAULT rig BPF is superseded here (explicit
        # settings were rejected above).
        rig_band = None
        rig_desc = "rig_bpf=off compliance=appE"
    rig_ab_tx = rig_ab_rx = rig_ba_tx = rig_ba_rx = None
    sql_ab = sql_ba = None
    noise_lpf_ab = noise_lpf_ba = None
    if FM_PORT == "off" and (FM_FADE != "off" or FM_SHADOW != "off"
                             or FM_NOISE_BW != "off"):
        print("channel_sim: SIM_FM_FADE/SIM_FM_SHADOW/SIM_FM_NOISE_BW need "
              "SIM_FM_PORT set (the FM port owns these axes)",
              file=sys.stderr, flush=True)
        return 2
    if FM_PORT != "off":
        # The FM port profile OWNS the rig_tx/rig_rx
        # slots. Explicit HF knobs alongside it are a config conflict, not a
        # silent override (provenance doctrine); the DEFAULT SIM_RIG_BPF
        # ('data', env unset) is superseded with a banner note instead.
        if FM_PORT not in ("micspk", "data9600"):
            print(f"channel_sim: unknown SIM_FM_PORT='{FM_PORT}' "
                  "(use off|micspk|data9600)", file=sys.stderr, flush=True)
            return 2
        if os.environ.get("SIM_RIG_BPF", "").strip().lower() not in ("", "off"):
            print("channel_sim: SIM_FM_PORT replaces the SSB rig BPF stage — "
                  "unset SIM_RIG_BPF (or set it to 'off')",
                  file=sys.stderr, flush=True)
            return 2
        if WATTERSON != "off" or FADE_SCHEDULE or (FADE_DOPPLER and FADE_DELAY):
            print("channel_sim: the Watterson fade knobs (SIM_WATTERSON/"
                  "SIM_FADE_SCHEDULE/SIM_FADE_DOPPLER) are the HF channel — "
                  "the FM fade axis is SIM_FM_FADE (+SIM_FM_SHADOW)",
                  file=sys.stderr, flush=True)
            return 2
        from skywave import fm_rig
        rig_ab_tx = fm_rig.FmPortTx(FS, FM_PORT, FM_ORDER, FM_CTCSS_HZ, FM_CTCSS_AMP)
        rig_ba_tx = fm_rig.FmPortTx(FS, FM_PORT, FM_ORDER, FM_CTCSS_HZ, FM_CTCSS_AMP)
        rig_ab_rx = fm_rig.FmPortRx(FS, FM_PORT, FM_ORDER)
        rig_ba_rx = fm_rig.FmPortRx(FS, FM_PORT, FM_ORDER)
        if FM_PORT == "micspk" and FM_SQL == "gated":
            _tone_ms = FM_SQL_TONE_MS if FM_CTCSS_HZ > 0 else 0.0
            sql_ab = fm_rig.SquelchGate(FS, BLOCK, FM_SQL_OPEN_MS, _tone_ms,
                                        FM_SQL_TAIL_MS, FM_SQL_TAIL_AMP,
                                        FM_SQL_THRESH, SEED + 55)
            sql_ba = fm_rig.SquelchGate(FS, BLOCK, FM_SQL_OPEN_MS, _tone_ms,
                                        FM_SQL_TAIL_MS, FM_SQL_TAIL_AMP,
                                        FM_SQL_THRESH, SEED + 66)
            _sq = (f" sql=gated(open{FM_SQL_OPEN_MS:g}ms"
                   + (f"+tone{_tone_ms:g}ms" if _tone_ms else "")
                   + (f",tail{FM_SQL_TAIL_MS:g}ms@{FM_SQL_TAIL_AMP:g}"
                      if FM_SQL_TAIL_MS else "") + ")")
        else:
            _sq = " sql=off"
        _ct = (f" ctcss={FM_CTCSS_HZ:g}Hz@{FM_CTCSS_AMP:g}"
               if FM_CTCSS_HZ > 0 else "")
        if FM_PORT == "micspk":
            rig_desc = (f"fm_port=micspk(emph,300-3000Hz,ord{FM_ORDER})"
                        f"{_sq}{_ct}")
        else:
            rig_desc = "fm_port=data9600(flat) sql=none"
        # Tier A: FM flat fade + shadowing occupy the fade slot
        # (mutually exclusive with the Watterson knobs, checked above).
        if FM_FADE != "off" or FM_SHADOW != "off":
            from skywave import fm_channel
            try:
                fspec = fm_channel.resolve_fade_spec(FM_FADE, FM_BAND)
                shspec = fm_channel.resolve_shadow_spec(FM_SHADOW)
            except ValueError as e:
                print(f"channel_sim: {e}", file=sys.stderr, flush=True)
                return 2
            kind, fd, kdb, depth, rate, shape, sn0 = ("static", 0.0, 0.0, 0.0,
                                                      0.0, "sin", 0.0)
            fdesc = "static"
            if fspec is not None:
                kind, fd, kdb, depth, rate, shape, sn0, fdesc = fspec
            ssig, stau = shspec if shspec is not None else (0.0, 0.0)
            fade_ab = fm_channel.FmFade(FS, kind, FADE_DUR_S, FADE_SEED + 11,
                                        fd, kdb, depth, rate, ssig, stau,
                                        ionos_shape=shape, ionos_sn0_db=sn0)
            fade_ba = fm_channel.FmFade(FS, kind, FADE_DUR_S, FADE_SEED + 22,
                                        fd, kdb, depth, rate, ssig, stau,
                                        ionos_shape=shape, ionos_sn0_db=sn0)
            fade_desc = f"fm_fade={fdesc}"
            if shspec is not None:
                fade_desc += f" fm_shadow={ssig:g}dB/tau{stau:g}s"
        if FM_NOISE_BW != "off":
            from skywave import fm_channel
            try:
                _bw = float(FM_NOISE_BW)
                noise_lpf_ab = fm_channel.NoiseShaper(FS, _bw, NCH)
                noise_lpf_ba = fm_channel.NoiseShaper(FS, _bw, NCH)
            except ValueError as e:
                print(f"channel_sim: {e}", file=sys.stderr, flush=True)
                return 2
            rig_desc += f" fm_noise_bw={_bw:g}Hz(ionos-fir)"
    elif rig_band is not None:
        lo, hi = rig_band
        rig_ab_tx = RigBPF(lo, hi, RIG_ORDER, FS)
        rig_ab_rx = RigBPF(lo, hi, RIG_ORDER, FS)
        rig_ba_tx = RigBPF(lo, hi, RIG_ORDER, FS)
        rig_ba_rx = RigBPF(lo, hi, RIG_ORDER, FS)
        label = "custom" if (RIG_LO and RIG_HI) else RIG_BPF
        rig_desc = f"rig_bpf={label}({lo:.0f}-{hi:.0f}Hz,ord{RIG_ORDER})"

    if TX_CHAIN == "rig":
        # Chain provenance in the banner (the legacy chain's banner carries no tag,
        # as before RIG_GEN 9, so FM and compliance banners are unchanged).
        _pa = make_envelope_pa(rig_band)          # for its description; Links build their own
        _order = ">".join((["bpf"] if rig_band is not None else [])
                          + (["alc"] if ALC_DB else [])
                          + (["alc-loop"] if _pa.alc is not None else []) + ["pa"])
        rig_desc += f" tx_chain=rig({_order}) pa={_pa.describe()}"
        if _pa.alc is not None:
            rig_desc += f" alc-loop={alc_loop_desc(_pa)},drive=+{ALC_LOOP_DRIVE_DB:g}dB"
        # The PA's analytic signal is accurate from 150 Hz up. Below that it turns
        # back into a sample clipper (an over-driven 60 Hz tone shows a third
        # harmonic at -22 dB; DC under a tone reads as extra envelope). The TX
        # filter is what keeps such content away from it.
        # The same holds 150 Hz below half the cable rate, where the transformer
        # rolls off again (only reachable with a custom band at SIM_FS=8000).
        if rig_band is None or rig_band[0] < 150.0:
            print("channel_sim: WARNING SIM_TX_CHAIN=rig with "
                  + ("no TX rig filter" if rig_band is None
                     else f"a TX rig filter reaching down to {rig_band[0]:g} Hz")
                  + ": the envelope PA is accurate from 150 Hz up, and content "
                  "below that (or DC) is distorted as if clipped per sample"
                  + _RIG_BY_DEFAULT, file=sys.stderr, flush=True)
        elif FS / 2.0 - rig_band[1] < 150.0:
            print("channel_sim: WARNING SIM_TX_CHAIN=rig with a TX rig filter "
                  f"reaching up to {rig_band[1]:g} Hz at SIM_FS={FS}: the envelope "
                  f"PA is accurate up to {FS / 2.0 - 150.0:g} Hz, and content above "
                  "that is distorted as if clipped per sample" + _RIG_BY_DEFAULT,
                  file=sys.stderr, flush=True)

    # Per-direction effects bundles (independent state). Differential
    # knobs get opposite signs per direction; the impulsive-noise calibration is
    # shared (stateless after init); QRM gets its own rng per direction so the
    # noise-stream determinism is untouched.
    import types as _types
    fx_ab = _types.SimpleNamespace(alc=None, foff=None, skew=None, agc=None,
                                   imp=None, qrm=None)
    fx_ba = _types.SimpleNamespace(alc=None, foff=None, skew=None, agc=None,
                                   imp=None, qrm=None)
    fx_desc = []
    _foff_ramp = float(FOFF_RAMP_HZ) if FOFF_RAMP_HZ else None
    if FOFF_DEV_HZ < 0.0 or (FOFF_DEV_HZ > 0.0 and FOFF_RATE_HZ <= 0.0):
        print("channel_sim: SIM_FOFF_DEV_HZ needs SIM_FOFF_RATE_HZ > 0 "
              "(sinusoidal wobble: dev*sin(2*pi*rate*t))",
              file=sys.stderr, flush=True)
        return 2
    if any((FOFF_HZ, _foff_ramp, FOFF_DEV_HZ, CLOCK_PPM, ALC_DB, RX_AGC, NOISE_VD,
            QRM_OCC, QRM_SWEEP, QRM_REPLAY)):
        from skywave import rig_effects as fxm
        if ALC_DB:
            # Under rig the overshoot starts at the burst's first sample. The
            # legacy chain keeps the historical block-start timing (a burst that
            # begins part-way into a block gets only the tail of the decay), so
            # its output does not move.
            _alc_onset = TX_CHAIN == "rig"
            fx_ab.alc = fxm.AlcOvershoot(FS, ALC_DB, ALC_SETTLE_MS, nch=NCH,
                                         rearm_s=_alc_rearm_s, sample_onset=_alc_onset)
            fx_ba.alc = fxm.AlcOvershoot(FS, ALC_DB, ALC_SETTLE_MS, nch=NCH,
                                         rearm_s=_alc_rearm_s, sample_onset=_alc_onset)
            _tag = f"alc={ALC_PRESET}" if ALC_PRESET != "off" else "alc"
            fx_desc.append(f"{_tag}=+{ALC_DB:g}dB/{ALC_SETTLE_MS:g}ms"
                           + (f"/rearm{_alc_rearm_s:g}s" if _alc_rearm_s else ""))
        if FOFF_HZ or _foff_ramp is not None or FOFF_DEV_HZ:
            fx_ab.foff = fxm.FreqShift(FS, +FOFF_HZ, ramp_to_hz=_foff_ramp,
                                       ramp_s=FOFF_RAMP_S,
                                       wobble_dev_hz=+FOFF_DEV_HZ,
                                       wobble_rate_hz=FOFF_RATE_HZ)
            fx_ba.foff = fxm.FreqShift(FS, -FOFF_HZ, ramp_to_hz=_foff_ramp,
                                       ramp_s=FOFF_RAMP_S,
                                       wobble_dev_hz=-FOFF_DEV_HZ,
                                       wobble_rate_hz=FOFF_RATE_HZ)
            if _foff_ramp is not None:
                fx_desc.append(f"foff=+-{FOFF_HZ:g}->{_foff_ramp:g}Hz/{FOFF_RAMP_S:g}s")
            elif FOFF_HZ:
                fx_desc.append(f"foff=+-{FOFF_HZ:g}Hz")
            if FOFF_DEV_HZ:
                fx_desc.append(f"foff_wobble=+-{FOFF_DEV_HZ:g}Hz@{FOFF_RATE_HZ:g}Hz")
        if CLOCK_PPM:
            fx_ab.skew = fxm.ClockSkew(FS, +CLOCK_PPM, CLOCK_SLACK_MS)
            fx_ba.skew = fxm.ClockSkew(FS, -CLOCK_PPM, CLOCK_SLACK_MS)
            fx_desc.append(f"ppm=+-{CLOCK_PPM:g}")
        if RX_AGC:
            fx_ab.agc = fxm.RxAgc(FS, RX_AGC_ATTACK_MS, RX_AGC_RELEASE_MS,
                                  RX_AGC_TARGET, RX_AGC_MAXGAIN_DB)
            fx_ba.agc = fxm.RxAgc(FS, RX_AGC_ATTACK_MS, RX_AGC_RELEASE_MS,
                                  RX_AGC_TARGET, RX_AGC_MAXGAIN_DB)
            _atag = RX_AGC_MODE if RX_AGC_MODE in AGC_PRESETS else "rx_agc"
            fx_desc.append(f"{_atag}={RX_AGC_ATTACK_MS:g}/{RX_AGC_RELEASE_MS:g}ms")
        if NOISE_VD and SIGMA_BA_ONSET_S is not None:
            # Config conflict, not a silent override (provenance doctrine):
            # the Vd mixture is calibrated once per sigma; a mid-run swap
            # would silently change the calibrated realization.
            print("channel_sim: SIM_SIGMA_BA_ONSET_S + SIM_NOISE_VD is "
                  "unsupported (per-sigma Vd calibration cannot switch "
                  "mid-run)", file=sys.stderr, flush=True)
            return 2
        if NOISE_VD and (SIGMA_AB > 0.0 or SIGMA_BA > 0.0):
            # Per-direction impulsive noise: each direction's mixture is calibrated to its
            # OWN floor (Vd is a shape metric; total power tracks that sigma). Default
            # SIGMA_AB==SIGMA_BA => two identical mixtures (same fixed-RNG calibration),
            # behaviourally the same as the prior single shared object.
            fx_ab.imp = fxm.ImpulsiveNoise(SIGMA_AB, NOISE_VD, NOISE_VD_K_DB)
            fx_ba.imp = fxm.ImpulsiveNoise(SIGMA_BA, NOISE_VD, NOISE_VD_K_DB)
            fx_desc.append(f"noise_vd={NOISE_VD:g}dB(p={fx_ab.imp.p:.2g})")
        if QRM_OCC or QRM_SWEEP:
            # Rail-budget gate: the
            # channel is linear until the pad+guard, so the QRM allowance must
            # fit under the pre-pad rail with worst-case signal + noise. Fail
            # loud, never clamp below the requested median.
            # Rail-budget gate on the WORST-CASE floor (higher sigma => less rail room),
            # so the conservative cap holds for both directions when they differ.
            _gate_sigma = max(SIGMA_AB, SIGMA_BA)
            if _gate_sigma <= 0.0:
                print("channel_sim: SIM_QRM_* is sigma-relative and needs "
                      "SIGMA>0 (the qrm cell axis) — refusing to run inert",
                      file=sys.stderr, flush=True)
                return 2
            _fading = rail_fading()
            _room = qrm_rail_room_amp(_gate_sigma, RX_PAD, _fading)
            _sw_amp = qrm_amp(_gate_sigma, QRM_SWEEP_INR_DB) if QRM_SWEEP else 0.0
            _cw_room = _room - _sw_amp
            if (_room <= 0.0 or _sw_amp > _room
                    or (QRM_OCC and _cw_room <= qrm_amp(_gate_sigma, QRM_INR_DB))):
                print(f"channel_sim: QRM rail budget exhausted (room "
                      f"{_room:.0f} vs median amp "
                      f"{qrm_amp(_gate_sigma, QRM_INR_DB):.0f} + sweep "
                      f"{_sw_amp:.0f} at sigma={_gate_sigma:g}, rx_pad="
                      f"{RX_PAD_DB:g}dB, fading={_fading}) — deepen "
                      "SIM_RX_PAD_DB or lower SIM_QRM_INR_DB "
                      "",
                      file=sys.stderr, flush=True)
                return 2
            _qrm_cap = QRM_INR_MAX_DB
            if QRM_OCC:
                _qrm_cap = min(QRM_INR_MAX_DB,
                               20.0 * math.log10(_cw_room / (_gate_sigma * math.sqrt(2.0))))
            fx_ab.qrm = fxm.QrmGenerator(
                FS, np.random.default_rng(SEED + 33), SIGMA_AB,
                occupancy=QRM_OCC, inr_db=QRM_INR_DB,
                inr_spread_db=QRM_INR_SPREAD_DB, inr_max_db=_qrm_cap,
                sweep=QRM_SWEEP, sweep_inr_db=QRM_SWEEP_INR_DB,
                sweep_rate=QRM_SWEEP_RATE, sweep_band_hz=QRM_SWEEP_BAND_HZ)
            fx_ba.qrm = fxm.QrmGenerator(
                FS, np.random.default_rng(SEED + 44), SIGMA_BA,
                occupancy=QRM_OCC, inr_db=QRM_INR_DB,
                inr_spread_db=QRM_INR_SPREAD_DB, inr_max_db=_qrm_cap,
                sweep=QRM_SWEEP, sweep_inr_db=QRM_SWEEP_INR_DB,
                sweep_rate=QRM_SWEEP_RATE, sweep_band_hz=QRM_SWEEP_BAND_HZ)
            _qtag = (f"qrm=occ{QRM_OCC:g}@{QRM_INR_DB:g}dB"
                     f"(+-{QRM_INR_SPREAD_DB:g},cap{_qrm_cap:.1f})"
                     if QRM_OCC else "qrm")
            _swtag = (f"+sweep@{QRM_SWEEP_INR_DB:g}dB/"
                      f"{QRM_SWEEP_BAND_HZ / 1000.0:g}kHz"
                      f"x{QRM_SWEEP_RATE:g}" if QRM_SWEEP else "")
            fx_desc.append(_qtag + _swtag)
        if QRM_REPLAY:
            if NOISE_VD:
                print("channel_sim: SIM_QRM_REPLAY with SIM_NOISE_VD is a config conflict "
                      "(the recording carries its own noise statistics)", file=sys.stderr, flush=True)
                return 2
            try:
                _files = qrm_replay_files(QRM_REPLAY, QRM_REPLAY_DIAL_HZ)
                _files_ba = qrm_replay_files(QRM_REPLAY_BA, QRM_REPLAY_DIAL_HZ) if QRM_REPLAY_BA else _files
            except ValueError as e:
                print(f"channel_sim: {e}", file=sys.stderr, flush=True)
                return 2
            if not _files or not _files_ba:
                print("channel_sim: SIM_QRM_REPLAY / SIM_QRM_REPLAY_BA list no .wav", file=sys.stderr, flush=True)
                return 2
            _gate_sigma = max(SIGMA_AB, SIGMA_BA)
            if min(SIGMA_AB, SIGMA_BA) <= 0.0:
                print("channel_sim: SIM_QRM_REPLAY needs SIGMA>0 in BOTH directions (each direction's "
                      "recording is scaled to its own floor) — refusing to run inert", file=sys.stderr, flush=True)
                return 2
            if SIGMA_BA_ONSET_S is not None:
                print("channel_sim: SIM_QRM_REPLAY with SIM_SIGMA_*_ONSET_S is a config conflict (the "
                      "recording is scaled once to the post-onset sigma and would play at full level "
                      "through the quiet pre-onset window)", file=sys.stderr, flush=True)
                return 2
            fx_ab.qrm = fxm.QrmReplay(FS, np.random.default_rng(SEED + 33), SIGMA_AB, _files,
                                      bw_hz=QRM_REPLAY_BW_HZ)
            fx_ba.qrm = fxm.QrmReplay(FS, np.random.default_rng(SEED + 44), SIGMA_BA, _files_ba,
                                      bw_hz=QRM_REPLAY_BW_HZ)
            # Rail-budget gate on the recording's own peaks (fail loud, never clamp)
            _fading = rail_fading()
            _room = qrm_rail_room_amp(_gate_sigma, RX_PAD, _fading)
            _peak = max(fx_ab.qrm.peak_amp, fx_ba.qrm.peak_amp)
            if _room <= 0.0 or _peak >= _room:
                print(f"channel_sim: QRM replay rail budget exhausted (room {_room:.0f} vs recording peak "
                      f"{_peak:.0f} at sigma={_gate_sigma:g}, rx_pad={RX_PAD_DB:g}dB, fading={_fading}) — "
                      "deepen SIM_RX_PAD_DB or pick quieter captures", file=sys.stderr, flush=True)
                return 2
            fx_desc.append(fx_ab.qrm.describe())
            if QRM_REPLAY_BA:
                fx_desc.append(fx_ba.qrm.describe().replace("qrm=", "qrm_ba=", 1))

    if TX_CHAIN == "rig" and HALF_DUPLEX and SIM_PTT:
        # A PTT edge is not delayed but the signal is: the hang tail is what
        # delivers a burst's last samples. (VOX keys on the delayed signal
        # itself, so it needs no such margin.)
        _need, _parts = rig_ptt_tail_ms(_pa, rig_band, fade_ab, fx_ab.foff)
        if HANG_BLOCKS * BLOCK_MS < _need:
            print(f"channel_sim: WARNING SIM_HANG_MS={HANG_MS:g} "
                  f"(= {HANG_BLOCKS} block(s), {HANG_BLOCKS * BLOCK_MS:.1f} ms) is "
                  f"under the {_need:.1f} ms a SIM_TX_CHAIN=rig burst takes to "
                  f"clear the gate after unkey ({_parts}): the end of each burst "
                  "may be cut" + _RIG_BY_DEFAULT, file=sys.stderr, flush=True)

    return _types.SimpleNamespace(
        fade_ab=fade_ab,
        fade_ba=fade_ba,
        rig_ab_tx=rig_ab_tx,
        rig_ab_rx=rig_ab_rx,
        rig_ba_tx=rig_ba_tx,
        rig_ba_rx=rig_ba_rx,
        sql_ab=sql_ab,
        sql_ba=sql_ba,
        noise_lpf_ab=noise_lpf_ab,
        noise_lpf_ba=noise_lpf_ba,
        fx_ab=fx_ab,
        fx_ba=fx_ba,
        fade_desc=fade_desc,
        rig_desc=rig_desc,
        fx_desc=fx_desc,
    )


def print_keying_summary(ab, ba, keys):
    """Shutdown keying summary (WDP-REALPATH 2026-09-02 collision accounting):
    per-station burst counts plus the both-keyed overlap totals accumulated on
    the shared `Keys` instance by `Link._check_collision`. Extracted from
    `main()`'s shutdown path so tests can call it directly against a
    `feed()`-driven pair without running the full subprocess main loop."""
    print(f"channel_sim: keying summary a_bursts={ab.key_bursts} "
          f"b_bursts={ba.key_bursts} collisions={keys.collisions} "
          f"collision_s={keys.collision_blocks * BLOCK / FS:.1f}",
          file=sys.stderr, flush=True)


def main():
    if LISTEN:
        return serve()
    stop = threading.Event()

    def _stop(_sig, _frm):
        stop.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    return run_rig(stop)


def run_rig(stop, conns=None):
    """One run of the rig until `stop`, a station leaving, or a virtual
    timeout. `conns` = (conn_a, conn_b) already accepted by SIM_LISTEN's
    serve(); None opens the configured transport here."""
    procs = []
    sp_a = (STATS + ".11") if STATS else ""
    sp_b = (STATS + ".22") if STATS else ""
    keys = Keys()
    ptt = PttState()
    # SIM_LISTEN stations key in-band, and the sim runs attached to an
    # operator's terminal: a stdin listener there would eat their typing.
    if SIM_PTT and conns is None:
        threading.Thread(target=ptt_listener, args=(ptt,), name="ptt", daemon=True).start()

    _t_build = time.time()
    eff = build_channel_effects()
    if isinstance(eff, int):
        return eff        # config error already printed to stderr by the builder
    # The harness's launcher (bench_pipes.launch_channel_sim) waits for this line before
    # it lets the stations start: building the effects can take tens of seconds (a QRM
    # replay renders every capture once), and a station started before the transport is
    # up burns its connect budget into a dead channel -- in a connect-inclusive goodput
    # cell that is a score, not just a delay (2026-10-03; the 09-23 b0c-qrm sock failure
    # was the same race). Printed before the transport opens, so a sock rig binds right
    # after it and never deadlocks against a launcher that waits for it.
    print(f"channel_sim: READY effects built in {time.time() - _t_build:.1f}s",
          file=sys.stderr, flush=True)
    fade_ab, fade_ba = eff.fade_ab, eff.fade_ba
    rig_ab_tx, rig_ab_rx = eff.rig_ab_tx, eff.rig_ab_rx
    rig_ba_tx, rig_ba_rx = eff.rig_ba_tx, eff.rig_ba_rx
    sql_ab, sql_ba = eff.sql_ab, eff.sql_ba
    noise_lpf_ab, noise_lpf_ba = eff.noise_lpf_ab, eff.noise_lpf_ba
    fx_ab, fx_ba = eff.fx_ab, eff.fx_ba
    fade_desc, rig_desc, fx_desc = eff.fade_desc, eff.rig_desc, eff.fx_desc

    if SIM_CLOCK == "virt_time" and (TRANSPORT != "sock" or SOCK_SHIM):
        print("channel_sim: SIM_CLOCK=virt_time requires SIM_TRANSPORT=sock with "
              "virtual-clock stations (a station's --audio sock backend), not the ALSA "
              "transport or the wall-paced shim (SIM_SOCK_SHIM)",
              file=sys.stderr, flush=True)
        return 2

    closeables = []
    # SIM_SIGMA_BA_ONSET_S -> applied block index for the B->A link (block-
    # quantized like every timed knob; None = static, byte-identical wiring).
    _ba_onset_blocks = (int(round(SIGMA_BA_ONSET_S * FS / BLOCK))
                        if SIGMA_BA_ONSET_S is not None else None)
    if TRANSPORT == "sock":
        if conns is not None:
            conn_a, conn_b = conns
            closeables = [conn_a, conn_b]
        else:
            try:
                conn_a, conn_b, closeables = _sock_rig(procs)
            except RuntimeError as e:
                print(f"channel_sim: {e}", file=sys.stderr, flush=True)
                for p in procs:
                    p.kill()
                return 2
        ab = SockLink("A->B", conn_a, conn_b, SEED + 11, sp_a, stop,
                      "a", "b", keys, ptt, fade_ab, LINK_DELAY_SAMP,
                      rig_ab_tx, rig_ab_rx, fx_ab,
                      squelch=sql_ab, gain=GAIN_A, sigma=SIGMA_AB)   # A TX -> B RX
        ba = SockLink("B->A", conn_b, conn_a, SEED + 22, sp_b, stop,
                      "b", "a", keys, ptt, fade_ba, LINK_DELAY_SAMP,
                      rig_ba_tx, rig_ba_rx, fx_ba,
                      squelch=sql_ba, gain=GAIN_B, sigma=SIGMA_BA,
                      sigma_onset_blocks=_ba_onset_blocks,
                      sigma_pre=SIGMA)   # B TX -> A RX
    else:
        alsa_err = _platform.alsa_rig_error()
        if alsa_err:
            print(f"channel_sim: {alsa_err}", file=sys.stderr, flush=True)
            return 2
        rec_a = arecord(CAP_A); procs.append(rec_a)
        rec_b = arecord(CAP_B); procs.append(rec_b)
        play_a = aplay(PLAY_A); procs.append(play_a)
        play_b = aplay(PLAY_B); procs.append(play_b)
        ab = Link("A->B", rec_a, play_b.stdin.fileno(), SEED + 11, sp_a, stop,
                  "a", "b", keys, ptt, fade_ab, LINK_DELAY_SAMP,
                  rig_ab_tx, rig_ab_rx, fx_ab, squelch=sql_ab,
                  gain=GAIN_A, sigma=SIGMA_AB)   # A_TX -> B_RX
        ba = Link("B->A", rec_b, play_a.stdin.fileno(), SEED + 22, sp_b, stop,
                  "b", "a", keys, ptt, fade_ba, LINK_DELAY_SAMP,
                  rig_ba_tx, rig_ba_rx, fx_ba, squelch=sql_ba,
                  gain=GAIN_B, sigma=SIGMA_BA,
                  sigma_onset_blocks=_ba_onset_blocks,
                  sigma_pre=SIGMA)   # B_TX -> A_RX
    ab.noise_lpf = noise_lpf_ab
    ba.noise_lpf = noise_lpf_ba
    keying = "PTT" if SIM_PTT else f"VOX(thresh={KEY_THRESH:.0f})"
    mode = (f"half-duplex keying={keying} hang={HANG_MS:.0f}ms={HANG_BLOCKS}blk"
            if HALF_DUPLEX else "full-duplex passthrough")
    tr = f"tr_key={TR_KEY_MS:.0f}ms={TR_KEY_BLOCKS}blk tr_unkey={TR_UNKEY_MS:.0f}ms={TR_UNKEY_BLOCKS}blk"
    if TR_JITTER_MS > 0:
        tr += f" tr_jitter=±{TR_JITTER_MS:.0f}ms(seeded per-edge)"
    chan = f"{fade_desc} {rig_desc} link_delay={LINK_DELAY_MS:.0f}ms"
    if fx_desc:
        chan += " fx[" + ",".join(fx_desc) + "]"
    pad_desc = f"rx_pad={RX_PAD_DB:g}dB"
    env_desc = (f" noise_env={NOISE_ENV}@{BAND_MHZ:g}MHz" if NOISE_ENV != "off"
                else "")
    chan += f" {pad_desc}{env_desc}"
    transport = (f"sock({SOCK_DIR},shim={'on' if SOCK_SHIM else 'off'})"
                 if TRANSPORT == "sock" else "alsa")
    if conns is not None:
        transport = f"tcp({LISTEN_ADDR[0]}:{LISTEN_ADDR[1]})"
    if SIM_CLOCK == "virt_time":
        transport += f" clock=virt_time(max={MAX_VIRTUAL_S:g}s)"
    _level_desc = (f"gain(A/B)={GAIN_A:g}/{GAIN_B:g} sigma(AB/BA)={SIGMA_AB:g}/{SIGMA_BA:g} ASYM"
                   if ASYM else f"gain={GAIN:g} sigma={SIGMA_SPEC:g}")
    if SIGMA_BA_ONSET_S is not None:
        # Onset provenance in the banner (echo-verify reads it): BA runs the
        # base sigma until this audio-clock time, then the value above.
        _level_desc += f" onset(BA)={SIGMA_BA_ONSET_S:g}s"
    if SIGMA_SCALE != 1.0:
        _level_desc += f" (x{SIGMA_SCALE:.3f}@{FS}Hz -> per-sample {SIGMA_AB:g}/{SIGMA_BA:g})"
    _prof_desc = f"profile={_PROFILE_NAME}  " if _PROFILE_NAME else ""
    print(f"channel_sim[gen{RIG_GEN}]: {_prof_desc}transport={transport}  {mode}  {tr}  {chan}  "
          f"block={BLOCK}f/{BLOCK_MS:.1f}ms  {_level_desc}",
          file=sys.stderr, flush=True)

    gc.disable()
    t_ab = t_ba = None
    try:
        if SIM_CLOCK == "virt_time":
            run_lockstep(ab, ba, ptt, stop)
        else:
            t_ab = threading.Thread(target=ab.run, name="A->B", daemon=True)
            t_ba = threading.Thread(target=ba.run, name="B->A", daemon=True)
            t_ab.start(); t_ba.start()
            while not stop.is_set():
                stop.wait(0.5)
    finally:
        stop.set()
        for p in procs:                      # unblock any thread parked in read/write
            try:
                p.kill()
            except (OSError, ProcessLookupError):
                pass
        for s in closeables:                 # unblock sock threads parked in recv
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        if t_ab is not None:
            t_ab.join(timeout=2.0)
        if t_ba is not None:
            t_ba.join(timeout=2.0)
        if VERBOSE:
            period_ms = 1000.0 * BLOCK / FS
            for L in (ab, ba):
                p99 = (sorted(L.times)[int(len(L.times) * 0.99)] if L.times else 0.0)
                print(f"channel_sim {L.name}: {L.nblocks} blocks, period={period_ms:.1f}ms, "
                      f"p99={p99:.2f}ms worst={L.worst:.2f}ms", file=sys.stderr, flush=True)
        if HALF_DUPLEX:
            print_keying_summary(ab, ba, keys)
    return 0


if __name__ == "__main__":
    sys.exit(main())
