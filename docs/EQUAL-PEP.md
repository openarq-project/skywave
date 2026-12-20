# Equal-PEP drive calibration

Different modems emit different waveforms, so at the same nominal audio level they
hit the channel at different peak envelope powers (PEP). PEP is the amateur legal
transmit limit, so the fair way to compare modems is at *equal PEP* -- otherwise a
modem that simply drives harder looks better for a reason that has nothing to do
with its DSP. The channel-model doc (Section 6.1) covers why PEP, not RMS, is the
fairness axis.

skywave equalizes drive with a per-modem `TXGAIN`: a scalar the channel applies to
that modem's transmit audio before the PEP clip. Calibration writes one number per
modem to a gain file under `results/` (named per transmit chain, see "One
calibration per transmit chain" below), and `sweep_runner` applies it
automatically to every cell, so all modems in a campaign transmit at the same
PEP. A campaign run (`skywave-sweep <modem> <cells> <out>`) stops when the gain
file for a chain its cells use is missing, on either chain. The explicit ways
round that are a pinned `TXGAIN` (with `SKYW_TXGAIN_CHAIN=rig` on the rig chain),
`EQUAL_GAIN=1`, or `SKYW_ALLOW_UNCALIBRATED=1` for a deliberate smoke, which
runs at `TXGAIN=1.0`: fine for one modem, **not** a fair cross-modem comparison.

## Measuring it: `--calibrate-pep`

    skywave-sweep --calibrate-pep <modem> [target_dbfs] [payload] [timeout]

This single-run form writes a gain file only on the legacy chain
(`SIM_TX_CHAIN=legacy`, an FM-port run or a compliance run), and the example
below is such a run. On the default `rig` chain it measures, prints the gain
and writes nothing: the gain file there comes from `--calibrate-pep-stressed`
(see "One calibration per transmit chain" and "Calibrating under `rig`").

This runs the modem once on a clean channel (`SIGMA=0`) at `TXGAIN=1.0` with signal
stats on, reads its robust TX peak, and writes the `TXGAIN` that puts that peak at
the target:

    TXGAIN = 10^(target_dbfs / 20) * 32767 / robust_peak

Defaults: `target_dbfs=-1` (1 dB below the int16 full-scale rail, leaving headroom
for the constructive fade-up and noise before the rail), `payload=1500`, `timeout=70`.

    $ SIM_TX_CHAIN=legacy skywave-sweep --calibrate-pep armstrong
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

A station that never transmitted is not measured. When nothing follows the
cold-start transient the statistics have no other peak to report, so a silent
direction reads as a peak near full scale at a duty near 1e-6. A direction active
for less than 0.1 % of the run (the statistics' `duty`: samples above the
simulator's activity threshold) is printed as `silent` and left out. A
calibration in which no station transmitted in any condition fails instead of
writing a gain; under `rig` so does one with any such condition (below), while
a legacy ladder drops that condition and uses the others. (A VARA that
never started, for want of a display, produced a gain of 0.8912 this way on
three bench runs before the campaign wrapper began checking for it; a
calibration run directly through `skywave-sweep` had no check until 2026-12-16.)

## One calibration per transmit chain

The simulator has two transmit-chain orders (`SIM_TX_CHAIN`, channel-model doc
Section 6.4), and they measure the peak at different points. Under the
`legacy` chain the calibration scales a sample peak taken before the TX passband
filter. Under `rig` it scales the peak of the RF envelope at the PA input, after
the filter. The same modem therefore calibrates to a different `TXGAIN` under
each, and the two are kept in separate files:

    results/<modem>_txgain.txt        SIM_TX_CHAIN=legacy
    results/<modem>_txgain.rig.txt    rig (the default)
    results/<modem>_txgain.rig.json   the record of the rig calibration

Since RIG_GEN 9 (2026-12-17) a run that names no chain uses `rig`, except an
FM-port run or a compliance run, which keep `legacy` (channel-model doc,
Section 6.4). The calibration writes the file for the chain it ran under. Under
`rig` only the stressed ladder writes one (see "Calibrating under `rig`"
below), and no chain needs naming:

    skywave-sweep --calibrate-pep-stressed <modem>

The legacy file is written by the same command run with `SIM_TX_CHAIN=legacy`.

A launcher that calibrates before it starts a campaign should not work out for
itself which chain a spec runs or what its gain file is called. It asks the tree:

    python -m skywave.txgain_status <modem> <spec.json> [<spec.json> ...]

It prints one JSON object: for each chain the cells run, the gain file
`sweep_runner` will read, whether it is there, and what to change in the
environment to calibrate that chain. It also lists cells that cannot run as
written (an unknown chain name, `rig` named beside an FM port or a compliance
switch). It reads and starts nothing. Run it with the campaign's environment
and `BENCH_ROOT`. A tree without this command fails with "No module named
skywave.txgain_status". If it also has no `skywave.txchain`, it is older than
RIG_GEN 9 and runs `legacy` unless told otherwise. A tree that has
`skywave.txchain` but not this command runs `rig` by default and cannot report
it: a launcher should refuse such a tree, not treat it as an older one. The
fields are listed at the top of `src/skywave/txgain_status.py`.

`sweep_runner` reads the file for the chain each cell runs, including a cell that
selects the chain through its spec `env` or a profile. A spec that uses `rig`
anywhere with no `rig` calibration stops at load, before any cell runs; the runner
never substitutes the legacy gain, and under `rig` a missing gain file stops
the run instead of falling back to 1.0. Each corpus row records its chain in the
`tx_chain` column. The calibration command reads the shell's environment, not a
spec's: to calibrate a chain the shell does not resolve to, name it on the
command (`SIM_TX_CHAIN=legacy skywave-sweep --calibrate-pep-stressed <modem>`).
When a gain file is missing, the runner's refusal prints the command for that
chain from the shell it was run in, including what that shell needs switched
off for the calibration (an FM port or compliance switch for `rig`, a
per-station drive for either chain).

The runner cannot check a gain it did not choose. If the caller pins `TXGAIN`
itself (a launcher that reads the calibration file and exports it, or a deliberate
drive), then under `rig` it must also set `SKYW_TXGAIN_CHAIN=rig` to say the number
is meant for that chain. Without it the run stops, because the likeliest cause is a
launcher still exporting the legacy file's gain. The declaration is checked both
ways: a gain declared for `rig` will not drive a legacy cell either, so one pinned
gain cannot serve a spec that mixes chains. This check comes before the
`EQUAL_GAIN` and `SKYW_ALLOW_UNCALIBRATED` escapes.

The same declaration covers a per-station drive: `SIM_TXGAIN_A`, `SIM_TXGAIN_B`,
or a profile's `[reverse] drive` (which is `SIM_TXGAIN_B`). These replace `TXGAIN`
for one station inside the simulator and are absolute gains, so on a `rig` cell
the run stops unless `SKYW_TXGAIN_CHAIN=rig` says the number was chosen for that
chain, and a drive set in the shell and declared for `rig` will not also drive a
legacy cell (a drive a cell sets in its own `env` is that cell's). The row's
`txgain` column still shows the calibration file's gain, not a
per-station override.

**The simulator makes the same demand, of whoever starts it.** Not every
launcher is the runner: a driver that calls `bench_pipes.launch_channel_sim`
itself, or spawns the simulator its own way, never meets the checks above. So
`channel_sim` refuses too. On a chain other than `legacy`, a station drive other
than 1.0 (`TXGAIN`, `SIM_TXGAIN_A`, `SIM_TXGAIN_B`, or a profile's `[tx] drive` /
`[reverse] drive`) needs `SKYW_TXGAIN_CHAIN=<that chain>` in the simulator's
environment (`skywave-channel --skyw-txgain-chain rig`, or
`ChannelConfig(gain_chain="rig")`). Without it the simulator prints why and exits
with code 3 before it opens any audio. What this covers and what it does not:

- A driver that reads `results/<modem>_txgain.txt` and exports it as `TXGAIN`
  stops, because under the default chain that number is a legacy calibration.
  To keep such a driver on the instrument it was written for, give it
  `SIM_TX_CHAIN=legacy`; to run it on `rig`, calibrate `rig` and declare it.
- A drive of exactly 1.0 needs no declaration. It is what a bare simulator and
  the calibration itself use, and it claims no calibration. A driver that
  exports no gain at all therefore still runs, uncalibrated, on the default
  chain: the simulator cannot tell that from a deliberate unity drive. The
  row's `tx_chain` and `rig_gen` are what record it.
- `legacy` takes any drive with no declaration, as it always did, and ignores
  a declaration made for another chain. The simulator's rule is one-way; the
  runner's is two-way because the runner sees a whole spec.
- The runner declares for the cells whose drive it validated: it puts
  `SKYW_TXGAIN_CHAIN` in a rig cell's environment, and takes any declaration
  out of a legacy cell's. A run through `skywave-sweep` then meets this refusal
  in two cases only, both worth stopping on. One: the runner and the simulator
  disagree about the chain (an adapter's own environment made the simulator
  run `rig` for a cell the runner drove with the legacy gain). Two: an adapter
  registry entry sets a drive in its `extra_env`, which is applied after the
  runner's checks; the runner does not vouch for that number, so the entry
  must carry `SKYW_TXGAIN_CHAIN` beside it (in the entry: a declaration in the
  shell does not cover it, and the runner prints a line saying so). An entry
  key that is empty or 1.0 is not a drive of the entry's own, so the runner
  still declares for the cell. The runner never loads the
  simulator module into its own process, so its shell is not judged by this
  rule: a pinned `TXGAIN` with every cell on `legacy` runs as before.
- `bench_pipes.launch_channel_sim` turns that exit into a stop of its caller:
  it prints `SIM_CONFIG FAIL:` with the simulator's message and exits 3, where
  it used to return the dead channel and let the stations fail to connect. An
  adapter started by the runner therefore stops the run with no row, like any
  other configuration refusal. A driver with its own spawn finds the message in
  the simulator's log.
- A drive that comes from a `SIM_PROFILE` is named as the profile's in the
  message. Declare it, or switch it off with an empty value for the variable
  (`TXGAIN=`, `SIM_TXGAIN_B=`), or edit the profile.
- `hfchan` checks the profile route only. A profile's `[tx] drive` (which
  `hfchan --profile` reads as its `--gain`) other than 1 runs on the `rig` chain
  only with `--drive-chain rig`; without it `hfchan` exits with a message
  naming the ways out, so a profile the simulator refuses is refused there too.
  A `--gain` typed on the command line is NOT checked, on either chain:
  `hfchan` is a drop-in for codec2's `ch`, `--gain` is `ch`'s own flag, and a
  typed gain is a choice made for that one file (no campaign path feeds it a
  calibration file's number). Typing `--gain` also replaces a profile's drive.

A `rig` calibration is also specific to the settings that shape the signal ahead
of the PA: the TX filter (`SIM_RIG_BPF`, `SIM_RIG_ORDER`, a custom band) and the
ALC. Under `legacy` the peak was taken before the filter, so those did not matter;
under `rig` a cell that changes them is driven differently from the calibration run
(about +0.8 dB for the `narrow` filter on an OFDM-like signal, as measured in review). The file
is keyed by chain only, so the runner cannot catch this. Each row records
`pa_drive_db`, the envelope peak that actually reached the PA input against the PA
ceiling (and `pa_in_dbfs`, the same peak against the cable's full scale), and
`clip_frac`: check them against the calibration target rather than assuming it
held. `SIM_TXGAIN_A`/`SIM_TXGAIN_B`, which override the drive per station, need
the declaration described above on a `rig` cell, and the calibration refuses to
run with one set.

Under `rig` the calibration scales the envelope peak at the PA **input**
(`pa_in_robust_peak` in the statistics), not the output peak. The output is capped
at the PA ceiling, so it reads as exactly full scale for any modem that already
reaches the ceiling at `TXGAIN=1.0`, however far over it is. With the default PA (a
hard limit at `SIM_PA_VSAT=32767`) and the default target of -1 dB, a calibrated
modem's envelope peaks then sit 1 dB under the ceiling and the PA is transparent at
the calibrated drive. With a Rapp curve (`SIM_PA_P=2`) the same drive is about 1 dB
into compression at the peaks, so the emitted peak is about 2 dB under the ceiling;
equal drive into the PA, not equal emitted PEP, is what the calibration then gives.

## Calibrating under `rig`

Three rules apply under `rig` that do not apply under `legacy` (decided
2026-12-15, from the first bench run with a real modem).

**Only the ladder writes a gain file.** Under `legacy` a modem that normalises its
own sample peak shows the same peak in every mode, and the plain run is
representative. Under `rig` the peak is the envelope after the TX filter, and that
depends on the mode. armstrong on bench4 (build `d1a1384f`, 2026-12-15):

| Ladder condition | Legacy sample peak | `rig` envelope peak |
|---|---|---|
| clean | -5.3 dBFS | -4.83 dBFS |
| noisy (sigma 7000) | -5.3 dBFS | -3.39 dBFS |
| `poor` fade | -5.3 dBFS | -3.53 dBFS |

The clean run alone would have set the gain 1.44 dB too high for the robust mode.
So under `rig` plain `--calibrate-pep` measures, prints the gain that one run would
give, writes nothing, and exits with status 2. To use a single-condition gain on
purpose, pass it as `TXGAIN` with `SKYW_TXGAIN_CHAIN=rig`.

**Every rung must measure something.** If a ladder condition leaves no transmit
statistics, the `rig` calibration fails and writes nothing. The gain is only as
good as the modes the ladder reached, and the harness cannot see modes, only
conditions. A modem whose hottest mode the ladder does not provoke is still
over-driven in a cell that does reach it; `pa_drive_db` (below) shows that per row.

**Every rung must carry data.** The simulator writes its statistics every two
seconds, so a run that only sent connect frames, was refused by a pin or
kill-budget gate, or was killed, still leaves a file. A `rig` ladder condition
whose adapter exits with anything but 0 (delivered) or 2 (connected, ran out of
time) fails the calibration, and the message names the condition and the exit
code. The record lists every run's exit code and attempts (`runs`). Legacy keeps
writing and prints a WARNING. On either chain a run that exits 1 (no connect) is
tried once more first, as a cell's connect failure is. Exit 1 is also what an
adapter returns for an uncaught error, and exit 2 also covers a link that
dropped just after connecting: the rule does not tell those apart. A calibration run also gets the hard-kill time (`SKYW_KILL_AT`)
as a cell does, so an adapter with a widened connect window refuses a kill
budget that is too short instead of being cut mid-transfer: set
`SKYW_KILL_PAD_EXTRA` for a calibration as for the cells.

**The target is measured from the PA ceiling.** The target (default -1) is dB below
`SIM_PA_VSAT`, the level the PA limits the envelope at, as the simulator reports
it. At the default ceiling of 32767 this is the same number as before. Each row's
`pa_drive_db` column is the envelope peak that reached the PA input, against the
ceiling that cell ran: -1.00 is a cell on the default target, 0.00 is the ceiling,
and above 0 the PA is limiting. The gain is not rescaled per cell, so a spec that
lowers `SIM_PA_VSAT` on a fixed gain drives the PA harder, and the column says by
how much.

### The record, and the choice of statistic

A `rig` calibration writes `results/<modem>_txgain.rig.json` beside the gain file.
It holds every measurement (condition, direction, peak, 99.99th and 99.9th
percentile of the envelope, PAPR), which one set the gain, the target, the ceiling,
and the gain each statistic would have given. The same table is printed:

    armstrong: max pa_in_peak=22173 (-3.4 dB re PA VSAT=32767) from [sigma=7000 fade=off] .11, ...
      each statistic, as its maximum over the ladder:
        max sample            22173   -3.39 dB re VSAT  TXGAIN=1.3171  (written)
        99.99th percentile    20321   -4.15 dB re VSAT  TXGAIN=1.4371  (+0.76 dB hotter, not written)
        99.9th percentile     19184   -4.65 dB re VSAT  TXGAIN=1.5223  (+1.26 dB hotter, not written)

The gain written is always the one from the largest envelope sample, which is the
only statistic that guarantees no measured mode exceeds the target. That sample is
one sample, with two consequences:

- A hard-keyed burst's edge spike can set it (channel-model doc, Section 6.3).
- It depends on the data sent. Across twenty different 10 s Gaussian-noise signals
  (300-2700 Hz, synthetic, measured 2026-12-15) the largest sample had a standard
  deviation of 0.7 dB, against 0.13 dB for the 99.99th percentile and 0.08 dB for
  the 99.9th. Gaussian peaks are unbounded, so a modem that limits its own peak
  will move less; a calibration with a different payload can still land a few
  tenths of a dB away.
- It does not repeat exactly with a real modem either. On bench4 the clean rung's
  peak has been the same in every measurement so far (nine, over two runs on
  2026-12-15), although the sessions are not sample-identical: across the seven
  plain repeats the active RMS ranged from 7110 to 7130 and the 99.99th
  percentile moved by one 0.05 dB histogram bin (the 99.9th did not move
  between like-for-like repeats). The noisy rung, which sets the ladder's gain,
  was measured twice that day with the same modem and settings: the largest
  sample moved 0.17 dB (22173 to 21741, so the gain written moved from 1.3171 to
  1.3433), the 99.99th percentile by one bin (0.05 dB), the 99.9th by none. Two
  measurements, so a first figure. The two runs used different skywave builds
  (`0e4d2cb` and `94e363f`); the simulator's output for this configuration is
  bit-identical between them on synthetic input (in process, not through the
  bench's socket transport and virtual clock), but the cause of the
  difference between the sessions is not identified, so the build is not ruled
  out by a bench measurement. The table above is the first run's.

Whether to calibrate on a percentile instead is undecided, and waits on more than
one modem having run under `rig`. The table is printed every time so that the
difference is on record for each modem.

### With the ALC loop (`SIM_ALC_LOOP`)

A fixed gain set on the hottest mode leaves the cooler modes under the target
(armstrong's clean-channel modes ran at -2.44 dB against a -1 dB target on bench4
at the first run's gain of 1.3171, and at -2.27 dB at the second run's 1.3433).
That is the station that drives its rig with no ALC action. The `rig` chain can also
model the station that drives into the ALC, with a levelling loop that holds every
transmission's envelope peak at the set power (channel-model doc, Section 6.2):

    {"sigma": 2000, "env": {"SIM_ALC_LOOP": "modern"}}

- **The calibration does not change, and one gain file serves both.** The
  calibration always runs with the loop off (it turns `SIM_ALC_LOOP` off for its
  own runs, and fails if the statistics say a loop ran anyway). The loop's drive is
  its own knob, `SIM_ALC_LOOP_DRIVE_DB` (default 3), applied on top of the
  calibrated gain. That default is provisional (owner ruling 2026-12-15): it is
  the smallest depth tested that levelled both stations of one modem, armstrong;
  2, 2.5 and 4 dB and the other modems are not measured yet. State the depth in a
  spec whose result depends on it, and read `alc_min_drive_db` (below) to see
  whether it was enough. A cell with the loop and a cell without it therefore use the
  same `TXGAIN`. The loop's threshold (`SIM_ALC_LOOP_LEVEL_DB`) defaults to -1,
  which is the default calibration target; after a calibration with another
  target, set it to that target, or loop-on and loop-off cells will peak at
  different powers.
- **Reading the rows.** With the loop on, `pa_drive_db` reads the loop's threshold
  whatever the gain: -1.00 for `ideal`, up to -0.2 for `modern` where its onset
  overshoot got through. For `legacy` it reads the onset where one got through,
  which can be above 0 (the PA limiting for the first milliseconds of a
  transmission; +3.3 dB with armstrong at 7 dB of drive), so use `clip_frac` and
  `alc_cut_db` there. `alc_cut_db` is the mean gain the loop took off while
  keyed: 0.00 means the drive never reached the threshold and the loop did
  nothing. Like every signal column, it is the data-heavy direction's.
- **Was every station levelled?** `alc_min_drive_db` answers for both directions.
  For each station that transmitted (active for at least 0.1 % of the cell, the
  calibration's own floor) it takes the deepest cut the loop made, or, if the
  loop never cut, that station's peak against the threshold; the column is the
  smaller of the two. Positive means the loop cut every station, the least of
  them by that much at its deepest. Zero or negative means the loop never cut
  one station: it ran at fixed gain, its peak that far under the threshold, so
  the two directions were not levelled alike and the cell's drive depth is too
  small for that station's waveform. `modern` and `legacy` let the first
  milliseconds of a transmission through above the threshold (0.8 and 7 dB); a
  station that went over only inside that allowance was not cut either, and
  reads 0.00. The runner prints a WARNING naming the station's statistics file
  (`<log>.npstats.11` / `.22`) in both cases, and `hfchan` prints the same
  finding with its statistics. A small positive value can be a single peak, or
  the decaying remainder of a cut made on a start-up transient before the
  statistics begin, so read anything within a few tenths of 0 as marginal.
- **A cell reads only its own statistics.** The runner removes the cell's
  statistics files before each attempt. Before 2026-12-15 a cell whose simulator
  wrote none showed whatever an earlier run, the attempt before a retry, or
  (under `NP_STATS_DIR`) another cell had left at the same path. Now such a row
  has `act_rms` 0.0, blank `tx_chain`, `peak_dbfs`, `papr_db` and drive columns,
  and `snr3k` / `snr2k7` at their nominal figures (from the noise setting and an
  assumed signal level, not a measurement): treat `act_rms` 0.0 as "no signal
  statistics for this row".
- **It is not equal average power.** The loop holds the peak. On a waveform with
  rare high peaks it rides them, and the average power rises with the drive depth
  (about +1.8 dB at 3 dB of drive on synthetic Gaussian noise; channel-model doc,
  Section 6.2).
  Compare modems under the loop at one stated drive depth, and do not mix loop-on
  and loop-off rows in one comparison.

**Measured with a real modem** (armstrong, bench4, 2026-12-15; five 4096-byte
sessions per cell on a clean channel, in noise and on the `poor` fade; the harvest
is `txchain-alc-2026-12-run` in the bakeoff reviews). One modem, a hard-limiting
PA, short sessions: a first reading, not a characterisation.

- **A fixed gain does not hold one peak.** With the loop off (gain 1.3433 from
  this run's own ladder) the sender's PA drive
  read -2.27 dB on the clean channel and about -1.1 dB in noise, and the
  acknowledging station -2.67 dB. One fading session of fifteen fell back to
  modes the calibration ladder never elicits and peaked at -0.05 dB on both
  stations, 0.95 dB over the target.
- **Drive depth decides whether every station is levelled.** At 1.5 dB the
  acknowledging station stayed under the threshold in 14 sessions of 15 (peak
  -1.17 dB, no cut). At 3 dB and at 6 dB every station of every session sat on
  the threshold. From the fixed-gain peaks, this modem needs at least 1.7 dB.
  The rows of that run could not show it, because they carry the sender's
  figures only; `alc_min_drive_db` was added for that. Computed from the run's
  statistics files it reads -0.17 in those 14 sessions, about +1.3 at 3 dB
  (`ideal` and `modern`), +4.33 at 6 dB and +5.3 for `legacy` at 7 dB.
- **Drive depth is average power.** Against the loop-off rows at the same
  `TXGAIN` (clean / noise / fade): +1.45 / +0.94 / +1.45 dB at 1.5 dB of drive,
  +2.21 / +1.21 / +2.23 dB at 3 dB, +2.61 / +1.43 / +2.63 dB at 6 dB. The mean
  cut was 0.4 to 1.9 dB at 3 dB and 2.4 to 4.7 dB at 6 dB.
- **And it moved outcomes on the marginal seeds.** With the seeds paired across
  the arms, the sessions that reached a faster mode in noise, or avoided the
  slow fallback on the fade, were the ones with more average power. Five short
  sessions per cell show the direction, not the size.

## Scope: which modes it measures

The default clean run only exercises the modes the rate controller reaches on a clean
channel -- the connect/handshake mode plus the fastest data mode it climbs to during the
transfer. It does **not** drive the modem down its whole mode ladder, so a slower, more
robust mode the modem only uses under noise or fading is never transmitted; if that mode
has a *higher* peak it is not captured, and the modem could exceed the target PEP when it
drops to it. If a modem scales every waveform to a common peak -- as HF modems targeting
the PEP limit usually do -- one clean run is representative and this does not matter;
otherwise it can.

To key the gain to the peak across the modem's whole mode set, use the stressed variant
(under `rig` it is the only variant that writes a gain file):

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
- Under `legacy` the target is referenced to the int16 full-scale rail; under `rig`
  to the PA ceiling (`SIM_PA_VSAT`, the same level by default). Do not retarget it
  casually: it rescales the SNR meaning of every noise level already in use
  (channel-model doc, Section 6.1).
- The two chains do not put the same average power on the channel at one noise
  level. On bench4 (2026-12-15) armstrong's `rig` rows carried 1.9 dB less average
  power than its `legacy` rows and read 2 dB lower `snr3k`, because the `rig` gain
  is set by the envelope peak of its hottest mode. Compare modems within one chain.
- The in-process reference adapter (`loopback`) has no real transmit chain, so there
  is nothing to calibrate -- `--calibrate-pep` only applies to modems that put audio
  through the channel.
