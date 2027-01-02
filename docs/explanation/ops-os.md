# Sigint in Ops OS

Sigint is the behavior piece of Ops OS. In Release 1 (the thin loop at home) three links are built:

```mermaid
flowchart LR
  L[Lattice<br/>what the freezer is] -- assets and tags --> S[Sigint]
  H[(InfluxDB<br/>readings Relay wrote)] -- influx+http source --> S
  S -- sigint.site.alert.* --> R[Relay]
  R --> D[Dispatch<br/>triage case]
  D -- work.site.case.triaged --> R
  R -- label true, false or consequential --> S
```

## Assets from Lattice

Lattice owns what things are; Sigint owns how they behave. A YAML file names the Lattice entities Sigint watches and
their limits (`SIGINT_LATTICE_ASSETS`, or `sigint serve --lattice-assets`):

```yaml
lattice: {url: http://lattice:8095, namespace: home, token_env: LATTICE_TOKEN}
tag_scheme: ha_entity              # the identifier that names a series in the historian
refresh: 1h
assets:
  - entity: ha_device=lake/d0f1e2a3b4c5d6e7f8091a2b3c4d5e6f
    id: lake-chest-freezer
    limits:
      temperature: {high: -10, on_delay: 10min}
```

For each one Sigint looks the reference up, reads the entities that are `part_of` it and takes each one's
`tag_scheme` identifier as a tag, named by its device class. Each limit becomes a `limits:<role>` range monitor that
needs no history: it opens an event once the value has been outside for `on_delay`, and closes it when the value is
back. The asset keeps its Lattice id, and every alert it raises carries it in `entities`.

An entry in `assets` names what it watches in one of three ways:

| Key | What Sigint watches |
|---|---|
| `entity` | One Lattice entity, and the tags that are `part_of` it |
| `place` | A room or area. For each limit, the one sensor there with that role |
| `select` | Every entity of a `kind`, narrowed by relations. `id` is a pattern, such as `"{name}"` |

```yaml
role_attribute: device_class       # the Lattice attribute that names a tag's role
assets:
  - place: ha_area=lake/bedroom
    id: lake-bedroom
    limits:
      temperature: {low: 60, on_delay: 15min}
  - select: {kind: well, lift_gas_from: af_element=northfield/GLC}
    id: "{name}"
    limits:
      casing_p: {low: 920, on_delay: 30min}
```

A `place` keeps its asset, its Lattice id and its history when its sensor is swapped. Its sensor is the one Lattice says
`measures` it, else the one `located_in` it, itself or through the device it is part of. Sigint doesn't guess between
two: it keeps the one it reads already, or puts the asset in review and names them. Settle it in Lattice with a
`measures` relation, or with `where: {<attribute>: <value>}` on the entry. A `select` follows the register: a new well
is watched at the next sync, and one that no longer fits is paused. An entity with an entry of its own is left to it.

The sync is idempotent. A change in the asset's tags or in the limits refits its monitors; an entity that is gone is
paused, never deleted. `sigint ops lattice-sync` runs it once and prints what changed; `sigint serve` runs it at start
and every `refresh`, and `/health/scheduler` shows the last result. With Relay on, it also runs within seconds of a thing being retired
in Lattice, or coming back (`lattice.*.entity.*`), and within a minute or so of anything new there while an asset misses what it watched. An asset
whose id Lattice never had is an error and stays watched: that is a Lattice that was rebuilt, or restored from before.

When a limit or forecast is removed, or its role loses its tag, while its alert is open, the next run closes the alert.
The `sigint.<site>.alert.closed` message says `reason: monitor_removed` instead of `cleared`: nothing watches for the
problem any more, which doesn't mean it went away. The same happens to the alerts of an asset that leaves Lattice or the
config, which is paused. When Lattice retired the asset itself, the reason is `retired`. A place that stays while its sensor is retired goes to
review: its limits close with `retired` too, or with `monitor_removed` if the sensor is still in Lattice but not there, and a `silent_after` still says that nothing is read there. If it comes back with the problem still there, the alert opens again. An asset that a person
paused keeps its alerts open, and stays paused until a person resumes it: a sync takes in its new tags and limits, but
doesn't start it again.

An asset with a tag missing for one of its limits goes to review, and Sigint keeps watching the limits that still have
theirs. It is active again at the first sync that finds the tag.

## A site's setup over the API

A running Sigint takes a site's assets and alarm records over its API, with no file to place and no restart:

```bash
curl -X PUT http://sigint:8000/ops/setups/lake -H "X-API-Key: $SIGINT_API_KEY" \
  -H "Content-Type: application/json" -d @lake.json
```

```json
{"namespace": "home",
 "assets": [{"entity": "ha_device=lake/d0f1e2a3", "id": "lake-chest-freezer",
             "limits": {"temperature": {"high": -10, "on_delay": "10min"}}}],
 "records": [{"id": "freezer-warm", "match": {"monitor": "limits:temperature"}, "consequence_level": "major",
              "response": "Check the door is shut and the freezer has power", "respond_within": "2h"}]}
```

`assets` and `records` have the shapes of the two files on this page. Sigint checks the whole setup, keeps it in its
state store, reads the assets from Lattice at once and answers with what became of each; `warnings` says what is still
missing, such as a limit with no tag. `?dry_run=true` checks the setup and changes nothing.

- **A site has one setup, and sending it replaces the last one whole.** An asset left out is paused, never deleted.
  Sending the same setup twice changes nothing, so a script can send it every time.
- **The files keep working.** An asset id or a record id belongs to the files or to one site; a second claim is refused.
  To move an asset from the file to a setup, take it out of the file and restart first. An asset you onboarded yourself is
  never taken over.
- **A change waits for a run in progress**, up to 20 seconds. If an asset is still being run, a warning says so, and it is
  changed at the next sync, or when you send the setup again.
- **Nothing is paused while Lattice can't be read.** Sigint tries again after a minute, then two, then
  four, up to `refresh`. An asset that Lattice moves from
  one site's `select` to another's goes with it.
- **A setup's records judge only that site's own assets**, after the records file has had its say. The KPI targets stay
  in the records file.
- **Where Lattice is stays with the node**: the assets file's `lattice`, else `LATTICE_URL` and `LATTICE_TOKEN`. So does where Dossier is: `DOSSIER_URL` and
  `DOSSIER_TOKEN`.
