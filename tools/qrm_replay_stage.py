#!/usr/bin/env python3
"""qrm_replay_stage.py — stage the captures a QRM replay manifest names, from the corpus mirror to a bench box.

    qrm_replay_stage.py DIR/scenarios.json [--source HOST:ROOT] [--staging DIR] [--to BOX] [--dry-run]

Pulls ONLY the captures the manifest references (each `.wav` with its `.json` sidecar — the ~100 files a
campaign plays, not the 97 GB population they were cut from) into --staging in the manifest's own layout
(`<out|out4>/<site>/<file>`), verifies them against the manifest with qrm_scenario_select.verify (md5s
printed), and with --to copies the staged tree into `<meta.root>` on BOX (additive: files already staged
there for an earlier cut stay, since past results cite their md5s). After the copy the box's md5s are
compared with the staged ones, so a verified exit 0 means the box holds exactly what the manifest plays.

Source of record (2026-10-23): myxa's mirror of the Mac corpus, byte-verified against the Mac; it holds
site B's four-week IQ, which dev never mirrored. The Mac stays a second copy, not the staging source: it
is a laptop. Dev holds no corpus — stage per campaign and delete the staging dir when the campaign closes.
"""
import argparse, hashlib, json, os, subprocess, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qrm_scenario_select import verify  # noqa: E402

SOURCE = "myxa:/mnt/overflow2/spinkham_overflow2/backup/qrm-campaign-2026-09/mac/qrm-carrier"


def referenced(manifest):
    """Relative paths (dir/file.wav and its .json) the manifest's env blocks play, de-duplicated, sorted."""
    m = json.load(open(manifest))
    rel = set()
    for s in m["scenarios"].values():
        for e in (s.get("ab") or []) + (s.get("ba") or []):
            rel.add(f"{e['dir']}/{e['file']}.wav")
            rel.add(f"{e['dir']}/{e['file']}.json")
    return m, sorted(rel)


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, dry):
    print("+", " ".join(cmd))
    if dry:
        return 0
    return subprocess.call(cmd)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("manifest")
    ap.add_argument("--source", default=SOURCE, help=f"rsync source root holding <out|out4>/<site>/ (default {SOURCE})")
    ap.add_argument("--staging", default="~/qrm-replay-staging")
    ap.add_argument("--to", metavar="BOX", help="ssh host to receive the staged tree at the manifest's meta.root")
    ap.add_argument("--dry-run", action="store_true", help="print the rsync commands, copy nothing")
    a = ap.parse_args()

    man, rel = referenced(a.manifest)
    staging = os.path.expanduser(a.staging)
    os.makedirs(staging, exist_ok=True)
    listing = os.path.join(staging, ".files-from")
    with open(listing, "w") as f:
        f.write("\n".join(rel) + "\n")
    print(f"{len(rel) // 2} captures referenced by {a.manifest} (root {man['meta']['root']})")

    rc = run(["rsync", "-a", "--files-from=" + listing, a.source.rstrip("/") + "/", staging + "/"], a.dry_run)
    if rc:
        sys.exit(f"rsync from {a.source} failed rc={rc}")
    if a.dry_run:
        return
    if verify(staging, a.manifest, [], want_md5=True):
        sys.exit("staging is INCOMPLETE — not pushing")
    sums = {r: md5(os.path.join(staging, r)) for r in rel if r.endswith(".wav")}

    if a.to:
        root = man["meta"]["root"]
        dest = root[2:] if root.startswith("~/") else root  # rsync's remote path is relative to $HOME
        rc = run(["rsync", "-a", "--files-from=" + listing, staging + "/", f"{a.to}:{dest}/"], False)
        if rc:
            sys.exit(f"rsync to {a.to} failed rc={rc}")
        remote = subprocess.run(["ssh", a.to, f"cd {dest} && md5sum " + " ".join(r for r in rel if r.endswith('.wav'))],
                                capture_output=True, text=True)
        if remote.returncode:
            sys.exit(f"remote md5sum failed: {remote.stderr.strip()}")
        bad = [l for l in remote.stdout.splitlines() if sums.get(l.split()[1]) != l.split()[0]]
        print(f"{a.to}:{dest}: {len(sums) - len(bad)}/{len(sums)} md5 match")
        if bad:
            sys.exit("MISMATCH on the box:\n" + "\n".join(bad))


if __name__ == "__main__":
    main()
