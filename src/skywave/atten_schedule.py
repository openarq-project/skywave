"""SIM_ATTEN_SCHEDULE's text form, parsed.

In a module of its own, with no settings read at import, because two readers
need it: channel_sim (which reads its whole configuration from the environment
when imported, and refuses some configurations) and sweep_runner (which builds a
row in ITS process, whose environment is the shell's, not the cell's). The
runner must never import channel_sim to get at a helper: it would be judged by
the simulator's rules against the wrong environment.
"""


def parse_atten_schedule(text):
    """`"<db>:<seconds>,..."` -> [(db, seconds), ...]; the last entry's seconds may be
    0 (= hold). Raises ValueError on a malformed token so the caller can exit 2 with
    the offending text (a silent default would make a wrongness arm quietly static)."""
    segs = []
    for tok in text.split(","):
        db, _, secs = tok.strip().partition(":")
        if not db.strip():
            raise ValueError(f"empty segment in SIM_ATTEN_SCHEDULE {text!r}")
        segs.append((float(db), float(secs) if secs.strip() else 0.0))
    if any(sec < 0 for _, sec in segs):
        raise ValueError(f"negative segment length in SIM_ATTEN_SCHEDULE {text!r}")
    return segs
