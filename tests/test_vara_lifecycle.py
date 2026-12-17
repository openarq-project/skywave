"""VARA station lifecycle: per-run by default, persistent only on request.

Filed 2026-08-18 (owner-directed). VARA used to be launched ONCE per campaign
and persist across every cell, because it is slow to start; every other modem
gets a fresh process per run. That asymmetry gave VARA a warm process and
whatever adaptation state survives a DISCONNECT, in a round whose whole point
is a fair comparison -- and two resident VARA.exe plus wineserver measurably
loaded the box (mercury 17.6 B/s on a VARA-resident bench5 vs 60.7 B/s on a
VARA-free bench3, same binary, same skywave pin).

These tests pin the CONTRACT, not the wine mechanics: no VARA is launched here.

Run:  cd skywave && python3 -m pytest tests/test_vara_lifecycle.py -q
"""
import importlib
import os
import subprocess
import sys

import pytest


def _adapter(monkeypatch, mode=None):
    """Re-import the adapter module under a chosen SKYW_VARA_LIFECYCLE."""
    if mode is None:
        monkeypatch.delenv("SKYW_VARA_LIFECYCLE", raising=False)
    else:
        monkeypatch.setenv("SKYW_VARA_LIFECYCLE", mode)
    import skywave.adapters.vara as v
    return importlib.reload(v)


def test_per_run_is_the_default(monkeypatch):
    """The fairness default. If this ever flips back, it must be a deliberate,
    reviewed change -- not an env var someone forgot to set on the run that
    matters."""
    assert _adapter(monkeypatch).VARA_LIFECYCLE == "per-run"


def test_persistent_is_still_reachable(monkeypatch):
    """The E5 control arm and interactive debugging both need it."""
    assert _adapter(monkeypatch, "persistent").VARA_LIFECYCLE == "persistent"


def test_a_typo_is_a_loud_error_not_a_silent_default(monkeypatch):
    """A misspelled mode must not quietly select a lifecycle -- that is exactly
    how an arm ends up not being the arm you think it is."""
    monkeypatch.setenv("SKYW_VARA_LIFECYCLE", "persistant")   # sic
    import skywave.adapters.vara as v
    with pytest.raises(SystemExit) as e:
        importlib.reload(v)
    assert e.value.code == 3      # a configuration error: the runner stops, no row


def test_per_run_kills_vara_in_preclean_and_teardown(monkeypatch):
    v = _adapter(monkeypatch, "per-run")
    a = v.VaraAdapter.__new__(v.VaraAdapter)
    assert "VARA.exe" in a.preclean_patterns()
    killed = []
    monkeypatch.setattr(v.sp, "run", lambda argv, **kw: killed.append(argv[-1]))
    monkeypatch.setattr(v.ModemAdapter, "teardown_stations", lambda self: None)
    a.b = None
    a.teardown_stations()
    assert "VARA.exe" in killed


def test_persistent_never_kills_vara(monkeypatch):
    """The legacy mode's whole contract: the instances must survive to the next
    cell. Killing them here would break the mode it belongs to."""
    v = _adapter(monkeypatch, "persistent")
    a = v.VaraAdapter.__new__(v.VaraAdapter)
    assert "VARA.exe" not in a.preclean_patterns()
    killed = []
    monkeypatch.setattr(v.sp, "run", lambda argv, **kw: killed.append(argv[-1]))
    monkeypatch.setattr(v.ModemAdapter, "teardown_stations", lambda self: None)
    a.b = None
    a.teardown_stations()
    assert "VARA.exe" not in killed


def test_persistent_start_stations_launches_nothing(monkeypatch):
    v = _adapter(monkeypatch, "persistent")
    a = v.VaraAdapter.__new__(v.VaraAdapter)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one",
                        lambda *args: pytest.fail("persistent mode must not launch"))
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara",
                        lambda *args: pytest.fail("persistent mode must not kill"))
    a.start_stations()


def test_per_run_launches_both_prefixes(monkeypatch):
    v = _adapter(monkeypatch, "per-run")
    a = v.VaraAdapter.__new__(v.VaraAdapter)
    launched = []
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara", lambda self: None)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one",
                        lambda self, prefix, port: launched.append(port))
    a.start_stations()
    assert launched == [8300, 8310]


