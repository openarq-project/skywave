"""Winlink-session engine (skywave/session.py) against an in-process fake link.

The fake: each station is a pair of socketpairs (control, data). A relay thread
copies the caller's data to the answerer's and back after a fixed delay, and
writes each station's CONNECTED line on its control socket. Everything the
engine does through the real adapters (session_endpoints, self.nm/self.buf,
on_line, bench_time) goes through the same base-class paths here.

Run:  python3 -m pytest tests/test_session.py -q
"""
import contextlib
import io
import json
import re
import select
import socket
import threading
import time

import pytest

from skywave import session as ws
from skywave import sweep_runner
from skywave.modem_adapter import ModemAdapter, run_adapter

# The VARA-logged per-direction totals each replay preset must reproduce
# (DESIGN.md §2): (up = caller->answerer, down = answerer->caller).
VARA_TOTALS = {
    "hf-checkin": (74, 196),
    "hf-send1": (377, 238),
    "fm-up3": (8621, 101),
    "fm-down6": (113, 5759),
    "fm-photo": (75063, 71),
}


class FakeLink:
    """Relay between the two stations' modem-side data sockets."""

    def __init__(self, delay=0.01, answerer_connects=True, stray_to=None):
        self.delay = delay
        self.answerer_connects = answerer_connects
        self.stray_to = stray_to          # "C"/"A": inject 5 stray bytes once to that app
        self.log = []                     # (t, direction, nbytes) as the relay forwards
        self.stop = False

    def start(self, adapter):
        # app-side sockets go to the adapter; modem-side sockets stay here
        self.c_ctl, c_ctl_m = socket.socketpair()
        self.a_ctl, a_ctl_m = socket.socketpair()
        self.c_dat, self.c_dat_m = socket.socketpair()
        self.a_dat, self.a_dat_m = socket.socketpair()
        self.ctl_m = {"C": c_ctl_m, "A": a_ctl_m}
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    def connect(self):
        self.ctl_m["C"].sendall(b"CONNECTED W1CAL W1ANS 2300\r")
        if self.answerer_connects:
            self.ctl_m["A"].sendall(b"CONNECTED W1ANS W1CAL 2300\r")

    def _run(self):
        pend = []                         # (due, dst_sock, bytes, direction)
        injected = False
        while not self.stop:
            r, _, _ = select.select([self.c_dat_m, self.a_dat_m], [], [], 0.005)
            now = time.time()
            for s in r:
                try:
                    d = s.recv(65536)
                except OSError:
                    return
                if not d:
                    return
                if s is self.c_dat_m:
                    pend.append((now + self.delay, self.a_dat_m, d, "C->A"))
                else:
                    pend.append((now + self.delay, self.c_dat_m, d, "A->C"))
            keep = []
            for due, dst, d, direction in pend:
                if due <= now:
                    if self.stray_to and not injected:
                        injected = True
                        (self.c_dat_m if self.stray_to == "C" else self.a_dat_m).sendall(b"XXXXX")
                    dst.sendall(d)
                    self.log.append((now, direction, len(d)))
                else:
                    keep.append((due, dst, d, direction))
            pend = keep


def make_adapter(link, roles=("A", "B")):
    class SessionLoopback(ModemAdapter):
        name = "session-loopback"
        session_roles = roles

        def launch_channel(self):
            self._sim = None

        def start_stations(self):
            link.start(self)
            cname, aname = roles
            self.a = link.c_ctl if cname == "A" else link.a_ctl
            self.b = link.a_ctl if cname == "A" else link.c_ctl
            for s in (self.a, self.b):
                s.setblocking(False)
            self.nm = {self.a: "A", self.b: "B"}
            self.buf = {self.a: b"", self.b: b""}

        def wait_ready(self, deadline):
            return True

        def link_connect(self, deadline):
            self.note_cmd(roles[0], "CONNECT W1CAL W1ANS")
            link.connect()
            return True

        def transfer(self, payload, deadline):
            raise AssertionError("a session cell must not call transfer()")

        def session_endpoints(self):
            return link.c_dat, link.a_dat

        def teardown_stations(self):
            link.stop = True

    return SessionLoopback


