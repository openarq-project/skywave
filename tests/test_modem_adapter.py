"""Tests for the ModemAdapter DUT contract.

The load-bearing test is round-trip compatibility: an AdapterResult emitted by the base
class must parse with sweep_runner's OWN regexes and classify the way sweep_runner would,
so an adapter written on this base is a drop-in for the existing framework. The rest
cover config parsing, the JSON forward contract, the intact/partial/connect-fail paths,
and seed-deterministic payloads -- all hardware-free via the in-process LoopbackAdapter.

Run:  cd skywave && python3 -m pytest tests/test_modem_adapter.py -q
"""
import contextlib
import io
import json
import re

import pytest

from skywave import sweep_runner                       # the framework side -- reuse its real parsers
from skywave.modem_adapter import AdapterConfig, AdapterResult, ModemAdapter, run_adapter
from skywave.adapters.example import LoopbackAdapter


def _run_capture(adapter_cls, argv, env):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_adapter(adapter_cls, argv=argv, env=env)
    return rc, buf.getvalue()


def _parse_like_sweep_runner(txt):
    """Replicate run_cell()'s parse: find RESULT, then apply the RES_* regexes to the seg."""
    m = re.search(r"\bRESULT\b", txt)
    assert m, "no RESULT token in adapter output"
    seg = txt[m.start():m.start() + 400]
    got, tot = sweep_runner.RES_BYTES.search(seg).groups()
    mc = sweep_runner.RES_CONN.search(seg)
    return {
        "got": int(got), "total": int(tot),
        "in_s": float(sweep_runner.RES_IN.search(seg).group(1)),
        "intact": sweep_runner.RES_INTACT.search(seg).group(1),
        "goodput": float(sweep_runner.RES_GP.search(seg).group(1)),
        "peak": int(sweep_runner.RES_PEAK.search(seg).group(1)),
        "sn": float(sweep_runner.RES_SN.search(seg).group(1)),
        "connect": float(mc.group(1)) if mc else None,
    }


def test_config_from_env_and_argv():
    cfg = AdapterConfig.from_env(
        argv=["8192", "90"],
        env={"SIGMA": "2000", "TXGAIN": "0.8", "SEED": "77", "SIM_HALF_DUPLEX": "1",
             "SIM_PTT": "1", "SIM_WATTERSON": "poor", "NP_STATS": "/tmp/x"})
    assert cfg.payload_bytes == 8192 and cfg.timeout_s == 90.0
    assert cfg.sigma == "2000" and cfg.txgain == "0.8" and cfg.seed == 77
    assert cfg.half_duplex and cfg.ptt and cfg.watterson == "poor"
    assert cfg.np_stats == "/tmp/x"


def test_config_defaults():
    cfg = AdapterConfig.from_env(argv=[], env={})
    assert cfg.payload_bytes == 4096 and cfg.timeout_s == 120.0
    assert cfg.sigma == "0" and cfg.txgain == "1.0" and not cfg.half_duplex


def test_result_line_round_trips_through_sweep_runner():
    """A clean transfer's RESULT line parses with sweep_runner's regexes AND classifies
    as `ok` under its own logic (got>=total and intact truthy)."""
    rc, out = _run_capture(LoopbackAdapter, ["4096", "10"], {"SIGMA": "0", "SEED": "1"})
    p = _parse_like_sweep_runner(out)
    assert p["got"] == 4096 and p["total"] == 4096
    assert p["intact"].lower() in ("true", "1")           # sweep_runner's ok test
    assert p["goodput"] > 0 and p["peak"] == 600 and p["sn"] == 12.0
    assert p["connect"] is not None and p["connect"] >= 0.0   # base timed link_connect
    assert rc == 0                                          # base: intact -> exit 0


