"""Winlink-session traffic: a scripted B2F-shaped turn exchange over ONE link.

WHY. Every other cell is a one-way bulk push. A real Winlink session moves its
messages one way, but B2F alternates turns (banner, SID/FC batch, FS, messages,
FF, FQ), so even an upload pays 3-8 direction changes, and the FIRST turn is
the answerer's (the CMS banner). This module replays real sessions with that
turn structure. Design and owner rulings:
openarq reviews/bakeoff/winlink-session-2026-10/DESIGN.md.

Selected per cell by SKYW_SESSION=<preset>; the adapter's argv payload is then
ignored (the preset fixes the bytes). The adapter supplies one hook,
`session_endpoints()` -> (caller_data_sock, answerer_data_sock); the engine
pumps the adapter's control sockets through on_line() like every transfer().

Semantics (pre-registered):
  - Strict alternation: turn N+1 is written only after turn N is byte-complete
    at its peer, then after the replying side's think time (CMS = answerer
    1.0 s, client = caller 0.2 s; modelled, no log measured it). Think time is
    on bench_time(), so a virtual-clock rig waits signal time.
  - Per-direction byte totals equal the real VARA-logged session totals; the
    control turns are literal B2F-like ASCII, the message turns seeded random
    bytes (the real wire is already LZHUF-compressed).
  - Bytes arriving on a socket no turn is in flight to are counted as stray
    (never credited); a data-socket EOF or control-socket EOF ends the session.
"""
import json
import select
import time
from dataclasses import dataclass

import numpy as np

SESSION_SCHEMA = "skywave-session/1"

CALLER, ANSWERER = "C", "A"
# Owner ruling 3 (2026-10-19): the replying side's think time, seconds.
THINK_S = {ANSWERER: 1.0, CALLER: 0.2}

# (src, kind, bytes, label). kind: "ctrl" = ASCII B2F line(s), "msg" = message
# bodies. Totals per direction match the VARA log of the cited session exactly;
# each message turn absorbs that direction's residual (DESIGN.md §2).
PRESETS = {
    # VARA HF W6IDS 2026-09-02 22:08 UTC, 45 s, S/N -4.7 dB: up 74 / down 196.
    "hf-checkin": [
        (ANSWERER, "ctrl", 193, "banner"),
        (CALLER, "ctrl", 74, "sid-ff"),
        (ANSWERER, "ctrl", 3, "fq"),
    ],
    # VARA HF W6IDS 2026-09-02 22:02 UTC, 61 s, S/N -1.7 dB: up 377 / down 238.
    "hf-send1": [
        (ANSWERER, "ctrl", 230, "banner"),
        (CALLER, "ctrl", 120, "sid-fc1"),
        (ANSWERER, "ctrl", 5, "fs"),
        (CALLER, "msg", 254, "msgs-up"),
        (ANSWERER, "ctrl", 3, "ff"),
        (CALLER, "ctrl", 3, "fq"),
    ],
    # VARA FM KN4ZHP-10 2026-06-25 17:33 UTC, 219 s, 3 forms: up 8621 / down 101.
    "fm-up3": [
        (ANSWERER, "ctrl", 91, "banner"),
        (CALLER, "ctrl", 200, "sid-fc3"),
        (ANSWERER, "ctrl", 7, "fs"),
        (CALLER, "msg", 8418, "msgs-up"),
        (ANSWERER, "ctrl", 3, "ff"),
        (CALLER, "ctrl", 3, "fq"),
    ],
    # VARA FM K4LBX-10 2026-06-25 19:43 UTC, 137 s, 6 msgs: up 113 / down 5759.
    "fm-down6": [
        (ANSWERER, "ctrl", 80, "banner"),
        (CALLER, "ctrl", 100, "sid-ff"),
        (ANSWERER, "ctrl", 246, "fc6"),
        (CALLER, "ctrl", 10, "fs"),
        (ANSWERER, "msg", 5430, "msgs-down"),
        (CALLER, "ctrl", 3, "ff"),
        (ANSWERER, "ctrl", 3, "fq"),
    ],
    # VARA FM K4LBX-10 2026-06-25 18:55 UTC, 19 min, 6 msgs incl. 2 JPEG:
    # up 75063 / down 71. Owner-optional cell.
    "fm-photo": [
        (ANSWERER, "ctrl", 60, "banner"),
        (CALLER, "ctrl", 320, "sid-fc6"),
        (ANSWERER, "ctrl", 8, "fs"),
        (CALLER, "msg", 74740, "msgs-up"),
        (ANSWERER, "ctrl", 3, "ff"),
        (CALLER, "ctrl", 3, "fq"),
    ],
    # SYNTHETIC (no saved session did this): fm-up3 then fm-down6's inbound
    # batch in one connect. 9 turns, 8 direction changes.
    "both-ways": [
        (ANSWERER, "ctrl", 91, "banner"),
        (CALLER, "ctrl", 200, "sid-fc3"),
        (ANSWERER, "ctrl", 7, "fs"),
        (CALLER, "msg", 8418, "msgs-up"),
        (ANSWERER, "ctrl", 246, "fc6"),
        (CALLER, "ctrl", 10, "fs"),
        (ANSWERER, "msg", 5430, "msgs-down"),
        (CALLER, "ctrl", 3, "ff"),
        (ANSWERER, "ctrl", 3, "fq"),
    ],
}
SYNTHETIC = {"both-ways"}

