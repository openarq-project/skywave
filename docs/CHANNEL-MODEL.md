# Skywave channel model

Skywave is an HF/VHF radio channel simulator for developing and comparing
ARQ data modems (for example VARA, ARDOP, Mercury, FreeDATA, and armstrong)
under controlled, repeatable channel conditions. This document describes
the channel model as it stands: the signal chain,
the fading model, the noise model, and the transmit/receive realism stages,
together with the standards and measurements each stage is anchored to.

## 1. Overview and design principles

Skywave produces reproducible, cross-comparable measurements of amateur-HF
ARQ data modems (2.8 kHz SSB channel) under controlled, realistic channel
conditions: goodput, robustness, acquisition, and turnaround behavior. Four
principles shape the design:

1. No silent artifacts. Every nonlinearity, clip, gate, or level change in
   the chain either models a documented real-world effect, or does not
   exist. Every stage that could clip or gate carries a telltale counter so
   an unintended artifact shows up as data rather than as a silent bias.
2. Fairness across modems under test. Equal peak-envelope-power (PEP)
   calibration, identical channel realizations (seeded random-number
   generators), and identical protocol-level operating conditions
   (half-duplex, push-to-talk, by default) so that differences between
   modems reflect the modems, not the test setup.
3. Reproducibility. Every fading and noise realization is seeded;
   deterministic runs and paired-seed comparisons are first-class.
4. Realism scaled to purpose. The model includes what measurably changes
   modem rankings or absolute performance numbers, and explicitly registers
   what it deliberately excludes rather than leaving gaps undocumented
   (Section 12).

Internal signal processing is float64 throughout. int16 quantization
appears only at the two modem-facing boundaries (transmit input, receive
output), because that is the real interface an HF modem actually faces: a
sound card.

## 2. Signal chain

The transmit side runs in one of two orders, selected by `SIM_TX_CHAIN`
(Section 6.4). `rig` is the default and the order of a real SSB transmitter.
`legacy` is the order every corpus recorded before RIG_GEN 9 ran under.

```
modem TX (int16, 48 kHz)
  -> TX gain

  SIM_TX_CHAIN=legacy                  SIM_TX_CHAIN=rig (default)
  -> ALC model (optional)              -> TX passband filter (default on)
  -> PA on audio samples: hard clip    -> ALC model (optional): the onset
     at the int16 rail, or Rapp           overshoot, or the levelling loop
     at VSAT                           -> PA on the RF envelope: hard limit
                                          or Rapp, at VSAT
  -> TX statistics                     -> TX statistics
  -> TX passband filter (default on)

  -> Watterson fade (float64, linear, no clip)
  -> frequency offset / clock skew (optional)
  -> link delay
  -> half-duplex delivery gate
  -> + noise: AWGN, or impulsive/atmospheric (optional)
  -> + co-channel interference (optional)
  -> RX passband filter (default on)
  -> RX AGC (optional)
  -> RX level pad (-12 dB default)
  -> rail guard (telltale, expected 0)
  -> int16 cast
  -> modem RX
```

Stages marked optional are opt-in knobs with a stated default; the two
passband filters are on by default (`SIM_RIG_BPF=data`, 150-2900 Hz) and
can be turned off; everything else always runs. TX statistics (peak / RMS /
PAPR / clip fraction) are the equal-PEP calibration point. Keying is read
off the signal at that same point. Under `rig` the fade and the frequency
offset work on the PA's complex output and add no delay of their own
(Section 6.4). The following sections walk the chain in a slightly
reordered sequence: the fade model, the noise model, the transmit chain,
and the receive chain, followed by two properties that cut across the whole
chain (linearity, and scheduled fading).

## 3. The fade model

### 3.1 Model and conformance basis

The fading engine is a Watterson-style Gaussian-scatter model per ITU-R
F.1487: two equal-power Rayleigh-fading taps, each a complex-Gaussian
process with a specified Doppler spread, summed to form the channel
impulse response, normalized to unit average power. The Doppler-spread
generation follows the codec2 `ch` recipe. This is conformant with F.1487
Annex 1 and MIL-STD-188-110 Appendix E.

Stated validity limits: the model is valid to about 12 kHz of channel
bandwidth (skywave operates at 3 kHz, well inside that bound), its
parameters are drawn from mid-latitude measurement campaigns, and it
assumes short-window stationarity (the tap statistics are constant over the
duration being modeled, not evolving path geometry). DSTO and CCIR critiques
in the literature note that Gaussian-scatter is "almost certainly not valid
for all HF channels," and that cross-implementation variance between
different Watterson simulator implementations is a documented problem.
Section 3.3 describes the mitigation.

### 3.2 Tap-update rate

Tap gains are regenerated at a rate

```
low_fs = max(50, ceil(32 * d2sigma))
```

in Hz, where d2sigma is the preset's Doppler-spread parameter. That is, the
tap process is updated at least 32 times the Doppler spread's characteristic
rate, subject to a 50 Hz floor, following MIL-STD-188-110C Appendix E
guidance on avoiding aliasing in the fading-tap update process. Statistical
self-verification (Section 3.3) already shows no practical aliasing at a
lower, 20x factor; the 32x figure is a conformance margin, not a measured
necessity.

The 50 Hz floor dominates for any Doppler spread at or below about 1.5 Hz,
which covers the good, moderate, and NVIS-family presets: their fading
realizations are governed entirely by the floor, independent of the exact
multiplier. The multiplier only becomes the binding constraint for the
higher-Doppler presets (low-lat-moderate and above).

### 3.3 Self-verification

Because cross-implementation variance between Watterson simulators is a
known problem in the literature, and F.1487 itself specifies no
implementation-verification procedure, skywave carries a statistical
self-verification suite that turns "F.1487-conformant" into a tested claim
rather than an assertion:

- Empirical Doppler power spectral density of the tap-gain process (Welch's
  method) compared against the theoretical bi-Gaussian F.1487 spectral
  shape, with a goodness-of-fit gate. This follows the validation method
  used in MathWorks' HF channel simulation reference.
- Rayleigh envelope distribution check on the tap-gain magnitude.
- Tap independence check (cross-correlation between the two taps close to
  zero).
- Tap-delay verification.

## 4. Presets

| Preset | Delay spread | Doppler spread | Standards anchor |
|---|---|---|---|
| good | 0.5 ms | 0.1 Hz | F.1487 mid-latitude quiet |
| moderate | 1.0 ms | 0.5 Hz | F.1487 mid-latitude moderate |
| poor | 2.0 ms | 1.0 Hz | CCIR 520-2 / MIL-STD-188-110C Poor; matches codec2 `ch --mpp`, PathSim, and DRM Channel 4 |
| low-lat-moderate | 2.0 ms | 1.5 Hz | F.1487 low-latitude moderate |
| flutter | 0.5 ms | 10 Hz | CCIR 520-2 standard flutter cell |
| NVIS | 3 ms | 1 Hz | measured NVIS field data |
| nvis-max | 4 ms | 1 Hz | measured NVIS field data, upper bound |
| disturbed / nvis-disturbed | F.1487 tail conditions | F.1487 tail conditions | F.1487 Annex 3 Section 5 disturbed tails, roughly 5% occurrence |
| auroral-max (high-latitude) | within 1-11 ms | within 2-55 Hz | DAMSON auroral-path 5%-exceedance measurements |

The `poor` preset is aligned to the canonical CCIR 520-2 / MIL-STD-188-110C
definition (2.0 ms / 1.0 Hz). The value it previously used, 2.0 ms / 1.5 Hz,
is F.1487's low-latitude moderate condition rather than mid-latitude poor,
and remains available under its correct name (`low-lat-moderate`) so it can
still be run deliberately; any number measured under the old `poor`
definition should be cited as "poor (2.0 ms / 1.5 Hz)" to avoid ambiguity.
`flutter` (0.5 ms / 10 Hz) is the one standard CCIR 520-2 cell that was
previously missing by name.

