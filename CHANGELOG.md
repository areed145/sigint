# Changelog

All notable changes to Sigint. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
versions follow [Semantic Versioning](https://semver.org/).

## Unreleased

### Added

- `GET /ops/history` takes `until` (#228), for the past as it was at a time that is over: an hour three weeks ago has all its points, and not one or two of three weeks.
- A reading goes by its `label` in Lattice, where it has one, in `GET /ops/things` and the story of an alert (#220). So a chart says *water in the gas* and not `wet`.
- `GET /ops/things` looks a step further into a part that has no reading within two steps (#215), so a platform whose equipment is listed by
  system still has its readings.
- A run lets a person who waits for an answer go first, for ten seconds of a run at most (#236). `GET /ops/things` reads the assets once and not four times. When it
  takes more than 1.5 seconds it gives the answer of the last ten minutes, if there is one, where `at` says when.
- An answer beside a run comes in a fraction of the time (#233): assets, events, setups and modes are read all at once, and no longer one by one.
  `GET /api/cards` keeps to its two seconds as a whole.
- An important alarm takes two people to turn off (areed145/relay#748). A site lists the alarms under `second_person` in its setup, or in the alarm records
  file. A change that turns one off or makes it looser then waits at `GET /ops/waiting-changes` until somebody else agrees, and the alarm stays on. Once it
  is off, `weakened` says who asked, who agreed, why and until when, and it comes back by itself. A setup that would weaken one waits too, and its asset and
  monitors can't be paused, tuned or removed. Agents may ask with the MCP tool `ask_alarm_change`, and never agree. Relay carries
  `sigint.alarm_change.*`, `sigint.alarm.weakened` and `sigint.alarm.restored`. With no list nothing changes.
- A change to any of a site's alarms can say `why`, and `until` when it is taken back by itself (areed145/relay#748).
- What an alarm's thing is part of leaves out a hierarchy whose ontology says `contains: false` (#216), such as what flows to what. So a well isn't under the sales meter's
  mode, nor grouped with everything else that feeds it. A Lattice that doesn't say it is read as before.
- `GET /api/cards?entity=` says what Sigint has to show about one thing (#225), as the cards that every piece offers in one shape: its open alerts, its
  readings with what watches each, and its past alerts. So Conn's page for a thing shows them with no code for Sigint.
- `GET /ops/things` says whether each reading `varied` in the last day (#212), so a screen can show a chart that isn't a flat line first.
- The console's project picker shows a project's label where there is one, and its name where there isn't (areed145/relay#798). The file is Relay's, the same in every piece.
- A caller can be for exercises only (#201): `exercises: [site, ...]` with `may: [setup]` in the `SIGINT_ACCESS` file. It may set up, read and take away the
  setups of those sites, each an `exercise` with a namespace and a historian of its own, and may do and read nothing else.
- Sigint says which things are back after some trouble (areed145/relay#578): `POST /ops/recovery` takes Lattice ids and when it began, and answers for
  each whether it is `down`, `silent` or `fine` by its own limits now, and whether it was so `before`. Dispatch asks it before it closes a case.
- One project at a time (areed145/relay#551). Where one Sigint watches several, `N` in the console picks one, or all of them, from a line at the top of Home,
  Alerts and Assets. It opens on this Sigint's own, and says when another that is real has an alert open. `GET /ops/projects`, `sigint ops projects` and
  the MCP tool `list_projects` list them, and `project` narrows assets, events and health. A setup can say that its site is an `exercise`.
- A site can have a historian of its own (areed145/relay#471). `--historians FILE` (`SIGINT_HISTORIANS`) names the others beside
  `--source`, each with a token of its own, and a setup's `historian` says which one the site's readings are in. Each is read in a thread
  of its own, so one that is slow or away leaves the other sites' alarms on time, and `GET /readyz?historian=<name>` asks about it. With
  no file nothing changes.
- The limits that drawings and other documents give, from Dossier, each beside Sigint's own at `GET /ops/document-limits` and in the MCP tool
  `list_document_limits`. A person takes one or turns it down, and Sigint keeps the answer. A document never sets an alarm by itself (areed145/relay#591).
- An alert on Relay says which site it is about (areed145/relay#453): `data.site`, the asset's own `site`, else the one whose setup it came
  with, else the one its tags name when that site has a setup. The subject still names the site where Sigint runs.
- The stuck-sensor check learns from each tag's history how long it normally holds still (#21), so a noisy gauge that freezes is found in about
  10 minutes rather than 2 to 6 hours. A tag that often holds still gets three times the longest it did, and a reading it doesn't
  give while it moves, such as the 0 of equipment that is off, the fixed duration at least. A tag that froze in its history gets longer too. A setpoint or a switch no longer hides the stuck
  sensors beside it. `flatline` takes `learn` and `shortest`; templates and discovery turn `learn` on. An asset that is already watched
  gets it when it is onboarded again (`refit`).
- Agents can read what Sigint thinks is wrong and what it watches for, over MCP: `list_events`, `event_info`, `explain_event`, `list_alarms`,
  `alarm_info` and `list_site_alarms` give the answers of `/ops/events`, `/ops/alarms` and `/ops/site-alarms` (#152). They change nothing.
  `sigint mcp` takes `--state`, `--source` and `--file`, so that `explain_event` has the data to explain from.
- What is retired in Lattice stops being watched within seconds (areed145/relay#381). `sigint serve` reads its assets again when Relay
  says a thing is retired or back, and the open alerts of an asset or sensor that is retired close with `reason: retired`. An asset named by its
  Lattice id is paused too when that id is retired; before, it was watched on.
- An alarm record can say what is lost while its alarm stands: `loss`, a number and a unit that the site chooses, with `each` for the assets
  that aren't like the rest (areed145/relay#350). `sigint.alert.opened` carries it. It never changes the priority.
- One alarm that is seen two ways, by a limit here and by the site's control system, is one alarm (areed145/relay#347). List both under
  `match.monitor` of its alarm record; the second to alert carries `same_as`, the first one's id, on `sigint.alert.opened` and
  `.updated`, and the alarm KPIs and measures count the two as one. A record with one name or pattern works as before.
- `GET /ops/measures` and `sigint ops measures` say how many alarms the last days had, how many came at once, and which never clear or
  keep coming back (#145).
- `GET /ops/modes/things?entity=` gives the modes that an alarm on one thing goes by, its own or those of the nearest thing it is part
  of, so that a screen can offer them (#139).
- `GET /ops/alarms` and `GET /ops/site-alarms` name the `tag` an alarm watches, and a site's joined conditions have `readings` with
  the tag of each, so that a screen can say locked or unlocked for a lock (#137).
- `GET /ops/things?entity=` gives a screen a thing in Lattice with the readings of what is in it, up to 24 things at a time: each
  reading's value now, what watches it (a limit, silence, a trend, joined conditions or a detector), the alert open about it, and
  whether it stands out. For Conn's panels about a thing (#127).
- `GET /ops/events/<id>/story` picks the readings that explain an alert: the one in alarm, then what else moved on the same thing, on
  what it is part of or depends on, in the same place, and on what depends on it. Each says why it is there, and one sentence says
  what moved first, for Conn's terminal (#129).
- A mode for one thing, such as a well in workover (areed145/relay#344). An alarm's `modes` are judged by its own thing's mode, else that
  of what the thing is part of in Lattice, else its site's. `suppressed` says whose it was (`entity`, `of`), and `GET /ops/modes/things`
  lists them. The mode comes from Relay's hub (`relay.<hub>.entity_mode.changed`). Where no thing has one, nothing changes.
- `GET /ops/history?tag=&since=1D` gives the past of a reading to chart: the lowest and highest per stretch of time, the last
  reading, and the limits that alarms have on it. Up to 24 tags at a time, for Conn's Trends (#122).
- `GET /readyz` says whether Sigint can do its job. It answers 503 when `/healthz` does, and after two runs in a row in which no
  asset could be read, such as when the historian is away. `/healthz` stays 200 then but says `"ok": false`, and `/health` says
  `"status": "degraded"`, each with the reason, where both used to say all was well (#77).
- `GET /ops/site-alarms` lists the alarms the assets file and each setup bring, and a person can turn one off or change its limits,
  times and summary with `PUT /ops/site-alarms/<id>`, kept beside the setups with a version. `DELETE` takes that back (#105).
- An alarm can apply in some operating modes only: `modes` on an alarm record and on `PUT /ops/alarms/<id>`. In any other mode its
  event is kept with `suppressed` and nobody is told, and one that still goes on when the mode changes is told then. The mode comes
  from Relay's hub (`relay.<hub>.mode.changed`), and `GET /ops/modes` gives it. What an alarm finds is judged by the mode it happened in. While the mode is not known, every alarm applies
  (areed145/relay#48).
- What an operating mode held back (#92): a label can't undo what is told in the same moment, Sigint hears all the modes it missed
  before it tells of what they held back, a mode Relay had forgotten tells nothing of the past, and one asset that fails doesn't
  keep the others waiting.
- An alarm can join several conditions on different things with `all`, `any` and `not`, each with its own `on_delay`: `conditions`
  on `PUT /ops/alarms/<id>`, and on an asset in a setup or the assets file. An input that goes silent neither opens an alert nor
  closes one, and the alarm says which it is (`unsure`, `note`). The alert's new `conditions` list each condition with its value and
  whether it was met. `POST /ops/alarms/try` takes them too. Register the kinds at the Relay hub again (areed145/relay#197).
- Sigint can know who is calling: `SIGINT_ACCESS` names a file with a token for each agent and service, and the provider people
  sign in with, as in Dispatch and Helm. Alarms and setups say who saved them last (`by`). An agent may only save drafts, and
  changing any other alarm or a site's setup takes `may: [setup]`. With no file nothing changes, except that a request that
  names itself an agent is held to the same. Take a new image: the `service` extra now needs PyJWT. An older Sigint can't
  read an alarm or a setup that this one saved (areed145/relay#222).
- An alarm made on its own can be a draft, which may be unfinished and does nothing, or on trial, where it runs on live readings
  and tells nobody: `stage` and `trial_until` on `PUT /ops/alarms/<id>`. `GET /ops/alarms` lists when a trial would have gone
  off. A trial never turns itself on (areed145/relay#221).
- `GET /ops/readings?entity=` lists what a thing in Lattice has for an alarm to watch: each reading's role, unit, value now and range in the last day, for a screen where a person makes one, and `GET /ops/alarms` has the name of what each alarm watches and its unit (areed145/relay#200).
- `POST /ops/alarms/try?since=7D` says when an alarm that isn't saved would have gone off in the past, and for how long, with the readings to draw. It runs the alarm as it would run live, in memory, so nothing is saved, published or paged (areed145/relay#198).
- `PUT /ops/alarms/<id>` adds or changes one alarm on its own: what it watches, the one thing that is wrong with it (a limit, a sensor that stopped, or a trend) and what that means. A change names the version it changes and is refused when someone else changed it first. Alarms are kept beside each site's setup, so sending the setup again leaves them (areed145/relay#199).
- `holds: true` on a Lattice asset's limit, for a tag that reports only when it changes, such as a door or a lock: its last reading lasts until the next one, so a door left open alerts after `on_delay` though it says nothing more. One opened before Sigint's first look is found with InfluxDB's last reading, however old. An `on_delay` that isn't a duration is now refused when the file is read. Such an asset is never called stale (#65).
- An asset's `entity` can be one tag, such as `ha_entity=lake/sensor.x`, for a device with several of a kind (#65).
- A limit's alert carries `reading`: the value past the limit, its unit from Lattice, the limit and since when, so a page can say "57 °F, below 60" (#63).
- `0` in the terminal console goes to another piece's, in the same browser tab, once `OPS_OS_LINKS` says where the pieces are
  (areed145/relay#193, #62). A phone's key bar has a button for it.
- `GET /healthz` answers `{"ok": true}`, as every Ops OS piece does, so Conn can show Sigint's health (#62).
- `PUT /ops/setups/<site>`: a site's assets and alarm records over the API, checked whole, read from Lattice at once and kept, with no file and no restart. A site's records judge only its own assets. The files keep working (areed145/relay#115).
- `forecast` on a Lattice asset: Sigint opens a `forecast:<role>` alert when a tag's recent trend crosses a threshold within a horizon, hours before the limit alarms, with `time_to_threshold_s` on the alert. A limit and its forecast are one problem: whichever alerts second is marked as the other's consequence. The new `trend_forecast` detector behind it needs no history (areed145/relay#114).
- `silent_after` on a Lattice asset's limit: Sigint opens a `silent:<role>` event when the sensor has sent nothing for that long, and closes it when readings return. It covers a sensor that never reported, and a place left without one (areed145/relay#154).
- Assets from Lattice by place and by kind, not only one by one: `place` finds a room's sensor for each limit and keeps the asset when the sensor is swapped, `select` follows every entity of a kind with given relations, and `role_attribute` names the Lattice attribute a tag's role is read from (areed145/relay#101).
- Knock-on alarms (areed145/relay#98): an alert that opens while another is active on something upstream of it, along
  the relations Lattice's ontology marks with `impact`, carries `consequence_of`, `root_entity` and
  `root_correlation`, naming the first alert of the chain. It is marked, never dropped. Runs go through the assets
  causes first, and `sigint ops alarms` counts a marked alarm as consequential unless a person labelled it otherwise.
- Open alerts at a site that Relay's hub can't hear are marked stale (`stale_since`), and fresh again when it is back or readings arrive. An asset's `site:` in `assets.yaml` says where it is when its tags don't (areed145/relay#110).
- The shared developer kit's work tracking: bug and gap issue forms, a pull request template that links its issue, a Triage workflow that keeps the `needs triage` label honest, a Drills workflow that runs the five drills in `relay/drill/` against each change, and a shorter "Working here" section in `CLAUDE.md`.
- Alerts on Relay: a `relay+nats://` sink publishes `sigint.<site>.alert.opened`, `.updated` and `.closed` through an
  outbox in the state store, with one correlation per alert, and the kinds ship in the package (Ops OS #10, #12).
- Causation on alert transitions: `updated` and `closed` name the alert's previous message, so a trace can walk back
  to the `opened` that started it. Sent in the envelope once relay-bus has the field.
- Triage labels from Dispatch: `work.<site>.case.triaged` labels the alert's event `true`, `false` or the new
  `consequential` (#84).
- Alarm records (ISA-18.2): cause, consequence, response, time to respond and priority per alarm, alarm, alert and
  event classes, and `sigint ops alarms` for the KPIs against the 80/15/5 targets (#47). Priorities are Dispatch's
  scale (`low`, `normal`, `high`, `urgent`), so an alert opens a case without mapping.
- Assets from Lattice: `sigint ops lattice-sync` and `sigint serve --lattice-assets` read assets and their tags from
  Lattice and watch their limits; alerts carry the Lattice id (#78).
- The console in the browser: `sigint serve` serves it at `/` with textual-serve, on a computer or a phone, and `/web` goes to the diagnostics UI. `--console`, `--console-sign-in` and `--consoles` (or `SIGINT_CONSOLE`, `SIGINT_CONSOLE_SIGN_IN`, `SIGINT_CONSOLES`) set how. `sigint --url` is another name for `--connect`, `--tab NAME` opens on a tab, and the console fits 48 columns (#47).
- An InfluxDB 2 source, `influx+http://`, for the home historian Relay writes (#38).

### Fixed

- Sigint closes each connection to a SQLite state store when its work is done (#219). Before, its files stayed open until Python's garbage collector came by, so a
  busy Sigint could pass its limit of open files and fail with "unable to open database file". The look at what is due, every few seconds, reads less too.
- A reading that no alarm watches, at a site with a historian of its own, has its values in `GET /ops/things` and in an alert's story (#210). Both looked for it in the
  default historian when Lattice has its tag without the site in front. Its `tag` comes back with the site, as `ocant/ESCRAVOS.flow`, and `GET /ops/history` takes it so.
- The readings card of a thing no longer gives up when they take long, as they can when a run starts (#231). The read goes on. Until it is done the card has the
  readings of the last ten minutes, each with its own time, or says that it is still reading and asks to be asked `again` in two seconds.
- A thing with a tag of its own in Lattice, such as a well with its operating mode, has the readings of what is in it again in
  `GET /ops/things` and on its card, which had only that one (#227). A limit on a switch reads *alarm when open*, and a reading whose
  name has its thing's in it doesn't say that twice.
- An alarm that a mode held back isn't told any more when word of the mode comes after hours without any (#203). After a lost link the readings of that time
  come later than the word, and a limit that `holds` was judged by its last reading from before, so it told of planned work that was long done. It now
  waits up to thirty minutes for the readings, and so does a Sigint that was off for so long that it knows no mode when it starts.
- A reading of a site with a historian of its own no longer looks empty when no alarm watches it and its tag in Lattice has no site in front (#198).
  `GET /ops/readings` reads it from that site's historian, and `series` has the name that `GET /ops/history` takes.
- An alert that a mode held back isn't told any more when the mode changes and nothing was read since it was last seen, longer ago than
  `--stale-after` (#191). After a lost link the word of the mode comes before the readings of that time, and it paged about planned work that
  was long done. The run that reads them tells, if it still goes on. While the mode isn't known it is told, as before.
- Trouble that was over before anyone watched an asset isn't sent any more when one of the pieces that the past is read in ends in the
  middle of it (#187). It opened a case about something from weeks ago. What was still on when the watch began is sent, as before.
- The automatic review of a pull request waits for the agents it starts, and no longer ends with nothing reviewed (areed145/relay#427).
- A monitor's run no longer reads every event Sigint has kept (#172). It reads the monitor's last event and those active around what it found.
  With 20,000 events kept, that took seconds for each monitor on each run. Now only the first run after a start reads them all.
- A fault that a person labeled `true` is no longer learned as normal by a shadow, or when the asset is onboarded again (#179).
  Onboarding again keeps each monitor's labels. For a stuck sensor, the time it was already stuck before the alert is left out too.
- A stuck-sensor check (`flatline`) finds a sensor that froze, also when it is read often (#174). A monitor keeps 500 readings between runs, and the
  check looked no further back: read every 30 s, a sensor that had to be still for 6 hours was never found. Monitors already saved are helped too.
- The health routes, which ask for no key, name only the kind of error when runs fail or an asset can't be read from Lattice (#111). They
  gave its whole text, which can hold a host, a path or a password. That is in the log, and in `GET /ops/scheduler` behind the key.
- Asking which alerts are open doesn't read every event Sigint has kept (#165). The ids of the open ones are kept beside the events (`events_open`),
  and put right from the events whenever those are all read, so a state store from before needs nothing done to it.
  Upgrade every process that shares a state store together: what an older one opens is listed once a newer one has read all the events.
- Two downloaded wheels, 55 MB, are out of the repository (#153), and `*.whl` is ignored. They stay in its history.
- The scope page says where alarm records stand: the record says what a finding means and how urgent it is, and Dispatch says who acts and by
  when (#151).
- Setting a threshold while a run is saving the same monitor no longer undoes the run (#79). Its points were scored again, and an alert that
  had gone out could go out again. The asset's own record of the threshold is kept through a run too.
- The key no longer goes in an address, where the access log, a proxy's log and the browser's history keep it (#156). The diagnostics pages
  at `/ui` ask for it in a form, and `/ui?key=` signs nobody in. A WebSocket takes it in a header or as the subprotocol
  `sigint-key.<key>`; `?api_key=`, deprecated before, is gone. If you ever opened `/ui?key=`, change the key.
- Sigint doesn't start when a caller's token has text around its variable, as in `seer-${TOKEN}` (#154). With the variable unset, the text
  alone was the token, and anyone could guess it. The error names the setting and doesn't repeat its value.
- An alarm for one mode no longer goes off in every mode when its thing has a mode with other names and its site's source doesn't say its
  names (#146). The site's mode holds it back, as it does without the thing's.
- The sink test (`POST /ops/sinks/test`, `T` in the console, `sigint ops sinks test`) says a Relay sink delivered when Relay took the
  test alert. It said it failed, with a `TypeError`. While older alerts
  are still going out and the new one waits behind them, the sink says so too (#96).
- The MCP server over HTTP (`sigint mcp --transport streamable-http` or `sse`) asks who is calling, by the same `SIGINT_API_KEY` and
  `SIGINT_ACCESS` as `sigint serve`: a request without a good token is a 401, and an agent with a token of its own reads and analyzes but
  can't create, feed, label, pause or delete a monitor. Before, whoever reached the port could change any monitor. Clients that called it without a token
  need one now, once any is set. Over stdio nobody is asked, as before. The `mcp` extra needs version 2 of the
  MCP SDK, because the HTTP server never started with version 1 (#89).
- What explains an alert (`GET /ops/events/<id>/story`) no longer says that nothing watches a reading when a detector that Sigint found for itself,
  or an alarm for its silence, does (#134).
- Closing the terminal no longer ends in a traceback now and then: a row or tab highlighted just before it closed is left alone (#131).
- A Sigint that restarts or syncs while it is cut off from Lattice goes on with the assets it has after one wait for Lattice. It waited
  15 seconds for each asset, so a site with many could go unwatched for minutes (areed145/relay#355).
- Pressing `o`, `s` or `p`, or labeling an alert, while the server or the state can't be read no longer ends the console. The list and its filter stay
  and the status line says why. Pausing or approving an asset says it was saved when only reading the list again failed (#115).
- With a wrong or missing key, `sigint --connect` says only that it couldn't read the server, and why. It also said the server wasn't
  scheduling and had 0 events, which it didn't know (#109).
- An asset whose claim couldn't be released, such as on a locked state store, is read again by the next run, where it was skipped as
  `busy` for up to 15 minutes. A `busy` run no longer hides that an asset's last real run failed (#73).
- An alarm made on its own with a `limit` goes off after its delay when the reading passes the limit and then stays the same. Most
  sensors report only changes, so it went off late or never. Such a limit now `holds` unless it says `"holds": false`, and one saved
  before does from the next start. An alert that is open then goes on (areed145/conn#62).
- Trying an alarm on the past week steps at the pace the scheduler runs, so its times are no later than the real ones. It widens the
  steps only when more than 400 of them can't be passed over as uneventful (#99).
- The alert of a limit that `holds` carries its `reading`, when the tag has a unit, so a page about a thermometer that stays
  cold says how cold (#101).
- Alerts that were waiting for Relay when Sigint stopped go out as soon as it starts, in order, instead of with the next alert, which
  could be days later. One that is queued just as the retries end is retried too (#95).
- One alert that Relay refuses, because it breaks the schema of its kind, no longer holds up every alert behind it. It is set
  aside with an error in the log, and is in Relay's dead letters and in `set_aside` at `GET /ops/sinks`. A records file with a
  wrong type, such as `response: 5` or `respond_within: 30`, is now refused when it is read, so Sigint doesn't start with it:
  check yours first with `sigint ops alarms --alarms FILE` (#81).
- The alert of a sensor that has sent nothing says so, and when its last reading was, where the console showed an error instead of a chart. `GET /ops/events/<id>/explain` says the same in `notes`, and Explore no longer fails on such an asset (#87).
- An alert is no longer lost when the state store fails partway through a run, such as on a locked database. What a monitor found is saved in the same write as the monitor, and recorded and sent by the next run if this one can't, also after a restart. The Relay sink keeps what its outbox couldn't take and queues it when the store is back (#76).
- A run that fails as a whole, such as on a locked state store, no longer ends the scheduler: it is logged and tried again at the next slot. `/health/scheduler`, the console and the UI say `failing` meanwhile, and after two in a row `/health` and `/healthz` answer 503 until a run succeeds (#70).
- An unexpected error on one asset no longer ends the scheduler for all of them. It is logged and shown on that asset (`run failing`), the others carry on, and the next run tries it again. If the scheduler itself ends, `/health` and `/healthz` answer 503 with the reason, where they kept saying ok (#68).
- Adding an asset no longer pages about what was over before Sigint first looked at it: those events are kept, not sent (#65).
- Sigint tries Lattice again a minute after it first fails to answer, also when an asset was busy for a while before that. Each sync that found an asset being run, or one that another site has, counted as a failed read, so the first real one could wait up to `refresh` (an hour) (#56).
- A Lattice asset that a person paused stays paused until a person resumes it. The next sync, or a change to its limits, used to set it active again. One paused before this version is resumed once more, since nothing says who paused it: pause it again (#57).
- The alerts of an asset that leaves Lattice or the config close at the next run, with the reason `monitor_removed`. They stayed open for as long as the asset was paused. One that a person paused still keeps its alerts (#53).
- A Lattice asset that loses the tag of one limit is still watched for the others. It goes to review as before, but no longer stops being read, which left its open alerts stuck and its other limits unwatched (#53).
- An alert closes when its monitor is removed: a limit, forecast or `silent_after` taken out of the config, a role that lost its tag, or a deleted asset. The next run closes it with the reason `monitor_removed`, so its Dispatch case hears of it. It used to stay open forever (#50).
- The Docker image builds on Linux: it now has the compiler and Kerberos headers the `pi` extra needs, and CI builds it
  (#45).
- An event that starts within `merge_gap` (1 h) of one that had closed is sent as `open` again. It was set open without
  telling the sinks, so a second cold spell within the hour opened no case and paged nobody (#41).
- VS Code picks this folder's own `.venv`: the dev kit no longer sets `python.defaultInterpreterPath` to `${workspaceFolder}/...`, which reported an invalid interpreter in the multi-root workspace, and the dev container writes `/workspaces/ops-os.code-workspace` (areed145/relay#133).
- A tag polled between other tags (a historian's joined rows, with gaps) alarms: each monitor sees only the rows
  where its own tags have a value, so a limit's `on_delay` is met by a sparse SCADA poll instead of never.
### Changed

- The roadmap page no longer lists shelving an alert as next: Dispatch does it (areed145/relay#653).
- What checks a person's sign-in is now `id_token.py`, the same file in every piece, copied from Relay's developer kit (areed145/relay#416).
  Who gets in, and what they may do, is as before.
- Names that meant two things have one each (#140). The alert class `alert` is now `notice` and `event` is now `log`. An alarm record's
  `severity`, how bad the consequence is, is now `consequence_level`; an alert keeps its `severity`. An alert's `source` and `kind` are now
  `asset` and `detection`. Files, setups, alarms, API calls and queued messages with the old names still read. `GET /ops/alarms` sends
  `severity` too, and sinks `source` and `kind`, for now. In Python, `Alert(...)` and `AlarmRecord(...)` take only the new names.
  `sigint.alert.*` has a version 3 with the new classes: register it at every Relay before updating Sigint (areed145/relay#402). A trigger
  that looks for the class `alert` or `event` needs the new word; one for `alarm` doesn't change.
- The review check on a pull request fails when nothing was reviewed and warns when it was only skimmed, and the drills job runs every drill in Relay's `drill/`
  (areed145/relay#406). It prints how
  the review ended, in the review's own words (areed145/relay#419).
- The files every piece's terminal console shares are Relay's latest: a console can open with a person's own sign-in
  (areed145/relay#368). Nothing here uses it yet.
- The files every piece's terminal console shares are Relay's latest: a console can have the browser keep a line of text
  (areed145/relay#339). Nothing here uses it yet.
- The project pages, the README and the docs home say that alerts travel on Relay and assets come from Lattice (areed145/relay#290).
- The terminal console's Home starts with what needs a look, worst first and without the banner: a scheduler that fails or is late,
  open alerts, and assets with a problem or waiting for approval. A click or tap on a line opens its tab. The status line says how many
  there are, the footer has only the keys that do something here, `[` and `]` go to the tab before and after, and a column with nothing
  in it isn't shown. `sigint ops view home` has no banner either. Alerts stays on its alert when a new one comes, so a label goes to
  the one you were reading (#119).
- The terminal console has four tabs instead of seven: Home, Alerts, Assets and Runs. Assets says how each asset is, with the ones
  that have a problem first. The scheduler and the sinks are on Runs, where `T` sends the test alert. The list of detectors is in the
  docs and in `sigint ops view detectors`. Old names for `--tab` and in addresses still work (#116).
- The alarm KPIs leave out events that nobody was told about: a trial's, those of a monitor that
  was still learning, and what was over before its asset was watched (areed145/relay#221).

