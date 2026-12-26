# Gaps

What Sigint doesn't cover yet, and the questions still open. Gaps that span pieces are on the
[Ops OS gaps](https://areed145.github.io/relay/ops-os/gaps/) page.

## In Ops OS

Alerts travel on Relay with Lattice ids, and assets come from Lattice ([Sigint in Ops OS](../explanation/ops-os.md)). What is
left:

- **Not yet a standard piece:** no `/metrics` and no single service class behind its API, MCP server and command line ([relay#83](https://github.com/areed145/relay/issues/83)).
- **The MCP server over HTTP lets anyone change a monitor** ([#89](https://github.com/areed145/sigint/issues/89)).

## Open issues

The features. Bugs are in [the issue list](https://github.com/areed145/sigint/issues).

- [#19](https://github.com/areed145/sigint/issues/19) Onboarding: show discovery and mapping findings, and save an
  onboarding report.
- [#20](https://github.com/areed145/sigint/issues/20) An ongoing suggestions queue: re-check monitors and mappings,
  and suggest changes with evidence.
- [#21](https://github.com/areed145/sigint/issues/21) Stuck-sensor check: fit the flatline duration per tag (a frozen
  gauge was missed in the live demo).
- [#22](https://github.com/areed145/sigint/issues/22) Suggest AF attribute to template role mappings from names and
  behavior.

## Before it runs unattended

What Sigint still needs before it can run unattended for a site, roughly in priority order.

**Getting data in and running on time**

1. **Scheduled runner with historian sources.** *Done:* `sigint serve --source` reads PI Web API, ADX or dropped
   files with a per-asset cursor, overlap for late data, retries and catch-up
   ([Scheduled runs](../explanation/assets.md#scheduled-runs-against-a-historian)), inside the service process, so
   one deployment serves the API, runs the schedule and, with `--ui`, serves the diagnostics UI.
2. **Registry over REST and MCP.** *Done over REST:* `/ops` on `sigint serve` lists, shows, approves, pauses and
   removes assets, onboards as a background job, labels events, tunes and tests sinks
   ([Scripts and CI](../reference/cli.md#scripts-and-ci)); the console uses the same calls with
   `sigint --connect`. Still to do: the same as MCP tools, so agents can use them.
3. **Monitor the monitors.** *Partly done:* every run is logged and stale assets are reported (the console's Runs and Assets tabs, and the diagnostics UI).
   In Ops OS, Relay notices when
   Sigint stops and Dispatch pages a person, and an alarm can say that a sensor went silent. Still to do: send an alert through the sinks when a run
   is missed or a monitor keeps failing.

**Forwarding results to other services**

4. **One incident per asset.** Group alerts from an asset's monitors into one incident that lists them, so the
   receiving service gets one ticket for a bad day on a compressor, not five.
5. **Reliable delivery.** *Done for Relay:* alerts wait in an outbox and carry a stable id, and triage in Dispatch comes back as
   a label. For the other sinks, still to do: a stable incident id and dedupe key, a documented payload schema, retries with an outbox so
   nothing is lost while a receiver is down, and routing by site, asset group or team. Acknowledging and assigning
   happen in the receiving service; a callback can feed its outcome back as a label for threshold tuning.
6. **Event and score history.** Monitors keep only a short tail. Diagnosing an alert needs a store of events,
   deliveries and downsampled scores (a time-series table in SQLite or Postgres, or the
   historian).

**Running safely at scale**

7. **Shared locks.** *Done:* a runner claims each asset on the shared store before it runs it
   ([Live runs](../explanation/live-runs.md)). On a file store, two can still take over a lapsed claim
   ([#114](https://github.com/areed145/sigint/issues/114)).
8. **Background jobs.** Onboarding a site and refitting take minutes. Run them as jobs with progress, not inside a
   request.
9. **Sign-in.** *Partly done:* `SIGINT_ACCESS` gives each agent and service a token and names the provider people sign in
   with. The console still opens with the one API key.
10. **Operations.** Prometheus `/metrics` (run time, rows, lag, failures per asset) and structured logs. `/readyz` is
    there, but doesn't check the state store ([#110](https://github.com/areed145/sigint/issues/110)).

**Keeping models right**

11. **Shadow mode.** New or refitted monitors score silently for a burn-in period before they can alert.
12. **Versioned configs and rollback.** Keep each fitted version of a monitor, with who changed what, and roll back.
13. **Drift-driven refits.** Turn drift reports into refit suggestions in the review queue.
14. **Registry as code.** Export and import the registry as YAML so changes can be reviewed in git.

**Found while building onboarding**

15. **Gradient-boosting proxies.** *Fixed:* the pump curve, heat exchanger dP and separator level-valve monitors use
    a gradient-boosting proxy whose fitted model couldn't be saved in the pickle-free state format, so those
    monitors failed to fit. The state format now saves these models.
16. **Template matching from names is a guess.** It is right when tag names use the role names. With an AF hierarchy,
    the AF template is used instead. A station header with suction, discharge and flow can look like a pump, which is
    why name-only matches under 80 % go to review.

## Open questions

- Which modules move from beta to stable next, and what field data would show it? See
  [Module stability](../reference/stability.md).