auroral-max uses DAMSON auroral-path measurements as its basis: 5%-exceedance
Doppler spread ranging from 2 to 55 Hz and delay spread ranging from 1 to
11 ms, roughly an order of magnitude beyond the mid-latitude poor preset. It
selects one operating point within that measured envelope, exercised
through the same two-tap fading engine as every other preset.

Measured field campaigns broadly validate this preset envelope for
amateur mid-latitude regional and DX use: NVIS measurements in Catalonia
show a delay spread averaging about 0.3 ms with a maximum near 2.9 ms;
WHISPER measurements show 4-10 ms at some frequencies; trans-equatorial DX
paths show delay/Doppler spreads on the order of +-3.5 ms / +-2.5 Hz. These
sit inside or near the modeled envelope.

Two gaps are worth naming explicitly. High-latitude/auroral propagation was
a real gap before auroral-max was added (DAMSON measurements put it an
order of magnitude beyond mid-latitude poor, which the earlier preset set
did not reach). Sporadic-E propagation remains unmodeled: no measured
dataset was available from which to derive delay/Doppler parameters
responsibly, and fabricating parameters would break the discipline of
keeping every model number measured and cited.

## 5. The noise model

SNR values throughout are quoted as mean-signal-power to mean-noise-power
ratio in a 3 kHz reference bandwidth, the MIL-STD-188-110 / F.1487
convention. This should be stated explicitly on any number quoted outside
skywave, since not every channel simulator uses the same reference
bandwidth.

### 5.1 AWGN: the comparability baseline

The default noise model is pure Gaussian: a fixed sigma injected after the
fade stage (noise is physically at the receiver, independent of fade
state, so this ordering is the correct physics, and it keeps sigma's SNR
meaning unchanged by any level change elsewhere in the chain). Every formal
conformance methodology surveyed is Gaussian-only at its core: ITU-R
F.1487 Annex 2 ("S/N is set by adding band limited Gaussian noise"),
MIL-STD-188-110B conformance procedures (AWGN plus ITU-R Poor), STANAG 4539
practice, and the Winlink community's own IONOS-SIM modem comparison.
Keeping the AWGN ladders pure Gaussian, uncontaminated by any other noise
layer, is what keeps skywave's numbers comparable to published modem
figures elsewhere in the field.

### 5.2 P.372 man-made noise environments

For cells meant to represent a realistic operating environment rather than
a pure comparability ladder, ITU-R P.372 supplies a closed-form man-made
noise floor:

```
Fam(dB) = c - d * log10(f_MHz)
```

with environment-specific coefficients (c / d): City 76.8 / 27.7,
Residential 72.5 / 27.7, Rural 67.2 / 27.7, Quiet-rural 53.6 / 28.6. At
7 MHz, for example, Residential comes out around 49 dB above kT0b and
Quiet-rural around 29 dB. The City-to-Quiet-rural spread is on the order of
24 dB, which exceeds most of the fading margins the rest of the model
measures: environment choice is a bigger real-world variable than most
other knobs. P.372's man-made noise dataset is geographically and
temporally dated (a documented gap in current literature), so these
categories should be read as relative (city is noisier than quiet rural)
rather than as absolute figures.

### 5.3 Impulsive and atmospheric noise

An opt-in impulsive/atmospheric noise layer models a Middleton Class-A
mixture, optionally Markov-burst-layered to produce impulse clustering,
calibrated against the ITU-R Study Group 3 reference software
(github.com/ITU-R-Study-Group-3/ITU-R-HF) rather than hand-digitized P.372
figures. The motivation is that coding/interleaver literature shows
impulsive error floors scale with the product of impulse index and block
size: a modem that looks fine under Gaussian noise can hide a much worse
impulsive floor, and no formal conformance standard tests for it. No
external golden reference curve exists for this layer, so it is calibrated
internally and self-consistently. It runs against both clean and faded
channel bases, and is kept as a separate cell family, never mixed into the
Gaussian comparability ladders of Section 5.1.

### 5.4 Co-channel interference

