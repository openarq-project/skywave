"""ArmstrongAdapter unit tests (no armstrong binary needed).

Pins the virtval-2026-07-23 finding: on the sock/virt_time rig the adapter must
report SIGNAL time (the sim's virt_now_ms status file), not compressed wall
clock -- the campaign shipped +52/+61% inflated goodput because bench_time()
had no override. On the ALSA rig (no SIM_TRANSPORT=sock) wall clock is correct
and the status file must be ignored.

Run:  cd skywave && python3 -m pytest tests/test_armstrong_adapter.py -q
"""
import os
import time

import pytest

from skywave.modem_adapter import AdapterConfig
from skywave.adapters.armstrong import ArmstrongAdapter

from conftest import sock_dir  # noqa: F401  (fixture)


def _mk_adapter(monkeypatch, tmp_sock_dir, transport="sock"):
    if transport:
        monkeypatch.setenv("SIM_TRANSPORT", transport)
    else:
        monkeypatch.delenv("SIM_TRANSPORT", raising=False)
    monkeypatch.setenv("SIM_SOCK_DIR", tmp_sock_dir)
    cfg = AdapterConfig.from_env(argv=["512", "60"], env=dict(os.environ))
    return ArmstrongAdapter(cfg)


def test_bench_time_reads_signal_time_on_sock_rig(monkeypatch, sock_dir):
    """Same contract as mercury_sock: signal seconds from virt_now_ms, wall
    clock only as a startup fallback before the sim writes the file."""
    ad = _mk_adapter(monkeypatch, sock_dir)
    w0 = time.time()
    assert abs(ad.bench_time() - w0) < 2.0          # no file yet: wall fallback
    with open(os.path.join(sock_dir, "virt_now_ms"), "w") as f:
        f.write("73500")
    assert ad.bench_time() == 73.5                  # signal seconds, not wall


def test_bench_time_stays_wall_clock_on_alsa_rig(monkeypatch, sock_dir):
    """The real-time rig must never read a (stale) status file."""
    with open(os.path.join(sock_dir, "virt_now_ms"), "w") as f:
        f.write("73500")
    ad = _mk_adapter(monkeypatch, sock_dir, transport="")
    w0 = time.time()
    assert abs(ad.bench_time() - w0) < 2.0


class _FakeProc:
    def poll(self):
        return None


def _fake_run(help_bytes):
    def fake_run(argv, **kw):
        class R:
            stdout = help_bytes
            stderr = b""
            returncode = 0
        return R()
    return fake_run


@pytest.mark.parametrize("help_text,expected", [
    (b"... --host-sock <HOST_SOCK> ... --no-web ...", True),   # pre-e4e158d build
    (b"... --no-web ...", False),                              # flag retired upstream
])
def test_host_sock_flag_probed_from_help(monkeypatch, sock_dir, help_text, expected):
    """Older armstrong builds bind a host-API unix socket at a FIXED default
    path, so a two-station pair needs per-station --host-sock paths; newer
    builds retired the flag (the host plane rides the web API, which --no-web
    already disables) and REJECT unknown argv at parse. The adapter must key
    the flag off --help, same as --no-web, so one skywave drives both
    generations."""
    ad = _mk_adapter(monkeypatch, sock_dir)
    argvs = []
    monkeypatch.setattr("skywave.adapters.armstrong.sp.run", _fake_run(help_text))
    monkeypatch.setattr("skywave.adapters.armstrong.sp.Popen",
                        lambda argv, **kw: argvs.append(list(argv)) or _FakeProc())
    ad.start_stations()
    assert len(argvs) == 2
    for argv in argvs:
        assert ("--host-sock" in argv) == expected, argv
    if expected:
        paths = [a[a.index("--host-sock") + 1] for a in argvs]
        assert paths[0] != paths[1], "stations must not share a host socket"