# Representative B2F text per control label, padded/truncated to the turn size.
_CTRL_TEXT = {
    "banner": "[WL2K-5.0-B2FWIHJM$]\r;PQ: 23753528\rCMS via W1ANS >\r",
    "sid-ff": "[PAT-0.16.0-B2FHM$]\r;FW: W1CAL\r;PR: 72768415\r; W1ANS DE W1CAL (FN42)\rFF\r",
    "sid-fc1": "[PAT-0.16.0-B2FHM$]\r;FW: W1CAL\r;PR: 72768415\r; W1ANS DE W1CAL (FN42)\r"
               "FC EM 7B3Q9XKDL2PA 267 221 0\rF> 3C\r",
    "sid-fc3": "[PAT-0.16.0-B2FHM$]\r;FW: W1CAL\r;PR: 72768415\r; W1ANS DE W1CAL (FN42)\r"
               "FC EM 5WQ2N8HD3KZP 7257 2704 0\rFC EM 9JX4T1RB7MCE 7283 2682 0\r"
               "FC EM 2HL6P0VS9QDA 7386 2703 0\rF> A1\r",
    "sid-fc6": "[PAT-0.16.0-B2FHM$]\r;FW: W1CAL\r;PR: 72768415\r; W1ANS DE W1CAL (FN42)\r"
               "FC EM 1AB2CD3EF4GH 8606 2973 0\rFC EM 2BC3DE4FG5HI 31321 31162 0\r"
               "FC EM 3CD4EF5GH6IJ 241 200 0\rFC EM 4DE5FG6HI7JK 289 238 0\r"
               "FC EM 5EF6GH7IJ8KL 7443 2715 0\rFC EM 6FG7HI8JK9LM 36346 36052 0\rF> 7E\r",
    "fc6": "FC EM K1LM2NO3PQ4R 650 468 0\rFC EM L2MN3OP4QR5S 650 469 0\r"
           "FC EM M3NO4PQ5RS6T 650 470 0\rFC EM N4OP5QR6ST7U 2138 1078 0\r"
           "FC EM O5PQ6RS7TU8V 2139 1063 0\rFC EM P6QR7ST8UV9W 2159 1055 0\rF> 5D\r",
    "fs": "FS YYYYYY\r",
    "ff": "FF\r",
    "fq": "FQ\r",
}


@dataclass
class Turn:
    src: str            # CALLER or ANSWERER (who writes it)
    kind: str           # "ctrl" | "msg"
    data: bytes
    label: str

    @property
    def dst(self):
        return ANSWERER if self.src == CALLER else CALLER