An opt-in co-channel interference (QRM) layer uses parameters from a
published HF interference simulator (IEEE Transactions on
Electromagnetic Compatibility; arXiv:2402.04742): Poisson interferer
arrivals (rate on the order of 6.7 per second across amateur allocations
on a busy contest weekend, scaled down for quieter-band cells), exponential
hold time per interferer around 10 seconds, and a Hall-model amplitude
distribution. Real HF systems handle interference primarily through
energy-detect-and-defer channel access (ARDOP's BUSYDET threshold,
IONOS-SIM's FFT busy detector, ALE link-quality analysis) rather than
through raw forward-error-correction robustness, so QRM test cells are
designed to exercise the ARQ layer's channel-access behavior, whether
busy-detect and backoff engage sensibly, as much as physical-layer
survival, and are run half-duplex to match real push-to-talk operation.

## 6. The transmit chain

### 6.1 Gain staging and equal-PEP calibration

Equal-PEP calibration is referenced to 0 dBFS at a TX statistics
measurement point (peak, RMS, PAPR, and clip fraction are all recorded
there). The amateur radio legal transmit limit is peak envelope power, so
equal-PEP is the correct fairness axis across modems with different
waveforms; changing the calibration target would silently rescale the SNR
meaning of every noise level already in use.

Where that measurement point sits depends on the chain order (Section 6.4).
Under `legacy` it is a sample peak taken after the PA and before the TX
passband filter. Under `rig` it is the peak of the RF envelope at the PA
output, after the filter, which is the PEP that leaves the transmitter. The
two give different numbers for the same modem, so a drive calibrated under
one chain is not a calibration for the other; the calibration keeps a
separate file per chain, and under `rig` only `skywave-sweep
--calibrate-pep-stressed` writes one (see the equal-PEP doc). Under `rig` a
missing gain file stops the run.
Under `rig` the statistics also record the envelope peak at the PA input,
which is what the calibration scales: the output peak is capped at VSAT and
cannot say how far over a modem is.

### 6.2 ALC overshoot

Automatic level control (ALC) overshoot is modeled as a burst-onset-only
transient, absent in steady state, matching measured behavior even with
disciplined drive levels: roughly 0.6-1.1 dB of settling over 20-30 ms on a
modern SDR-based rig (bench-measured on an IC-7610), rising to spikes of
around 7 dB lasting under 2 ms on older rigs. The transient re-arms after
about 5 seconds of silence, a generic first-transmission artifact reported
to generalize across rig brands (QEX-measured). That re-arm-after-silence
signature lines up closely with half-duplex ARQ turnaround structure: every
burst restarts the transient. The ALC model is a burst-onset decaying-gain
envelope with two literature-anchored presets, `alc=modern` (about 0.8 dB
over 25 ms) and `alc=legacy` (about 7 dB over 2 ms, 5 second re-arm). Real
ALC also imparts AM/PM (phase) distortion; this amplitude-only model does
not capture that, which is an acknowledged fidelity gap.

The overshoot is a gain ahead of the PA in both chain orders, so it drives
the PA harder at each burst head. Under `legacy` it acts on the unfiltered
modem audio. Under `rig` it acts after the TX passband filter, on the signal
the PA actually sees. In neither is it a feedback loop from the PA output:
the model reproduces the measured overshoot envelope, not the loop that
causes it.

Onset timing differs between the chains. Under `rig` the overshoot starts
at the burst's first sample. Under `legacy` it starts at the boundary of
the block the burst arrives in, so a burst that begins part-way into a
block gets only the tail of the decay: with the `legacy` preset (7 dB over
2 ms) and 21 ms blocks, the gain at the burst's first sample is +7.0 dB
when the burst is block-aligned, +2.5 dB an eighth of a block in, +0.7 dB a
quarter in, and +0.05 dB from half a block. Bursts are not
block-aligned, so legacy-chain ALC results understate the overshoot by an
amount that depends on where each burst happened to fall. That timing is
left as it was so existing legacy output does not change.

#### The ALC as a levelling loop (`SIM_ALC_LOOP`, `rig` chain only)

A real ALC is a control loop: it detects the PA's forward power and cuts the
gain of a stage ahead of the PA until the envelope peak sits at the set
power. How a station uses it varies. Icom's IC-7300 manual says to set the
data-mode audio level within the ALC zone, the VARA guides say about a third
of the ALC scale, and other operators run with no ALC action at all. With no
ALC action the gain is fixed, and a modem whose modes differ in envelope peak
runs its cooler modes under the set power (armstrong on bench4, 2026-12-15:
1.44 dB between its robust mode and the modes a clean channel reaches). That
fixed-gain station is what the simulator models by default. `SIM_ALC_LOOP`
models the other one. It is off by default, and with it off nothing in the
`rig` chain changes.

The loop is a gain on the complex envelope inside the PA stage, between the
PA's first Hilbert transformer and its AM/AM curve, sensed on that same
envelope. It adds no delay. Per sample, with `cut` the gain reduction in dB:

    ceiling = level * (1 + (10^(overshoot/20) - 1) * exp(-t / settle))
    cut     = max(cut * exp(-1 / release), 20 log10(|z| / ceiling), 0)

- It only cuts. A signal under the threshold passes untouched, and the
  output is then bit-identical to the chain without the loop.
- The threshold (`SIM_ALC_LOOP_LEVEL_DB`, default -1) is in dB relative to
  `SIM_PA_VSAT`, the same reference and default as the calibration target.
- The audio drive into the loop (`SIM_ALC_LOOP_DRIVE_DB`, default 3) is
  applied on top of the calibrated gain. The default is provisional: it is
  the smallest depth tested that levelled both stations of the one modem
  measured (equal-PEP doc). The calibration itself always runs
  with the loop off, so one `rig` gain file serves cells with and without
  the loop (equal-PEP doc).
- Release is exponential in dB and runs through silence, so a gap of a few
  release times re-arms the loop and the next burst is levelled to its own
  peak.
- The onset overshoot is a ceiling that starts raised at a burst's first
  sample after a silence and decays onto the threshold. It uses the same
  measured figures as Section 6.2's presets, but as a limit and not a boost:
  the overshoot can never exceed the cut being applied, and there is none
  without ALC action. Cut still held from the previous burst counts against
  it: the onset lets through only as much as the new burst needs more cut
  than is held, after that held cut has decayed over the gap, and never more
  than the preset's figure. With `modern` (re-arm 85 ms, release 750 ms) cut
  is usually still held when the next burst starts. After a 100 ms gap, a
  burst 3 dB into the loop that follows an equal one starts 0.37 dB over the
  threshold; one 5.5 dB in that follows a 6 dB one starts 0.25 dB over; one
  that needs less than the decayed cut does not overshoot. So "louder
  overshoots, quieter does not" is not the rule. The onset-only stage
  (`SIM_ALC_PRESET`, `SIM_ALC_OVERSHOOT_DB`) and the loop are refused together.
- `SIM_ALC_LOOP=off`, set explicitly, switches the loop off over a profile
  or an environment that sets it, and leaves the loop's other knobs inert
  (in the environment they are not read, so even a value that is not a
  number is ignored). Those knobs with no `SIM_ALC_LOOP` at all are refused
  as a mistake, by the simulator and by `ChannelConfig.from_env` (which
  does not read a `SIM_PROFILE`, so beside one it leaves the question to
  the simulator). A
  profile's `alc_loop = false`, `"none"`, `"0"` or `""` is the same explicit
  off; a profile is a typed file, though, and a string where one of its
  numbers belongs is an error whatever the loop says, as for every other
  profile key. `hfchan --tx-alc-loop` over a `--profile` replaces only the fields it
  gives, as `SIM_ALC_LOOP` and its knobs do over a `SIM_PROFILE`.

| `SIM_ALC_LOOP` | Onset overshoot | Re-arm | Release | Basis |
|---|---|---|---|---|
| `ideal` | none | n/a | 750 ms | the levelling alone |
| `modern` | 0.8 dB over 25 ms | 85 ms | 750 ms | onset: IC-7610 (bench); release: IC-756Pro3 (scope) |
| `legacy` | 7 dB over 2 ms | 5 s | 1700 ms | onset and re-arm: IC-706MKII (QEX); release: derived, not measured |

What is and is not anchored:

- The release is measured for one rig (750 ms, IC-756Pro3). Published
  ranges run from 100 ms to several seconds. The `legacy` 1700 ms is the
  time constant that lets 7 dB of cut decay within that rig's 5 s re-arm;
  nobody measured it. `SIM_ALC_LOOP_RELEASE_MS` overrides it.
- The attack is instant: no sample passes above the ceiling. A real loop
  has latency, and what it lets through is represented only by the onset
  ceiling.
- The drive depth has no anchored default. "A third of the ALC scale" does
  not convert to dB without a particular rig's meter. 3 dB is a judgment.
- The loop is amplitude-only. A real ALC also modulates phase, and ALC
  action on a data signal is reported to widen the transmitted spectrum
  (G4DBN measured FT8 splatter growing from about 400 Hz to 9 kHz at
  -60 dB). The model's gain changes pass through the PA's wanted-sideband
  projection and produce no such splatter figure, so it understates what
  ALC action costs a neighbour and, to some degree, the signal itself.

For a modem the release matters when it is comparable to the gaps between
one station's bursts. armstrong on bench4 (2026-12-15, 105 sessions, the
simulator's PTT log, so a gap is one station's unkey to its next key): bursts
of 0.45 to 11.5 s (median 1.45 s); 578 gaps of 1.1 to 25 s, median 3.0 s, 380
of them under 5 s, 11 under 2.5 s and 6 under 1.7 s.

- At 750 ms (`ideal`, `modern`) the median gap is 4 release times, so under
  2 % of the cut is still held and a burst is normally levelled to its own
  content. After the shortest gap seen (1.1 s) about a quarter is still held.
- At `legacy`'s 1700 ms about a sixth of the cut is still held after the
  median gap and half after the shortest. Two thirds of the gaps are shorter
  than its 5 s re-arm, so about half of all bursts (380 of 788; a station's
  first burst always arms) start with no onset overshoot at all. Under that
  preset the release and the re-arm time do shape the result.

Levelling is not only "every mode at the set power". On a signal with rare
high peaks the loop rides those peaks: the gain recovers between them, so
the average power rises with the drive. Measured 2026-12-15 on Gaussian band
noise (150-2900 Hz, synthetic, ten different 20 s signals, the hottest sample
of each set the given number of dB over the threshold; median, with the range
over the ten). A modem that limits its own peaks will move less:

| Drive over threshold | Release | Mean cut (dB) | Gain spread, 5th to 95th percentile (dB) | Average power against a fixed gain with the same peak (dB) | Not a scaled copy of the input (dB) |
|---|---|---|---|---|---|
| 1.5 dB | 750 ms | 0.31 (0.09 to 0.46) | 0.84 (0.52 to 1.03) | +1.2 (+1.0 to +1.4) | -30 (-32 to -29) |
| 3 dB | 100 ms | 0.55 (0.27 to 0.75) | 1.35 (0.87 to 1.54) | +2.5 (+2.3 to +2.7) | -26 (-29 to -25) |
| 3 dB | 750 ms | 1.25 (0.77 to 1.50) | 1.50 (1.24 to 1.82) | +1.8 (+1.5 to +2.2) | -26 (-27 to -24) |
| 3 dB | 1700 ms | 1.52 (1.00 to 1.77) | 1.41 (1.12 to 1.91) | +1.5 (+1.2 to +2.0) | -26 (-28 to -24) |
| 6 dB | 750 ms | 3.73 (3.15 to 4.03) | 1.96 (1.75 to 2.28) | +2.3 (+2.0 to +2.9) | -23 (-24 to -22) |

The spread between signals is about as large as the difference between the
750 ms and 1700 ms rows, so the table shows the size of the effect and its
direction with drive, not a ranking of release times.