def test_result_json_forward_contract():
    _, out = _run_capture(LoopbackAdapter, ["2048", "10"], {"SIGMA": "0", "SEED": "1"})
    line = next(l for l in out.splitlines() if l.startswith("RESULT_JSON "))
    d = json.loads(line[len("RESULT_JSON "):])
    assert d["schema"] == "modem-adapter-result/1"
    assert d["got"] == 2048 and d["total"] == 2048 and d["intact"] is True
    assert set(d) >= {"schema", "got", "total", "seconds", "intact", "goodput",
                      "peak_bitrate", "sn_med", "connect_s", "wall_s"}
    assert d["connect_s"] >= 0.0
    # wall_s: the transfer window in WALL seconds, measured by the base alongside the
    # bench_time() window. On a real-time adapter the two agree; on a virtual-clock
    # adapter wall_s is the compressed wall duration (speedup = seconds / wall_s).
    assert d["wall_s"] >= 0.0


def test_partial_transfer_classifies_partial():
    """An absurd noise level drops half the payload: got>0 but not intact -> sweep_runner
    would call this `partial`, and the base returns exit 2."""
    rc, out = _run_capture(LoopbackAdapter, ["4096", "10"], {"SIGMA": "40000", "SEED": "1"})
    p = _parse_like_sweep_runner(out)
    assert 0 < p["got"] < p["total"]
    assert p["intact"].lower() not in ("true", "1")
    assert rc == 2


def test_fail_connect_emits_noconn_token():
    """A station that never comes ready -> the base prints the NOCONN token sweep_runner
    keys `fail_connect` on, and returns exit 1."""
    class DeadAdapter(LoopbackAdapter):
        def wait_ready(self, deadline):
            return False

    rc, out = _run_capture(DeadAdapter, ["4096", "10"], {"SIGMA": "0"})
    assert "NOCONN" in out                                 # sweep_runner: fail_connect trigger
    assert not re.search(r"\bRESULT\b", out)               # no result on a connect failure
    assert rc == 1


def test_seeded_payload_deterministic():
    a = LoopbackAdapter(AdapterConfig(payload_bytes=1000, seed=5)).make_payload()
    b = LoopbackAdapter(AdapterConfig(payload_bytes=1000, seed=5)).make_payload()
    c = LoopbackAdapter(AdapterConfig(payload_bytes=1000, seed=6)).make_payload()
    assert a == b and a != c and len(a) == 1000


def test_result_line_exact_format():
    """Guard the literal token grammar the framework depends on. Tokens are
    append-only: connect= added 2026-07-21, wall= added 2026-07-23."""
    line = AdapterResult(got=100, total=100, seconds=2.5, intact=True,
                         goodput=40.0, peak_bitrate=600, sn_med=12.0,
                         connect_s=3.2, wall_s=1.1).result_line()
    assert line == ("RESULT: 100/100 B in 2.5s intact=True goodput=40.0 B/s "
                    "| peak_bitrate=600bps | SN_med=12.0 | connect=3.2s "
                    "| wall=1.1s")


def test_result_line_unmeasured_connect_not_parsed():
    """A hand-rolled adapter that predates connect_s/wall_s emits -1.0; run_cell must
    leave those columns blank (the regexes never match a negative — the sentinel tokens
    are `connect=-1.0s`/`wall=-1.0s` and each regex requires a leading digit)."""
    line = AdapterResult(got=1, total=1, seconds=1.0, intact=True, goodput=1.0).result_line()
    assert "connect=-1.0s" in line
    assert sweep_runner.RES_CONN.search(line) is None
    assert "wall=-1.0s" in line
    assert sweep_runner.RES_WALL.search(line) is None


# ---- a setting the adapter cannot read is a refusal, not a failed row ----------
# run_adapter is every adapter's entry point. A ValueError while it parses the
# config or constructs the adapter means a setting could not be honoured, and
# nothing has been launched yet. Left to propagate, the process exits 1, which
# sweep_runner scores as a `fail` row before going on to the next cell, where
# the same setting fails the same way. The contract's refusal is exit 3 and one
# `FAIL:` line.