def test_sock_channel_sim_gets_default_pace_cap(monkeypatch, sock_dir):
    """The Mac connect stall (2026-07-24): armstrong's protocol timers run on
    WALL clock under sock audio, so with the sim's virtual clock uncapped
    (SIM_VIRT_MAX_RATIO default 0) a fast host races virtual time far ahead
    of the wall-clocked handshake and the SIM_MAX_VIRTUAL_S budget expires
    before the first burst is keyed (observed: act_rms=0 for 60 virtual s).
    mercury_sock has pinned its own cap since 496b424; armstrong's sock cells
    must do the same. 3 was confirmed sufficient on the fastest box (ratio=1
    and =3 both connect cleanly). An explicit export still wins."""
    envs = []
    monkeypatch.setattr(
        "skywave.adapters.armstrong.bench_pipes.launch_channel_sim",
        lambda extra_env=None: envs.append(dict(extra_env or {})) or object())
    ad = _mk_adapter(monkeypatch, sock_dir)               # sock transport
    monkeypatch.delenv("SIM_VIRT_MAX_RATIO", raising=False)
    ad.launch_channel()
    assert envs[-1].get("SIM_VIRT_MAX_RATIO") == "3", envs[-1]
    monkeypatch.setenv("SIM_VIRT_MAX_RATIO", "1")         # explicit export wins
    ad.launch_channel()
    assert envs[-1].get("SIM_VIRT_MAX_RATIO") == "1", envs[-1]


def test_bitrate_and_sn_telemetry_match_armstrongs_wire_format(monkeypatch, sock_dir):
    """armstrong emits `BITRATE {tx} {rx}` (two bare ints) and `SN {snr}` --
    NOT the VARA/mercury `BITRATE (n) NNN BPS`. Regression for 2026-08-22: the
    copied-from-mercury regex never matched, so peak_bitrate read 0 for every
    armstrong row. group 1 = applied TX rate."""
    ad = _mk_adapter(monkeypatch, sock_dir)
    ad.scan_telemetry("A", "BITRATE 846 49")
    ad.scan_telemetry("A", "SN 12.3")
    ad.scan_telemetry("A", "BITRATE 421 49")
    assert ad.modes == [846, 421]            # applied TX rate, not 0
    assert ad.peak_bitrate() == 846
    assert ad.snrs == [12.3]
    # the old VARA/mercury shape must NOT be what armstrong parsing depends on;
    # armstrong never emits parens, and a bare `BITRATE 0 0` (idle) is still read
    ad2 = _mk_adapter(monkeypatch, sock_dir)
    ad2.scan_telemetry("A", "BITRATE 0 0")
    assert ad2.modes == [0]


def test_station_log_follows_np_stats_cell_base_and_falls_back_to_tmp():
    """Per-cell station logs (2026-09-02): under sweep_runner NP_STATS names
    the cell, so A/B process logs land beside the cell's artifacts and
    survive the harvest; with no NP_STATS the historical /tmp path stands."""
    env = {"NP_STATS": "/root/logs/wdp_armstrong_s0_off_p32768_r0.npstats"}
    assert ArmstrongAdapter.station_log("A", env) == \
        "/root/logs/wdp_armstrong_s0_off_p32768_r0.armA.log"
    assert ArmstrongAdapter.station_log("B", env) == \
        "/root/logs/wdp_armstrong_s0_off_p32768_r0.armB.log"
    # NP_STATS_DIR form (no .npstats suffix): still beside the stats prefix.
    env = {"NP_STATS": "/np/armstrong_s0_r0"}
    assert ArmstrongAdapter.station_log("A", env) == "/np/armstrong_s0_r0.armA.log"
    assert ArmstrongAdapter.station_log("A", {}) == "/tmp/armA.log"
    assert ArmstrongAdapter.station_log("B", {"NP_STATS": "  "}) == "/tmp/armB.log"