So with the loop on, the drive depth changes how much average power a
high-PAPR waveform puts on the channel, and it adds a slow gain wander of
one to two dB. The last column is that wander plus the flattened peaks, as a
fraction of the signal; most of it is slow enough for a receiver to track.
A comparison between modems under the loop is therefore a comparison at one
stated drive depth. Each row records the sending station's mean cut
(`alc_cut_db`) and the least any station was cut (`alc_min_drive_db`; zero
or negative means the loop never cut one station, and the runner warns). The statistics carry `alc_loop`, `alc_level_db`,
`alc_drive_db`, `alc_cut_db_mean` and `alc_cut_db_max` for each station.

### 6.3 PA nonlinearity

PA saturation is modeled at the transmit side only, and is referenced to
the calibrated PEP level rather than to the int16 numeric rail, so that a
deliberate transmit-gain overdrive experiment (driving above the
calibration point) meets a modeled PA ceiling rather than a wire artifact.
This keeps a modem's PAPR-versus-average-power tradeoff expressed entirely
inside the PA model.

Two AM/AM curves are available. The default is a hard limit. The
alternative is a Rapp soft-saturation model with a
literature default sharpness parameter p = 2, and a documented sweep range
of 1.5 to 5 (the consensus range for a "typical class-AB solid-state PA");
a plain Rapp model is known to under-model AM/AM behavior at low drive
levels, so this range should be read as an honest bound on model precision
rather than a tight fit. The validation reference is measured amateur-rig
two-tone third-order intermodulation distortion (IMD3), spanning -24 to
-46 dBc below two-tone PEP across several rigs (IC-7300 -31 to -46 dBc,
FT-991 -24 to -33 dBc, K3 -27 dBc, TS-590S -29 dBc; "below PEP" is the ARRL
QST chart convention).

What the curve is applied to differs between the two chain orders, and it
is the larger of the two differences between them.

Under `legacy` the curve acts on each audio sample: y = x g(|x|). The hard
limit there is a clip at the int16 rail (`SIM_PA_VSAT` is ignored unless
`SIM_PA_P` > 0). A memoryless curve on a real waveform produces every odd
harmonic and sum product inside the audio band: for two tones, 3f1, 2f1+f2,
f1+2f2 and 3f2, at about the level of its own IMD3. A real RF power
amplifier cannot put anything there. Its harmonics are near three times the
carrier frequency, and the transmitter's output filter removes them.

Under `rig` the curve acts on the RF envelope. The audio x is the SSB
signal Re{z e^(j wc t)}, with z the analytic signal of x; the PA output in
its fundamental zone is Re{z g(|z|) e^(j wc t)}, which at audio is
Re{z g(|z|)}. This produces the difference products around the carrier
(2f1-f2, 3f1-2f2, ...) and nothing else: in the two-tone test the harmonic
and sum products are more than 80 dB below either tone. `SIM_PA_VSAT` is
honoured for both curves. The stage needs the analytic signal, which costs
delay (below).

Measured IMD3 of the envelope model, in dBc below two-tone PEP, against the
two-tone PEP relative to VSAT:

| p | PEP = VSAT - 6 dB | VSAT - 3 dB | VSAT | VSAT + 3 dB |
|---|---|---|---|---|
| 1.5 | -44.8 | -36.7 | -29.7 | -24.3 |
| 2 | -52.4 | -41.2 | -31.4 | -24.4 |
| 3 | -67.3 | -49.7 | -34.3 | -24.4 |
| 5 | -95.9 | -66.0 | -38.7 | -24.2 |

The reference level in this table is one tone's level plus 6.02 dB (the
two-tone PEP of the undistorted pair, the ARRL chart convention). Measured
against the compressed output's own PEP instead, the figures at and above
VSAT are 0.5 to 1 dB less negative.

At p = 2 the measured rigs' -24 to -46 dBc at rated power corresponds to a
rated PEP between about 4 dB under and 3 dB over VSAT. So `SIM_PA_VSAT` is
best read as "rated PEP, give or take 3 dB", and a study that depends on the
exact figure should sweep it. The table is a property of the model, not a
fit to any rig.

The product z g(|z|) is not itself an analytic signal. Difference products
that land below the suppressed carrier (2f1-f2 is negative whenever f2 > 2
f1) are splatter in the opposite sideband: real, transmitted, and rejected
by the far receiver's sideband filter. Taking the plain real part folds
them back into the passband, which overstates in-band distortion power.
By how much depends on the waveform's bandwidth, the curve, and the backoff
(measured on noise-like signals, ten seeds of 10 s each; backoff is the
ceiling over the signal's rms envelope):

| Signal band | Curve | 3 dB backoff | 5 dB | 8 dB |
|---|---|---|---|---|
| 150-2900 Hz | hard | +0.8 dB | +0.8 to +1.0 dB | +0.9 to +2.2 dB |
| 150-2900 Hz | Rapp p=2 | +0.7 dB | +0.7 to +0.8 dB | +0.7 to +0.8 dB |
| 500-2500 Hz | hard | +0.2 dB | +0.2 to +0.4 dB | -0.1 to +1.1 dB |
| 500-2500 Hz | Rapp p=2 | +0.1 to +0.2 dB | +0.1 to +0.2 dB | +0.1 to +0.2 dB |

(Distortion is counted inside the signal's own band. A hard limit at 8 dB
backoff clips a handful of peaks in 10 s, so there is little distortion to
measure and the figure moves by more than 1 dB from seed to seed.)

A wide waveform is charged more than a narrow one, so the fold is a bias
between the things being compared, not a constant. The stage therefore
hands on only the wanted sideband of the PA's distortion
(`SIM_PA_SIDEBAND=ssb`, the default). `SIM_PA_SIDEBAND=fold` gives the
plain real part, for comparison with instruments that fold (codec2 `ch
--clip` does).

Two consequences of working on the envelope, both easy to trip over:

- The PA bounds the RF envelope at VSAT. It does not bound the audio
  samples. The transmitted audio is one sideband of the RF waveform, and
  with the opposite sideband's splatter removed its own peaks can exceed
  VSAT by a dB or two under heavy overdrive. The `rig` chain therefore has
  no int16 clip on the transmit side: the signal is carried in float to the
  channel, as a fade-up is, and the receive pad and rail guard remain the
  only int16 boundary.
- The peak that matters for PEP is the RF envelope peak, which the stage
  reports directly. Under `rig` the TX statistics use it, and clip fraction
  counts envelope samples over VSAT.
- A burst that starts or stops abruptly has an envelope spike at its edge,
  as it does on a real SSB transmitter: the envelope of a step is not the
  step. Measured through the default filter over twelve starting phases, a
  single tone keyed on at full amplitude peaks above its steady level at the
  edge by 0.1 to 0.4 dB at 2500 Hz, 0.4 to 1.2 dB at 800-1000 Hz, 1.0 to
  3.5 dB at 300 Hz and 1.1 to 4.8 dB at 200 Hz: largest near the low band
  edge. A 16-carrier burst shows no edge excess over its own mid-burst
  peaks. Under `rig` that spike is
  part of the modem's PEP, so a hard-keyed constant-envelope modem
  calibrates to a lower drive than under `legacy`, by up to that amount.
  That is the realistic result, and it is a difference between modems that
  the legacy chain does not show.

Delay. The analytic signal comes from an FIR Hilbert transformer whose
length sets how close to the band edges it stays accurate. The data
passband starts at 150 Hz, which needs 511 taps at 48 kHz (within 0.06 dB
from 150 Hz up at either cable rate; the 255 taps the legacy fade stage uses are 2.7 dB down
there). The length scales with the cable rate, so the delay is 5.3 ms at
any rate. The wanted-sideband projection needs a second transformer of the
same length, for 10.6 ms in total (5.3 ms with `fold`). A shorter second
transformer was tried and rejected: it read the distortion landing in
150-175 Hz 0.7 to 0.9 dB low.

The length follows the TX filter, because a filter that starts higher
leaves a wider guard band and a transformer's transition width goes as one
over its length. What counts is the narrower of the two guard bands, the
low edge or the distance from the high edge to half the cable rate; the
length scales as 150 Hz over that, between 150 and 300 Hz:

| TX filter | Taps at 48 kHz (8 kHz) | PA delay at 48 kHz (8 kHz) | with `fold` |
|---|---|---|---|
| `data`, 150-2900 Hz (default) | 511 (85) | 10.6 (10.5) ms | 5.3 (5.3) ms |
| `default` 300-2700 Hz, `narrow` 300-2400 Hz | 255 (43) | 5.3 (5.3) ms | 2.7 (2.6) ms |
| custom, 200-2800 Hz | 383 (63) | 8.0 (7.8) ms | 4.0 (3.9) ms |
| none, or a low edge under 150 Hz | 511 (85) | 10.6 (10.5) ms | 5.3 (5.3) ms |

The shorter transformer costs no accuracy. Streaming stage against an FFT
reference, distortion compared per sub-band after the receive filter
(Butterworth order 6 and 2, hard limit and Rapp, both cable rates): a
300-2700 Hz signal with 255 taps agrees within 0.03 dB in every sub-band,
as a 150-2900 Hz signal does with 511. Half of that again (127 taps) reads
1.3 to 1.8 dB low in the first 100 Hz above the edge, which is why the
scaling stops at 300 Hz.
The run banner and the statistics (`pa_delay_ms`) record the delay in
force.

VOX keying follows the delayed signal. A PTT edge is not
delayed, so the hang tail (`SIM_HANG_MS`, at least one block) is what
carries the end of each burst, the last 10.6 ms of it with the data filter.
The hang has to cover the PA delay, the TX filter's ringing (allowed as
2500/f_low ms: 17 ms from 150 Hz, 8 ms from 300 Hz), the part of the link
delay beyond whole blocks (the gate follows only the whole blocks), and a
fade's longest path delay. That is 30 ms for the data filter at the
shipped 3 ms link delay, against a default hang of 80 ms, and the simulator
warns at startup when the hang is shorter than the sum. A single 21 ms
block of hang is not enough with the data filter: at a 15 ms link delay it
cuts the last 5 ms of every burst. With the data filter and no fade an ARQ round
trip is about 21 ms longer under `rig` than under `legacy`; Section 6.4
gives the other cases.

