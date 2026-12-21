"""Harness generation stamp.

RIG_GEN versions the measurement harness (the channel model, transport, and drivers), so
every result row can record the harness generation it ran on. Bump it on any change to
channel semantics, keying/PTT relay behavior, scoring, or calibration, so a corpus can be
tied to the harness that produced it.

Gen 8 (2026-07-28): default Doppler-shaping filter flipped codec2 -> milstd
(MIL-STD-188-110C App E time-domain Gaussian taps; realized 2-sigma spread ==
nominal within 0.5% at 0.1-30 Hz, full-dwell-qualified on all named presets).
The gen<=7 realization is frozen as SIM_FADE_FILTER=codec2-2016 — exact byte
reproduction of a pre-gen-8 fading cell additionally needs SIM_FADE_DUR_S=1200
(the old default; the dur feeds the sequential noise-draw layout and the
realization-level hf_gain, verified hash-identical vs gen-7 with both set).
Its measured
realized/nominal spread was SPREAD-DEPENDENT: 6.03x @0.1 Hz, 1.33x @0.5,
0.91x @1, 0.79x @>=2 Hz — so gen<=7 "good" cells faded ~6x faster than
labeled and fast cells ~21% slower. Fading rows are NOT comparable across
this boundary; filter corpora on rig_gen (the fade_filter banner tag names
the convention per cell). Also in gen 8: SIM_FADE_DUR_S default 1200->3600 s
(only previously-WRAPPED tails change), SIM_COMPLIANCE reference-channel
switch, snr2k7 column, Otnes/flat presets.

Gen 9 (2026-12-17): the default transmit chain is `rig` (TX rig filter -> ALC ->
PA on the RF envelope, the order of a real SSB transmitter). Until gen 8 an unset
SIM_TX_CHAIN meant `legacy` (PA on audio samples, then the filter). FM-port runs
(SIM_FM_PORT) and compliance runs (SIM_COMPLIANCE) keep `legacy` and are the same
instrument as in gen 8. No signal path is new: an unset sideband run gives the
bytes SIM_TX_CHAIN=rig gave in gen 8, and SIM_TX_CHAIN=legacy gives the bytes an
unset run gave (pinned in tests/test_default_chain.py). What changes for a
sideband corpus that names no chain: the PA acts on the RF envelope after the TX
filter, the signal arrives later by the PA's delay (10.6 ms with the default `data`
TX filter, 5.3 ms with a filter that starts at 300 Hz), the peak statistics are the
RF envelope peak, and the drive comes from its own calibration file
(results/<modem>_txgain.rig.txt; a missing one stops the run). Sideband rows are
NOT comparable across this boundary unless both name the chain: filter on the
`tx_chain` column, which every row since the knob existed carries, not on rig_gen
alone. A spec written before gen 9 whose arm relied on "unset = legacy" runs rig
on a gen-9 tree: name the chain in such a spec.

One corpus file, one generation (2026-12-21): sweep_runner refuses to append
to a corpus file that holds a row of another RIG_GEN, older or newer, whatever
chain is named. So a bump of RIG_GEN ends every existing corpus file: a
campaign resumed after it writes to new files. This holds for FM-port and
compliance rows too: they are the same instrument in gen 8 and gen 9, and
their rows still carry the generation of the tree that wrote them.
"""
RIG_GEN = 9
