"""Sigint on Relay: alerts out as ``sigint.<site>.alert.*``, triage labels back in from Dispatch.

Sigint's alerts are what Dispatch turns into cases, Conn shows and Seer reasons over. The Relay sink
publishes each alert transition, with the asset's Lattice id in ``entities`` and the fields of its alarm record
(:mod:`sigint.alarm_records`)::

    open      -> sigint.<site>.alert.opened
    escalate  -> sigint.<site>.alert.updated
    close     -> sigint.<site>.alert.closed

Every transition goes into an outbox in Sigint's state store first and is published from there in order, so an alert
raised while NATS is down is sent when it comes back, also after a restart, and each is stored once (its envelope id
is fixed when it is queued, and JetStream deduplicates on it). An alert's later transitions carry the correlation of
the message that opened it, so the case, the page and any command it leads to share one chain. Each later transition
also names the one before it as its causation (``updated`` and ``closed`` name the alert's previous message);
``opened`` comes from readings, not from a message, so it has none.

An alert that Relay refuses for what is in it, such as one that breaks the schema of its kind, would fail every time. It is
set aside with the reason, and the ones behind it go out: it stays in the state store (``GET /ops/sinks``), and it is a
dead letter on Relay (``relay.dlq.<site>.sigint.<site>.alert.*``), next to those no consumer could handle.

An alert that is a knock-on of another carries ``consequence_of`` (the id of the first alert in the chain),
``root_entity`` (what that one is about) and ``root_correlation`` (its chain of messages). It is still published: what
to do with it is up to whoever reads it. One that is the same alarm as another, seen another way, also carries ``same_as``, the
id of that one.

Dispatch's triage comes back the other way: ``work.<site>.case.triaged`` names the alert it started from, and the
decision's label (``true``, ``false``, ``consequential``) is put on the event, so the alarm's thresholds and KPIs learn
from every triage. Sigint reads the label; it never asks Dispatch anything.

At a hub, Relay also says when a site goes quiet and when it is back (``relay.<hub>.site.quiet`` and ``.back``). The
open alerts at a quiet site are marked stale: no readings are coming, so an alert that is still open there says what
was true when the site was last heard, not what is true now.

It also says which operating mode a site is in (``relay.<hub>.mode.changed``), and an alarm that doesn't apply in it is kept and
not sent (:mod:`sigint.modes`).

Lattice says there when a thing was retired (``lattice.<site>.entity.retired``), and when one is back. Sigint then reads its
assets from Lattice again, so that it stops watching what is gone and closes its alerts (relay#381).

When an alarm that takes two people is off or has a looser limit, and when it is back, that goes out as
``sigint.<site>.alarm.weakened`` and ``.restored``. What becomes of a change that waits for a second person
(:mod:`sigint.second_person`) is ``sigint.<site>.alarm_change.asked``, ``.agreed``, ``.turned_down``, ``.withdrawn`` and
``.lapsed``. They go through the same outbox.

As a sink URL (``--sink`` or ``SIGINT_SINKS``)::

    relay+nats://hub:4222?site=lake                   # user and password from SIGINT_NATS_USER / SIGINT_NATS_PASSWORD
    relay+nats://hub:4222?site=lake&labels=off        # publish only; don't listen for triage labels

Needs the ``relay`` extra (``pip install sigint-ops[relay]``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, urlparse

from .alarm_records import AlarmBook, class_now
from .alerts import Alert, normalize_severity

log = logging.getLogger("sigint.relay")

KINDS = {"open": "sigint.alert.opened", "escalate": "sigint.alert.updated", "close": "sigint.alert.closed"}
MAX_BYTES = 1_000_000  # NATS takes 1 MiB with the headers, and drops the connection over more
TRIAGED = "work.*.case.triaged"
SITES = "relay.*.site.*"
MODES = "relay.*.mode.changed"
THINGS = "lattice.*.entity.*"
THING_MODES = "relay.*.entity_mode.changed"


def kinds_path() -> str:
    """The kind files Sigint publishes (``sigint.alert.*``), to register with Relay: ``relay kinds --push``."""
    return str(files("sigint").joinpath("kinds"))


def alert_payload(a: Alert, book: AlarmBook) -> tuple[str, dict[str, Any], list[str]]:
    """``(kind, data, entities)`` for one alert transition."""
    d = a.details or {}
    entities = [e for e in d.get("entities") or [] if e]
    asset, monitor = d.get("asset") or a.asset, d.get("monitor") or a.detection
    fields = {
        "asset": asset,
        "monitor": monitor,
        "entity": entities[0] if entities else None,
        "detection": a.detection,
        "name": d.get("name") or asset,
    }
    rec = book.classify(**fields)
    kind = KINDS[a.transition] if a.transition in KINDS else "sigint.alert.updated"
    data: dict[str, Any] = {
        "alert_id": a.id,
        "monitor": monitor,
        "asset": asset,
        "severity": normalize_severity(a.severity),
        "score": float(a.peak_score),
        "summary": rec["summary"] or a.message,
        "class": rec["class"],
        "priority": rec["priority"],
        "started": a.start,
    }
    if a.threshold is not None:
        data["threshold"] = float(a.threshold)
    for k in ("record", "cause", "consequence", "response", "respond_within_s", "loss"):
        if rec.get(k) not in (None, ""):
            data[k] = rec[k]
    if d.get("time_to_threshold_s") is not None:
        data["time_to_threshold_s"] = float(d["time_to_threshold_s"])
    if d.get("reading"):
        data["reading"] = d["reading"]
    if d.get("conditions"):
        data["conditions"] = d["conditions"]
    if d.get("consequence_of"):
        data["consequence_of"] = d["consequence_of"]
        if d.get("root_entity"):
            data["root_entity"] = d["root_entity"]
    if d.get("same_as"):
        data["same_as"] = d["same_as"]
    if a.transition == "close":
        reason = d.get("close_reason") or "cleared"
        data = {"alert_id": a.id, "monitor": monitor, "asset": asset, "reason": reason, "ended": a.end, "class": rec["class"]}
    if book.site and (site := book.site(str(asset), list(d.get("tags") or []))):
        data["site"] = site  # one Sigint may watch several, and Relay's subject names only where it runs
    return kind, data, entities


def _causation(causation: str | None) -> dict[str, str]:
    """``causation`` as a keyword, when the installed relay-bus has the field (older ones forbid unknown fields)."""
    if not causation:
        return {}
    from relay import Envelope

    return {"causation": causation} if "causation" in Envelope.model_fields else {}


class Refused(ValueError):
    """Relay won't take this message, now or later: what is in it is wrong, not the connection."""


