"""Tests for the cell-spec surface of sweep_runner: the per-cell `env` passthrough
(SIM_*-whitelisted, fail-fast at spec load), the `label` log-name disambiguator, the
custom-fade provenance in the `watterson` column, and the connect_s column landing in
the corpus row.

The env whitelist is a provenance guard: a spec must be able to carry channel
impairments (SIM_SIGMA_AB, SIM_TR_JITTER_MS, SIM_QRM_*, ...) but must NOT be able to
silently override runner-owned vars (SEED, TXGAIN, NP_STATS) — those decide fairness
and are set per-rep by the runner. The label exists because two cells differing only by
`env` would otherwise write the same log/npstats basename and clobber each other.

The fade tests guard the same corpus-honesty property from the other side: a
fade_delay_ms+fade_doppler_hz pair and SIM_FADE_SCHEDULE each silently override
SIM_WATTERSON inside channel_sim, so the row must name the fade that RAN whichever
route it arrived by — and because that name is folded into the log basename, it must
also survive as a filename.

Run:  cd skywave && python3 -m pytest tests/test_sweep_spec.py -q
"""
import csv
import os
import json
import re
import sys
import time

import pytest

from skywave import sweep_runner
from skywave.results_schema import COLUMNS
from test_modem_provenance import _pin, repo  # noqa: F401  (a real pin violation)


def _write_spec(tmp_path, cells):
    spec = tmp_path / "cells.json"
    spec.write_text(json.dumps(cells))
    return str(spec)


def _rig_calibrated(monkeypatch, tmp_path, modem="loopback", gain="1.5\n"):
    """What a run on the DEFAULT chain (rig) needs: results/<modem>_txgain.rig.txt
    under the runner's BENCH_ROOT (a missing rig gain file is fatal)."""
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir(exist_ok=True)
    (tmp_path / "results" / f"{modem}_txgain.rig.txt").write_text(gain)


def _run_main(monkeypatch, spec, out):
    # These tests exercise the spec/label/fade surface, not equal-drive
    # calibration; the loopback modem carries no txgain file. Opt out of the
    # campaign calibration guard explicitly (that guard is covered by its own
    # tests below).
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, out, "t"])
    return sweep_runner.main()


def test_bad_env_key_fails_before_any_run(tmp_path, monkeypatch):
    # A non-SIM_ env key (here trying to override the runner-owned SEED) must kill the
    # run at spec load — BEFORE the CSV is created, i.e. before any cell has run.
    spec = _write_spec(tmp_path, [{"sigma": 0, "env": {"SEED": "1"}, "reps": 1}])
    out = tmp_path / "out.csv"
    with pytest.raises(SystemExit, match="SIM_"):
        _run_main(monkeypatch, spec, str(out))
    assert not out.exists()


def test_missing_sigma_fails_fast(tmp_path, monkeypatch):
    spec = _write_spec(tmp_path, [{"payload": 512}])
    out = tmp_path / "out.csv"
    with pytest.raises(SystemExit, match="sigma"):
        _run_main(monkeypatch, spec, str(out))
    assert not out.exists()


def test_basename_collision_fails_before_any_run(tmp_path, monkeypatch):
    # The FRINGE campaign's own bug (2026-07-26): two cells agreeing on every
    # basename-relevant field (sigma/watterson/payload/rep) but differing only by an
    # env-only knob (there, atten_db) with no "label" set write the SAME log/npstats
    # path and silently clobber each other -- only the last-run cell's artifacts
    # survive. This must be a load-time SystemExit, before any cell runs, not a
    # silently-corrupted corpus discovered after a multi-hour campaign.
    spec = _write_spec(tmp_path, [
        {"sigma": 12000, "watterson": "poor", "payload": 256, "reps": 1,
         "env": {"SIM_ATTEN_DB": "8"}},
        {"sigma": 12000, "watterson": "poor", "payload": 256, "reps": 1,
         "env": {"SIM_ATTEN_DB": "12"}},
    ])
    out = tmp_path / "out.csv"
    with pytest.raises(SystemExit, match="basename collision"):
        _run_main(monkeypatch, spec, str(out))
    assert not out.exists()


def test_label_disambiguates_the_collision(tmp_path, monkeypatch):
    # The actual fix: a distinguishing "label" on at least one cell (both, by
    # convention) clears the same collision the test above raises on.
    spec = _write_spec(tmp_path, [
        {"sigma": 12000, "watterson": "poor", "payload": 256, "reps": 1,
         "env": {"SIM_ATTEN_DB": "8"}, "label": "a8"},
        {"sigma": 12000, "watterson": "poor", "payload": 256, "reps": 1,
         "env": {"SIM_ATTEN_DB": "12"}, "label": "a12"},
    ])
    out = tmp_path / "out.csv"
    _run_main(monkeypatch, spec, str(out))
    assert out.exists()


def test_reps_of_the_same_cell_do_not_collide(tmp_path, monkeypatch):
    # A sanity check on the checker itself: reps of ONE cell must not false-positive
    # (each rep's `rep` index is part of the basename).
    spec = _write_spec(tmp_path, [{"sigma": 0, "payload": 512, "reps": 3}])
    out = tmp_path / "out.csv"
    _run_main(monkeypatch, spec, str(out))
    assert out.exists()


def _run_one_cell(tmp_path, monkeypatch, cell):
    """Drive run_cell against the in-process loopback adapter, logs into tmp_path."""
    _rig_calibrated(monkeypatch, tmp_path)
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    out = tmp_path / "row.csv"
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        row = sweep_runner.run_cell("loopback", cell, 0, w, f, "spec")
    return row


def test_cell_env_and_label_reach_the_row(tmp_path, monkeypatch):
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "label": "jit20",
            "env": {"SIM_TR_JITTER_MS": "20"}}
    row = _run_one_cell(tmp_path, monkeypatch, cell)
    assert row["status"] == "ok"
    # label folded into the log basename (the clobber guard) AND recorded as its own
    # column -- (sigma, watterson, payload, label) is the full cell identity
    assert "jit20" in row["log"]
    assert row["label"] == "jit20"
    # the base class timed link_connect; run_cell parsed it into the schema column
    assert isinstance(row["connect_s"], float) and row["connect_s"] >= 0.0


def test_label_absent_keeps_legacy_basename(tmp_path, monkeypatch):
    row = _run_one_cell(tmp_path, monkeypatch,
                        {"sigma": 0, "payload": 512, "timeout": 30})
    assert row["status"] == "ok"
    assert row["log"].startswith("spec_loopback_s0_")     # unchanged pre-label shape


def test_label_is_sanitized(tmp_path, monkeypatch):
    # a label is a filename fragment: path or shell metacharacters must not survive
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "label": "a/b ../x$«y»"}
    row = _run_one_cell(tmp_path, monkeypatch, cell)
    assert "/" not in row["log"] and " " not in row["log"] and "$" not in row["log"]
    assert "ab..xy" in row["log"]


# ---- signal-time budget parity (SIM_MAX_VIRTUAL_S) ------------------------------
# Without it, a virtual-clock leg's WALL timeout buys timeout x speedup of SIGNAL
# time, and every marginal cell flips optimistic (partial->ok) vs the real-time
# corpus -- the virtval-2026-07-23 deep-AWGN artifact. run_cell must bound every
# cell at its own timeout in VIRTUAL seconds (inert on real-time paths: only the
# lockstep sock loop reads SIM_MAX_VIRTUAL_S).

class _FakePopen:
    """Stand-in for sp.Popen(..., stdout=sp.PIPE): run_cell now streams+timestamps each
    line off `.stdout` (see the SIM_ATTEN_DB/connected work, 2026-07-26) instead of a
    blocking sp.run with a direct file redirect -- pkill still goes through sp.run
    unmodified, so that mock stays separate (below)."""
    def __init__(self, argv, cwd=None, env=None, stdout=None, stderr=None, **kw):
        self.seen = env or {}
        self.stdout = iter(["RESULT: 512/512 B in 1.0s intact=True goodput=512.0 B/s "
                             "| peak_bitrate=0bps | SN_med=-99.0 | connect=0.1s | "
                             "wall=1.0s\n"])
        self.returncode = None

    def wait(self):
        self.returncode = 0
        return self.returncode


def _run_cell_captured_env(tmp_path, monkeypatch, cell):
    """Drive run_cell with a stubbed subprocess; return the env it launched with."""
    _rig_calibrated(monkeypatch, tmp_path)
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    seen = {}

    def fake_pkill_run(argv, cwd=None, env=None, stdout=None, stderr=None, **kw):
        class P:
            returncode = 1
        return P()

    def fake_popen(argv, **kw):
        p = _FakePopen(argv, **kw)
        seen.clear()
        seen.update(p.seen)
        return p

    monkeypatch.setattr(sweep_runner.sp, "run", fake_pkill_run)
    monkeypatch.setattr(sweep_runner.sp, "Popen", fake_popen)
    out = tmp_path / "row.csv"
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        row = sweep_runner.run_cell("loopback", cell, 0, w, f, "spec")
    return seen, row


def test_virtual_budget_defaults_to_cell_timeout(tmp_path, monkeypatch):
    monkeypatch.delenv("SIM_MAX_VIRTUAL_S", raising=False)
    env, _ = _run_cell_captured_env(tmp_path, monkeypatch,
                                    {"sigma": 0, "payload": 512, "timeout": 30})
    assert env["SIM_MAX_VIRTUAL_S"] == "30"


def test_virtual_budget_operator_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_MAX_VIRTUAL_S", "900")
    env, _ = _run_cell_captured_env(tmp_path, monkeypatch,
                                    {"sigma": 0, "payload": 512, "timeout": 30})
    assert env["SIM_MAX_VIRTUAL_S"] == "900"


def test_virtual_budget_cell_env_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("SIM_MAX_VIRTUAL_S", raising=False)
    env, _ = _run_cell_captured_env(tmp_path, monkeypatch,
                                    {"sigma": 0, "payload": 512, "timeout": 30,
                                     "env": {"SIM_MAX_VIRTUAL_S": "7"}})
    assert env["SIM_MAX_VIRTUAL_S"] == "7"


# ---- custom-fade provenance (the `watterson` column) ----------------------------
# A fade_delay_ms+fade_doppler_hz pair overrides SIM_WATTERSON inside channel_sim (its
# `elif FADE_DOPPLER and FADE_DELAY` beats the named-preset branch), so the row must
# name what ACTUALLY ran -- and that name is folded into the log basename, so it must
# stay filename-safe. Both halves have drawn blood: an unnamed custom fade made faded
# rows indistinguishable from unfaded ones in the corpus, and a "/" in the descriptor
# made every such cell die at open() with ENOENT mid-campaign.

@pytest.fixture(autouse=True)
def _no_ambient_fade(monkeypatch):
    """fade_resolved reads the RESOLVED env, so any exported fade knob would leak into
    these rows -- scrub every rung of the ladder, not just the pair."""
    for k in ("SIM_FADE_SCHEDULE", "SIM_FADE_DELAY_MS", "SIM_FADE_DOPPLER_HZ",
              "SIM_WATTERSON"):
        monkeypatch.delenv(k, raising=False)


