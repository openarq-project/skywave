#!/usr/bin/env python3
"""MercuryAdapter -- a Mercury adapter on the ModemAdapter base class.

Drives the Mercury HF modem (https://github.com/Rhizomatica/mercury) through skywave:
the 4-card ALSA device map, its TCP host protocol, a 3-try connect, the pump/PTT-relay
loop, and teardown, all expressed as the base class's hooks. A worked example of a real
modem on the ModemAdapter contract -- copy it as a starting point for another modem.

Set MERCURY_BIN to the Mercury binary, then run it via the harness as the `mercury` modem:

  skywave-sweep mercury spec.json out.csv

PROVENANCE + PIN GATE. skywave never clones, pulls or builds Mercury -- it just
execs $MERCURY_BIN -- so a box's binary is STICKY and used to be scored with no
record of which commit it was. Every run now captures that record and prints it
as `MERCURY_PROVENANCE {json}`; campaigns pin it. Env:

  MERCURY_PIN_FILE       path to a MERCURY_PIN.json {commit, rationale, [tag]}
  MERCURY_PIN            inline commit sha (alternative to the file)
  MERCURY_PIN_RATIONALE  reason, required alongside an inline MERCURY_PIN
  MERCURY_PIN_OVERRIDE=1 run despite a violation (recorded, never silent)
  MERCURY_PROVENANCE_FILE  also write the record here as JSON

With no pin the run proceeds but is flagged `unpinned` -- fine for a smoke,
not for a corpus. See skywave.modem_provenance for the rationale.
"""
import os
import re
import select
import shutil
import signal
import socket
import subprocess as sp
import time

from skywave.modem_adapter import ModemAdapter, run_adapter
from skywave.modem_provenance import (
    PinViolation,
    ProvenanceError,
    gate_from_env,
)


