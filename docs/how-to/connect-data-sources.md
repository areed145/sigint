# Data sources

## PI Web API

```python
from sigint.connectors import PIWebAPIClient
pi = PIWebAPIClient("https://pi.example.com/piwebapi", auth="kerberos")   # or basic / ntlm
df = pi.recorded_frame([r"\\PISRV\COMP101.SUCT_P", r"\\PISRV\COMP101.DISCH_P"], start="*-7d", end="*")
for batch in pi.poll(paths, every=60):          # simple live loop
    monitor.process(batch)
```

Recorded data is irregular (exception and compression). Pipelines resample it time-weighted, so a value
holds until the next one. PI system states such as "I/O Timeout" and "Shutdown" become NaN.

### The AF hierarchy

The client reads AF too: asset server → database → element tree → attributes, returned as the table onboarding
takes.

```python
h = pi.af_hierarchy(r"\\AFSRV\Permian")                       # a database
h = pi.af_hierarchy(r"\\AFSRV\Permian\North Field\Pad A")     # or an element and everything under it
h.columns   # element, template, attribute, tag, path
```

| Column | From |
|---|---|
| `element` | The element's name; its path below the root when names repeat |
| `template` | The AF element template, a hint for choosing a Sigint template |
| `attribute` | The attribute's name |
| `tag` | The PI point (`\\DATASERVER\TAG`) when the data reference is a resolved PI Point; otherwise the attribute's path (`...\Element|Attribute`), which reads through AF |
| `path` | The element's full AF path |

Attributes without a data reference (static values) are left out. With a source URL, give the database as `af`:
`pi+https://pi.example.com/piwebapi?auth=kerberos&af=\\AFSRV\Permian`, or type it in the AF field of
the console's onboarding screen.

### A simulator

`sigint.connectors.pi_sim.PISimulator` is a small PI Web API (AF plus a data archive) built from a frame and a
hierarchy, for demos and tests. See [Live from PI, set up in the console](../tutorials/live-from-pi.md#the-simulator).

### Recording a real server for tests

The simulator behaves the way we think PI behaves. To test against what a real server actually sends, record a
*cassette* once and replay it in tests:

```bash
python -m sigint.connectors.pi_replay record --url https://pi.example.com/piwebapi --auth kerberos \
    --tag '\\PISRV\COMP101.SUCT_P' --tag '\\PISRV\COMP101.DISCH_P' --since 2d --out site.jsonl
```

```python
from sigint.connectors.pi_replay import ReplaySession
pi = PIWebAPIClient("https://pi.recorded/piwebapi", session=ReplaySession("site.jsonl"))
```

A cassette keeps request paths and JSON bodies only, never headers, so no credentials; host names are replaced
unless `--keep-host` is given. Tag names and values are still your plant's data, so check one before committing it.
`tests/data/pi_quirks.jsonl` is a hand-written cassette of the documented quirks: system states such as
"I/O Timeout", `Good: false`, string values, digital state sets, fractional-second timestamps and a 207 response in
which one tag failed. Such a tag is listed in `frame.attrs["errors"]` rather than read as "no data", and a read in
which every tag failed raises. Times without an offset are sent as UTC (PI would read them as the server's local
time).

## ADX / Fabric Eventhouse (for example from Fusion Data Hub)

`KustoSource` reads time series and the AF hierarchy from KQL tables and writes scores and events back.
`KustoSchema` names the tables and columns. The defaults below are placeholders; set them to the Fusion
tables in your deployment.

```python
from sigint.connectors.kusto import KustoSchema, KustoSource
schema = KustoSchema(ts_table="TimeSeries", ts_time="Timestamp", ts_tag="TagName", ts_value="Value",
                     ts_quality="Quality", af_table="AssetHierarchy", af_element="ElementPath",
                     af_attribute="AttributeName", af_tag="TagName", af_template="TemplateName")
src = KustoSource("https://<eventhouse>.kusto.fabric.microsoft.com", "<database>", schema, auth="managed_identity")

h = src.hierarchy(root=r"\\AF\Permian\Facility A")                 # element, attribute, tag, template
df = src.binned(h["tag"].unique(), start="2026-12-01", end="2026-12-08", interval="1m")
monitors = src.asset_monitors({"Compressor": {"template": "compressor",
                                              "roles": {"Suction Pressure": "suction_p", ...}}})
```

Recommended pattern:

* **Push the heavy lifting into KQL.** Bin and summarise in the database (`binned`) rather than pulling raw rows.
* **Run incrementally.** Use a scheduled job (Fabric notebook, Azure Function or container) that runs every N
  minutes. It reads `latest()` or a short window and calls `Monitor.process`. State lives in Redis or SQLite on a
  mounted volume.
* **Write results back.** Store scores and events in an Eventhouse table (`write`), so dashboards, Activator rules
  and agents query them next to the raw data.
* **QC the hierarchy first.** Run `qc_mapping(df, h)` once per asset group, before building monitors from AF.
  Fix what it finds in AF, not in code.

## InfluxDB 2 (the home historian)

Relay's `influxdb` bridge writes each Home Assistant reading as a point with the field `value` and the tags `site`
and `ref`. Read it back with

```bash
export SIGINT_INFLUX_TOKEN=...       # a read token for the bucket
sigint serve --source "influx+http://influxdb:8086?org=home&bucket=readings"
```

A tag names one series as `<site>/<ref>` (`lake/sensor.chest_freezer_temperature`), as Lattice's `ha_entity`
identifier spells it, so assets read from Lattice (see [Sigint in Ops OS](../explanation/ops-os.md)) find their data
with no mapping.

## A historian of its own for a site

A second field, or a site that is only an exercise, often has its readings somewhere else. Name the other historians in a file, and
keep `--source` for everything that isn't in one of them:

```yaml
# historians.yaml, given with --historians or SIGINT_HISTORIANS
historians:
  fields: {url: "influx+http://fields-db:8086?org=fields&bucket=readings", token_env: FIELDS_INFLUX_TOKEN}
  lab: {url: "file:///data/lab"}
```

`token_env` names the variable that holds an InfluxDB token. Without it none is sent: `SIGINT_INFLUX_TOKEN` is only for `--source`. Then the
site's setup says which one it is, with `"historian": "fields"` ([Sigint in Ops OS](../explanation/ops-os.md)). A setup that names one the file
doesn't have is refused.

Each historian has a scheduler of its own. One that is slow or away keeps its own sites waiting and no others, so `/readyz` stays 200, and
`GET /readyz?historian=fields` answers 503 after two runs in a row in which nothing in it could be read. Point what watches that site at it.
An alarm that joins conditions at several sites is read from all of them, and waits for the slowest.

## Files

`connectors.files.read_timeseries` reads CSV and Parquet, in wide or long (timestamp, tag, value) layout.