def test_custom_fade_is_named_in_the_row(tmp_path, monkeypatch):
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "watterson": "off",
            "fade_delay_ms": 2.0, "fade_doppler_hz": 1.0}
    env, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert env["SIM_FADE_DELAY_MS"] == "2.0" and env["SIM_FADE_DOPPLER_HZ"] == "1.0"
    # the applied fade, NOT the cell's literal watterson="off"
    assert row["watterson"] == "custom_2.0ms_1.0Hz"
    assert "custom_2.0ms_1.0Hz" in row["log"]


def test_custom_fade_descriptor_is_filename_safe(tmp_path, monkeypatch):
    # main() rejects this spec at load; run_cell is the belt-and-braces for a direct
    # caller -- whatever reaches the descriptor must not carry a path separator into
    # the basename (the ENOENT that killed every k3/k4 cell of a live campaign).
    cell = {"sigma": 0, "payload": 512, "timeout": 30,
            "fade_delay_ms": "2/0", "fade_doppler_hz": 1.0}
    _, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert "/" not in row["watterson"] and "/" not in row["log"]


def test_empty_fade_fields_keep_the_preset_name(tmp_path, monkeypatch):
    # "" is channel_config's unset sentinel for these fields: the keys are PRESENT but
    # channel_sim's `and` gate is false, so the named preset runs. A key-presence test
    # would write "custom_ms_Hz" here and mislabel a genuinely poor-faded row.
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "watterson": "poor",
            "fade_delay_ms": "", "fade_doppler_hz": ""}
    env, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert env["SIM_WATTERSON"] == "poor"
    assert row["watterson"] == "poor"


def test_half_a_custom_fade_keeps_the_preset_name(tmp_path, monkeypatch):
    # Only one of the pair set: channel_sim falls through to the preset branch.
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "watterson": "poor",
            "fade_delay_ms": 2.0}
    _, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert row["watterson"] == "poor"


# The descriptor is resolved from the FINAL child env, not the cell dict, because all
# three fade routes can arrive via the cell `env` passthrough -- and SIM_FADE_SCHEDULE
# has no first-class cell field, so `env` is its ONLY route. Resolving from the cell
# recorded a request rather than what ran, which is how every scheduled-fade sweep
# landed in the corpus labelled "off".

def test_fade_schedule_via_cell_env_is_named(tmp_path, monkeypatch):
    cell = {"sigma": 0, "payload": 512, "timeout": 30,
            "env": {"SIM_FADE_SCHEDULE": "good:120,poor:180,good:0"}}
    env, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert env["SIM_FADE_SCHEDULE"] == "good:120,poor:180,good:0"
    assert row["watterson"] == "sched_good120_poor180_good0"
    assert "sched_good120_poor180_good0" in row["log"]
    # a schedule sweeps through several pairs -- no single one describes the cell
    assert row["fade_delay_ms"] == "" and row["fade_doppler_hz"] == ""


def test_preset_via_cell_env_is_named(tmp_path, monkeypatch):
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "env": {"SIM_WATTERSON": "poor"}}
    _, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert row["watterson"] == "poor"          # not the cell's defaulted "off"


def test_custom_pair_via_cell_env_is_named(tmp_path, monkeypatch):
    cell = {"sigma": 0, "payload": 512, "timeout": 30,
            "env": {"SIM_FADE_DELAY_MS": "2.0", "SIM_FADE_DOPPLER_HZ": "1.0"}}
    _, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert row["watterson"] == "custom_2.0ms_1.0Hz"
    assert (row["fade_delay_ms"], row["fade_doppler_hz"]) == (2.0, 1.0)


def test_schedule_beats_pair_beats_preset(tmp_path, monkeypatch):
    # channel_sim's ladder, top rung: a schedule wins over BOTH the explicit pair and
    # the named preset, so neither may name the row.
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "watterson": "poor",
            "fade_delay_ms": 2.0, "fade_doppler_hz": 1.0,
            "env": {"SIM_FADE_SCHEDULE": "good:0"}}
    _, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert row["watterson"] == "sched_good0"


def test_preset_fills_the_numeric_fade_columns(tmp_path, monkeypatch):
    # the pair means the same thing however the fade was requested, so a scorer can
    # read delay/doppler off any static-fade row without knowing PRESETS
    cell = {"sigma": 0, "payload": 512, "timeout": 30, "watterson": "poor"}
    _, row = _run_cell_captured_env(tmp_path, monkeypatch, cell)
    assert (row["fade_delay_ms"], row["fade_doppler_hz"]) == (2.0, 1.0)   # CCIR poor


def test_unfaded_cell_has_blank_fade_columns(tmp_path, monkeypatch):
    _, row = _run_cell_captured_env(tmp_path, monkeypatch,
                                    {"sigma": 0, "payload": 512, "timeout": 30})
    assert row["watterson"] == "off"
    assert row["fade_delay_ms"] == "" and row["fade_doppler_hz"] == ""


@pytest.mark.parametrize("cell", [
    {"sigma": 0, "fade_delay_ms": "2/0", "fade_doppler_hz": 1.0},
    {"sigma": 0, "fade_delay_ms": 2.0, "fade_doppler_hz": "fast"},
])
def test_non_numeric_fade_fails_fast(tmp_path, monkeypatch, cell):
    # channel_sim float()s these; a bad one must die at load, not at cell 40 of an
    # overnight campaign (the same doctrine as the SIM_ env whitelist above). The "2/0"
    # case is also a path separator headed for the log basename.
    spec = _write_spec(tmp_path, [cell])
    out = tmp_path / "out.csv"
    with pytest.raises(SystemExit, match="must be a number"):
        _run_main(monkeypatch, spec, str(out))
    assert not out.exists()


# ---- per-cell channel_sim log (SIM_LOG) -----------------------------------------
# bench_pipes defaults SIM_LOG to ONE /tmp/channel_sim.log and opens it "wb", so every
# cell truncates the previous cell's. The sim's stderr is the only record of what the
# CHANNEL did -- the resolved-fade banner, SIM_KEYLOG, and the fade-schedule transition
# timestamps that score mode-switch latency -- so a campaign kept only its last cell's.

def test_sim_log_is_per_cell(tmp_path, monkeypatch):
    monkeypatch.delenv("SIM_LOG", raising=False)
    env, row = _run_cell_captured_env(tmp_path, monkeypatch,
                                      {"sigma": 0, "payload": 512, "timeout": 30})
    # beside the cell's own log, sharing its basename so the pair is obvious on disk
    assert env["SIM_LOG"] == str(tmp_path / row["log"].replace(".log", ".sim.log"))
    assert env["SIM_LOG"] != "/tmp/channel_sim.log"


def test_sim_log_differs_per_rep_and_per_cell(tmp_path, monkeypatch):
    # the whole point: two cells (or reps) must not share one truncated file
    monkeypatch.delenv("SIM_LOG", raising=False)
    seen = set()
    _rig_calibrated(monkeypatch, tmp_path)
    for rep in range(2):
        monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
        out = tmp_path / f"r{rep}.csv"
        with open(out, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            captured = {}

            def fake_pkill_run(argv, cwd=None, env=None, stdout=None, stderr=None, **kw):
                return type("P", (), {"returncode": 1})()

            def fake_popen(argv, **kw):
                p = _FakePopen(argv, **kw)
                captured.update(p.seen)
                p.stdout = iter(["RESULT: 512/512 B in 1.0s intact=True goodput=512.0 "
                                 "B/s\n"])
                return p

            monkeypatch.setattr(sweep_runner.sp, "run", fake_pkill_run)
            monkeypatch.setattr(sweep_runner.sp, "Popen", fake_popen)
            sweep_runner.run_cell("loopback", {"sigma": 0, "payload": 512, "timeout": 30},
                                  rep, w, f, "spec")
        seen.add(captured["SIM_LOG"])
    assert len(seen) == 2, f"reps shared a sim log: {seen}"
    # and a differing cell axis separates them too
    env_a, _ = _run_cell_captured_env(tmp_path, monkeypatch,
                                      {"sigma": 0, "payload": 512, "timeout": 30,
                                       "label": "a"})
    env_b, _ = _run_cell_captured_env(tmp_path, monkeypatch,
                                      {"sigma": 0, "payload": 512, "timeout": 30,
                                       "label": "b"})
    assert env_a["SIM_LOG"] != env_b["SIM_LOG"]


def test_sim_log_operator_export_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_LOG", "/tmp/pinned.log")
    env, _ = _run_cell_captured_env(tmp_path, monkeypatch,
                                    {"sigma": 0, "payload": 512, "timeout": 30})
    assert env["SIM_LOG"] == "/tmp/pinned.log"


def test_sim_log_cell_env_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("SIM_LOG", raising=False)
    env, _ = _run_cell_captured_env(tmp_path, monkeypatch,
                                    {"sigma": 0, "payload": 512, "timeout": 30,
                                     "env": {"SIM_LOG": "/tmp/from_cell.log"}})
    assert env["SIM_LOG"] == "/tmp/from_cell.log"


def test_wall_s_reaches_the_row(tmp_path, monkeypatch):
    """The RESULT wall= token lands in the corpus row; absent token -> blank column."""
    _, row = _run_cell_captured_env(tmp_path, monkeypatch,
                                    {"sigma": 0, "payload": 512, "timeout": 30})
    assert row["wall_s"] == 1.0
    # end-to-end through the real loopback adapter: the base class measures wall_s
    row2 = _run_one_cell(tmp_path, monkeypatch,
                         {"sigma": 0, "payload": 512, "timeout": 30})
    assert isinstance(row2["wall_s"], float) and row2["wall_s"] >= 0.0


# ---- accumulate_extra: forensic strings must survive later empty batches ----

def test_accumulate_extra_sums_numerics_and_joins_strings():
    from skywave.vector_sweep import accumulate_extra
    extra = {}
    # numerics sum across batches (crc_evals)
    accumulate_extra(extra, "crc_evals", "40")
    accumulate_extra(extra, "crc_evals", "2")
    assert extra["crc_evals"] == 42
    # a forensic string is kept even when a LATER batch reports none —
    # the overwrite bug erased fd_detail exactly when the gate needed it
    accumulate_extra(extra, "fd_detail", "len=403:first4=00000006")
    accumulate_extra(extra, "fd_detail", "")
    assert extra["fd_detail"] == "len=403:first4=00000006"
    # two real records join
    accumulate_extra(extra, "fd_detail", "len=10:first4=AA")
    assert extra["fd_detail"] == "len=403:first4=00000006;len=10:first4=AA"
    # empty-only series still materializes the key as ''
    e2 = {}
    accumulate_extra(e2, "fd_detail", "")
    assert e2["fd_detail"] == ""


def test_extra_json_round_trips_through_json():
    """The sweep once serialized extras with a ';' item separator — INVALID
    JSON that only manifests with >=2 keys (a single-key dict has no
    separator), so every multi-key extra was silently unparseable and
    vector_report's extras() returned {}. Pin the round trip."""
    import json
    payload = {"always_cold": 1, "crc_evals": 42, "fd_detail": "len=1:first4=AA",
               "s_offset_db": "-0.120"}
    encoded = json.dumps(payload, separators=(",", ":"))
    assert json.loads(encoded) == payload
    # and the exact call pattern the sweep uses on its row dict
    from skywave import vector_sweep as vs
    import inspect
    src = inspect.getsource(vs)
    assert 'separators=(";"' not in src, "the invalid-JSON separator is back"


# --- require_txgain_or_die: a campaign must be CALIBRATED (bench4 repl miss, 2026-08-22) ---

def _clear_gain_env(monkeypatch):
    for k in ("TXGAIN", "EQUAL_GAIN", "SKYW_ALLOW_UNCALIBRATED"):
        monkeypatch.delenv(k, raising=False)


def test_require_txgain_dies_when_uncalibrated_by_omission(tmp_path, monkeypatch):
    """The exact bench4 failure: BENCH_ROOT has no results/<modem>_txgain.txt and
    TXGAIN is unset -- must HARD-FAIL, not warn-and-run at TXGAIN=1.0."""
    _clear_gain_env(monkeypatch)
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    with pytest.raises(SystemExit) as e:
        sweep_runner.require_txgain_or_die("freedata")
    assert "UNCALIBRATED" in str(e.value)


def test_require_txgain_passes_when_txgain_file_present(tmp_path, monkeypatch):
    _clear_gain_env(monkeypatch)
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "freedata_txgain.rig.txt").write_text("1.6964")
    sweep_runner.require_txgain_or_die("freedata")   # default chain (rig): must not raise
    # the legacy chain, named, reads the historical file instead
    legacy = {"SIM_TX_CHAIN": "legacy"}
    with pytest.raises(SystemExit):
        sweep_runner.require_txgain_or_die("freedata", legacy)
    (tmp_path / "results" / "freedata_txgain.txt").write_text("1.6964")
    sweep_runner.require_txgain_or_die("freedata", legacy)