def run(link, preset, timeout=30, roles=("A", "B"), seed=7):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_adapter(make_adapter(link, roles), argv=["4096", str(timeout)],
                         env={"SKYW_SESSION": preset, "SEED": str(seed)})
    txt = buf.getvalue()
    m = re.search(r"^SESSION_JSON (.*)$", txt, re.M)
    sj = json.loads(m.group(1)) if m else None
    m = re.search(r"^SESSION_TIMING (.*)$", txt, re.M)
    st = json.loads(m.group(1)) if m else None
    return rc, txt, sj, st


@pytest.fixture
def fast_think(monkeypatch):
    monkeypatch.setitem(ws.THINK_S, ws.ANSWERER, 0.01)
    monkeypatch.setitem(ws.THINK_S, ws.CALLER, 0.01)


def test_presets_reproduce_vara_logged_totals():
    for preset, (up, down) in VARA_TOTALS.items():
        turns = ws.build_turns(preset, 1)
        assert sum(len(t.data) for t in turns if t.src == ws.CALLER) == up, preset
        assert sum(len(t.data) for t in turns if t.src == ws.ANSWERER) == down, preset


def test_every_preset_starts_with_the_answerer_and_alternates():
    for preset in ws.PRESETS:
        turns = ws.build_turns(preset, 1)
        assert turns[0].src == ws.ANSWERER and turns[0].label == "banner", preset
        for a, b in zip(turns, turns[1:]):
            assert a.src != b.src, (preset, a.label, b.label)


def test_ctrl_turns_are_ascii_b2f_and_messages_are_seeded():
    t1 = ws.build_turns("fm-up3", 5)
    t2 = ws.build_turns("fm-up3", 5)
    t3 = ws.build_turns("fm-up3", 6)
    for t in t1:
        if t.kind == "ctrl":
            t.data.decode("ascii")
            assert t.data.endswith(b"\r") or len(t.data) <= 3, t.label
    assert t1[0].data.startswith(b"[WL2K-")
    assert [t.data for t in t1] == [t.data for t in t2]
    msg = [i for i, t in enumerate(t1) if t.kind == "msg"][0]
    assert t1[msg].data != t3[msg].data


def test_unknown_preset_is_refused():
    with pytest.raises(ValueError):
        ws.build_turns("no-such", 1)


@pytest.mark.parametrize("preset", sorted(ws.PRESETS))
def test_each_preset_completes_intact_and_parses_like_sweep_runner(preset, fast_think):
    link = FakeLink()
    rc, txt, sj, st = run(link, preset)
    assert rc == 0, txt[-2000:]
    assert sj["complete"] and sj["turns_done"] == sj["turns_total"] == len(ws.PRESETS[preset])
    assert sj["stray"] == {"C": 0, "A": 0}
    seg = txt[re.search(r"\bRESULT\b", txt).start():][:400]
    got, tot = map(int, sweep_runner.RES_BYTES.search(seg).groups())
    assert got == tot == len(ws.payload(preset, 7))
    assert sweep_runner.RES_INTACT.search(seg).group(1) == "True"
    assert st["connect_modem_s"] is not None and st["session_s"] > 0


def test_strict_alternation_no_turn_written_before_the_previous_one_lands(fast_think):
    link = FakeLink(delay=0.05)
    rc, txt, sj, _ = run(link, "both-ways")
    assert rc == 0
    for a, b in zip(sj["turns"], sj["turns"][1:]):
        assert b["t_write"] >= a["t_done"], (a, b)
    # the relay saw the directions strictly alternate, in turn order
    dirs = []
    for _, d, _ in link.log:
        if not dirs or dirs[-1] != d:
            dirs.append(d)
    assert dirs == [("C->A" if t.src == ws.CALLER else "A->C")
                    for t in ws.build_turns("both-ways", 7)]


def test_think_time_is_the_replying_sides(monkeypatch):
    link = FakeLink(delay=0.01)
    rc, txt, sj, _ = run(link, "hf-checkin")
    assert rc == 0
    t = sj["turns"]
    assert t[0]["t_write"] >= ws.THINK_S[ws.ANSWERER] - 0.05
    assert t[1]["t_write"] - t[0]["t_done"] >= ws.THINK_S[ws.CALLER] - 0.02
    assert t[2]["t_write"] - t[1]["t_done"] >= ws.THINK_S[ws.ANSWERER] - 0.02
    assert sj["think_s"] == {"A": 1.0, "C": 0.2}


