# Roadmap

Sigint's own work is tracked in [its issues](https://github.com/areed145/sigint/issues). Its share of Ops OS is
tracked in Relay's milestones, with the issues labeled `sigint`; the
[Ops OS roadmap](https://areed145.github.io/relay/ops-os/roadmap/) has the order of every phase.

## Where things stand

Version 0.1, used on real data. The detection core is stable and gated by public benchmarks in CI; most of the rest is
beta ([Module stability](../reference/stability.md)). The scheduled runner reads PI Web API, ADX or dropped files;
the registry is served over REST at `/ops`; the console takes an empty state all the way to live monitoring. Alerts
leave through sinks (Relay, Teams, Slack, a file share, webhooks, Kafka, MQTT, PI). Sigint is on at the lake house, where it
watches the house's alarms and sends its alerts through Relay.

## Sigint in Ops OS

Built: alerts on Relay with Lattice ids ([relay#10](https://github.com/areed145/relay/issues/10)), `correlation` ([relay#12](https://github.com/areed145/relay/issues/12)), assets from Lattice
([relay#78](https://github.com/areed145/relay/issues/78)), alarm records ([relay#47](https://github.com/areed145/relay/issues/47)), operating modes ([relay#48](https://github.com/areed145/relay/issues/48)), alarms over several things
([relay#197](https://github.com/areed145/relay/issues/197)), and alarms made, tried and changed in Conn ([relay#200](https://github.com/areed145/relay/issues/200)).

Next:

1. **The first ten home alarms** ([relay#65](https://github.com/areed145/relay/issues/65)), each with a response and a tested path to a phone.
2. **Shelving an alert** for a while, with Dispatch ([relay#54](https://github.com/areed145/relay/issues/54)).
3. **A standard Ops OS piece** ([relay#83](https://github.com/areed145/relay/issues/83)).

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