def test_require_txgain_explicit_escapes_do_not_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    for k, v in (("TXGAIN", "1.5"), ("EQUAL_GAIN", "1"),
                 ("SKYW_ALLOW_UNCALIBRATED", "1")):
        _clear_gain_env(monkeypatch)
        monkeypatch.delenv("SKYW_TXGAIN_CHAIN", raising=False)
        monkeypatch.setenv(k, v)
        if k == "TXGAIN":       # a pinned gain on the default (rig) chain names its chain
            monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
        sweep_runner.require_txgain_or_die("ardop")   # each escape: must not raise


# --------------------------------------------------------------------------
# cell_seed: the shared-rep-seed default and the opt-in per-channel offset
# (S1 addendum 2026-09-10: one shared seed hit every poor cell's rep 1).
# --------------------------------------------------------------------------

def test_cell_seed_default_is_the_shared_rep_seed():
    cell = {"sigma": 0.3, "watterson": "poor", "tag": "x"}
    for rep in range(5):
        assert sweep_runner.cell_seed(cell, rep) == 1234 + 7 * rep
    # Shared across cells by construction: any other cell, same rep, same seed.
    other = {"sigma": 0.01, "watterson": "off", "payload": 256, "label": "arm-b"}
    assert sweep_runner.cell_seed(other, 1) == sweep_runner.cell_seed(cell, 1) == 1241


def test_seed_by_channel_pairs_arms_and_separates_channels():
    a = {"sigma": 0.3, "watterson": "poor", "tag": "arm-a", "label": "on",
         "payload": 256, "timeout": 900, "seed_by_channel": True}
    b = {"sigma": 0.3, "watterson": "poor", "tag": "arm-b", "label": "off",
         "payload": 1024, "timeout": 600, "seed_by_channel": True,
         "reps": 3, "rep_base": 3}
    # Arm pairing survives: same channel, whatever else differs.
    for rep in range(4):
        assert sweep_runner.cell_seed(a, rep) == sweep_runner.cell_seed(b, rep)
    # Consecutive reps of one cell are the rep stride apart, so a top-up rep
    # never collides with a collected one.
    assert sweep_runner.cell_seed(a, 1) - sweep_runner.cell_seed(a, 0) == 7
    # A different channel draws from a different block; so does a different
    # SIM_* env, and the shared default is never one of them.
    c = dict(a, sigma=0.35)
    d = dict(a, env={"SIM_TR_JITTER_MS": "30"})
    seeds = {sweep_runner.cell_seed(x, 0) for x in (a, c, d)}
    assert len(seeds) == 3
    assert all(s_ >= 1234 + 7 * 64 for s_ in seeds)
    # The offset is a stable hash (zlib.crc32 of the canonical channel key),
    # not Python's per-process hash(): pin one value so a corpus is
    # reproducible from its spec on any machine.
    import zlib
    key = sweep_runner.channel_key(a)
    assert key == '{"env":{},"sigma":"0.3","watterson":"poor"}'
    expect = 1234 + 7 * 64 * (1 + zlib.crc32(key.encode()) % 65536)
    assert sweep_runner.cell_seed(a, 0) == expect


def test_seed_column_is_in_the_schema():
    # Appended after every earlier column (results_schema policy: a trailing
    # append needs no version bump); a later append may follow it.
    assert COLUMNS.index("seed") > COLUMNS.index("max_recovered_gap")



# --------------------------------------------------------------------------
# SIM_TX_CHAIN: one equal-PEP calibration per transmit chain (2026-12-14).
# Under `rig` the TX stats measure the PA output's RF envelope, after the TX
# filter; under `legacy` a sample peak before it. The two give different gains
# for the same modem, so they must never share a file.
# --------------------------------------------------------------------------

def test_txgain_file_is_per_tx_chain(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    res = tmp_path / "results"
    # unset names no chain: the default rule is rig (legacy only for an FM port or
    # a compliance run, which keep the historical file)
    assert sweep_runner.txgain_path("vara", {}) == str(res / "vara_txgain.rig.txt")
    assert sweep_runner.txgain_path("vara", {"SIM_FM_PORT": "micspk"}) == \
        str(res / "vara_txgain.txt")
    assert sweep_runner.txgain_path("vara", {"SIM_TX_CHAIN": "legacy"}) == \
        str(res / "vara_txgain.txt")
    assert sweep_runner.txgain_path("vara", {"SIM_TX_CHAIN": " RIG "}) == \
        str(res / "vara_txgain.rig.txt")
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")          # env=None reads the process env
    assert sweep_runner.txgain_path("vara") == str(res / "vara_txgain.rig.txt")


def test_txgain_chain_is_resolved_through_a_profile(tmp_path, monkeypatch):
    """A profile can set the chain ([tx] chain), and channel_sim honours it, so the
    runner must look there too or it would pair a rig run with the legacy gain."""
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    prof = tmp_path / "rigged.toml"
    prof.write_text('[tx]\nchain = "rig"\n')
    env = {"SIM_PROFILE": str(prof)}
    assert sweep_runner.resolved_tx_chain(env) == "rig"
    assert sweep_runner.txgain_path("vara", env).endswith("vara_txgain.rig.txt")
    # explicit env beats the profile, as it does in channel_sim
    assert sweep_runner.resolved_tx_chain(dict(env, SIM_TX_CHAIN="legacy")) == "legacy"


def test_rig_cell_never_takes_the_legacy_gain(tmp_path, monkeypatch):
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "vara_txgain.txt").write_text("1.6964\n")
    rig = {"SIM_TX_CHAIN": "rig"}
    legacy = {"SIM_TX_CHAIN": "legacy"}                # legacy NAMED: unset is rig now
    assert sweep_runner.modem_txgain("vara", legacy) == "1.6964"
    for named_or_default in (rig, {}):                 # a cell `env` selecting rig, or none
        with pytest.raises(SystemExit) as e:
            sweep_runner.modem_txgain("vara", named_or_default)
        assert "vara_txgain.rig.txt" in str(e.value) and "UNCALIBRATED" in str(e.value)
        with pytest.raises(SystemExit):                # and the campaign-start gate
            sweep_runner.require_txgain_or_die("vara", named_or_default)
    (tmp_path / "results" / "vara_txgain.rig.txt").write_text("1.4142\n")
    assert sweep_runner.modem_txgain("vara", rig) == "1.4142"
    assert sweep_runner.modem_txgain("vara", {}) == "1.4142"
    assert sweep_runner.modem_txgain("vara", legacy) == "1.6964"
    sweep_runner.require_txgain_or_die("vara", rig)    # must not raise


def test_rig_cell_uncalibrated_escapes(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    rig = {"SIM_TX_CHAIN": "rig"}
    _clear_gain_env(monkeypatch)
    monkeypatch.setenv("EQUAL_GAIN", "1")
    assert sweep_runner.modem_txgain("vara", rig) == "1.0"
    _clear_gain_env(monkeypatch)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    assert sweep_runner.modem_txgain("vara", rig) == "1.0"


def test_legacy_cell_without_a_file_still_runs_at_unity(tmp_path, monkeypatch):
    """Unchanged: run_cell on an uncalibrated legacy tree takes 1.0 (main()'s
    require_txgain_or_die is what stops a campaign). The legacy chain is NAMED:
    only legacy falls back to unity, an unset chain is rig and refuses."""
    _clear_gain_env(monkeypatch)
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    assert sweep_runner.modem_txgain("vara") == "1.0"
    assert sweep_runner.modem_txgain("vara", {"SIM_TX_CHAIN": "legacy"}) == "1.0"


def test_tx_chain_column_reads_the_sims_own_report():
    assert sweep_runner.tx_chain_col({}) == ""                       # no stats at all
    assert sweep_runner.tx_chain_col({"n": 100, "act_rms": 5.0}) == "legacy"
    assert sweep_runner.tx_chain_col({"n": 100, "tx_chain": "rig"}) == "rig"


# ---- review fold, 2026-12-14 ----------------------------------------------------

def test_present_but_empty_tx_chain_beats_the_profile(tmp_path, monkeypatch):
    """channel_sim applies a profile with setdefault: SIM_TX_CHAIN="" is PRESENT,
    so the profile's chain is not applied and the sim runs the default chain (an
    empty name names none: rig). The runner must agree, or it would hand that run
    the profile's chain's gain. The profile says legacy so the two are told apart."""
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    prof = tmp_path / "legacy.toml"
    prof.write_text('[tx]\nchain = "legacy"\n')
    assert sweep_runner.resolved_tx_chain(
        {"SIM_PROFILE": str(prof), "SIM_TX_CHAIN": ""}) == "rig"
    assert sweep_runner.resolved_tx_chain({"SIM_PROFILE": str(prof)}) == "legacy"


def test_relative_profile_is_resolved_where_the_sim_runs(tmp_path, monkeypatch):
    """The sim runs with cwd=BENCH_ROOT. A relative SIM_PROFILE that exists only
    there must resolve (it says legacy, so the default rule cannot fake it); one
    that exists nowhere resolves by the default rule (rig) and must not stop a
    campaign at start-up (the sim reports it)."""
    root, elsewhere = tmp_path / "bench", tmp_path / "elsewhere"
    root.mkdir(); elsewhere.mkdir()
    (root / "p.toml").write_text('[tx]\nchain = "legacy"\n')
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(root))
    monkeypatch.chdir(elsewhere)
    assert sweep_runner.resolved_tx_chain({"SIM_PROFILE": "p.toml"}) == "legacy"
    assert sweep_runner.resolved_tx_chain({"SIM_PROFILE": "missing.toml"}) == "rig"
    _clear_gain_env(monkeypatch)
    (root / "results").mkdir()
    (root / "results" / "vara_txgain.rig.txt").write_text("1.5\n")
    sweep_runner.require_txgain_or_die("vara", {"SIM_PROFILE": "missing.toml"})