The same delay changes what the key-settle gate removes. With PTT keying
and the default `SIM_TR_KEY_MS` the first block after key-up is not
delivered, in either chain. Under `rig` the signal reaches that gate later
by the PA delay, 10.6 ms with the data filter, so that much less of each
burst's head is lost (10.7 ms against 21.3 ms for a burst that starts with
its PTT). A modem whose preamble is
only just long enough will therefore do better under `rig` for a reason
that has nothing to do with the PA. When comparing the two chains on
acquisition, account for it or set `SIM_TR_KEY_MS=0`.

Two limits of the stage itself. It is accurate from the TX filter's low
edge up, and never from below 150 Hz: content
below that, or DC, is distorted as if clipped sample by sample (an
over-driven 60 Hz tone shows a third harmonic at -22 dB), so the simulator
warns at startup when `rig` runs with no TX filter or one reaching below
150 Hz (or, at an 8 kHz cable rate, above 3850 Hz, where the transformer
rolls off toward half the cable rate in the same way). And at an 8 kHz cable rate the sampled envelope misses the true
peak between samples: by about 0.1 dB on average and up to 0.4 dB (the
peak of a 2 s noise-like signal, 40 seeds, 150-2900 or 300-2700 Hz; half
that for 300-2400 Hz). That reaches the
reported peak and the calibration at `SIM_FS=8000`, not the distortion.

