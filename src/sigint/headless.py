"""``sigint serve``: Sigint headless, as a service.

One process that, depending on its options:

* serves the REST API (``/docs``, ``/health``, the monitor endpoints) and the operations API (``/ops``: assets,
  events, labels, health, runs, tuning, sinks and onboarding, as JSON; see :mod:`sigint.ops`), always;
* runs the scheduler against a historian (``--source``), pulling every active asset each ``--every`` and forwarding
  events to the alert sinks (``--sink`` / ``SIGINT_SINKS``);
* serves the keyboard console at ``/``, in the browser (:mod:`sigint.terminal`, with the ``tui`` extra);
* serves the read-only diagnostics UI at ``/ui`` (``--ui``).

``sigint serve --source URL --once`` makes one scheduled pass and exits instead, for cron and CI.

Interactive use goes through the keyboard console (``sigint`` with no command), which can also connect to a running
``sigint serve`` (``sigint --connect URL``); this is the other way to run Sigint.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Any


def state_url(url: str | None = None) -> str:
    return url or os.environ.get("SIGINT_STATE_URL", "sqlite:///sigint_state.db")


@dataclass
class Headless:
    """The pieces ``sigint serve`` runs: the ASGI app, and the scheduler when there is a source."""

    app: Any
    url: str
    runner: Any = None
    beside: dict[str, Any] = field(default_factory=dict)  # a runner for each other historian, by its name
    ran: dict[str, dict] = field(default_factory=dict)  # what each of those last did
    every: str = "15min"
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    threads: dict[str, threading.Thread] = field(default_factory=dict)  # those of ``beside``
    runs: int = 0
    last: dict | None = None
    ops: Any = None
    error: str | None = None
    lattice: Any = None  # a LatticeAssets, when assets come from Lattice (Ops OS)
    settle: float = 2.0  # seconds from the first word of a change in Lattice to reading it: a thing goes with its parts
    _changed: threading.Event = field(default_factory=threading.Event)
    _maybe: threading.Event = field(default_factory=threading.Event)
    pause: float = 60.0  # seconds between reads for what is only new in Lattice: an asset can stay gone for good
    _syncing: threading.Lock = field(default_factory=threading.Lock)
    _due: threading.Event = field(default_factory=threading.Event)

    def sync_assets(self, due_only: bool = False) -> list[dict] | None:
        """Bring the Lattice assets in, the file's, each setup's and each alarm's (no-op without them). Never
        raises: the scheduler keeps the last good set."""
        if not self._syncing.acquire(blocking=not due_only):  # they are being read now, and a run doesn't wait for that
            return None
        try:
            return self._sync(due_only)
        finally:
            self._syncing.release()

    def _sync(self, due_only: bool) -> list[dict] | None:
        if self.ops is not None:
            from .single_alarms import whose

            try:
                got = self.ops.setups.sync(due_only=due_only)
            except Exception as e:  # the state store is busy or away: try again next time
                logging.getLogger("sigint.lattice").warning("setups not read: %s", e)
                got = {}
            for site, rows in got.items():
                for r in rows:
                    if self.ops.setups.failed(site, r):
                        logging.getLogger("sigint.lattice").warning("%s: %s: %s", whose(site), r["entity"], r["note"])
        if self.lattice is None or (due_only and not self.lattice.due()):
            return None
        try:
            return self.lattice.sync()
        except Exception as e:  # Lattice down: keep running what is registered, try again next time
            logging.getLogger("sigint.lattice").warning("lattice asset sync failed: %s", e)
            self.lattice.last_sync = time.time()
            return None

    def reread(self, sure: bool = True) -> None:
        """Something was retired in Lattice, or is back: read the assets again soon. Unless ``sure``, something else changed
        there, and they are read only if one of them misses what it watches. Returns at once."""
        (self._changed if sure else self._maybe).set()

    @property
    def runners(self) -> list[Any]:
        return [r for r in (self.runner, *self.beside.values()) if r is not None]

    def _sync_due(self) -> None:
        """Read what is due from Lattice in a thread of its own: reading one site's hundreds of assets takes longer than the
        other sites' alarms can wait."""
        while not self.stop.is_set():
            if self._due.wait(1.0):
                self._due.clear()
                self.sync_assets(due_only=True)

    def _misses(self) -> bool:
        return any(a.dropped or a.lost for a in self.runner.registry.all())

    def _reread(self) -> None:
        """Read the assets again each time :meth:`reread` asks, and close the alerts of what is gone: whoever retired a thing
        shouldn't hear of it for as long as ``refresh`` is."""
        last = float("-inf")
        while not self.stop.is_set():
            sure = self._changed.wait(1.0)
            if not sure and not (self._maybe.is_set() and time.monotonic() - last >= self.pause):
                continue
            self.stop.wait(self.settle)
            sure = sure or self._changed.is_set()  # one was retired meanwhile
            self._changed.clear()  # before reading: what changes from here on is read again
            self._maybe.clear()
            try:
                if not sure and not self._misses():
                    continue
                last = last if sure else time.monotonic()
                self.sync_assets()
                for r in self.runners:
                    r.close_unwatched()
            except Exception as e:  # the state store is busy: the next scheduled run does it
                logging.getLogger("sigint.lattice").warning("the assets couldn't be read again: %s", e)

    def start(self, max_runs: int | None = None, on_run: Any = None) -> None:
        """Start the scheduler in a background thread (no-op without a source)."""
        if self.runner is None:
            return
        for s in self.runner.events.sinks:
            if hasattr(s, "resume"):
                s.resume()

        def report(rep):
            self._due.set() if self.beside else self.sync_assets(due_only=True)
            self.runs += 1
            self.last = rep.summary()
            if on_run is not None:
                on_run(rep)

        def body():
            try:
                try:
                    self.sync_assets()
                finally:
                    ready.set()
                self.runner.loop(every=self.every, max_runs=max_runs, stop=self.stop, on_run=report)
            except BaseException as e:  # keep serving the API; the health check fails, and it and the UI show the error
                logging.getLogger("sigint.runner").exception("the scheduler has ended: nothing is watched until a restart")
                self.error = f"{type(e).__name__}: {e}"

        def body_of(name, runner):
            def done(rep):
                self.ran[name] = {"runs": self.ran.get(name, {}).get("runs", 0) + 1, "last": rep.summary()}
                if on_run is not None:
                    on_run(rep)

            try:
                ready.wait()
                runner.loop(every=self.every, max_runs=max_runs, stop=self.stop, on_run=done)
            except BaseException as e:
                logging.getLogger("sigint.runner").exception("the scheduler of the historian %s has ended", name)
                self.error = f"{type(e).__name__}: {e}"

        ready = threading.Event()  # the assets were read from Lattice once, by the first scheduler
        self.thread = threading.Thread(target=body, name="sigint-scheduler", daemon=True)
        self.thread.start()
        for name, runner in self.beside.items():
            t = threading.Thread(target=body_of, args=(name, runner), name=f"sigint-scheduler-{name}", daemon=True)
            self.threads[name] = t
            t.start()
        if self.beside:
            threading.Thread(target=self._sync_due, name="sigint-sync", daemon=True).start()
        threading.Thread(target=self._reread, name="sigint-reread", daemon=True).start()

    def close(self) -> None:
        self.stop.set()
        for t in (self.thread, *self.threads.values()):
            if t is not None:
                t.join(timeout=10)

    def failure(self) -> str | None:
        """Why nothing is being watched, though the process answers: the scheduler has ended without being told to, or
        its runs keep failing as a whole. One failed run may be a moment's lock, so it takes two in a row. It names only
        the kind of error, since anyone may ask."""
        s = self.told()
        if s["scheduler"] == "failed":
            return f"the scheduler has ended ({s['error']}): restart Sigint"
        if s["scheduler"] == "failing" and (worst := max(r.failures for r in self.runners)) >= 2:
            return f"the last {worst} runs failed ({s['error']}); trying again every {self.every}"
        return None

    def blind(self, historian: str | None = None) -> str | None:
        """Why no asset can be read, though the scheduler runs: each one's read or run failed, two runs in a row. The
        cause is mostly outside this process, such as a historian that is away, so a restart wouldn't help. It is asked of
        one historian, ``--source`` when none is named: a second site's that is away is no reason to say nothing is
        watched."""
        runner = self.runner if historian is None else self.beside[historian]
        if runner is None or runner.unread < 2:
            return None
        return (f"no asset could be read in the last {runner.unread} runs ({runner.unread_error}), so nothing "
                f"{'is being watched' if historian is None else f'in the historian {historian} is being watched'}"
                f"; trying again every {self.every}")

    def status(self) -> dict[str, Any]:
        running = self.thread is not None and self.thread.is_alive() and not self.stop.is_set()
        from .console import no_password

        error = self.error or (next((r.error for r in self.runners if r.error), None) if running else None)
        return {"scheduler": ("failing" if error else "running") if running else ("failed" if error else "off"),
                "source": no_password(name) if (name := getattr(getattr(self.runner, "source", None), "name", None)) else None,
                "every": self.every,
                "runs": self.runs, "last": self.last, "error": error,
                "unread_runs": self.runner.unread if self.runner is not None else 0,
                **({"historians": {n: {"source": no_password(r.reads), "runs": 0, "last": None, **self.ran.get(n, {}),
                                       "unread_runs": r.unread} for n, r in self.beside.items()}} if self.beside else {}),
                **({"lattice": {"last_sync": self.lattice.last_sync, "assets": self.lattice.last}}
                   if self.lattice is not None else {}),
                **({"setups": s} if self.ops is not None and (s := self.ops.setups.status()) else {})}

    def told(self) -> dict[str, Any]:
        """:meth:`status` for a route that asks for no key: an error by its kind alone, since its text can hold a host, a
        path or a password. The whole of it is in the log, and in ``GET /ops/scheduler`` behind the key."""
        s = self.status()
        s["error"] = _kind(s["error"])
        if "lattice" in s:
            rows = [{**r, "note": _kind(r["note"])} if r.get("result") in ("error", "waiting") and r.get("note") else r
                    for r in s["lattice"]["assets"] or []]
            s["lattice"] = {**s["lattice"], "assets": rows}
        return s