def test_pinned_txgain_under_rig_must_name_its_chain(tmp_path, monkeypatch):
    """campaign_pep-style launchers read <modem>_txgain.txt and export TXGAIN. With
    SIM_TX_CHAIN=rig that is the legacy gain on the rig chain."""
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SKYW_TXGAIN_CHAIN", raising=False)
    monkeypatch.setenv("TXGAIN", "1.6964")
    # legacy (NAMED: unset is rig now): unchanged
    sweep_runner.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "legacy"})
    for rig_env in ({"SIM_TX_CHAIN": "rig"}, {}):       # named, or the default
        with pytest.raises(SystemExit) as e:
            sweep_runner.require_txgain_or_die("vara", rig_env)
        assert "SKYW_TXGAIN_CHAIN=rig" in str(e.value)
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "legacy")
    with pytest.raises(SystemExit):
        sweep_runner.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "rig"})
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    sweep_runner.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "rig"})


def test_calibration_peak_is_the_pa_input_under_rig():
    assert sweep_runner.calib_peak({"robust_peak": 17232, "peak": 30000}) == 17232.0
    assert sweep_runner.calib_peak({"peak": 30000}) == 30000.0
    assert sweep_runner.calib_peak({}) == 0.0
    rig = {"tx_chain": "rig", "robust_peak": 32767, "pa_in_robust_peak": 35194}
    assert sweep_runner.calib_peak(rig) == 35194.0


def test_cell_env_carries_the_cells_chain(monkeypatch):
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    cells = [{"sigma": 0}, {"sigma": 0, "env": {"SIM_TX_CHAIN": "legacy"}}]
    assert [sweep_runner.resolved_tx_chain(sweep_runner.cell_env(c)) for c in cells] == \
        ["rig", "legacy"]


def test_resumed_corpus_keeps_its_own_header(tmp_path, capsys):
    """Appending to a corpus that predates a column must not write ragged rows."""
    out = tmp_path / "c.csv"
    old = [c for c in sweep_runner.COLUMNS if c != "tx_chain"]
    out.write_text(",".join(old) + "\n")
    f, w = sweep_runner.open_corpus(str(out), sweep_runner.COLUMNS)
    w.writerow({c: "x" for c in sweep_runner.COLUMNS})
    f.close()
    lines = out.read_text().splitlines()
    assert lines[0].split(",") == old and len(lines[1].split(",")) == len(old)
    assert "tx_chain" in capsys.readouterr().out
    fresh = tmp_path / "n.csv"
    fresh.write_text("")                                 # pre-touched, empty
    f, w = sweep_runner.open_corpus(str(fresh), sweep_runner.COLUMNS)
    w.writerow({c: "x" for c in sweep_runner.COLUMNS})
    f.close()
    assert fresh.read_text().splitlines()[0].split(",") == sweep_runner.COLUMNS


# ---- calibrate_pep and main() end to end, with the modem run faked ----------------

def _fake_calibration(monkeypatch, tmp_path, stats_by_dir):
    """Point the runner at tmp_path and replace the modem run with one that drops
    the given per-direction stats where the sim would have written them.
    `stats_by_dir` is {".11": stats, ...}, or a function of the run's environment
    returning that, so a ladder can give each condition its own numbers. The
    between-condition cleanup (a pattern kill and a sleep) is stubbed out."""
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path / "logs"))
    monkeypatch.setattr(sweep_runner, "between_cell_cleanup", lambda: None)
    (tmp_path / "logs").mkdir(exist_ok=True)

    def fake_run(argv, cwd=None, env=None, **kw):
        if argv and argv[0] == "timeout":
            per_dir = stats_by_dir(env) if callable(stats_by_dir) else stats_by_dir
            for sfx, d in per_dir.items():
                with open(env["NP_STATS"] + sfx, "w") as f:
                    json.dump(d, f)
        return type("P", (), {"returncode": 0})()
    monkeypatch.setattr(sweep_runner.sp, "run", fake_run)


def test_calibrate_pep_legacy_writes_the_historical_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")      # the legacy file is the subject
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    _fake_calibration(monkeypatch, tmp_path, {
        ".11": {"robust_peak": 17232, "papr_robust_db": 11.4},
        ".22": {"robust_peak": 16000, "papr_robust_db": 11.0}})
    assert sweep_runner.calibrate_pep("loopback") == 0
    got = (tmp_path / "results" / "loopback_txgain.txt").read_text().strip()
    assert float(got) == pytest.approx(10 ** (-1 / 20) * 32767 / 17232, abs=1e-4)
    assert not (tmp_path / "results" / "loopback_txgain.rig.txt").exists()


def test_calibrate_pep_rig_uses_the_pa_input_peak_and_its_own_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "loopback_txgain.txt").write_text("1.6948\n")
    _fake_calibration(monkeypatch, tmp_path, {
        ".11": {"tx_chain": "rig", "robust_peak": 32767, "pa_in_robust_peak": 35194,
                "papr_robust_db": 9.0}})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    got = (tmp_path / "results" / "loopback_txgain.rig.txt").read_text().strip()
    assert float(got) == pytest.approx(10 ** (-1 / 20) * 32767 / 35194, abs=1e-4)
    # the legacy calibration is untouched
    assert (tmp_path / "results" / "loopback_txgain.txt").read_text() == "1.6948\n"


@pytest.mark.parametrize("env_chain,stats", [
    ("rig", {"robust_peak": 17232}),                               # sim ran legacy
    ("legacy", {"tx_chain": "rig", "robust_peak": 32767, "pa_in_robust_peak": 30000}),
], ids=["asked-rig-ran-legacy", "asked-legacy-ran-rig"])
def test_calibrate_pep_refuses_a_chain_mismatch(tmp_path, monkeypatch, capsys,
                                                env_chain, stats):
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    monkeypatch.setenv("SIM_TX_CHAIN", env_chain)
    _fake_calibration(monkeypatch, tmp_path, {".11": stats})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    assert not (tmp_path / "results").exists() or not list((tmp_path / "results").iterdir())
    assert "not writing a gain for the wrong chain" in capsys.readouterr().out


