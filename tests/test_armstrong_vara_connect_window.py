"""armstrong's and VARA's per-attempt CONNECT window (SKYW_ARMSTRONG_ATTEMPT_S / _ATTEMPTS,
SKYW_VARA_ATTEMPT_S / _ATTEMPTS), the same knob Mercury got on 2026-10-17, now shared
through ModemAdapter._connect_window_from_env.

Why (2026-10-19): at the T5 depth floors the fixed windows (armstrong 60 s, VARA 75 s),
not the modems, ended most connect attempts: armstrong's deep connect episode runs
~125 s and its caller gives up by itself at ~140 s; VARA's d24/poor connects came only
on the third attempt (194-203 s). Unset, each instrument must stay byte-identical.

Run:  cd skywave && python3 -m pytest tests/test_armstrong_vara_connect_window.py -q
"""
import time

import pytest

from skywave.modem_adapter import AdapterConfig
from skywave.adapters import armstrong as arm
from skywave.adapters import vara

KNOBS = ("SKYW_ARMSTRONG_ATTEMPT_S", "SKYW_ARMSTRONG_ATTEMPTS", "SKYW_VARA_ATTEMPT_S",
         "SKYW_VARA_ATTEMPTS", "SKYW_KILL_AT", "SKYW_KILL_PAD_EXTRA")

# (module, adapter class, env prefix, default window, default budget, pause)
CASES = [(arm, arm.ArmstrongAdapter, "ARMSTRONG", 60.0, 200.0, 3.5),
         (vara, vara.VaraAdapter, "VARA", 75.0, 250.0, 3.7)]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in KNOBS:
        monkeypatch.delenv(k, raising=False)


def _ad(cls, timeout="60"):
    return cls(AdapterConfig.from_env(argv=["4096", timeout], env={}))


@pytest.mark.parametrize("mod,cls,up,win,budget,pause", CASES)
def test_default_window_is_the_old_instrument(mod, cls, up, win, budget, pause, capsys):
    ad = _ad(cls)
    assert (ad.attempt_s, ad.attempts, ad.connect_timeout_s, ad.attempt_pause_s) == (win, 3, budget, pause)
    assert "connect window" not in capsys.readouterr().out


@pytest.mark.parametrize("mod,cls,up,win,budget,pause", CASES)
def test_env_widens_window_and_budget(mod, cls, up, win, budget, pause, monkeypatch, capsys):
    monkeypatch.setenv(f"SKYW_{up}_ATTEMPT_S", "180")
    ad = _ad(cls)
    assert ad.attempt_s == 180.0 and ad.attempts == 3
    assert ad.connect_timeout_s == pytest.approx(3 * (180 + pause) + 5.0)
    assert f"{cls.name} connect window: attempts=3 attempt_s=180" in capsys.readouterr().out


@pytest.mark.parametrize("mod,cls,up,win,budget,pause", CASES)
def test_budget_never_shrinks_below_the_default(mod, cls, up, win, budget, pause, monkeypatch):
    monkeypatch.setenv(f"SKYW_{up}_ATTEMPT_S", "10")
    monkeypatch.setenv(f"SKYW_{up}_ATTEMPTS", "1")
    assert _ad(cls).connect_timeout_s == budget


@pytest.mark.parametrize("mod,cls,up,win,budget,pause", CASES)
@pytest.mark.parametrize("a,n", [("0", ""), ("-5", ""), ("", "0"), ("x", ""), ("", "x"), ("", "2.5"),
                                 ("inf", ""), ("nan", ""), ("", "-1")])
def test_bad_values_refuse_the_run(mod, cls, up, win, budget, pause, a, n, monkeypatch,
                                   capsys):
    """Exit 3 and one FAIL: line (a configuration error the runner stops on), not
    a bare ValueError (exit 1: a failed row, and the run carries on)."""
    if a:
        monkeypatch.setenv(f"SKYW_{up}_ATTEMPT_S", a)
    if n:
        monkeypatch.setenv(f"SKYW_{up}_ATTEMPTS", n)
    with pytest.raises(SystemExit) as e:
        _ad(cls)
    assert e.value.code == 3
    fails = [ln for ln in capsys.readouterr().out.splitlines() if "FAIL:" in ln]
    assert len(fails) == 1, fails
    assert fails[0].startswith(f"{up}_CONNECT_WINDOW FAIL: ")
    for knob, val in ((f"SKYW_{up}_ATTEMPT_S", a), (f"SKYW_{up}_ATTEMPTS", n)):
        if val:
            assert f"{knob}={val!r}" in fails[0]


@pytest.mark.parametrize("mod,cls,up,win,budget,pause", CASES)
def test_short_kill_budget_fails_closed(mod, cls, up, win, budget, pause, monkeypatch, capsys):
    monkeypatch.setenv(f"SKYW_{up}_ATTEMPT_S", "300")
    monkeypatch.setenv("SKYW_KILL_AT", f"{time.time() + 1300 + 80:.3f}")
    with pytest.raises(SystemExit) as e:
        _ad(cls, "1300")
    assert e.value.code == 3
    assert f"{up}_KILL_BUDGET_SHORT" in capsys.readouterr().out


class _Sock:
    def setblocking(self, b):
        pass


@pytest.mark.parametrize("mod,cls,up,win,budget,pause", CASES)
def test_link_connect_uses_the_window(mod, cls, up, win, budget, pause, monkeypatch):
    """The loop pumps each attempt for attempt_s and makes `attempts` tries."""
    monkeypatch.setenv(f"SKYW_{up}_ATTEMPT_S", "7")
    monkeypatch.setenv(f"SKYW_{up}_ATTEMPTS", "2")
    ad = _ad(cls)
    sent, windows = [], []
    t = [1000.0]
    monkeypatch.setattr(mod.time, "time", lambda: t[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod.socket, "create_connection", lambda *a, **k: _Sock())
    ad.a = ad.b = _Sock()
    ad._snd = lambda s, c: sent.append(c)

    def pump(deadline, stop=None):
        if stop is not None:
            windows.append(deadline - t[0])
        return False
    ad._pump = pump
    assert ad.link_connect(t[0] + ad.connect_timeout_s) is False
    assert windows == [7.0, 7.0]
    assert sum(1 for c in sent if c.startswith("CONNECT ")) == 2