def _kind(error: str | None) -> str | None:
    """``ConnectionError`` of ``ConnectionError: http://...``."""
    return error.partition(":")[0] if error else None


def read_records(runner: Any) -> None:
    """Read the alarm records at start, so that a wrong one stops Sigint there and not at its first alert. A file that
    can't be opened doesn't: it is tried again when an alert needs it."""
    try:
        runner.events.load_book()
    except OSError as e:
        logging.getLogger("sigint.alarms").error("the alarm records can't be read: %s", e)


def build(url: str | None = None, source: str | None = None, every: str = "15min", ui: bool = False,
          sinks: list[str] | None = None, file: str | None = None, lattice_assets: str | None = None,
          historians: str | None = None, **runner_kw) -> Headless:
    """Build the app (API, ``/ops`` API, optional UI) and the scheduler for ``source``; nothing runs until
    :meth:`Headless.start`."""
    url = state_url(url)
    os.environ["SIGINT_STATE_URL"] = url  # the API's MonitorService reads it
    from .historians import load as load_historians
    from .ops import Ops
    from .service.app import create_app
    from .service.ops_api import cards_router, ops_router

    app = create_app()
    h = Headless(app=app, url=url, every=every)
    named = load_historians(historians)
    if named and not source:
        raise ValueError("--historians needs --source, the historian of every site whose setup names none")
    h.ops = Ops(url, file=file, source=source, sinks=sinks, scheduler=h.status, historians=named)
    if source:
        from .alerts import load_sinks
        from .runner import Runner

        snk = [s for _, s in load_sinks(sinks)] or None
        if named:
            reads = h.ops.historian()
            h.runner = Runner.from_url(url, reads, sinks=snk, every=every, mine=lambda a: reads.of(a) not in named, **runner_kw)
            h.beside = {n: h.runner.beside(n, partial(lambda name, a: reads.of(a) == name, n)) for n in named}
        else:
            h.runner = Runner.from_url(url, source, sinks=snk, every=every, **runner_kw)
        read_records(h.runner)
    if lattice_assets:
        from .lattice_assets import LatticeAssets

        h.lattice = LatticeAssets.from_file(lattice_assets, url)
    h.ops.setups.lattice = h.lattice.cfg if h.lattice is not None else None
    if h.runner is not None:
        h.ops.setups.books = h.runner.events.books
        h.ops.setups.refresh()
        listen_for_labels(h.runner.events.sinks, h.ops)
        watch_sites(h.runner.events, h.runner.registry)
        watch_modes(h.runner, beside=list(h.beside.values()))
        watch_things(h.runner.events.sinks, h.reread)
        h.ops.setups.say = partial(tell, h.runner.events.sinks)
    app.state.monitors.refuse = h.ops.setups.refuse_monitor
    app.state.headless = h
    app.state.ops = h.ops
    app.include_router(ops_router(h.ops))
    app.include_router(cards_router(h.ops))

    @app.get("/health/scheduler", include_in_schema=False)
    def scheduler_status():
        return h.told()

    if ui:
        from .service.ui import mount_ui

        mount_ui(app, h.ops)
    return h


