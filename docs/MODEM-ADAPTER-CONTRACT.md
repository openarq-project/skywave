# Modem-adapter contract for the skywave harness

*Reference implementation: `skywave/modem_adapter.py` (base class),
`skywave/adapters/example.py` (runnable template), `tests/test_modem_adapter.py`
(contract tests).*

This is the Device-Under-Test contract: what a modem adapter receives from the harness,
what it must do, and what it must emit. An adapter that honors it plugs into the whole
existing stack — the shared half-duplex `channel_sim`, the transports, `sweep_runner`'s
campaign loop, and the A/B drivers — by implementing four hooks. It is how another modem
project runs its modem on this bench without adopting anything else.

The contract distills what a modem adapter has to do in common. The base emits the exact
stdout line `sweep_runner` parses, so an adapter written on it is a drop-in for the
campaign loop.

## 1. Input

Invoked as `<adapter> [payload_bytes] [timeout_s]`, configured through the environment.
`AdapterConfig.from_env()` parses all of it once into a dataclass — the single documented
input surface (grow *that*, not ad-hoc `os.environ.get` calls in adapter code).

| Source | Key | Meaning | Default |
|---|---|---|---|
| argv[0] | `payload_bytes` | bytes to transfer A→B | 4096 |
| argv[1] | `timeout_s` | transfer deadline (excludes connect) | 120 |
| env | `SIGMA` | AWGN std, int16 LSBs (0 = clean); passed through to `channel_sim` | 0 |
| env | `TXGAIN` | equal-PEP drive (`results/<modem>_txgain.rig.txt`; `_txgain.txt` under `SIM_TX_CHAIN=legacy` and for FM-port runs) | from the gain file; `skywave-sweep` stops without it (1.0 only with `EQUAL_GAIN=1` or `SKYW_ALLOW_UNCALIBRATED=1`) |
| env | `SEED` | RNG seed; the framework varies it per rep | 1234 |
| env | `NP_STATS` | signal-stats sidecar prefix `channel_sim` writes (feeds per-row snr3k) | "" |
| env | `SIM_HALF_DUPLEX` | 1 = HD keying in the channel | 0 |
| env | `SIM_PTT` | 1 = gate the channel on **real** host PTT (relay each modem's PTT line) | 0 |
| env | `SIM_WATTERSON` | fade preset name (`off`, `poor`, `nvis`, ...) | off |
| env | `SIM_*` | any other channel knob — passed through untouched to `channel_sim` | — |
| env | `<MODEM>_BIN` | adapter's own binary path override (e.g. `MERCURY_BIN`) | — |

## 2. Lifecycle

`ModemAdapter.run()` is the template method. `[hook]` = a method the adapter implements.

```
  preclean_patterns()  ── pkill stale procs (MUST NOT match own cmdline: self-kill trap)
  launch_channel()     ── shared channel_sim via bench_pipes (override→no-op if persistent)
  [start_stations]     ── launch the two modem instances wired to the transport
  [wait_ready]         ── poll both control endpoints until up  ── fail → NOCONN, exit 1
  [link_connect]       ── native ARQ handshake (+retries); relay PTT via on_line()
                          fail → NOCONN, exit 1
  make_payload()       ── incompressible, seed-deterministic bytes
  [transfer]           ── send A→B, read until len(payload) or deadline; pump on_line()
  emit result          ── RESULT: line  +  RESULT_JSON line
  teardown_stations() / teardown_channel()   (always, in finally)
```

## 3. Hooks

**Required** (abstract): `start_stations`, `wait_ready`, `link_connect`, `transfer`.

**Optional** (sensible defaults): `preclean_patterns` (→ `[]`), `launch_channel` (→ shared
`bench_pipes.launch_channel_sim`; override to no-op for VARA-style persistent channels;
it exits 3 with a `SIM_CONFIG FAIL:` line if the simulator refuses its configuration
with code 3, e.g. a drive not declared for the transmit chain, see EQUAL-PEP.md),
`teardown_stations` (→ SIGTERM every launched station), `scan_telemetry` (→ pull
bitrate/SN into `self.modes`/`self.snrs`), `make_payload` (→ seeded incompressible).

Call `self.on_line(station, line)` for **every** control line read from a station: it
relays PTT to the channel (`bench_pipes.fwd_ptt`) and scans telemetry. `station` is
`"A"` or `"B"` (A = answerer, B = caller/sender, matching every adapter in the tree).

Call `self.progress(bytes_delivered_so_far)` from inside `transfer`'s pump — at the top
of the select/poll loop, i.e. at **every point the transfer can wait**, not only where
bytes arrive. It rate-limits itself to `SKYW_PROGRESS_S` and is a no-op when that is
unset (the default), so the call costs nothing when ticks are off. Missing it does not
fail anything loudly; it silently produces a modem with no delivery curve, which is how
`modem73` shipped without one. A modem whose only in-flight signal is a peer-reported
count (FreeDATA) passes that count — the curve wants the best available estimate, not
only locally-held bytes.

## 4. Output

**Framework-compatible line** — `sweep_runner.run_cell()` finds `RESULT`, then within 400
chars applies these regexes (do not reorder/rename the tokens casually):

```
RESULT: <got>/<total> B in <secs>s intact=<bool> goodput=<B/s> B/s | peak_bitrate=<bps>bps | SN_med=<dB> | connect=<secs>s
        └RES_BYTES┘        └RES_IN┘ └─RES_INTACT─┘ └───RES_GP───┘      └──RES_PEAK──┘        └RES_SN┘     └─RES_CONN──┘
```

`AdapterResult.result_line()` produces exactly this. Tokens are append-only; `connect=`
(wall-clock spent in `link_connect`, timed by the base class) was appended 2026-07-21 and
feeds the corpus `connect_s` column — `-1.0` (unmeasured, from a pre-`connect_s` adapter)
deliberately fails the RES_CONN parse and leaves the column blank. Classification
(sweep_runner): `got≥total and intact` → **ok**; `got>0` → **partial**; else → **fail**.
A connect failure prints the **`NOCONN`** token (via `fail_connect()`) and writes no
RESULT → **fail_connect** (sweep_runner retries it once). Before the retry the runner
keeps what the failed attempt wrote, as `<path>.att0` beside each file: the row log,
the simulator log and the two statistics files (a simulator log the attempt did not
write is left alone). A kept file stays until a later run retries on the same path and
writes that file again: a later run of the same cell, or a later cell sharing an exported
`SIM_LOG` or `NP_STATS_DIR`. So an `.att0` file can be older than the row log it sits
beside. The retry line in the run's output (`(connect-fail; retry 1/1; first attempt
kept as ...)`) names, by whole path, every file that retry kept, and is the record of
which `.att0` files belong to a run. The row log's first line carries `attempt=<n>`:
beside a row log that says `attempt=0` there was no retry, and any `.att0` file is an
earlier run's.

**Delivery curve** (optional, off unless `SKYW_PROGRESS_S` is set) — `self.progress()`
emits `PROGRESS t=<s> bytes=<n>`, one per cadence interval plus a terminal tick pinned at
the true end of transfer. `t` is the adapter's `bench_time()` axis, the same one the
RESULT line's `in <secs>s` is measured on, so on a virtual-clock transport it is signal
time and NOT the wall clock. Ticks fire on cadence even when the byte count has not
moved — a flatline is the signal, so silence must mean the process died. sweep_runner
parses these into a `.progress.csv` sidecar and the `progress_log`/`stall_s` columns.

**Structured forward contract** — `RESULT_JSON {…}`, schema `modem-adapter-result/1`:
`{schema, got, total, seconds, intact, goodput, peak_bitrate, sn_med, connect_s}`.
Downstream tooling should prefer this; the RESULT line stays for the current parser.

**Exit code**: `0` intact delivery · `2` partial/failed transfer · `1` connect failure ·
`3` configuration error. Exit 3 means the adapter refused to run (a modem pin that does
not match, a hard kill too short for the connect window, a knob it cannot honour). It
prints one line carrying `FAIL:` or `KILL_BUDGET_SHORT`; on a sweep cell sweep_runner
quotes that line, writes no row and stops the run. Any other way of dying on a bad
setting (a bare exception, exit 1) is scored as a `fail` or `fail_connect` row and the
run carries on, so a refusal must use exit 3. A connect-window knob
(`SKYW_<MODEM>_ATTEMPT_S`, `_ATTEMPTS`) that cannot be read or is out of range is
refused this way, with a `<MODEM>_CONNECT_WINDOW FAIL:` line. `run_adapter` also turns
any `ValueError` raised while it parses the config or constructs your adapter into a
`<MODEM>_CONFIG FAIL:` line and exit 3, and a pin violation or unresolvable provenance
raised there into `FAIL:` and exit 3. So a knob your `__init__` reads with `float()` or
`int()` is refused with nothing more, though the bare error text does not name the knob:
catch it and raise a `ValueError` that does. Raise `ValueError`, not another type, for a
value that is readable but not allowed; an exception of any other type out of `__init__`
(apart from the pin gate's own, above) still exits 1. An adapter that reads a setting
later, inside `run()`, must refuse it itself
(print the `FAIL:` line, `raise SystemExit(3)`).

## 5. Adding your modem

1. `class MyAdapter(ModemAdapter):` with `name` and the four required hooks. Copy
   `skywave/adapters/example.py` and replace each fake hook with the real thing
   (subprocess launch, control-protocol connect, native handshake, data transfer). See
   `skywave/adapters/mercury.py` for a concrete external-modem shape (a TCP TNC protocol).
2. `if __name__ == "__main__": sys.exit(run_adapter(MyAdapter))`.
3. Register it **without editing the framework**: drop an `adapters.json` in the
   repository root (or point `$BENCH_ADAPTERS` at one) with
   `{"mymodem": {"script": "my_arq_pipe.py", "kill_pad": N, "extra_env": {...}}}`. A
   relative `script` resolves against the registry file's own directory, so you ship the
   adapter alongside its registry. Then `skywave-sweep mymodem <spec.json> <out.csv>`
   drives it; an unknown name prints the known list. `BENCH_ROOT` sets the artifact/cwd root.
4. Calibrate its drive to equal PEP: `skywave-sweep --calibrate-pep-stressed <mymodem>`
   writes `results/<mymodem>_txgain.rig.txt`, the gain file of the default `rig`
   transmit chain, applied automatically in every cross-modem campaign so all modems
   transmit at a matched peak power. See docs/EQUAL-PEP.md. A sideband run stops
   without that file. The plain `--calibrate-pep` form measures but writes no gain
   file under `rig`. Under `SIM_TX_CHAIN=legacy`, and for an FM-port run, either form
   writes `results/<mymodem>_txgain.txt`. On either chain `skywave-sweep` stops
   without the file unless `TXGAIN`, `EQUAL_GAIN=1` or `SKYW_ALLOW_UNCALIBRATED=1`
   is set.

Nothing else changes: the channel, transports, A/B drivers, and scoring are all reused.

## 6. References

- `skywave/modem_adapter.py` — base class + `AdapterConfig`/`AdapterResult`.
- `skywave/adapters/example.py` — runnable, hardware-free reference/template.
- `skywave/sweep_runner.py` — the campaign loop (input env, `RES_*` parsers, classification).
- `skywave/bench_pipes.py` — `launch_channel_sim()` + `fwd_ptt()` (the channel/PTT seam).
- `skywave/adapters/mercury.py` — a real external-modem adapter (Mercury over a TCP TNC).

## 7. Winlink-session cells (optional hook)

A spec cell with `"session": "<preset>"` (presets in `skywave/session.py`) replays a
saved Winlink session's B2F turns over ONE link instead of the one-way transfer:
the answerer sends the first turn (the CMS banner), turns strictly alternate, and
each turn waits for its writer's own `CONNECTED` line. To support it an adapter:

- implements `session_endpoints()` → `(caller_data_sock, answerer_data_sock)`, both
  open after `link_connect()` (the engine makes them non-blocking and pumps every
  control socket in `self.nm`, with partial lines in `self.buf`);
- sets `session_roles = (caller_station, answerer_station)`: the CALLER is the
  station that sends `CONNECT` (default `("B", "A")`; armstrong's A calls);
- calls `self.note_cmd(station, cmd)` for every control command it sends, so the
  session clock starts at the first `CONNECT`.

The base then emits `SESSION_JSON` (per-turn timing, stalled turn, abort reason,
in-session `DISCONNECTED` lines) and `SESSION_TIMING` (`total_s` = first CONNECT →
last turn delivered, on `bench_time()`; `connect_modem_s`; `session_s`). A session
cell fails closed (exit 3, `SESSION_KILL_BUDGET_SHORT`) when the runner's hard kill
cannot hold ready + connect + session budget + teardown; raise
`SKYW_KILL_PAD_EXTRA`. Exit 3 is an adapter's refusal to run, for any reason (this
budget, a widened connect window's, a modem pin gate): sweep_runner writes no row
for it and stops the run, naming the refusal (until 2026-12-16 it wrote a `fail`
row and went on). sweep_runner runs session cells with no stall early-out
and no connect retry. Design: openarq bakeoff `winlink-session-2026-10/DESIGN.md`.