def _ctrl_bytes(label, n):
    """B2F-like ASCII of exactly n bytes: the label's text, padded with a `;`
    comment line before its last line (B2F ignores `;` lines), or truncated."""
    text = _CTRL_TEXT.get(label, "")
    if label == "fs":
        text = "FS " + "Y" * max(0, n - 4) + "\r"
    b = text.encode()
    if len(b) >= n:
        return b[:n]
    pad = n - len(b)
    lines = b.split(b"\r")
    # lines ends with b"" (trailing \r); insert before the last real line
    head, last = b"\r".join(lines[:-2]), lines[-2]
    filler = b"; " + b"." * max(0, pad - 3) + b"\r" if pad >= 3 else b" " * pad
    out = (head + b"\r" if head else b"") + filler + last + b"\r"
    return out[:n] if len(out) >= n else out + b" " * (n - len(out))


def build_turns(preset, seed):
    if preset not in PRESETS:
        raise ValueError(f"SKYW_SESSION={preset!r}: unknown preset (known: {sorted(PRESETS)})")
    rng = np.random.default_rng(seed)
    turns = []
    for src, kind, n, label in PRESETS[preset]:
        data = rng.bytes(n) if kind == "msg" else _ctrl_bytes(label, n)
        assert len(data) == n, (preset, label, len(data), n)
        turns.append(Turn(src, kind, data, label))
    return turns


def payload(preset, seed):
    """Every turn's bytes in turn order: what run_session() returns when intact."""
    return b"".join(t.data for t in build_turns(preset, seed))