class Outbox:
    """Transitions waiting to be published, in a state store namespace, oldest first."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._lock = threading.Lock()

    def add(self, kind: str, data: dict[str, Any], entities: list[str], alert_id: str, env_id: str | None = None) -> str:
        """Queue one transition. ``env_id`` is the same when one that failed partway is queued again, so what the first
        try left behind isn't taken for an earlier message."""
        from relay import new_id

        env_id = env_id or new_id()
        with self._lock:
            corr = self.store.get(f"corr/{alert_id}")
            correlation = corr.decode() if corr and corr.decode() != env_id else None
            if kind == KINDS["open"] and corr is None:
                self.store.put(f"corr/{alert_id}", env_id.encode())
            last = self.store.get(f"last/{alert_id}")
            causation = last.decode() if last and last.decode() != env_id and kind != KINDS["open"] else None
            if kind == KINDS["close"]:
                self.store.delete(f"last/{alert_id}")
            else:
                self.store.put(f"last/{alert_id}", env_id.encode())
            msg = {
                "id": env_id,
                "kind": kind,
                "data": data,
                "entities": entities,
                "correlation": correlation,
                "causation": causation,
            }
            self.store.put(f"msg/{time.time_ns():020d}-{env_id}", json.dumps(msg).encode())
        return env_id

    def say(self, kind: str, data: dict[str, Any], entities: list[str], chain: str) -> None:
        """Queue something that isn't an alert's. ``chain`` ties it to those before it about the same: they share the
        correlation of the first, and each names the one before it as its cause."""
        from relay import new_id

        env_id = new_id()
        with self._lock:
            first, last = (v.decode() if (v := self.store.get(f"{k}/{chain}")) else None for k in ("corr", "last"))
            if first is None:
                self.store.put(f"corr/{chain}", env_id.encode())
            self.store.put(f"last/{chain}", env_id.encode())
            msg = {"id": env_id, "kind": kind, "data": data, "entities": entities, "correlation": first, "causation": last}
            self.store.put(f"msg/{time.time_ns():020d}-{env_id}", json.dumps(msg).encode())

    def correlation(self, alert_id: str) -> str | None:
        """The correlation of an alert's messages: the id of the one that opened it."""
        corr = self.store.get(f"corr/{alert_id}")
        return corr.decode() if corr else None

    def pending(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            keys = sorted(k for k in self.store.keys() if k.startswith("msg/"))
            return [(k, json.loads(v)) for k in keys if (v := self.store.get(k)) is not None]

    def done(self, key: str) -> None:
        with self._lock:
            self.store.delete(key)

    def put_aside(self, msg: dict[str, Any], why: str, key: str | None = None) -> None:
        """Keep a message that can't be sent, with ``why``, and take it out of the queue if it is there under ``key``. Doing
        it again, when the state store failed in between, changes nothing."""
        kept = msg | {"why": why, "at": datetime.now(UTC).isoformat(), "told": False}
        with self._lock:
            self.store.put(f"aside/{msg['id']}", json.dumps(kept).encode())
            if key is not None:
                self.store.delete(key)

    def set_aside(self) -> list[dict[str, Any]]:
        """What Relay refused, oldest first. ``told`` is whether it is a dead letter there yet."""
        with self._lock:
            keys = sorted(k for k in self.store.keys() if k.startswith("aside/"))
            return [json.loads(v) for k in keys if (v := self.store.get(k)) is not None]

    def why(self, env_id: str) -> str | None:
        """Why a message was set aside; None when it wasn't."""
        raw = self.store.get(f"aside/{env_id}")
        return str(json.loads(raw)["why"]) if raw else None

    def told(self, msg: dict[str, Any]) -> None:
        with self._lock:
            self.store.put(f"aside/{msg['id']}", json.dumps(msg | {"told": True}).encode())


class RelayLink:
    """A Relay connection on its own thread and event loop, so Sigint's synchronous runners can publish."""

    def __init__(
        self,
        servers: list[str],
        site: str,
        *,
        user: str | None = None,
        password: str | None = None,
        service: str = "sigint",
        relay: Any = None,
    ) -> None:
        self.servers, self.site, self.service = servers, site, service
        self._relay = relay
        self._opts = {k: v for k, v in {"user": user, "password": password}.items() if v}
        self._connecting = asyncio.Lock()  # alerts, labels and modes may each be the first to need it
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="sigint-relay", daemon=True)
        self._thread.start()

    def run(self, coro: Any, timeout: float = 15.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def relay(self) -> Any:
        if self._relay is None:
            from relay import Registry, Relay

            registry = Registry.from_paths([kinds_path()])
            self._relay = Relay(self.service, self.site, servers=self.servers, registry=registry, connect_options=self._opts)
        async with self._connecting:
            if not getattr(self._relay, "connected", True):
                await self._relay.connect(wait=5)
        return self._relay

    async def publish(self, msg: dict[str, Any]) -> None:
        """Publish one queued message. Raises :class:`Refused` when it can never be; anything else may pass later."""
        from nats.errors import MaxPayloadError

        relay = await self.relay()
        data = msg["data"]
        if "class" in data:  # queued by a Sigint from before the classes were renamed
            data = data | {"class": class_now(data["class"])}
        try:
            env = relay.envelope(
                msg["kind"],
                data,
                entities=msg["entities"],
                correlation=msg["correlation"],
                **_causation(msg.get("causation")),
            )
            env.id = msg["id"]  # fixed when queued, so a re-send after a failure is stored once
            relay.check(env)  # publishing checks it too, but there a wrong message can't be told from a failed connection
            if (size := len(env.encode())) > MAX_BYTES:
                raise ValueError(f"it is larger than Relay takes: {size} bytes")
        except (KeyError, TypeError, ValueError) as e:  # Relay's own errors, such as for another site's name, aren't these
            raise Refused(f"{type(e).__name__}: {e}") from e
        try:
            await relay.publish_envelope(env)
        except MaxPayloadError as e:
            raise Refused(f"it is larger than Relay takes: {e}") from e

    async def dead_letter(self, msg: dict[str, Any]) -> None:
        """Put a message that was set aside on this site's dead-letter stream, as Relay's client does for a consumer."""
        from relay import Kind

        relay = await self.relay()
        subject = str(Kind.parse(msg["kind"]).subject(self.site))
        body = {k: v for k, v in msg.items() if k not in ("why", "at", "told") and v is not None}
        body |= {"source": {"service": self.service, "site": self.site}, "time": msg["at"]}
        raw = json.dumps(body).encode()
        if len(raw) > 100_000:  # its size may be what is wrong with it
            raw = json.dumps(body | {"data": {"alert_id": msg["data"].get("alert_id")}}).encode()
        headers = {
            "Relay-Dlq-Reason": " ".join(msg["why"].split())[:500].encode(errors="replace").decode(),
            "Relay-Dlq-Subject": subject,
            "Relay-Dlq-Consumer": f"{self.service} (never published)",
            "Relay-Dlq-Site": self.site,
            "Relay-Dlq-Id": msg["id"],
            "Nats-Msg-Id": f"dlq-{msg['id']}",  # stored once, though its answer may be lost
        }
        await relay.js.publish(f"relay.dlq.{self.site}.{subject}", raw, headers=headers, timeout=5.0)

    async def consume(self, pattern: str, durable: str, handler: Callable[[Any], Any]) -> None:
        relay = await self.relay()
        await relay.consume(pattern, durable, handler, deliver="all")

    def close(self) -> None:
        if self._relay is not None:
            try:
                self.run(self._relay.close(), timeout=5)
            except Exception:  # closing must never raise on shutdown
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)