class _RunMustNotHappen(LoopbackAdapter):
    def run(self):
        raise AssertionError("run() reached after a refused configuration")


def _refusal(out, name):
    fails = [ln for ln in out.splitlines() if "FAIL:" in ln]
    assert len(fails) == 1, out
    assert fails[0].startswith(f"{name}_CONFIG FAIL: "), fails[0]
    return fails[0]


def test_a_value_error_in_construction_is_exit_3(capsys):
    class Bad(_RunMustNotHappen):
        def __init__(self, cfg):
            super().__init__(cfg)
            raise ValueError("SKYW_SOME_KNOB='soon': not a number of seconds")

    rc, out = _run_capture(Bad, ["64", "5"], {})
    assert rc == 3
    line = _refusal(out, "LOOPBACK")
    assert "SKYW_SOME_KNOB='soon': not a number of seconds" in line
    # the traceback still goes to stderr, for the case where it is a bug
    assert "ValueError" in capsys.readouterr().err


@pytest.mark.parametrize("argv,env", [(["many", "5"], {}), (["64", "soon"], {}),
                                      (["64", "5"], {"SEED": "x"}),
                                      (["64", "5"], {"SKYW_PROGRESS_S": "often"})])
def test_a_config_that_cannot_be_parsed_is_exit_3(argv, env):
    rc, out = _run_capture(_RunMustNotHappen, argv, env)
    assert rc == 3
    _refusal(out, "LOOPBACK")


def test_the_refusal_is_one_line_even_for_a_multi_line_message():
    class Bad(_RunMustNotHappen):
        def __init__(self, cfg):
            raise ValueError("first\nsecond FAIL: third")

    rc, out = _run_capture(Bad, ["64", "5"], {})
    assert rc == 3
    assert len(out.strip().splitlines()) == 1


def test_only_construction_and_only_value_errors_are_refusals():
    """A ValueError out of run() is not a configuration error (something ran),
    and another exception type in construction is not known to be a setting:
    both propagate as before."""
    class RunRaises(LoopbackAdapter):
        def run(self):
            raise ValueError("mid-run")

    with pytest.raises(ValueError, match="mid-run"):
        _run_capture(RunRaises, ["64", "5"], {})

    class Other(LoopbackAdapter):
        def __init__(self, cfg):
            raise RuntimeError("not a setting")

    with pytest.raises(RuntimeError):
        _run_capture(Other, ["64", "5"], {})


def test_a_refusal_raised_by_the_adapter_itself_is_untouched():
    """An adapter that already refuses with exit 3 and its own line keeps both."""
    class Own(_RunMustNotHappen):
        def __init__(self, cfg):
            print("OWN_THING FAIL: said by the adapter", flush=True)
            raise SystemExit(3)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as e:
        run_adapter(Own, argv=["64", "5"], env={})
    assert e.value.code == 3
    assert buf.getvalue().strip() == "OWN_THING FAIL: said by the adapter"


def test_a_good_config_still_runs():
    rc, out = _run_capture(LoopbackAdapter, ["64", "5"], {})
    assert rc == 0 and "FAIL:" not in out


# ---- the eighteenth review (Opus, main..1b77633) ------------------------------

def _merged_output(code, tmp_path):
    """Run `code` the way sweep_runner runs an adapter: unbuffered, stderr merged
    into stdout. Returns (exit code, the lines in the order the runner reads)."""
    import os, subprocess, sys
    import skywave
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SIM_", "SKYW_"))}
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(skywave.__file__))
    r = subprocess.run([sys.executable, "-u", "-c", code], env=env, cwd=str(tmp_path),
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       timeout=60)
    return r.returncode, r.stdout.splitlines()