def serve_console(app: Any, host: str, port: int, sign_in: bool = True, limit: int = 8, on: bool = True,
                  ui: bool = False) -> bool:
    """Serve the console at ``/``, driving this service over its own ``/ops``. False, and ``/`` goes to the
    diagnostics UI or the API's docs, when it is off or can't be."""
    from fastapi.responses import RedirectResponse

    def to_page():
        return RedirectResponse("ui/" if ui else "docs")

    app.add_api_route("/web", to_page, include_in_schema=False)
    mounted = False
    door = app.state.door
    if on and not (door.key or door.open):
        import logging

        logging.getLogger("sigint.service").info("no console at /: it uses SIGINT_API_KEY, and there is none")
    elif on:
        try:
            from .terminal import mount
            from .tui import MOVED, TABS
        except ImportError as e:
            import logging

            logging.getLogger("sigint.service").warning("the console in the browser needs the tui extra (%s)", e)
        else:
            key = os.environ.get("SIGINT_API_KEY")
            at = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
            url = f"http://{f'[{at}]' if ':' in at else at}:{port}"
            routes = app.router.routes
            before = len(routes)
            mount(app, piece="sigint", command=[sys.executable, "-m", "sigint.cli", "--url", url],
                  env={"SIGINT_API_KEY": key} if key else {}, token=key, sign_in=sign_in, tabs=[*TABS, *MOVED], limit=limit)
            routes[:] = routes[before:] + routes[:before]  # / is the console's, before the diagnostics UI's redirect
            mounted = True
    if not mounted:
        app.add_api_route("/", to_page, include_in_schema=False)
    return mounted