def test_launch_path_NEVER_probes_the_command_ports(monkeypatch):
    """REGRESSION (2026-08-18, mine). VARA permits ONE client per command port
    and treats a client disconnect as a session event, so a connect-then-close
    readiness probe followed by wait_ready's real open trips a reset right
    after MYCALL -- station B never registers, on every cell, deterministically.

    I added exactly that probe to start_stations when the per-run lifecycle
    landed, with the warning sitting in the function directly below it. This
    test pins the contract the comment states: the command port is opened
    EXACTLY ONCE, by wait_ready, and the launch path opens nothing at all.
    """
    v = _adapter(monkeypatch, "per-run")
    a = v.VaraAdapter.__new__(v.VaraAdapter)
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara", lambda self: None)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one", lambda self, p, port: None)
    monkeypatch.setattr(
        v.socket, "create_connection",
        lambda *args, **kw: pytest.fail(
            "start_stations opened a command port -- that probe is the "
            "regression this test exists to prevent"))
    a.start_stations()


def test_readiness_retry_is_a_full_relaunch_not_a_reopen(monkeypatch):
    """A half-open pair is the state that wedges VARA, so a retry must kill and
    relaunch rather than re-open against the same process."""
    v = _adapter(monkeypatch, "per-run")
    a = v.VaraAdapter.__new__(v.VaraAdapter)
    a._start_s, a._launch_t0 = [], None
    relaunches = []
    monkeypatch.setattr(v.VaraAdapter, "_relaunch",
                        lambda self: relaunches.append(1))
    monkeypatch.setattr(v.VaraAdapter, "_connect", lambda self, port, dl: None)
    assert a.wait_ready(0) is False
    assert len(relaunches) == v.VARA_START_ATTEMPTS - 1


def test_readiness_records_the_startup_cost_on_success(monkeypatch):
    """The startup cost was the whole justification for the old persistent
    mode; it should be data, not folklore."""
    v = _adapter(monkeypatch, "per-run")
    a = v.VaraAdapter.__new__(v.VaraAdapter)
    a._start_s = []
    a._launch_t0 = 100.0
    monkeypatch.setattr(v.time, "time", lambda: 142.0)
    fake = type("S", (), {"setblocking": lambda self, b: None})()
    monkeypatch.setattr(v.VaraAdapter, "_connect", lambda self, port, dl: fake)
    assert a.wait_ready(1e9) is True
    assert a._start_s == [42.0]


def test_cold_start_deadline_covers_a_real_launch(monkeypatch):
    """20 s was fine when an external lifecycle had already started VARA; in
    per-run mode wait_ready IS the readiness gate and must outlast a cold
    start (vara_up.py polls to 75 s)."""
    assert _adapter(monkeypatch, "per-run").VaraAdapter.ready_timeout_s >= 75.0
    assert _adapter(monkeypatch, "persistent").VaraAdapter.ready_timeout_s == 20.0


def test_wine_loader_stays_pinned_to_ubuntu_wine_9(monkeypatch):
    """VARA HF B wedges under winehq-staging (measured 2026-07-19 2/2): process
    up, command port never opens. Bare `wine` now resolves to staging, so the
    absolute 9.0 loader path is load-bearing."""
    v = _adapter(monkeypatch, "per-run")
    assert v.WINE_LOADER == "/usr/lib/wine/wine"


# --- where the two VARA installs live (SKYW_VARA_PREFIX_A / _B, 2026-12-16) -------
# The pair of Wine prefixes was a fixed path. A second VARA version has to sit
# beside the resident one, never replace it: other campaigns pin that binary.

@pytest.fixture
def vara_env(monkeypatch):
    """Reload the adapter under chosen env; reload it clean again afterwards, so
    a later test never inherits this one's prefixes."""
    import skywave.adapters.vara as v

    def load(**env):
        for k in ("SKYW_VARA_LIFECYCLE", "SKYW_VARA_PREFIX_A", "SKYW_VARA_PREFIX_B"):
            monkeypatch.delenv(k, raising=False)
        for k, val in env.items():
            monkeypatch.setenv(k, val)
        return importlib.reload(v)

    yield load
    for k in ("SKYW_VARA_LIFECYCLE", "SKYW_VARA_PREFIX_A", "SKYW_VARA_PREFIX_B"):
        monkeypatch.delenv(k, raising=False)
    importlib.reload(v)


def _refused(e, capsys, *words):
    """A refusal is a configuration error, not a result: exit code 3 (the runner
    stops and writes no row) and ONE `FAIL:` line, which the runner quotes."""
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "FAIL:" in ln]
    assert e.value.code == 3, e.value.code
    assert len(lines) == 1, lines
    assert all(w in lines[0] for w in words), lines[0]
    return True