class MercuryAdapter(ModemAdapter):
    name = "mercury"
    A_PORT, B_PORT = 8300, 8310          # A = answerer, B = caller
    ready_timeout_s = 15.0
    connect_timeout_s = 150.0
    # Per-CONNECT-attempt window and attempt count. The defaults (45 s x 3 inside the
    # 150 s budget) are the instrument every corpus through 2026-10-17 measured; they
    # stay byte-identical unless SKYW_MERCURY_ATTEMPT_S / SKYW_MERCURY_ATTEMPTS is set.
    # Mercury >= 1.9.18 sends its MFSK CALL ~27 s after CONNECT and its ACCEPT reaches
    # the caller ~54 s in, so a 45 s window aborts every MFSK connect (MERCURY-REFRESH2,
    # 2026-10-17: 47/48 heard-and-aborted at d24/off). Widening the window raises the
    # connect budget to fit; the runner's hard kill must grow with it
    # (SKYW_KILL_PAD_EXTRA, sweep_runner).
    attempt_s = 45.0
    attempts = 3

    def __init__(self, cfg):
        super().__init__(cfg)
        self._connect_window_from_env()
        self.merc = os.environ.get("MERCURY_BIN", "").strip() or "mercury"
        # Establish (and, if pinned, enforce) which Mercury this is BEFORE anything
        # is launched -- a pin violation must cost zero airtime and leave no
        # half-started stations behind.
        self.provenance = self._gate_provenance()
        # PTT isolation, same hazard class as armstrong's 2026-07-23 incident:
        # mercury resolves its default "mercury.ini" RELATIVE to the invocation
        # CWD, where a stray file's radio_model could point hamlib at a real
        # rig. Every launch passes -C to a skywave-written ini pinning
        # radio_model = -1 (no radio); see tests/test_ptt_isolation.py.
        self.cfgdir = f"/tmp/skywave-merccfg-{os.getpid()}"
        os.makedirs(self.cfgdir, exist_ok=True)
        self.a = self.b = self.adat = self.bdat = None
        self.nm = {}
        self.buf = {}

    def _gate_provenance(self):
        """Identify (and, if pinned, enforce) which Mercury this is.

        A bare name -- the default "mercury" -- is resolved on PATH so the record
        names the file that will actually be exec'd, not the word.
        """
        target = self.merc
        if os.sep not in target:
            target = shutil.which(target) or target
        return gate_from_env("mercury", target)

    def _bench_ini(self):
        """-C value for every mercury launch (the PTT-isolation invariant)."""
        path = os.path.join(self.cfgdir, "mercury_bench.ini")
        if not os.path.exists(path):
            with open(path, "w") as f:
                f.write("; skywave bench config: no hamlib radio, ever\n"
                        "[main]\nradio_model = -1\n")
        return path

    # ---- hooks ----
    def preclean_patterns(self):
        return ["mercury .*-p 83", "arecord -D plughw", "aplay -D plughw"]

    def start_stations(self):
        self._launch("2,1", "3,1", self.A_PORT, 8100, "/tmp/mpA.log")   # A answerer
        self._launch("4,0", "5,0", self.B_PORT, 8110, "/tmp/mpB.log")   # B caller/sender

    def _launch(self, tx, rx, port, bcast, log):
        p = sp.Popen([self.merc, "-C", self._bench_ini(),
                      "-x", "alsa", "-o", f"plughw:{tx}", "-i", f"plughw:{rx}",
                      "-p", str(port), "-b", str(bcast)],
                     stdout=open(log, "wb"), stderr=sp.STDOUT)
        self._stations.append(p)

    def wait_ready(self, deadline):
        return (self._wait_listen(self.A_PORT, deadline)
                and self._wait_listen(self.B_PORT, deadline))

    def _wait_listen(self, port, deadline):
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.3)
        return False

    def link_connect(self, deadline):
        time.sleep(1.0)
        self.a = socket.create_connection(("127.0.0.1", self.A_PORT)); self.a.setblocking(False)
        self.b = socket.create_connection(("127.0.0.1", self.B_PORT)); self.b.setblocking(False)
        self.adat = socket.create_connection(("127.0.0.1", self.A_PORT + 1)); self.adat.setblocking(False)
        self.bdat = socket.create_connection(("127.0.0.1", self.B_PORT + 1))
        self.nm = {self.a: "A", self.b: "B"}
        self.buf = {self.a: b"", self.b: b""}
        self._snd(self.a, "MYCALL W1ABC"); self._snd(self.b, "MYCALL W2XYZ")
        self._pump(time.time() + 1)
        self._snd(self.a, "LISTEN ON"); time.sleep(0.5)
        for attempt in range(1, self.attempts + 1):
            self._snd(self.b, "CONNECT W2XYZ W1ABC")
            if self._pump(min(deadline, time.time() + self.attempt_s),
                          stop=lambda t: t.startswith("CONNECTED")):
                return True
            print(f"  (connect {attempt}/{self.attempts} failed; retry)", flush=True)
            self._snd(self.b, "ABORT"); time.sleep(3)
            self._snd(self.a, "LISTEN ON"); time.sleep(0.5)
        return False

    def transfer(self, payload, deadline):
        recv = bytearray()
        self.bdat.sendall(payload)
        print(f"sent {len(payload)} B; reading A.data ...", flush=True)
        while len(recv) < len(payload) and time.time() < deadline:
            self.progress(len(recv))
            r, _, _ = select.select([self.adat, self.a, self.b], [], [], 0.5)
            for s in r:
                if s is self.adat:
                    try:
                        d = self.adat.recv(8192)
                        if d:
                            recv += d
                    except OSError:
                        pass
                else:
                    try:
                        d = s.recv(4096)
                    except OSError:
                        continue
                    if not d:
                        continue
                    self.buf[s] += d
                    while b"\r" in self.buf[s]:
                        ln, self.buf[s] = self.buf[s].split(b"\r", 1)
                        self.on_line(self.nm[s], ln.decode(errors="replace").strip())
        return bytes(recv)

    def scan_telemetry(self, station, line):
        m = re.search(r"BITRATE \(\d+\) (\d+) BPS", line)
        if m:
            self.modes.append(int(m.group(1)))
        s = re.search(r"\bSN ([0-9.]+)", line)
        if s:
            self.snrs.append(float(s.group(1)))

    def teardown_stations(self):
        try:
            if self.b is not None:
                self._snd(self.b, "DISCONNECT"); time.sleep(2)
        except OSError:
            pass
        super().teardown_stations()      # SIGTERM the mercury processes
        for pat in ["arecord -D plughw", "aplay -D plughw"]:
            sp.run(["pkill", "-9", "-f", pat], stdout=sp.DEVNULL, stderr=sp.DEVNULL)

    def _connect_window_from_env(self):
        """SKYW_MERCURY_ATTEMPT_S / SKYW_MERCURY_ATTEMPTS: loud on a bad value, silent
        (and the instrument unchanged) when neither is set."""
        a = os.environ.get("SKYW_MERCURY_ATTEMPT_S", "").strip()
        n = os.environ.get("SKYW_MERCURY_ATTEMPTS", "").strip()
        if not a and not n:
            return
        self.attempt_s = float(a) if a else self.attempt_s
        self.attempts = int(n) if n else self.attempts
        if not (self.attempt_s > 0 and self.attempts >= 1):
            raise ValueError(f"SKYW_MERCURY_ATTEMPT_S={a!r} / SKYW_MERCURY_ATTEMPTS={n!r}: "
                             "need a window > 0 and at least 1 attempt")
        # Each failed attempt costs its window plus the 3.5 s ABORT/LISTEN pause.
        self.connect_timeout_s = max(150.0, self.attempts * (self.attempt_s + 3.5) + 5.0)
        print(f"mercury connect window: attempts={self.attempts} attempt_s={self.attempt_s:g} "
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
                print(f"MERCURY_KILL_BUDGET_SHORT have={have:.0f}s need={need:.0f}s: "
                      f"raise SKYW_KILL_PAD_EXTRA by >= {need - have:.0f}", flush=True)
                raise SystemExit(3)

    # ---- helpers ----
    def _snd(self, s, c):
        s.sendall((c + "\r").encode())
        print(f"  -> {self.nm[s]}: {c}", flush=True)

    def _pump(self, deadline, stop=None):
        while time.time() < deadline:
            r, _, _ = select.select([self.a, self.b], [], [], 0.3)
            for s in r:
                try:
                    d = s.recv(4096)
                except OSError:
                    continue
                if not d:
                    continue
                self.buf[s] += d
                while b"\r" in self.buf[s]:
                    ln, self.buf[s] = self.buf[s].split(b"\r", 1)
                    t = ln.decode(errors="replace").strip()
                    self.on_line(self.nm[s], t)          # PTT relay + telemetry scan
                    if not t or t in ("PTT ON", "PTT OFF", "IAMALIVE", "BUFFER 0"):
                        continue
                    print(f"  <- {self.nm[s]}: {t}", flush=True)
                    if stop and stop(t):
                        return True
        return False


if __name__ == "__main__":
    import sys
    try:
        sys.exit(run_adapter(MercuryAdapter))
    except (PinViolation, ProvenanceError) as e:
        # A clean, readable refusal -- not a traceback. rc=3 is distinct from the
        # transfer failure code (2) so a sweep can tell "wrong binary" from
        # "modem lost the payload".
        print(f"\nFAIL: {e}", file=sys.stderr, flush=True)
        sys.exit(3)
