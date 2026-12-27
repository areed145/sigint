# Alerts and hand-off

Detectors score every sample. People and systems want **alerts**: one notification when something starts, an update
if it gets worse, and one when it clears. The AlertManager does that per source, with a quiet period so a flickering
condition doesn't spam.

```mermaid
stateDiagram-v2
  [*] --> Quiet
  Quiet --> Open: score above threshold
  Open --> Escalated: severity rises (info → warning → critical)
  Escalated --> Escalated: worse again
  Open --> Closing: below threshold
  Escalated --> Closing: below threshold
  Closing --> Open: flags again within the quiet period
  Closing --> Quiet: quiet for clear_after (default 15 min)
```

Severity comes from the peak score relative to the threshold: under 2× is info, 2–4× warning, 4× or more critical.

## What an alert carries

| Field | Meaning |
|---|---|
| `asset` | Asset or series id, for example `PAD-3/ESP-07` |
| `detection` | What found it: `anomaly`, `forecast`, `drift`, `data_quality` or `limit`, or the monitor's name |
| `source`, `kind` | What `asset` (with its monitor) and `detection` were called. Still sent, until nothing reads them |
| `transition` | `open`, `escalate` or `close` |
| `severity` | `info`, `warning`, `critical`, the scale `sigint.alert.*` carries on Relay (events kept with the old `low`, `medium`, `high` still read) |
| `start`, `end` | When it started and, on close, when it ended |
| `peak_score`, `threshold` | How far past normal it went |
| `message` | One line for a person |
| `details` | Top contributing tags, matched signature, forecast time to limit |

## Where alerts go

| Sink | Use it for |
|---|---|
| `LogSink`, `JSONLSink` | Logs and files any platform can ingest |
| `WebhookSink` | Generic JSON, Microsoft Teams or Slack |
| `KafkaSink`, `MQTTSink` | Message buses |
| `PIWriteSink` | Scores and alert state written back to PI tags, so PI Vision shows them |
| `CallbackSink` | Any Python function, for example to start an agent |
| `RelaySink` (`relay+nats://hub:4222?site=lake`) | Ops OS: alerts on Relay as `sigint.<site>.alert.*`, through an outbox, with triage labels coming back. See [Sigint in Ops OS](ops-os.md) |

Outside Python, sinks are URLs (`teams+https://…`, `jsonl:alerts.jsonl`, `mqtt://host/topic`…): pass them to
`sigint serve --sink` (or the console's `--sink`) to forward every event the scheduled monitors open, escalate or
close, and check them with `T` on the console's Runs tab. See
[The console](../reference/console.md#check-that-alerts-arrive).

## The event log and labels

Scheduled runs keep every event in an event log beside the registry. The console's Alerts tab lists it and explains
the highlighted event, and `t` / `f` / `k` record whether it was real, a false alarm or expected. The label also goes
to the monitor, where threshold tuning uses it. Sigint keeps no acknowledgement, assignee or ticket state: those
belong to the system the sinks hand alerts to.

An event survives a state store that fails partway through a run, such as a locked database. What a monitor found is
saved in the same write as the monitor's own state, so points that count as scored always have their event with them.
It leaves there once the event log has it, and only then do the sinks hear of it. If any of that fails, the next run
does it first, also after a restart. A limit that `holds` and a silent sensor are judged again from what the asset
last knew instead, so after such a failure one of those can be sent twice.

An excursion that starts within an hour of the last one's end belongs to the same event. If that event had closed and
the new excursion is still going, the event opens again under the same id, and the sinks get another `open`.

!!! tip "Write results next to the data"
    With ADX or Fabric, write scores and events back to an Eventhouse table. Dashboards, Activator rules and agents
    can then query them beside the raw tags.
