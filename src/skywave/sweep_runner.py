#!/usr/bin/env python3
"""Comparative sweep runner for the channel simulator.

Runs one modem across a list of cells (a JSON spec), driving the modem's adapter through
the shared half-duplex channel, and appends one CSV row per (cell, rep) incrementally so
partial progress survives a crash or kill. Modems share the transport (aloop cards / TNC
ports), so run one modem at a time.

The channel is held fixed across modems for a fair comparison: half-duplex + PTT, with
SNR (SIGMA) and fading (SIM_WATTERSON) swept and SEED varied per rep (independent noise
and fade realizations). A per-modem level calibration equalizes drive across modems,
one file per transmit chain: results/<modem>_txgain.rig.txt for the rig chain (the
default for a sideband run) and results/<modem>_txgain.txt for the legacy chain (FM-port
and compliance runs, and SIM_TX_CHAIN=legacy). A run stops without the file for its
chain, unless the caller pins TXGAIN, sets EQUAL_GAIN=1 or sets
SKYW_ALLOW_UNCALIBRATED=1. The per-row snr3k comes from the sim's measured act_rms (NP_STATS), falling back to a
gain-scaled nominal.

Cell spec (<cells.json>): a JSON array of cells. Fields per cell: "sigma" (required),
"watterson" (preset name, default "off"), "payload" (bytes, default 4096), "timeout"
(transfer deadline s, default 120), "reps" (default 1), "fade_delay_ms"+"fade_doppler_hz"
(custom fade pair overriding the preset), "env" ({SIM_* only} extra channel knobs --
asymmetric SIM_SIGMA_AB/BA, SIM_TR_JITTER_MS, SIM_QRM_*, SIM_FADE_SCHEDULE (which has no
first-class field, so `env` is its only route), a SIM_TR_UNKEY_MS override, ...;
non-SIM_ keys are rejected at load so a spec can't override runner-owned SEED/TXGAIN),
and "label" (short name folded into the log/npstats basename so cells differing only by
"env" don't clobber each other's artifacts).
"session" (a skywave/session.py preset name) makes the cell a Winlink-session run: the
adapter replays the preset's B2F turns over one link (exported as SKYW_SESSION) and the
row's payload is the preset's byte total; label the cell, since the preset is not in
the basename.

Whichever route a fade arrives by, the row records the one channel_sim ACTUALLY applied
(fade_resolved): the `watterson` column names it and fade_delay_ms/fade_doppler_hz carry
its numbers -- the cell's own fields state an intention that the sim may override.

Export SKYW_PROGRESS_S=<seconds> to collect a byte-vs-time DELIVERY CURVE per cell:
adapters then tick `PROGRESS t=<s> bytes=<n>` on that cadence, and each row gets a
`<log basename>.progress.csv` sidecar (named in the `progress_log` column) plus
`stall_s`. With a curve the transfer budget becomes a SCORER parameter -- a cell is
re-scorable at any budget within its own window (results_schema.bytes_at) -- and a
stalled transfer stops being indistinguishable from a slow one. It is campaign-wide,
not per-cell: cell `env` is SIM_*-only by design, and a cadence that varied per cell
would make stall_s incomparable across the corpus. OFF by default (unset = 0), so a
run without it reproduces a pre-2026-07-29 corpus byte-for-byte.

Usage: skywave-sweep <modem> <cells.json> <out.csv> [tag]
       skywave-sweep --calibrate-pep <modem> [target_dbfs] [payload] [timeout]
         (measure the modem's clean TX peak; on the legacy chain -- SIM_TX_CHAIN=legacy,
          an FM-port run or a compliance run -- write results/<modem>_txgain.txt so it
          is driven at equal PEP across modems; see docs/EQUAL-PEP.md)
       skywave-sweep --calibrate-pep-stressed <modem> [target_dbfs]
         (same, but the MAX peak over a clean/AWGN/fading ladder, so a slower mode with a
          higher peak is not missed -- slower, more thorough. Under the rig transmit
          chain, the default for a sideband run, this is the ONLY form that writes a
          gain file (results/<modem>_txgain.rig.txt): the plain run measures and
          prints, and writes nothing)
  (equivalently `python -m skywave.sweep_runner ...` from a source checkout.)
  modem: a key in the adapter registry — the built-ins (loopback, mercury, armstrong,
  ardop) plus anything
  in <BENCH_ROOT>/adapters.json or the file named by $BENCH_ADAPTERS. A new project
  registers its modem there instead of editing this file (see MODEM-ADAPTER-CONTRACT.md).
  An unknown modem prints the list. BENCH_ROOT sets the artifact/cwd root (default:
  the current directory).
"""
import os, sys, json, subprocess as sp, time, re, csv, math, signal
import skywave
import zlib
from skywave.rig_version import RIG_GEN
from skywave.results_schema import COLUMNS, COLUMN_TYPES, RESULTS_SCHEMA, write_manifest

SWEEPDIR = os.path.dirname(os.path.abspath(__file__))
# Bench root: where per-run artifacts (logs, results) and an optional adapters.json live,
# and the cwd the adapters run under. Defaults to the CURRENT DIRECTORY (the package now
# lives under src/skywave, so the old "this file's dir" default would bury artifacts in the
# install tree); set BENCH_ROOT to pin it elsewhere.
BENCH_ROOT = os.path.abspath(os.environ.get("BENCH_ROOT") or os.getcwd())
LOGDIR  = os.path.join(BENCH_ROOT, "logs")
os.makedirs(LOGDIR, exist_ok=True)


def adapter_argv(cfg, *args):
    """Launch argv for an adapter. A built-in carries a "module" and runs via
    `python -m skywave.adapters.<name>`; an external adapter carries a "script" path and
    runs directly. An adapter needing its own interpreter (a separate venv, say) sets
    $ADAPTER_PY; otherwise this interpreter. Trailing args are appended as strings."""
    interp = os.environ.get("ADAPTER_PY") or sys.executable
    head = [interp, "-u", "-m", cfg["module"]] if cfg.get("module") else \
           [interp, "-u", cfg["script"]]
    return head + [str(a) for a in args]

# Built-ins run as package modules (module=...); an external project registers its own with
# a "script" path via adapters.json instead of editing this file — see load_adapters().
# kill_pad = seconds added to the cell's internal timeout for the outer `timeout`
# process-kill; extra_env applied last. Collecting adapters is a project goal.
BUILTIN_ADAPTERS = {
    "loopback":  {"module": "skywave.adapters.example",   "kill_pad": 30, "extra_env": {}},
    "mercury":   {"module": "skywave.adapters.mercury",   "kill_pad": 80, "extra_env": {}},
    # Device-free, wall-clock-free Mercury: -x sock on the lockstep virtual-time
    # sock transport (8 kHz mono cable). Needs a Mercury build with -x sock.
    "mercury_sock": {"module": "skywave.adapters.mercury_sock", "kill_pad": 80, "extra_env": {}},
    # armstrong: 90 + its default orderly-close wait (SKYW_CLOSE_WAIT_S, 120 s, 2026-10-10).
    "armstrong": {"module": "skywave.adapters.armstrong", "kill_pad": 210, "extra_env": {}},
    "ardop":     {"module": "skywave.adapters.ardop",     "kill_pad": 90, "extra_env": {}},
    # VARA needs two VARA.exe instances already listening on 8300/8310 (external
    # up/down lifecycle; VARA.exe persists across cells). See adapters/vara.py.
    "vara":      {"module": "skywave.adapters.vara",      "kill_pad": 80, "extra_env": {}},
    # FreeDATA needs its own venv (fastapi/uvicorn + websocket-client): set ADAPTER_PY
    # to that python so adapter_argv launches the adapter under it. See adapters/freedata.py.
    "freedata":  {"module": "skywave.adapters.freedata",  "kill_pad": 110, "extra_env": {}},
    # modem73 is a datagram KISS TNC (no native ARQ); the adapter supplies the
    # selective-repeat transfer layer itself. Set MODEM73_BIN. See adapters/modem73.py.
    "modem73":   {"module": "skywave.adapters.modem73",   "kill_pad": 90, "extra_env": {}},
}


def load_adapters(root=None, extra_path=None, builtin=None):
    """Adapter registry: built-ins merged with an EXTERNAL registry so a project can
    register a modem WITHOUT editing this file (B2, 2026-07-19).

    Precedence low->high: BUILTIN_ADAPTERS, <root>/adapters.json, $BENCH_ADAPTERS
    (or `extra_path`). Each external entry needs a "script"; "kill_pad" (90) and
    "extra_env" ({}) default. A relative "script" is resolved against the registry
    file's own directory (so a project ships its adapter alongside its registry),
    while the built-ins launch as package modules (adapter_argv, "module" key)."""
    root = root or BENCH_ROOT
    merged = {k: dict(v) for k, v in (builtin or BUILTIN_ADAPTERS).items()}
    for path in (os.path.join(root, "adapters.json"),
                 extra_path or os.environ.get("BENCH_ADAPTERS")):
        if not path or not os.path.exists(path):
            continue
        try:
            reg = json.load(open(path))
        except ValueError as e:
            raise SystemExit(f"sweep_runner: bad adapter registry {path}: {e}")
        base = os.path.dirname(os.path.abspath(path))
        for name, entry in reg.items():
            e = dict(entry)
            if "script" not in e:
                raise SystemExit(f"sweep_runner: adapter '{name}' in {path} missing 'script'")
            if not os.path.isabs(e["script"]):
                cand = os.path.join(base, e["script"])
                if os.path.exists(cand):
                    e["script"] = cand           # ship-alongside-registry resolution
            e.setdefault("kill_pad", 90)
            e.setdefault("extra_env", {})
            merged[name] = e
    return merged


def resolve_adapter(modem, adapters=None):
    """Look up a modem's adapter config or exit with the list of known modems."""
    adapters = adapters if adapters is not None else ADAPTERS
    if modem not in adapters:
        raise SystemExit(
            f"sweep_runner: unknown modem '{modem}'. Known: {', '.join(sorted(adapters))}. "
            f"Register it in {os.path.join(BENCH_ROOT, 'adapters.json')} or via $BENCH_ADAPTERS.")
    return adapters[modem]


ADAPTERS = load_adapters()

# Processes to sweep between cells so a wedged transport can't poison the next. CAUTION:
# these run via `pkill -9 -f` so each pattern MUST NOT be a substring of THIS driver's own
# cmdline ("...python -m skywave.sweep_runner <modem> <spec> <csv> <tag>") or it self-kills.
# Match the transport processes only; an adapter cleans its own modem processes via its
# preclean_patterns() (see ModemAdapter).
KILL_PATS = ["channel_sim.py", "arecord -D plughw", "aplay -D plughw"]

RES_BYTES = re.compile(r"(\d+)\s*/\s*(\d+)\s*B")
RES_IN    = re.compile(r"in\s+([\d.]+)s")
RES_INTACT= re.compile(r"intact=(\w+)")
RES_GP    = re.compile(r"goodput=([\d.]+)")
RES_PEAK  = re.compile(r"peak_bitrate=(\d+)")
RES_SN    = re.compile(r"SN_med=(-?[\d.]+)")
RES_CONN  = re.compile(r"connect=([\d.]+)s")
RES_WALL  = re.compile(r"wall=([\d.]+)s")
# The shared TNC-adapter convention (vara/mercury/mercury_sock/ardop/armstrong all print
# `  <- {A,B}: {line}` and gate their handshake on `line.startswith("CONNECTED")`), so this
# matches a successful link connect regardless of whether a full RESULT line ever follows --
# RES_CONN above is blank on a connect-then-no-decode row (no RESULT line at all), which is
# exactly the case `connected`/`time_to_connect` exist to distinguish from a real connect
# failure (owner review, FRINGE campaign, 2026-07-26: VARA at -16.5 dB connected and still
# scored zero bytes -- Arm B's "connect-dominated" justification only holds above the decode
# floor). freedata has no handshake (link_connect always returns True) so it's connected by
# construction, not by log text.
CONNECTED_RE = re.compile(r"<-\s*\w+:\s*CONNECTED\b")
# Prefix stamped on every captured subprocess line (see run_cell): elapsed seconds since
# that attempt's t0. Lets time_to_connect be read straight off the CONNECTED line itself
# instead of needing a second wall-clock source.
LINE_TS_RE = re.compile(r"^\[\+\s*([\d.]+)\]")   # the {elapsed:8.3f} field pads with spaces
# Byte-vs-time delivery ticks (ModemAdapter.progress, enabled by SKYW_PROGRESS_S).
# Deliberately unanchored: run_cell stamps every captured line with "[+  12.345] ", so a
# ^-anchored pattern would match nothing here. The `t=` field is the adapter's OWN
# bench_time axis -- the same axis its RESULT line is measured on -- not the wall-clock
# stamp; on a virtual-clock transport the two differ by the speedup and must not be mixed.
PROGRESS_RE = re.compile(r"\bPROGRESS t=([\d.]+)s bytes=(\d+)\b")


def _cell_basename_declared(tag, modem, cell, rep):
    """Approximate the (tag, modem, cell, rep) -> log/npstats basename using only the
    cell's DECLARED fields, for the load-time uniqueness check below (run_cell's real
    basename instead uses channel_sim's RESOLVED fade descriptor -- fade_resolved needs
    the built env, which doesn't exist yet at spec-load time).

    label is the only field a spec author controls to disambiguate cells that agree on
    every other basename component (sigma/watterson/payload/rep) -- e.g. an atten_db (or
    any other env-only) sweep. Using the declared "watterson" means this won't catch a
    SIM_FADE_SCHEDULE/env override silently changing the effective fade (a separate,
    pre-existing, documented risk) -- it catches the collision class actually seen: same
    declared fields, differing only by an unlabeled knob."""
    label = _fnsafe(cell.get("label", ""))
    watt = cell.get("watterson", "off")
    payload = cell.get("payload", 4096)
    return (f"{tag}_{modem}_" + (f"{label}_" if label else "")
            + f"s{cell['sigma']}_{watt}_p{payload}_r{rep}")


