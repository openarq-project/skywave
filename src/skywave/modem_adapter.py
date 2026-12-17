#!/usr/bin/env python3
"""ModemAdapter -- the documented Device-Under-Test contract for the channel_sim
harness.

WHY. The harness already drives several modems (vara, mercury, freedata, ardop, and
others) through the shared half-duplex channel sim, one hand-written `*_arq_pipe.py`
per modem. Those adapters share a lifecycle but were copy-pasted, and their only output
contract is a `RESULT`-line format that sweep_runner scrapes with regexes. This module
turns that IMPLICIT, copy-pasted contract into an EXPLICIT one: a base class that owns the
shared lifecycle (channel launch, PTT relay, payload, timing, result emission, teardown)
and a small set of modem-specific hooks a new project fills in. Write ONE adapter -> get
the whole channel + transport + campaign + scoring stack.

TIGHT INTEGRATION PRESERVED. The base emits the EXACT `RESULT: ...` line the existing
sweep_runner already parses (RES_BYTES/RES_IN/RES_INTACT/RES_GP/RES_PEAK/RES_SN), so an
adapter written on this base is a drop-in for the current framework -- AND it additionally
emits a structured `RESULT_JSON {...}` line as the forward contract. The existing
hand-written adapters are unchanged; this is an additive, opt-in base they can migrate
onto incrementally.

THE CONTRACT (see MODEM-ADAPTER-CONTRACT.md for the full spec):
  INPUT   argv: [payload_bytes] [timeout_s];  env: SIGMA TXGAIN SEED NP_STATS
          SIM_HALF_DUPLEX SIM_PTT SIM_WATTERSON (+ any SIM_* the channel reads) and the
          adapter's own <MODEM>_BIN. All parsed once into AdapterConfig.
  HOOKS   start_stations / wait_ready / link_connect / transfer  (+ optional
          preclean_patterns / on_line / teardown_stations / telemetry).
  OUTPUT  AdapterResult -> a `RESULT:` line (framework-compatible) + `RESULT_JSON` line.
          A connect failure calls fail_connect() which prints the NOCONN token
          sweep_runner classifies as `fail_connect`.

A runnable reference adapter (in-process fake modem, no ALSA/subprocess) lives in
adapters/example.py -- copy it as a starting point.
"""
import abc
import json
import math
import os
import signal
import statistics
import subprocess as sp
import sys
import time
import traceback
from dataclasses import dataclass, field, asdict

import numpy as np

from skywave import bench_pipes

RESULT_SCHEMA = "modem-adapter-result/1"


@dataclass
class AdapterConfig:
    """Everything the framework hands an adapter, parsed once from argv + env. This
    dataclass IS the documented input surface -- add a field here (not an ad-hoc
    os.environ.get deep in adapter code) when the contract grows a knob."""
    payload_bytes: int = 4096
    timeout_s: float = 120.0
    sigma: str = "0"                 # noise std (int16 LSBs); passed through to channel_sim
    txgain: str = "1.0"              # equal-PEP drive (the chain's results/<modem>_txgain[.rig].txt)
    seed: int = 1234
    np_stats: str = ""               # signal-stats sidecar prefix (channel_sim writes it)
    half_duplex: bool = False
    ptt: bool = False
    watterson: str = "off"
    # Cadence (s) for the PROGRESS byte-vs-time ticks ModemAdapter.progress() emits.
    # 0 = off (the pre-2026-07-29 behaviour: a transfer is silent between its "sent"
    # line and its RESULT line). See ModemAdapter.progress for why this exists.
    progress_s: float = 0.0
    # Winlink-session preset (skywave/session.py). "" = the classic one-way transfer;
    # set, the preset fixes the bytes (argv payload ignored) and the session engine
    # replaces transfer() through the adapter's session_endpoints() hook.
    session: str = ""
    env: dict = field(default_factory=dict)   # full env, for passthrough to channel_sim

    @classmethod
    def from_env(cls, argv=None, env=None):
        argv = list(sys.argv[1:] if argv is None else argv)
        e = dict(os.environ if env is None else env)

        def g(k, d):
            return (e.get(k, d) or d).strip()

        def num(kind, what, text):
            # a refusal has to say which setting it was (run_adapter prints it)
            try:
                return kind(text)
            except ValueError:
                raise ValueError(f"{what}{text!r}: not "
                                 + ("a whole number" if kind is int else "a number")
                                 ) from None
        return cls(
            payload_bytes=num(int, "payload size ", argv[0]) if len(argv) > 0 else 4096,
            timeout_s=num(float, "timeout ", argv[1]) if len(argv) > 1 else 120.0,
            sigma=g("SIGMA", "0"),
            txgain=g("TXGAIN", "1.0"),
            seed=num(int, "SEED=", g("SEED", "1234") or "1234"),
            np_stats=g("NP_STATS", ""),
            half_duplex=g("SIM_HALF_DUPLEX", "0") == "1",
            ptt=g("SIM_PTT", "0") == "1",
            watterson=g("SIM_WATTERSON", "off"),
            progress_s=num(float, "SKYW_PROGRESS_S=", g("SKYW_PROGRESS_S", "0") or "0"),
            session=g("SKYW_SESSION", ""),
            env=e,
        )