def test_extra_args_reach_each_station_and_session_flags_must_agree(monkeypatch, sock_dir):
    """FM cell B2.1 drives `armstrong-fm` through this adapter: the `--fm-*`
    profile flags ride ARMSTRONG_ARGS (both stations) and ARMSTRONG_ARGS_A/_B
    (per station — the squelch classes differ); the session airtime must
    agree on both ends or the launch is refused (a mismatched pair records a
    silent failed connect otherwise)."""
    ad = _mk_adapter(monkeypatch, sock_dir)
    monkeypatch.setenv("ARMSTRONG_ARGS", "--fm-airtime-ms 3600")
    monkeypatch.setenv("ARMSTRONG_ARGS_A", "--fm-class open")
    monkeypatch.setenv("ARMSTRONG_ARGS_B", "--fm-class repeater")
    argvs = []
    monkeypatch.setattr("skywave.adapters.armstrong.sp.run", _fake_run(b"... --no-web ..."))
    monkeypatch.setattr("skywave.adapters.armstrong.sp.Popen",
                        lambda argv, **kw: argvs.append(list(argv)) or _FakeProc())
    ad.start_stations()
    assert len(argvs) == 2
    a, b = argvs
    assert a[a.index("--fm-airtime-ms") + 1] == "3600" == b[b.index("--fm-airtime-ms") + 1]
    assert a[a.index("--fm-class") + 1] == "open"
    assert b[b.index("--fm-class") + 1] == "repeater"
    # Per-station airtimes that disagree are refused before anything launches.
    monkeypatch.setenv("ARMSTRONG_ARGS_B", "--fm-class repeater --fm-airtime-ms 2400")
    argvs.clear()
    with pytest.raises(RuntimeError):
        ad.start_stations()
    assert argvs == []


def test_preclean_patterns_cover_the_fm_binary(monkeypatch, sock_dir):
    ad = _mk_adapter(monkeypatch, sock_dir)
    pat = ad.preclean_patterns()[0]
    import re
    assert re.search(pat, "armstrong-fm --config x --audio sock --callsign W1CAL")
    assert re.search(pat, "armstrong-hf --config x --audio sock --callsign W1CAL")


# ---- SKYW_DIRECTION / SKYW_DATA_HOLD_AFTER_STEP_S (connect-then-fade cells) ----

class _FakeDataSock:
    """Stand-in for socket.create_connection()'s return in link_connect's
    data-socket-opening branch -- setblocking/sendall/close are all no-ops."""
    def setblocking(self, v):
        pass

    def sendall(self, b):
        pass

    def close(self):
        pass


def _patch_link_connect_plumbing(monkeypatch, ad, pump_result=True):
    """Let link_connect run to the socket-opening branch with no real armstrong
    process: _snd becomes a no-op, _pump always reports success (so the
    CONNECTED-wait branch is taken immediately), and socket.create_connection
    (module-level, as the adapter imports it) is faked to record every
    (host, port) it is asked to open. Returns (connections, pump_calls)."""
    connections = []
    monkeypatch.setattr("skywave.adapters.armstrong.socket.create_connection",
                         lambda addr, *a, **kw: connections.append(addr) or _FakeDataSock())
    monkeypatch.setattr(ad, "_snd", lambda s, c: None)
    pump_calls = []

    def fake_pump(*a, **kw):
        pump_calls.append((a, kw))
        return pump_result
    monkeypatch.setattr(ad, "_pump", fake_pump)
    return connections, pump_calls


def test_direction_defaults_to_ab_and_data_flows_caller_to_answerer(monkeypatch, sock_dir, capsys):
    ad = _mk_adapter(monkeypatch, sock_dir)
    assert ad.direction == "ab"
    connections, _ = _patch_link_connect_plumbing(monkeypatch, ad)
    assert ad.link_connect(time.time() + 5) is True
    # adat (the sender) opens A_PORT+1 first, then bdat (the receiver) B_PORT+1.
    assert connections[-2:] == [("127.0.0.1", ad.A_PORT + 1), ("127.0.0.1", ad.B_PORT + 1)]
    assert "DIRECTION ab (caller sends)" in capsys.readouterr().out


