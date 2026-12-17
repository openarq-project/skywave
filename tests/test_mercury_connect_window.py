"""Mercury's per-attempt CONNECT window (SKYW_MERCURY_ATTEMPT_S / _ATTEMPTS) and the
runner's SKYW_KILL_PAD_EXTRA.

Why (MERCURY-REFRESH2, 2026-10-17): the adapter gave each CONNECT attempt a fixed 45 s.
Mercury >= 1.9.18 sends its MFSK CALL ~27 s in and its ACCEPT reaches the caller ~54 s
in, so every MFSK connect was aborted (47/48 heard-and-aborted at d24/off). The window
becomes an env knob; unset, the instrument must stay byte-identical.

Run:  cd skywave && python3 -m pytest tests/test_mercury_connect_window.py -q
"""
import time

import pytest

from skywave.modem_adapter import AdapterConfig
from skywave.adapters import mercury as merc
from skywave import sweep_runner as sr


@pytest.fixture
def no_gate(monkeypatch):
    monkeypatch.setattr(merc.MercuryAdapter, "_gate_provenance", lambda self: {})
    for k in ("SKYW_MERCURY_ATTEMPT_S", "SKYW_MERCURY_ATTEMPTS", "SKYW_KILL_AT",
              "SKYW_KILL_PAD_EXTRA"):
        monkeypatch.delenv(k, raising=False)


def _ad(timeout="60"):
    return merc.MercuryAdapter(AdapterConfig.from_env(argv=["4096", timeout], env={}))


def test_default_window_is_the_old_instrument(no_gate, capsys):
    ad = _ad()
    assert (ad.attempt_s, ad.attempts, ad.connect_timeout_s) == (45.0, 3, 150.0)
    assert "mercury connect window" not in capsys.readouterr().out


def test_env_widens_window_and_budget(no_gate, monkeypatch, capsys):
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPT_S", "150")
    ad = _ad()
    assert ad.attempt_s == 150.0 and ad.attempts == 3
    assert ad.connect_timeout_s == 3 * (150 + 3.5) + 5.0
    assert "attempts=3 attempt_s=150" in capsys.readouterr().out


def test_budget_never_shrinks_below_the_old_150(no_gate, monkeypatch):
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPT_S", "20")
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPTS", "1")
    assert _ad().connect_timeout_s == 150.0


@pytest.mark.parametrize("a,n", [("0", ""), ("-5", ""), ("", "0"), ("x", ""), ("", "x"), ("", "2.5"),
                                 ("inf", ""), ("nan", ""), ("", "-1")])
def test_bad_values_refuse_the_run(no_gate, monkeypatch, capsys, a, n):
    """A knob the adapter cannot honour is a configuration error: exit 3 and one
    FAIL: line, which the runner quotes before it stops. A bare ValueError exits
    1, and the runner scores that as a failed row and carries on."""
    if a:
        monkeypatch.setenv("SKYW_MERCURY_ATTEMPT_S", a)
    if n:
        monkeypatch.setenv("SKYW_MERCURY_ATTEMPTS", n)
    with pytest.raises(SystemExit) as e:
        _ad()
    assert e.value.code == 3
    fails = [ln for ln in capsys.readouterr().out.splitlines() if "FAIL:" in ln]
    assert len(fails) == 1, fails
    assert fails[0].startswith("MERCURY_CONNECT_WINDOW FAIL: ")
    for knob, val in (("SKYW_MERCURY_ATTEMPT_S", a), ("SKYW_MERCURY_ATTEMPTS", n)):
        if val:
            assert f"{knob}={val!r}" in fails[0]


def test_a_bad_knob_exits_3_as_a_process(tmp_path):
    """The whole path the runner sees: the adapter's exit code and its one line."""
    import os, subprocess, sys
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SIM_", "SKYW_"))}
    env["SKYW_MERCURY_ATTEMPT_S"] = "ninety"
    # this tree's package, not whichever skywave is installed
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.dirname(merc.__file__)))
    code = ("from skywave.modem_adapter import run_adapter\n"
            "from skywave.adapters import mercury as m\n"
            "m.MercuryAdapter._gate_provenance = lambda self: {}\n"
            "def no_run(self): raise AssertionError('run() reached')\n"
            "m.MercuryAdapter.run = no_run\n"
            "raise SystemExit(run_adapter(m.MercuryAdapter, argv=['4096', '60']))\n")
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(tmp_path),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
    assert "MERCURY_CONNECT_WINDOW FAIL: " in r.stdout
    assert "Traceback" not in r.stderr


def test_good_values_still_pass(no_gate, monkeypatch, capsys):
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPT_S", " 90.5 ")
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPTS", "4")
    ad = _ad()
    assert (ad.attempt_s, ad.attempts) == (90.5, 4)
    assert "FAIL:" not in capsys.readouterr().out


def test_short_kill_budget_fails_closed(no_gate, monkeypatch, capsys):
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPT_S", "150")
    # the old pad: timeout 1300 + 80 cannot hold a 465.5 s connect budget
    monkeypatch.setenv("SKYW_KILL_AT", f"{time.time() + 1300 + 80:.3f}")
    with pytest.raises(SystemExit) as e:
        _ad("1300")
    assert e.value.code == 3
    assert "MERCURY_KILL_BUDGET_SHORT" in capsys.readouterr().out


def test_padded_kill_budget_passes(no_gate, monkeypatch):
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPT_S", "150")
    monkeypatch.setenv("SKYW_KILL_AT", f"{time.time() + 1300 + 80 + 420:.3f}")
    assert _ad("1300").connect_timeout_s == 465.5


def test_link_connect_uses_the_window(no_gate, monkeypatch):
    """The loop pumps each attempt for attempt_s and makes `attempts` tries."""
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPT_S", "7")
    monkeypatch.setenv("SKYW_MERCURY_ATTEMPTS", "2")
    ad = _ad()
    sent, windows = [], []
    t = [1000.0]
    monkeypatch.setattr(merc.time, "time", lambda: t[0])
    monkeypatch.setattr(merc.time, "sleep", lambda s: None)
    monkeypatch.setattr(merc.socket, "create_connection", lambda *a, **k: _Sock())
    ad._snd = lambda s, c: sent.append(c)

    def pump(deadline, stop=None):
        if stop is not None:
            windows.append(deadline - t[0])
        return False
    ad._pump = pump
    assert ad.link_connect(t[0] + ad.connect_timeout_s) is False
    assert windows == [7.0, 7.0]
    assert sent.count("CONNECT W2XYZ W1ABC") == 2


class _Sock:
    def setblocking(self, b):
        pass


def test_kill_pad_extra(monkeypatch):
    monkeypatch.delenv("SKYW_KILL_PAD_EXTRA", raising=False)
    assert sr.kill_pad({"kill_pad": 80}) == 80
    monkeypatch.setenv("SKYW_KILL_PAD_EXTRA", "330")
    assert sr.kill_pad({"kill_pad": 80}) == 410
    monkeypatch.setenv("SKYW_KILL_PAD_EXTRA", "-1")
    with pytest.raises(ValueError):
        sr.kill_pad({"kill_pad": 80})