def _fake_prefix(tmp_path, name, body=b"MZ fake"):
    d = tmp_path / name / "drive_c" / "VARA"
    d.mkdir(parents=True)
    (d / "VARA.exe").write_bytes(body)
    return str(tmp_path / name)


def test_unset_prefixes_are_the_resident_pair(vara_env):
    """Unset must stay the instrument every VARA corpus so far measured."""
    v = vara_env()
    assert v.VARA_PREFIXES == [("/home/spinkham/.wine32", 8300),
                               ("/home/spinkham/.wine32B", 8310)]


def test_both_prefixes_can_be_moved_and_keep_their_ports(vara_env, tmp_path):
    a, b = _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    v = vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=b)
    assert v.VARA_PREFIXES == [(a, 8300), (b, 8310)]


def test_one_prefix_alone_is_refused(vara_env, tmp_path, capsys):
    """One station from each install is a mixed-version link nobody asked for."""
    a = _fake_prefix(tmp_path, "pa")
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_PREFIX_A=a)
    assert _refused(e, capsys, "SKYW_VARA_PREFIX_B")


def test_a_prefix_without_vara_is_refused_by_name(vara_env, tmp_path, capsys):
    a = _fake_prefix(tmp_path, "pa")
    empty = str(tmp_path / "nothing-here")
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=empty)
    assert _refused(e, capsys, empty, "VARA.exe")


def test_prefixes_with_a_persistent_lifecycle_are_refused(vara_env, tmp_path, capsys):
    """Persistent VARA is launched by someone else, so the prefixes would name
    an install that is not the one running."""
    a, b = _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_LIFECYCLE="persistent",
                 SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=b)
    assert _refused(e, capsys, "persistent")


def test_a_relative_prefix_is_refused(vara_env, tmp_path, capsys, monkeypatch):
    """Wine takes only an absolute WINEPREFIX. A relative one used to pass the
    VARA.exe check (resolved against the adapter's directory), print a checksum,
    and then never listen: a configuration error scored as a connect failure."""
    _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_PREFIX_A="pa", SKYW_VARA_PREFIX_B="pb")
    assert _refused(e, capsys, "SKYW_VARA_PREFIX_A=pa", "absolute")


def test_one_prefix_for_both_stations_is_refused(vara_env, tmp_path, capsys):
    """Each install carries its own command port: the same prefix twice is two
    instances on one port, and every row a connect failure."""
    a = _fake_prefix(tmp_path, "pa")
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=a + "/")
    assert _refused(e, capsys, "same")


def test_one_install_reached_two_ways_is_refused(vara_env, tmp_path, capsys):
    """A second prefix that is a link to the first, or whose VARA folder is the
    first's, is still one settings file and one command port."""
    a = _fake_prefix(tmp_path, "pa")
    os.symlink(a, tmp_path / "link")
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=str(tmp_path / "link"))
    assert _refused(e, capsys, "same")
    (tmp_path / "pc" / "drive_c").mkdir(parents=True)
    os.symlink(os.path.join(a, "drive_c", "VARA"), tmp_path / "pc" / "drive_c" / "VARA")
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=str(tmp_path / "pc"))
    assert _refused(e, capsys, "same")


def test_dot_dot_in_a_prefix_is_left_to_the_filesystem(vara_env, tmp_path):
    """`<link>/../pa` is whatever the disk says it is, not what a string rewrite
    says: the prefix is handed on as written (minus a trailing slash)."""
    a, b = _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    via = os.path.join(b, "..", "pa") + "/"
    v = vara_env(SKYW_VARA_PREFIX_A=via, SKYW_VARA_PREFIX_B=b)
    assert v.VARA_PREFIXES == [(os.path.join(b, "..", "pa"), 8300), (b, 8310)]


def test_a_prefix_with_a_space_is_refused(vara_env, tmp_path, capsys):
    """`VARA_BINARY <station> prefix=<path> md5=<sum>` is read back by field."""
    a, b = _fake_prefix(tmp_path, "p a"), _fake_prefix(tmp_path, "pb")
    with pytest.raises(SystemExit) as e:
        vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=b)
    assert _refused(e, capsys, "SKYW_VARA_PREFIX_A", "space")


def test_a_trailing_slash_names_the_same_prefix(vara_env, tmp_path):
    a, b = _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    v = vara_env(SKYW_VARA_PREFIX_A=a + "/", SKYW_VARA_PREFIX_B=b)
    assert v.VARA_PREFIXES == [(a, 8300), (b, 8310)]


