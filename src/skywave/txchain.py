"""Which transmit chain a run uses: the one rule, for every reader.

SIM_TX_CHAIN names a chain: `legacy` or `rig`. Since RIG_GEN 9 a run that names
none gets `rig`, the order of a real SSB transmitter (TX filter -> ALC -> PA on
the RF envelope), with two exceptions that keep `legacy`:

  * an FM-port run (SIM_FM_PORT = micspk | data9600). `rig` is the SSB
    power-amplifier chain; the FM port replaces the TX filter slot with its own
    audio path, and the simulator refuses the two together.
  * a compliance run (SIM_COMPLIANCE). The App E reference channel has no radio
    filters, and the simulator refuses `rig` there too.

So an FM campaign and an App E gate run are the same instrument they were
before generation 9, with nothing to add to their environment.

A SIM_TX_CHAIN that is present but empty names no chain: the rule above applies.
A named chain always wins, including `rig` beside the FM port or compliance,
which the simulator then refuses by name.

Four places must agree on this, or the runner would calibrate (or demand a gain
file for) a chain the simulator does not run: channel_sim (after it has applied
a SIM_PROFILE with setdefault), sweep_runner.resolved_tx_chain, and
ChannelConfig.from_env all call resolve_tx_chain; hfchan, which has neither an
FM port nor a compliance mode, uses DEFAULT_TX_CHAIN.

No imports beyond the standard library, and none of those at import time: the
simulator imports this before it reads any setting.
"""

TX_CHAINS = ("legacy", "rig")
DEFAULT_TX_CHAIN = "rig"
# the truthy spellings of SIM_COMPLIANCE, as channel_sim reads them
_COMPLIANCE_ON = ("1", "true", "milstd")


def fm_port_on(env):
    """True when `env` selects an FM port profile (SIM_FM_PORT set and not off)."""
    return (env.get("SIM_FM_PORT", "off").strip().lower() or "off") != "off"


def compliance_on(env):
    """True when `env` selects the App E reference channel (SIM_COMPLIANCE)."""
    return env.get("SIM_COMPLIANCE", "").strip().lower() in _COMPLIANCE_ON


def chain_is_named(env):
    """True when SIM_TX_CHAIN in `env` names a chain (present and not empty)."""
    return bool(env.get("SIM_TX_CHAIN", "").strip())


def default_tx_chain(env):
    """The chain for a run that names none: rig, or legacy for an FM-port or a
    compliance run."""
    if fm_port_on(env) or compliance_on(env):
        return "legacy"
    return DEFAULT_TX_CHAIN


def resolve_tx_chain(env):
    """The chain `env` selects, lowercased: SIM_TX_CHAIN when it names one, else
    default_tx_chain(env). An unknown name is returned as written, for the
    caller to refuse by name."""
    return env.get("SIM_TX_CHAIN", "").strip().lower() or default_tx_chain(env)