def snr3k_nominal(sigma, gain=1.0):
    """Fallback label: assumes the codec2-family 8198-LSB active RMS scaled by
    the drive gain. Only exact for calibrated codec2-family rows; measured
    act_rms (below) is authoritative when available."""
    s = float(sigma)
    return round(9.0 + 20 * math.log10(8198.0 * float(gain) / s), 1) if s > 0 else 99.0


def snr3k_measured(act_rms, sigma):
    s = float(sigma)
    if s <= 0:
        return 99.0
    if act_rms <= 0:
        return None
    return round(9.0 + 20 * math.log10(act_rms / s), 1)


def resolved_tx_chain(env=None):
    """The transmit chain channel_sim will run for `env` (default: the process
    environment): SIM_TX_CHAIN, else a SIM_PROFILE's `[tx] chain`, else the
    default rule (skywave.txchain: rig, or legacy for an FM-port or a compliance
    run). Mirrors channel_sim's own resolution:
      * the profile is applied with setdefault, so a SIM_TX_CHAIN that is PRESENT
        wins even when it is empty (empty names no chain: the default rule), and
        only an absent one lets the profile speak;
      * a profile carries no FM port and no compliance switch (channel_profile
        maps neither), so those two are read from `env` alone;
      * the sim runs with cwd=BENCH_ROOT, so a relative SIM_PROFILE path is looked
        up there, not in the runner's own cwd.
    A profile that cannot be read resolves by the default rule rather than
    raising: the sim will refuse it itself."""
    return tx_chain_source(env)[0]


def _profile_sim_env(env):
    """The SIM_* settings the SIM_PROFILE in `env` supplies, looked up where the
    sim runs; {} with no profile or one that cannot be read."""
    prof = env.get("SIM_PROFILE", "").strip()
    if not prof:
        return {}
    from skywave import channel_profile
    at_root = prof if os.path.isabs(prof) else os.path.join(BENCH_ROOT, prof)
    try:
        loaded = channel_profile.load_profile(at_root if os.path.exists(at_root) else prof)
    except (OSError, ValueError, SystemExit):
        return {}
    return channel_profile.to_sim_env(loaded)


def tx_chain_source(env=None):
    """(chain, source) for `env`, by resolved_tx_chain's rules. source is
    "named" (SIM_TX_CHAIN names it), "profile" (a SIM_PROFILE's `[tx] chain`,
    which speaks only when SIM_TX_CHAIN is absent) or "default" (the rule)."""
    from skywave import txchain
    env = os.environ if env is None else env
    if txchain.chain_is_named(env):
        return txchain.resolve_tx_chain(env), "named"
    if "SIM_TX_CHAIN" not in env:
        chain = _profile_sim_env(env).get("SIM_TX_CHAIN", "").strip().lower()
        if chain:
            return chain, "profile"
    return txchain.default_tx_chain(env), "default"


def _chain_words(chain, env=None):
    """How a message refers to the chain a run resolved to, and what else the
    reader could run: a caller who named no chain did not choose it."""
    env = os.environ if env is None else env
    source = tx_chain_source(env)[1]
    if source == "named" or chain == "legacy":
        return f"SIM_TX_CHAIN={chain}"
    if source == "profile":
        return (f"the {chain} transmit chain (`[tx] chain` in "
                f"SIM_PROFILE={env.get('SIM_PROFILE', '').strip()})")
    return (f"the {chain} transmit chain (the default when no SIM_TX_CHAIN is named; "
            f"SIM_TX_CHAIN=legacy runs the older chain)")


def _station_gains(env):
    """The per-station drives in force for `env`, as text for a message: from the
    environment, or SIM_TXGAIN_B from a profile's `[reverse] drive` (a profile is
    applied with setdefault, so it speaks only when the key is absent)."""
    prof = _profile_sim_env(env)
    found = []
    for k in ("SIM_TXGAIN_A", "SIM_TXGAIN_B"):
        if env.get(k, "").strip():
            found.append(f"{k}={env[k].strip()}")
        elif k not in env and str(prof.get(k, "")).strip():
            found.append(f"{k}={str(prof[k]).strip()} (the `[reverse] drive` of "
                         f"SIM_PROFILE={env.get('SIM_PROFILE', '').strip()})")
    return found


def calibration_env(chain):
    """What THIS process's environment needs changed so that a calibration run
    from it calibrates `chain`, as {name: value} in the order a command line
    would give them. The calibration reads its process environment, never a
    spec's or a cell's, so: a per-station drive cleared (the calibration refuses
    to run with one), an FM port or a compliance switch turned off for rig (rig
    is refused beside either), and the chain's name unless the environment then
    resolves to it. calibration_command prints these; skywave.txgain_status
    hands them to a launcher as data."""
    from skywave import txchain
    sh, over = dict(os.environ), {}
    # The calibration will not run with a per-station drive in force. An empty
    # value switches one off, a profile's `[reverse] drive` included.
    for k in ("SIM_TXGAIN_A", "SIM_TXGAIN_B"):
        if any(g.startswith(k + "=") for g in _station_gains(sh)):
            sh[k] = over[k] = ""
    if chain != "legacy":
        if txchain.fm_port_on(sh):
            sh["SIM_FM_PORT"] = over["SIM_FM_PORT"] = "off"
        if txchain.compliance_on(sh):
            sh["SIM_COMPLIANCE"] = over["SIM_COMPLIANCE"] = ""
    if resolved_tx_chain(sh) != chain:
        over["SIM_TX_CHAIN"] = chain
    return over


def calibration_command(modem, chain):
    """The command that, run from THIS shell, calibrates `chain` for `modem`:
    calibration_env's changes, then the calibration itself."""
    return " ".join([f"{k}={v}" for k, v in calibration_env(chain).items()]
                    + [f"skywave-sweep --calibrate-pep-stressed {modem}"])


def _require_station_gains_declared(chain, env=None):
    """SIM_TXGAIN_A / SIM_TXGAIN_B (a profile's `[reverse] drive` is SIM_TXGAIN_B)
    replace TXGAIN for one station inside the simulator. They are absolute
    drives, so like a pinned TXGAIN they belong to the chain they were chosen
    for. On a non-legacy chain the caller has to say so (SKYW_TXGAIN_CHAIN), or
    an asymmetric spec written for legacy would drive rig with its legacy number
    and the row's `txgain` would show the calibration file's instead."""
    env = os.environ if env is None else env
    found = _station_gains(env)
    if not found:
        return
    said = os.environ.get("SKYW_TXGAIN_CHAIN", "").strip().lower()
    if said == chain:
        return
    if chain == "legacy":
        # Legacy takes a station drive with no declaration, as it always did. But
        # a declaration for ANOTHER chain says the shell's number was chosen for
        # that one: it must not drive a legacy cell (the pinned-TXGAIN rule, both
        # ways). Only a drive INHERITED from the shell: one the cell sets in its
        # own `env` (or its own profile) was chosen for that cell, and the
        # declaration cannot be given per cell (`env` takes SIM_* keys only).
        shell = _station_gains(os.environ)
        inherited = [g for g in found if g in shell]
        if not said or not inherited:
            return
        raise SystemExit(
            f"sweep_runner: {' and '.join(inherited)} is set in the shell, declared "
            f"for SKYW_TXGAIN_CHAIN={said}, and would also drive a station of this "
            f"cell, which runs the legacy transmit chain. One per-station drive "
            f"cannot serve two chains: give this cell its own in its `env` (an "
            f"empty value for none), or run the chains separately.")
    raise SystemExit(
        f"sweep_runner: {' and '.join(found)} sets a station's drive directly, and "
        f"this run uses {_chain_words(chain, env)}. A per-station drive is an "
        f"absolute gain, valid for the chain it was chosen for, like a pinned "
        f"TXGAIN. If it was chosen for {chain}, set SKYW_TXGAIN_CHAIN={chain}; if "
        f"it was chosen for the legacy chain, run that cell with "
        f"SIM_TX_CHAIN=legacy or remove the per-station drive.")


def _entry_drives(extra_env):
    """The drives an adapter registry entry's extra_env sets for itself, as
    `KEY=value` text: a drive key whose value is neither empty nor unity. A value
    that is not a number counts (the simulator will say what is wrong with it)."""
    found = []
    for k in ("TXGAIN", "SIM_TXGAIN_A", "SIM_TXGAIN_B"):
        v = str(extra_env.get(k, "")).strip()
        if not v:
            continue
        try:
            if float(v) == 1.0:
                continue
        except ValueError:
            pass
        found.append(f"{k}={v}")
    return found


def txgain_path(modem, env=None):
    """The equal-PEP calibration file for `modem` under the transmit chain `env`
    selects: results/<modem>_txgain.txt for legacy (the historical name), and
    results/<modem>_txgain.<chain>.txt otherwise.

    One file per chain because the two chains measure the peak at different
    points: legacy takes a SAMPLE peak before the TX rig filter, rig takes the RF
    ENVELOPE peak at the PA input, after that filter. For the same modem they
    give different gains, so a shared file would have a rig calibration silently
    re-drive every legacy campaign (and the reverse)."""
    chain = resolved_tx_chain(env)
    sfx = "" if chain == "legacy" else f".{chain}"
    return os.path.join(BENCH_ROOT, "results", f"{modem}_txgain{sfx}.txt")


def txgain_record_path(modem, env=None):
    """The record a rig calibration writes beside its gain file
    (results/<modem>_txgain.rig.json): every ladder measurement, which one set
    the gain, the target and the PA ceiling it refers to, and the gain each
    candidate statistic would have given. The gain file itself stays a bare
    number, because modem_txgain exports its text as TXGAIN and launchers outside
    this package read it too. Legacy calibrations write no record."""
    return os.path.splitext(txgain_path(modem, env))[0] + ".json"


def modem_txgain(modem, env=None):
    """Optional equal-drive calibration: a per-modem TXGAIN from the chain's
    calibration file (txgain_path) so modems are compared at matched drive.
    EQUAL_GAIN=1 forces 1.0 regardless.

    A missing file means no calibration -> 1.0 for the legacy chain (main()'s
    require_txgain_or_die is what stops an uncalibrated campaign). For any other
    chain a missing file is fatal HERE as well: main()'s gate checks every chain
    the cells run, but run_cell has other callers, and falling back to 1.0 -- or
    to the legacy file -- would be a silently mis-driven row."""
    if os.environ.get("EQUAL_GAIN", "0").strip() == "1":
        return "1.0"
    path = txgain_path(modem, env)
    if not os.path.exists(path):
        if resolved_tx_chain(env) != "legacy":
            require_txgain_or_die(modem, env)
        return "1.0"
    return open(path).read().strip()


def require_txgain_or_die(modem, env=None):
    """A campaign run must be CALIBRATED. Refuse to run silently uncalibrated:
    that is exactly how bench4's repl/bridge blocks (2026-08-22) ran at
    TXGAIN=1.0 -- BENCH_ROOT defaulted to the CWD (not the campaign root), so
    results/<modem>_txgain.txt did not resolve, and the old code WARNED and ran
    on, silently breaking the equal-drive cross-modem comparison. Now it stops.
    Escapes (all explicit): TXGAIN in env (caller set the drive), EQUAL_GAIN=1
    (deliberate matched-1.0), or SKYW_ALLOW_UNCALIBRATED=1 (a deliberate
    connectivity smoke where drive level does not matter).

    A pinned TXGAIN under a non-legacy chain needs one more word from the caller:
    SKYW_TXGAIN_CHAIN=<chain>, saying which chain that number was calibrated for.
    Launchers exist that read results/<modem>_txgain.txt themselves and export it
    (campaign_pep does); run one of those with SIM_TX_CHAIN=rig and every row
    would carry the legacy gain under a tx_chain=rig label."""
    chain = resolved_tx_chain(env)
    _require_station_gains_declared(chain, env)
    _require_pinned_gain_declared(modem, chain, env)
    if ("TXGAIN" in os.environ or os.environ.get("EQUAL_GAIN", "0").strip() == "1"):
        return
    path = txgain_path(modem, env)
    if os.path.exists(path):
        return
    msg = (f"no {path} and TXGAIN unset -- would run {modem} UNCALIBRATED at "
           f"TXGAIN=1.0, silently breaking the equal-drive comparison. Fix: set "
           f"BENCH_ROOT to the campaign root (or run from it) so "
           f"results/{os.path.basename(path)} resolves; or pass TXGAIN=<gain>"
           + ("" if chain == "legacy" else f" with SKYW_TXGAIN_CHAIN={chain}")
           + "; or set SKYW_ALLOW_UNCALIBRATED=1 for a DELIBERATE uncalibrated smoke.")
    if chain != "legacy":
        msg += (f" (This run uses {_chain_words(chain, env)}, which has its own "
                f"calibration: run `{calibration_command(modem, chain)}` "
                f"from this shell to write {os.path.basename(path)}. The legacy "
                f"{modem}_txgain.txt is not valid for it.)")
    else:
        msg += (f" (To calibrate the legacy chain, run "
                f"`{calibration_command(modem, chain)}` from this shell to write "
                f"{os.path.basename(path)}.)")
    if os.environ.get("SKYW_ALLOW_UNCALIBRATED", "0").strip() == "1":
        print(f"WARNING (SKYW_ALLOW_UNCALIBRATED=1): {msg}", flush=True)
        return
    raise SystemExit(f"sweep_runner: {msg}")