def test_half_open_link_stalls_at_the_banner_and_fails(fast_think):
    link = FakeLink(answerer_connects=False)
    rc, txt, sj, _ = run(link, "hf-checkin", timeout=2)
    assert rc == 2
    assert not sj["complete"] and sj["stalled_turn"] == 0 and sj["stalled_label"] == "banner"
    assert sj["turns"] == [] and sj["abort"] == "deadline"
    assert "RESULT: 0/" in txt


def test_stray_bytes_are_counted_never_credited(fast_think):
    link = FakeLink(stray_to="A")
    rc, txt, sj, _ = run(link, "hf-checkin")
    # the 5 stray bytes reach the answerer app while the banner is in flight
    # toward the caller; they must not complete or corrupt any turn
    assert sj["stray"]["A"] == 5
    assert rc == 0 and sj["complete"]


def test_roles_follow_the_adapter_not_the_letters(fast_think):
    # vara/mercury: B calls. The engine must take the caller from session_roles.
    link = FakeLink()
    rc, txt, sj, st = run(link, "hf-send1", roles=("B", "A"))
    assert rc == 0 and sj["complete"]
    assert st["connect_modem_s"] is not None


def test_total_s_is_absolute_from_first_connect_and_never_double_counts(fast_think):
    # answerer reports CONNECTED first (VARA's order): total_s must still equal
    # last delivery - first CONNECT, not connect_modem_s + session_s.
    link = FakeLink()
    rc, txt, sj, st = run(link, "hf-checkin")
    assert rc == 0
    assert st["total_s"] is not None and st["connect_modem_s"] is not None
    assert st["total_s"] <= st["connect_modem_s"] + st["session_s"] + 0.05
    assert st["session_s"] == pytest.approx(sj["session_s"], abs=1e-3)
    assert st["connect_cmds"] == 1


def test_kill_budget_short_fails_closed():
    link = FakeLink()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_adapter(make_adapter(link), argv=["4096", "600"],
                         env={"SKYW_SESSION": "hf-checkin",
                              "SKYW_KILL_AT": str(time.time() + 100)})
    assert rc == 3 and "SESSION_KILL_BUDGET_SHORT" in buf.getvalue()


def test_disconnect_mid_session_aborts_promptly(fast_think, monkeypatch):
    link = FakeLink(delay=0.01)
    cls = make_adapter(link)

    class Dropper(cls):
        def session_endpoints(self):
            ends = super().session_endpoints()
            # after both are up and the 5 s grace, the caller's modem drops the link
            def drop():
                time.sleep(6.0)
                link.ctl_m["C"].sendall(b"DISCONNECTED\r")
                link.stop = True          # and nothing more is relayed
            threading.Thread(target=drop, daemon=True).start()
            return ends
    monkeypatch.setitem(ws.THINK_S, ws.ANSWERER, 3.0)   # keep the session open past 6 s
    buf = io.StringIO()
    t = time.time()
    with contextlib.redirect_stdout(buf):
        rc = run_adapter(Dropper, argv=["4096", "60"], env={"SKYW_SESSION": "fm-up3"})
    sj = json.loads(re.search(r"^SESSION_JSON (.*)$", buf.getvalue(), re.M).group(1))
    assert rc == 2 and sj["abort"].startswith("disconnected")
    assert time.time() - t < 20
    assert sj["disconnects"]


def test_session_budget_runs_on_bench_time(fast_think):
    # a virtual clock that races ahead: the session must end at cfg.timeout_s of
    # BENCH time, long before the wall deadline
    link = FakeLink(delay=0.01)
    cls = make_adapter(link)
    t_start = time.time()

    class Fast(cls):
        def bench_time(self):
            return t_start + (time.time() - t_start) * 50.0

        def session_endpoints(self):
            link.stop = True                       # nothing is ever delivered
            return super().session_endpoints()
    buf = io.StringIO()
    t = time.time()
    with contextlib.redirect_stdout(buf):
        rc = run_adapter(Fast, argv=["4096", "100"], env={"SKYW_SESSION": "hf-checkin"})
    assert rc == 2 and time.time() - t < 10
    sj = json.loads(re.search(r"^SESSION_JSON (.*)$", buf.getvalue(), re.M).group(1))
    assert sj["abort"] == "deadline" and sj["session_s"] >= 100