def test_rig_cell_without_rig_calibration_stops_at_load(tmp_path, monkeypatch):
    """Not at cell 40: a spec that uses rig anywhere is checked before any cell runs
    and before the CSV is created."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "loopback_txgain.txt").write_text("1.5\n")
    spec = _write_spec(tmp_path, [
        {"sigma": 0, "payload": 512, "reps": 1, "label": "a"},
        {"sigma": 0, "payload": 512, "reps": 1, "label": "b",
         "env": {"SIM_TX_CHAIN": "rig"}}])
    out = tmp_path / "out.csv"
    monkeypatch.setattr(sys, "argv", ["sweep_runner", "loopback", spec, str(out), "t"])

    def _must_not_run(*a, **k):
        # Fail closed: if the load-time refusal ever regressed, this main() would
        # go on to run real cells, and a real adapter's cleanup kills by pattern.
        raise AssertionError("the sweep went past the load-time refusal")
    monkeypatch.setattr(sweep_runner, "run_cell", _must_not_run)
    monkeypatch.setattr(sweep_runner.sp, "Popen", _must_not_run)
    monkeypatch.setattr(sweep_runner.sp, "run", _must_not_run)
    with pytest.raises(SystemExit) as e:
        sweep_runner.main()
    assert "loopback_txgain.rig.txt" in str(e.value)
    assert not out.exists()


def test_resumed_old_corpus_gets_a_manifest_that_matches_it(tmp_path, monkeypatch):
    from skywave.results_schema import read_manifest
    # a legacy campaign resumed: a rig run refuses a corpus without tx_chain
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner, "run_cell", lambda *a, **k: None)
    monkeypatch.setattr(sweep_runner.time, "sleep", lambda s: None)
    out = tmp_path / "out.csv"
    old = [c for c in COLUMNS if c != "tx_chain"]
    out.write_text(",".join(old) + "\n")
    spec = _write_spec(tmp_path, [{"sigma": 0, "payload": 512, "reps": 1}])
    _run_main(monkeypatch, spec, str(out))
    m = read_manifest(str(out))
    assert m["columns"] == old and "tx_chain" not in m["column_types"]
    fresh = tmp_path / "fresh.csv"
    _run_main(monkeypatch, spec, str(fresh))
    assert read_manifest(str(fresh))["columns"] == COLUMNS


# ---- second review pass, 2026-12-14 -----------------------------------------------

def test_pinned_txgain_declaration_is_checked_both_ways(tmp_path, monkeypatch):
    """A gain declared for rig must not drive a legacy cell (a mixed spec, or a
    leftover SKYW_TXGAIN_CHAIN)."""
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    _clear_gain_env(monkeypatch)
    monkeypatch.setenv("TXGAIN", "1.4142")
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    sweep_runner.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "rig"})
    sweep_runner.require_txgain_or_die("vara", {})   # unset is rig: the declaration fits
    legacy = {"SIM_TX_CHAIN": "legacy"}              # legacy NAMED: the declaration is wrong
    with pytest.raises(SystemExit) as e:
        sweep_runner.require_txgain_or_die("vara", legacy)
    assert "two chains" in str(e.value)
    monkeypatch.delenv("TXGAIN")                    # not pinned: the declaration is inert
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "vara_txgain.txt").write_text("1.5\n")
    sweep_runner.require_txgain_or_die("vara", legacy)


def _scripted_cell(tmp_path, monkeypatch, cell, lines=("RESULT 512/512 B in 4.0s\n",),
                   stats=None):
    """`stats` ({".11": {...}, ".22": {...}}) is what the simulator of THIS run
    writes: the fake process writes it at launch, to the NP_STATS it was given."""
    from test_progress_corpus import _FakePopen

    class _Sim(_FakePopen):
        script = list(lines)

        def __init__(self, argv, **kw):
            super().__init__(argv, **kw)
            for sfx, d in (stats or {}).items():
                with open(kw["env"]["NP_STATS"] + sfx, "w") as f:
                    json.dump(d, f)

    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", _Sim)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        return sweep_runner.run_cell("loopback", cell, 0, w, f, "spec")


def test_run_cell_refuses_an_undeclared_pinned_gain_on_a_rig_cell(tmp_path, monkeypatch):
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SKYW_TXGAIN_CHAIN", raising=False)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.setenv("TXGAIN", "1.6964")
    cell = {"sigma": 0, "payload": 512, "timeout": 60, "env": {"SIM_TX_CHAIN": "rig"}}
    with pytest.raises(SystemExit) as e:
        _scripted_cell(tmp_path, monkeypatch, cell)
    assert "SKYW_TXGAIN_CHAIN=rig" in str(e.value)
    with pytest.raises(SystemExit) as e:             # an unset chain is rig: same refusal
        _scripted_cell(tmp_path, monkeypatch, {"sigma": 0, "payload": 512, "timeout": 60})
    assert "SKYW_TXGAIN_CHAIN=rig" in str(e.value)
    row = _scripted_cell(tmp_path, monkeypatch,      # the legacy cell (NAMED) is unchanged
                         {"sigma": 0, "payload": 512, "timeout": 60,
                          "env": {"SIM_TX_CHAIN": "legacy"}})
    assert row["txgain"] == "1.6964"


def test_run_cell_says_when_the_sim_ran_another_chain(tmp_path, monkeypatch, capsys):
    """The row's tx_chain column comes from the sim; if that is not the chain the
    drive was chosen for (an adapter's extra_env is applied last), say so."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    # the drive is chosen for legacy (NAMED: unset would be rig); the sim reports rig
    cell = {"sigma": 0, "payload": 512, "timeout": 60, "env": {"SIM_TX_CHAIN": "legacy"}}
    row = _scripted_cell(tmp_path, monkeypatch, cell, stats={".11": {
        "n": 1000, "duty": 1.0, "act_rms": 5000.0, "robust_peak": 20000,
        "tx_chain": "rig"}})
    assert row["tx_chain"] == "rig"
    assert "mis-driven" in capsys.readouterr().out
    row = _scripted_cell(tmp_path, monkeypatch, cell, stats={".11": {
        "n": 1000, "duty": 1.0, "act_rms": 5000.0, "robust_peak": 20000}})
    assert row["tx_chain"] == "legacy"
    assert "mis-driven" not in capsys.readouterr().out


def test_run_cell_never_reads_statistics_it_did_not_produce(tmp_path, monkeypatch, capsys):
    """A statistics file left at the cell's path by an earlier run (the same cell
    re-run, or under NP_STATS_DIR another cell at the same sigma and rep) is not
    this cell's. A cell whose simulator wrote nothing has blank signal columns."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    old = {"n": 1000, "duty": 0.5, "act_rms": 5000.0, "robust_peak": 20000,
           "tx_chain": "rig", "pa_vsat": 32767.0, "pa_in_robust_peak": 28641,
           "alc_loop": "ideal(level@29204,rel=750ms)", "alc_level_db": -1.0,
           "alc_drive_db": 1.5, "alc_cut_db_mean": 0.0, "alc_cut_db_max": 0.0}
    for sfx in (".11", ".22"):
        (tmp_path / ("spec_loopback_s0_off_p512_r0.npstats" + sfx)).write_text(
            json.dumps(old))
    row = _scripted_cell(tmp_path, monkeypatch, {"sigma": 0, "payload": 512, "timeout": 60})
    assert row["tx_chain"] == "" and row["peak_dbfs"] == ""
    assert row["alc_cut_db"] == "" and row["alc_min_drive_db"] == ""
    assert "ALC loop" not in capsys.readouterr().out
    # what such a row does carry: no measured level, and the NOMINAL signal-to-noise
    assert row["act_rms"] == 0.0 and row["snr3k"] == sweep_runner.snr3k_nominal(0)


def test_a_retry_does_not_read_the_first_attempts_statistics(tmp_path, monkeypatch):
    """The row reports the LAST attempt. If its simulator wrote no statistics, the
    ones the failed first attempt left must not fill the row."""
    from test_progress_corpus import _FakePopen
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    launches = []

    class _Sim(_FakePopen):
        def __init__(self, argv, **kw):
            launches.append(kw["env"]["NP_STATS"])
            if len(launches) == 1:                       # attempt 0: stats, no connect
                self.script = ["no CONNECT\n"]
                with open(kw["env"]["NP_STATS"] + ".11", "w") as f:
                    json.dump({"n": 1000, "duty": 1.0, "act_rms": 5000.0,
                               "robust_peak": 20000}, f)
            else:                                        # attempt 1: runs, no stats
                self.script = ["RESULT 512/512 B in 4.0s\n"]
            super().__init__(argv, **kw)

    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", _Sim)
    monkeypatch.setattr(sweep_runner.time, "sleep", lambda s: None)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        row = sweep_runner.run_cell("loopback", {"sigma": 0, "payload": 512,
                                                 "timeout": 60}, 0, w, f, "spec")
    assert len(launches) == 2
    assert row["act_rms"] == 0.0 and row["peak_dbfs"] == ""


def test_cells_sharing_an_np_stats_dir_path_do_not_share_statistics(tmp_path, monkeypatch):
    """Under NP_STATS_DIR the path is <modem>_s<sigma>_r<rep>: cells that differ
    only in label share it, and the second must not show the first one's figures."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    d = tmp_path / "np"
    d.mkdir()
    monkeypatch.setenv("NP_STATS_DIR", str(d))
    first = _scripted_cell(tmp_path, monkeypatch,
                           {"sigma": 0, "payload": 512, "timeout": 60, "label": "a"},
                           stats={".11": {"n": 1000, "duty": 1.0, "act_rms": 5000.0,
                                          "robust_peak": 20000}})
    assert first["act_rms"] == 5000.0 and (d / "loopback_s0_r0.11").exists()
    second = _scripted_cell(tmp_path, monkeypatch,
                            {"sigma": 0, "payload": 512, "timeout": 60, "label": "b"})
    assert second["act_rms"] == 0.0 and second["peak_dbfs"] == ""


def test_run_cell_says_when_a_station_never_reached_the_alc_loop(tmp_path, monkeypatch,
                                                                 capsys):
    """The row's alc_cut_db is one station's. The other can sit under the loop's
    level and run at fixed gain: the row carries how far it got, and the run says so."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.setenv("SKYW_ALLOW_UNCALIBRATED", "1")
    monkeypatch.setenv("SKYW_TXGAIN_CHAIN", "rig")
    base = {"n": 1000, "act_rms": 5000.0, "robust_peak": 20000, "tx_chain": "rig",
            "pa_vsat": 32767.0, "alc_loop": "ideal(level@29204,rel=750ms)",
            "alc_level_db": -1.0, "alc_drive_db": 1.5}
    sender = dict(base, duty=0.5, pa_in_robust_peak=29203, alc_cut_db_mean=0.611,
                  alc_cut_db_max=1.479)
    cell = {"sigma": 0, "payload": 512, "timeout": 60, "env": {"SIM_TX_CHAIN": "rig"}}
    row = _scripted_cell(tmp_path, monkeypatch, cell, stats={".11": sender, ".22": dict(
        base, duty=0.08, pa_in_robust_peak=28641, alc_cut_db_mean=0.0,
        alc_cut_db_max=0.0)})
    assert row["alc_cut_db"] == 0.61 and row["alc_min_drive_db"] == -0.17
    out = capsys.readouterr().out
    assert "was never cut by the ALC loop" in out and ".22" in out
    row = _scripted_cell(tmp_path, monkeypatch, cell, stats={".11": sender, ".22": dict(
        base, duty=0.08, pa_in_robust_peak=29204, alc_cut_db_mean=0.4,
        alc_cut_db_max=1.33)})
    assert row["alc_min_drive_db"] == 1.33
    assert "ALC loop" not in capsys.readouterr().out
    # statistics no simulator would write do not cost the row
    row = _scripted_cell(tmp_path, monkeypatch, cell, stats={".11": sender, ".22": dict(
        base, duty=0.08, pa_in_robust_peak=28641, alc_level_db=None,
        alc_cut_db_max="abc")})
    assert row["alc_cut_db"] == 0.61 and row["alc_min_drive_db"] == 1.48


def test_rig_cells_cannot_be_appended_to_a_corpus_without_tx_chain(tmp_path):
    out = tmp_path / "c.csv"
    old = [c for c in COLUMNS if c != "tx_chain"]
    out.write_text(",".join(old) + "\n")
    with pytest.raises(SystemExit) as e:
        sweep_runner.open_corpus(str(out), COLUMNS, required=("tx_chain",))
    assert "tx_chain" in str(e.value)
    assert out.read_text() == ",".join(old) + "\n"       # untouched
    f, _w = sweep_runner.open_corpus(str(out), COLUMNS)  # a legacy resume still works
    f.close()


def test_uncalibrated_warning_is_printed_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner, "run_cell", lambda *a, **k: None)
    monkeypatch.setattr(sweep_runner.time, "sleep", lambda s: None)
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    spec = _write_spec(tmp_path, [{"sigma": 0, "payload": 512, "reps": 1}])
    _run_main(monkeypatch, spec, str(tmp_path / "o.csv"))
    assert capsys.readouterr().out.count("WARNING (SKYW_ALLOW_UNCALIBRATED=1)") == 1


def test_drive_columns_from_stats():
    blank = {"pa_in_dbfs": "", "pa_drive_db": "", "clip_frac": "", "alc_cut_db": ""}
    assert sweep_runner.drive_cols({}) == blank
    assert sweep_runner.drive_cols({"clip_frac": 0.0123456, "robust_peak": 30000}) == \
        dict(blank, clip_frac=0.0123)
    d = sweep_runner.drive_cols({"tx_chain": "rig", "pa_in_robust_peak": 36768,
                                 "robust_peak": 32767, "clip_frac": 0.2})
    # 1 dB over: visible per row. Stats without pa_vsat mean the default ceiling.
    assert d == {"pa_in_dbfs": 1.0, "pa_drive_db": 1.0, "clip_frac": 0.2, "alc_cut_db": ""}


def test_drive_column_is_relative_to_the_pa_ceiling():
    """pa_in_dbfs is against the cable's full scale; pa_drive_db is against the PA
    ceiling the cell ran, which is the reference the rig calibration target uses.
    A cell that halves SIM_PA_VSAT on an unchanged gain is 6 dB harder into its PA,
    and only pa_drive_db says so."""
    d = sweep_runner.drive_cols({"tx_chain": "rig", "pa_in_robust_peak": 14603,
                                 "pa_vsat": 16384.0, "clip_frac": 0.0})
    assert d["pa_in_dbfs"] == -7.02
    assert d["pa_drive_db"] == -1.0
    assert "pa_drive_db" in COLUMNS and COLUMNS.index("pa_drive_db") > COLUMNS.index("tx_chain")


def test_calibration_never_reads_a_previous_runs_stats(tmp_path, monkeypatch):
    """A run that writes no stats must fail, not reuse last time's peak."""
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    _fake_calibration(monkeypatch, tmp_path, {})          # this run writes nothing
    stale = tmp_path / "logs" / "calib_loopback_0.11"
    stale.write_text(json.dumps({"robust_peak": 17232}))
    assert sweep_runner.calibrate_pep("loopback") == 1
    assert not (tmp_path / "results").exists()


# ---- rig calibration: ladder only, a record of what set the gain, target against
# ---- the PA ceiling (owner ruling 2026-12-15, Call 3) ---------------------------

def _rig(peak, p9999=None, p999=None, papr=9.0, **more):
    d = {"tx_chain": "rig", "robust_peak": min(peak, 32767), "pa_in_robust_peak": peak,
         "papr_robust_db": papr}
    if p9999 is not None:
        d.update(pa_in_p9999=p9999, pa_in_p999=p999)
    d.update(more)
    return d


# armstrong d1a1384f on bench4, 2026-12-15 (job txchain-rig-first): the six
# statistics files of the rig ladder, keyed by (SIGMA, SIM_WATTERSON).
BENCH4_RIG_LADDER = {
    ("0", "off"): {".11": _rig(18785, 17800.7, 17495.9, 9.76),
                   ".22": _rig(17939, 17903.4, 17698.5, 5.30)},
    ("7000", "off"): {".11": _rig(22173, 20320.6, 19183.9, 8.84),
                      ".22": _rig(17939, 17800.7, 17698.5, 5.58)},
    ("4000", "poor"): {".11": _rig(21821, 20088.0, 19183.9, 8.70),
                       ".22": _rig(17939, 17903.4, 17698.5, 5.57)},
}


def _by_condition(table):
    return lambda env: table[(env["SIGMA"], env["SIM_WATTERSON"])]


def _rig_results(tmp_path):
    res = tmp_path / "results"
    return res / "loopback_txgain.rig.txt", res / "loopback_txgain.rig.json"


def test_plain_calibration_under_rig_measures_but_writes_no_gain(tmp_path, monkeypatch,
                                                                capsys):
    """Under rig the envelope peak depends on the mode sent, and one clean run
    reaches only the clean-channel modes: on bench4 it set armstrong 1.44 dB hot.
    The plain run still measures and prints; it must not leave a campaign gain."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _fake_calibration(monkeypatch, tmp_path, BENCH4_RIG_LADDER[("0", "off")])
    assert sweep_runner.calibrate_pep("loopback") == 2
    txt, rec = _rig_results(tmp_path)
    assert not txt.exists() and not rec.exists()
    out = capsys.readouterr().out
    assert "--calibrate-pep-stressed" in out and "NOT WRITTEN" in out
    assert "1.5546" in out                        # what the clean run alone would give
    assert "SKYW_TXGAIN_CHAIN=rig" in out         # the deliberate route stays open


def test_plain_calibration_under_rig_leaves_an_existing_gain_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    txt, rec = _rig_results(tmp_path)
    txt.parent.mkdir()
    txt.write_text("1.3171\n")
    _fake_calibration(monkeypatch, tmp_path, BENCH4_RIG_LADDER[("0", "off")])
    assert sweep_runner.calibrate_pep("loopback") == 2
    assert txt.read_text() == "1.3171\n"


def test_rig_ladder_reproduces_the_bench4_calibration(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _fake_calibration(monkeypatch, tmp_path, _by_condition(BENCH4_RIG_LADDER))
    assert sweep_runner.calibrate_pep(
        "loopback", payload=8192, conditions=sweep_runner.STRESS_LADDER) == 0
    txt, rec = _rig_results(tmp_path)
    assert txt.read_text() == "1.3171\n"          # the gain file stays a bare number
    r = json.loads(rec.read_text())
    assert r["modem"] == "loopback" and r["tx_chain"] == "rig"
    assert r["statistic"] == "max" and r["gain"] == 1.3171
    assert r["target_db"] == -1.0 and r["target_ref"] == "pa_vsat"
    assert r["pa_vsat"] == 32767.0 and r["payload"] == 8192
    assert r["set_by"] == {"condition": "sigma=7000 fade=off", "dir": ".11",
                           "peak": 22173.0}
    assert r["gain_if"] == {"max": 1.3171, "p9999": 1.4371, "p999": 1.5223}
    assert len(r["conditions"]) == 6
    assert r["conditions"][0] == {"condition": "sigma=0 fade=off", "dir": ".11",
                                  "peak": 18785.0, "p9999": 17800.7, "p999": 17495.9,
                                  "papr_db": 9.76}
    out = capsys.readouterr().out
    assert "from [sigma=7000 fade=off]" in out
    for gain in ("1.3171", "1.4371", "1.5223"):
        assert gain in out
    assert "+0.76 dB" in out and "+1.26 dB" in out


def test_rig_target_is_measured_against_the_pa_ceiling(tmp_path, monkeypatch, capsys):
    """-1 dB means 1 dB below the ceiling the PA limits at, not below the cable's
    full scale: with SIM_PA_VSAT=16384 the same waveform gets half the gain."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _fake_calibration(monkeypatch, tmp_path, {".11": _rig(22173, 20320.6, 19183.9,
                                                          pa_vsat=16384.0)})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    txt, rec = _rig_results(tmp_path)
    assert float(txt.read_text()) == pytest.approx(10 ** (-1 / 20) * 16384 / 22173, abs=1e-4)
    assert json.loads(rec.read_text())["pa_vsat"] == 16384.0
    assert "VSAT=16384" in capsys.readouterr().out