def listen_for_labels(sinks: list, ops: Any) -> int:
    """Start each Relay sink's triage-label listener, so declined cases label their events false (Ops OS)."""
    from .relay_link import RelaySink

    n = 0
    for s in sinks or []:
        if isinstance(s, RelaySink) and s.labels:
            try:
                s.listen(ops.label)
                n += 1
            except Exception as e:  # Relay may be down at start; alerts still queue, labels resume on restart
                import logging

                logging.getLogger("sigint.relay").warning("not listening for triage labels: %s", e)
    return n


def tell(sinks: list[Any], kind: str, data: dict[str, Any], entities: list[str], chain: str) -> None:
    """Publish on Relay what became of an alarm that was weakened, or of a change that waits for a second person."""
    from .relay_link import RelaySink

    for s in sinks or []:
        if isinstance(s, RelaySink):
            s.say(kind, data, entities, chain)


def watch_sites(events: Any, registry: Any) -> int:
    """Mark the open events at a site stale while Relay's hub can't hear it (Ops OS, relay#110)."""
    from .relay_link import RelaySink

    def stale(site: str, since: str | None) -> None:
        events.set_stale(since, lambda rec: site_of(rec, registry.get(rec.asset)) == site)

    n = 0
    for s in events.sinks or []:
        if isinstance(s, RelaySink):
            try:
                s.watch_sites(stale)
                n += 1
            except Exception as e:  # not at a hub, or Relay is down at start
                import logging

                logging.getLogger("sigint.relay").info("not watching for quiet sites: %s", e)
    return n


def watch_modes(runner: Any, again: float = 30.0, beside: list[Any] | None = None) -> int:
    """Keep the operating mode of each site, and of each thing with its own, as Relay's hub says it, and tell of what
    the old one held back (relay#48). Where that can't be heard yet, because Relay is down when Sigint starts, it is
    tried ``again`` until it can: a mode that is out of date silences alarms. Returns how many sinks it is heard from
    at once."""
    from .relay_link import RelaySink

    log = logging.getLogger("sigint.modes")

    def changed(data: dict[str, Any]) -> None:
        if runner.modes.put(data):
            log.info("%s is in mode %s", data.get("entity") or data["site"], data.get("mode"))
            if (runner.modes.now() - datetime.fromisoformat(data["said"])).total_seconds() < 300:
                for r in (runner, *(beside or [])):
                    r.release(read=True)
            # one said before may not be the last: Sigint was down and hears them all now, and its next run tells

    def keep_trying(sink: Any, watch: Any, what: str, wait: float) -> None:
        while not sink.stopped.wait(wait):
            try:
                watch(changed)
                log.info("hearing of %s now", what)
                return
            except Exception as e:
                log.debug("still not hearing of %s: %s", what, e)
                wait = min(wait * 2, 600.0)  # at a leaf nobody says them, and it never will

    n = 0
    if runner.modes is not None:
        runner.modes.asked = runner.modes.now()
    for s in (runner.events.sinks or []) if runner.modes is not None else []:
        if isinstance(s, RelaySink):
            heard = 0
            for watch, what in ((s.watch_modes, "operating modes"), (s.watch_thing_modes, "the modes of single things")):
                try:
                    watch(changed)
                    heard += 1
                except Exception as e:  # not at a hub, or an older one, or Relay is down at start
                    log.info("not hearing of %s, will try again: %s", what, e)
                    threading.Thread(target=keep_trying, args=(s, watch, what, again), name="sigint-modes", daemon=True).start()
            n += heard == 2
    return n