The BER penalty from PA nonlinearity is mild for serial-tone or PSK
waveforms (under 0.5-1 dB near saturation), but the out-of-band splatter
penalty is sharp, and multicarrier waveforms have historically needed
1.5-2 dB more backoff than serial-tone waveforms (the DERA finding that
shaped STANAG 4539's backoff requirement). PA-backoff sensitivity should
therefore be measured separately for OFDM-like waveforms versus
serial-tone-like waveforms, with occupied-bandwidth compliance treated as a
first-class output alongside goodput, not just a secondary check. For
historical context, a 1980 ANDVT study found an optimal deliberate peak
clipping level of 8.0-9.5 dB for multitone DPSK, an early data point on the
same clip-versus-backoff tradeoff.

### 6.4 Chain order

A real SSB transmitter filters the audio first (the sideband filter in the
exciter), the ALC acts on the filtered signal, and the PA amplifies last.
`SIM_TX_CHAIN=rig` runs the stages in that order (the ALC there is either
the onset overshoot or the levelling loop of Section 6.2). It is the default
since RIG_GEN 9 (2026-12-17). `SIM_TX_CHAIN=legacy` runs the ALC and the PA
first and the TX passband filter afterwards; it reproduces the output of every
earlier version byte for byte, and every corpus recorded before RIG_GEN 9
without a named chain ran it.

Change at RIG_GEN 9 (2026-12-17): a run that names no chain (`SIM_TX_CHAIN`
unset or empty) now uses `rig`. Two kinds of run keep `legacy` automatically
when no chain is named: an FM-port run (`SIM_FM_PORT=micspk` or `data9600`)
and a compliance run (`SIM_COMPLIANCE`). Naming `rig` together with either is
still refused. Sideband rows are not comparable across the boundary unless
both name the chain; the `tx_chain` column says which chain a row ran. A
campaign spec written before RIG_GEN 9 whose arm relied on an unset chain
meaning `legacy` runs `rig` on a RIG_GEN 9 tree, so such a spec must name the
chain. The runner helps in three ways. At the start of a run it prints the
chain each group of cells resolved to and why, with a warning for a cell whose
label says legacy but which runs `rig` by default. It refuses to append to a
corpus file that holds a row of another harness generation (see below), and
within a generation it warns when a file that holds only `legacy` rows is
about to get `rig` rows from a cell that names no chain. And it checks the
gain files of the chains the cells run, not of the shell's own chain, so a
spec whose cells are all FM cells or all name `legacy` needs no `rig`
calibration.

One corpus file is one harness generation (since 2026-12-21). Before it runs a
cell or writes a byte, the runner reads the `rig_gen` of every row already in
the output file and stops (exit status 1) if any row is of another generation
than the tree's, older or newer, whatever chain the rows ran and whatever
chain the run names. No setting continues such a file: a campaign resumed after the tree
moved to a new generation writes to a new file. (From 2026-12-17 until then
only one case was refused, a cell that ran `rig` by default after legacy rows
recorded before RIG_GEN 9, and naming the chain was the way past it. That put
rows of two generations in one file, which a consumer that takes one
generation per corpus then rejects.) Rows that say no generation are skipped:
a blank value (the cut-short last line of a killed campaign has none unless
it was cut after that column), and a line with more fields than the header (a
row an older runner appended onto such a line; the runner now ends the line
before the first row it appends). A missing or empty file passes, and so does
a header that has the column and no rows. A file whose
header has no `rig_gen` column, or that cannot be read, is refused. The rule
covers FM-port and compliance rows as well, although those runs are the same
instrument in generations 8 and 9: a row carries the generation of the tree
that wrote it.

A launcher that is not the runner gets one check from the simulator itself: a
station drive other than 1.0 on a chain other than `legacy` must be declared for
that chain (`SKYW_TXGAIN_CHAIN`), or the simulator exits with code 3 before it
opens any audio. A driver written before RIG_GEN 9 that exports the legacy
calibration as `TXGAIN` therefore stops on a RIG_GEN 9 tree until it names
`SIM_TX_CHAIN=legacy` or carries a `rig` calibration. `docs/EQUAL-PEP.md` has
the rule and its limits.

The legacy order is wrong in two ways that matter whenever a waveform is
driven into the PA:

1. The PA sees peaks the filter would have removed, and the filter then
   removes much of the PA's distortion. Clipping looks cheaper than it is.
2. The filter regrows the peaks the PA cut. The signal that leaves the
   transmitter exceeds the PA's ceiling, while the TX statistics, taken
   before the filter, still report the ceiling. The calibration point is
   not what is emitted.

Measured on a wideband (150-2900 Hz) noise-like signal through the default
filter, same ceiling and same drive in both chains. "Backoff" is the
ceiling over the RMS envelope of the modem's signal, before the TX filter.
Signal-to-distortion is in-band. Means of four 16-second realizations; the
S/D figures vary by about 0.3 dB between them (1.5 dB for legacy with a
hard limit at 6 dB) and the last column by about 0.5 dB.

| PA curve | Backoff | Legacy S/D | Rig S/D | Legacy emitted envelope over its reported peak |
|---|---|---|---|---|
| hard | 3 dB | 22.1 dB | 19.9 dB | +5.2 dB |
| hard | 6 dB | 33.9 dB | 31.0 dB | +3.6 dB |
| Rapp p=2 | 3 dB | 20.6 dB | 19.2 dB | +4.5 dB |
| Rapp p=2 | 6 dB | 27.2 dB | 25.4 dB | +3.1 dB |

Under `rig` the RF envelope never exceeds the ceiling, by construction, and
the reported peak is that envelope. The legacy chain understates distortion
by 1.5 to 3 dB here and lets 3 to 5 dB more peak power out than it reports.
Any result that turns on how hard a waveform can be clipped or driven
should be read under `rig`, with the two cautions that follow.

The answer depends on the TX filter's shape. The only filter modelled is a
Butterworth (order 6 by default). How much of a modem-side clip survives
the filter depends on how steep and how ringing that filter is, and real
rigs differ. As an illustration, take a 16-carrier OFDM-like waveform
(200-2825 Hz) with a modem-side envelope clip to 5 dB, and ask how much
mean power the clip buys at equal emitted PEP (means of six realizations,
which individually range about 0.4 dB either side):

| Chain / TX filter | Gain from the clip at equal PEP |
|---|---|
| legacy | +4.6 dB |
| rig, Butterworth order 4 | +1.8 dB |
| rig, Butterworth order 6 (default) | +1.5 dB |
| rig, Butterworth order 12 | +1.2 dB |
| rig, elliptic order 8 (0.1 dB ripple, 60 dB stopband) | +1.0 dB |

The legacy chain overstates the gain by about 3 dB, which is the error
`rig` removes. What remains moves by about 0.8 dB across plausible filter
shapes. The waveform and clipper here are synthetic stand-ins, not a
modem, and the elliptic filter is not selectable in the simulator
(`SIM_RIG_ORDER` is). A drive or clipping study should therefore quote a
range over filter order rather than one number.

The answer also depends on what "peak" means. The equal-PEP calibration
(Section 6.1) keys the drive to the single largest envelope sample over
its ladder of conditions. That figure depends on the data sent (0.7 dB
standard deviation across twenty different 10 s Gaussian-noise signals,
synthetic, measured 2026-12-15; Gaussian peaks are unbounded, so a modem
that limits its own peak will move less), and it does not repeat exactly
with a real modem either: 0.17 dB between two bench runs of the same noisy
rung, against 0.05 dB for the 99.99th percentile and none for the 99.9th
(EQUAL-PEP.md). A hard-keyed burst's sub-millisecond edge spike can also set it
for the whole run (the burst-edge note in Section 6.3). The statistics
record the 99.9 % and 99.99 % points of the PA-input envelope as well
(`pa_in_p999`, `pa_in_p9999`, taken after the cold-start blocks the robust
peak also skips), which moved 0.08 and 0.13 dB in the same test. The `rig`
calibration prints the gain each would give and writes only the one from
the largest sample (see the equal-PEP doc).

After the PA. The fade and the frequency offset are multiplications of the
complex (analytic) signal. Under `legacy` each forms that signal for itself,
with a 255-tap Hilbert transformer on the real samples. Under `rig` the PA
has already formed it, to do its own work, so it hands on its complex
output and the two stages multiply that; the real part is taken once, after
both. Two things change.

The delay those stages add goes away. One-way delay beyond the block
quantum and the modelled link delay:

| Cable rate | Chain | no fade | fade | fade + offset |
|---|---|---|---|---|
| 48 kHz | legacy | 0 | 2.65 ms | 5.3 ms |
| 48 kHz | rig, `data` filter | 10.6 ms | 10.6 ms | 10.6 ms |
| 48 kHz | rig, 300 Hz filter | 5.3 ms | 5.3 ms | 5.3 ms |
| 8 kHz | legacy | 0 | 15.9 ms | 31.8 ms |
| 8 kHz | rig, `data` filter | 10.5 ms | 10.5 ms | 10.5 ms |
| 8 kHz | rig, 300 Hz filter | 5.3 ms | 5.3 ms | 5.3 ms |

(The legacy transformer is 255 taps at either rate, so its delay in
milliseconds is six times longer at 8 kHz. A legacy run with an offset and
no fade has one such stage: 2.65 ms, or 15.9 ms at 8 kHz.)

The band-edge error of the legacy transformer goes away. At 48 kHz, 255
taps are 2.7 dB down at 150 Hz, which the legacy stages show as a faded
carrier that is too weak and as a frequency shift that sends part of the
carrier the wrong way. One carrier through the `poor` fade (power against
what the two taps give that carrier; the range is over realizations), and
one carrier shifted +10 Hz (the image 20 Hz below it, relative to the
shifted carrier). The `rig` columns are with the data filter:

| Carrier | Legacy faded power | Rig | Legacy shift image | Rig |
|---|---|---|---|---|
| 150 Hz | -1.1 to -1.3 dB | -0.02 dB | -16 dBc | -52 dBc |
| 200 Hz | -0.5 to -0.6 dB | 0.0 dB | -23 dBc | -63 dBc |
| 300 Hz | -0.05 dB | 0.0 dB | -46 dBc | -63 dBc |
| 500 Hz | 0.0 dB | 0.0 dB | -61 dBc | -64 dBc |

So under `legacy` at 48 kHz a waveform that uses 150-300 Hz has its lowest
carriers faded 0.5 to 1.3 dB too deep on average, and any frequency offset
puts an image of them in the passband. A waveform that starts at 500 Hz
sees neither, which makes this another bias between the things being
compared. At 8 kHz the legacy transformer is long for the rate and both
chains are clean (images at or below -50 dBc; the legacy one is the lower
there). `legacy` is left as it is because correcting it would move every
faded baseline.

Under `rig` the carried signal is accurate from the TX filter's low edge
up, not from a fixed frequency. With a 300 Hz filter the PA's transformers
are 255 taps, no better below 300 Hz than the legacy ones, and they do not
need to be: nothing is transmitted there but the filter's skirt and the
PA's own distortion products, and the receive filter removes them. The
quadrature the PA hands on, taken as the worst case of a fade gain a
quarter turn round and compared with an ideal reference after the receive
filter, is in error by -58 dB relative to the signal for the 300-2700 Hz
filter (-50 dB in the lowest 100 Hz of the passband) and by -61 dB for the
data filter (-50 dB in its lowest 50 Hz).

`hfchan --tx-chain` defaults to `rig`, which carries the signal the same way
but keeps codec2 `ch`'s order, shift then fade, where the simulator fades then
shifts. With only one of the two stages on, the front-ends agree sample for
sample. With both, the second tap's phase differs by 2 pi times offset times
path delay (0.13 rad at 10 Hz and 2 ms). `--tx-chain legacy` gives the older
behaviour (no TX filter, PA on samples); use it when comparing hfchan sample
for sample against its input or against codec2 `ch`.

The exception is `SIM_PA_SIDEBAND=fold`. A folded signal is not analytic, so
there is nothing to hand on: the fade and the offset run their own
transformers on it, with the legacy delay and band-edge figures.

`rig` is refused together with the FM port (whose audio path takes the TX
filter slot) and with the App E compliance mode (which has no radio
filters); with no chain named, both kinds of run use `legacy`. `rig` also
requires 0 < `SIM_PA_VSAT` <= 32767: full scale is the PEP reference the
receive pad and the interference budget are sized against. With the passband filter turned off it runs as ALC then PA, with
the low-frequency warning described in Section 6.3.
The run banner, the per-direction statistics file, and the `tx_chain`
corpus column all record which chain ran.

## 7. The receive chain

### 7.1 Passband filter

A receive bandpass filter models the receiver's SSB passband ahead of
demodulation. It is on by default with the same band as the transmit
filter (`SIM_RIG_BPF=data`, 150-2900 Hz) and can be turned off.

### 7.2 AGC

The default receive chain runs without AGC. This is a field-confirmed
choice, not just a modeling preference: Furman and Nieto's HF
channel-simulator requirements paper (Harris/HFIA) states directly that "no
simulated radio filters or AGC should be used" in a channel simulator, and
identifies AGC in the loop as a documented source of inter-simulator
measurement variance. F.1487 itself treats level/gain control as an
external system effect outside the channel model. Practitioner convention
for narrowband ARQ agrees (ARDOP's documentation recommends AGC off, manual
RF gain). The RX level pad (Section 7.3) provides the level-management
function AGC would otherwise serve, without AGC's side effects.

AGC is available as an opt-in receiver-emulation stage with two
literature-anchored presets: `agc=data`, 10 ms attack / 25 ms release (the
MIL-STD-188-141C data-service requirement), and `agc=voice`, 30 ms attack /
800-1200 ms release (141C non-data timing). Notably, MIL-STD-188-110B
Appendix C actually recommends the slower voice-style timing for its own
QAM data waveform, because fast AGC pumps gain mid-burst and corrupts
amplitude-bearing constellations; that standard reserves several preamble
blocks purely for AGC settling. Amateur-rig reference points: IC-7300 SSB
time constants of 0.3/1.6/6.0 s, and PowerSDR's 2 ms attack with
50-2000 ms decay presets.

A dedicated AGC cell family is useful because burst-onset AGC pumping is a
standards-documented mechanism that specifically stresses short
synchronization preambles: after inter-burst silence, AGC gain has risen
toward the noise floor, and the first symbols of the next burst arrive
into compressed, transient gain. Modems with short preambles and modems
with longer legacy preambles are affected differently, so this is a
plausible ranking-changer between modems that no Gaussian, no-AGC cell can
reveal.

### 7.3 RX level pad

A fixed gain, -12 dB by default, is applied to signal and noise together,
immediately before the int16 cast. Because it is applied after noise
injection, it is SNR-invariant: every sigma-based noise cell and
calibration keeps its original meaning regardless of the pad setting. It
models the real practice of setting receive audio output with headroom
below ADC full scale. The default of -12 dB clears the fade stage's
measured constructive-fade-up ceiling (Section 8) with margin; a value of
0 dB restores pre-pad levels for direct comparison against older results.
Some modems' squelch behavior is sensitive to receive level; any modem that
objects to -12 dB of pad is handled with a documented per-modem exemption
(for example, a shallower pad) rather than by changing the default globally.

### 7.4 Rail guard and quantization budget

A rail guard at the final int16 cast is a pure telltale: `rail_frac` is
expected to be approximately zero after the pad, and any nonzero value is
a configuration alert rather than an expected artifact, mirroring
codec2 `ch`'s own greater-than-0.1%-output-clipping warning. Because
nothing upstream of the cast clips (Section 8), wraparound at the cast is
impossible by construction; the guard exists purely to catch a
misconfiguration.

With the pad in place, active-signal RMS sits roughly 75 dB above the
int16 quantization floor, and every noise cell in the model is
noise-dominated by orders of magnitude more headroom than that. The 16-bit
boundary at the modem interface stays both correct and realistic: real
external modems interface over a sound card and cannot reliably negotiate
a 24-bit or float32 path, so skywave does not model one.

## 8. The linear-channel property

The channel itself is linear. F.1487's model contains no nonlinearity
anywhere in the propagation path: a tapped delay line, complex-Gaussian tap
gains, summation, and additive noise. Consistent with that, nothing between
the PA model and the final int16 cast clips: the fade stage, the frequency
offset/skew stage, the noise injection, and the receive filter all operate
in float64 with no rail. The single boundary clip in the entire chain is
the int16 cast at the very end, guarded by the rail-guard telltale
(Section 7.4).

This matters because the fade stage can legitimately produce output that
exceeds 0 dBFS during a constructive fade-up. Measured across good,
moderate, and poor conditions, the worst observed excursion over a 10
minute window is about +10 dB over the mean level (P99.9 is about +8.7 dB).
Clipping the fade stage to some numeric rail, rather than letting it swing
and pulling the whole receive path down afterward, would silently distort
exactly the constructive-interference peaks a fading model exists to
produce. The RX level pad (Section 7.3) is sized to absorb that +10 dB
ceiling with margin, which is why the linear-channel property and the pad
value are a matched pair: the pad is what makes the "never clip before the
final cast" rule affordable without running out of int16 headroom.

The same principle drives where PA saturation is allowed to live (transmit
side only, referenced to calibrated PEP, Section 6.3): a nonlinearity
anywhere else in the chain would be an unmodeled artifact rather than a
deliberate, documented effect, violating the no-silent-artifacts principle
in Section 1.

## 9. Scheduled fading

Static, single-condition presets never exercise a modem's rate-adaptation
or mode-switching logic, even though every modem under test is adaptive.
Skywave supports scripted fading schedules that crossfade between presets
within a single session (for example, good to poor and back to good),
with the transition points reported as stderr ground truth so a scorer can
align modem behavior against the known schedule. This is, as far as the
available literature search turned up, not a published channel-simulator
methodology; static per-cell testing is otherwise the norm.

Under `legacy` a fading segment is later than an `off` segment by the fade
stage's Hilbert delay (2.65 ms at 48 kHz, 15.9 ms at 8 kHz), so the signal
steps in time at such a boundary and the two versions comb across the
crossfade. Under `SIM_TX_CHAIN=rig` every segment has the same delay
(Section 6.4).

## 10. Timing and frequency realism

Beyond fading and noise, the model carries several timing and frequency
effects: measured, block-quantized transmit/receive keying delays; a
default link/propagation delay calibrated from measurement (144 ms); and
configurable static frequency offset and clock-rate drift (in ppm).

Slow carrier drift is modeled as an additional, optional effect. Measured
diurnal frequency-offset magnitude is on the order of 0.1 Hz in steady
state, rising to roughly 1-2 Hz through sunrise/sunset transitions over
disturbance periods of 10-80 minutes; two independent peer-reviewed studies
agree on that magnitude, though neither publishes an exact rate in Hz per
minute or a formal test protocol. Skywave models this as a
phase-continuous frequency-offset ramp, with the magnitude taken from the
literature and the ramp duration chosen as an explicit, documented modeling
choice rather than a cited figure. This matters for long ARQ sessions that
cross a sunrise/sunset ("greyline") transition. For commercial precedent,
the RapidM RS10 hardware channel simulator ships a comparable
"time-varying Doppler offset" feature.

## 11. Fairness, seeding, and half-duplex operation

Two operational conventions apply across every cell in the model, not just
the channel physics:

- Every fading and noise realization is seeded. Paired-seed comparisons
  (the same channel realization run against two configurations) are the
  primary tool for isolating the effect of a single variable.
- The sweep runner's default seed is `1234 + 7 * rep`, shared by every
  cell in a spec per rep index. That is what makes paired-seed A/B
  automatic, and it is also a trap worth naming in a pre-registration:
  an N-rep campaign samples exactly N channel trajectories in total, not
  N per cell, and one unlucky trajectory reaches every cell's same rep
  (S1, 2026-09-10: seed 1241 carried a handshake-time fade into every
  poor cell's rep 1, and a per-cell "more than k of N" bar counted that
  one seed once per cell). A cell may opt in to `"seed_by_channel": true`,
  which adds a block offset derived from the cell's channel-shaping
  fields (sigma, fade preset or pair, attenuation, `SIM_*` env): cells at
  different conditions then draw different realizations, while arms that
  share a channel still share every seed, so pairing survives. Either
  way the seed a row ran under is in the corpus `seed` column; a scorer
  that pools reps across cells must read it rather than assume sharing.
- The chain defaults to half-duplex, push-to-talk operation, matching real
  amateur and military HF practice; full-duplex operation is available but
  should be labeled explicitly wherever it is used, since it structurally
  favors modems that can decode while their own transmitter is keyed.
- Each row records the keying of its own run: `a_bursts`, `b_bursts`
  (how often each station keyed, hang time bridged), `collisions` (episodes
  with both stations transmitting at once) and `collision_s` (their total
  seconds). They are counted from the simulator's live `[ptt]` and
  `[collision]` log lines, not from its shutdown summary, which a simulator
  stopped at teardown often never prints. Blank means keying was not logged
  (no simulator log from this run, or a full-duplex simulator).
  - A collision is judged on the raw transmit flag (the modem's PTT under
    `SIM_PTT`, the level detector under VOX), not on the hang-extended key
    the bursts are counted on. Under VOX a dip in level inside one overlap
    can split it into several episodes.
  - What the columns measure depends on the keying, and under VOX on the
    transmit chain:
    - Under `SIM_PTT` they are the overlap of the two modems' keying flags,
      not of the signals. The same keying gives the same numbers on both
      chains (one script on a real simulator, 2026-12-17). The `rig` chain's
      signal leaves about 10.6 ms later than the flag and its tail after
      unkey is not counted. A modem can still key differently on the two
      chains, because the chain changes what it hears and when.
    - Under VOX the flag follows the signal level. On the `rig` chain that
      is the delayed signal after the power amplifier, so a handover that
      `legacy` counts as clean can count as an overlap of a block. One
      scripted handover measured 1 collision of 0.043 s on `legacy` and 2 of
      0.085 s on `rig` (2026-12-17, lockstep sockets, TX filter off). Do not
      compare VOX keying columns across chains; the `tx_chain` column says
      which one a row ran.
  - An episode the simulator closed with no length is not counted. Under
    lockstep it logs one when the two flags change in the same block without
    overlapping. The real-time ALSA path logs them too: 4 of 553 bench logs
    read on 2026-12-17 hold one, and whether the two stations really
    overlapped for less than a block there is not known. Either way the row
    reads fewer than the simulator's own summary line, by one for each such
    episode.
  - On the real-time path the two directions run on two threads and an edge
    can land one block off: read `collision_s` to about one block (21 ms at
    the default `SIM_BLOCK`), and an overlap shorter than a block can go
    uncounted. The simulator's check is not locked there, so one overlap can
    be logged twice; the row pairs each start with the end after it and
    counts it once.
  - An overlap still open when the log ends counts but adds no seconds.
  - A row that needed the runner's connect retry (a status ending
    `+retry`, or `fail_connect` after both attempts) reports the keying of
    its last attempt only. The failed attempt's simulator log, if that
    attempt wrote one, is kept as `<SIM_LOG>.att0`.
  - Use the columns to separate runs before comparing them. VARA on the
    bench (2026-12-16, 170 clean-channel runs of 8 kB) needed a second
    connect request of its own, inside one run, in exactly the runs with one
    collision: those 111 runs connected in 22.5 to 22.7 s (`connect_s`), the
    other 59 in 11.0 s. (This is VARA repeating its request, not the
    runner's retry above.) Median goodput was 234 B/s in the 111 runs against 185 B/s in
    the 59, but the 59 ranged from 184 to 246 B/s. The two groups are not
    the same mix of chains: 83 of the 111 ran `rig` and 52 of the 59 ran
    `legacy`. The split holds within `legacy` alone (234 against 185 B/s).

## 12. Scope and limitations

Deliberate exclusions, and the reasoning behind each:

- PA phase distortion and memory. Both PA curves are amplitude-only (AM/AM)
  and memoryless: no AM/PM, no thermal or bias memory, no frequency
  dependence across the passband. Real class-AB amplifiers show all three,
  and plain Rapp is known to under-model low-drive AM/AM (Section 6.3).
- Adjacent-channel splatter as an output. Under `SIM_TX_CHAIN=rig` the PA's
  opposite-sideband and out-of-passband products are computed but not
  measured: there is no occupied-bandwidth or adjacent-channel-power
  figure in the statistics yet, although Section 6.3 argues it should be a
  first-class output. Under `legacy` the PA's spectrum is not physical at
  all (in-band harmonics), so no spectral figure should be taken from it.
- Band-edge accuracy of the legacy fade and frequency-offset stages at
  48 kHz. Their 255-tap Hilbert transformer is 2.7 dB down at 150 Hz, so a
  carrier there is faded 1.2 dB too deep on average and a frequency offset
  leaves its image 16 dB down (Section 6.4 has the table). It is clean from
  about 300 Hz up, at 8 kHz, and under `SIM_TX_CHAIN=rig` (except with
  `SIM_PA_SIDEBAND=fold`). Not corrected under `legacy`, because that would
  move every faded baseline.
- TX filter shape. The transmit and receive passbands are Butterworth
  filters of a chosen order. Real SSB filters (crystal, mechanical, DSP)
  are steeper and ring differently, and under `SIM_TX_CHAIN=rig` that
  changes how much of a modem-side clip survives, by several tenths of a
  dB (Section 6.4). No measured rig filter response is modelled.
- A transmit chain for the vector (FER) adapters. They have no PA or ALC
  stage at all, so `SIM_TX_CHAIN` does not apply to them.
- ALC phase effects and attack dynamics. Under `SIM_TX_CHAIN=rig` the ALC
  can run as a levelling loop (`SIM_ALC_LOOP`, Section 6.2), but it is
  amplitude-only with an instant attack: no AM/PM, no loop latency beyond
  the measured onset envelope, and none of the spectral widening that ALC
  action on a data signal is reported to cause. Its release time is measured
  for one rig. Under `legacy` the ALC is only the onset overshoot envelope,
  not a loop.
- 24-bit or float32 modem interconnect. Not modeled; int16 is the realistic
  sound-card interface real external modems actually use, and the
  quantization budget after the RX pad (Section 7.4) is already generous.
- Wideband (over 3 kHz) channel models. Out of scope; the model targets the
  2.8 kHz amateur/legal HF SSB channel, though F.1487's own validity bound
  extends to about 12 kHz should a future need arise.
- Full nonlinear ionospheric effects beyond Gaussian scatter (Doppler
  flutter, traveling ionospheric disturbances). Not modeled; the disturbed
  presets (F.1487 tail conditions, Section 4) cover the tail behavior
  currently tested for, and this is revisited only with measured evidence
  that a target path class needs more.
- Sporadic-E propagation. No preset exists, because no measured dataset was
  available from which to derive delay/Doppler parameters responsibly.
- The full ITU latitude-by-condition preset matrix. Not implemented; the
  preset set in Section 4, plus the auroral high-latitude cell, span the
  useful range for amateur HF use, and adding every published cell would be
  scope without a concrete user.
- Military numeric pass/fail acceptance thresholds (for example,
  probability-of-linking tables or formal certification gates). Not
  imported, since they are calibrated to specific waveforms and acquisition
  contexts different from the modems skywave targets. Where a methodology
  pattern from that literature is reusable, such as probability-of-linking
  as a statistic, or the calling-transmission-to-link-established
  definition of link-setup time, it is adopted; the specific pass/fail
  numbers are not.
- Multi-station, contended-channel operation (multiple simultaneous
  transmitters, collision physics, channel-access arbitration among several
  stations). Out of scope as a channel-model concern: it is a distinct
  shared-medium subsystem that would need its own design, not a channel
  knob. The co-channel interference model (Section 5.4) covers
  single-interferer QRM robustness without the full multi-station
  machinery.
