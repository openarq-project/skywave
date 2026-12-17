"""Which transmit chains a spec's cells run, and the calibration file each needs.

    python -m skywave.txgain_status <modem> <spec.json> [<spec.json> ...]

For a launcher outside this package that calibrates before it starts a campaign
and does not import skywave (the bakeoff campaign wrapper). Which chain a cell
runs is this tree's rule (skywave.txchain, read through sweep_runner's own
tx_chain_source: a named chain, else a profile's, else rig, except an FM-port
or a compliance cell), and each chain has its own gain file (txgain_path). A
launcher that worked either out for itself would be a second copy of the rule;
one that knew only results/<modem>_txgain.txt would calibrate on every start
under the rig default and record no gain.

Run it with the environment and BENCH_ROOT the campaign's sweep_runner will
have: both are read exactly as sweep_runner reads them, and a cell's `env` is
laid over the environment as run_cell lays it.

Output: one JSON object on one line of stdout, and nothing else.

  schema       1
  modem, rig_gen, bench_root
  gain_source  "file", or "TXGAIN" / "EQUAL_GAIN" when the environment sets the
               drive itself and no file will be read
  chains       one entry per chain the cells run, sorted by name:
    chain          legacy | rig
    cells, runs    how many cells resolve to it, and their repetitions
    why            {"named" | "profile" | "default": cells}
    gain_file      the file sweep_runner will read for it (absolute)
    exists, gain   whether it is there, and its text (null when it is not)
    record_file    the record a calibration of this chain writes beside the
                   gain, or null (legacy writes none); record_exists
    calibrate_env  what to change in THIS environment so that
    calibrate_argv `python -m skywave.sweep_runner <calibrate_argv>` calibrates
                   this chain (the calibration reads its process environment,
                   never a cell's)
  specs        per spec, in the order given: {spec, cells, chains: {chain: cells}}
  problems     what cannot run as written, in words: a cell with an unknown
               chain name, or rig named beside an FM port or a compliance switch
               (the simulator refuses each; such a cell is counted in no chain);
               a per-station drive, or a TXGAIN pinned in the environment, that
               sweep_runner's start gate refuses for a chain. Not listed: a
               missing gain file (that is `exists`), and anything the runner
               refuses for reasons other than the chain and its drive.

Exit 0 whenever the answer could be given: a missing gain file is data. Exit 2,
with a message on stderr and nothing on stdout, for a wrong command line, an
unknown modem, a spec that cannot be read, or a BENCH_ROOT sweep_runner cannot
start in (a registry it cannot load, a logs directory it cannot make). Any
other exit is a defect in this command; a launcher should not read it as an
answer either.

It reads; it starts no process and writes no file. (Importing sweep_runner
makes BENCH_ROOT/logs; a directory that was not there before is removed again
if it is still empty.) Its own module, not a sweep_runner flag, because
sweep_runner takes its arguments by position: an older tree given an unknown
flag would read it as the modem and the spec as the output file. A tree
without this module fails with "No module named skywave.txgain_status" and
does nothing else.

That alone does not make a tree a legacy-only one. The commits between the
change of default (RIG_GEN 9, which added skywave.txchain) and this module run
rig by default and cannot say so. A launcher should treat "no
skywave.txgain_status, but skywave.txchain is there" as a tree it cannot run,
not as an older one.
"""
import json
import os
import sys

SCHEMA = 1
USAGE = "usage: python -m skywave.txgain_status <modem> <spec.json> [<spec.json> ...]"


class StatusError(Exception):
    """The question cannot be answered (exit 2)."""


def _load_cells(spec):
    try:
        with open(spec) as f:
            cells = json.load(f)
    except OSError as e:
        raise StatusError(f"cannot read spec {spec}: {e.strerror or e}") from None
    except ValueError as e:
        raise StatusError(f"spec {spec} is not valid JSON: {e}") from None
    if not isinstance(cells, list) or not all(isinstance(c, dict) for c in cells):
        raise StatusError(f"spec {spec} must be a list of cells (JSON objects)")
    return cells


def _chain_problem(chain, env):
    """Why the simulator would refuse this cell's chain, or None."""
    from skywave import txchain
    if chain not in txchain.TX_CHAINS:
        return (f"unknown SIM_TX_CHAIN {chain!r} "
                f"(use {'|'.join(txchain.TX_CHAINS)})")
    if chain != "legacy" and txchain.fm_port_on(env):
        return (f"SIM_TX_CHAIN={chain} is named beside "
                f"SIM_FM_PORT={env.get('SIM_FM_PORT', '').strip()}: an FM-port "
                f"run uses the legacy chain, and the simulator refuses the two "
                f"together")
    if chain != "legacy" and txchain.compliance_on(env):
        return (f"SIM_TX_CHAIN={chain} is named beside "
                f"SIM_COMPLIANCE={env.get('SIM_COMPLIANCE', '').strip()}: a "
                f"compliance run uses the legacy chain, and the simulator "
                f"refuses the two together")
    return None


