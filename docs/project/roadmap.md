# Roadmap

Sigint's own work is tracked in [its issues](https://github.com/areed145/sigint/issues). Its share of Ops OS is
tracked in Relay's milestones, with the issues labeled `sigint`; the
[Ops OS roadmap](https://areed145.github.io/relay/ops-os/roadmap/) has the order of every phase.

## Where things stand

Version 0.1, used on real data. The detection core is stable and gated by public benchmarks in CI; most of the rest is
beta ([Module stability](../reference/stability.md)). The scheduled runner reads PI Web API, ADX or dropped files;
the registry is served over REST at `/ops`; the console takes an empty state all the way to live monitoring. Alerts
leave through sinks (Teams, Slack, a file share, webhooks, Kafka, MQTT, PI).

## Sigint in Ops OS

1. **Publish alerts on Relay** ([relay#10](https://github.com/areed145/relay/issues/10), phase 2) as
   `sigint.<site>.alert.*`, such as `alert.opened` and `alert.closed`, with Lattice ids in the envelope.
2. **Pass `correlation` along** ([relay#12](https://github.com/areed145/relay/issues/12)), so an alert, its case and
   any command tie together.
3. **Read the asset hierarchy from Lattice,** instead of PI AF or a CSV.

## Next in Sigint

1. **Onboarding findings** ([#19](https://github.com/areed145/sigint/issues/19)): show discovery and mapping findings
   in the console, and save an onboarding report.
2. **Better mappings** ([#22](https://github.com/areed145/sigint/issues/22)): suggest AF attribute to template role
   mappings from names and behavior.
3. **Stuck sensors** ([#21](https://github.com/areed145/sigint/issues/21)): fit the flatline duration per tag.
4. **A suggestions queue** ([#20](https://github.com/areed145/sigint/issues/20)): re-check monitors and mappings, and
   suggest changes with evidence.
5. **Running unattended:** the registry as MCP tools, alerts when a run is missed, one incident per asset, reliable
   delivery and the rest of [the list](gaps.md#before-it-runs-unattended).
6. **The screens:** the [proposed monitoring screens](proposed-screens.md), built as described in
   [Building the screens](building-the-screens.md).