def _require_pinned_gain_declared(modem, chain, env=None):
    """The part of require_txgain_or_die that is about a TXGAIN the caller
    pinned, on its own so skywave.txgain_status can ask it without also asking
    whether the gain file exists (to a launcher a missing file is work to do,
    not a refusal). A pinned gain on a non-legacy chain must be declared for
    that chain (SKYW_TXGAIN_CHAIN), and one declared for a chain must not drive
    a cell on another."""
    said = os.environ.get("SKYW_TXGAIN_CHAIN", "").strip().lower()
    if "TXGAIN" in os.environ and said and said != chain:
        # The other direction: a gain declared for one chain must not drive a
        # cell on another (a mixed spec, or a leftover SKYW_TXGAIN_CHAIN).
        raise SystemExit(
            f"sweep_runner: TXGAIN={os.environ['TXGAIN']} is declared for "
            f"SKYW_TXGAIN_CHAIN={said} but this run resolves to the {chain} "
            f"transmit chain. One pinned gain cannot serve two chains: unset "
            f"TXGAIN (the runner reads each chain's calibration), or run the "
            f"chains separately.")
    if "TXGAIN" in os.environ and chain != "legacy":
        if said != chain:
            raise SystemExit(
                f"sweep_runner: TXGAIN={os.environ['TXGAIN']} is pinned by the caller "
                f"and the transmit chain is {_chain_words(chain, env)}. A gain calibrated "
                f"for the legacy chain is not valid here. If this TXGAIN was chosen "
                f"for {chain} (from results/{modem}_txgain.{chain}.txt, or a "
                f"deliberate drive), set SKYW_TXGAIN_CHAIN={chain}; otherwise unset "
                f"TXGAIN and let the runner read the {chain} calibration.")


# Channel ladder for --calibrate-pep-stressed: clean drives the modem to its fastest
# mode, AWGN and fading push it down through its slower/robust modes, so the max TX peak
# across the ladder reflects the whole mode set -- not just the clean-channel mode.
STRESS_LADDER = [
    {"sigma": 0},                              # clean: high-rate modes
    {"sigma": 7000},                           # AWGN: middle modes
    {"sigma": 4000, "watterson": "poor"},      # poor fade: low-rate / robust modes
]


def calibrate_pep(modem, target_dbfs=-1.0, payload=1500, timeout=70, conditions=None):
    """Equal-PEP calibration: measure a modem's TX peak and write results/<modem>_txgain.txt
    so it is driven at the target peak envelope power.

    Runs the modem at TXGAIN=1.0 with signal stats on, reads the ROBUST peak -- which
    excludes the ALSA-loopback cold-start transient; normalizing off the raw peak sets the
    gain off that glitch and under-drives the modem -- and computes
    TXGAIN = 10^(target_dbfs/20) * 32767 / robust_peak. modem_txgain() picks the file up
    automatically in every subsequent campaign run.

    A direction that never transmitted (calib_silent) is not measured: its peak is
    the cold-start transient again, by the fallback, and would set the gain.

    `conditions` is a list of channel dicts ({"sigma":.., "watterson":..}); the gain is
    keyed to the MAX robust peak across all of them. The default (one clean cell) only
    exercises the modes the rate controller reaches on a clean channel -- the connect mode
    plus the fastest data mode. Pass STRESS_LADDER (--calibrate-pep-stressed) to drive the
    modem through its whole mode set so a slower mode with a higher peak is not missed;
    that path also uses a larger payload so the controller climbs to the top mode.

    Under SIM_TX_CHAIN=rig three more rules apply (owner ruling 2026-12-15). The
    legacy path is not touched by any of them.
      * Only a ladder (two or more conditions) writes the gain file. The peak is
        the RF envelope after the TX filter, and that depends on the mode sent:
        armstrong d1a1384f on bench4 (2026-12-15) peaked 1.44 dB higher in its
        robust mode than in the modes a clean run reaches, where its legacy
        sample peak was the same in every condition. A single-condition run
        measures, prints the gain it would give, writes nothing and returns 2.
      * Every condition must leave statistics, or nothing is written: a rung
        that measured nothing is a hole in the coverage the ladder exists for.
        So is a rung where the modem never connected, failed, refused to run
        or was killed (adapter exit other than 0 or 2): whatever it sent, it
        is not known to have reached the modes the rung is there for. The
        record lists each run's exit code and attempts. (Legacy keeps writing
        in that case and prints a WARNING.) Not caught: exit 2 covers a link
        that dropped just after connecting, with little or no data sent.
      * On either chain a rung that exits 1 is run once more.
      * The target is dB below the PA ceiling the sim reports (SIM_PA_VSAT), not
        below the cable's full scale, and a record of every measurement goes to
        txgain_record_path(): which condition set the gain, and the gain the
        99.99th and 99.9th percentiles of the envelope would have given.
    """
    cfg = resolve_adapter(modem)
    conds = conditions or [{"sigma": 0}]
    drives = _station_gains(os.environ)
    if drives:
        # Both stations are measured at TXGAIN=1.0 and the larger peak sets the
        # gain. A per-station drive scales one of them, and the gain written for
        # every later campaign with it.
        print(f"sweep_runner: {' and '.join(drives)} is set, and the calibration "
              f"measures both stations at TXGAIN=1.0: a per-station drive would "
              f"scale one of them and the gain written with it. Unset it (or take "
              f"the `[reverse] drive` out of the profile) for the calibration. "
              f"NOT RUN.", flush=True)
        return 2
    want = resolved_tx_chain()  # the chain this process's environment asks for
    rig = want != "legacy"
    peak = 0.0
    papr = 0.0
    peak_from = ""
    peak_dir = ""
    ran = set()                 # the chain(s) the sim REPORTS having run
    seen = []                   # rig: one entry per (condition, direction) measured
    empty = []                  # conditions that left no usable statistics
    runs = []                   # one {"condition", "rc"} per condition, in order
    vsats = set()               # rig: the PA ceiling(s) the sim reports
    levelled = False            # rig: a run reports the ALC loop was on
    for i, cond in enumerate(conds):
        sigma = cond.get("sigma", 0)
        watt = cond.get("watterson", "off")
        label = f"sigma={sigma} fade={watt}"
        stats = os.path.join(LOGDIR, f"calib_{modem}_{i}")
        env = dict(os.environ, SIGMA=str(sigma), TXGAIN="1.0", NP_STATS=stats,
                   SIM_WATTERSON=watt)
        env.setdefault("SIM_HALF_DUPLEX", "1")
        env.setdefault("SIM_PTT", "1")
        # Per-condition sim log, same reason as run_cell's: the ladder walks several
        # channels and a single shared file keeps only the last one's banner.
        env.setdefault("SIM_LOG", stats + ".sim.log")
        env.update(cfg["extra_env"])
        # The ALC loop is off for a calibration, whatever the caller runs its
        # cells with: the calibration measures the envelope the exciter presents
        # at TXGAIN=1, and behind a levelling loop that no longer scales with the
        # gain. One rig gain then serves loop-on and loop-off cells alike (the
        # loop's drive is its own knob, on top of this gain).
        if env.get("SIM_ALC_LOOP", "").strip().lower() not in ("", "off"):
            print(f"  (SIM_ALC_LOOP={env['SIM_ALC_LOOP']} is turned off for the "
                  f"calibration run)", flush=True)
        # An explicit off also beats a SIM_PROFILE that sets the loop, and leaves
        # the loop's other knobs inert wherever they come from. Said on either
        # chain: the knobs alone, with no SIM_ALC_LOOP beside them, are refused
        # by the simulator on the legacy chain as well.
        env["SIM_ALC_LOOP"] = "off"
        print(f"measuring {modem} TX peak ({label}, payload={payload} B) ...", flush=True)
        kill = int(timeout) + kill_pad(cfg)
        # The adapter's exit: 0 = delivered, 2 = connected and ran out of time
        # (the modes were still sent), 1 = never connected, or failed with an
        # uncaught error, 3 = refused to run (a pin or kill-budget gate, or a
        # setting it cannot read);
        # anything else is the hard kill or a crash. The simulator writes
        # statistics every 2 s, so every one of these leaves a file: statistics
        # alone do not say the rung reached its modes.
        # An exit of 1 gets one more attempt, as run_cell gives a connect
        # failure (a real-time modem misses a connect now and then).
        for attempt in (1, 2):
            for sfx in (".11", ".22"):             # never read a previous run's peak
                try:
                    os.remove(stats + sfx)
                except OSError:
                    pass
            # The hard kill's wall instant, as run_cell gives it: an adapter with
            # a widened connect window checks its budget against it and refuses
            # (exit 3) when the kill could cut a slow connect and a full
            # transfer short.
            env["SKYW_KILL_AT"] = f"{time.time() + kill:.3f}"
            done = sp.run(["timeout", str(kill), *adapter_argv(cfg, payload, timeout)],
                          cwd=BENCH_ROOT, env=skywave.child_env(env))
            rc = getattr(done, "returncode", 0)
            if rc != 1 or attempt == 2:
                break
            print(f"  [{label}] the modem {calib_rc_meaning(rc)} (rc={rc}); "
                  f"retrying once", flush=True)
            between_cell_cleanup()
        runs.append({"condition": label, "rc": rc, "attempts": attempt})
        if rc not in (0, 2) and not rig:
            print(f"  WARNING: [{label}] the modem {calib_rc_meaning(rc)} (rc={rc}); "
                  f"what it sent before that is all this condition measures", flush=True)
        measured = 0
        for sfx in (".11", ".22"):                 # both directions
            try:
                d = json.load(open(stats + sfx))
            except (OSError, ValueError):
                continue
            ran.add(tx_chain_col(d))
            levelled = levelled or "alc_loop" in d
            rp = calib_peak(d)
            if calib_silent(d):
                print(f"  [{label}] {sfx}: silent (active for {float(d['duty'] or 0):.2e} "
                      f"of the run, under {CALIB_MIN_DUTY:g}): its peak {rp:.0f} is not "
                      f"a transmission and is not used", flush=True)
                continue
            print(f"  [{label}] {sfx}: "
                  f"{'pa_in_peak' if 'pa_in_robust_peak' in d else 'robust_peak'}={rp:.0f} "
                  f"({20 * math.log10(max(rp, 1) / 32767):+.1f} dBFS)  "
                  f"papr={d.get('papr_robust_db', 0):.1f} dB", flush=True)
            measured += rp > 0
            if "pa_in_robust_peak" in d and rp > 0:
                vsats.add(float(d.get("pa_vsat", 32767.0) or 32767.0))
                rec = {"condition": label, "dir": sfx, "peak": rp}
                if "pa_in_p9999" in d and "pa_in_p999" in d:
                    rec["p9999"] = float(d["pa_in_p9999"])
                    rec["p999"] = float(d["pa_in_p999"])
                rec["papr_db"] = round(float(d.get("papr_robust_db", 0.0)), 2)
                seen.append(rec)
            if rp > peak:
                peak, papr, peak_from = rp, float(d.get("papr_robust_db", 0.0)), label
                peak_dir = sfx
        if not measured:
            empty.append(label)
        if len(conds) > 1:
            between_cell_cleanup()                 # clear the rig between conditions
    unconnected = [r for r in runs if r["rc"] not in (0, 2)]
    if rig and unconnected:
        print("FAIL: " + "; ".join(f"in [{r['condition']}] the modem "
                                   f"{calib_rc_meaning(r['rc'])} (rc={r['rc']})"
                                   for r in unconnected)
              + f" -- under tx_chain={want} the gain is only as good as the modes the "
              f"ladder reached, and a run that did not connect and carry data to "
              f"its end did not reach them (check {LOGDIR})", flush=True)
        return 1
    if peak <= 0:
        print(f"FAIL: no TX peak measured for {modem} -- did it connect and transmit? "
              f"(check {LOGDIR})", flush=True)
        return 1
    # One file per transmit chain (txgain_path). The file is named from this
    # process's environment; the runs say which chain they actually used. If the
    # two disagree (an adapter's extra_env, a profile resolved differently) the
    # measurement would be filed under the wrong chain, so stop instead.
    if ran - {want}:
        print(f"FAIL: calibrating for tx_chain={want} but the sim reports "
              f"{sorted(ran)} -- not writing a gain for the wrong chain", flush=True)
        return 1
    if levelled:
        print("FAIL: the sim reports the ALC loop ran, although this calibration "
              "set SIM_ALC_LOOP=off (an adapter that builds its own sim "
              "environment or passes the knob on the sim's command line can do "
              "that). A peak taken after a levelling loop does not scale with the "
              "gain, so it cannot set one -- not writing", flush=True)
        return 1
    if rig and empty:
        print(f"FAIL: no TX statistics from {', '.join(f'[{c}]' for c in empty)} -- "
              f"under tx_chain={want} the gain is only as good as the modes the "
              f"ladder reached, so a rung that measured nothing writes no gain "
              f"(check {LOGDIR})", flush=True)
        return 1
    if rig and len(vsats) > 1:
        print(f"FAIL: the runs report more than one PA ceiling "
              f"({', '.join(f'{v:g}' for v in sorted(vsats))}) -- one target cannot "
              f"refer to both", flush=True)
        return 1
    # The reference the target is measured from. Legacy: the int16 rail. Rig: the
    # ceiling the PA limits the RF envelope at, as the sim reports it (an adapter's
    # extra_env can set it, so this process's environment is not the authority).
    ref = next(iter(vsats)) if rig and vsats else 32767.0
    scale = (10.0 ** (target_dbfs / 20.0)) * ref
    gain = scale / peak
    src = f" from [{peak_from}]" if len(conds) > 1 else ""
    if rig and len(conds) < 2:
        print(f"\n{modem}: max pa_in_peak={peak:.0f} "
              f"({20 * math.log10(peak / ref):+.1f} dB re PA VSAT={ref:g}), "
              f"PAPR={papr:.1f} dB  ->  TXGAIN={gain:.4f} for the modes this one "
              f"run reached.\n"
              f"NOT WRITTEN. Under tx_chain={want} the envelope peak depends on the "
              f"mode the modem sends, and one condition does not reach them all "
              f"(armstrong, bench4 2026-12-15: the clean run alone set the gain "
              f"1.44 dB hot). Run --calibrate-pep-stressed to write "
              f"{txgain_path(modem)}. To use this number on purpose, pass "
              f"TXGAIN={gain:.4f} with SKYW_TXGAIN_CHAIN={want}.", flush=True)
        return 2
    out = txgain_path(modem)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if not rig:
        with open(out, "w") as f:
            f.write(f"{gain:.4f}\n")
        print(f"\n{modem}: max robust_peak={peak:.0f} "
              f"({20 * math.log10(max(peak, 1) / 32767):+.1f} dBFS){src}, "
              f"PAPR={papr:.1f} dB  ->  TXGAIN={gain:.4f}  (target {target_dbfs:+.0f} dBFS)",
              flush=True)
        print(f"wrote {out}", flush=True)
        return 0
    # Rig: what the 99.99th and 99.9th percentiles of the same envelope would
    # give, each taken as its maximum over the ladder like the peak. Reported in
    # every calibration so the choice of statistic stays visible; only `max` is
    # written. Offered only when every measurement carries the percentiles.
    stats_max = [("max", "max sample", peak)]
    if seen and all("p9999" in r for r in seen):
        stats_max += [("p9999", "99.99th percentile", max(r["p9999"] for r in seen)),
                      ("p999", "99.9th percentile", max(r["p999"] for r in seen))]
    gain_if = {key: float(f"{scale / level:.4f}") for key, _name, level in stats_max}
    record = {
        "modem": modem, "tx_chain": want, "statistic": "max",
        "gain": float(f"{gain:.4f}"),
        "target_db": float(target_dbfs), "target_ref": "pa_vsat", "pa_vsat": ref,
        "set_by": {"condition": peak_from, "dir": peak_dir, "peak": peak},
        "gain_if": gain_if, "payload": payload, "conditions": seen, "runs": runs,
        "written_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    rec_out = txgain_record_path(modem)
    for path, text in ((rec_out, json.dumps(record, indent=1) + "\n"),
                       (out, f"{gain:.4f}\n")):      # the record first: a gain
        with open(path + ".tmp", "w") as f:          # file never lacks its record
            f.write(text)
        os.replace(path + ".tmp", path)
    print(f"\n{modem}: max pa_in_peak={peak:.0f} "
          f"({20 * math.log10(peak / ref):+.1f} dB re PA VSAT={ref:g}){src} {peak_dir}, "
          f"PAPR={papr:.1f} dB  ->  TXGAIN={gain:.4f}  (target {target_dbfs:+.0f} dB "
          f"re PA VSAT={ref:g}, tx_chain={want}, peak at the PA input)", flush=True)
    print(f"  each statistic, as its maximum over the ladder:", flush=True)
    for key, name, level in stats_max:
        note = ("written" if key == "max"
                else f"{20 * math.log10(peak / level):+.2f} dB hotter, not written")
        print(f"    {name:<19}{level:>8.0f}  {20 * math.log10(level / ref):+6.2f} dB "
              f"re VSAT  TXGAIN={gain_if[key]:.4f}  ({note})", flush=True)
    print(f"wrote {out}\nwrote {rec_out}", flush=True)
    return 0


def read_np_stats(prefix):
    """Signal stats from the data-heavy direction (larger active-sample count)."""
    best = {}
    for sfx in (".11", ".22"):
        try:
            d = json.load(open(prefix + sfx))
        except (OSError, ValueError):
            continue
        if d.get("n", 0) * d.get("duty", 0.0) > best.get("n", 0) * best.get("duty", 0.0):
            best = d
    return best


def read_np_stats_both(prefix):
    """Both directions' signal stats: [(suffix, stats), ...] for the files that
    exist and parse. read_np_stats above picks one of them for the row's signal
    columns; this is for a check that has to hold for every station."""
    out = []
    for sfx in (".11", ".22"):
        try:
            d = json.load(open(prefix + sfx))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            out.append((sfx, d))
    return out


def between_cell_cleanup():
    for pat in KILL_PATS:
        sp.run(["pkill", "-9", "-f", pat], stderr=sp.DEVNULL, stdout=sp.DEVNULL)
    time.sleep(1.5)


def _fnsafe(s):
    """Strip anything unsafe in a log/npstats basename fragment (path separators
    above all). Every fragment folded into that basename goes through this."""
    return re.sub(r"[^A-Za-z0-9._-]", "", str(s))


def _num(s):
    """float(s) when it parses, else the raw string, so the two fade columns hold a
    number-or-blank like every other typed column. main() rejects a non-numeric pair at
    spec load; this keeps a direct run_cell() caller returning a row instead of raising."""
    try:
        return float(s)
    except (TypeError, ValueError):
        return s


def parse_progress(txt):
    """The [(t_s, bytes), ...] delivery curve from a cell's captured output.

    Ticks come from ModemAdapter.progress() on a fixed cadence (SKYW_PROGRESS_S),
    plus one terminal tick pinned at the true end of transfer. Where two ticks share
    a timestamp the LATER line wins: the terminal tick can legitimately land on the
    same t as the last cadence tick, and it is the more accurate of the two.

    Empty when ticks are off (the default) or the adapter emitted none.
    """
    curve = {}
    for t, n in PROGRESS_RE.findall(txt):
        curve[float(t)] = int(n)          # later line at the same t overwrites
    return sorted(curve.items())


def resolve_got(txt, got, curve):
    """Delivered-byte fallback for a row with no RESULT line -- a STALL_EARLYOUT
    kill (`p.terminate()`) or the hard `timeout` firing before the adapter could
    print one. Without a RESULT line `got` stays its 0 initializer even though
    ticks show real bytes delivered (a bench row reported got=0 with 1334 B
    actually delivered -- WDP-REALPATH 2026-09-02). The true count is the last
    tick of the progress curve (`parse_progress(txt)`), which the RESULT-line
    path never touches. Never LOWERS a `got` already parsed from a RESULT line;
    a no-tick run (ticks off, or the adapter died before its first tick) is
    unaffected."""
    if curve:
        got = max(got, curve[-1][1])
    return got


def stall_seconds(curve):
    """Longest span of the curve over which the delivered byte count did not increase.

    This is what separates a STALLED transfer from a merely slow one -- both can end
    with the same got/goodput, and today both look identical in the corpus. A
    connect-then-no-decode row (link up, zero bytes for the whole budget) is flat for
    its entire window, so it reports ~wall_s here.

    Read it against wall_s, not in isolation: a healthy transfer still reports about
    one tick interval, since that is the resolution the curve was sampled at.
    "" when the curve has fewer than two points to span.
    """
    if len(curve) < 2:
        return ""
    worst = 0.0
    run_start, run_bytes = curve[0]
    for t, n in curve[1:]:
        # Measured BEFORE the reset: the span that ends at an increase is still a span
        # during which nothing was delivered, and it is the one a stall-then-recover
        # transfer is judged on.
        worst = max(worst, t - run_start)
        if n > run_bytes:
            run_start, run_bytes = t, n
    return round(worst, 1)


def recovered_gap_seconds(curve):
    """Longest no-progress span this transfer RECOVERED from -- the empirical
    `G_needed` (GEN2 wrongness adjudication, 2026-08-17).

    This is the early-out's harm counter, and it exists because the synthetic
    wrongness cell could not produce the quantity: the blackout construction
    failed three ways (W+60 unsatisfiable by design; the ratified W-60 fired
    6/6; and DIAG-RESUME then measured that mercury/vara never resume after
    total loss at all -- 0/8 reps, 712-774 s of watched clear channel, corpus
    `reviews/gen2diag-bench5-2026-08-17/`). A premise that vacuous cannot gate
    anything, so the obligation moved here: measure, on every real campaign
    row for free, the largest gap a transfer ACTUALLY came back from.

    Distinct from stall_seconds, which is the longest flat span of ANY kind --
    including the trailing one a dead transfer never recovers from, which for
    a truncated row is precisely the span that killed it. Only spans ENDING IN
    A BYTE GAIN count here.

    The leading span (first tick -> first gain) IS included, deliberately: the
    trip rule anchors its clock at the first tick too, so a modem that takes
    longer than the window to deliver its first byte is exactly as truncatable
    as one that stalls mid-transfer. Same axis, same convention as StallWatch,
    so the two are directly comparable -- which is the whole point:

        max_recovered_gap >= SKYW_STALL_S anywhere in a corpus means the
        early-out WOULD have truncated a transfer that went on to recover.

    Decision rule, pre-registered before the run that uses it (owner-ratified
    2026-08-17): a row above W/2 flags its tier; that tier is re-run disarmed
    before its numbers are quoted.

    "" when the curve has fewer than two points, or when no gain ever occurred
    (nothing was recovered, so there is no gap to report -- that row's story
    is in stall_s).
    """
    if len(curve) < 2:
        return ""
    worst = None
    span_start, best = curve[0]
    for t, n in curve[1:]:
        if n > best:
            gap = t - span_start
            worst = gap if worst is None else max(worst, gap)
            span_start, best = t, n
    return "" if worst is None else round(worst, 1)


def write_progress_curve(path, curve):
    """Write a cell's delivery curve as a two-column CSV beside its log.
    results_schema.read_progress() is the reader half."""
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "bytes"])
        for t, n in curve:
            w.writerow([f"{t:.1f}", n])
    return path