def status(modem, specs):
    """The answer as a dict (see the module text). Raises StatusError."""
    from skywave import sweep_runner as sr
    try:
        sr.resolve_adapter(modem)
    except SystemExit as e:
        raise StatusError(str(e)) from None
    chains, per_spec, problems, pinned_checked = {}, [], [], set()
    for spec in specs:
        cells = _load_cells(spec)
        in_spec = {}
        for idx, cell in enumerate(cells):
            where = f"{os.path.basename(spec)} cell {idx}"
            try:
                env = sr.cell_env(cell)
                runs = len(sr.rep_range(cell))
            except (AttributeError, TypeError, ValueError) as e:
                raise StatusError(f"{where}: cannot be read as a cell ({e})") from None
            chain, source = sr.tx_chain_source(env)
            bad = _chain_problem(chain, env)
            if bad:
                problems.append(f"{where}: {bad}")
                continue
            try:
                sr._require_station_gains_declared(chain, env)
            except SystemExit as e:
                problems.append(f"{where}: {e}")
            if chain not in pinned_checked:
                # about the environment's TXGAIN and the chain, not the cell:
                # once per chain, in the start gate's own words
                pinned_checked.add(chain)
                try:
                    sr._require_pinned_gain_declared(modem, chain, env)
                except SystemExit as e:
                    problems.append(f"the {chain} chain: {e}")
            c = chains.setdefault(chain, {"cells": 0, "runs": 0, "why": {},
                                          "env": env})
            c["cells"] += 1
            c["runs"] += runs
            c["why"][source] = c["why"].get(source, 0) + 1
            in_spec[chain] = in_spec.get(chain, 0) + 1
        per_spec.append({"spec": spec, "cells": len(cells),
                         "chains": dict(sorted(in_spec.items()))})
    out = []
    for chain in sorted(chains):
        c = chains[chain]
        env = c.pop("env")                    # any one cell's: the path is per chain
        gain_file = sr.txgain_path(modem, env)
        exists = os.path.isfile(gain_file)
        record = None if chain == "legacy" else sr.txgain_record_path(modem, env)
        gain = None
        if exists:
            with open(gain_file) as f:
                gain = f.read().strip()
        out.append({
            "chain": chain, "cells": c["cells"], "runs": c["runs"],
            "why": dict(sorted(c["why"].items())),
            "gain_file": gain_file, "exists": exists, "gain": gain,
            "record_file": record,
            "record_exists": bool(record) and os.path.isfile(record),
            "calibrate_env": sr.calibration_env(chain),
            "calibrate_argv": ["--calibrate-pep-stressed", modem],
        })
    # run_cell: a TXGAIN in the environment is used as it is; otherwise
    # modem_txgain, where EQUAL_GAIN=1 comes before the file.
    if "TXGAIN" in os.environ:
        source = "TXGAIN"
    elif os.environ.get("EQUAL_GAIN", "0").strip() == "1":
        source = "EQUAL_GAIN"
    else:
        source = "file"
    return {"schema": SCHEMA, "modem": modem, "rig_gen": sr.RIG_GEN,
            "bench_root": sr.BENCH_ROOT, "gain_source": source,
            "chains": out, "specs": per_spec, "problems": problems}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2 or argv[0].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    # sweep_runner makes BENCH_ROOT/logs (and BENCH_ROOT, if it is not there)
    # when it is imported. This command only reads, so the directories that were
    # not there before are taken away again (rmdir: only ever an empty one).
    logs = os.path.join(os.path.abspath(os.environ.get("BENCH_ROOT") or os.getcwd()),
                        "logs")
    made, d = [], logs
    while d and not os.path.isdir(d) and os.path.dirname(d) != d:
        made.append(d)
        d = os.path.dirname(d)
    try:
        try:
            try:
                from skywave import sweep_runner as sr  # noqa: F401
            except SystemExit as e:           # e.g. a malformed adapters.json
                raise StatusError(f"sweep_runner cannot start here: {e}") from None
            except OSError as e:              # e.g. BENCH_ROOT/logs cannot be made
                raise StatusError(f"sweep_runner cannot start here: {e}") from None
            answer = status(argv[0], argv[1:])
        finally:
            for d in made:                    # deepest first; only if empty
                try:
                    os.rmdir(d)
                except OSError:
                    break
    except StatusError as e:
        print(f"txgain_status: {e}", file=sys.stderr)
        return 2
    print(json.dumps(answer), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