def run_session(adapter, preset, deadline):
    """Drive the turn list over the adapter's two data sockets until every turn
    is byte-complete or `deadline` (wall clock) passes. Returns the delivered
    bytes in turn order (the in-flight turn's partial bytes last). Emits one
    `SESSION_JSON {...}` line. Times are seconds on adapter.bench_time()
    relative to the session start (the instant the link is handed over)."""
    turns = build_turns(preset, adapter.cfg.seed)
    caller, answerer = adapter.session_endpoints()
    station = dict(zip((CALLER, ANSWERER), adapter.session_roles))
    sock = {CALLER: caller, ANSWERER: answerer}
    role = {caller: CALLER, answerer: ANSWERER}
    for s in (caller, answerer):
        s.setblocking(False)
    ctrl = list(adapter.nm.keys())
    now = adapter.bench_time
    t0 = now()
    out = {caller: bytearray(), answerer: bytearray()}
    rec = []
    delivered = bytearray()
    cur = bytearray()
    stray = {CALLER: 0, ANSWERER: 0}
    abort = None
    i = 0
    ready_at = t0 + THINK_S[turns[0].src]
    in_flight = False
    r = None
    adapter._session_t0 = t0
    disc = []                          # (t, station, line): DISCONNECTED seen in-session
    print(f"SESSION start preset={preset} turns={len(turns)} "
          f"bytes={sum(len(t.data) for t in turns)}", flush=True)
    # The budget runs on BOTH clocks: wall `deadline` (the runner's contract) and
    # the session budget on bench_time(), so a virtual-clock rig ends at its own
    # signal-time budget instead of idling to the wall deadline after the sim
    # stopped advancing (dev smoke 2026-10-19, mercury_sock fm-up3).
    budget = float(adapter.cfg.timeout_s)
    while (i < len(turns) and time.time() < deadline and now() - t0 < budget
           and abort is None):
        adapter.progress(len(delivered) + len(cur))
        t = turns[i]
        # A B2F peer only writes after its OWN modem reports CONNECTED: the CMS
        # banner waits for the answerer's link-up. A half-open link (caller up,
        # answerer never) therefore stalls at turn 0 instead of scoring connected.
        if (not in_flight and now() >= ready_at
                and station[t.src] in adapter._connected_at):
            out[sock[t.src]] += t.data
            r = {"i": i, "label": t.label, "src": t.src, "dst": t.dst, "kind": t.kind,
                 "bytes": len(t.data), "t_write": round(now() - t0, 3),
                 "t_first": None, "t_done": None}
            in_flight = True
            print(f"SESSION turn {i} {t.label} {t.src}->{t.dst} {len(t.data)} B written", flush=True)
        wl = [s for s in (caller, answerer) if out[s]]
        try:
            # Wake at ready_at, not on the next 0.2 s tick, so think time is not
            # quantized up (adversarial review L1).
            wait = 0.2 if in_flight else max(0.01, min(0.2, ready_at - now()))
            rd, wr, _ = select.select([caller, answerer] + ctrl, wl, [], wait)
        except (OSError, ValueError) as e:
            abort = f"select: {e}"
            break
        for s in wr:
            try:
                n = s.send(bytes(out[s][:65536]))
                del out[s][:n]
            except BlockingIOError:
                pass
            except OSError as e:
                abort = f"data send {role[s]}: {e}"
        for s in rd:
            if s in role:
                try:
                    d = s.recv(65536)
                except BlockingIOError:
                    continue
                except OSError as e:
                    abort = f"data recv {role[s]}: {e}"
                    break
                if not d:
                    abort = f"data EOF {role[s]}"
                    break
                if in_flight and role[s] == t.dst:
                    if r["t_first"] is None:
                        r["t_first"] = round(now() - t0, 3)
                    cur += d
                else:
                    stray[role[s]] += len(d)
            else:
                try:
                    d = s.recv(4096)
                except OSError:
                    continue
                if not d:
                    abort = f"control EOF {adapter.nm[s]}"
                    break
                adapter.buf[s] += d
                while b"\r" in adapter.buf[s]:
                    ln, adapter.buf[s] = adapter.buf[s].split(b"\r", 1)
                    line = ln.decode(errors="replace").strip()
                    adapter.on_line(adapter.nm[s], line)
                    if line and line not in ("PTT ON", "PTT OFF", "IAMALIVE") \
                            and not line.startswith("BUFFER"):
                        print(f"  <- {adapter.nm[s]}: {line}", flush=True)
                    # A link drop ends the session at once instead of idling to the
                    # deadline (review M3). Only once BOTH stations are up and 5 s
                    # past the start: Mercury can print a stale DISCONNECTED right
                    # after a retried CONNECT succeeds.
                    if line.startswith("DISCONNECTED"):
                        disc.append((round(now() - t0, 3), adapter.nm[s], line))
                        if (len(adapter._connected_at) >= 2 and now() - t0 >= 5.0
                                and abort is None):
                            abort = f"disconnected {adapter.nm[s]}"
        if in_flight and len(cur) >= len(t.data):
            r["t_done"] = round(now() - t0, 3)
            rec.append(r)
            delivered += cur[:len(t.data)]
            extra = len(cur) - len(t.data)
            if extra:
                stray[t.dst] += extra
            cur = bytearray()
            in_flight = False
            print(f"SESSION turn {i} {t.label} delivered at {r['t_done']:.1f}s", flush=True)
            i += 1
            if i < len(turns):
                ready_at = now() + THINK_S[turns[i].src]
    if in_flight:
        rec.append(r)
    t_end = now() - t0
    adapter._session_t_end = t0 + (rec[-1]["t_done"] if i == len(turns) else t_end)
    done = i == len(turns)
    msgs = [x for x in rec if x["kind"] == "msg" and x["t_done"] is not None]
    summary = {
        "schema": SESSION_SCHEMA, "preset": preset, "synthetic": preset in SYNTHETIC,
        "think_s": THINK_S, "turns_total": len(turns), "turns_done": i,
        "complete": done, "stalled_turn": None if done else i,
        "stalled_label": None if done else turns[i].label,
        "abort": abort if abort else (None if done else "deadline"),
        "session_s": round(rec[-1]["t_done"], 3) if done else round(t_end, 3),
        "first_msg_s": msgs[0]["t_done"] if msgs else None,
        "bytes_up": sum(len(x.data) for x in turns if x.src == CALLER),
        "bytes_down": sum(len(x.data) for x in turns if x.src == ANSWERER),
        "stray": stray, "connected": sorted(adapter._connected_at),
        "disconnects": disc,
        "turns": rec,
    }
    print("SESSION_JSON " + json.dumps(summary), flush=True)
    return bytes(delivered + cur)
