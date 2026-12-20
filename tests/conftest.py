"""Shared helpers for the channel-sim test suite.

channel_sim.py reads its entire configuration from the environment at import time,
so every test variant (re)loads the module through load_sim() with a controlled env.
No ALSA devices are needed: tests drive Link.process() directly, the same technique
as the pre-existing test_channel_sim_fade.py standalone check.

Run:  cd skywave && python3 -m pytest tests/ -q
"""
import importlib
import os
import shutil
import sys
import tempfile
import threading

import numpy as np
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Make the `skywave` package importable when running from a source checkout
# without an editable install. `pyproject.toml` sets pytest's pythonpath too;
# this insert is the belt-and-suspenders that also covers a bare `pytest`.
SRC = os.path.join(REPO_ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

def _short_tmp_root():
    """Shortest writable tmp root for AF_UNIX sockets. pytest's tmp_path on macOS
    (/private/var/folders/...) is long enough to overflow sun_path (104 B), so
    socket-bearing tests bind here instead -- the same /tmp channel_sim defaults to."""
    for root in ("/tmp", tempfile.gettempdir()):
        if os.path.isdir(root) and os.access(root, os.W_OK):
            return root
    return tempfile.gettempdir()


@pytest.fixture
def sock_dir():
    """A short, unique, auto-cleaned directory for SIM_SOCK_DIR / AF_UNIX sockets.
    Use in place of pytest's tmp_path for anything that bind()s a unix socket:
    tmp_path overflows the macOS 104-byte sun_path limit ("AF_UNIX path too long")."""
    d = tempfile.mkdtemp(prefix="skw-", dir=_short_tmp_root())
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def _host_and_env_isolation(monkeypatch):
    """Two things no test may do to the machine or to the next test.

    1. Kill other people's processes, by the one route the suite was found to
       take. (This empties the RUNNER's pattern list only. The adapters' own
       preclean/teardown pattern kills are not blocked here: no test in this
       suite reaches them on a box without the modems, and the hardware tests
       that do may need them to clean up.) sweep_runner.between_cell_cleanup() runs
       `pkill -9 -f` for each of KILL_PATS ("the sim's script name", arecord and
       aplay on plughw). A test that drives sweep_runner.main() for real therefore
       SIGKILLed every matching process on the host: a live campaign's channel
       sim, an on-air session's audio pipes, or the shell that started pytest if
       its command line happened to contain the pattern (found 2026-12-14, when
       that kept ending test runs with no failure in the output). Tests spawn
       their own sims as `-m skywave.channel_sim` and reap them themselves, so
       nothing here needs the pattern kill.
    2. Leak its environment. load_sim() and friends rewrite os.environ, and
       sweep_runner.run_cell reads it, so a test's knobs (SIM_TX_CHAIN=rig, a
       TXGAIN) used to reach whichever test ran next. The environment is restored
       after every test."""
    from skywave import sweep_runner
    monkeypatch.setattr(sweep_runner, "KILL_PATS", [])
    snap = dict(os.environ)
    yield
    for k in list(os.environ):
        if k not in snap:
            del os.environ[k]
    os.environ.update(snap)


# every env key channel_sim reads (keep in sync with its header block)
_SIM_ENV = ("SIGMA", "TXGAIN", "SKYW_TXGAIN_CHAIN", "SEED", "NP_STATS", "SIM_TXDUMP",
            "SIM_KEYLOG")
# physics/stage tests default to the RX pad OFF so each stage's output
# is verified in isolation (the pad is a uniform final scaling with its own
# dedicated tests in test_rx_pad.py). A test wanting the pad in-loop sets
# SIM_RX_PAD_DB explicitly.
# The four realistic defaults (BPF data, 3 ms link delay, TR 15/25)
# are ON in channel_sim; stage tests pin them NEUTRAL here for the same
# isolation reason as the RX pad. test_default_profile.py guards the shipped
# defaults; a test wanting a knob in-loop sets it explicitly.
_BASE = {"SIGMA": "0", "TXGAIN": "1.0", "SIM_NCH": "2", "SIM_BLOCK": "1024",
         "SEED": "1234", "SIM_RX_PAD_DB": "0", "SIM_RIG_BPF": "off",
         "SIM_LINK_DELAY_MS": "0", "SIM_TR_KEY_MS": "0", "SIM_TR_UNKEY_MS": "0"}


def load_sim(**env):
    """(Re)load channel_sim with base env + overrides; returns the module."""
    e = dict(_BASE)
    e.update({k: str(v) for k, v in env.items()})
    for k in list(os.environ):
        if k.startswith("SIM_") or k in _SIM_ENV:
            del os.environ[k]
    os.environ.update(e)
    from skywave import channel_sim
    return importlib.reload(channel_sim)


class FakeProc:
    stdout = None


def make_link(cs, src="a", sink="b", keys=None, ptt=None, fade=None,
              link_delay_samp=None, rig_tx=None, rig_rx=None, seed=1,
              stats_path="", fx=None, squelch=None):
    keys = keys if keys is not None else cs.Keys()
    dls = cs.LINK_DELAY_SAMP if link_delay_samp is None else link_delay_samp
    return cs.Link(f"{src}->{sink}", FakeProc(), 0, seed, stats_path,
                   threading.Event(), src, sink, keys, ptt, fade, dls,
                   rig_tx, rig_rx, fx, squelch)


def make_fx(**kw):
    """Effects bundle for direct Link construction (mirrors channel_sim.main)."""
    import types
    ns = types.SimpleNamespace(alc=None, foff=None, skew=None, agc=None,
                               imp=None, qrm=None)
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


def feed(link, x_int16):
    """Run one block through the link; returns the int16 output copy."""
    link.xin[:] = x_int16
    link.process()
    return link.xout.copy()


def interleave(cs, mono):
    """Broadcast a mono float/int block to the cable's NCH interleaved int16."""
    out = np.empty(len(mono) * cs.NCH, dtype="<i2")
    m = np.asarray(mono)
    for c in range(cs.NCH):
        out[c::cs.NCH] = m.astype("<i2")
    return out


def mono_blocks(cs, mono, pad=True):
    """Split a long mono signal into per-block interleaved int16 arrays."""
    n = cs.BLOCK
    if pad and len(mono) % n:
        mono = np.concatenate([mono, np.zeros(n - len(mono) % n)])
    for k in range(0, len(mono), n):
        yield interleave(cs, mono[k:k + n])


def tone_block(cs, amp=5000.0, freq=1500.0, block_index=0):
    """One interleaved block of a phase-continuous sine (continuity across blocks)."""
    n = np.arange(cs.BLOCK) + block_index * cs.BLOCK
    return interleave(cs, amp * np.sin(2 * np.pi * freq * n / cs.FS))