def test_direction_ba_swaps_which_port_each_data_socket_opens(monkeypatch, sock_dir, capsys):
    monkeypatch.setenv("SKYW_DIRECTION", "ba")
    ad = _mk_adapter(monkeypatch, sock_dir)
    assert ad.direction == "ba"
    connections, _ = _patch_link_connect_plumbing(monkeypatch, ad)
    assert ad.link_connect(time.time() + 5) is True
    # adat now opens B_PORT+1 (B, the answerer, sends) and bdat A_PORT+1 (A receives) --
    # transfer() is unchanged: it still writes to adat and reads bdat.
    assert connections[-2:] == [("127.0.0.1", ad.B_PORT + 1), ("127.0.0.1", ad.A_PORT + 1)]
    assert "DIRECTION ba (answerer sends)" in capsys.readouterr().out


def test_direction_invalid_value_raises_at_construction(monkeypatch, sock_dir):
    monkeypatch.setenv("SKYW_DIRECTION", "sideways")
    with pytest.raises(ValueError, match="SKYW_DIRECTION"):
        _mk_adapter(monkeypatch, sock_dir)


def test_data_hold_waits_for_the_atten_step_plus_hold_then_opens_sockets(monkeypatch, sock_dir, capsys):
    """connect-then-fade: SIM_ATTEN_SCHEDULE="0:40,16:0" steps at bench t=40; with
    SKYW_DATA_HOLD_AFTER_STEP_S=5 the data sockets must not open before t=45."""
    monkeypatch.setenv("SIM_ATTEN_SCHEDULE", "0:40,16:0")
    monkeypatch.setenv("SKYW_DATA_HOLD_AFTER_STEP_S", "5")
    ad = _mk_adapter(monkeypatch, sock_dir)      # sock + virt_time -> _virt True -> bench_time() path
    assert ad.data_hold_s == 5.0
    ticks = iter([20.0, 30.0, 44.0, 46.0])
    monkeypatch.setattr(ad, "bench_time", lambda: next(ticks))
    connections, pump_calls = _patch_link_connect_plumbing(monkeypatch, ad)
    assert ad.link_connect(time.time() + 5) is True
    assert connections[-2:] == [("127.0.0.1", ad.A_PORT + 1), ("127.0.0.1", ad.B_PORT + 1)]
    # 3 hold-loop pumps (t=20,30,44 all < 45) plus link_connect's own 3 fixed pumps
    # (post-MYCALL ack, the CONNECTED wait, the post-connect settle).
    assert len(pump_calls) == 6, pump_calls
    out = capsys.readouterr().out
    assert "DATA_HOLD until bench t=45.0 (step at 40.0 + 5.0)" in out
    assert "DATA_HOLD released at bench t=46.0" in out


def test_data_hold_is_a_noop_with_no_schedule(monkeypatch, sock_dir):
    monkeypatch.delenv("SIM_ATTEN_SCHEDULE", raising=False)
    monkeypatch.setenv("SKYW_DATA_HOLD_AFTER_STEP_S", "5")
    ad = _mk_adapter(monkeypatch, sock_dir)
    connections, pump_calls = _patch_link_connect_plumbing(monkeypatch, ad)
    assert ad.link_connect(time.time() + 5) is True
    assert connections[-2:] == [("127.0.0.1", ad.A_PORT + 1), ("127.0.0.1", ad.B_PORT + 1)]
    # flat cells are unaffected: only link_connect's own 3 fixed pumps happen.
    assert len(pump_calls) == 3, pump_calls


def test_data_hold_is_a_noop_when_the_schedule_has_no_first_step(monkeypatch, sock_dir):
    """A schedule that holds from t=0 (single segment, no step) must not hold data."""
    monkeypatch.setenv("SIM_ATTEN_SCHEDULE", "16:0")
    monkeypatch.setenv("SKYW_DATA_HOLD_AFTER_STEP_S", "5")
    ad = _mk_adapter(monkeypatch, sock_dir)
    connections, pump_calls = _patch_link_connect_plumbing(monkeypatch, ad)
    assert ad.link_connect(time.time() + 5) is True
    assert connections[-2:] == [("127.0.0.1", ad.A_PORT + 1), ("127.0.0.1", ad.B_PORT + 1)]
    assert len(pump_calls) == 3, pump_calls


