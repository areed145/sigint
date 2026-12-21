# Building the screens

!!! warning "Plan, partly built"
    This is how the [proposed screens](proposed-screens.md) will be built. A first, read-only step ships today:
    `sigint serve --ui` serves the console's panels (home, alerts and one event explained, health, assets, runs) as
    server-rendered pages at `/ui`, with no JavaScript (see
    [the diagnostics UI](../reference/console.md#headless-the-diagnostics-ui)). The interactive screens below,
    with HTMX, uPlot and approve or pause actions, are still to build. Until then, actions happen in the console.

## What the UI is for

The UI is a **diagnostics and admin console**, not where people watch the plant. Alerts, incidents and health scores
are forwarded to other services (webhooks, Kafka, MQTT, PI, a CMMS or a chat channel) through the alert sinks, and
people act on them there. The console is where an engineer goes to see what is being monitored, why something fired
or didn't, approve newly found assets, and fix a mapping. That keeps it small: few users, no need for real-time
push on every page, and no alert workflow of its own.

## Approach

The UI is part of the service, not a separate app. The FastAPI process that serves the REST API (and runs beside the
FastMCP server) also serves the screens:

- **Jinja2 templates** render each page on the server from the same functions the API calls, not over HTTP.
- **HTMX** swaps fragments in place: open an asset, approve it, refresh a table. A manual or slow polled refresh is
  enough for a diagnostics console; server-sent events can come later if a page needs them.
- **Alpine.js** handles small client state: tabs, the light and dark toggle, confirm dialogs.
- **uPlot** draws trends. It is about 50 kB and stays fast on months of 1-minute data. ECharts is the fallback if a
  chart type uPlot lacks is needed.

The JavaScript files and CSS ship inside the package, so there is no Node, no build step and no CDN. It installs as
`pip install "sigint[ui]"` (adds Jinja2) and mounts at `/ui`, behind the same `SIGINT_API_KEY` as the API until
proper sign-in exists. `sigint serve` serves API and UI together.

```mermaid
flowchart LR
  B[Browser] -- HTML, HTMX swaps, SSE --> UI["/ui routes<br>Jinja2"]
  B -. JSON .-> API["/api routes<br>REST"]
  A[Agents] --> MCP[FastMCP]
  UI --> CORE[sigint.service.core<br>+ AssetRegistry]
  API --> CORE
  MCP --> CORE
  CORE --> S[(Redis or SQLite:<br>monitor state, registry)]
```

```text
src/sigint/ui/
  __init__.py          mount(app): routes, templates, static files
  routes.py            pages and fragments (HTMX), SSE stream
  templates/
    base.html          shell: header, nav, site picker, theme
    components/        one macro file per component below
    pages/             health, alerts, assets, asset, data_quality, monitors, deferment
  static/
    sigint.css         the tokens and components (light and dark)
    htmx.min.js  alpine.min.js  uplot.min.js  uplot.css  sigint.js
```

## Components

Every screen is built from these. Each is a Jinja macro with the CSS in `sigint.css`. The tokens are the site's:
Grafana dark grays and the cyan accent in dark, warm whites and blue in light, DM Sans and DM Mono.

| Component | What it shows | Used on | Data |
|---|---|---|---|
| **App shell** | Logo, nav, site and time pill, theme toggle | All | – |
| **Page header** | Title, one-line explanation, "proposed / data from" note | All | – |
| **KPI card** | Label, big number (optionally `x/y`), sub-line, tone | All | Page summary |
| **Group card** | Name, score with bar, roll-up note | Health | `/entities/health` rollups |
| **Status chip** | Dot plus word: active, review, paused, fitted, error, grade, severity | All | Record field |
| **Template badge** | Template name or "generic" | Assets, asset | Registry |
| **Data table** | Sortable, filterable rows; selected row; number columns in mono; empty and loading states. Sorting and paging are HTMX requests, so large registries stay server-side | All | Any list |
| **Sparkline** | Inline 24-day trend in a table cell (inline SVG, no JS) | Health, assets | Stored daily scores |
| **Trend chart** | uPlot chart with the alert band, threshold line, event shading and maintenance windows; zoom and pan | Alert, asset, monitor | Monitor scores and events |
| **Review card** | Asset, reason, evidence line, Approve / Open / Set template | Assets | Registry `reasons`, QC issue |
| **Monitor inventory** | Monitor, source, detector, kind, inputs, threshold, status, events | Asset, monitors | `Asset.monitors`, last run |
| **Method card** | Method, what it gives, ready or "needs …" | Asset | `Asset.methods` |
| **QC issue row** | Element, attribute, check, severity, evidence, suggestion, confidence, Apply / Review | Data quality, asset | `/metadata/qc` |
| **Reason list** | "Why this alert", checks to make, what moved first | Alert | Diagnosis findings |
| **Forecast tile** | Limit, ETA with band, status | Health, alert | `/forecast` |
| **Action bar** | Primary and secondary buttons; destructive ones confirm first | All | POST endpoints |
| **Label buttons** | Confirm, Not a problem, Maintenance window | Alert | `/monitors/{id}/labels`, `/maintenance` |
| **Toast** | Result of an action, with undo where possible | All | Action response |
| **Delivery log** | What was forwarded where, when, and whether the receiver accepted it | Asset, alert | Sink delivery records |
| **Job progress** | Onboarding or refit running in the background, with a log | Assets | Job status |

## Pages

| Page | Status | Main components | Needs from the back end |
|---|---|---|---|
| Asset health | [Mockup](proposed-screens.md#asset-health-board) | KPI cards, group cards, data table, sparklines | `/entities/health`; a score history store for sparklines |
| Alert detail | [Mockup](proposed-screens.md#alert-detail) | Trend chart, reason list, forecast tile, label buttons | An event and alert store to read back from |
| Asset registry | [Mockup](proposed-screens.md#asset-registry) | KPI cards, data table, review cards, monitor inventory, method cards | `/assets` endpoints (the registry exists; the REST routes don't yet) |
| Data-quality onboarding | [Mockup](proposed-screens.md#data-quality-onboarding) | KPI cards, QC issue rows, action bar | `/metadata/qc`; an "apply fix" that edits the registry |
| Monitors | Not drawn | Data table, trend chart, drift report | `/monitors`, `/monitors/{id}/drift`; run history |
| Deferment | Not drawn | Pareto chart, timeline, recode box | `/production/deferment` |

Build order, for a diagnostics console: shell and components first, then the asset registry (its data exists today),
monitors (why did this fire, or not), data quality, alert detail. The health board and deferment matter less here,
because those views will usually live in the services the results are forwarded to.

## Gaps before production

What Sigint still needs before it can run unattended for a site is on the [Gaps](gaps.md) page.