def watch_things(sinks: Any, changed: Any, again: float = 30.0) -> int:
    """Call ``changed()`` when Lattice says on Relay that a thing was retired or is back (relay#381). Where that can't be heard
    yet it is tried ``again``; until then the assets are read every ``refresh``, as they are anyway. Returns how many
    sinks it is heard from at once."""
    from .relay_link import RelaySink

    log = logging.getLogger("sigint.lattice")

    def keep_trying(sink: Any) -> None:
        wait = again
        while not sink.stopped.wait(wait):
            try:
                sink.watch_things(changed)
                log.info("hearing of what is retired in Lattice now")
                changed(True)  # it may have missed one
                return
            except Exception as e:
                log.debug("still not hearing of what is retired in Lattice: %s", e)
                wait = min(wait * 2, 600.0)

    n = 0
    for s in sinks or []:
        if isinstance(s, RelaySink):
            try:
                s.watch_things(changed)
                n += 1
            except Exception as e:  # Relay is down at start, or carries nothing of Lattice's
                log.info("not hearing of what is retired in Lattice, will try again: %s", e)
                threading.Thread(target=keep_trying, args=(s,), name="sigint-things", daemon=True).start()
    return n


def site_of(rec: Any, asset: Any = None) -> str | None:
    """The Relay site an event's readings come from: the asset's own ``site`` (``assets.yaml``), else the one its tags
    name (``<site>/<ref>``, as Relay's historian bridge writes them)."""
    named = asset.source.get("site") if asset is not None else None
    if named:
        return str(named)
    sites = {t.partition("/")[0] for t in rec.tags if "/" in t}
    return sites.pop() if len(sites) == 1 else None


def once(url: str | None = None, source: str = "", sinks: list[str] | None = None, historians: str | None = None,
         **runner_kw) -> int:  # fmt: skip
    """One scheduled pass over every active asset, for cron or CI: prints the run report as JSON and returns 0, or
    2 when an asset failed."""
    import json

    from .alerts import load_sinks
    from .historians import load as load_historians
    from .ops import Ops
    from .runner import Runner

    snk = [s for _, s in load_sinks(sinks)] or None
    named = load_historians(historians)
    reads = Ops(state_url(url), source=source, historians=named).historian() if named else source
    runner = Runner.from_url(state_url(url), reads, sinks=snk, **runner_kw)
    read_records(runner)
    for s in runner.events.sinks:
        if hasattr(s, "resume"):  # what an earlier pass couldn't send; here, because this process ends with the pass
            try:
                s.flush()
            except Exception as e:
                logging.getLogger("sigint.alerts").warning("alerts are still waiting to be sent: %s", e)
    rep = runner.run_once()
    print(json.dumps(rep.to_dict(), indent=2, default=str))
    return 2 if rep.failed else 0


def serve(host: str = "0.0.0.0", port: int = 8000, console: bool = True, console_sign_in: bool = True, consoles: int = 8,
          **kw) -> int:
    import uvicorn

    from .console import console as con

    h = build(**kw)
    served = serve_console(h.app, host, port, sign_in=console_sign_in, limit=consoles, on=console,
                           ui=bool(kw.get("ui")))
    from .service.app import exposure_warning

    warn = exposure_warning(host, open_console=served and not console_sign_in)
    parts = [f"console on http://{host}:{port}/"] if served else []
    parts += [f"API on http://{host}:{port}/docs"]
    if kw.get("ui"):
        parts.append(f"diagnostics UI on http://{host}:{port}/ui")
    if h.runner is not None:
        parts.append(f"scheduling every {h.every} from {', '.join(r.reads for r in h.runners)}")
    con.print("[sig.title]sigint serve[/]  " + "  ·  ".join(parts))
    h.start()
    try:
        if warn:
            con.print(f"[sig.warn]{warn}[/]")
        uvicorn.run(h.app, host=host, port=port)
    finally:
        h.close()
    return 0