def test_rig_ladder_with_a_condition_that_measured_nothing_fails(tmp_path, monkeypatch,
                                                                 capsys):
    """Coverage is the point of the ladder: a rung that left no statistics is a
    hole in it, and the gain would be filed as if the modes had been seen."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    table = dict(BENCH4_RIG_LADDER)
    table[("7000", "off")] = {}
    _fake_calibration(monkeypatch, tmp_path, _by_condition(table))
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    txt, rec = _rig_results(tmp_path)
    assert not txt.exists() and not rec.exists()
    assert "sigma=7000 fade=off" in capsys.readouterr().out


def test_rig_ladder_refuses_two_pa_ceilings(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _fake_calibration(monkeypatch, tmp_path, {".11": _rig(22173, pa_vsat=16384.0),
                                              ".22": _rig(17939, pa_vsat=32767.0)})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    assert not _rig_results(tmp_path)[0].exists()


def test_rig_ladder_without_percentiles_still_calibrates(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _fake_calibration(monkeypatch, tmp_path, {".11": _rig(35194)})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    r = json.loads(_rig_results(tmp_path)[1].read_text())
    assert r["gain_if"] == {"max": r["gain"]}


def test_legacy_calibration_is_untouched_by_the_rig_rules(tmp_path, monkeypatch, capsys):
    """Legacy: a plain run still writes, a ladder rung with no statistics is still
    skipped, there is no record file, and the output is what it was."""
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")      # legacy calibration is the subject
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    leg = {".11": {"robust_peak": 17232, "papr_robust_db": 11.4}}
    _fake_calibration(monkeypatch, tmp_path, leg)
    assert sweep_runner.calibrate_pep("loopback") == 0
    res = tmp_path / "results"
    assert sorted(f.name for f in res.iterdir()) == ["loopback_txgain.txt"]
    assert capsys.readouterr().out == (
        "measuring loopback TX peak (sigma=0 fade=off, payload=1500 B) ...\n"
        "  [sigma=0 fade=off] .11: robust_peak=17232 (-5.6 dBFS)  papr=11.4 dB\n"
        "\nloopback: max robust_peak=17232 (-5.6 dBFS), PAPR=11.4 dB  ->  "
        "TXGAIN=1.6947  (target -1 dBFS)\n"
        f"wrote {res / 'loopback_txgain.txt'}\n")
    _fake_calibration(monkeypatch, tmp_path,
                      lambda env: leg if env["SIGMA"] == "0" else {})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    assert sorted(f.name for f in res.iterdir()) == ["loopback_txgain.txt"]


def test_the_runner_points_a_missing_rig_calibration_at_the_ladder(tmp_path, monkeypatch):
    _clear_gain_env(monkeypatch)
    monkeypatch.setattr(sweep_runner, "BENCH_ROOT", str(tmp_path))
    with pytest.raises(SystemExit) as e:
        sweep_runner.require_txgain_or_die("vara", {"SIM_TX_CHAIN": "rig"})
    assert "--calibrate-pep-stressed" in str(e.value)


# ---- a station that never transmitted does not set the gain -------------------------
# On the ALSA path a silent direction still reports a peak: the loopback's cold-start
# transient, up to full scale, with a duty near 1e-6. A VARA that never started (no
# display) gave a plausible-looking gain of 0.8912 that way three times before the
# bakeoff campaign wrapper began vetting calibrations (2026-10-05). A calibration run
# directly through this runner had no such check.

_SILENT = {"robust_peak": 32768, "papr_robust_db": 55.0, "duty": 6.8e-07, "n": 9600000}


def test_calibration_ignores_a_direction_that_never_transmitted(tmp_path, monkeypatch,
                                                              capsys):
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")      # asserts the legacy gain file
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    _fake_calibration(monkeypatch, tmp_path, {
        ".11": {"robust_peak": 17232, "papr_robust_db": 11.4, "duty": 0.31},
        ".22": _SILENT})
    assert sweep_runner.calibrate_pep("loopback") == 0
    got = (tmp_path / "results" / "loopback_txgain.txt").read_text().strip()
    assert float(got) == pytest.approx(10 ** (-1 / 20) * 32767 / 17232, abs=1e-4)
    out = capsys.readouterr().out
    assert ".22: silent" in out and "32768" in out and "not used" in out
    assert "max robust_peak=17232" in out


def test_calibration_fails_when_no_station_transmitted(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    _fake_calibration(monkeypatch, tmp_path, {".11": _SILENT, ".22": _SILENT})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    assert not (tmp_path / "results").exists()
    assert "no TX peak measured" in capsys.readouterr().out


def test_a_small_but_real_duty_still_counts(tmp_path, monkeypatch):
    """The floor is the wrapper's 1e-3. An ACK-only station keys a few percent of
    the run; the least active live direction in thirteen bench calibrations was
    0.054. Both are measured as before."""
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")      # asserts the legacy gain file
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    _fake_calibration(monkeypatch, tmp_path, {
        ".11": {"robust_peak": 17232, "duty": 0.31},
        ".22": {"robust_peak": 21000, "duty": 0.002}})
    assert sweep_runner.calibrate_pep("loopback") == 0
    got = (tmp_path / "results" / "loopback_txgain.txt").read_text().strip()
    assert float(got) == pytest.approx(10 ** (-1 / 20) * 32767 / 21000, abs=1e-4)


def test_a_rig_ladder_rung_where_nothing_transmitted_writes_no_gain(tmp_path, monkeypatch,
                                                                  capsys):
    """Under rig a rung with no statistics already fails the calibration; a rung
    whose statistics are only start-up transients is the same hole."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    live = {"tx_chain": "rig", "robust_peak": 20000, "pa_in_robust_peak": 20000,
            "pa_vsat": 32767.0, "duty": 0.4}
    dead = {"tx_chain": "rig", "robust_peak": 32767, "pa_in_robust_peak": 40000,
            "pa_vsat": 32767.0, "duty": 6.8e-07}
    _fake_calibration(monkeypatch, tmp_path,
                      lambda env: {".11": live, ".22": dead} if env["SIGMA"] == "0"
                      else {".11": dead, ".22": dead})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    assert not (tmp_path / "results" / "loopback_txgain.rig.txt").exists()
    assert "no TX statistics from" in capsys.readouterr().out
    # with every rung live, the silent direction beside it is not the gain's source
    _fake_calibration(monkeypatch, tmp_path, {".11": live, ".22": dead})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    got = (tmp_path / "results" / "loopback_txgain.rig.txt").read_text().strip()
    assert float(got) == pytest.approx(10 ** (-1 / 20) * 32767 / 20000, abs=1e-4)
    rec = json.loads((tmp_path / "results" / "loopback_txgain.rig.json").read_text())
    assert {c["dir"] for c in rec["conditions"]} == {".11"}