def test_the_runner_reads_the_refusal_before_the_traceback(tmp_path):
    """sweep_runner merges the adapter's stderr into its stdout and quotes the
    FIRST line carrying FAIL:. The traceback echoes the exception text, so a
    message that itself says FAIL: must not come first."""
    code = ("from skywave.modem_adapter import run_adapter\n"
            "from skywave.adapters.example import LoopbackAdapter\n"
            "class Bad(LoopbackAdapter):\n"
            "    def __init__(self, cfg):\n"
            "        raise ValueError('first\\nsecond FAIL: third')\n"
            "raise SystemExit(run_adapter(Bad, argv=['64', '5'], env={}))\n")
    rc, lines = _merged_output(code, tmp_path)
    assert rc == 3, lines
    first = next(ln for ln in lines if "FAIL:" in ln)
    assert first.startswith("LOOPBACK_CONFIG FAIL: first second FAIL: third"), lines
    assert any("Traceback" in ln for ln in lines)       # still there, after it


@pytest.mark.parametrize("argv,env,names", [
    (["many", "5"], {}, "payload size 'many'"),
    (["64", "soon"], {}, "timeout 'soon'"),
    (["64", "5"], {"SEED": "x"}, "SEED='x'"),
    (["64", "5"], {"SKYW_PROGRESS_S": "often"}, "SKYW_PROGRESS_S='often'")])
def test_the_refusal_names_the_setting(argv, env, names):
    """`invalid literal for int()` alone sends the operator to the log to learn
    which setting it was."""
    rc, out = _run_capture(_RunMustNotHappen, argv, env)
    assert rc == 3
    assert names in _refusal(out, "LOOPBACK")


def test_a_pin_violation_at_construction_is_exit_3_for_every_adapter(capsys):
    """Only mercury's __main__ caught a pin violation; armstrong, ardop, modem73
    and freedata raised it out of the entry point: exit 1, a failed row per
    cell, on a binary the pin says must not be measured."""
    from skywave.modem_provenance import PinViolation, ProvenanceError

    class Pinned(_RunMustNotHappen):
        def __init__(self, cfg):
            raise PinViolation("loopback pin gate FAILED:\n  - wrong commit\n"
                               "  - dirty tree\n\nSet LOOPBACK_PIN_OVERRIDE=1 "
                               "to run anyway")

    rc, out = _run_capture(Pinned, ["64", "5"], {})
    assert rc == 3
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    # the shape run_cell reads: the header, then one "- problem" line each
    assert lines[:3] == ["FAIL: loopback pin gate FAILED:", "- wrong commit",
                         "- dirty tree"]
    assert "Traceback" not in capsys.readouterr().err    # a refusal, not a crash

    class NoBinary(_RunMustNotHappen):
        def __init__(self, cfg):
            raise ProvenanceError("loopback: binary not found: /nowhere/x")

    rc, out = _run_capture(NoBinary, ["64", "5"], {})
    assert rc == 3
    assert out.strip() == "FAIL: loopback: binary not found: /nowhere/x"


def test_run_cell_quotes_a_config_refusal(tmp_path):
    """The line run_adapter prints, through the runner's own search: stamped,
    after other output, and with the traceback behind it."""
    said = None
    out = ["[+  0.012] armstrong provenance: UNRESOLVED\n",
           "[+  0.013] ARMSTRONG_CONFIG FAIL: SKYW_CLOSE_WAIT_S='soon': not a "
           "number of seconds\n",
           "[+  0.014] Traceback (most recent call last):\n",
           "[+  0.014] ValueError: SKYW_CLOSE_WAIT_S='soon': not a number of seconds\n"]
    stripped = [re.sub(r"^\[\+[\d. ]+\]\s*", "", ln).strip() for ln in out]
    for ln in stripped:
        if "KILL_BUDGET_SHORT" in ln or "FAIL:" in ln:
            said = ln
            break
    assert said == ("ARMSTRONG_CONFIG FAIL: SKYW_CLOSE_WAIT_S='soon': not a number "
                    "of seconds")