@pytest.mark.parametrize("bad", ["not-a-number", "-1", "-0.5"])
def test_data_hold_bad_value_raises_at_construction(monkeypatch, sock_dir, bad):
    monkeypatch.setenv("SKYW_DATA_HOLD_AFTER_STEP_S", bad)
    with pytest.raises(ValueError, match="SKYW_DATA_HOLD_AFTER_STEP_S"):
        _mk_adapter(monkeypatch, sock_dir)


# ---- orderly close (2026-10-10, V acceptance call 4) ----------------------
import socket as _socket


def _wire_control(monkeypatch, ad):
    """Give the adapter two real control sockets (socketpairs) with the far
    ends returned, and stub the base class's SIGTERM step."""
    a, a_far = _socket.socketpair()
    b, b_far = _socket.socketpair()
    for s in (a, b):
        s.setblocking(False)
    ad.a, ad.b = a, b
    ad.nm = {a: "A", b: "B"}
    ad.buf = {a: b"", b: b""}
    sent = []
    monkeypatch.setattr(ad, "_snd", lambda s, c: sent.append((ad.nm[s], c)))
    monkeypatch.setattr("skywave.modem_adapter.ModemAdapter.teardown_stations",
                        lambda self: None)
    return a_far, b_far, sent


def test_teardown_waits_for_both_stations_to_report_the_link_down(monkeypatch, sock_dir, capsys):
    ad = _mk_adapter(monkeypatch, sock_dir)
    a_far, b_far, sent = _wire_control(monkeypatch, ad)
    ad.on_line("A", "CONNECTED W1CAL W1ANS 2300")
    ad.on_line("B", "CONNECTED W1ANS W1CAL 2300")
    a_far.sendall(b"PTT ON\rDISCONNECTED\r")
    b_far.sendall(b"DISCONNECTED\r")
    t0 = time.time()
    ad.teardown_stations()
    assert ("A", "DISCONNECT") in sent
    out = capsys.readouterr().out
    assert "TEARDOWN close A=down B=down" in out
    assert time.time() - t0 < 5, "returned as soon as both were down"


def test_teardown_close_wait_is_bounded(monkeypatch, sock_dir, capsys):
    monkeypatch.setenv("SKYW_CLOSE_WAIT_S", "1")
    ad = _mk_adapter(monkeypatch, sock_dir)
    far = _wire_control(monkeypatch, ad)  # keep the far ends open: EOF would read as down
    ad.on_line("A", "CONNECTED W1CAL W1ANS 2300")
    ad.on_line("B", "CONNECTED W1ANS W1CAL 2300")
    t0 = time.time()
    ad.teardown_stations()
    del far
    assert 0.9 <= time.time() - t0 < 3
    assert "TEARDOWN close A=open B=open" in capsys.readouterr().out


def test_teardown_waits_for_nothing_when_the_link_never_came_up(monkeypatch, sock_dir, capsys):
    ad = _mk_adapter(monkeypatch, sock_dir)
    _wire_control(monkeypatch, ad)
    t0 = time.time()
    ad.teardown_stations()
    assert time.time() - t0 < 1, "a fail_connect row must not idle the bound"
    assert "TEARDOWN close A=never B=never" in capsys.readouterr().out


def test_teardown_counts_a_closed_control_socket_as_down(monkeypatch, sock_dir, capsys):
    ad = _mk_adapter(monkeypatch, sock_dir)
    a_far, b_far, _ = _wire_control(monkeypatch, ad)
    ad.on_line("A", "CONNECTED W1CAL W1ANS 2300")
    ad.on_line("B", "CONNECTED W1ANS W1CAL 2300")
    a_far.sendall(b"DISCONNECTED\r")
    b_far.close()                       # B exited without a line
    ad.teardown_stations()
    assert "TEARDOWN close A=down B=eof" in capsys.readouterr().out


def test_close_wait_zero_restores_the_old_fixed_sleep(monkeypatch, sock_dir, capsys):
    monkeypatch.setenv("SKYW_CLOSE_WAIT_S", "0")
    ad = _mk_adapter(monkeypatch, sock_dir)
    _wire_control(monkeypatch, ad)
    ad.on_line("A", "CONNECTED W1CAL W1ANS 2300")
    slept = []
    monkeypatch.setattr("skywave.adapters.armstrong.time.sleep", lambda s: slept.append(s))
    ad.teardown_stations()
    assert slept == [2]
    assert "TEARDOWN close" not in capsys.readouterr().out