# ---- a ladder rung where the modem never connected (tenth review, Opus) --------------
# The simulator writes statistics every 2 s, so a run that only ever sent connect
# frames, or was refused or killed, still leaves a file: "every rung left statistics"
# did not mean "every rung reached the modes it was there for".

def _calibration_with_rcs(monkeypatch, tmp_path, stats, rcs, seen_env=None):
    """_fake_calibration, with the adapter's exit code per ladder condition
    (`rcs`: {SIGMA: rc}; 0 otherwise)."""
    _fake_calibration(monkeypatch, tmp_path, stats)
    inner = sweep_runner.sp.run

    def fake_run(argv, cwd=None, env=None, **kw):
        p = inner(argv, cwd=cwd, env=env, **kw)
        if argv and argv[0] == "timeout":
            if seen_env is not None:
                seen_env.append(dict(env))
            rc = rcs.get(env["SIGMA"], 0)
            if isinstance(rc, list):         # one exit code per attempt at this condition
                rc = rc.pop(0) if len(rc) > 1 else rc[0]
            p.returncode = rc
        return p
    monkeypatch.setattr(sweep_runner.sp, "run", fake_run)


_RIG_LIVE = {"tx_chain": "rig", "robust_peak": 20000, "pa_in_robust_peak": 20000,
             "pa_vsat": 32767.0, "duty": 0.4}


@pytest.mark.parametrize("rc,why", [(1, "did not connect or failed"),
                                    (3, "refused to run"), (124, "was killed")])
def test_a_rig_ladder_rung_that_never_connected_writes_no_gain(tmp_path, monkeypatch,
                                                              capsys, rc, why):
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _calibration_with_rcs(monkeypatch, tmp_path, {".11": _RIG_LIVE}, {"7000": rc})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    assert not (tmp_path / "results").exists()
    out = capsys.readouterr().out
    assert f"rc={rc}" in out and why in out and "sigma=7000" in out


def test_a_rig_ladder_rung_that_connected_but_did_not_finish_counts(tmp_path, monkeypatch):
    """Exit 2 is a transfer that connected and ran out of time: the modes were sent."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _calibration_with_rcs(monkeypatch, tmp_path, {".11": _RIG_LIVE}, {"4000": 2})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    rec = json.loads((tmp_path / "results" / "loopback_txgain.rig.json").read_text())
    assert [r["rc"] for r in rec["runs"]] == [0, 0, 2]
    assert [r["condition"] for r in rec["runs"]] == [
        "sigma=0 fade=off", "sigma=7000 fade=off", "sigma=4000 fade=poor"]


def test_legacy_calibration_says_when_a_rung_did_not_connect(tmp_path, monkeypatch,
                                                           capsys):
    """Legacy keeps writing (its rules are not changed), but says so."""
    monkeypatch.setenv("SIM_TX_CHAIN", "legacy")      # legacy rules are the subject
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    _calibration_with_rcs(monkeypatch, tmp_path,
                          {".11": {"robust_peak": 17232, "papr_robust_db": 11.4}},
                          {"7000": 1})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    assert (tmp_path / "results" / "loopback_txgain.txt").exists()
    out = capsys.readouterr().out
    assert "WARNING" in out and "rc=1" in out and "sigma=7000" in out


def test_calibration_tells_the_adapter_when_the_hard_kill_falls(tmp_path, monkeypatch):
    """run_cell exports SKYW_KILL_AT; a calibration did not, so an adapter's
    kill-budget check (a widened connect window) never ran there."""
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    monkeypatch.delenv("SIM_PROFILE", raising=False)
    monkeypatch.delenv("SKYW_KILL_PAD_EXTRA", raising=False)
    seen = []
    # default chain (rig): only a ladder writes a gain, from rig statistics
    _calibration_with_rcs(monkeypatch, tmp_path, {".11": _RIG_LIVE}, {}, seen_env=seen)
    t0 = time.time()
    assert sweep_runner.calibrate_pep("loopback", payload=1500, timeout=120,
                                      conditions=sweep_runner.STRESS_LADDER) == 0
    kill_at = float(seen[0]["SKYW_KILL_AT"])
    # 120 s + loopback's 30 s pad; the value is written to the millisecond
    assert t0 + 150 - 0.001 <= kill_at <= time.time() + 150 + 0.001


def test_a_ladder_rung_that_fails_to_connect_is_tried_once_more(tmp_path, monkeypatch,
                                                              capsys):
    """run_cell gives a connect failure a second attempt (a real-time modem misses
    one now and then); a calibration rung had none, and under rig one miss fails
    the whole ladder after it has run. Exit 1 is retried once; nothing else is."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    seen = []
    _calibration_with_rcs(monkeypatch, tmp_path, {".11": _RIG_LIVE},
                          {"7000": [1, 0], "4000": 2}, seen_env=seen)
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 0
    assert [e["SIGMA"] for e in seen] == ["0", "7000", "7000", "4000"]
    rec = json.loads((tmp_path / "results" / "loopback_txgain.rig.json").read_text())
    assert [(r["rc"], r["attempts"]) for r in rec["runs"]] == [(0, 1), (0, 2), (2, 1)]
    assert "retrying once" in capsys.readouterr().out
    # two misses are a failure, and a refusal or a kill is not retried
    for rcs, n_runs in (({"7000": [1, 1]}, 4), ({"7000": 3}, 3), ({"7000": 124}, 3)):
        seen.clear()
        _calibration_with_rcs(monkeypatch, tmp_path, {".11": _RIG_LIVE}, rcs,
                              seen_env=seen)
        (tmp_path / "results" / "loopback_txgain.rig.txt").unlink(missing_ok=True)
        assert sweep_runner.calibrate_pep(
            "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
        assert len(seen) == n_runs
        assert not (tmp_path / "results" / "loopback_txgain.rig.txt").exists()


def test_a_refused_rig_ladder_says_refused_not_no_peak(tmp_path, monkeypatch, capsys):
    """Every rung refused (a kill budget too short): nothing was measured, and the
    message must name the refusal, not ask whether the modem transmitted."""
    monkeypatch.setenv("SIM_TX_CHAIN", "rig")
    _calibration_with_rcs(monkeypatch, tmp_path, {},
                          {"0": 3, "7000": 3, "4000": 3})
    assert sweep_runner.calibrate_pep(
        "loopback", conditions=sweep_runner.STRESS_LADDER) == 1
    out = capsys.readouterr().out
    assert "refused to run (rc=3)" in out and "did it connect and transmit" not in out


# ---- an adapter that refuses to run is a configuration error, not a row --------------
# Exit 3 is the adapters' refusal: a modem pin gate, or a hard kill too short for the
# connect window or session (modem_adapter). The runner scored it `fail`, like a modem
# that lost its payload, and went on to the next cell: the dev dry run of 2026-12-16
# wrote three such rows for three session cells and its step exited 0.

def _refusing_cell(tmp_path, monkeypatch, lines, rc):
    from test_progress_corpus import _FakePopen

    class _Refuses(_FakePopen):
        script = list(lines)

        def wait(self):
            self.returncode = rc
            return rc

    _rig_calibrated(monkeypatch, tmp_path)
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", _Refuses)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        return sweep_runner.run_cell("loopback", {"sigma": 0, "payload": 512,
                                                  "timeout": 60}, 0, w, f, "spec")


def test_run_cell_quotes_a_config_refusal_not_its_traceback(tmp_path, monkeypatch):
    """What run_adapter prints for a setting it cannot read, as the runner reads
    it: after other output, with the traceback (which echoes the message) behind
    it. The runner quotes the refusal line."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    with pytest.raises(SystemExit) as e:
        _refusing_cell(tmp_path, monkeypatch,
                       ["armstrong provenance: UNRESOLVED [UNPINNED]\n",
                        "ARMSTRONG_CONFIG FAIL: SKYW_CLOSE_WAIT_S='soon': not a "
                        "number of seconds\n",
                        "Traceback (most recent call last):\n",
                        "ValueError: SKYW_CLOSE_WAIT_S='soon': not a number of "
                        "seconds\n"], rc=3)
    msg = str(e.value)
    assert "refused to run" in msg and "exit 3" in msg
    assert ("ARMSTRONG_CONFIG FAIL: SKYW_CLOSE_WAIT_S='soon': not a number of "
            "seconds (log: ") in msg
    assert "Traceback" not in msg and "ValueError" not in msg
    assert list(csv.DictReader(open(tmp_path / "row.csv"))) == []


def test_run_cell_stops_the_run_when_the_adapter_refuses(tmp_path, monkeypatch):
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    with pytest.raises(SystemExit) as e:
        _refusing_cell(tmp_path, monkeypatch,
                       ["SESSION_KILL_BUDGET_SHORT have=270s need=385s: "
                        "raise SKYW_KILL_PAD_EXTRA by >= 115\n"], rc=3)
    msg = str(e.value)
    assert "refused to run" in msg and "exit 3" in msg
    assert "SESSION_KILL_BUDGET_SHORT have=270s need=385s" in msg
    rows = list(csv.DictReader(open(tmp_path / "row.csv")))
    assert rows == []                       # no row for a run that never started


def test_run_cell_still_scores_a_modem_failure(tmp_path, monkeypatch):
    """Exit 1 (no connect) and 2 (incomplete) are outcomes and stay rows."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    row = _refusing_cell(tmp_path, monkeypatch, ["RESULT 100/512 B in 4.0s\n"], rc=2)
    assert row["status"] == "partial"


