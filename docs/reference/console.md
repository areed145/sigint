# The console

`sigint` opens the keyboard console, Sigint's only interactive interface. It answers the day-to-day questions in one
screen: what fired and why, is the runner keeping up, would a different threshold be quieter, how does the process
hang together, and do the alerts reach anyone. It also takes an empty state all the way to live monitoring.

It runs in the terminal and over SSH, with no server or browser, [in the browser](#in-the-browser) from a running
`sigint serve`, or from your laptop against that server with `sigint --url URL` ([Remote](cli.md#remote-the-console-on-a-server)). Install it with
`pip install 'sigint-ops[tui]'` (built on [Textual](https://textual.textualize.io)). The other way to run Sigint is
[headless](cli.md#headless), with an optional [diagnostics UI](#headless-the-diagnostics-ui) in the browser.

| Where | Question it answers |
|---|---|
| [`1` Home](#home) | How is the site doing, and what needs attention? |
| [`2` Alerts](#alerts-what-fired-and-why) | What fired, where and when? What did the tags do, and which moved first? |
| [`t` `f` `k` on an alert](#tell-sigint-what-was-real) | This one was real, a false alarm, or expected: remember that |
| [`3` Assets](#assets) | Which assets are stale or failing? What is monitored, how, and is each asset approved? |
| [`4` Runs](#runs-is-the-runner-keeping-up) | Is the scheduler on time? What did each run read, find and fail on? Do alerts reach Teams, Slack or the bus? |
| [`x` Explore](#explore-charts-profile-discovery-and-tuning) | What do the tags look like? How does the process hang together? Which threshold? |
| [`n` and `p`](#starting-from-nothing) | Onboard assets, then start the scheduler |

## In the browser

`sigint serve` serves this same console at `/`, on its own port, so `http://<host>:8000/` opens it on a computer or a
phone with nothing to install. It needs the `tui` extra on the server, which the Docker image has. The diagnostics UI
stays at `/ui`, and `/web` goes there.

- **Signing in.** With `SIGINT_API_KEY` set, a browser is asked for it once and remembers it for 30 days, in a cookie
  that opens the console and nothing else. `--no-console-sign-in` opens it without asking: anyone who can reach the
  port can then onboard, label, tune and remove assets in it.
- **A link to a tab** is the address with its name, such as `http://<host>:8000/#alerts`. Old tab names still work:
  `#health` opens Assets, `#sinks` opens Runs and `#detectors` opens Home.
- **On a phone,** tap a tab, a row or a key, swipe to scroll, and use the row of keys below the screen. The lists show
  fewer columns; the rest is in the detail below them.

Each open page is one process on the server, at most `--consoles` of them. It works like `sigint --url`, so the server
runs its own scheduler and `p` doesn't start one. The page uses `GET` and `POST /terminal/session` to sign in and the
WebSocket `/terminal/ws` for the screen; neither is an API for other programs.

![The console's Assets tab in a phone's browser](../assets/screens/console-phone.png){ width="320" }

The screenshots are real runs on the simulated ESP pad, scheduled every 6 hours for three weeks. One well's feed
went quiet the day before and one well's reads failed in the last run, so there is something to show.

## Home

It opens on the `sigint` banner for a moment (any key skips it; `--no-splash` turns it off), then on **Home**. It
starts with **Needs a look**, worst first: a scheduler that fails or is late, open alerts, assets that can't be read, have
no new data or wait for approval. A click or tap on a line opens the tab that has its rows. Below are the site at a glance
(assets, runner, health, events) and the latest events.

The status line says how many things need a look, or on another tab how many events are listed, and what the scheduler
does. When nothing can be read it says why. The footer has only the keys that do something on this tab, to the row you are
on; `?` shows them all. `[` and `]` go to the tab before and after. A column with nothing in any row isn't shown.

![The console: home](../assets/cli/console-home.svg)

## One project at a time

One Sigint can watch several projects, such as two homes and an oilfield: each is a namespace in Lattice and the sites whose things are in
it. Then a line at the top of Home, Alerts and Assets says which one is shown, and `N`, or a tap on its name, picks another or all of them. The console
opens on this Sigint's own project each time. While another is shown, the line also says how many alerts are open in the others, and a tap goes there.
It leaves out a project whose site's setup says `exercise: true`, because nothing there is real. Runs are of the one scheduler, for every project.

An asset is in the project whose namespace it was read from. One that didn't come from Lattice is in this Sigint's own.

## Where events come from

Every scheduled run, from the console's scheduler or from `sigint serve --source`, keeps each monitor's events in an
**event log** beside the registry, at the same state URL. An event still flagged at the end of a run stays **open**,
and the next run extends it, so a fault that spans two runs is one event. Each record has the asset, the monitor,
start and end, peak score, threshold, severity and the asset's tags. When a monitor or its asset is removed, the next run
closes its open events with the reason `monitor_removed`, or `retired` when its asset or its sensor was retired in Lattice.

The event log holds Sigint's findings only. Who was paged, who acknowledged and what ticket was raised belong to
the systems downstream (see [The boundary](../explanation/scope.md)). Sinks hand each opened, escalated and closed
event to them.

## Alerts: what fired and why

![The console: alerts](../assets/cli/console-alerts.svg)

The **Alerts** tab lists events on top, newest first, with their short id, severity, how long each lasted, and its
peak against the threshold. `o` shows only open events and `s` cycles the minimum severity (any, warning, critical).

Moving the cursor charts and explains the highlighted event below. The console reads the asset's data around the
event (from the file it was onboarded from, `--file` or `--source`) and re-scores it with the monitor's saved model,
in the background, so the list stays responsive. It doesn't change the model. `e` or `enter` jumps into the
explanation.

- **The charts** show the tags that moved most, with the event window shaded, and the monitor's score below with its
  threshold.
- **What moved** lists each input's peak and mean deviation from its own pre-event baseline, in robust standard
  deviations (σ), largest first. `first past 3σ` says when the tag first went past 3σ, relative to the start of the
  event. A tag that moved before the event started (in red) is often the cause; later movers are often effects.
- **Score breakdown** is the detector's own split of the score across its inputs, for detectors that report one
  (PCA, Mahalanobis, proxy models).
- **Matching fault signatures** come from the asset template, with the field checks that would confirm each.
- **Similar past events** compares this event's deviation pattern with earlier events on the same asset (and the
  same monitor elsewhere), so a repeat of something already diagnosed stands out. Their labels show how those ended.

### Tell Sigint what was real

`t` marks the highlighted event real, `f` a false alarm, `k` expected (a planned workover, a known wash), and `u`
clears the label. A label is feedback on Sigint's judgment, not an acknowledgement. It goes on the event and on the
monitor that raised it, where [Explore's Tune tab](#tune) and `Monitor.tune_threshold()` use it to keep real events
above the threshold and false alarms below it.

## Assets

![The console: assets](../assets/cli/console-assets.svg)

**Assets** has a row for each asset, the ones with a problem at the top: how it is, whether it is approved, when its data
ends, its open events and those of the last 24 hours, its fitted monitors, its template and its last run.

The **health** column says `ok`, `stale` (no data for 6 h), `read failing` (the last read raised), `run failing` (an
unexpected error stopped the asset's last run), `monitor errors`, `waiting for data` or `paused`. It shows the same
whether the scheduler runs in this console or in a headless `sigint serve` writing to the same state.

Below the list are the highlighted asset's health and the error if its last read or run failed, a sparkline per tag over
its recent data, its monitors with their detectors and thresholds, the methods that apply to it, and its discovery and
mapping-QC notes.

| Key | Does |
|---|---|
| `a` | Approve the asset: it becomes active and the scheduler runs it |
| `z` | Pause it: the scheduler skips it |
| `delete` | Remove it and its monitors' state, after a `y` to confirm (its events stay in the log) |
| `x` | [Explore](#explore-charts-profile-discovery-and-tuning) it |

## Runs: is the runner keeping up

![The console: runs](../assets/cli/console-runs.svg)

**Runs** has three parts:

- **The scheduler:** whether runs are on time against their cadence and, when it is late, how many it has missed. Below it
  are the time each recent run took and the events each one found.
- **The sinks:** where events are forwarded.
- **The run log:** when each scheduled run started, how long it took, how many assets it ran, the rows it read, the events
  it found, and which assets were stale or failed.

### Check that alerts arrive

Sinks come from `--sink` (repeatable), `--sinks FILE` or `SIGINT_SINKS`. On this tab, `T` sends
one test alert (`detection: test`, `severity: info`, so receivers can filter it) through each sink and reports delivery, the
time it took and the error. Webhook paths carry their secret, so they are cut from the screen.

| URL | Sink |
|---|---|
| `log` | The `sigint.alerts` logger |
| `jsonl:alerts.jsonl` | One JSON line per alert, appended to a file |
| `https://…` | Webhook, the alert as JSON |
| `teams+https://…`, `slack+https://…` | Webhook in Microsoft Teams or Slack format |
| `mqtt://host:1883/topic`, `kafka://host:9092/topic` | Message buses (`pip install 'sigint-ops[streams]'`) |

`--sinks sinks.yaml` reads a list (`sinks: [{name: ops-teams, url: "teams+https://…"}]`). The same URLs go to
`sigint serve --sink` for a headless deployment.

## Explore: charts, profile, discovery and tuning

`x` opens **Explore** for the highlighted asset (on the Assets or Alerts tab) or, with nothing highlighted, for the
`--file` the console was started with. It reads the data once and has four tabs; `esc` goes back.

### Chart

![Explore: chart](../assets/cli/explore-chart.svg)

Every tag is charted in braille dots, eight per character, with what a detector flagged drawn on top: flagged points
in red, event windows shaded with a red strip under the plot. Long histories are reduced to the chart's width with a
min/max envelope, so a one-sample spike in months of 1-minute data still shows; gaps show as gaps.

| Key | Does |
|---|---|
| `m` | Layout: one chart per tag, overview, overlay, heatmap, histogram |
| `c` | The anomaly score under each chart, with its threshold dotted in amber |
| `d` | The detector that marks anomalies: `robust_z`, `ewma`, `pca`, `mahalanobis`, `isolation_forest`, `matrix_profile` (each fitted on the first 30%) |
| `w` | Time window: everything, the last 7 days, 3 days, 1 day, 6 hours |

![Explore: chart with scores](../assets/cli/explore-scores.svg)

The **overview** is one row per tag with a sparkline over the shared range, flagged buckets in red, and the flagged
share and event count of each tag.

![Explore: overview](../assets/cli/explore-overview.svg)

The **overlay** puts the tags on one chart, each z-scored so tags in different units share an axis. Use it to see
which tags moved together.

![Explore: overlay](../assets/cli/explore-overlay.svg)

The **heatmap** shows the shape of a normal day. Each row is a day and each column a slice of the day, with two days
per text row. Cells that hold a flagged point use the red scale, so a repeating daily pattern and the days it broke
stand out together.

![Explore: heatmap](../assets/cli/explore-heatmap.svg)

The **histogram** shows the value distribution, with the flagged part of each bin in red at the end of its bar and
the median marked with ▸.

![Explore: histogram](../assets/cli/explore-hist.svg)

From Python, the same renderer is `sigint.view.render(df, result)`, and the chart pieces (`line_chart`, `sparkline`,
`heatmap`, `histogram`) are in `sigint.termplot`.

### Profile

![Explore: profile](../assets/cli/explore-profile.svg)

The profile finds the problems that would otherwise show up as false alerts: tags sampled at different rates, long
gaps, frozen values and unit outliers. Amber cells flag irregular sampling, gaps, and tags that are more than 20%
missing or flat. The strongest correlations and a suggested detector follow the table.

### Discover

![Explore: discover](../assets/cli/explore-discover.svg)

**Discover** runs [process discovery](../how-to/use-cases/16-column-unit.md) on the data and draws what it finds (here on the
simulated distillation column):

- **Units** is the correlation matrix, ordered by the groups of tags that move together: green moves the same way,
  blue the opposite way.
- **Lead / lag** lists the strongest links, with those where one tag moves first at the top. The bar shows how far
  ahead it moves.
- **Control loops** lists each loop's PV, SP and OP with a first-order-plus-dead-time model of the OP → PV response.
  Amber fits are only indicative (closed loop, little excitation). The first loops are charted with PV against SP
  and the output below.
- **Key variables** ranks the tags that best explain the rest.

These relationships are inferred from behaviour. They are evidence for whoever owns the asset model, not changes to
it.

### Tune

![Explore: tune](../assets/cli/explore-tune.svg)

For an asset, **Tune** re-scores its history with a registered monitor's fitted model and replays a range of
thresholds. For each one it shows how many alerts it would have raised in total and per day, and the share of time in
alarm. When events are labelled, it also counts how many real ones it catches and how many labelled false alarms it
raises. It suggests the lowest threshold that catches every real event, raises no false alarms and stays under one
alert a day. Without labels, it suggests the lowest threshold under that rate. The chart shows the score over the
history, with the suggested and current thresholds dotted.

`n` moves to the asset's next monitor and `a` saves the suggested threshold on it. A threshold is Sigint's own
setting; nothing on the plant changes. On a plain `--file`, Tune back-tests the detector instead (fitted on the first
30%, swept on the rest), and `n` moves to the next detector.

## All the keys

![The console: keys](../assets/cli/console-help.svg)

| Key | Does |
|---|---|
| `1` … `4` | Home, Alerts, Assets, Runs |
| `↑` `↓` `PgUp` `PgDn` | Move in the list |
| `enter` | Jump to the detail pane (`esc` or `tab` to come back) |
| `t` `f` `k` `u` | Label the highlighted event real, false alarm or expected, or clear the label |
| `o`, `s`, `e` | Only open events; minimum severity; jump to the explanation |
| `a`, `z`, `delete` | Approve, pause or remove the highlighted asset |
| `T` | On Runs, send a test alert through every sink |
| `x` | Explore the highlighted asset or the `--file` |
| `n` | Onboard assets: source, review, fit |
| `p` | Start or stop the scheduler inside the console |
| `0` | Go to another piece of Ops OS, once `OPS_OS_LINKS` [says where they are](https://areed145.github.io/relay/reference/console/#going-to-another-piece) |
| `r` | Refresh now |
| `?` | The keys |
| `q` | Quit |

## Starting from nothing

The console can take an empty state all the way to live monitoring. Press `n` to onboard:

![Onboarding in the console: source](../assets/cli/live-onboard-source.svg)

1. **Source.** A PI Web API or ADX URL, a file or a folder; the AF database to read the hierarchy from
   (`\\server\database`, PI Web API) or a hierarchy CSV (element, attribute, tag[, template]; optional for an ADX
   AF table or tags named `ASSET.attribute`); and how much history to learn from.
2. **Review.** Every asset found, with the template it matched or "discovered" when none fits, its mapping-QC
   issues and what discovery made of it (tag kinds, loops, running condition). `space` leaves an asset out; `t`
   cycles its template through the other templates that fit and "discovered". Nothing is fitted or saved yet.
3. **Fit.** The ticked assets are fitted and registered, then `p` asks for a source and cadence and starts the
   scheduler.

![Onboarding in the console: review the plan](../assets/cli/live-onboard-review-roles.svg)

![Onboarding in the console: fitted](../assets/cli/live-onboard-fit.svg)

![Starting the scheduler](../assets/cli/live-schedule.svg)

The scheduler runs inside the console and stops when you quit; the status line shows it. For production, run
`sigint serve --source …` as a service and open the console on it with `sigint --connect URL` to watch, label and
tune. Onboarding with `--connect` runs on the server, so the source and AF paths are the server's.

`examples/32_live_feed.py` makes a live ESP pad to try this on, behind a simulated PI Web API with an AF database,
and injects faults a few minutes in. [Live from PI, set up in the console](../tutorials/live-from-pi.md) walks
through it.

```bash
python examples/32_live_feed.py setup live/
python examples/32_live_feed.py serve live/      # PI Web API at http://127.0.0.1:8440/piwebapi
sigint --state sqlite:///live/state.db          # n: source pi+http://127.0.0.1:8440/piwebapi, AF \\SIGINT-AF\Demo
```

## Headless: the diagnostics UI

`sigint serve --ui` serves a small, read-only window onto a headless Sigint at `/ui`, for checking on it from a
browser. It shows the same panels as the console, drawn on the server, so it needs no JavaScript, no build step and
nothing beyond the service extra. Pages refresh themselves every minute (health every 30 seconds), and the header
says whether the scheduler in that process is running.

![Diagnostics UI: home](../assets/screens/ui-home.png)

**Alerts** lists events with the same strip and table as the console (`?open=true`, `?severity=warning`,
`?asset=ID` filter it), and each event opens on its chart and explanation:

![Diagnostics UI: alerts](../assets/screens/ui-alerts.png)

![Diagnostics UI: one event](../assets/screens/ui-event.png)

**Health** is the scheduler and every asset's lag, **Assets** the registry (each asset opens on its detail) and **Runs** the
run log.

![Diagnostics UI: health](../assets/screens/ui-health.png)

![Diagnostics UI: assets](../assets/screens/ui-assets.png)

Nothing in the UI writes. Labelling, onboarding and tuning happen in the console; acting on alerts happens
downstream, where the sinks forward them. With `SIGINT_API_KEY` set, a page asks for the key once and keeps it in a cookie.
The key is not taken in an address, because addresses end up in logs.

The console reads data and writes only Sigint's own state: labels, asset status, thresholds, and the assets and
monitors it onboards. The console, the UI and the [`/ops` API](cli.md#scripts-and-ci) all go through one operations
layer, `sigint.ops.Ops`, so they show the same thing. From Python, `Ops(url).view("health")` returns any panel as a
rich renderable, and every view is also a function in `sigint.panels`, so it prints in a notebook with
`console.print(...)`.