@dataclass
class AdapterResult:
    """The measured outcome of one transfer. `result_line()` is the framework-compatible
    stdout contract sweep_runner parses; `as_dict()` is the structured forward contract."""
    got: int
    total: int
    seconds: float
    intact: bool
    goodput: float
    peak_bitrate: int = 0
    sn_med: float = -99.0
    # Wall-clock spent in link_connect() (handshake incl. its retries). `seconds` starts
    # AFTER the link is up, so without this the corpus cannot show connect robustness --
    # a headline separator between modems. -1.0 = not measured (a hand-rolled adapter
    # that predates the field); the base class always fills it.
    connect_s: float = -1.0
    # The transfer window in WALL seconds, measured alongside the bench_time() window.
    # On a real-time adapter the two agree; on a virtual-clock adapter (bench_time()
    # returns signal time) wall_s is the compressed wall duration, so the corpus
    # carries the speedup measurement (seconds / wall_s) per run instead of it being
    # reconstructed from tee timestamps. -1.0 = not measured (pre-wall_s adapter);
    # the base class always fills it.
    wall_s: float = -1.0

    def result_line(self) -> str:
        # EXACT tokens sweep_runner's RES_* regexes match; do not reorder/rename casually.
        # Tokens are append-only: connect= added 2026-07-21, wall= added 2026-07-23
        # (older parsers skip unknown trailing tokens).
        return (f"RESULT: {self.got}/{self.total} B in {self.seconds:.1f}s "
                f"intact={self.intact} goodput={self.goodput:.1f} B/s "
                f"| peak_bitrate={self.peak_bitrate}bps | SN_med={self.sn_med:.1f} "
                f"| connect={self.connect_s:.1f}s | wall={self.wall_s:.1f}s")

    def as_dict(self) -> dict:
        d = {"schema": RESULT_SCHEMA}
        d.update(asdict(self))
        return d