def test_a_pin_refusal_is_named_too(tmp_path, monkeypatch):
    """The runner stamps each adapter line ("[+   0.123] ...") before it keeps it,
    so the refusal line does not START with the adapter's own "FAIL:"."""
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    with pytest.raises(SystemExit) as e:
        _refusing_cell(tmp_path, monkeypatch,
                       ["mercury provenance: v1.9.19 [pinned] bin=mercury\n",
                        "\n", "FAIL: mercury commit e9f0072 is not the pinned abc1234\n"],
                       rc=3)
    assert "FAIL: mercury commit e9f0072 is not the pinned abc1234" in str(e.value)


def test_a_real_pin_violation_names_the_mismatch_and_the_log(tmp_path, monkeypatch, repo):
    """A real pin violation is several lines (modem_provenance.gate; printed by
    modem_adapter.run_adapter on its exit-3 path): a header, one "  - problem" line
    each, a blank line and the override hint. The header alone does not say what
    failed to match (thirteenth review, Opus, 5d2412d)."""
    from skywave.modem_provenance import PinViolation, gate
    _clear_gain_env(monkeypatch)
    monkeypatch.delenv("SIM_TX_CHAIN", raising=False)
    with pytest.raises(PinViolation) as v:
        gate(str(repo / "fakemodem"), modem="mercury", pin_file=_pin(tmp_path))
    printed = f"\nFAIL: {v.value}\n"                  # as mercury.py prints it
    assert printed.count("\n") > 3                    # the real, multi-line shape
    with pytest.raises(SystemExit) as e:
        _refusing_cell(tmp_path, monkeypatch, printed.splitlines(keepends=True), rc=3)
    msg = str(e.value)
    assert "FAIL: mercury pin gate FAILED" in msg
    assert "does not match" in msg                    # the problem, not only the header
    assert str(tmp_path) in msg and ".log" in msg     # and where the whole text is


# ---- keying columns (a_bursts, b_bursts, collisions, collision_s) ------------------

_BANNER_HD = ("channel_sim[gen8]: transport=sock(/tmp/x,shim=off) clock=virt_time(max=120s)"
              "  half-duplex keying=PTT hang=80ms=4blk  tr_key=15ms=1blk tr_unkey=25ms=1blk"
              "  fade=off block=1024f/21.3ms  gain=1.4246 sigma=0\n")
_BANNER_FD = ("channel_sim[gen8]: transport=alsa  full-duplex passthrough  "
              "tr_key=15ms=1blk tr_unkey=25ms=1blk  fade=off block=1024f/21.3ms\n")
_KEYED = (
    "channel_sim: READY effects built in 0.0s\n" + _BANNER_HD +
    "channel_sim: [ptt] t=5.973 a key\n"
    "channel_sim: [ptt] t=8.704 a unkey\n"
    "channel_sim: [ptt] t=9.173 b key\n"
    "channel_sim: [ptt] t=11.904 b unkey\n"
    "channel_sim: [ptt] t=12.373 a key\n"
    "channel_sim: [ptt] t=12.500 b key\n"
    "channel_sim: [collision] t=12.500 start\n"
    "channel_sim: [ptt] t=12.713 a unkey\n"
    "channel_sim: [collision] t=12.713 end dur=0.213\n"
    "channel_sim: [ptt] t=18.261 b unkey\n")
_SUMMARY = ("channel_sim: lockstep B->A: station ended (hdr=None)\n"
            "channel_sim: keying summary a_bursts=2 b_bursts=2 collisions=1 "
            "collision_s=0.2\n")


def test_keying_cols_from_a_log_with_a_summary_match_the_summary(tmp_path):
    p = tmp_path / "c.sim.log"
    p.write_text(_KEYED + _SUMMARY)
    got = sweep_runner.keying_cols(str(p))
    m = re.search(r"a_bursts=(\d+) b_bursts=(\d+) collisions=(\d+) collision_s=([\d.]+)",
                  _SUMMARY)
    assert (got["a_bursts"], got["b_bursts"], got["collisions"]) == tuple(
        int(x) for x in m.groups()[:3])
    assert abs(got["collision_s"] - float(m.group(4))) < 0.1   # summary counts whole blocks
    assert got["collision_s"] == 0.213


def test_keying_cols_from_a_log_killed_mid_run(tmp_path):
    """No summary (the sim was SIGKILLed), last line an unkey: same answer."""
    p = tmp_path / "c.sim.log"
    p.write_text(_KEYED)
    assert sweep_runner.keying_cols(str(p)) == {
        "a_bursts": 2, "b_bursts": 2, "collisions": 1, "collision_s": 0.213}


def test_keying_cols_do_not_count_an_episode_of_no_length(tmp_path):
    """The sim logs a start and an end with dur=0.000 when the two PTTs change in
    one block without overlapping (lockstep), and on its two real-time threads an
    end can be stamped a block before its start. Neither is an overlap."""
    p = tmp_path / "c.sim.log"
    p.write_text(_KEYED +
                 "channel_sim: [collision] t=20.011 start\n"
                 "channel_sim: [collision] t=20.011 end dur=0.000\n"
                 "channel_sim: [collision] t=30.021 start\n"
                 "channel_sim: [collision] t=30.000 end dur=-0.021\n")
    assert sweep_runner.keying_cols(str(p)) == {
        "a_bursts": 2, "b_bursts": 2, "collisions": 1, "collision_s": 0.213}


def test_keying_cols_pair_each_start_with_its_end(tmp_path):
    """The sim's check runs unlocked on its two real-time threads, so one overlap
    can be logged with two starts or two ends (narrow re-read of the thirteenth
    review). Each start is paired with the end that follows it; a second start
    inside an open episode, and an end with none open, are the same episode."""
    S = "channel_sim: [collision] t=20.000 start\n"
    E = "channel_sim: [collision] t=20.200 end dur={}\n"
    p = tmp_path / "c.sim.log"

    def got(tail):
        p.write_text(_BANNER_HD + tail)
        c = sweep_runner.keying_cols(str(p))
        return c["collisions"], c["collision_s"]

    assert got(S + E.format("0.213") + S + E.format("-0.021") + E.format("-0.021")) == (1, 0.213)
    assert got(S + S + E.format("0.200")) == (1, 0.2)
    assert got(S + E.format("0.200") + E.format("0.200")) == (1, 0.2)
    assert got(S + E.format("0.000") + S) == (1, 0.0)          # the open one counts


def test_keying_cols_open_collision_counts_but_adds_no_seconds(tmp_path):
    p = tmp_path / "c.sim.log"
    p.write_text(_KEYED + "channel_sim: [ptt] t=20.0 a key\n"
                 "channel_sim: [ptt] t=20.1 b key\n"
                 "channel_sim: [collision] t=20.100 start\n")
    assert sweep_runner.keying_cols(str(p)) == {
        "a_bursts": 3, "b_bursts": 3, "collisions": 2, "collision_s": 0.213}


def test_keying_cols_real_zeros_when_it_logged_but_nothing_happened(tmp_path):
    p = tmp_path / "c.sim.log"
    p.write_text(_BANNER_HD)
    assert sweep_runner.keying_cols(str(p)) == {
        "a_bursts": 0, "b_bursts": 0, "collisions": 0, "collision_s": 0.0}


def test_keying_cols_blank_when_keying_was_not_logged(tmp_path):
    blank = {"a_bursts": "", "b_bursts": "", "collisions": "", "collision_s": ""}
    p = tmp_path / "c.sim.log"
    p.write_text(_BANNER_FD)                              # full duplex: no [ptt] lines
    assert sweep_runner.keying_cols(str(p)) == blank
    p.write_text("")                                      # sim never printed its banner
    assert sweep_runner.keying_cols(str(p)) == blank
    assert sweep_runner.keying_cols(str(tmp_path / "nope.log")) == blank


def test_run_cell_row_carries_the_keying_of_its_own_sim_log(tmp_path, monkeypatch):
    from test_progress_corpus import _FakePopen

    class _Sim(_FakePopen):
        script = ["RESULT 512/512 B in 4.0s\n"]

        def __init__(self, argv, **kw):
            super().__init__(argv, **kw)
            with open(kw["env"]["SIM_LOG"], "w") as f:
                f.write(_KEYED)

    cell = {"sigma": 0, "payload": 512, "timeout": 60}
    _rig_calibrated(monkeypatch, tmp_path)      # the default chain needs its gain
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", _Sim)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        row = sweep_runner.run_cell("loopback", cell, 0, w, f, "spec")
    assert (row["a_bursts"], row["b_bursts"], row["collisions"],
            row["collision_s"]) == (2, 2, 1, 0.213)
    assert COLUMNS[-4:] == ["a_bursts", "b_bursts", "collisions", "collision_s"]


def test_run_cell_reads_a_relative_sim_log_where_the_sim_wrote_it(tmp_path, monkeypatch):
    """The adapter, and so the sim, runs in BENCH_ROOT: a relative SIM_LOG is a
    file under it, wherever the runner itself was started."""
    from test_progress_corpus import _FakePopen
    root, elsewhere = tmp_path / "bench", tmp_path / "elsewhere"
    root.mkdir(); elsewhere.mkdir()

    class _Sim(_FakePopen):
        script = ["RESULT 512/512 B in 4.0s\n"]

        def __init__(self, argv, **kw):
            super().__init__(argv, **kw)
            with open(os.path.join(kw["cwd"], kw["env"]["SIM_LOG"]), "w") as f:
                f.write(_KEYED)

    monkeypatch.chdir(elsewhere)
    _rig_calibrated(monkeypatch, root)          # sets BENCH_ROOT to root as well
    monkeypatch.setattr(sweep_runner, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(sweep_runner.sp, "run",
                        lambda *a, **k: type("P", (), {"returncode": 1})())
    monkeypatch.setattr(sweep_runner.sp, "Popen", _Sim)
    with open(tmp_path / "row.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        row = sweep_runner.run_cell("loopback", {"sigma": 0, "payload": 512, "timeout": 60,
                                                 "env": {"SIM_LOG": "rel.sim.log"}},
                                    0, w, f, "spec")
    assert (row["a_bursts"], row["collisions"]) == (2, 1)
    assert not (elsewhere / "rel.sim.log").exists()


def test_run_cell_row_without_a_sim_log_differs_only_by_four_blank_fields(
        tmp_path, monkeypatch):
    _rig_calibrated(monkeypatch, tmp_path)
    row = _scripted_cell(tmp_path, monkeypatch, {"sigma": 0, "payload": 512,
                                                 "timeout": 60})
    assert [row[c] for c in COLUMNS[-4:]] == ["", "", "", ""]
    assert COLUMNS[-5] == "alc_min_drive_db"
    # a log left by an earlier run of the same cell is not this run's
    stale = tmp_path / "stale.sim.log"
    stale.write_text(_KEYED)
    row = _scripted_cell(tmp_path, monkeypatch, {"sigma": 0, "payload": 512,
                                                 "timeout": 60,
                                                 "env": {"SIM_LOG": str(stale)}})
    assert [row[c] for c in COLUMNS[-4:]] == ["", "", "", ""]
    assert stale.read_text() == _KEYED      # and it is left alone: SIM_LOG can be
    #                                         the operator's own file
