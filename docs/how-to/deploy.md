# Deployment

Sigint runs one of two ways: the [console](../reference/console.md) (`sigint`) for people, or headless
(`sigint serve`) as a service. A deployment is headless; engineers open the console on it with
`sigint --connect https://host:8000` (or against the same state store) to onboard, label and tune, and scripts use
[`sigint ops <action>`](../reference/cli.md#scripts-and-ci) or its `/ops` JSON API.

## Headless service

```bash
sigint serve --source "pi+https://pi.example.com/piwebapi?auth=kerberos" --every 15min --sink "teams+https://…" --ui
docker compose up --build        # the same in a container, on :8000 with Redis state
```

One process serves the REST API and, with `--source`, runs the scheduler: every 15 minutes to 6 hours it reads every
active asset's tags since its own cursor from PI Web API, ADX or a drop folder, feeds them to its monitors and
forwards events to the sinks ([Scheduled runs](../explanation/assets.md#scheduled-runs-against-a-historian)). `--ui` adds the
read-only [diagnostics UI](../reference/console.md#headless-the-diagnostics-ui) at `/ui`, and
`/health/scheduler` reports whether the scheduler is running. A run that fails as a whole, such as
while the state store is locked or away, is tried again at the next slot, so Sigint recovers by itself. After two in a
row `/health` and `/healthz` answer 503 until a run succeeds, and the image's `HEALTHCHECK` marks the container
unhealthy: nothing is being watched, so have something tell you. Docker alone doesn't restart an unhealthy container
(`restart:` acts only when the process exits). While the scheduler runs but no asset can be read, such as when the
historian is away, `/readyz` answers 503 after two runs in a row and `/healthz` stays 200 with `"ok": false`, since a
restart wouldn't help. Point whatever pages you at `/readyz`: it is 503 in both cases. Leave `--source` off for an
API-only instance. These routes ask for no key, so they name only the kind of error, such as `OperationalError`: the whole
text is in the log and, with the key, in `GET /ops/scheduler`. For cron instead of a long-running process, `sigint serve --source … --once` makes one pass, prints a
JSON report and exits non-zero if an asset failed.

From Python, use `sigint.runner.Runner` (`run_once()` from cron, `loop()` as a process), or `Monitor.process` /
`AssetMonitor.process` directly. State goes in Redis or SQLite.

| Variable | Meaning |
|---|---|
| `SIGINT_STATE_URL` | `sqlite:///path.db`, `redis://host:6379/0`, `file:///dir` or `memory://` |
| `SIGINT_API_KEY` | if set, every request needs an `X-API-Key` header, and the console at `/` asks a browser for it once |
| `SIGINT_ACCESS` | a file with the agents and services that have a token of their own, and the provider people sign in with; see [Know who is calling](sign-in.md) |
| `SIGINT_CONSOLE_SIGN_IN` | `false`: the console at `/` opens without asking for the key, for a network where everyone may use it |
| `SIGINT_CONSOLE`, `SIGINT_CONSOLES` | `false` turns the console at `/` off; how many can be open at once (8) |
| `ANTHROPIC_API_KEY` | optional, enables `narrate()` root-cause summaries |
| `DOSSIER_URL`, `DOSSIER_TOKEN` | where Dossier is, for [the limits that documents give](../explanation/ops-os.md#limits-that-documents-give) |
| `SIGINT_HISTORIANS` | a file with [other historians](connect-data-sources.md#a-historian-of-its-own-for-a-site) than `--source`, for the sites whose setup names one |
| `SIGINT_SINKS` | comma-separated sink URLs, used when `--sink` is not given |
| `SIGINT_CONNECT` | for the console: the server to drive, as `--connect` |

Monitors are locked per series id, so concurrent requests for different assets run in parallel. Scale out
horizontally with Redis as the shared store.

## How many instances

One shared instance per site or network: the service and MCP server over one Redis store, holding every asset and
use case. Split only for separate owners or data access, very different cadence, or to limit the blast radius. See
[Assets and onboarding](../explanation/assets.md#one-instance-or-many).

## MCP server for agents

```bash
sigint mcp                                          # stdio
sigint mcp --transport streamable-http --port 8001  # remote agents
claude mcp add sigint -- sigint mcp
```

Over HTTP it takes `SIGINT_API_KEY` and `SIGINT_ACCESS` as `sigint serve` does, so give it the same ones. A request without a good
token is answered 401, and an agent with a token of its own can read events, alarms and monitors, and analyze, but not change a monitor. With neither set, whoever reaches the port can
change any monitor, and the log says so when `--host` isn't this machine. See [Know who is calling](sign-in.md).

```bash
claude mcp add --transport http sigint http://<server>:8001/mcp --header "Authorization: Bearer $SEER_SIGINT_TOKEN"
```

To read the alerts and alarms that `sigint serve` has, give it the same `SIGINT_STATE_URL` and `SIGINT_ALARMS`, and to say why an alert
fired, the same `--source`:

```bash
sigint mcp --source "pi+https://<server>/piwebapi?auth=kerberos"
```

## Sizing

* **Hundreds of tags.** Multivariate fits take seconds on one core.
* **Incremental runs.** Work is proportional to new rows plus lookback.
* **Discovery.** `discover()` on 50–130 tags and about 20k rows takes tens of seconds. Run it when onboarding an
  asset, not on every cycle.