class RelaySink:
    """An alert sink that publishes on Relay through an outbox. See the module docstring."""

    def __init__(
        self, link: RelayLink, outbox: Outbox, book: AlarmBook | None = None, labels: bool = True, retry_every: float = 10.0
    ) -> None:
        self.link, self.outbox = link, outbox
        self.book = book if book is not None else AlarmBook.load()
        self.labels = labels
        self._flush_lock = threading.Lock()
        # what the state store could not take yet, oldest first
        self._unqueued: list[tuple[str, Alert]] = []
        self._retry: threading.Thread | None = None
        self._retry_lock = threading.Lock()
        self._stop = threading.Event()
        self.retry_every = retry_every

    @classmethod
    def from_url(cls, url: str) -> RelaySink:
        u = urlparse(url)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        site = q.get("site") or os.environ.get("SIGINT_SITE")
        if not site:
            raise ValueError("relay sink: give the site, as ?site=lake or SIGINT_SITE")
        scheme = u.scheme.split("+", 1)[1] if "+" in u.scheme else "nats"
        link = RelayLink(
            [f"{scheme}://{u.hostname}:{u.port or 4222}"],
            site,
            user=u.username or os.environ.get("SIGINT_NATS_USER"),
            password=u.password or os.environ.get("SIGINT_NATS_PASSWORD"),
        )
        from .setups import alarm_book
        from .state import make_store

        state = os.environ.get("SIGINT_STATE_URL", "sqlite:///sigint_state.db")
        store = make_store(state, namespace="relay_outbox")
        return cls(link, Outbox(store), alarm_book(state, q.get("alarms")), labels=q.get("labels", "on") != "off")

    @property
    def stopped(self) -> threading.Event:
        return self._stop

    # -- alerts out ------------------------------------------------------------------------------------------
    def send(self, a: Alert) -> None:
        from relay import new_id

        env_id = new_id()
        self._unqueued.append((env_id, a))  # first: whatever fails from here on, it is not lost
        try:
            self.flush()
            left = self.outbox.pending()
            why = self.outbox.why(env_id)
        except Exception:  # the state store failed: keep it here, and try again until the store is back
            self._start_retry()
            raise
        if left:
            self._start_retry()
        if why is not None:
            raise Refused(f"the alert was not sent, and is set aside: {why}")
        if any(msg["id"] == env_id for _, msg in left):  # though older ones may have gone out
            raise ConnectionError("Relay unreachable; the alert is queued and will be sent when it is back")

    def say(self, kind: str, data: dict[str, Any], entities: list[str], chain: str) -> None:
        """Publish something that isn't an alert, in its turn. It returns at once: whoever changed an alarm doesn't wait for
        Relay."""
        self.outbox.say(kind, data, entities, chain)
        self._start_retry(at_once=True)

    @staticmethod
    def _bare(a: Alert, env_id: str) -> dict[str, Any]:
        """The little that can be said of an alert whose message couldn't be put together."""
        d = a.details or {}
        data = {
            "alert_id": a.id,
            "monitor": d.get("monitor") or a.detection,
            "asset": d.get("asset") or a.asset,
            "summary": a.message,
        }
        return {
            "id": env_id,
            "kind": KINDS.get(a.transition, KINDS["escalate"]),
            "data": {k: str(v) for k, v in data.items()},
            "entities": [str(e) for e in d.get("entities") or [] if e],
        }

    def _put_aside(self, msg: dict[str, Any], why: str, key: str | None = None) -> None:
        self.outbox.put_aside(msg, why, key)
        data = msg.get("data") or {}
        log.error(
            "an alert was NOT sent, and is set aside: %s of %s on %s (%s): %s",
            msg.get("kind"),
            data.get("alert_id"),
            data.get("asset"),
            data.get("monitor"),
            why,
        )

    def _tell(self) -> None:
        """Make what was set aside a dead letter on Relay. One that fails is tried again with the next alert, and never holds
        one up."""
        for msg in self.outbox.set_aside():
            if not msg["told"]:
                try:
                    self.link.run(self.link.dead_letter(msg))
                except Exception as e:
                    log.warning("a refused alert (%s) is not in Relay's dead letters yet: %s", msg["id"], e)
                    return
                self.outbox.told(msg)

    def _queue(self, env_id: str, a: Alert) -> None:
        """Put one alert in the outbox, or aside when it can't be put together. Raises when the state store fails."""
        try:
            kind, data, entities = alert_payload(a, self.book)
            # plain JSON before it joins the queue (YAML reads an unquoted date as one, and numpy's numbers aren't JSON): what
            # can't be queued would hold up everything behind it
            data = json.loads(json.dumps(data, default=lambda o: o.item() if hasattr(o, "item") else str(o)))
        except (AttributeError, LookupError, TypeError, ValueError) as e:
            self._put_aside(self._bare(a, env_id), f"{type(e).__name__}: {e}")
            return
        if data.get("consequence_of") and (corr := self.outbox.correlation(data["consequence_of"])):
            data["root_correlation"] = corr
        self.outbox.add(kind, data, entities, a.id, env_id)

    def flush(self) -> int:
        """Publish what is queued, in order, and set aside what Relay will never take. Any other failure stops it, and what is
        left stays queued. Returns how many were sent."""
        n = 0
        with self._flush_lock:
            while self._unqueued:
                self._queue(*self._unqueued[0])
                self._unqueued.pop(0)
            for key, msg in self.outbox.pending():
                try:
                    self.link.run(self.link.publish(msg))
                except Refused as e:
                    self._put_aside(msg, str(e), key)
                    continue
                except Exception as e:
                    log.warning("relay publish failed (%d queued): %s", len(self.outbox.pending()), e)
                    break
                self.outbox.done(key)
                n += 1
            else:
                self._tell()  # after the alerts, which matter more
        return n

    def resume(self) -> None:
        """Send what was still waiting when Sigint last stopped, now and then every ``retry_every`` until it is out. It would
        otherwise wait for the next alert. For the process that runs the monitors, once: a sink made to be looked at doesn't."""
        self._start_retry(at_once=True)

    def _start_retry(self, at_once: bool = False) -> None:
        def body() -> None:
            wait = 0.0 if at_once else self.retry_every
            while not self._stop.wait(wait):
                wait = self.retry_every
                try:
                    self.flush()
                    with self._retry_lock:  # an alert queued from here on starts a thread of its own
                        if not self._unqueued and not self.outbox.pending():
                            self._retry = None
                            return
                except Exception as e:
                    log.warning("the state store failed, will try again (%d alerts not in it yet): %s", len(self._unqueued), e)

        with self._retry_lock:
            if self._retry is None:
                thread = threading.Thread(target=body, name="sigint-relay-retry", daemon=True)
                thread.start()  # before it is kept: one that can't start must not keep the next from trying
                self._retry = thread

    # -- labels in -------------------------------------------------------------------------------------------
    def listen(self, label: Callable[[str, str, str], Any]) -> None:
        """Consume Dispatch's triage decisions and call ``label(event_id, label, note)`` for each Sigint alert."""

        async def on(env: Any) -> None:
            apply_triage(env.data if isinstance(env.data, dict) else {}, label)

        self.link.run(self.link.consume(TRIAGED, f"sigint-labels-{self.link.site}", on))

    # -- sites -----------------------------------------------------------------------------------------------
    def watch_sites(self, stale: Callable[[str, str | None], Any]) -> None:
        """Call ``stale(site, since)`` when Relay's hub stops hearing a site, and ``stale(site, None)`` when it is back.
        Only a hub says so: elsewhere there is no such stream, and this raises."""

        async def on(env: Any) -> None:
            data = env.data if isinstance(env.data, dict) else {}
            if env.kind == "relay.site.quiet":
                stale(str(data["site"]), str(data["last_seen"]))
            elif env.kind == "relay.site.back":
                stale(str(data["site"]), None)

        self.link.run(self.link.consume(SITES, f"sigint-sites-{self.link.site}", on))

    def watch_modes(self, changed: Callable[[dict[str, Any]], Any]) -> None:
        """Call ``changed(data)`` with each ``relay.mode.changed``. Only a hub has them, as with :meth:`watch_sites`."""
        self._watch_modes(MODES, "modes", changed)

    def watch_thing_modes(self, changed: Callable[[dict[str, Any]], Any]) -> None:
        """The same with each ``relay.entity_mode.changed``. Apart, since a hub from before relay#344 has none."""
        self._watch_modes(THING_MODES, "thing-modes", changed)

    def watch_things(self, changed: Callable[[bool], Any]) -> None:
        """Call ``changed(True)`` when Lattice retires a thing or has a retired one back, and ``changed(False)`` when it says
        that one is new, merged or split. That matters only to who misses something, such as a sensor's replacement."""

        async def on(env: Any) -> None:
            data = env.data if isinstance(env.data, dict) else {}
            if env.kind == "lattice.entity.retired" or (env.kind == "lattice.entity.minted" and data.get("returned")):
                changed(True)
            else:
                changed(False)

        self.link.run(self.link.consume(THINGS, f"sigint-things-{self.link.site}", on))

    def _watch_modes(self, subject: str, name: str, changed: Callable[[dict[str, Any]], Any]) -> None:
        async def on(env: Any) -> None:
            if isinstance(env.data, dict) and env.data.get("site"):
                # telling the sinks waits for this connection, so it can't be done on its thread
                await asyncio.get_running_loop().run_in_executor(None, changed, env.data)

        self.link.run(self.link.consume(subject, f"sigint-{name}-{self.link.site}", on))

    def close(self) -> None:
        self._stop.set()
        self.link.close()


def apply_triage(data: dict[str, Any], label: Callable[[str, str, str], Any]) -> bool:
    """Put a triage decision's label on the Sigint event it came from. False when it wasn't Sigint's, or unknown."""
    source = data.get("source") or {}
    if not str(source.get("kind", "")).startswith("sigint.alert.") or not source.get("ref"):
        return False
    lab = data.get("label")
    if lab not in ("true", "false", "consequential"):
        return False
    note = f"triage: {data.get('decision')} by {data.get('by')} in case {data.get('case_id')}"
    if data.get("into"):
        note += f", into {data['into']}"
    if data.get("reason"):
        note += f": {data['reason']}"
    try:
        label(str(source["ref"]), lab, note)
    except KeyError:
        log.info("triage label for an event Sigint no longer has: %s", source["ref"])
        return False
    return True
