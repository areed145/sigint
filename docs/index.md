<div class="hero" markdown>

<p class="hero-eyebrow"><a href="#ops-os">Part of Ops OS</a></p>

![Sigint logo](assets/logo/logo.svg){ .hero-logo }

# Sigint

<p class="hero-tag">What's normal, what changed, why, and what comes next.</p>

</div>

<div class="principle" markdown>

**Sigint owns behavior over time: what's normal, what changed, why, and what comes next.** **It owns nothing about
what things are or what anyone does about it.**

[The guiding principle and the boundary](explanation/scope.md)

</div>

Sigint watches process data from PI and ADX (Fusion Data Hub, Fabric Eventhouse) and tells operations what is
going wrong, where, and how long until it matters. It goes beyond alarm set points: it learns what normal looks like
for each asset, finds the cause behind a pile of alarms, and forecasts when a developing problem will hit a limit.

It runs as a **Python library**, a **REST service** that other apps call, and an **MCP server** that agents use.
All three give the same answers.

<div class="grid cards" markdown>

-   :material-engine-outline: **Compressors and rotating equipment**

    ---

    Valve leaks, bearing wear, misfires, fouling, efficiency loss and remaining life, without alarming on normal
    load changes.

    [Three-stage compressor](how-to/use-cases/10-three-stage-compressor.md) ·
    [Equipment health](how-to/use-cases/20-equipment-health.md)

-   :material-oil: **Wells and production**

    ---

    Decline-aware monitoring, gas lift and ESP problems, allocation QC, virtual well tests and automatic deferment
    accounting.

    [Gas-lift field](how-to/use-cases/12-gas-lift-field.md) · [Deferment](how-to/use-cases/27-deferment.md)

-   :material-pipe: **Flow assurance and pipelines**

    ---

    Hydrates, slugging, liquid loading, choke erosion, leaks located along the line, and line-pack balances.

    [Flow assurance](how-to/use-cases/21-flow-assurance.md) · [Leak detection](how-to/use-cases/22-leak-detection.md)

-   :material-factory: **Facilities and control**

    ---

    Balance of plant across facilities, APC limits, control-loop health, coordinated set-point moves and soft
    sensors.

    [Multi-facility](how-to/use-cases/17-multi-facility.md) · [Column and loops](how-to/use-cases/16-column-unit.md)

-   :material-bell-alert-outline: **Alarms, data quality and emissions**

    ---

    Alarm flood root finding, AF metadata QC, non-routine flaring, unlit flares, venting and methane estimates.

    [Alarm floods](how-to/use-cases/23-alarm-floods.md) · [Metadata QC](how-to/use-cases/19-metadata-qc.md)

-   :material-console: **Run it**

    ---

    Install, point it at a CSV or a PI/ADX source, and get a first monitor running in a few minutes.

    [Getting started](tutorials/index.md) · [Command line](reference/cli.md)

</div>

## From tags to answers

```mermaid
flowchart LR
  subgraph Sources
    PI[PI Web API]
    ADX[ADX / Fabric Eventhouse<br/>Fusion Data Hub]
    F[CSV / Parquet]
  end
  Sources --> Q[Clean and align<br/>PI states, gaps,<br/>irregular polls]
  Q --> D[Discover the process<br/>running state, units,<br/>key tags, loops]
  D --> M[Monitors per asset<br/>templates, physics,<br/>detectors]
  M --> E[Events<br/>score, contributing tags]
  E --> R[Root-cause hints<br/>and forecasts]
  R --> O[Operators, apps,<br/>agents]
  M <--> S[(State<br/>SQLite / Redis)]
```

1. **Clean and align.** PI system states become gaps, irregular polls are resampled time-weighted, and stuck or
   dead tags are found before they fool a model.
2. **Discover.** It works out when the asset is running, what units tags are in, which tags matter most and how the
   control loops respond. Check the AF mapping at the same time with [metadata QC](how-to/use-cases/19-metadata-qc.md).
3. **Monitor.** Each asset gets monitors from a template (compressor, ESP, pump, pipeline and others) or from
   discovery. They learn normal, then score only new data on each run.
4. **Explain.** An event comes with the tags that moved first, the template signature it matches, and a forecast of
   time to the next limit.

## How well does it work?

Every use case runs on a simulated asset with known faults, so each page shows a scorecard: what was injected, what
was found, how fast, and what was flagged that shouldn't have been. Across the examples, recall of injected faults
is 100% with a small number of false events, and planned changes (set-point moves, workovers, shutdowns) are not
alarmed. These are simulations; expect to tune thresholds per site.

!!! note "Who this is for"
    Operations and surveillance engineers who want fewer, better alerts; automation and data teams who need a
    service to call; and anyone building agents that monitor assets on their own.

## Part of Ops OS { #ops-os }

Sigint is one of the seven pieces of **Ops OS**, a small operating system of services where each piece owns one
question:

| Piece | Owns |
|---|---|
| [Lattice](https://areed145.github.io/lattice/) | What things exist, which records are the same thing, and how they connect |
| [Relay](https://areed145.github.io/relay/) | Getting a message from whoever said it to whoever cares, reliably |
| **Sigint** (this one) | What's normal, what changed, why, and what comes next |
| [Dispatch](https://areed145.github.io/dispatch/) | Who does what about it, and by when |
| [Helm](https://areed145.github.io/helm/) | Changing the world safely, with approvals, interlocks, limits and a record of every command |
| [Seer](https://areed145.github.io/seer/) | Reasoning over the other pieces, and memory of lessons |
| [Conn](https://areed145.github.io/conn/) | One screen over all of it |

The pieces talk over HTTP, MCP and Relay, never by importing each other's code. Lattice ids are the only keys they
share.

How they work together, with one alert followed end to end: [Ops OS architecture](https://areed145.github.io/relay/ops-os/).

Sigint's findings are what Dispatch turns into cases, Conn shows as alerts and Seer reasons over. They are meant to
travel on Relay as `sigint.<site>.alert.*` (planned, not built yet; today they leave through sinks). Lattice is to
hold the asset hierarchy Sigint reads (today PI AF or a CSV). Sigint never changes equipment: a setpoint change is a
Helm request that a person or Dispatch makes.