def test_a_refused_prefix_exits_3_from_the_adapter_process(tmp_path):
    """What the runner sees: the adapter is a child process, and only exit 3
    stops the run without a row (exit 1 was scored `fail`, cell after cell)."""
    import skywave
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SIM_", "SKYW_"))}
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(skywave.__file__))
    env["SKYW_VARA_PREFIX_A"] = _fake_prefix(tmp_path, "pa")
    r = subprocess.run([sys.executable, "-c", "import skywave.adapters.vara"],
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
    assert "FAIL:" in r.stdout and "SKYW_VARA_PREFIX_B" in r.stdout


def test_each_launch_names_the_binary_it_runs(vara_env, tmp_path, capsys, monkeypatch):
    """A row's log has to say which VARA ran: the checksum is the only identity a
    closed binary has."""
    import hashlib
    a = _fake_prefix(tmp_path, "pa", b"version one")
    b = _fake_prefix(tmp_path, "pb", b"version two")
    v = vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=b)
    ad = v.VaraAdapter.__new__(v.VaraAdapter)
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara", lambda self: None)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one", lambda self, p, port: None)
    ad._relaunch()
    out = capsys.readouterr().out
    assert f"VARA_BINARY a prefix={a} md5={hashlib.md5(b'version one').hexdigest()}" in out
    assert f"VARA_BINARY b prefix={b} md5={hashlib.md5(b'version two').hexdigest()}" in out
    # two different binaries are a mixed-version link: allowed, and said aloud
    assert out.count("VARA_MIXED") == 1
    # ... on a line no reader of the VARA_BINARY lines will take for one of them
    assert sum("VARA_BINARY" in ln for ln in out.splitlines()) == 2


def test_one_version_in_both_prefixes_is_not_called_mixed(vara_env, tmp_path, capsys,
                                                          monkeypatch):
    a, b = _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    v = vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=b)
    ad = v.VaraAdapter.__new__(v.VaraAdapter)
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara", lambda self: None)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one", lambda self, p, port: None)
    ad._relaunch()
    assert "VARA_MIXED" not in capsys.readouterr().out


def test_both_binaries_are_named_before_either_is_launched(vara_env, tmp_path, capsys,
                                                           monkeypatch):
    """Reading and summing a binary takes time. Done between the two launches it
    would start station B later than it started before the line existed."""
    a, b = _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    v = vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=b)
    ad = v.VaraAdapter.__new__(v.VaraAdapter)
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara", lambda self: None)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one",
                        lambda self, p, port: print(f"LAUNCH {port}"))
    ad._relaunch()
    lines = [ln.split()[0] + " " + ln.split()[1] for ln in capsys.readouterr().out.splitlines()
             if ln.split()[:1] in (["VARA_BINARY"], ["LAUNCH"])]
    assert lines == ["VARA_BINARY a", "VARA_BINARY b", "LAUNCH 8300", "LAUNCH 8310"]


def test_the_startup_clock_starts_after_the_binaries_are_summed(vara_env, tmp_path,
                                                                monkeypatch):
    """wait_ready reports start-up time from _launch_t0: the reads are not part of it."""
    a, b = _fake_prefix(tmp_path, "pa"), _fake_prefix(tmp_path, "pb")
    v = vara_env(SKYW_VARA_PREFIX_A=a, SKYW_VARA_PREFIX_B=b)
    ad = v.VaraAdapter.__new__(v.VaraAdapter)
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara", lambda self: None)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one", lambda self, p, port: None)
    tick = iter(range(1, 1000))
    summed = []
    real_md5 = v.hashlib.md5
    monkeypatch.setattr(v.time, "time", lambda: float(next(tick)))
    monkeypatch.setattr(v.hashlib, "md5",
                        lambda data: (summed.append(next(tick)), real_md5(data))[1])
    ad._relaunch()
    assert len(summed) == 2 and ad._launch_t0 > max(summed)


def test_a_missing_resident_binary_is_named_not_fatal(vara_env, capsys, monkeypatch):
    """Unset prefixes on a box without VARA (this test box): the launch still
    reports what it could not read, and the launch itself reports the failure."""
    v = vara_env()
    monkeypatch.setattr(v, "VARA_PREFIXES", [("/nonexistent/prefix-a", 8300),
                                             ("/nonexistent/prefix-b", 8310)])
    ad = v.VaraAdapter.__new__(v.VaraAdapter)
    monkeypatch.setattr(v.VaraAdapter, "_kill_vara", lambda self: None)
    monkeypatch.setattr(v.VaraAdapter, "_launch_one", lambda self, p, port: None)
    ad._relaunch()
    assert "VARA_BINARY a prefix=/nonexistent/prefix-a md5=unreadable" in capsys.readouterr().out