def kill_pad(cfg):
    """The modem's kill_pad plus SKYW_KILL_PAD_EXTRA (default 0). An adapter whose
    connect budget was widened by env (Mercury's SKYW_MERCURY_ATTEMPT_S) needs the
    hard kill to grow by the same amount, or a slow connect followed by a full-length
    transfer is SIGTERMed as a 'timeout' row. Loud on a bad value."""
    extra = os.environ.get("SKYW_KILL_PAD_EXTRA", "").strip()
    if not extra:
        return cfg["kill_pad"]
    x = int(extra)
    if x < 0:
        raise ValueError(f"SKYW_KILL_PAD_EXTRA={extra!r}: must be >= 0")
    return cfg["kill_pad"] + x


class StallWatch:
    """The truncating no-progress early-out's trip rule (GEN2 design §3).

    Fed every PROGRESS tick as it streams; trips when the latest tick sits
    >= stall_s past the last BYTE GAIN (or past the first tick, if bytes never
    rose). Judged purely on tick timestamps -- the bench/signal axis the budget
    is on -- never on wall time: a dead adapter that stops ticking entirely is
    the hard `timeout` backstop's problem, not a stall. Only an INCREASE counts
    as progress (a tick reporting fewer bytes is an adapter artifact, not
    delivery), and a gaining tick never trips regardless of the gap before it:
    truncation may only ever reclaim time that produced nothing.
    """

    def __init__(self, stall_s):
        self.stall_s = float(stall_s)
        self._t_gain = None
        self._best = None

    def feed(self, t, n):
        if self._t_gain is None:
            self._t_gain, self._best = t, n
            return False
        if n > self._best:
            self._best, self._t_gain = n, t
            return False
        return (t - self._t_gain) >= self.stall_s


def stall_config():
    """Validated SKYW_STALL_S (0.0 = early-out off).

    Loud config errors rather than silent inertness (the calibrate-the-gate-
    in-its-regime lesson): a stall watch without ticks NEVER fires, and a
    window inside 2x the tick cadence would graze on ordinary gaps. Campaign-
    wide by the same argument as SKYW_PROGRESS_S -- a per-cell window would
    make stopped_early incomparable across the corpus. The window itself is
    MEASURED, not guessed: the GEN2 smoke runs with the early-out disabled and
    derives it from the curves (design §3.1), so this function never supplies
    a default.
    """
    stall = float(os.environ.get("SKYW_STALL_S", "0") or "0")
    if stall <= 0:
        return 0.0
    cadence = float(os.environ.get("SKYW_PROGRESS_S", "0") or "0")
    if cadence <= 0:
        sys.exit("SKYW_STALL_S is set but SKYW_PROGRESS_S is not: the stall "
                 "watch reads PROGRESS ticks and can never fire without them "
                 "(an inert gate). Set SKYW_PROGRESS_S or unset SKYW_STALL_S.")
    if stall <= 2 * cadence:
        sys.exit(f"SKYW_STALL_S={stall:g} must exceed 2x SKYW_PROGRESS_S="
                 f"{cadence:g}: a window inside two tick intervals trips on "
                 f"ordinary cadence gaps, not stalls.")
    return stall


SEED_BASE = 1234
SEED_REP_STRIDE = 7
# Per-channel seed blocks for `seed_by_channel` cells: 64 reps of stride 7 per
# block, so a block never overlaps the next one's rep range.
SEED_CHANNEL_STRIDE = SEED_REP_STRIDE * 64
SEED_CHANNEL_BLOCKS = 65536
# The cell fields that shape the CHANNEL realization (everything channel_sim
# derives from SEED is a function of these plus the seed itself). Not `tag`,
# `label`, `payload`, `timeout`, `reps`: two arms that differ only in those
# must keep the SAME seed, or a paired A/B stops being paired.
SEED_CHANNEL_FIELDS = ("sigma", "watterson", "fade_delay_ms", "fade_doppler_hz",
                       "atten_db", "atten_schedule")


def channel_key(cell):
    """Canonical text of a cell's channel-shaping fields (SEED_CHANNEL_FIELDS plus
    its SIM_* `env`, keys sorted, values as str): equal for two cells that request
    the same channel, whatever else differs between them."""
    fields = {k: str(cell[k]) for k in SEED_CHANNEL_FIELDS if k in cell}
    fields["env"] = {str(k): str(v) for k, v in (cell.get("env") or {}).items()}
    return json.dumps(fields, sort_keys=True, separators=(",", ":"))


def cell_seed(cell, rep):
    """The channel_sim SEED for (cell, rep).

    Default: SEED_BASE + SEED_REP_STRIDE*rep -- shared by EVERY cell in a spec per
    rep index. That is what makes paired-seed A/B first-class (same rep, same
    channel realization across arms), and it is also a trap: every 3-rep fading
    campaign since July rested on the same three channel trajectories, and one
    of them (seed 1241, rep 1) carried a handshake-fade realization that hit
    every poor cell's rep 1 identically (S1 addendum 2026-09-10). A per-cell
    bar counted one seed three times.

    Opt-in per cell: `"seed_by_channel": true` adds a block offset keyed by the
    cell's CHANNEL fields (channel_key: sigma, watterson, fade pair, atten,
    SIM_* env) -- so cells at different channel conditions draw different
    realizations per rep, while arms that share a channel (a mechanism A/B at
    the same condition, differing only in tag/label/payload/env-free knobs)
    still share every seed. zlib.crc32, not hash(): stable across processes
    and machines, so a corpus is reproducible from its spec. The seed actually
    used is recorded in the row's `seed` column either way.
    """
    seed = SEED_BASE + SEED_REP_STRIDE * int(rep)
    if cell.get("seed_by_channel"):
        block = zlib.crc32(channel_key(cell).encode()) % SEED_CHANNEL_BLOCKS
        seed += SEED_CHANNEL_STRIDE * (1 + block)
    return seed


