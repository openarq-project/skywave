# Equal-PEP drive calibration

Different modems emit different waveforms, so at the same nominal audio level they
hit the channel at different peak envelope powers (PEP). PEP is the amateur legal
transmit limit, so the fair way to compare modems is at *equal PEP* -- otherwise a
modem that simply drives harder looks better for a reason that has nothing to do
with its DSP. The channel-model doc (Section 6.1) covers why PEP, not RMS, is the
fairness axis.

skywave equalizes drive with a per-modem `TXGAIN`: a scalar the channel applies to
that modem's transmit audio before the PEP clip. Calibration writes one number per
modem to `results/<modem>_txgain.txt`, and `sweep_runner` applies it automatically
to every cell, so all modems in a campaign transmit at the same PEP. Without a cal
file a modem runs at `TXGAIN=1.0` (uncalibrated) -- fine for a single-modem smoke,
but **not** a fair cross-modem comparison.

## Measuring it: `--calibrate-pep`

    skywave-sweep --calibrate-pep <modem> [target_dbfs] [payload] [timeout]

This runs the modem once on a clean channel (`SIGMA=0`) at `TXGAIN=1.0` with signal
stats on, reads its robust TX peak, and writes the `TXGAIN` that puts that peak at
the target:

    TXGAIN = 10^(target_dbfs / 20) * 32767 / robust_peak

Defaults: `target_dbfs=-1` (1 dB below the int16 full-scale rail, leaving headroom
for the constructive fade-up and noise before the rail), `payload=1500`, `timeout=70`.

    $ skywave-sweep --calibrate-pep armstrong
    measuring armstrong TX peak (clean run, payload=1500 B) ...
      .11: robust_peak=17232 (-5.6 dBFS)  rms=4600  papr=11.4 dB
      .22: robust_peak=17232 (-5.6 dBFS)  rms=4600  papr=11.4 dB
    armstrong: robust_peak=17232 (-5.6 dBFS), PAPR=11.4 dB  ->  TXGAIN=1.6948  (target -1 dBFS)
    wrote .../results/armstrong_txgain.txt

Run it once per modem, on the transport you will bench on (the ALSA loopback rig for
the ALSA modems; `SIM_TRANSPORT=sock` for a device-free armstrong run). It normalizes
off the `robust_peak`, which excludes the loopback cold-start transient -- setting the
gain off the raw peak would key it to that glitch and under-drive the modem by several
dB.

## One calibration per transmit chain

The simulator has two transmit-chain orders (`SIM_TX_CHAIN`, channel-model doc
Section 6.4), and they measure the peak at different points. Under the default
`legacy` chain `robust_peak` is a sample peak taken before the TX passband filter.
Under `rig` it is the peak of the RF envelope at the PA output, after the filter:
the PEP the transmitter emits. The same modem therefore calibrates to a different
`TXGAIN` under each, and the two are kept in separate files:

    results/<modem>_txgain.txt        legacy (the default)
    results/<modem>_txgain.rig.txt    SIM_TX_CHAIN=rig

`--calibrate-pep` writes the file for the chain it ran under, so calibrate for
`rig` with the knob set:

    SIM_TX_CHAIN=rig skywave-sweep --calibrate-pep <modem>

`sweep_runner` reads the file for the chain each cell runs, including a cell that
selects the chain through its spec `env` or a profile. A spec that uses `rig`
anywhere with no `rig` calibration stops at load, before any cell runs; the runner
never substitutes the legacy gain. Each corpus row records its chain in the
`tx_chain` column.

The runner cannot check a gain it did not choose. If the caller pins `TXGAIN`
itself (a launcher that reads the calibration file and exports it, or a deliberate
drive), then under `rig` it must also set `SKYW_TXGAIN_CHAIN=rig` to say the number
is meant for that chain. Without it the run stops, because the likeliest cause is a
launcher still exporting the legacy file's gain. The declaration is checked both
ways: a gain declared for `rig` will not drive a legacy cell either, so one pinned
gain cannot serve a spec that mixes chains. This check comes before the
`EQUAL_GAIN` and `SKYW_ALLOW_UNCALIBRATED` escapes.

