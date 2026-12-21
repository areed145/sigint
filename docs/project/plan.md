# Plan

## Goal

Sigint owns behavior over time: what's normal, what changed, why, and what comes next. It reads measurements from the
historian and context from the asset model, and writes findings. It owns nothing about what things are or what
anyone does about it.

**Done when**, in Ops OS, a Sigint alert shows in Relay's console with the right entity ids and one alert runs end to
end in the stack test ([phase 2](https://github.com/areed145/relay/milestone/2) of the Ops OS roadmap), so Dispatch
can open a case from it. On its own, Sigint is done for a site when it can run unattended: on time, with alerts that
reach someone, and monitors that stay right (see [Gaps](gaps.md#before-it-runs-unattended)).

## Decisions already made

- **Guiding principle:** behavior over time only. Measurements belong to the historian, identity and relationships
  to the asset and identity layer, decisions and actions downstream. See [The boundary](../explanation/scope.md).
- **Write back only its own outputs,** never measurements or setpoints. A setpoint change is a Helm request that a
  person or Dispatch makes.
- **Relationships only as evidence or suggestions.** Sigint may infer them from behavior, but Lattice owns them.
- **One library, three front doors.** The REST service, the MCP server and the command line wrap the same core, and
  the console and `/ops` share one operations layer, so they always agree.
- **The console is the interactive interface;** the service is headless, with an optional read-only diagnostics UI.
- **Stability tiers** (stable, beta, experimental) say how far to trust each module, and benchmarks gate changes in
  CI.