- **Which historian its readings are in** is `historian`, one of those in the node's file
  ([a historian of its own](../how-to/connect-data-sources.md#a-historian-of-its-own-for-a-site)). Without it, that is `--source`.
- `DELETE /ops/setups/<site>` takes a setup away: its records go and its assets are paused with their history.

[Onboard a site](https://areed145.github.io/relay/how-to/onboard-a-site/) sends this along with what the other pieces
need.

## One alarm on its own

A setup suits a folder in Git. A person changing one alarm on a phone shouldn't have to send the whole site, so Sigint
also takes one alarm at a time:

```bash
curl -X PUT http://sigint:8000/ops/alarms/front-door-open -H "X-API-Key: $SIGINT_API_KEY" \
  -H "Content-Type: application/json" -d @front-door-open.json
```

```json
{"entity": "ha_entity=lake/binary_sensor.front_door", "role": "door",
 "limit": {"high": 0.5, "on_delay": "10min", "holds": true},
 "summary": "The front door has been open for 10 minutes",
 "consequence": "The heat gets out", "response": "Close it, or ask who is there",
 "respond_within": "30min", "consequence_level": "major"}
```

It watches one reading (`role`) of an `entity` or a `place`, and exactly one thing is wrong with it:

| Field | It goes off when |
|---|---|
| `limit` | the value is below `low` or above `high` for `on_delay` |
| `silent_after` | the sensor has sent nothing for that long |
| `forecast` | its trend is on course to pass `low` or `high` within `horizon` |
| `conditions` | several limits, on different things if need be, are met together: see [below](#several-conditions-in-one-alarm) |

A `limit` here holds unless it says `"holds": false`: the last reading stands until the next one. A room that goes cold and then
stays at exactly 56 says so once, and is still cold 15 minutes later. So a sensor that dies past its limit keeps the alert open
until it reports again. In the assets file and in a setup a limit holds only when it says `holds: true`.

Two things wrong are two alarms, because what to do about a cold room isn't what to do about a dead sensor. The rest is
its alarm record; one with no `response` is an alert rather than an alarm.

- **A change names the version it changes**: `PUT /ops/alarms/<id>?version=3`. If someone changed it first, Sigint answers
  409 and keeps theirs. Without a version it only adds. Sending the same alarm again changes nothing.
- **Alarms are kept beside the setups.** Sending a site's setup, or taking it away, leaves them as they are.
- **Lattice has to have what it watches.** An unknown thing or role is refused with 422, and 502 means Lattice can't be
  read. Nothing is saved then. `?dry_run=true` makes the same checks and saves nothing.
- **Each has an asset of its own**, `alarm-<id>`, so changing one never disturbs another. Its record comes before the
  records file's.
- **An open alert goes on when you change the limit or the words.** When you change what the alarm watches, or it becomes an
  alarm where it was an alert, the open one closes with `reason: monitor_removed` and what is wrong now opens a new one.
- **It says who saved it last**, in `by`: the caller whose token it was, or the name a request with the shared key gives in
  `?by=`. An agent may only save and remove drafts. See [Know who is calling](../how-to/sign-in.md).
- `DELETE /ops/alarms/<id>?version=3` takes it away. Its history stays, and an open alert closes at the next run.
- `GET /ops/alarms` lists them with their versions and whether each is being watched. `tag` is the reading that one watches, null for
  several conditions, which each have their own. `GET /ops/site-alarms` has it too, and `readings` for several conditions, in order. A screen needs it to word a state: in Home
  Assistant a `lock.` that reads 1 is locked, and a `binary_sensor.` of the class `lock` that reads 1 is unlocked.

### Changing an alarm the site came with

Every limit, silence, forecast and set of joined conditions in the assets file or a setup is an alarm that can reach a person.
`GET /ops/site-alarms` lists them, and a person can change one without editing the file or sending the setup again:

```bash
curl -X PUT "http://sigint:8000/ops/site-alarms/lake-front-door:limits:door?version=0" -H "X-API-Key: $SIGINT_API_KEY" \
  -H 'Content-Type: application/json' -d '{"on_delay": "20min"}'      # or {"on": false}
```

- **What a change doesn't say stays the site's.** It can set `on`, `summary` (what a page starts with), and what that alarm has:
  `low`, `high` and `on_delay` of a limit, `silent_after` of a silence, `horizon` too of a forecast.
- **It is kept beside the setups**, so sending a setup again, or a restart, leaves it. `own` is what the site says now.
- **Off means it isn't watched.** An alert it has open closes at the next run with `reason: monitor_removed`.
- **It needs no Lattice**, and works at once. While a run has the asset, `pending` is true and it waits for the next one.
- A forecast without thresholds of its own follows its limit's, changed or not.
- `why` and `until` are kept with it. At `until` it is taken back by itself.
- `DELETE` with the version takes the change back. An agent can't change one, and a caller needs `may: [setup]`.

Its record is shared with every asset it matches, so its class, response and time to respond stay the site's. Monitors that
Sigint found by itself when it onboarded an asset aren't listed here: their asset can be paused.

### An alarm that takes two people to turn off

The quickest way around a protection is a setting. So a site can list the alarms that one person can't weaken, in its setup:

```json
{"second_person": {"alarms": ["gas-high", "lightning-*"], "longest": "24h"}}
```

The names are those of alarm records, or of alarms as `GET /ops/site-alarms` has them, with wildcards. The alarm records file (`SIGINT_ALARMS`) takes the
same under `second_person`, for every site. **Nothing is listed unless a site says so**, and then nothing changes: a house where one person looks after everything leaves it out.

For a listed alarm:

- **A change that weakens it waits.** That is turning it off, a limit that is further away, a longer `on_delay` or `silent_after`, or a shorter `horizon`
  than the site has. The answer is 202 with `waiting`, and the alarm stays as it was. A change that makes it stricter, or only changes its words, is made at once.
- **It needs `why`.** `until` says when the alarm comes back, and is as late as `longest` allows when left out.
- **Two people have to want it**: whoever asked, and somebody else who may set alarms up (`may: [setup]`), with
  `POST /ops/waiting-changes/<id>/agree`. An agent or a service can ask, and then two people have to agree. It lapses after 24 hours.
- **The alarm says so while it is weaker**: `weakened` has `how` (`off` or `looser`), `by`, `agreed_by`, `why` and `until`.
- **It comes back by itself** at the first run after `until`. Keeping it off for longer is agreed again. An alarm that
  was already off when it came on the list gets an end too, `longest` from then.
- **Whoever turned it off turns it on again.** Somebody else has to say `override` and `why`, and the message on Relay names the first person.

The ways around it are held to the same. A setup that leaves the alarm out, loosens it, gives it another record or takes it off the list waits for a second person, and
so does taking the setup away. That is also how a site changes such an alarm for good. An alarm made on its own can be listed by its id, and removing it waits. The asset
behind a listed alarm can't be paused or removed, and its monitors can't be tuned, by themselves (409).

It can't stop whoever can edit the files on the server or its state store. Without [sign-in](../how-to/sign-in.md), a request says who it is from and Sigint takes its
word for it, so one person could be two. It isolates nothing, and never replaces a site's own lockout/tagout or management of change.

On Relay, `sigint.<site>.alarm_change.asked`, `.agreed`, `.turned_down`, `.withdrawn` and `.lapsed` say what becomes of a change that waits, and
`sigint.<site>.alarm.weakened` and `.restored` what the alarm is now. Register the kinds again at the hub when you update.

### Limits that documents give

A drawing says that a tank alarms at 85 % and trips at 95 %, and Sigint alerts at 75 %. All three may be right, but somebody should see that
they differ. [Dossier](https://areed145.github.io/relay/ops-os/) reads the first two. With `DOSSIER_URL` set, and `DOSSIER_TOKEN` where it has a
token, `GET /ops/document-limits` lists each limit that a document gives, for the projects that this Sigint watches, with where the document
says it (`cite`) and what Sigint has on that side of the reading (`own`):

| `state` | Means |
|---|---|
| `differs` | Sigint watches this side of the reading at another value |
| `missing` | Sigint has no limit there |
| `same` | One of Sigint's is the same |
| `turned_down` | A person said no to this value |
| `drafted` | A person took it, and the alarm is a draft that nobody has finished |

**A document never sets an alarm by itself.** A person answers:

```bash
curl -X POST "http://sigint:8000/ops/document-limits/lim_0a1b2c3d4e5f6a7b/answer?by=sam" -H "X-API-Key: $SIGINT_API_KEY" \
  -H 'Content-Type: application/json' -d '{"take": false, "value": 95, "why": "The control system trips there"}'
```

- **Taking one changes the alarm that Sigint has**, as changing it by hand would, and leaves its other settings. With several on that side, `alarm`
  says which.
- **Where Sigint has none, taking makes a draft.** It has the limit, and still needs somebody to say what to do about it.
- **`value` is the one you saw.** When the document says another by now, the answer is refused with 409.
- **An answer holds for that value.** A new version of the drawing with another one is asked again, with the last answer still beside it.
- **Nothing is converted.** A limit in another unit than the tag's can only be turned down.
- An agent can read the list and not answer. A caller needs `may: [setup]`.

### Several conditions in one alarm

"The front door is open and it is freezing outside" is one alarm that needs two readings. `conditions` joins limits with
`all`, `any` and `not`:

```json
{"conditions": {"all": [
   {"entity": "ha_entity=lake/binary_sensor.front_door", "role": "door", "high": 0.5, "holds": true, "on_delay": "10min"},
   {"entity": "ha_entity=lake/sensor.outside", "role": "temperature", "low": 32},
   {"not": {"entity": "ha_entity=lake/switch.heat_tape", "role": "switch", "high": 0.5, "holds": true}}]},
 "summary": "The front door is open and it is freezing", "response": "Shut it", "respond_within": "30min"}
```

Each condition names an `entity` or a `place`, a `role`, and a `low` or a `high`. Each condition, and each `all`, `any` or
`not`, may have an `on_delay` of its own: it is true once it has been true for that long. Up to 12 conditions can be joined, 4
deep.

- **The alert is about one thing**: the alarm's own `entity` or `place`, or the first thing its conditions name. The alert's
  `conditions` list every condition with its value, and whether it was `true` and `met` when they were last seen to be met
  together. One under `not` is met when it is false.
- **Readings aren't lined up or averaged.** Each stands from when it was read until the next one of its own tag, and the
  alarm is judged at every moment that one changes. A late reading counts toward its condition's `on_delay` from when it was
  read, but time that was judged already isn't judged again.
- **A silent input neither opens an alert nor closes one.** A reading stands for `stale_after`, 2 hours when left out, and
  after that its condition is unknown. A tag that `holds` stands until it says otherwise, unless it has a `stale_after`.
  Unknown matters only when the rest doesn't settle it: a shut door closes the alert above whatever the thermometer says.
- **The alarm says when it can't tell**: `unsure: true`, with the silent input in `note`. Nobody is paged for that. Give a
  sensor that must not go silent an alarm of its own with `silent_after`.
- **An input that leaves Lattice is silent too.** The rest is still judged. The alarm is in `review` with the reason in `note`,
  and the health check counts an error. When it is the thing the alarm is about that leaves, the alarm is paused, as any is.
- **An alert can stay open because an input is silent.** With `any`, one condition that is no longer met doesn't clear the
  alert while another is unknown. It clears when that one is heard again and isn't met.
- **Changing a condition starts afresh.** The open alert closes with `reason: monitor_removed`, and if the new conditions are
  met it opens a new one. New words leave it open.

An asset in a site's setup or the assets file takes `conditions` too, in place of `limits` and `forecast`, and its records match
`monitor: conditions`. Changing them there leaves an open alert open if the new ones are met, as with a limit. An older
Sigint doesn't know them and watches nothing, so take these alarms away before going back to one. Register the kinds again at
the Relay hub when you update, since the alert carries a new field.

### Drafts and trials

An alarm is on as soon as it is saved, unless it says `stage`:

| `stage` | What it does |
|---|---|
| `draft` | Nothing. It is kept as it is, so it may be unfinished, and `note` says what it still needs. |
| `trial` | It runs on live readings, and nobody is told. `trial_until` says when the trial is over, in the next 31 days. |
| `on` | What an alarm does. The same as leaving `stage` out. |

- **A trial never reaches a sink.** Its events are kept with `sent: false`, so there is no message on Relay, no case and no
  page. `GET /ops/alarms` lists its `times`: when it would have gone off. The alarm KPIs leave it out.
- **It never turns itself on.** After `trial_until` it goes on quietly with `over: true` until a person sends the alarm
  without a `stage`, gives it a later `trial_until`, or takes it away.
- **Turning it on makes what is wrong now news.** The alarm gets a new asset, so an alert opens at the next run even if the
  trial had one open. A sensor that has been silent for days still counts from its last reading. A limit is judged on the
  last day of readings at first, so one with a longer `on_delay` waits for the rest of it.
- **An alarm that is on can't become a draft or a trial.** It would fall silent and nobody would see why. Pause it or take it
  away.
- **Before going back to an older Sigint, take drafts and trials away.** It doesn't know `stage`, and would send a trial's
  alerts.

### What a thing has to watch

An alarm names a reading by its role, so whoever makes one has to know which roles a thing has. `GET /ops/readings?entity=`
takes a Lattice reference or id and lists them:

```json
{"entity": "lt-538b57c98d", "name": "lake/Chest Freezer", "namespace": "home", "tag_scheme": "ha_entity",
 "role_attribute": "device_class", "site": "lake", "note": null, "readings": [
  {"role": "temperature", "tag": "lake/sensor.chest_freezer_temperature", "series": "lake/sensor.chest_freezer_temperature",
   "unit": "°F", "now": -4.5, "at": "2026-12-22T14:00:00+00:00", "low": -6.0, "high": -2.1, "steps": false}]}
```

An alarm on it is sent with the same `namespace`, `tag_scheme` and `role_attribute`. `series` is what to ask `GET /ops/history`
for. It differs from `tag` only at a site with a historian of its own whose tags in Lattice have no site in front. `low` and `high` are of the last day, and
null for a reading that said nothing in it. `steps` says that a reading without a unit was only 0 or 1 in what was read, as a
door is: its limit is `{"high": 0.5, "holds": true}`. That is a guess for a person to correct, since a count can sit at 0 all
day, and it is null when nothing was read. When the historian can't be read, `note` says why and the values are null.

### Chart a reading

`GET /ops/history?tag=lake/sensor.chest_freezer_temperature&since=1D` gives a screen what it needs to draw a reading, for up to
24 tags at a time (repeat `tag`), from an hour to 31 days back:

```json
{"since": "2026-12-25T14:00:00+00:00", "until": "2026-12-26T14:00:00+00:00", "note": null, "tags": [
  {"tag": "lake/sensor.chest_freezer_temperature", "unit": "°F", "now": -4.5, "at": "2026-12-26T13:58:00+00:00",
   "before": {"value": -4.2, "at": "2026-12-25T13:59:00+00:00"},
   "drawn": [["2026-12-25T14:00:00+00:00", -4.4, -4.1, -4.2]],
   "limits": [{"alarm": "freezer-warm", "kind": "limits", "low": null, "high": 15.0, "summary": "The freezer is warm", "held": null}]}]}
```

- `until=2026-12-20T09:00:00Z` ends it then, to look back at a time that is over. `now` and `at` are then the last reading of that time. The limits are always today's.
- `drawn` has the lowest, highest and last reading of each stretch of time, `points` stretches in all (300). A stretch with no reading
  isn't in it.
- `before` is the last reading from before that, however old, when the historian can say. A door that has been shut for a week is
  still shut, and `now` says so.
- `limits` are the thresholds of the alarms that are on. `kind` is `limits`, `forecast` (the trend is on course to pass it) or
  `conditions` (one part of an alarm that joins several). `held` names the operating mode that holds the alarm back now. A paused
  alarm, a draft and a trial have none here.
- Any tag in the historian can be asked for, by whoever may read `/ops`. At most 200 days of readings come at once, over all the
  tags: 24 tags for a week, or six for a month.
- When the historian can't be read, `note` says why and the limits still come.

### Show a thing

`GET /ops/things?entity=ha_area=lake/garage` gives a screen what it needs for a panel about a thing, for up to 24 things at a time
(repeat `entity`):

```json
{"at": "2026-12-26T16:00:00+00:00", "note": null, "things": [
  {"entity": "lt-01J...", "name": "Garage", "kind": "area", "note": null, "readings": [
    {"tag": "lake/sensor.freezer_temperature", "role": "temperature", "label": "Freezer Temperature", "unit": "°F",
     "entity": "lt-02K...", "thing": "Freezer", "now": 20.6, "at": "2026-12-26T16:00:00+00:00", "varied": true, "states": null,
     "watched": [{"by": "limits", "held": null}, {"by": "silent", "held": "away"}],
     "limits": [{"alarm": "freezer-warm", "kind": "limits", "low": null, "high": 15.0, "summary": "The freezer is warm", "held": null}],
     "alert": {"id": "8f3c...", "severity": "warning", "state": "open", "start": "2026-12-26T14:36:00+00:00", "summary": "The freezer is warm"},
     "moved": {"at": "2026-12-26T12:14:00+00:00", "until": null, "way": "up", "did": "rose"}, "stands": "alert"}]}]}
```

`label` is the reading's `label` in Lattice where it has one, such as *water in the gas* for a role `wet`, and its role or its name otherwise.
`tag` is what `GET /ops/history` takes. At a site with a historian of its own, a reading that no alarm watches comes back with the site
in front (`field/G1.late`) when Lattice has its tag without one, since nothing else says which historian it is in.

- `readings` has the thing's own first, then those of what is part of it or located in it, two steps down. A room has those of the
  devices in it, and a pad those of its wells. A house has those of its rooms and of what is right in them, but not those of the devices
  in its rooms: ask for the rooms. A part that has things in it and no reading within those two steps, such as a system of a platform
  whose pumps have them, is looked into a step further, so the platform still has its pumps' readings.
- `watched` says how each is watched: `limits`, `silent` (it alerts when nothing is heard), `forecast` (its trend), `conditions` (it is part
  of an alarm that joins several) or `detector`. It is empty when nothing watches it. `held` names the operating mode that holds
  that back now. An alarm that is off or paused, a draft and a trial watch nothing, and so does
  a detector that is still learning.
- `stands` is why a reading is worth a look, or null: `alert` (one is open that people were told of), `past` (it is past its limit
  now, and nobody was told yet) or `moved` (it isn't as it was for most of the day: a measured reading left the range it kept until 6 hours
  ago and hasn't gone back, or a door or a switch isn't as it usually is). It says nothing about what to do.
- `at` is the time of the last reading, however old, when the historian can say.
- `varied` is whether it had more than one value in the last day. A chart of one that didn't is a flat line, or empty.
- One answer has at most 300 readings, and looks at 200 entities below a thing. A thing with more has a `note` that says so, and so
  does one that Lattice doesn't have. When the historian can't be read the `note` beside `things` says why, and what watches each still comes.
- What is in a thing is asked of Lattice again after 10 minutes. The historian is read once for all of them.
- An answer that takes more than 1.5 seconds is the one of the last time, when the same was asked in the last ten minutes: the `at` beside `things` says when.
  A run lets whoever waits for an answer go first, for 10 seconds of a run at most, so many open screens don't hold up the alarms.

### Say whether things are back

An alarm that clears says that its own cause is over, not that everything it took down is back: a pad has its power again, and its wells
are still shut. `POST /ops/recovery` answers for up to 1000 things at once, by their Lattice ids. Dispatch asks it before it closes a case.

```json
{"entities": ["lt-01J...", "lt-02K...", "lt-03M..."], "since": "2026-12-26T14:36:00+00:00"}
```

```json
{"at": "2026-12-26T16:00:00+00:00", "since": "2026-12-26T14:36:00+00:00", "unwatched": ["lt-03M..."], "things": [
  {"entity": "lt-01J...", "name": "W-101", "state": "fine", "before": false, "readings": [...]},
  {"entity": "lt-02K...", "name": "W-102", "state": "down", "before": false, "readings": [
    {"tag": "W-102.tubing_p", "role": "tubing_p", "state": "down", "now": 600.0, "at": "2026-12-26T15:58:00+00:00",
     "low": null, "high": 350, "before": false}]}]}
```

- `down`: a reading is past a limit of one of the thing's alarms now, whether or not anybody was told of it yet.
- `silent`: nothing says that it is well. A limit's `silent_after` has passed, or a limit without `holds` has had no reading since the trouble
  began, nor in the last half hour.
- `before` says that it wasn't well an hour before `since` either, so the trouble didn't take it down.
- A limit that doesn't apply in the operating mode a thing is in is left out, and so is an alarm that is off or on trial. Only plain limits
  count, not a detector, a forecast or joined conditions. A thing with no limit that applies is in `unwatched`: nothing here can say how it is.
- When the historian can't be read the answer is a `502`, since nobody can say then.

### Explain an alert

`GET /ops/events/<id>/story` picks the readings that belong beside an alert, so a screen can draw them on one time axis. For a
chest freezer that is too warm:

```json
{"event": "8f3c...", "name": "Chest Freezer", "namespace": "home", "place": "Garage", "state": "open", "start": "2026-12-26T14:36:00+00:00",
 "since": "2026-12-26T08:36:00+00:00", "until": "2026-12-26T16:00:00+00:00",
 "says": "The power went to 0 first. The temperature followed.",
 "tracks": [
  {"kind": "reading", "tag": "lake/sensor.chest_freezer_temperature", "label": "temperature", "unit": "°F", "now": 20.6,
   "why": "alarm", "because": "in alarm", "watched": true, "limits": [{"alarm": "freezer-warm", "high": 15.0}],
   "moved": {"at": "2026-12-26T12:14:00+00:00", "until": null, "way": "up", "did": "rose"}, "drawn": []},
  {"kind": "reading", "tag": "lake/sensor.chest_freezer_power", "label": "power", "unit": "W", "now": 0.0,
   "why": "same", "because": "same thing", "watched": false, "limits": [],
   "moved": {"at": "2026-12-26T10:36:00+00:00", "until": null, "way": "down", "did": "went to 0"}, "drawn": []}],
 "events": [{"n": 1, "at": "2026-12-26T10:36:00+00:00", "kind": "moved", "what": "the power went to 0"},
            {"n": 2, "at": "2026-12-26T12:14:00+00:00", "kind": "moved", "what": "the temperature rose"},
            {"n": 3, "at": "2026-12-26T14:36:00+00:00", "kind": "alarm", "what": "this alarm began"}],
 "others": [{"tag": "lake/sensor.garage_humidity", "label": "Garage Humidity", "because": "also in Garage", "moved": null}],
 "notes": []}
```

- `tracks` has at most five, besides those you ask for with `add`: the reading in alarm (up to three, for an alarm on several),
  then what moved, the nearest first. `why` is `alarm`, `asked`, `same` (another reading of the same thing), `inside`, `whole` (it is part of that),
  `depends_on`, `place`, `beside` (another part of the same whole) or `dependent`, and `because` says it in words. What is around
  a thing comes from Lattice: `part_of`, `located_in`, `measures`, and the relations marked with `impact`. Of what depends on a
  thing, only the readings an alarm watches are looked at, and other parts of the same whole only when there are 12 or fewer.
- Four or more alike readings that moved are one track, with `kind` `band` and a row in `rows` for each, the first to move first.
- A reading `moved` when it left the range it kept in the day before by a clear margin and stayed out for 5 minutes, when one that
  goes up and down stopped doing so, or when a door or a switch isn't as it usually is. A return to normal of up to 15 minutes, such
  as a restart that didn't help, is part of the same move. Moves are looked for from 12 hours before the alert, or up to 30 before a
  long one: something that failed earlier than that counts as usual.
- `says` gives the order in time of what hadn't gone back as the alert began. Two that moved within 2 minutes are said to have moved
  together, and of one that is read too seldom to tell it says so. It never says that one thing caused another, and it is null when the reading in alarm has no readings to go by.
- `watched` says whether an alarm or a detector that is on reads it. `events` are the moments to number on the axis, with the
  first alert on each other track.
- `states` has the words for 0 and 1 of a reading that is only that, such as `["shut", "open"]`, and is null for others.
- `now` is the last reading of the time that is drawn, which is no longer the present for an alert that ended or went on for days.
- `others` is what was looked at and isn't drawn. Send its `tag` back as `add` (up to eight) to have it drawn.
- What is drawn starts at least 6 hours before the alert, or before the first move, and stops 3 days into a longer one. When Lattice or the historian can't be
  read, `notes` says so and the rest still comes. What is around a thing is asked of Lattice again after 10
  minutes, or when an alarm changes.

### Try it on the past

`POST /ops/alarms/try?since=7D` takes the same body and says when the alarm would have gone off, before it is saved:

```json
{"class": "alarm", "priority": "high", "since": "2026-12-14T06:00:00+00:00", "until": "2026-12-21T06:00:00+00:00", "every_s": 900.0,
 "times": [{"at": "2026-12-18T01:15:00+00:00", "start": "2026-12-18T01:00:00+00:00", "end": "2026-12-18T03:00:00+00:00"}],
 "readings": {"count": 10081, "first": "2026-12-14T06:00:00+00:00", "last": "2026-12-21T06:00:00+00:00", "unit": "°F",
              "drawn": [["2026-12-14T06:00:00+00:00", 69.8, 70.4]]}}
```

Each of `times` is an alert Sigint would have sent: `at` is when, `start` is when that stretch of trouble began, and `end` is
null when it is still going on. One that comes back within the hour is sent again, so it has an entry for each stretch.
`drawn` has the lowest and highest reading of each stretch of time, enough for a small chart. Check `readings.first` before you
trust a quiet result: a sensor added yesterday has no week to try.

The alarm runs as it does live, on what the historian holds (an hour to 31 days), at the scheduler's times. When
too much is going on in a long stretch (more than 400 runs it can't pass over) it skips some, and `every_s` says how far apart they were: a trend
is tried every half hour over a week, because it is slow to work out. Nothing is saved, published or paged, and one alarm is tried at a time (409 when another takes
too long). A knock-on isn't marked: it is one alarm on its own.

Sigint doesn't say who hears about an alarm. That is Dispatch's.

## Forecasts

A limit says nothing about a slow problem until it is crossed. `forecast` watches the trend, so the alert comes while
there is still time to act:

```yaml
limits:
  gas_rate: {low: 300, on_delay: 30min}
forecast:
  gas_rate: {horizon: 6h, on_delay: 45min}
```

| Key | Meaning |
|---|---|
| `low`, `high` | The threshold to look ahead to. Without either, the role's thresholds in `limits` |
| `horizon` | Alert when the trend crosses the threshold within this long. Required |
| `window` | How much of the past makes the trend. Default: a quarter of the horizon |
| `on_delay` | How long the forecast has to hold before it alerts. Default: at once |

Each becomes a `forecast:<role>` monitor (the `trend_forecast` detector), which needs no history either. An
outlier, a single step or random noise doesn't start it, but a tag that wanders up and down near its threshold can look
like a trend for an hour. If one raises false forecasts, set `window` longer than it wanders for, or shorten `horizon`.
Always set `window` longer than the tag's normal cycles, such as a compressor's or a defrost's, and long enough to hold
a dozen readings or more. Set `on_delay` longer than the tag takes to settle after a restart. Durations need a unit.

The alert carries `time_to_threshold_s`, how long is left at the current trend, and closes when the trend no longer
gets there. It needs an alarm record of its own: match `forecast:gas_rate`, or `"*:gas_rate"` for both. A limit and its
forecast are one problem, so whichever alerts second is marked as the other's consequence, like any knock-on, and a
Dispatch trigger with `group_by: data.root_entity` puts both on one case. Give that trigger a `window` longer than the horizon.

## What the alert says

A limit's alert carries the reading that is past it, so whoever is told doesn't have to work out what a score means:

```json
"reading": {"value": 57.2, "unit": "°F", "at": "2026-12-22T11:05:00+00:00",
            "side": "below", "limit": 60, "since": "2026-12-22T10:50:00+00:00"}
```

It is the newest reading when the alert was sent; `since` is the first of the readings past it in a row, before any
`on_delay`, even when Sigint counts an earlier dip within the hour as the same alert. `unit` comes from the `unit` attribute of the tag's entity in Lattice, and is left out when it has none.
A limit that `holds` says when its last reading came, which may be hours ago, and has no `reading` when the tag has no unit:
a door's 1 says nothing to a person. A forecast, a silent sensor and a learned monitor have no `reading`.

## Silent sensors

A limit only judges the readings it gets, so a dead sensor looks the same as a quiet one. `silent_after` on a limit says
how long is too long:

```yaml
limits:
  temperature: {low: 60, on_delay: 15min, silent_after: 6h}
```

Sigint then opens a `silent:temperature` event and closes it when readings return. It counts from the last reading, or
from when Sigint began to watch the sensor if it never sent one, and it covers a `place` that has no sensor to read.
Home Assistant sends a reading only when the value changes, so pick a time longer than the value can hold still. When
the historian can't be read at all, nothing is called silent. Give it a record that matches `silent:*`, like any other
alarm, or nobody hears of it. When there are no readings around such an alert to chart, the console and
`GET /ops/events/<id>/explain` say so, with when the last one was.

## Doors, locks and other on/off tags

A temperature sensor sends readings all day. A door sends one when it opens and then nothing until it closes, so a
limit with `on_delay` never sees it stay open. `holds: true` on a limit says that the tag reports only changes, and its
last reading lasts until the next one:

```yaml
- entity: ha_entity=lake/binary_sensor.front_door
  id: lake-front-door
  limits:
    door: {high: 0.5, on_delay: 10min, holds: true}        # 1 is open
- entity: ha_entity=lake/lock.front_door_lock
  id: lake-front-door-lock
  limits:
    front_door_lock: {low: 0.5, on_delay: 30min, holds: true}   # 0 is unlocked
```

Sigint judges numbers, so the historian has to hold 1 and 0. Relay's InfluxDB bridge writes them when its route says
which word is which (its `values` and `words`). A lock has no `device_class` in Home Assistant, so its role is the last part of its
entity id.

The alert opens at the first run after `on_delay` is over, starts when the door opened, and closes when it shuts. What
the door last said is kept with the asset, so a restart of Sigint changes nothing. When nothing is known of it yet, or
Sigint was down for longer than one run reads back, Sigint asks InfluxDB for its last reading, however old, so a door
that was opened weeks ago counts too. (Other historians are read back 7 days.) "Unavailable" is not a reading: a
door that was shut stays shut and one that was open stays open, until it says otherwise. Because silence is normal
here, such an asset is never called stale. To hear of a dead sensor, watch its battery, or add a long `silent_after`,
such as `14d`.

An entry can name one Home Assistant entity, as here, instead of its device. Do that for a device with several tags of
one kind, such as a weather station with a temperature, a dew point and a feels-like.

## What was over before Sigint looked

When Sigint first reads an asset it goes back a day or more, so it may find last night's cold spell or yesterday's open
door. What had ended before the asset was watched is kept in the event log and not sent. What is still going is sent.

## Which site an alert is about

One Sigint can watch several sites. The subject of an alert, `sigint.<site>.alert.opened`, names the site where Sigint runs, and
`data.site` names the site the alert is about, so that Dispatch pages the people of that one. It is the `site` of the asset's
entry when that says one, else the site whose [setup](#a-sites-setup-over-the-api) brought the asset, else the one its tags begin
with (`<site>/<ref>`), if that site has a setup. An alert that none of these says anything about has no `data.site`.

## Knock-on alarms

One failure sets off others: a compressor trips, the header it feeds loses pressure, and every well on the header
alarms. Lattice knows what feeds what. When its ontology marks a relation with
[`impact`](https://areed145.github.io/lattice/explanation/ontology/#impact), each sync also reads what is upstream of
each asset, and keeps it, so a Sigint that is cut off from Lattice still knows.

When an alert opens, Sigint looks for one that was active upstream at that moment. If there is one, the new alert
carries:

| Field | What it says |
|---|---|
| `consequence_of` | The `alert_id` of the first alert in the chain. The header names the compressor's trip, and so does every well, not the header |
| `root_entity` | The Lattice id that first alert is about |
| `root_correlation` | The correlation of its messages |

- A knock-on alert is marked, never dropped. Dispatch can fold it into the first alert's case.
- An alert that was already open before the trip isn't marked: its cause is its own.
- With several alerts active upstream, the latest to start is taken as the cause.
- An event with no alarm record, one from a provisional monitor, or one a person labelled `false` is never a cause.
- Each run goes through the assets causes first, so a trip and its symptoms found in the same run are still told
  apart. An alert found in an earlier run than its cause (a longer `on_delay` upstream, say) stays unmarked.

`sigint ops alarms` counts a marked alarm that nobody labelled as `consequential`.

## Alarms the control system raises

A field's SCADA or DCS has alarms of its own. Sigint takes one in as a tag that is 1 while the alarm stands, read from the
historian like any other. Give it to its thing in Lattice, and give its role a limit that `holds`:

```yaml
- select: {kind: compressor}
  id: "{name}"
  limits:
    trip: {high: 0.5, holds: true}                # the control system's own alarm
    speed: {low: 300, on_delay: 2min}             # and Sigint's, from the readings
```

From there it is an alert like the others: its record says whether anyone must act, a trip that it tells of is named by every well
that follows, and it is held back by a mode. One without a record is a `log` entry, so nothing the control system raises pages anyone until
a person has written down what to do about it.

**When both see it, it is one alarm.** List both ways to see it in the `match` of one record:

```yaml
- id: compressor-trip
  match: {monitor: ["limits:speed", "limits:trip"], asset: "glc-?"}
```

Of two that alert on one asset at the same time, the second carries `same_as`, the `alert_id` of the first, and names whatever that
one is a knock-on of. Dispatch puts it in the first one's case, and `sigint ops alarms` counts the two as one (its `suppressed` counts each that a mode
held back). Only names listed side by
side are the same alarm: a pattern such as `limits:*` that covers two sensors isn't. If a person called the first
one false, the second stands on its own.

Sigint sees the tag at its next run, so it is later than the control system's own screen by up to `--every`. It never
acknowledges anything there. The decision is in Relay's
[decision 20](https://areed145.github.io/relay/explanation/decisions/0020-a-control-systems-alarm-is-a-reading/).

## Alarm records

Not every event deserves a page. Following ISA-18.2, each alarm Sigint can raise has a record in the master alarm
database (`SIGINT_ALARMS`): its cause, its consequence, the response expected, how long someone has to respond, and so
its priority.

```yaml
targets: {low: 80, normal: 15, high: 5}
records:
  - id: freezer-warm
    match: {monitor: "limits:temperature", asset: "*freezer*"}
    summary: "{name} is warm"
    cause: The door was left open, the freezer lost power, or the compressor is failing
    consequence: The food in it spoils
    consequence_level: major
    response: Check the door is shut and the freezer has power
    respond_within: 2h
```

A record with a response is an `alarm`; one without is a `notice` (worth seeing, nobody needs to act); an event with
no record is a `log` entry. Priority comes from the matrix of consequence level against time to respond, not from how far past a
limit the value went. Only alarms open cases in Dispatch. `sigint ops alarms` reports the KPIs: the share of alarms by
priority against the targets, and how triage labelled each record, with its false-alarm rate.

### What is lost while it stands

On a bad morning thirty wells are down with one priority, and the one to go to first is the one that costs the most. A record can say
what is lost for as long as its alarm stands, as a number and a unit that the site chooses:

```yaml
  - id: well-lift-low
    match: {monitor: "limits:casing_p", asset: "gl-*"}
    summary: "{name} casing pressure is low"
    response: Check the injection rate against its setpoint
    loss: {value: 90, unit: bbl/d, each: {gl-07: 410, gl-12: 260}}
```

`each` is for the assets that aren't like the rest, by asset id. Without a `value`, only those in `each` have a loss. The alert carries
it as `loss: {value, unit}`; Dispatch adds up what a case's open alerts lose, and Conn puts the largest first among cases of one priority.

- It never changes the priority, so production doesn't outrank safety.
- Put it on what is lost, not on what causes it: on the wells, not on the compressor that feeds them, or it counts twice.
- All of a site's records use one unit. Sigint refuses a second one, because two units can't be compared.
- Sigint doesn't work the numbers out. A site whose rates change sends its [setup](#a-sites-setup-over-the-api) again.

## Alarms for some operating modes

Motion in an empty house is news, and motion at breakfast isn't. A record can list the operating modes its alarm applies in, as can
an alarm made on its own; without `modes` it applies in every one:

```yaml
  - id: motion-inside
    match: {monitor: "limits:motion"}
    summary: "Something moved in {name}"
    modes: [away, vacation]
```

The mode is the site's own, such as a helper in Home Assistant, and Relay's hub says when it changes
(`relay.<hub>.mode.changed`). `GET /ops/modes` gives each site's mode and the names it has. In any other mode:

- **It is kept, and nobody is told.** The event has `suppressed`, with the `mode` that held it back and `since` when the site is
  in it, and the consoles say *held back*. `sigint ops alarms` counts those apart, as `suppressed`.
- **What still goes on when the mode changes is told then**, with the time it began. A door that was opened at home and is open
  when everyone has left is an alert at that moment. One last seen longer ago than `--stale-after` (6 hours) waits for a newer reading:
  after a lost link the word of the mode comes first, and what it held back may be long over.
- **It is judged by the mode it happened in**, not by the one when Sigint looks. Motion while everyone was away is told, though someone
  came home before the next run, or word of the mode came after it. An asset is read before it is let go, so what ended since the
  last run pages nobody, and a paused alarm stays quiet.
- **What somebody was already told isn't taken back.** It closes when what is wrong ends.

One thing can have a mode of its own, such as a well in workover or a nursery at nap time, when Relay's hub is told which reading says
it (`relay.<hub>.entity_mode.changed`). An alarm goes by the nearest mode: its own thing's, else that of what the thing is part of in
Lattice's hierarchies that contain, else its site's. A mode that hasn't all the names a record lists is passed over unless it is
one of them now, so a list of `[away]` still
goes by the house, whatever mode a room in it has. `suppressed` then says whose mode it was, as `entity` and `of`, and
`GET /ops/modes/things` lists them, and with `?entity=` gives the nearest to one thing. Sigint reads what things are part of at each sync, and keeps it while Lattice is away.

- **Of two things as near, neither silences what the other doesn't.** A well on two routes is held back only when both routes' modes do,
  if both have the names. The well's own mode, or one nearer, goes first.
- **A thing whose source doesn't say its names holds nothing back.** Give them in Relay's config.
- **An alarm of several conditions goes by its own thing.** One on the nursery that also watches the kitchen is quiet at nap time.

When in doubt an alarm goes off. Nothing is held back while the mode it goes by isn't known: none was heard yet, or Relay, which says it
again each day, hasn't for two. Nor is it when the record lists a mode that neither
the thing nor the site has, where the site's source says its names; `GET /ops/alarms` says so in the alarm's `note`. An alarm that must always go off, such as a leak, lists none.
[Trying an alarm](#try-it-on-the-past) doesn't look at modes yet.

## Alerts on Relay

A `relay+nats://` sink publishes every transition as `sigint.<site>.alert.opened`, `.updated` or `.closed`, with the
fields of its alarm record:

```bash
sigint serve --source "influx+http://influxdb:8086?org=home&bucket=readings" \
  --sink "relay+nats://hub:4222?site=lake&alarms=/etc/sigint/alarms.yaml" \
  --lattice-assets /etc/sigint/assets.yaml
```

The user and password come from `SIGINT_NATS_USER` and `SIGINT_NATS_PASSWORD`. Every transition goes into an outbox in
the state store first and is published from there in order, so an alarm raised while NATS is down is sent when it is
back, and stored once. What was waiting when Sigint stopped goes out as soon as it starts watching again (`--source`).
An alert's later transitions carry the correlation of the message that opened it, so the case, the page and anything
that follows share one chain. Each later transition also names the one before it as its causation (`updated` and
`closed` name the alert's previous message); `opened` comes from readings, not from a message, so it has none.

An alert that Relay will never take, because it breaks the schema of its kind, is **set aside**, and the ones behind it go
out in order. It isn't sent, so it opens no case and pages nobody. To see it:

- Sigint logs an error that starts with `an alert was NOT sent`, with the alert, its asset and the reason.
- It is in Relay's dead letters, in its console and at `GET /api/deadletters`, marked `sigint (never published)`. If Relay
  can't take it there either, Sigint tries again when it starts and with its next alert.
- Sigint keeps it: `GET /ops/sinks` lists it under `set_aside`, and so does the Runs tab. The event itself is in the event
  log like any other.

Only what is wrong with the alert itself sets it aside. When Relay can't be reached, everything waits in the outbox.

An alarm record with a wrong type, such as `response: 5` or `respond_within: 30`, would do that to each of its alerts, so
Sigint refuses the file when it reads it and doesn't start. `sigint ops alarms --alarms FILE` checks a file first.

The kinds are in `sigint/kinds/sigint.yaml`, inside the package; register them with Relay once:
`relay kinds --push http://hub:8090 $(python -c "import sigint.relay_link as r; print(r.kinds_path())")`.

## Triage labels back

When the person on call accepts, declines or merges the case, Dispatch publishes `work.<site>.case.triaged`. The Relay
sink listens (unless `labels=off`) and labels the Sigint event it came from: accepted is `true`, declined is `false`
(a false alarm), merged is `consequential` (real, but caused by another alarm). The monitor's threshold tuning counts
`consequential` as real. Sigint only reads the label; it never asks Dispatch anything.

## Alerts at a quiet site

When Relay's hub stops hearing a site it publishes `relay.<hub>.site.quiet`, and `relay.<hub>.site.back` when the site
returns. A Sigint at the hub marks the open alerts of that site's assets **stale**: `stale_since` on the event (when
the site was last heard), and `stale` instead of `open` in the consoles. An open alert at a quiet site says what was
true then, not now. It turns fresh again when the site is back or as soon as readings arrive. Nothing is published:
the behavior didn't change, only how much is known.

An asset's site is the `site:` of its entry in `assets.yaml`, else the one its tags name (`<site>/<ref>`). A Sigint at
a leaf hears of no quiet sites, and needs none: it sits beside what it watches.

## The home historian

Relay's `influxdb` bridge writes every Home Assistant reading to InfluxDB with the tags `site` and `ref`. The source
`influx+http://host:8086?org=home&bucket=readings` (token from `SIGINT_INFLUX_TOKEN`) reads them back, a tag naming a
series as `<site>/<ref>`, the way Lattice's `ha_entity` identifier spells it.
