# Sigint

## Guiding principle

Sigint owns behavior over time (what's normal, what changed, why, and what comes next), and nothing about
what things are or what anyone does about it.

Before adding a capability, place it with the test in `docs/how-it-works/boundary.md`:
measurements belong to the historian, identity and relationships to the asset/identity layer, decisions and
actions downstream. Sigint may infer relationships from behavior only as evidence or suggestions, and may write
back only its own outputs, never measurements or setpoints.

## Ops OS

Sigint is one of the seven pieces of Ops OS: Lattice (identity), Relay (messages), Sigint (behavior), Dispatch (work),
Helm (control), Seer (reasoning and lessons) and Conn (one screen). The pieces talk over HTTP, MCP and Relay, never by
importing each other's code. Lattice ids are the only keys they share.

The architecture, with the subjects each piece publishes and what is built or planned, is
https://areed145.github.io/relay/ops-os/ (source: `docs/ops-os.md` in the relay repo).
Keep it current when a link between pieces changes.

How every piece is built (repo layout, stack, APIs, messages, data, UI, security, observability, testing and
releases) is https://areed145.github.io/relay/conventions/ (source: `docs/conventions.md` in the relay repo). Follow
it in new code, fix a gap when you touch it, and change the page before changing a convention. Relay's
`tools/check_conventions.py` reports what each repo is missing.

Sigint's findings are what Dispatch turns into cases, Conn shows as alerts and Seer reasons over. They are meant to
travel on Relay as `sigint.<site>.alert.*` (planned, not built yet; today they leave through sinks). Lattice is to
hold the asset hierarchy Sigint reads (today PI AF or a CSV). Sigint never changes equipment: a setpoint change is a
Helm request that a person or Dispatch makes.

Keep the "Part of Ops OS" section in `README.md` and `docs/index.md` the same in all seven repos, apart from which row
is this one.