A `rig` calibration is also specific to the settings that shape the signal ahead
of the PA: the TX filter (`SIM_RIG_BPF`, `SIM_RIG_ORDER`, a custom band) and the
ALC. Under `legacy` the peak was taken before the filter, so those did not matter;
under `rig` a cell that changes them is driven differently from the calibration run
(about +0.8 dB for the `narrow` filter on an OFDM-like signal, as measured in review). The file
is keyed by chain only, so the runner cannot catch this. Each row records
`pa_in_dbfs`, the envelope peak that actually reached the PA input, and
`clip_frac`: check them against the calibration target rather than assuming it
held. `SIM_TXGAIN_A`/`SIM_TXGAIN_B`, which override the drive per station, are
likewise not covered by the calibration gates.

Under `rig` the calibration scales the envelope peak at the PA **input**
(`pa_in_robust_peak` in the statistics), not the output peak. The output is capped
at the PA ceiling, so it reads as exactly full scale for any modem that already
reaches the ceiling at `TXGAIN=1.0`, however far over it is. With the default PA (a
hard limit at `SIM_PA_VSAT=32767`) and the default target of -1 dBFS, a calibrated
modem's envelope peaks then sit 1 dB under the ceiling and the PA is transparent at
the calibrated drive. With a Rapp curve (`SIM_PA_P=2`) the same drive is about 1 dB
into compression at the peaks, so the emitted peak is about 2 dB under the ceiling;
equal drive into the PA, not equal emitted PEP, is what the calibration then gives.

The peak is the single largest envelope sample of the calibration run, in both
chains. It varies by a few tenths of a dB between runs of a multicarrier modem, so
one calibration cannot support a comparison at that scale; and under `rig` a
hard-keyed burst's edge spike can set it (channel-model doc, Section 6.3). The
statistics file also carries `pa_in_p999` and `pa_in_p9999`, percentiles of the
same envelope that are steadier; using one of them as the calibration statistic is
an open decision.

## Scope: which modes it measures

The default clean run only exercises the modes the rate controller reaches on a clean
channel -- the connect/handshake mode plus the fastest data mode it climbs to during the
transfer. It does **not** drive the modem down its whole mode ladder, so a slower, more
robust mode the modem only uses under noise or fading is never transmitted; if that mode
has a *higher* peak it is not captured, and the modem could exceed the target PEP when it
drops to it. If a modem scales every waveform to a common peak -- as HF modems targeting
the PEP limit usually do -- one clean run is representative and this does not matter;
otherwise it can.

To key the gain to the peak across the modem's whole mode set, use the stressed variant:

    skywave-sweep --calibrate-pep-stressed <modem> [target_dbfs]

It runs the modem over a ladder of conditions -- clean (high modes), AWGN (middle modes),
and poor fading (low / robust modes) -- and takes the **maximum** robust peak across all
of them. It uses a larger payload (8192 B) so the rate controller has time to climb to the
top mode on the clean cell, plus a generous per-cell timeout for the slow fading cell; the
transfer need not complete, only transmit through the modes. It is several times slower
than the clean run, so it is the once-per-build thorough calibration while plain
`--calibrate-pep` is the quick check.

## Notes

- Re-run after any change that moves a modem's TX peak (a mode or geometry change, a
  clipping-policy change).
- `EQUAL_GAIN=1` forces `TXGAIN=1.0` for every modem regardless of the cal files --
  the uncalibrated baseline.
- The target is referenced to the int16 full-scale rail. Do not retarget it casually:
  it rescales the SNR meaning of every noise level already in use (channel-model doc,
  Section 6.1).
- The in-process reference adapter (`loopback`) has no real transmit chain, so there
  is nothing to calibrate -- `--calibrate-pep` only applies to modems that put audio
  through the channel.