class ModemAdapter(abc.ABC):
    """Base class encoding the shared adapter lifecycle. Subclass and implement
    the four abstract hooks; override the optional ones as needed. Then:

        if __name__ == "__main__":
            sys.exit(run_adapter(MyAdapter))
    """

    name = "modem"
    ready_timeout_s = 15.0           # how long to wait for both stations to accept control
    connect_timeout_s = 140.0        # overall budget for link_connect (incl. its retries)

    # Per-CONNECT-attempt window, for adapters whose link_connect loops CONNECT/ABORT.
    # None = this adapter has no window knob. An adapter that sets attempt_s calls
    # _connect_window_from_env() from its __init__; unset env leaves its instrument
    # byte-identical.
    attempt_s = None
    attempts = 3
    attempt_pause_s = 3.5            # the ABORT/LISTEN pause between failed attempts

    def __init__(self, cfg: AdapterConfig):
        self.cfg = cfg
        self._sim = None             # channel_sim Popen (a session leader); torn down in run()
        self._stations = []          # station process handles the base SIGTERMs on teardown
        self.modes = []              # telemetry: observed bitrates (peak_bitrate = max)
        self.snrs = []               # telemetry: observed SN samples (sn_med = median)
        self._prog_t0 = None         # transfer-start mark; None = progress() is a no-op
        self._prog_next = float("inf")
        # Modem-attributable connect timing on bench_time(): the FIRST "CONNECT ..."
        # command an adapter sends (note_cmd) and the first "CONNECTED" control line
        # (on_line). connect_s (base) is the whole link_connect() wall window, which
        # includes adapter-side sleeps/MYCALL/LISTEN/settle that differ per adapter;
        # a session's total_s uses this instead (winlink-session DESIGN.md §3).
        self._t_connect_cmd = None
        self._n_connect_cmds = 0
        self._session_t0 = self._session_t_end = None    # set by session.run_session
        self._connected_at = {}      # station -> bench_time of its first CONNECTED line

    def _connect_window_from_env(self):
        """SKYW_<NAME>_ATTEMPT_S / SKYW_<NAME>_ATTEMPTS: the per-attempt CONNECT window
        and attempt count (first Mercury, 2026-10-17; armstrong and VARA 2026-10-19,
        whose deep floors the fixed window censored). Silent, and the instrument
        unchanged, when neither is set.

        A value that cannot be read or is out of range is a configuration error:
        one `<NAME>_CONNECT_WINDOW FAIL:` line and exit 3, which the runner quotes
        before it stops with no row. It used to raise ValueError, which exits 1:
        the runner scored that as a failed row and went on to the next cell."""
        up = self.name.upper()
        a = os.environ.get(f"SKYW_{up}_ATTEMPT_S", "").strip()
        n = os.environ.get(f"SKYW_{up}_ATTEMPTS", "").strip()
        if not a and not n:
            return
        try:
            attempt_s = float(a) if a else self.attempt_s
            attempts = int(n) if n else self.attempts
            ok = math.isfinite(attempt_s) and attempt_s > 0 and attempts >= 1
        except ValueError:
            ok = False
        if not ok:
            said = " / ".join(f"SKYW_{up}_{k}={v!r}"
                              for k, v in (("ATTEMPT_S", a), ("ATTEMPTS", n)) if v)
            print(f"{up}_CONNECT_WINDOW FAIL: {said}: need a window in seconds "
                  f"above 0 and a whole number of attempts, at least 1", flush=True)
            raise SystemExit(3)
        self.attempt_s, self.attempts = attempt_s, attempts
        # Each failed attempt costs its window plus the ABORT/LISTEN pause; the budget
        # never shrinks below the adapter's own default.
        self.connect_timeout_s = max(type(self).connect_timeout_s,
                                     self.attempts * (self.attempt_s + self.attempt_pause_s) + 5.0)
        print(f"{self.name} connect window: attempts={self.attempts} attempt_s={self.attempt_s:g} "
              f"budget_s={self.connect_timeout_s:g}", flush=True)
        # Fail closed if the runner's hard kill cannot hold the widened budget: a row
        # SIGTERMed mid-transfer would score as 'timeout', silently. Same exit code as
        # the pin gate (3): a configuration error, not a transfer outcome.
        kill_at = os.environ.get("SKYW_KILL_AT", "").strip()
        if kill_at:
            need = (self.ready_timeout_s + self.connect_timeout_s
                    + float(self.cfg.timeout_s) + 15.0)
            have = float(kill_at) - time.time()
            if have < need:
                print(f"{up}_KILL_BUDGET_SHORT have={have:.0f}s need={need:.0f}s: "
                      f"raise SKYW_KILL_PAD_EXTRA by >= {need - have:.0f}", flush=True)
                raise SystemExit(3)

    # ---------------- modem-specific hooks ----------------
    def preclean_patterns(self):
        """pkill -9 -f patterns to clear stale processes before launch. MUST NOT match
        this adapter's own cmdline (the self-kill trap; see sweep_runner KILL_PATS)."""
        return []

    @abc.abstractmethod
    def start_stations(self):
        """Launch the two modem instances wired to the channel transport. Append each
        process handle to self._stations so the base tears them down."""

    @abc.abstractmethod
    def wait_ready(self, deadline: float) -> bool:
        """Return True once both stations accept control connections (poll until deadline)."""

    @abc.abstractmethod
    def link_connect(self, deadline: float) -> bool:
        """Bring up the ARQ link A<->B (handshake, retries as the protocol needs). Return
        True when connected. Call self.on_line(station, line) for every control line so
        PTT is relayed to the channel and telemetry is scanned."""

    @abc.abstractmethod
    def transfer(self, payload: bytes, deadline: float) -> bytes:
        """Send `payload` A->B and return the bytes received at B, stopping at len(payload)
        or `deadline`. Keep calling self.on_line(...) for control traffic during the pump."""

    def teardown_stations(self):
        """Default: SIGTERM every launched station. Override for modem-specific cleanup."""
        for p in self._stations:
            try:
                p.send_signal(signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass

    def scan_telemetry(self, station: str, line: str):
        """Optional: pull bitrate/SN out of a control line into self.modes/self.snrs."""

    # ---------------- shared machinery ----------------
    def launch_channel(self):
        """Start the shared half-duplex channel sim (owns the transport). Override with a
        no-op for modems whose channel persists across cells (e.g. VARA)."""
        self._sim = bench_pipes.launch_channel_sim()

    def teardown_channel(self):
        if self._sim is not None:
            try:
                os.killpg(os.getpgid(self._sim.pid), 9)
            except (OSError, ProcessLookupError):
                pass

    def on_line(self, station: str, line: str):
        """Handle one control line from a station: relay PTT to the channel (real-PTT HD)
        and scan telemetry. Adapters call this for every line they read."""
        bench_pipes.fwd_ptt(self._sim, station, line)
        self.scan_telemetry(station, line)
        if station not in self._connected_at and line.startswith("CONNECTED"):
            self._connected_at[station] = self.bench_time()

    def note_cmd(self, station: str, cmd: str):
        """Adapters call this for every control command they send (their _snd). Only
        the first CONNECT is kept: the user-visible connect starts there, retries
        included."""
        if cmd.startswith("CONNECT "):
            self._n_connect_cmds += 1
            if self._t_connect_cmd is None:
                self._t_connect_cmd = self.bench_time()

    # Winlink-session role map: (caller station, answerer station). The CALLER is the
    # station that sends CONNECT. The contract's A/B letters do not fix it (armstrong's
    # A calls; vara/mercury's B calls), so each adapter states it.
    session_roles = ("B", "A")

    def _session_timing(self):
        """The session's headline clock, all on bench_time() (review H1):
        total_s = first CONNECT command -> last turn delivered, in ABSOLUTE bench
        time, so nothing is double-counted whichever station reports CONNECTED
        first (VARA's answerer does, by ~0.65 s) and no harness step before the
        first CONNECT (MYCALL/LISTEN/sleeps, which differ per adapter) is in it.
        connect_modem_s = first CONNECT -> the CALLER's CONNECTED (what Pat sees).
        Values that are not plausible durations (a wall-clock fallback mixed with
        virtual time) are reported as None, never as numbers."""
        def dur(a, b):
            if a is None or b is None:
                return None
            d = b - a
            return round(d, 3) if 0 <= d < 1e5 else None
        tc = self._t_connect_cmd
        tk = self._connected_at.get(self.session_roles[0])
        return {"connect_modem_s": dur(tc, tk),
                "total_s": dur(tc, self._session_t_end),
                "session_s": dur(self._session_t0, self._session_t_end),
                "connected_to_start_s": (round(self._session_t0 - tk, 3)
                                         if tk is not None and self._session_t0 is not None
                                         else None),
                "connect_cmds": self._n_connect_cmds}

    def _session_kill_budget_ok(self):
        """Fail closed when the runner's hard kill (SKYW_KILL_AT) cannot hold the
        whole session cell: ready + connect budget + session budget + teardown.
        A row killed mid-session has no RESULT and silently scores 'timeout',
        and the shortfall differs per modem (review H2: VARA's 80 s pad)."""
        kill_at = self.cfg.env.get("SKYW_KILL_AT", "").strip()
        if not kill_at:
            return True
        need = (self.ready_timeout_s + self.connect_timeout_s + float(self.cfg.timeout_s)
                + float(getattr(self, "session_teardown_s", 30.0)))
        have = float(kill_at) - time.time()
        if have < need:
            print(f"SESSION_KILL_BUDGET_SHORT have={have:.0f}s need={need:.0f}s: "
                  f"raise SKYW_KILL_PAD_EXTRA by >= {need - have:.0f}", flush=True)
            return False
        return True

    def session_endpoints(self):
        """Winlink-session hook: return (caller_data_sock, answerer_data_sock), both
        connected, AFTER link_connect(). The engine sets them non-blocking and also
        pumps every control socket in self.nm (self.buf holds their partial lines).
        An adapter that does not implement it cannot run a SKYW_SESSION cell."""
        raise NotImplementedError(f"{self.name}: no session_endpoints() hook")

    def make_payload(self) -> bytes:
        """Incompressible, seed-deterministic payload (so paired-seed A/B sees identical
        bytes). Real adapters may override (e.g. os.urandom for a non-reproducible run)."""
        return np.random.default_rng(self.cfg.seed).bytes(self.cfg.payload_bytes)

    def bench_time(self) -> float:
        """The timeline `seconds`/`goodput` are measured on (seconds). Default: wall
        clock, correct for every real-time transport. Virtual-clock adapters override
        to return SIGNAL time, so the reported numbers are real-time equivalent
        (pace-invariant): a 10x-paced run and a 1x run of the same link report the
        same goodput. Only differences of this value are used, never absolutes."""
        return time.time()

    def progress(self, got: int):
        """Emit a `PROGRESS t=<s> bytes=<n>` tick, at most one per cfg.progress_s.

        Adapters call this from inside their transfer() pump; it is a no-op unless
        SKYW_PROGRESS_S is set. Two things depend on the byte-vs-time curve these
        ticks form, and neither is recoverable from a RESULT line alone:

        1. The budget stops being a COLLECTION parameter. With a timeline, the
           scorer answers "was this intact at budget B" for any B up to the run's
           ceiling, after the fact -- so raising a cell's budget no longer breaks
           comparability with corpora collected at the old one, and changing your
           mind about B costs a scorer re-run instead of a campaign.
        2. A stalled transfer becomes distinguishable from a slow one. Today both
           look identical: a silent log and got=0. A flatlined curve is what a
           no-progress early-out keys on, and what tells a 6 dB dead band (link up,
           no bytes) from a decode floor.

        Ticks are UNCONDITIONAL on cadence, never gated on the byte count changing:
        a flatline is the signal, so silence must mean "process died", not "nothing
        moved". Timed on bench_time() so a virtual-clock transport's ticks share the
        signal-time axis its RESULT line is measured on.
        """
        if self._prog_t0 is None or self.cfg.progress_s <= 0:
            return
        now = self.bench_time()
        if now < self._prog_next:
            return
        el = now - self._prog_t0
        print(f"PROGRESS t={el:.1f}s bytes={got}", flush=True)
        # Advance to the next slot BOUNDARY rather than now+interval, so a long
        # blocking read does not emit a burst of catch-up ticks on return.
        self._prog_next = self._prog_t0 + (int(el / self.cfg.progress_s) + 1) * self.cfg.progress_s

    def fail_connect(self, msg: str = ""):
        """Emit the token sweep_runner classifies as `fail_connect` (transient, one retry)."""
        print(f"NOCONN {msg}".strip(), flush=True)

    def peak_bitrate(self) -> int:
        return max(self.modes) if self.modes else 0

    def sn_med(self) -> float:
        return round(statistics.median(self.snrs), 1) if self.snrs else -99.0

    def run(self) -> int:
        """Template method: the full adapter lifecycle. Returns a process exit code
        (0 = intact delivery, 2 = partial/failed transfer, 1 = connect failure)."""
        cfg = self.cfg
        # The runner's hard kill is `timeout` (SIGTERM). Without a handler Python dies
        # without running `finally`, orphaning the stations and losing their final
        # logs. Before teardown, SIGTERM exits through `finally`; during teardown it
        # only sets `_terminating`, which ends a bounded wait (2026-10-10).
        self._terminating, self._in_teardown = False, False

        def _on_term(signum, frame):
            self._terminating = True
            if not self._in_teardown:
                raise SystemExit(128 + signum)
        try:
            signal.signal(signal.SIGTERM, _on_term)
        except ValueError:           # not the main thread (embedded use): leave as is
            pass
        if cfg.session and not self._session_kill_budget_ok():
            return 3
        for pat in self.preclean_patterns():
            sp.run(["pkill", "-9", "-f", pat], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            self.launch_channel()
            if self._sim is not None:
                time.sleep(1.0)          # let channel_sim open its devices before stations
            self.start_stations()
            if not self.wait_ready(time.time() + self.ready_timeout_s):
                self.fail_connect("stations not listening")
                return 1
            tc0 = time.time()
            if not self.link_connect(time.time() + self.connect_timeout_s):
                self.fail_connect(f"no CONNECT sigma={cfg.sigma}")
                return 1
            connect_s = round(time.time() - tc0, 1)
            if cfg.session:
                from skywave import session as wsession
                payload = wsession.payload(cfg.session, cfg.seed)
            else:
                payload = self.make_payload()
            total = len(payload)
            t0 = time.time()
            b0 = self.bench_time()
            # Arm the progress clock so the first in-loop call anchors the curve at
            # t~0; disarm after, so a tick can never be attributed to the transfer
            # window once the transfer has returned.
            self._prog_t0 = b0
            self._prog_next = b0
            if cfg.progress_s > 0:
                # The curve's ORIGIN on both clocks. Ticks carry t RELATIVE to this
                # point, which is enough to score the transfer against itself but not
                # to place it against anything the CHANNEL logged -- the fade
                # schedule's transitions, above all. `bench` is on the bench_time axis
                # (= the sim's signal clock on a virtual-clock transport, so a fade
                # transition at audio t maps to tick t = audio - bench here); `wall`
                # anchors the same instant for a real-time rig. Emitted only when
                # ticks are on, so a run without them is byte-identical to before.
                print(f"XFER_START bench={b0:.3f} wall={t0:.3f}", flush=True)
            if cfg.session:
                recv = bytes(wsession.run_session(self, cfg.session, t0 + cfg.timeout_s))
            else:
                recv = bytes(self.transfer(payload, t0 + cfg.timeout_s))
            dt = self.bench_time() - b0
            # Terminal tick: pin the curve's final point at the true end of the
            # transfer so the scorer never extrapolates between the last cadence
            # tick and the RESULT line. Then disarm -- no tick may be attributed
            # to the transfer window after transfer() has returned.
            self._prog_next = -float("inf")
            self.progress(len(recv))
            self._prog_t0 = None
            wall_dt = time.time() - t0
            got = len(recv)
            intact = recv[:total] == payload
            goodput = got / dt if dt > 0 else 0.0
            res = AdapterResult(got, total, dt, intact, goodput,
                                self.peak_bitrate(), self.sn_med(), connect_s,
                                round(wall_dt, 1))
            print(res.result_line(), flush=True)
            print("RESULT_JSON " + json.dumps(res.as_dict()), flush=True)
            if cfg.session:
                print("SESSION_TIMING " + json.dumps(self._session_timing()), flush=True)
            return 0 if (got >= total and intact) else 2
        finally:
            self._in_teardown = True
            self.teardown_stations()
            self.teardown_channel()


def run_adapter(adapter_cls, argv=None, env=None) -> int:
    """Convenience entry point: parse config, construct, run. An adapter's __main__ is
    just `sys.exit(run_adapter(MyAdapter))`.

    A ValueError while parsing the config or constructing the adapter is a setting
    that could not be read (a payload, SEED, or one of the adapter's own knobs
    that is not a number). Nothing has been launched yet, and the same setting
    would fail every later cell the same way, so it is a refusal: one
    `<NAME>_CONFIG FAIL:` line and exit code 3, on which the runner stops with no
    row. Left to propagate it would exit 1, a `fail` row per cell. The traceback
    follows on stderr, AFTER the line: the runner reads both streams merged and
    quotes the first line carrying `FAIL:`, and a traceback echoes the message.

    A modem pin that is not met, or provenance that cannot be established
    (modem_provenance), is the same kind of refusal for every adapter: `FAIL:`
    and the gate's own text (for a pin violation a header, then one `- problem`
    line each; one line otherwise), exit 3, no traceback. Only mercury's
    __main__ used to catch these, and it printed to stderr; the runner reads the
    two streams as one.

    Other exception types, and anything out of run(), are not known to be
    settings and propagate unchanged."""
    from skywave.modem_provenance import PinViolation, ProvenanceError
    try:
        adapter = adapter_cls(AdapterConfig.from_env(argv=argv, env=env))
    except (PinViolation, ProvenanceError) as e:
        print(f"FAIL: {e}", flush=True)
        return 3
    except ValueError as e:
        name = str(getattr(adapter_cls, "name", "modem")).upper()
        print(f"{name}_CONFIG FAIL: {' '.join(str(e).split())}", flush=True)
        traceback.print_exc()
        sys.stderr.flush()
        return 3
    return adapter.run()