def test_one_station_eof_while_the_other_stays_linked_does_not_spin(monkeypatch, sock_dir, capsys):
    monkeypatch.setenv("SKYW_CLOSE_WAIT_S", "1")
    ad = _mk_adapter(monkeypatch, sock_dir)
    a_far, b_far, _ = _wire_control(monkeypatch, ad)
    ad.on_line("A", "CONNECTED W1CAL W1ANS 2300")
    ad.on_line("B", "CONNECTED W1ANS W1CAL 2300")
    a_far.close()                       # A gone; B stays linked and silent
    import select as _select
    real, calls = _select.select, []
    monkeypatch.setattr("skywave.adapters.armstrong.select.select",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    ad.teardown_stations()
    del b_far
    assert "TEARDOWN close A=eof B=open" in capsys.readouterr().out
    assert len(calls) < 20, f"busy-spun on an EOF'd socket: {len(calls)} selects in 1 s"


def test_close_wait_is_clamped_inside_the_runners_hard_kill(monkeypatch, sock_dir, capsys):
    ad = _mk_adapter(monkeypatch, sock_dir)       # default 120 s bound
    far = _wire_control(monkeypatch, ad)
    ad.on_line("A", "CONNECTED W1CAL W1ANS 2300")
    monkeypatch.setenv("SKYW_KILL_AT", f"{time.time() + ad.KILL_RESERVE_S + 1:.3f}")
    t0 = time.time()
    ad.teardown_stations()
    del far
    assert time.time() - t0 < 3, "the wait must end KILL_RESERVE_S before the kill"
    assert "TEARDOWN close A=open" in capsys.readouterr().out


def test_a_sigterm_during_teardown_ends_the_wait(monkeypatch, sock_dir, capsys):
    ad = _mk_adapter(monkeypatch, sock_dir)
    far = _wire_control(monkeypatch, ad)
    ad.on_line("A", "CONNECTED W1CAL W1ANS 2300")
    ad._terminating = True
    t0 = time.time()
    ad.teardown_stations()
    del far
    assert time.time() - t0 < 1


@pytest.mark.parametrize("bad", ["soon", "-5"])
def test_close_wait_bad_value_raises_at_construction(monkeypatch, sock_dir, bad):
    monkeypatch.setenv("SKYW_CLOSE_WAIT_S", bad)
    with pytest.raises(ValueError, match="SKYW_CLOSE_WAIT_S"):
        _mk_adapter(monkeypatch, sock_dir)


@pytest.mark.parametrize("bad", ["soon", "-5"])
def test_close_wait_bad_value_refuses_the_run(monkeypatch, sock_dir, capsys, bad):
    """Through the entry point the runner uses: exit 3 and one FAIL: line, so the
    run stops with no row, instead of exit 1 and a failed row per cell."""
    from skywave.modem_adapter import run_adapter
    monkeypatch.setenv("SKYW_CLOSE_WAIT_S", bad)
    monkeypatch.setenv("SIM_TRANSPORT", "sock")
    monkeypatch.setenv("SIM_SOCK_DIR", sock_dir)

    def no_run(self):
        raise AssertionError("run() reached after a refused configuration")
    monkeypatch.setattr(ArmstrongAdapter, "run", no_run)
    assert run_adapter(ArmstrongAdapter, argv=["512", "60"], env=dict(os.environ)) == 3
    fails = [ln for ln in capsys.readouterr().out.splitlines() if "FAIL:" in ln]
    assert len(fails) == 1
    assert fails[0].startswith(f"ARMSTRONG_CONFIG FAIL: SKYW_CLOSE_WAIT_S={bad!r}")


@pytest.mark.parametrize("env,names", [
    ({"SKYW_DIRECTION": "sideways"}, "SKYW_DIRECTION"),
    ({"SKYW_DATA_HOLD_AFTER_STEP_S": "soon"}, "SKYW_DATA_HOLD_AFTER_STEP_S"),
    ({"SKYW_DATA_HOLD_AFTER_STEP_S": "-1"}, "SKYW_DATA_HOLD_AFTER_STEP_S"),
    ({"ARM_SETTLE_S": "briefly"}, "ARM_SETTLE_S='briefly'"),
    ({"SKYW_SESSION": "any", "SKYW_DIRECTION": "ba"}, "SKYW_SESSION"),
    ({"ARMSTRONG_ARGS_A": "--fm-airtime-ms 3600",
      "ARMSTRONG_ARGS_B": "--fm-airtime-ms 2400"}, "--fm-airtime-ms"),
    # an unbalanced quote: shlex's own text ("No closing quotation") names nothing
    ({"ARMSTRONG_ARGS": '--fm-class "open'}, "ARMSTRONG_ARGS="),
    ({"ARMSTRONG_ARGS_B": "--fm-class 'repeater"}, "ARMSTRONG_ARGS_B="),
])
def test_every_setting_the_constructor_reads_refuses_the_run(monkeypatch, sock_dir,
                                                              capsys, env, names):
    """The eighteenth review: SKYW_DIRECTION and the data hold raised
    RuntimeError, which the entry point lets through (exit 1, a failed row per
    cell). The session direction and the per-station airtime were refused only
    after the simulator was up. All are settings, known before anything
    launches: exit 3 and one line naming the setting."""
    from skywave.modem_adapter import run_adapter
    for k in ("SKYW_DIRECTION", "SKYW_DATA_HOLD_AFTER_STEP_S", "ARM_SETTLE_S",
              "SKYW_SESSION", "ARMSTRONG_ARGS", "ARMSTRONG_ARGS_A", "ARMSTRONG_ARGS_B",
              "SKYW_CLOSE_WAIT_S"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SIM_TRANSPORT", "sock")
    monkeypatch.setenv("SIM_SOCK_DIR", sock_dir)

    def no_run(self):
        raise AssertionError("run() reached after a refused configuration")
    monkeypatch.setattr(ArmstrongAdapter, "run", no_run)
    assert run_adapter(ArmstrongAdapter, argv=["512", "60"], env=dict(os.environ)) == 3
    fails = [ln for ln in capsys.readouterr().out.splitlines() if "FAIL:" in ln]
    assert len(fails) == 1, fails
    assert fails[0].startswith("ARMSTRONG_CONFIG FAIL: ") and names in fails[0]


def test_runner_kill_pad_covers_the_default_close_wait(monkeypatch, sock_dir):
    from skywave.sweep_runner import BUILTIN_ADAPTERS
    ad = _mk_adapter(monkeypatch, sock_dir)
    assert BUILTIN_ADAPTERS["armstrong"]["kill_pad"] >= 90 + ad.close_wait_s


def test_a_sigterm_before_teardown_exits_through_finally(monkeypatch, sock_dir):
    import signal, threading, os as _os
    ad = _mk_adapter(monkeypatch, sock_dir)
    ran = []
    monkeypatch.setattr(ad, "preclean_patterns", lambda: [])
    monkeypatch.setattr(ad, "launch_channel", lambda: None)
    monkeypatch.setattr(ad, "start_stations", lambda: None)
    monkeypatch.setattr(ad, "wait_ready", lambda d: True)
    monkeypatch.setattr(ad, "link_connect", lambda d: time.sleep(5) or True)
    monkeypatch.setattr(ad, "teardown_stations", lambda: ran.append("stations"))
    monkeypatch.setattr(ad, "teardown_channel", lambda: ran.append("channel"))
    prev = signal.getsignal(signal.SIGTERM)
    try:
        threading.Timer(0.2, lambda: _os.kill(_os.getpid(), signal.SIGTERM)).start()
        with pytest.raises(SystemExit) as e:
            ad.run()
        assert e.value.code == 128 + signal.SIGTERM
        assert ran == ["stations", "channel"], "the finally must run on the runner's kill"
    finally:
        signal.signal(signal.SIGTERM, prev)