def rep_range(cell):
    """Absolute rep indices to run: rep_base .. rep_base+reps.

    rep_base (default 0) exists for the T5 floor-pin escalation: a later
    invocation ADDS reps 3..7 to a cell whose 0..2 are already in the corpus.
    Absolute indices keep the seed (cell_seed: SEED = 1234 + rep*7, or that plus
    a per-channel block for `seed_by_channel` cells) unique per rep and the
    log/npstats basenames distinct from the existing rows, so escalation
    never re-runs or supersedes collected data.
    """
    base = int(cell.get("rep_base", 0))
    return range(base, base + int(cell.get("reps", 1)))


def validate_rep_base(cell, idx, spec):
    """Load-time guard (fail before cell 40 of an overnight run, like the
    other spec validations): rep_base must be a non-negative integer."""
    try:
        base = int(cell.get("rep_base", 0))
    except (TypeError, ValueError):
        raise SystemExit(f"sweep_runner: cell {idx} in {spec}: rep_base must "
                         f"be an integer (got {cell.get('rep_base')!r})")
    if base < 0:
        raise SystemExit(f"sweep_runner: cell {idx} in {spec}: rep_base must "
                         f"be >= 0 (got {base})")


def peak_cols(stats):
    """The §5.1 equal-PEP promotion: npstats robust_peak/papr_db -> schema.

    peak_dbfs is from ROBUST_PEAK (cold-start transient excluded -- the fair
    PEP the calibration targets). papr_db is passed through as channel_sim
    computes it, which uses the RAW peak over act_rms -- slightly conservative
    on runs with a cold-start pop; noted in the results_schema changelog.
    """
    rp = float(stats.get("robust_peak", 0) or 0)
    papr = stats.get("papr_db", "")
    return {"peak_dbfs": round(20 * math.log10(rp / 32767.0), 2) if rp > 0 else "",
            "papr_db": round(float(papr), 2) if str(papr) != "" else ""}


def drive_cols(stats):
    """Per-row check of the drive under SIM_TX_CHAIN=rig (see results_schema).

    pa_in_dbfs is the envelope peak going INTO the PA: the quantity the rig
    calibration put on its target, so a row whose TX filter, ALC or gain differs
    from the calibration run's shows it here. peak_dbfs cannot: it is the PA
    output and reads 0.00 at any over-drive. pa_drive_db is the same peak
    against the PA ceiling the cell ran (the sim's pa_vsat): the reference the
    rig calibration target uses, so this is the column to hold against that
    target. The two are equal at the default ceiling and differ by the ceiling
    in dBFS otherwise. alc_cut_db is the mean gain the ALC loop took off
    while keyed (SIM_ALC_LOOP; blank without the loop, 0.0 when it ran and
    never acted); with the loop on, pa_drive_db reads the loop's threshold,
    plus any onset overshoot. clip_frac says how much of the time
    the PA was limiting (both chains write it). Blank when the stats lack them."""
    pin = float(stats.get("pa_in_robust_peak", 0) or 0)
    vsat = float(stats.get("pa_vsat", 32767.0) or 32767.0)
    cf = stats.get("clip_frac", "")
    cut = stats.get("alc_cut_db_mean", "") if "alc_loop" in stats else ""
    return {"pa_in_dbfs": round(20 * math.log10(pin / 32767.0), 2) if pin > 0 else "",
            "pa_drive_db": round(20 * math.log10(pin / vsat), 2) if pin > 0 else "",
            "clip_frac": float(f"{float(cf):.3g}") if str(cf) != "" else "",
            "alc_cut_db": round(float(cut), 2) if str(cut) != "" else ""}


def alc_station(stats):
    """What the ALC loop did to one station: (deepest cut dB, peak re level dB),
    or None without the loop, for a station that never keyed (active for under
    CALIB_MIN_DUTY of the cell), or for statistics no simulator writes. The peak is None when the loop cut: the envelope then
    sits on the level (plus any onset allowance) and says nothing more."""
    try:
        if "alc_loop" not in stats:
            return None
        if float(stats.get("n", 0) or 0) * float(stats.get("duty", 0.0) or 0.0) <= 0:
            return None
        if calib_silent(stats):         # an ALSA cold-start transient, not a burst
            return None
        cut = float(stats.get("alc_cut_db_max", 0) or 0)
        if cut > 0:
            return cut, None
        pin = float(stats.get("pa_in_robust_peak", 0) or 0)
        vsat = float(stats.get("pa_vsat", 32767.0) or 32767.0)
        level = vsat * 10.0 ** (float(stats.get("alc_level_db", -1.0)) / 20.0)
        if not (pin > 0 and level > 0):
            return None
        return 0.0, 20 * math.log10(pin / level)
    except (TypeError, ValueError, ArithmeticError, AttributeError):
        return None


def alc_reach(stats):
    """One station's figure for alc_min_drive_db; None where alc_station is.

    Positive: the deepest cut the loop made, never less than 0.01, so positive
    always means cut. Zero or negative: the loop never cut and the station ran at
    fixed gain; the figure is its envelope peak against the loop's level, held
    at 0 when the peak went over the level inside a preset's onset allowance."""
    st = alc_station(stats)
    if st is None:
        return None
    cut, over = st
    if cut > 0:
        return max(round(cut, 2), 0.01)
    return min(round(over, 2), 0.0) + 0.0


def alc_reach_col(both):
    """alc_min_drive_db: alc_reach of the least-driven station that keyed (see
    results_schema). `both` is read_np_stats_both's list. Blank without the loop."""
    got = [r for r in (alc_reach(d) for _, d in both) if r is not None]
    return {"alc_min_drive_db": min(got) if got else ""}


def alc_unlevelled_warning(both):
    """The text to print when the ALC loop never cut a station, or ""."""
    out = []
    for sfx, d in both:
        st = alc_station(d)
        if st is None or st[0] > 0:
            continue
        over = st[1]
        try:
            drive = f"{float(d.get('alc_drive_db', 0) or 0):g}"
        except (TypeError, ValueError):
            drive = "?"
        where = (f"its peak stayed {abs(min(over, 0.0)):.2f} dB under the loop's level"
                 if over <= 0 else
                 f"its peak went {over:.2f} dB over the loop's level, inside the "
                 f"preset's onset allowance")
        out.append(f"the station in npstats{sfx} was never cut by the ALC loop "
                   f"({where}, at SIM_ALC_LOOP_DRIVE_DB={drive}) and ran at fixed gain")
    return "; ".join(out)


# A direction active (samples above the simulator's activity threshold, the
# statistics' `duty`) for less than this fraction of a calibration run did not
# transmit. On the ALSA path it still reports a peak: the loopback's cold-start
# transient, which `robust_peak` falls back to when nothing follows it (up to full
# scale, duty near 1e-6). A VARA with no display gave a gain of 0.8912 that way.
# The value is the bakeoff campaign wrapper's (vet_calibration, 2026-10-05): the
# least active live direction in thirteen bench calibrations keyed 0.054.
CALIB_MIN_DUTY = 1e-3


def calib_rc_meaning(rc):
    """What an adapter's exit code says about a calibration run that did not
    end as a connected transfer (modem_adapter.run: 1 = no connect, and also
    Python's exit for any uncaught error, before or after the connect; 3 = a
    gate refused; 124 and the like = the hard kill, wherever the run was)."""
    return {1: "did not connect or failed", 3: "refused to run"}.get(
        rc, "was killed or crashed")


def calib_silent(stats):
    """True when a direction's statistics say it never transmitted. Statistics
    with no `duty` (nothing the simulator writes) are taken as live."""
    try:
        return "duty" in stats and float(stats["duty"] or 0) < CALIB_MIN_DUTY
    except (TypeError, ValueError):
        return False


_HD_BANNER = "half-duplex keying="
_PTT_KEY_RE = re.compile(r"channel_sim: \[ptt\] t=[\d.]+ ([ab]) key\s*$", re.M)
_COLL_RE = re.compile(r"channel_sim: \[collision\] t=[\d.]+ "
                      r"(?:(start)|end dur=(-?[\d.]+))\s*$", re.M)
_KEYING_BLANK = {"a_bursts": "", "b_bursts": "", "collisions": "", "collision_s": ""}


def file_sig(path):
    """What tells one writing of a file from the next without reading it: inode,
    size and modification time. None when it cannot be read."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def keying_cols(sim_log):
    """a_bursts, b_bursts, collisions, collision_s from the sim's LIVE log lines
    ([ptt] and [collision], written as they happen), not from the shutdown summary,
    which a killed sim never prints.

    "" for all four unless the log's banner says the sim was half-duplex (the only
    mode that keys and logs it): a missing or unreadable log, a sim that died before
    its banner, and full duplex are blank. With the banner, a 0 means nothing was
    counted.

    Each `start` is paired with the `end` that follows it. An episode closed with a
    duration of 0 or less is not counted: the sim logs one when the two PTTs change
    in the same block with no overlap (under lockstep the first direction's check
    reads the other station's flag from the block before). On the two real-time
    threads the check is unlocked and each thread stamps its own block count, so
    one overlap can be logged with two starts or two ends (read as one episode
    here) and an overlap shorter than a block can be stamped 0 or less and go
    uncounted. An overlap still open at the end of the log adds to `collisions`
    but not to `collision_s`."""
    try:
        with open(sim_log, errors="replace") as f:
            txt = f.read()
    except OSError:
        return dict(_KEYING_BLANK)
    if _HD_BANNER not in txt:
        return dict(_KEYING_BLANK)
    keys = [m.group(1) for m in _PTT_KEY_RE.finditer(txt)]
    n, secs, is_open = 0, 0.0, False
    for start, dur in _COLL_RE.findall(txt):
        if start:
            is_open = True                    # a second start is the same episode
        elif is_open:
            is_open = False
            if float(dur) > 0:
                n += 1
                secs += float(dur)
    return {"a_bursts": keys.count("a"), "b_bursts": keys.count("b"),
            "collisions": n + (1 if is_open else 0), "collision_s": round(secs, 3)}


def calib_peak(stats):
    """The peak --calibrate-pep scales to the target, from one direction's stats.

    Legacy: robust_peak (falling back to peak), as always. SIM_TX_CHAIN=rig: the
    RF envelope peak at the PA INPUT (pa_in_robust_peak). The PA output peak
    (robust_peak) cannot be used there: it is capped at VSAT, so a modem whose
    envelope already reaches VSAT at TXGAIN=1.0 would read as exactly full scale
    however far over it is, and come out over-driven by the difference. The input
    peak scales linearly with TXGAIN. With the default hard-limit PA and a target
    below VSAT the calibrated OUTPUT peak is then exactly the target; with a Rapp
    PA it is the target less the PA's compression at that level."""
    if "pa_in_robust_peak" in stats:
        return float(stats["pa_in_robust_peak"] or 0)
    return float(stats.get("robust_peak", stats.get("peak", 0)) or 0)


def cell_env(cell):
    """The environment a cell's chain is resolved from: the process environment
    with the cell's own `env` on top (as run_cell applies it)."""
    env = dict(os.environ)
    env.update({k: str(v) for k, v in (cell.get("env") or {}).items()})
    return env


def require_txgain_for_cells(modem, cells):
    """The campaign-start calibration gate: every chain the cells actually run
    must have its drive (require_txgain_or_die), and every cell's per-station
    drive must be declared for its chain. Returns {chain: one cell's env}.

    The cells decide, not the process environment: with rig the default, a spec
    whose every cell is an FM cell or names legacy never reads the rig gain file,
    and must not be refused for want of one. An empty spec falls back to the
    process environment's chain, as before."""
    if not cells:
        require_txgain_or_die(modem)
        return {resolved_tx_chain(): dict(os.environ)}
    by_chain = {}
    for c in cells:
        env = cell_env(c)
        chain = resolved_tx_chain(env)
        _require_station_gains_declared(chain, env)
        by_chain.setdefault(chain, env)
    for chain_env in by_chain.values():
        require_txgain_or_die(modem, chain_env)
    return by_chain


def _row_generation(row):
    """A row's harness generation as an int, or None when it does not say one
    (blank, or a value that is no whole finite number)."""
    try:
        v = float(str(row.get("rig_gen") or "").strip())
        return int(v) if v.is_integer() else None
    except (ValueError, OverflowError):
        return None


def _merged_row(row):
    """Whether a DictReader row has MORE fields than the header. A killed
    campaign can leave a last line with no line end; a runner from before
    2026-12-21 appended the next row onto it, and in the merged line every
    value past the join sits in the wrong column. Such a line is not read. A
    line that is only short (the cut-short line itself) keeps its fields in
    their own columns and is read for what it has."""
    return None in row


def refuse_other_generation(out):
    """Refuse to append to a corpus file that holds a row of another harness
    generation, older or newer, whatever chain its rows ran or this run names.

    RIG_GEN ties a row to the harness that produced it (rig_version), and a
    corpus file is one generation's. A campaign resumed after the tree moved
    to a new generation would otherwise put new rows after the old ones: each
    row labelled correctly, the file no longer one corpus. Nothing continues
    such a file, so the message offers no setting: a new file is the way on.

    Rows that say no generation are skipped: a blank value (a killed
    campaign's last line, cut short before that column, has none), a value
    that is no whole number, and a line with more fields than the header (a
    row an older runner merged onto a cut-short line). A file that is not
    empty and whose header has no rig_gen column is refused, rows or not:
    every skywave header has had the column, so this is not a file the runner
    can keep one generation in. A missing or empty file passes, and so does a
    header with the column and no rows. A file that cannot be read is refused
    with the reason, never a traceback."""
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        return
    seen = {}
    try:
        with open(out, newline="", errors="replace") as f:
            rd = csv.DictReader(f)
            has_col = "rig_gen" in (rd.fieldnames or [])
            for r in rd:
                gen = None if _merged_row(r) else _row_generation(r)
                if gen is not None:
                    seen[gen] = seen.get(gen, 0) + 1
    except (OSError, csv.Error) as e:
        raise SystemExit(
            f"sweep_runner: cannot read {out} to check its harness generation "
            f"({type(e).__name__}: {e}). Write to a new file.")
    if not has_col:
        raise SystemExit(
            f"sweep_runner: {out} is not empty and its header has no rig_gen "
            f"column, so its rows cannot say which harness generation produced "
            f"them. This skywave is generation {RIG_GEN} and will not append to "
            f"it. Write to a new file.")
    if set(seen) - {RIG_GEN}:
        counts = ", ".join(f"{n} row(s) of generation {g}" for g, n in sorted(seen.items()))
        raise SystemExit(
            f"sweep_runner: {out} holds {counts}, and this skywave is generation "
            f"{RIG_GEN}. A corpus file is one harness generation (rig_version), "
            f"and no setting continues a file across generations. Write to a "
            f"new file.")


def legacy_only_corpus_notes(out, cells):
    """Warning lines for a corpus of THIS generation that holds legacy rows and
    no rig row (legacy was named, or they are FM rows), when a cell of this run
    is rig only because no chain was named: the file is about to become mixed.
    Not refused, since the tx_chain column tells the rows apart, but said out
    loud. A file of another generation never gets here: refuse_other_generation
    stops the run first.

    A blank chain is a row that never reached the simulator and is skipped, as
    is a line with more fields than the header. A file with no tx_chain column
    gets no note: open_corpus refuses a rig row there."""
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        return []
    by_default = [c for c in cells
                  if tx_chain_source(cell_env(c)) == ("rig", "default")]
    if not by_default:
        return []
    n_legacy, n_other = 0, 0
    try:
        with open(out, newline="", errors="replace") as f:
            rd = csv.DictReader(f)
            if "tx_chain" not in (rd.fieldnames or []):
                return []
            for r in rd:
                chain = str(r.get("tx_chain") or "").strip().lower()
                if not chain or _merged_row(r):
                    continue
                if chain == "legacy":
                    n_legacy += 1
                else:
                    n_other += 1
    except (OSError, csv.Error):
        return []                     # refuse_other_generation has spoken, or will
    if n_legacy and not n_other:
        return [f"sweep_runner: WARNING {out} holds only legacy-chain rows, and "
                f"{len(by_default)} cell(s) of this run name no chain and run rig: "
                f"the corpus becomes mixed (the tx_chain column tells the rows apart)"]
    return []


def tx_chain_summary(cells):
    """Lines for the start of a run: which chain each group of cells resolved to,
    and why. Since RIG_GEN 9 a cell that names no chain runs rig, so a spec
    written earlier can run a chain its author did not mean; a cell labelled
    legacy that runs rig by default gets a warning line."""
    from skywave import txchain
    groups, warn = {}, []
    for idx, c in enumerate(cells):
        env = cell_env(c)
        chain, source = tx_chain_source(env)
        if source == "named":
            why = "named by SIM_TX_CHAIN"
        elif source == "profile":
            why = f"named by SIM_PROFILE={env.get('SIM_PROFILE', '').strip()}"
        elif chain == "legacy":
            why = ("no SIM_TX_CHAIN named: an FM port run keeps legacy"
                   if txchain.fm_port_on(env)
                   else "no SIM_TX_CHAIN named: a compliance run keeps legacy")
        else:
            why = "no SIM_TX_CHAIN named: the default since RIG_GEN 9"
        groups[(chain, why)] = groups.get((chain, why), 0) + 1
        # Only the case the generation change creates: a label that says legacy
        # on a cell that is rig because nothing named a chain. (`rig` is also the
        # word for the radio, so a label is never read the other way round, and
        # one that carries both words is a comparison, not a claim.)
        words = set(re.findall(r"[a-z]+", str(c.get("label") or "").lower()))
        if (chain, source) == ("rig", "default") and "legacy" in words \
                and "rig" not in words:
            warn.append(f"sweep_runner: WARNING cell {idx} is labelled "
                        f"{c.get('label')!r} but runs the rig transmit chain ({why})")
    lines = [f"sweep_runner: transmit chain {chain} for {n} cell(s) ({why})"
             for (chain, why), n in sorted(groups.items())]
    return lines + warn


class _CorpusWriter(csv.DictWriter):
    """The corpus writer. Before the FIRST row it writes into a file that was
    already there, it ends a last line that has no line end: a killed campaign
    can leave one, and the row appended would join it (one line with too many
    fields, the new row lost to every reader). The fragment stays a short line
    of its own. Done at the first row and not when the file is opened, so a
    run that is refused before it writes a row leaves the file byte for byte
    as it was. (A line cut inside a quoted field cannot be mended this way:
    the quote stays open and takes the next row with it.)"""

    def __init__(self, f, fieldnames, path=None, existing=False, **kw):
        super().__init__(f, fieldnames=fieldnames, **kw)
        self._file, self._path, self._check = f, path, existing

    def writerow(self, row):
        if self._check:
            self._check = False
            with open(self._path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                cut = f.read(1) not in (b"\n", b"\r")
            if cut:
                self._file.write("\r\n")
        return super().writerow(row)


def open_corpus(out, cols, required=()):
    """Open the corpus CSV for append and return (file, DictWriter).

    `required`: columns this run cannot do without. If an existing file's header
    lacks one, refuse instead of dropping it (a rig row appended to a corpus with
    no tx_chain column would be indistinguishable from the legacy rows around it).

    A new or empty file gets the current header. An existing file keeps ITS
    header: a resumed campaign whose file predates a column would otherwise
    append rows one field longer than the header and corrupt the file for every
    reader. Columns the old header lacks are dropped for that file, with a
    notice; start a new file to get them."""
    new = not os.path.exists(out) or os.path.getsize(out) == 0
    if not new:
        with open(out, newline="") as f:
            have = next(csv.reader(f), [])
        if have and have != list(cols):
            missing = [c for c in cols if c not in have]
            lost = [c for c in required if c in missing]
            if lost:
                raise SystemExit(
                    f"sweep_runner: {out} was started with an older column set that "
                    f"has no {', '.join(lost)} column, and this run needs it (a "
                    f"non-legacy transmit chain must be recorded per row). Write to "
                    f"a new file.")
            print(f"sweep_runner: {out} was started with an older column set; "
                  f"appending in ITS format (dropping {', '.join(missing) or 'nothing'}"
                  ") so the file stays rectangular", flush=True)
            fcsv = open(out, "a", newline="")
            return fcsv, _CorpusWriter(fcsv, have, path=out, existing=True,
                                       extrasaction="ignore")
    fcsv = open(out, "a", newline="")
    writer = _CorpusWriter(fcsv, cols, path=out, existing=not new)
    if new:
        writer.writeheader(); fcsv.flush()
    return fcsv, writer


def tx_chain_col(stats):
    """The transmit chain the row ACTUALLY ran, read back from the sim's own stats
    rather than from the env the runner believes it set: channel_sim writes
    `tx_chain` only when it is not the legacy chain, so stats without the key ran
    legacy. "" when there are no stats at all (the row never reached the sim)."""
    if not stats:
        return ""
    return str(stats.get("tx_chain", "legacy"))


def fade_resolved(env):
    """What channel_sim will ACTUALLY fade with: (name, delay_ms, doppler_hz).

    Mirrors channel_sim's resolution ladder -- SIM_FADE_SCHEDULE beats an explicit
    delay+doppler pair beats the named SIM_WATTERSON preset -- against the FINAL child
    env, so the corpus records what RAN rather than what the cell's first-class fields
    asked for. Each of those three can arrive by a route the cell dict never sees (an
    operator export, the cell `env` passthrough), and the two override paths are SILENT
    in channel_sim: a row named from the cell alone claims an intention.

    delay/doppler are "" when no single static pair applies -- a schedule sweeps through
    several, "off" fades not at all -- and are filled from watterson.PRESETS for a named
    preset so the columns mean the same thing however the fade was requested.

    Keep in sync with channel_sim's fade resolution: one contract in two places.
    """
    sched = env.get("SIM_FADE_SCHEDULE", "").strip()
    if sched:
        return "sched_" + sched.replace(",", "_").replace(":", ""), "", ""
    delay = env.get("SIM_FADE_DELAY_MS", "").strip()
    doppler = env.get("SIM_FADE_DOPPLER_HZ", "").strip()
    if delay and doppler:
        return f"custom_{delay}ms_{doppler}Hz", _num(delay), _num(doppler)
    name = env.get("SIM_WATTERSON", "off").strip().lower() or "off"
    from skywave import watterson          # lazy: keeps numpy off the launcher's path
    preset = watterson.PRESETS.get(name)   # None for "off" AND for an unknown name
    if preset is None:
        return name, "", ""
    return name, preset[0], preset[1]


def run_cell(modem, cell, rep, writer, fcsv, tag):
    cfg = resolve_adapter(modem)
    sigma = cell["sigma"]; cell_watt = cell.get("watterson", "off")
    payload = cell.get("payload", 4096); tmo = cell.get("timeout", 120)
    env = dict(os.environ)
    # setdefault (not unconditional assignment): an explicit operator override wins,
    # matching every other cell-env knob below (SIM_TR_UNKEY_MS, SIM_MAX_VIRTUAL_S, ...)
    # and the --calibrate-pep path above (line 258), which already does this.
    env.setdefault("SIM_HALF_DUPLEX", "1")
    env.setdefault("SIM_PTT", "1")
    # Instant T/R turnaround by default (a fair baseline). A non-zero deaf window only
    # modems with a turnaround gate survive, so it is held at 0 here; override via env
    # (SIM_TR_UNKEY_MS) for a T/R-penalty study.
    env["SIM_TR_UNKEY_MS"] = os.environ.get("SIM_TR_UNKEY_MS", "0")
    env["SIGMA"] = str(sigma)
    env["SIM_WATTERSON"] = cell_watt
    # Optional custom fade: an explicit delay+doppler pair overrides the named preset
    # (channel_sim takes its custom path when BOTH are set), for delay-spread sweeps.
    # Backward-compatible: only applied when the cell carries the fields.
    if "fade_delay_ms" in cell:
        env["SIM_FADE_DELAY_MS"] = str(cell["fade_delay_ms"])
    if "fade_doppler_hz" in cell:
        env["SIM_FADE_DOPPLER_HZ"] = str(cell["fade_doppler_hz"])
    if "atten_db" in cell:
        env["SIM_ATTEN_DB"] = str(cell["atten_db"])
    if "atten_schedule" in cell:
        env["SIM_ATTEN_SCHEDULE"] = str(cell["atten_schedule"])
    seed = cell_seed(cell, rep)
    env["SEED"] = str(seed)
    # Winlink-session cell (skywave/session.py): the preset fixes every byte, so the
    # row's payload is the preset's total, not the cell's `payload` field.
    if cell.get("session"):
        from skywave import session as wsession
        env["SKYW_SESSION"] = str(cell["session"])
        payload = len(wsession.payload(cell["session"], seed))
    # Signal-time budget parity: bound the run at the cell timeout in VIRTUAL seconds.
    # Only the lockstep sock loop reads SIM_MAX_VIRTUAL_S, so this is inert on the
    # real-time rig -- but on a virtual-clock transport the WALL timeout alone buys
    # timeout x speedup of signal time, and every marginal cell flips optimistic
    # (partial->ok) vs a real-time corpus (the virtval-2026-07-23 deep-AWGN artifact).
    # setdefault: an explicit operator export wins; a cell env (applied below) too.
    # A session cell's budget starts AFTER connect, and its connect can take
    # minutes at depth: cap the virtual run at budget + connect headroom so the
    # sim never stops before the session's own (bench-time) budget does.
    env.setdefault("SIM_MAX_VIRTUAL_S", str(tmo + 600 if cell.get("session") else tmo))
    # Per-cell channel env (SIM_* only; validated in main): impairments beyond the
    # first-class fields -- asymmetric SIM_SIGMA_AB/BA, SIM_TR_JITTER_MS, SIM_QRM_*,
    # a SIM_TR_UNKEY_MS override, ... Applied AFTER the runner defaults (so a cell
    # may override them) and BEFORE the adapter's extra_env (which stays last).
    env.update({k: str(v) for k, v in cell.get("env", {}).items()})
    # Fade provenance, resolved HERE and not earlier: SIM_FADE_SCHEDULE, an explicit
    # delay+doppler pair, and even SIM_WATTERSON itself can all arrive via the cell
    # `env` above -- and the schedule has NO first-class cell field, so `env` is its
    # only route. Resolving before this line recorded the cell's request, which is how
    # every scheduled-fade sweep landed in the corpus labelled "off".
    # _fnsafe because `watt` is also a log/npstats basename fragment below: a "/" in it
    # became a path separator and made every such cell fail at open() with ENOENT
    # (caught live 2026-07-25). The numbers live in their own typed columns, so the
    # descriptor is free to be a human/filename label rather than a parseable record.
    watt, fade_ms, fade_hz = fade_resolved(env)
    watt = _fnsafe(watt)
    # equal-PEP drive unless the launcher pinned TXGAIN itself (campaign_pep
    # does) or EQUAL_GAIN=1 requests the historical baseline.
    gain_chain = resolved_tx_chain(env)            # the chain the drive is chosen for
    if "TXGAIN" not in os.environ:
        env["TXGAIN"] = modem_txgain(modem, env)   # per chain: see txgain_path
    elif gain_chain != "legacy":
        require_txgain_or_die(modem, env)          # a pinned gain must name its chain
    _require_station_gains_declared(gain_chain, env)   # and so must a per-station one
    # The simulator makes the same demand of whoever starts it (channel_sim,
    # GAIN_CHAIN): a drive on a non-legacy chain must be declared for it. The
    # drives this cell carries so far have passed the checks above for
    # `gain_chain`, so the runner says so to the simulator, which inherits this
    # environment through the adapter. Two cases get NO declaration from here:
    #   * a legacy cell. Legacy needs none, and one left in the shell for
    #     another chain must not travel with a legacy gain: if the adapter's own
    #     environment then made the simulator run that chain, it would take the
    #     legacy number as declared.
    #   * a cell whose adapter entry sets a drive itself (extra_env is applied
    #     last, below, and was never checked). The entry declares its own drive
    #     (SKYW_TXGAIN_CHAIN beside it), or the simulator refuses it. An entry
    #     key that is empty or unity is no drive of the entry's own (an empty
    #     SIM_TXGAIN_B switches a profile's reverse drive off): the cell's other
    #     drives are the checked ones, and the declaration stays.
    _own_drive = _entry_drives(cfg["extra_env"])
    if gain_chain != "legacy" and not _own_drive:
        env["SKYW_TXGAIN_CHAIN"] = gain_chain
    else:
        env.pop("SKYW_TXGAIN_CHAIN", None)
        said = str(cfg["extra_env"].get("SKYW_TXGAIN_CHAIN", "")).strip().lower()
        if gain_chain != "legacy" and said != gain_chain:
            # The simulator will refuse this cell and say "set SKYW_TXGAIN_CHAIN".
            # In the shell that does nothing here, so say where it goes.
            print(f"sweep_runner: [{modem}] the adapter entry's extra_env sets "
                  f"{' and '.join(_own_drive)}, a drive the runner did not check and "
                  f"does not declare. On the {gain_chain} transmit chain the simulator "
                  f"refuses it unless that entry's extra_env also carries "
                  f"SKYW_TXGAIN_CHAIN={gain_chain} (a declaration in the shell does "
                  f"not cover an entry's drive).", flush=True)
    # Optional cell label, folded into the log/npstats basename: two cells that differ
    # only by `env` (e.g. moderate s4000 with and without T/R jitter) would otherwise
    # write the SAME files and silently clobber each other's logs and stats.
    label = _fnsafe(cell.get("label", ""))
    # NOTE: this uses the RESOLVED watt (fade_resolved, above), not the cell's raw
    # declared "watterson" -- a scheduled/custom fade's filename must name what
    # channel_sim actually ran. _cell_basename_declared (used by the load-time
    # uniqueness check) approximates with the declared field instead, since that
    # check runs before any env/fade resolution exists to consult.
    base = f"{tag}_{modem}_" + (f"{label}_" if label else "") + \
           f"s{sigma}_{watt}_p{payload}_r{rep}"
    log = os.path.join(LOGDIR, base + ".log")
    # Signal stats always on: the measured act_rms feeds the per-row snr3k.
    # Under BENCH_ROOT when NP_STATS_DIR is relative: that is where the simulator,
    # started there, writes them (an absolute NP_STATS_DIR is taken as it is).
    npstats = (os.path.join(BENCH_ROOT, os.environ["NP_STATS_DIR"],
                            f"{modem}_s{sigma}_r{rep}")
               if os.environ.get("NP_STATS_DIR")
               else os.path.join(LOGDIR, base + ".npstats"))
    env["NP_STATS"] = npstats
    # Per-cell channel_sim diagnostics, parked beside the cell's own log. The sim's
    # stdout/stderr is the only record of what the CHANNEL did as opposed to what the
    # modem did: the startup banner naming the resolved fade/rig/fx, SIM_KEYLOG, and the
    # fade-schedule transition timestamps that are the ground truth for scoring
    # mode-switch latency. bench_pipes defaults it to ONE /tmp/channel_sim.log and
    # truncates at every launch, so a whole campaign kept only its last cell's -- the
    # virtval-2026-07 scheduled-fade cells were unauditable for exactly that reason.
    # setdefault: an explicit operator export wins, and so does a cell `env` (applied
    # above), matching the SIM_MAX_VIRTUAL_S doctrine.
    # A fail_connect cell DOES still get a banner: on the sock path _sock_rig() only
    # waits for the two station PROCESSES to attach their audio sockets, which happens
    # before any modem link is attempted. Verified 2026-07-25 -- a cell whose station
    # died at TNC bind still logged "fade=schedule[...]" plus the transport error. The
    # file is empty only when neither station ever attached at all, since the sim blocks
    # in _sock_rig() until they do.
    env.setdefault("SIM_LOG", os.path.join(LOGDIR, base + ".sim.log"))
    env.update(cfg["extra_env"])
    kill = int(tmo) + kill_pad(cfg)
    stall_cfg = stall_config()      # validated once per cell; 0.0 = off
    stall_fired = False
    attempts = 2  # one extra try, consumed ONLY on a connect-type failure (Mercury HD race)
    if cell.get("session"):
        # A session's connect failure is part of the user's experience (11 of 25
        # real VARA connects ended in an error): never re-run it fresh and score
        # the second try as the cell (W-SESSION review M1).
        attempts = 1
    for att in range(attempts):
        # Never read statistics this attempt did not produce: a file left at the
        # path by an earlier run of the cell, by the attempt before a retry, or
        # (under NP_STATS_DIR) by another cell at the same sigma and rep would
        # fill this row's signal columns when this simulator writes none.
        for sfx in (".11", ".22"):
            try:
                os.remove(npstats + sfx)
            except OSError:
                pass
        # The sim log the keying columns read is NOT removed (SIM_LOG can be the
        # operator's own path): its signature now tells this attempt's log from
        # one an earlier run left there. The adapter runs in BENCH_ROOT, so a
        # relative SIM_LOG is the sim's file under it.
        sim_log = os.path.join(BENCH_ROOT, env["SIM_LOG"])
        sim_log_was = file_sig(sim_log)
        t0 = time.time()
        # The hard kill's wall instant, so an adapter can bound its own teardown
        # waits inside it (armstrong's orderly close, 2026-10-10).
        env["SKYW_KILL_AT"] = f"{t0 + kill:.3f}"
        # Stream + timestamp each line as it arrives ("[+12.345] <line>") instead of a
        # blind redirect: neither the adapters nor channel_sim stamp their own output, so
        # without this, "time to connect" cannot be recovered after the fact -- only
        # whichever numbers happen to reach a final RESULT line (RES_CONN, blank on any
        # row with no RESULT at all -- exactly the connect-then-no-decode case below).
        with open(log, "wb") as lf:
            # Wall anchor for the stamps below. Every captured line is stamped RELATIVE
            # to this attempt's t0, which on its own cannot be joined to the channel
            # sim's audio clock (its own log's [audio-clock] line is absolute wall).
            # score_transitions needs both to put fade transitions and modem events on
            # one axis. Carries no RESULT/CONNECTED/NOCONN token, so every existing
            # parser of this file ignores it.
            lf.write(f"[+{0.0:8.3f}] cell_t0 wall={t0:.3f} attempt={att}\n"
                     .encode("utf-8"))
            lf.flush()
            p = sp.Popen(["timeout", str(kill), *adapter_argv(cfg, payload, tmo)],
                        cwd=BENCH_ROOT, env=skywave.child_env(env),
                        stdout=sp.PIPE, stderr=sp.STDOUT, text=True, bufsize=1)
            # Truncating no-progress early-out (GEN2 §3): watch the tick stream
            # live; a trip reclaims time that was producing nothing. It NEVER
            # extends anything -- the hard `timeout` above is untouched.
            # No stall early-out on a session cell: think times, idle polls and a
            # slow-but-live turn deliver no bytes for minutes (W-SESSION review H3).
            watch = (StallWatch(stall_cfg)
                     if stall_cfg > 0 and not cell.get("session") else None)
            stall_fired = False
            chunks = []
            for raw_line in p.stdout:
                stamped = f"[+{time.time() - t0:8.3f}] {raw_line}"
                lf.write(stamped.encode("utf-8", errors="replace"))
                # Flush per line. Without this the 8 KB default buffer holds everything
                # until close, so a long cell's log sits at 0 bytes while it runs and
                # cannot be watched at all -- measured on the 2026-07-29 bench4
                # acceptance cell, empty for the first minute of a 254 s run. That
                # defeats the point of cadence PROGRESS ticks (telling a stalled
                # transfer from a slow one AS IT HAPPENS) and loses the whole log if
                # the process is killed. A few thousand lines per cell makes the cost
                # irrelevant next to seconds of airtime.
                lf.flush()
                chunks.append(stamped)
                if watch is not None and not stall_fired:
                    mprog = PROGRESS_RE.search(raw_line)
                    if mprog and watch.feed(float(mprog.group(1)),
                                            int(mprog.group(2))):
                        stall_fired = True
                        # Ground truth for scoring, stamped like the fade
                        # transitions: the trip instant on both axes.
                        lf.write(f"[+{time.time() - t0:8.3f}] STALL_EARLYOUT "
                                 f"t={mprog.group(1)}s stall_s={stall_cfg:g}\n"
                                 .encode("utf-8"))
                        lf.flush()
                        # SIGTERM the `timeout` wrapper -- it forwards TERM to
                        # the adapter, the same signal path as the hard kill,
                        # so teardown behavior is identical. Keep draining the
                        # pipe until EOF; between_cell_cleanup sweeps residue.
                        p.terminate()
            p.wait()
        el = round(time.time() - t0, 1)
        txt = "".join(chunks)
        if p.returncode == 3:
            # The adapter refused to run: a modem pin gate, a hard kill too
            # short for its connect window or session, or a setting it cannot
            # read (exit 3 is a configuration error, never a transfer outcome:
            # modem_adapter). It used to be
            # scored `fail`, like a modem that lost its payload, and the run went
            # on to the next cell. No row: nothing ran.
            # (each kept line carries the runner's "[+  0.123] " stamp)
            said = [re.sub(r"^\[\+[\d. ]+\]\s*", "", ln).strip()
                    for ln in txt.splitlines()]
            logp = os.path.join(LOGDIR, base + ".log")
            why = f"see {logp}"
            for i, ln in enumerate(said):
                if "KILL_BUDGET_SHORT" in ln or "FAIL:" in ln:
                    # A pin violation is a header and then one "- problem" line
                    # each (modem_provenance.gate): the problems say what does
                    # not match, so they go in the reason with the header.
                    more = []
                    for nxt in said[i + 1:]:
                        if not nxt.startswith("- "):
                            break
                        more.append(nxt[2:].strip())
                    why = (ln + (" " + "; ".join(more) if more else "")
                           + f" (log: {logp})")
                    break
            raise SystemExit(f"sweep_runner: [{modem}] the adapter refused to run "
                             f"this cell (exit 3): {why} -- a configuration error, "
                             f"not a result; no row is written and the run stops")
        curve = parse_progress(txt)
        got = tot = 0; dt = el; intact = "false"; gp = 0.0; peak = 0; sn = -99.0
        conn = ""    # blank = not reported (fail_connect row, or a pre-connect_s adapter)
        wall = ""    # blank = not reported (fail row, or a pre-wall_s adapter)
        mres = re.search(r"\bRESULT\b", txt)
        if mres:
            seg = txt[mres.start():mres.start() + 400]
            mb = RES_BYTES.search(seg)
            if mb: got, tot = int(mb.group(1)), int(mb.group(2))
            mi = RES_IN.search(seg);     dt = float(mi.group(1)) if mi else el
            mt = RES_INTACT.search(seg); intact = mt.group(1) if mt else "false"
            mg = RES_GP.search(seg);     gp = float(mg.group(1)) if mg else 0.0
            mp = RES_PEAK.search(seg);   peak = int(mp.group(1)) if mp else 0
            ms = RES_SN.search(seg);     sn = float(ms.group(1)) if ms else -99.0
            mc = RES_CONN.search(seg)
            if mc and float(mc.group(1)) >= 0:
                conn = float(mc.group(1))
            mw = RES_WALL.search(seg)
            if mw and float(mw.group(1)) >= 0:
                wall = float(mw.group(1))
            if got >= (tot or payload) and intact.lower() in ("true", "1"):
                status = "ok"
            elif got > 0:
                status = "partial"
            else:
                status = "fail"
        else:
            tot = payload
            got = resolve_got(txt, got, curve)   # e.g. a STALL_EARLYOUT kill: no RESULT
                                                  # line, but ticks show real bytes delivered
            status = "timeout" if p.returncode == 124 else (
                "fail_connect" if ("no CONNECT" in txt or "not listening" in txt
                                   or "not up" in txt or "NOCONN" in txt) else "fail")
        # A real partial/timeout at low SNR is a valid data point — only a bare connect
        # failure (no carrier acquired at all) is treated as a transient worth one retry.
        if status != "fail_connect" or att == attempts - 1:
            break
        # The retry reuses every path this attempt wrote: keep its evidence first
        # (adapter has exited; the next launch would truncate/remove all of it).
        # The progress CSV is not here: it is written once, after this loop, from
        # the LAST attempt's ticks, so no first-attempt copy exists to keep.
        kept = []
        # sim_log, not env["SIM_LOG"]: a relative one is the sim's file under
        # BENCH_ROOT, not a file of that name where the runner was started.
        for path in (log, sim_log, npstats + ".11", npstats + ".22"):
            if not os.path.isfile(path):       # missing, or a device (/dev/null)
                continue
            if path == sim_log and file_sig(sim_log) == sim_log_was:
                # Not written by this attempt (it failed before its simulator
                # opened the file): an earlier run's log, or the operator's own
                # file, is not this attempt's evidence and stays where it is.
                continue
            try:
                os.rename(path, f"{path}.att{att}")
                kept.append(f"{path}.att{att}")
            except OSError as e:
                print(f"    (could not keep {path} as .att{att}: {e})", flush=True)
        # Every kept file is named: under a shared SIM_LOG or NP_STATS_DIR a later
        # cell's retry replaces them, and this line is then the only record.
        # Whole paths: a kept SIM_LOG or statistics file can be in another
        # directory than the row log.
        note = ("; first attempt kept as " + ", ".join(kept) if kept else "")
        print(f"    (connect-fail; retry {att + 1}/{attempts - 1}{note})", flush=True)
        between_cell_cleanup()
    if att > 0 and status != "fail_connect":
        status += "+retry"
    # Acquisition, independent of decode outcome: a connect-then-no-decode row (VARA at
    # -16.5 dB in the FRINGE smoke -- CONNECTED, then zero bytes in the full 600 s budget)
    # has NO "RESULT" line at all, so `conn`/`wall` above stay blank and `status` reads
    # "timeout"/"fail" exactly like a row that never connected. Below the decode floor,
    # Arms A and B return identical zeros and stop being distinguishable -- these two
    # columns are what actually answers "did it acquire" in either arm.
    if modem == "freedata":
        connected, time_to_connect = True, ""     # no handshake distinct from the transfer
    else:
        mconn = CONNECTED_RE.search(txt)
        if mconn:
            connected = True
            line_start = txt.rfind("\n", 0, mconn.start()) + 1
            mts = LINE_TS_RE.match(txt[line_start:])
            time_to_connect = float(mts.group(1)) if mts else ""
        else:
            connected, time_to_connect = False, ""
    # Delivery curve, when the adapter was run with ticks on. Parked beside the cell's
    # log rather than folded into the row: the row is one line per (cell, rep) and the
    # curve is a series. The row carries the pointer + the one summary a scorer needs
    # without opening it. Written from the LAST attempt's output, same as `log`
    # (`curve` itself was already computed inside the attempt loop, from the same
    # `txt` -- reused here rather than reparsed).
    progress_log = ""
    if curve:
        progress_log = os.path.basename(
            write_progress_curve(os.path.join(LOGDIR, base + ".progress.csv"), curve))
    stats = read_np_stats(npstats)
    if stats and tx_chain_col(stats) != gain_chain:
        # e.g. an adapter's extra_env (applied last) changed the chain. The row's
        # tx_chain column tells the truth; its gain was chosen for the other chain.
        print(f"[{modem}] WARNING: drive was chosen for tx_chain={gain_chain} but "
              f"the sim ran {tx_chain_col(stats)} -- this row is mis-driven",
              flush=True)
    both = read_np_stats_both(npstats)
    unlevelled = alc_unlevelled_warning(both)
    if unlevelled:
        # The row's alc_cut_db is the data-heavy direction's only; this covers
        # either station. alc_min_drive_db carries the figure.
        print(f"[{modem}] WARNING: {unlevelled} -- the loop did not level this "
              f"row (alc_min_drive_db)", flush=True)
    act_rms = round(float(stats.get("act_rms", 0.0)), 1)
    gain = env.get("TXGAIN", "1.0")
    snr = snr3k_measured(act_rms, sigma)
    if snr is None:
        snr = snr3k_nominal(sigma, gain)
    # act_rms is measured pre-ATTEN (_accum runs in tx_shape(), before the deliver_block
    # ATTEN stage -- see channel_sim.py's SIM_ATTEN_DB doc), so it overstates the delivered
    # SNR by exactly the attenuation. Correct it here rather than in the accumulator, so
    # the TX-stats/PAPR pipeline (calibration, etc.) stays untouched.
    atten_db = float(env.get("SIM_ATTEN_DB", "0.0") or "0.0")
    sched = env.get("SIM_ATTEN_SCHEDULE", "").strip()
    if sched:
        # A stepped schedule: the row carries its HOLD value (the last segment,
        # where a transfer spends its tail) and the transitions are ground truth
        # in the sim log. The cell's label names the arm.
        # not from channel_sim: importing that module here would run the
        # simulator's configuration checks against the runner's shell
        from skywave.atten_schedule import parse_atten_schedule
        atten_db = parse_atten_schedule(sched)[-1][0]
    if atten_db:
        snr = round(snr - atten_db, 1)
    row = {"modem": modem, "tag": tag, "sigma": sigma, "snr3k": snr,
           "act_rms": act_rms, "txgain": gain,
           "watterson": watt, "payload": payload, "rep": rep,
           "got": got, "total": tot or payload, "intact": intact,
           "goodput": round(gp, 2), "peak_bps": peak, "sn_med": sn,
           "elapsed": el, "status": status, "rc": p.returncode,
           "log": os.path.basename(log), "rig_gen": RIG_GEN,
           "connect_s": conn, "label": label, "wall_s": wall,
           "fade_delay_ms": fade_ms, "fade_doppler_hz": fade_hz,
           "atten_db": atten_db,
           "connected": connected, "time_to_connect": time_to_connect,
           # The channel_sim SEED this row ACTUALLY ran under (cell_seed):
           # the shared 1234 + 7*rep, or the per-channel block when the cell
           # opted in. Recorded so a scorer can tell shared from per-channel
           # seeding without the spec (results_schema changelog).
           "seed": seed,
           # F.1487 Annex 3 s6 statistical-coverage bookkeeping: independent
           # fade states this row sampled (channel seconds x Doppler spread).
           # A result is ensemble-converged when the SUM over its reps
           # reaches ~3000; scorers aggregate, this column just makes the
           # arithmetic visible per row. "" for no-fade rows or missing wall.
           "fade_units": (round(float(wall) * float(fade_hz), 1)
                          if (wall != "" and fade_hz not in ("", None, 0.0))
                          else ""),
           # ITU-R F.520-2 2.7 kHz noise-reference-bandwidth SNR (see
           # results_schema changelog): snr3k + 10*log10(3000/2700).
           "snr2k7": (round(snr + 0.46, 1) if snr is not None else ""),
           # Byte-vs-time delivery curve: the sidecar's basename ("" when ticks were
           # off), and the longest no-progress span in it. See parse_progress/
           # stall_seconds and the results_schema changelog.
           "progress_log": progress_log, "stall_s": stall_seconds(curve),
           # The early-out's ALWAYS-ON harm counter (2026-08-17): the longest
           # no-progress gap this row RECOVERED from. Read against
           # SKYW_STALL_S -- a value at or above the window means the
           # early-out would have killed a transfer that came back. Replaces
           # the retired synthetic blackout wrongness cell; see
           # recovered_gap_seconds.
           "max_recovered_gap": recovered_gap_seconds(curve),
           # Early-out provenance (GEN2 §3.2): three-state stopped_early so a
           # scorer can tell "not armed" ("") from "armed, did not fire"
           # ("false"); ceiling_s = the budget this row ACTUALLY ran under,
           # so a censoring scorer never has to infer it from spec files.
           "stopped_early": ("true" if stall_fired
                             else ("false" if stall_cfg > 0 else "")),
           "ceiling_s": float(tmo),
           # Equal-PEP per-row verification (GEN2 §5.1): the shared-calibration
           # peak gate reads these instead of trusting the calibration held.
           **peak_cols(stats),
           # Which transmit chain ran (SIM_TX_CHAIN). rig_gen does not separate
           # them, and peak_dbfs/papr_db/act_rms/snr3k are measured at different
           # points under each -- see the results_schema changelog.
           "tx_chain": tx_chain_col(stats),
           **drive_cols(stats),
           # Every station, not only the data-heavy one: the least drive over
           # the ALC loop's level. At or under 0, a station ran unlevelled.
           **alc_reach_col(both),
           # Keying counted from the sim's own log lines (see keying_cols); blank
           # when this attempt wrote no sim log (the file is as it was before it).
           **(keying_cols(sim_log) if file_sig(sim_log) != sim_log_was
              else _KEYING_BLANK)}
    writer.writerow(row); fcsv.flush()
    lbl = f" [{label}]" if label else ""
    print(f"[{modem}]{lbl} s={sigma}({row['snr3k']}dB) {watt} p={payload} r{rep}: "
          f"{status:12} gp={gp:6.1f} B/s  ({el:.0f}s)", flush=True)
    return row


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("--calibrate-pep", "--calibrate-pep-stressed"):
        # --calibrate-pep <modem> [target_dbfs=-1] [payload=1500] [timeout=70]  (clean run)
        # --calibrate-pep-stressed <modem> [target_dbfs=-1]  (max peak over a mode ladder)
        stressed = sys.argv[1] == "--calibrate-pep-stressed"
        if len(sys.argv) < 3:
            sys.exit(f"usage: sweep_runner.py {sys.argv[1]} <modem> [target_dbfs]"
                     + ("" if stressed else " [payload] [timeout]"))
        modem = sys.argv[2]
        resolve_adapter(modem)      # fail fast with the known-modem list on a typo
        target = float(sys.argv[3]) if len(sys.argv) > 3 else -1.0
        between_cell_cleanup()
        if stressed:
            # a bigger payload so the rate controller climbs to the top mode on the clean
            # cell, and a generous per-cell timeout for the slow fading cell
            return calibrate_pep(modem, target, payload=8192, timeout=200,
                                 conditions=STRESS_LADDER)
        payload = int(sys.argv[4]) if len(sys.argv) > 4 else 1500
        timeout = int(sys.argv[5]) if len(sys.argv) > 5 else 70
        return calibrate_pep(modem, target, payload, timeout)
    modem, spec, out = sys.argv[1], sys.argv[2], sys.argv[3]
    tag = sys.argv[4] if len(sys.argv) > 4 else "sw"
    resolve_adapter(modem)          # fail fast with the known-modem list on a typo
    cells = json.load(open(spec))
    # Fail fast on a malformed spec BEFORE any cell runs -- a bad env key surfacing at
    # cell 40 of an overnight campaign wastes the night. Cell env is restricted to
    # SIM_* so a spec cannot silently override provenance-critical vars (SEED, TXGAIN,
    # NP_STATS); those stay owned by the runner.
    for idx, c in enumerate(cells):
        if "sigma" not in c:
            raise SystemExit(f"sweep_runner: cell {idx} in {spec} missing 'sigma'")
        # A custom-fade value is float()d by channel_sim AND interpolated into the log
        # basename, so a non-numeric one is two failures waiting to happen (ValueError
        # in the child; a "/" turning the basename into a path). Reject it here, at
        # load, rather than at cell 40 of an overnight campaign. "" is the legal unset
        # sentinel (channel_config uses it for these fields), so it skips the check.
        for k in ("fade_delay_ms", "fade_doppler_hz"):
            if str(c.get(k, "")).strip():
                try:
                    float(c[k])
                except (TypeError, ValueError):
                    raise SystemExit(f"sweep_runner: cell {idx} in {spec}: {k} must be "
                                     f"a number (got {c[k]!r})")
        if c.get("session"):
            from skywave import session as wsession
            if c["session"] not in wsession.PRESETS:
                raise SystemExit(f"sweep_runner: cell {idx} in {spec}: unknown session "
                                 f"preset {c['session']!r} (known: {sorted(wsession.PRESETS)})")
        bad = [k for k in c.get("env", {}) if not k.startswith("SIM_")]
        if bad:
            raise SystemExit(f"sweep_runner: cell {idx} in {spec}: env keys must start "
                             f"with SIM_ (got {', '.join(bad)})")
        validate_rep_base(c, idx, spec)
    # A cell may pick its own transmit chain through `env`, and each chain has its
    # own calibration file. Check every chain the cells run NOW: the per-cell check
    # in modem_txgain is the backstop, not the place to find out at cell 40.
    # One corpus file, one harness generation. Before the gain-file gate: a
    # resumed campaign is told about its file first, not sent to calibrate for
    # rows it cannot add.
    refuse_other_generation(out)
    by_chain = require_txgain_for_cells(modem, cells)
    corpus_notes = legacy_only_corpus_notes(out, cells)
    # Basename-collision fail-fast (owner review, FRINGE campaign, 2026-07-26): a cell
    # list where two (cell, rep) pairs agree on tag/sigma/watterson/payload/rep but
    # differ only by an unlabeled knob (atten_db was the case that surfaced this) write
    # the SAME log/npstats path and silently clobber each other -- only the LAST such
    # cell's artifacts survive. Catch it here, at load, instead of discovering it after
    # a multi-hour campaign that a "label" field would have fixed for one line of JSON.
    seen = {}
    for idx, c in enumerate(cells):
        for rep in rep_range(c):
            key = _cell_basename_declared(tag, modem, c, rep)
            if key in seen:
                raise SystemExit(
                    f"sweep_runner: basename collision in {spec}: cell {seen[key]} and "
                    f"cell {idx} (rep {rep}) both resolve to '{key}' -- add a "
                    f"distinguishing \"label\" field to at least one of them")
            seen[key] = idx
    # Column order is owned by results_schema (the versioned corpus contract, B4) so a
    # rename can't silently desync the writer from downstream readers.
    cols = COLUMNS
    # size==0, not just non-existence: a caller that pre-touches/truncates `out`
    # (e.g. crossmodem_launch.sh's smoke gate does `: > "$SMOKE_CSV"`) leaves a
    # 0-byte file that os.path.exists() sees as "already there", so the header
    # never gets written and every downstream DictReader silently sees zero rows.
    fcsv, writer = open_corpus(
        out, cols, required=("tx_chain",) if set(by_chain) - {"legacy"} else ())
    n = sum(len(rep_range(c)) for c in cells)
    # Drop the versioned schema + provenance sidecar next to the corpus. Idempotent,
    # so a resumed run refreshes it. External consumers read_manifest()/read_corpus() it.
    # A resumed corpus that kept an older header (open_corpus) must not get a
    # manifest declaring columns its rows do not have.
    kept = ({} if list(writer.fieldnames) == list(cols) else
            {"columns": list(writer.fieldnames),
             "column_types": {k: COLUMN_TYPES[k].__name__
                              for k in writer.fieldnames if k in COLUMN_TYPES}})
    write_manifest(out, schema=RESULTS_SCHEMA, modem=modem, tag=tag,
                   spec=os.path.basename(spec), cells=len(cells), runs=n,
                   bench_root=BENCH_ROOT, rig_gen=RIG_GEN, **kept)
    print(f"=== {modem}: {len(cells)} cells, {n} runs -> {out} (tag={tag}) ===", flush=True)
    for line in tx_chain_summary(cells) + corpus_notes:
        print(line, flush=True)
    between_cell_cleanup()
    i = 0
    for c in cells:
        for rep in rep_range(c):
            i += 1
            print(f"--- run {i}/{n} ---", flush=True)
            try:
                run_cell(modem, c, rep, writer, fcsv, tag)
            except Exception as e:
                print(f"[{modem}] cell EXCEPTION: {e}", flush=True)
            between_cell_cleanup()
    fcsv.close()
    print(f"=== {modem} DONE ===", flush=True)


if __name__ == "__main__":
    sys.exit(main())
