"""The two ways to run Sigint: the keyboard console (`sigint`) and headless (`sigint serve`, optionally with --ui)."""

import asyncio
import html
import threading
from types import SimpleNamespace

import pandas as pd
import pytest

from sigint.assets import AssetRegistry, onboard
from sigint.cli import build_parser, main
from sigint.events import EventLog
from sigint.runner import FrameSource, Runner
from sigint.state import make_store


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    from sigint.scenarios import esp_wells

    tmp = tmp_path_factory.mktemp("site")
    sc = esp_wells(n_wells=3, days_=40)
    data = sc.data
    data.index.name = "timestamp"
    data.to_csv(tmp / "esp.csv")
    url = f"sqlite:///{tmp}/state.db"
    reg, store = AssetRegistry.from_url(url), make_store(url)
    onboard(data.loc[:"2026-01-20"], reg, store)
    r = Runner.from_url(url, FrameSource(data), workers=1, every="2D")
    for now in pd.date_range("2026-01-21", "2026-02-08", freq="2D", tz="UTC"):
        r.run_once(now=now)
    return {"url": url, "file": str(tmp / "esp.csv"), "data": data, "tmp": tmp}


# ---------------------------------------------------------------------------- command line
def test_command_line_has_only_the_console_and_headless_modes(capsys):
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "serve" in out and "mcp" in out and "--state" in out
    for gone in ("onboard", "assets", "alerts", "view", "tune", "discover", "detect", "benchmark"):
        with pytest.raises(SystemExit):
            build_parser().parse_args([gone])
    a = build_parser().parse_args(["--state", "memory://", "--file", "x.csv", "--no-splash"])
    assert a.cmd is None and a.file == "x.csv" and a.no_splash
    a = build_parser().parse_args(["serve", "--ui", "--source", "feed/", "--every", "1h", "--sink", "log"])
    assert a.cmd == "serve" and a.ui and a.source == "feed/" and a.every == "1h" and a.sink == ["log"]


def test_version(capsys):
    with pytest.raises(SystemExit):
        main(["--version"])
    assert "sigint" in capsys.readouterr().out


def test_no_command_opens_the_console(monkeypatch):
    seen = {}
    import sigint.tui

    monkeypatch.setattr(sigint.tui, "run_tui", lambda url, **kw: seen.update(url=url, **kw) or 0)
    assert main(["--state", "memory://", "--sink", "log", "--no-splash"]) == 0
    assert seen["url"] == "memory://" and seen["sinks"] == ["log"] and seen["splash"] is False


def test_mcp_help(capsys):
    with pytest.raises(SystemExit):
        main(["mcp", "--help"])
    assert "--transport" in capsys.readouterr().out


def test_benchmark_runner_is_a_module():
    from sigint.benchmarks.run import build_parser as bench

    a = bench().parse_args(["--datasets", "skab", "--limit", "2"])
    assert a.datasets == "skab" and a.limit == 2


# ---------------------------------------------------------------------------- headless
def test_headless_runs_the_scheduler_beside_the_api(tmp_path, site):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    (tmp_path / "feed").mkdir()
    site["data"].to_csv(tmp_path / "feed" / "history.csv")
    url = f"sqlite:///{tmp_path}/state.db"
    reg, store = AssetRegistry.from_url(url), make_store(url)
    onboard(site["data"].loc[:"2026-01-20"], reg, store)
    h = build(url, source=str(tmp_path / "feed"), every="1h", sinks=[f"jsonl:{tmp_path}/alerts.jsonl"],
              max_lookback="400D", first_lookback="400D")
    h.start(max_runs=1)
    h.thread.join(60)
    assert h.runs == 1 and h.error is None
    c = TestClient(h.app)
    assert c.get("/health").status_code == 200
    st = c.get("/health/scheduler").json()
    assert st["runs"] == 1 and st["every"] == "1h"
    assert c.get("/ui/").status_code == 404  # no --ui
    h.close()


def test_health_fails_when_the_scheduler_has_ended(tmp_path, site, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.setenv("SIGINT_API_KEY", "k")  # a health check has none
    h = build(f"sqlite:///{tmp_path}/s.db", source=site["file"], every="1h")
    c, go = TestClient(h.app), threading.Event()

    def loop(**kw):
        go.wait(30)
        raise RuntimeError("the store went away: redis://me:secret@store")

    monkeypatch.setattr(h.runner, "loop", loop)
    h.start()
    assert c.get("/healthz").json() == {"ok": True} and c.get("/health").json()["status"] == "ok"
    go.set()
    h.thread.join(30)
    r = c.get("/healthz")
    assert r.status_code == 503 and r.json()["ok"] is False
    assert "scheduler" in r.json()["detail"] and "RuntimeError" in r.json()["detail"]
    r = c.get("/health")
    assert r.status_code == 503 and r.json()["status"] == "failed" and "RuntimeError" in r.json()["detail"]
    r = c.get("/readyz")
    assert r.status_code == 503 and "RuntimeError" in r.json()["checks"]["scheduler"]
    assert r.json()["checks"]["readings"] != "ok"  # nobody knows
    st = c.get("/health/scheduler").json()  # still answers, to say why
    assert st["scheduler"] == "failed" and st["error"] == "RuntimeError"
    for path in ("/health", "/healthz", "/readyz", "/health/scheduler"):  # anyone may ask, so not what the error says (#111)
        assert "store went away" not in c.get(path).text and "secret" not in c.get(path).text
    assert "the store went away" in c.get("/ops/scheduler", headers={"X-API-Key": "k"}).json()["error"]

    class Assets:
        last_sync = 1.0
        last = [{"entity": "a", "result": "error", "note": "HTTPError: http://me:secret@lattice"},
                {"entity": "b", "result": "not found", "note": "Lattice has no single entity for it"}]

    h.lattice = Assets()
    rows = c.get("/health/scheduler").json()["lattice"]["assets"]
    assert [r["note"] for r in rows] == ["HTTPError", "Lattice has no single entity for it"]
    h.lattice = None
    h.close()


def test_health_fails_while_runs_keep_failing_and_recovers(tmp_path, site, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    h = build(f"sqlite:///{tmp_path}/s.db", source=site["file"], every="1h", ui=True)
    c, broken, slot, waiting = TestClient(h.app), [True], threading.Semaphore(0), threading.Semaphore(0)
    run_once, loop = h.runner.run_once, h.runner.loop

    def wait(_s):
        waiting.release()
        slot.acquire(timeout=30)

    def next_run():
        slot.release()
        assert waiting.acquire(timeout=30)

    monkeypatch.setattr(h.runner, "run_once", lambda **kw: 1 / 0 if broken[0] else run_once(**kw))
    monkeypatch.setattr(h.runner, "loop", lambda **kw: loop(**kw, wait=wait))
    h.start()
    assert waiting.acquire(timeout=30)
    st = c.get("/health/scheduler").json()
    assert st["scheduler"] == "failing" and "ZeroDivisionError" in st["error"]
    assert "scheduler failing" in c.get("/ui/").text
    assert c.get("/healthz").status_code == 200  # one failed run may be a moment's lock: the next one tells
    next_run()
    r = c.get("/healthz")
    assert r.status_code == 503 and "last 2 runs" in r.json()["detail"] and "ZeroDivisionError" in r.json()["detail"]
    assert c.get("/health").status_code == 503
    broken[0] = False
    next_run()
    assert c.get("/healthz").json() == {"ok": True}  # by itself, with no restart
    st = c.get("/health/scheduler").json()
    assert st["scheduler"] == "running" and st["error"] is None and st["runs"] == 1
    h.stop.set()
    slot.release()
    h.close()


def test_health_says_when_no_asset_can_be_read(tmp_path, site, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.assets import Asset, AssetRegistry
    from sigint.headless import build

    url = f"sqlite:///{tmp_path}/s.db"
    for i in ("A", "B"):
        AssetRegistry.from_url(url).put(Asset(id=i, tags={"x": f"{i}.x"}, status="active"))
    monkeypatch.setenv("SIGINT_API_KEY", "k")  # a health check has none
    h = build(url, source=site["file"], every="1h", retries=0, workers=1)
    c = TestClient(h.app)
    away, read = {"A", "B"}, h.runner.source.read

    def historian(tags, start, end):
        if tags[0][0] in away:
            raise ConnectionError("http://me:secret@historian refused")
        return read(tags, start, end)

    monkeypatch.setattr(h.runner.source, "read", historian)

    def run(n=1):
        h.runner.loop(every="1h", max_runs=n, wait=lambda s: None)
        return c.get("/readyz")

    assert c.get("/readyz").status_code == 200  # nothing has failed yet
    assert run().status_code == 200  # one may be a moment's: the next one tells
    r = run()
    assert r.status_code == 503 and r.json()["checks"]["scheduler"] == "ok"
    assert r.json()["detail"] == r.json()["checks"]["readings"]
    assert "last 2 runs" in r.json()["detail"] and "ConnectionError" in r.json()["detail"]
    assert "secret" not in r.text and "historian refused" not in r.text  # anyone may ask
    live = c.get("/healthz")  # the process is well, and a restart wouldn't bring the historian back
    assert live.status_code == 200 and live.json() == {"ok": False, "detail": r.json()["detail"]}
    old = c.get("/health")
    assert old.status_code == 200 and old.json()["status"] == "degraded" and not old.json()["ok"]
    assert old.json()["detail"] == r.json()["detail"]
    assert c.get("/health/scheduler").json()["unread_runs"] == 2
    away.discard("A")  # one that can be read is enough: the other's own health says the rest
    r = run()
    assert r.status_code == 200 and r.json() == {"ok": True, "checks": {"scheduler": "ok", "readings": "ok"}}
    assert c.get("/healthz").json() == {"ok": True} and c.get("/health").json()["status"] == "ok"

    monkeypatch.setattr(h.runner, "_run_asset", lambda i, now: 1 / 0)  # not the historian, and as blind
    assert "ZeroDivisionError" in run(2).json()["detail"]
    h.runner.registry.set_status("A", "paused")
    h.runner.registry.set_status("B", "paused")
    assert run().status_code == 200  # nothing is meant to be watched


def test_a_catch_up_that_reads_some_of_the_gap_is_not_blind(tmp_path):
    from sigint.assets import Asset, AssetRegistry
    from sigint.runner import FrameSource, Runner
    from sigint.state import MemoryStore

    reg = AssetRegistry(MemoryStore())
    reg.put(Asset(id="A", tags={"x": "x"}, status="active", cursor="2026-01-01"))
    source = FrameSource(pd.DataFrame({"x": 1.0}, index=pd.date_range("2026-01-01", "2026-01-05", freq="1h", tz="UTC")))
    r, read, until = Runner(reg, MemoryStore(), source, retries=0), source.read, pd.Timestamp("2026-01-03", tz="UTC")

    def historian(tags, start, end):
        if end > until:
            raise TimeoutError
        return read(tags, start, end)

    source.read = historian
    rep = r.run_once(now="2026-01-05")
    assert rep.failed == ["A"] and rep.rows[0]["rows_read"] and rep.unread() is None
    until = pd.Timestamp("2026-01-01", tz="UTC")
    assert r.run_once(now="2026-01-05").unread() == "TimeoutError"


def test_a_run_whose_assets_are_all_claimed_elsewhere_says_nothing_of_the_historian(tmp_path, site):
    from sigint.assets import Asset, AssetRegistry
    from sigint.headless import build

    url = f"sqlite:///{tmp_path}/s.db"
    AssetRegistry.from_url(url).put(Asset(id="A", tags={"x": "x"}, status="active"))
    h = build(url, source=site["file"], every="1h")
    with h.runner.store.lease("asset/A", owner="another runner"):
        h.runner.loop(every="1h", max_runs=3, wait=lambda s: None)
        assert h.runner.unread == 0
        h.runner.unread = 2
        h.runner.loop(every="1h", max_runs=1, wait=lambda s: None)
        assert h.runner.unread == 2


def test_console_shows_that_its_scheduler_is_failing(site):
    from types import SimpleNamespace

    from sigint.tui import SigintTUI

    app = SigintTUI(site["url"])
    app.sched = {"thread": threading.current_thread(), "stop": threading.Event(), "every": "1h", "runs": 0, "last": None,
                 "error": None, "runner": SimpleNamespace(failures=1, error="OSError: database is locked")}
    assert "database is locked" in app._sched_text().plain


def test_headless_without_a_source_is_just_the_api(tmp_path):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    h = build(f"sqlite:///{tmp_path}/s.db")
    h.start()
    assert h.runner is None and h.thread is None
    c = TestClient(h.app)
    assert c.get("/health/scheduler").json()["scheduler"] == "off" and c.get("/healthz").status_code == 200


def test_diagnostics_ui_pages(site, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    c = TestClient(build(site["url"], ui=True).app)
    assert c.get("/", follow_redirects=False).headers["location"] == "/ui/"
    for path, want in (("/ui/", "attention"), ("/ui/health", "Runner"), ("/ui/assets", "ESP-01"),
                       ("/ui/runs", "events"), ("/ui/alerts", "threshold")):
        r = c.get(path)
        text = html.unescape(r.text).replace("\xa0", " ")
        assert r.status_code == 200 and want in text and "<svg" in text, path
    rec = EventLog.from_url(site["url"]).query()[0]
    r = c.get(f"/ui/alerts/{rec.id[:7]}")
    assert r.status_code == 200 and rec.id[:7] in r.text
    assert c.get("/ui/alerts/zzzz").status_code == 404
    assert c.get("/ui/assets/ESP-01").status_code == 200 and c.get("/ui/assets/nope").status_code == 404
    assert "/ui" not in c.get("/openapi.json").text


def test_diagnostics_ui_honours_the_api_key(site, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.setenv("SIGINT_API_KEY", "k3y")
    c = TestClient(build(site["url"], ui=True).app)
    asked = c.get("/ui/health")
    assert asked.status_code == 401 and 'action="/ui/health"' in asked.text and "k3y" not in asked.text
    for path in ("/ui", "/ui/", "/ui/alerts", "/ui/alerts/x", "/ui/assets", "/ui/assets/x", "/ui/runs"):
        assert c.get(path).status_code == 401, path
    assert c.get("/ui/health?key=k3y").status_code == 401  # an address ends up in logs
    assert c.get("/ui/health", headers={"X-API-Key": "k3y"}).status_code == 200
    for wrong in ("", "nope", "k3\u00fd"):
        assert c.post("/ui/health", data={"key": wrong}).status_code == 401 and not c.cookies
    assert c.post("/ui/health", content=b"key=" + b"x" * 20_000).status_code == 413
    signed_in = c.post("/ui/health", data={"key": "k3y"}, follow_redirects=False)
    assert signed_in.status_code == 303 and signed_in.headers["location"] == "/ui/health"
    assert "httponly" in signed_in.headers["set-cookie"].lower()
    assert c.get("/ui/health").status_code == 200  # cookie kept


# ---------------------------------------------------------------------------- the console
def _run(coro):
    return asyncio.run(coro)


async def _wait(pilot, cond, n=600):
    for _ in range(n):
        await pilot.pause(0.05)
        if cond():
            return True
    return False


def test_console_explore_chart_profile_discover_tune(site, tmp_path):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    url = f"sqlite:///{tmp_path}/state.db"
    reg, store = AssetRegistry.from_url(url), make_store(url)
    onboard(site["data"].loc[:"2026-01-20"], reg, store)

    async def drive():
        app = SigintTUI(url, file=site["file"], refresh=0, splash=False)
        async with app.run_test(size=(140, 46)) as pilot:
            await pilot.pause(0.2)
            await pilot.press("3", "x")
            scr = app.screen
            assert type(scr).__name__ == "ExploreScreen" and scr.asset_id == "ESP-01"
            assert await _wait(pilot, lambda: scr.data is not None)
            await pilot.press("m", "c", "w")
            await pilot.pause(0.2)
            assert scr.mode == "overview" and scr.show_scores and scr.win_i == 1
            await pilot.press("2")
            assert await _wait(pilot, lambda: "profile" in scr.drawn)
            await pilot.press("3")
            assert await _wait(pilot, lambda: "discover" in scr.drawn, 1200)
            await pilot.press("4")
            assert await _wait(pilot, lambda: 0 in scr._tune, 1200)
            bt = scr._tune[0]
            assert not isinstance(bt, str), bt
            await pilot.press("a")
            await pilot.pause(0.1)
            applied = dict(scr.applied)
            await pilot.press("escape")
            await pilot.pause(0.2)
            assert app.screen is app.screen_stack[0]
            return applied, bt

    applied, bt = _run(drive())
    if bt.recommended is not None:
        name, value = next(iter(applied.items()))
        assert next(m for m in AssetRegistry.from_url(url).get("ESP-01").monitors if m.name == name).threshold == value


def test_console_explores_a_file_without_assets(site, tmp_path):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    path = tmp_path / "w.csv"
    site["data"][["ESP-01.intake_p", "ESP-01.discharge_p"]].iloc[:2000].to_csv(path)

    async def drive():
        app = SigintTUI(f"sqlite:///{tmp_path}/s.db", file=str(path), refresh=0, splash=False)
        async with app.run_test(size=(130, 44)) as pilot:
            await pilot.pause(0.2)
            await pilot.press("x")
            scr = app.screen
            assert scr.asset_id is None
            assert await _wait(pilot, lambda: scr.data is not None)
            await pilot.press("4")
            assert await _wait(pilot, lambda: 0 in scr._tune, 1200)
            await pilot.press("n")
            assert await _wait(pilot, lambda: 1 in scr._tune, 1200)
            return scr._tune

    tunes = _run(drive())
    assert tunes[0].name == "robust_z" and tunes[1].name == "ewma"


def test_console_asset_actions_and_sinks(site, tmp_path):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    url = f"sqlite:///{tmp_path}/state.db"
    reg, store = AssetRegistry.from_url(url), make_store(url)
    onboard(site["data"].loc[:"2026-01-20"], reg, store)
    sink = tmp_path / "alerts.jsonl"

    async def drive():
        app = SigintTUI(url, refresh=0, splash=False, sinks=[f"jsonl:{sink}"])
        async with app.run_test(size=(140, 46)) as pilot:
            await pilot.pause(0.2)
            await pilot.press("3", "z")
            await pilot.pause(0.1)
            assert AssetRegistry.from_url(url).get("ESP-01").status == "paused"
            await pilot.press("a")
            await pilot.pause(0.1)
            assert AssetRegistry.from_url(url).get("ESP-01").status == "active"
            await pilot.press("down", "delete")
            await pilot.pause(0.1)
            await pilot.press("n")  # anything but y keeps it
            await pilot.pause(0.1)
            assert "ESP-02" in AssetRegistry.from_url(url)
            await pilot.press("delete")
            await pilot.pause(0.1)
            await pilot.press("y")
            await pilot.pause(0.2)
            assert "ESP-02" not in AssetRegistry.from_url(url)
            await pilot.press("4", "T")
            assert await _wait(pilot, lambda: app.sink_results is not None)
            return app.sink_results, app.query_one("#tabs").active

    res, tab = _run(drive())
    assert [r["delivered"] for r in res] == [True] and sink.exists() and tab == "runs"


def test_no_key_ends_the_console_while_the_server_is_away(site, tmp_path, monkeypatch):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    url = f"sqlite:///{tmp_path}/state.db"
    reg, store = AssetRegistry.from_url(url), make_store(url)
    onboard(site["data"].loc[:"2026-01-20"], reg, store)

    async def drive():
        app = SigintTUI(url, refresh=0, splash=False, tab="alerts")
        async with app.run_test(size=(140, 46)) as pilot:
            assert await _wait(pilot, lambda: app.loaded)
            said = lambda: str(app.query_one("#status").render())  # noqa: E731
            app.events = events = [SimpleNamespace(id="e1", asset="ESP-01", label=None)]
            labeled: list = []
            away = True

            def read(*_, **__):
                if away:
                    raise ValueError("can't reach the server")
                return []

            def no_assets():
                raise ValueError("can't reach the server")

            monkeypatch.setattr(app.ops, "label", lambda *a: labeled.append(a))
            monkeypatch.setattr(app.ops, "events", read)
            for key in ("t", "o", "s", "o"):  # the first is saved, and only reading the list again fails
                await pilot.press(key)
                await pilot.pause(0.05)
                assert "can't reach the server" in said(), key
                assert app.events is events and (app.open_only, app.min_sev) == (False, None), key
            assert labeled == [("e1", "true")]

            away = False
            await pilot.press("o")
            await pilot.pause(0.05)
            assert app.open_only and "can't reach" not in said() and "filter: open only" in said()

            monkeypatch.setattr(app.ops, "assets", no_assets)
            await pilot.press("3", "z")
            await pilot.pause(0.05)
            assert "ESP-01 paused" in said() and "can't reach the server" in said()
            assert AssetRegistry.from_url(url).get("ESP-01").status == "paused"

            await pilot.press("p")  # it looks for the source in the assets
            await pilot.pause(0.05)
            assert len(app.screen_stack) == 1 and "can't reach the server" in said()
            assert "can't reach the server" in (app.start_scheduler("lake.csv", "15min") or "")
            await pilot.press("2", "o")  # the alerts are read, and the assets still aren't
            await pilot.pause(0.05)
            assert "can't reach the server" in said() and app.open_only == app.filtered[0] is False

    _run(drive())


def test_assets_puts_a_problem_first_and_stays_on_the_asset(site, tmp_path):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    url = f"sqlite:///{tmp_path}/state.db"
    reg, store = AssetRegistry.from_url(url), make_store(url)
    onboard(site["data"].loc[:"2026-01-20"], reg, store)
    now = pd.Timestamp.now(tz="UTC")

    def heard(asset_id: str, at: pd.Timestamp) -> None:
        r = AssetRegistry.from_url(url)
        a = r.get(asset_id)
        a.last_data = str(at)
        r.put(a)

    AssetRegistry.from_url(url).delete("ESP-03")
    heard("ESP-01", now)
    heard("ESP-02", now - pd.Timedelta("2D"))

    async def drive():
        app = SigintTUI(url, refresh=0, splash=False, tab="assets")
        async with app.run_test(size=(140, 46)) as pilot:
            await pilot.pause(0.3)
            t = app.query_one("#assets-table")
            assert [a.id for a in app.assets] == ["ESP-02", "ESP-01"]
            assert [str(c) for c in t.get_row_at(0)[:2]] == ["ESP-02", "stale"]
            said = str(app.query_one("#asset-health").render())
            assert "stale" in said and "(2d ago)" in said
            heard("ESP-02", now)  # it is well again, and the other has gone quiet
            heard("ESP-01", now - pd.Timedelta("2D"))
            await pilot.press("r")
            await pilot.pause(0.3)
            assert [a.id for a in app.assets] == ["ESP-01", "ESP-02"]
            assert app._selected_asset() == "ESP-02"  # so z would not pause the other one

    _run(drive())


@pytest.mark.parametrize("old, now", [("health", "assets"), ("sinks", "runs"), ("detectors", "home")])
def test_an_old_tab_opens_the_one_that_has_its_rows(site, monkeypatch, old, now):
    pytest.importorskip("textual")
    from sigint import tui

    async def drive():
        app = tui.SigintTUI(site["url"], refresh=0, splash=False, tab=old)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            assert app.query_one("#tabs").active == now

    _run(drive())
    seen = {}
    monkeypatch.setattr(tui, "run_tui", lambda *a, **kw: seen.update(kw))
    main(["--tab", old])
    assert seen["tab"] == old


# ---------------------------------------------------------------------------- the console in the browser
def _served(site, **kw):
    from fastapi.testclient import TestClient

    from sigint.headless import build, serve_console

    app = build(site["url"], ui=kw.get("ui", False)).app
    return serve_console(app, "0.0.0.0", 8098, **kw), TestClient(app)


def test_the_root_is_the_console_and_asks_for_the_key(site, monkeypatch):
    monkeypatch.setenv("SIGINT_API_KEY", "k3y")
    on, c = _served(site, ui=True)
    assert on and "terminal/static/js/textual.js" in c.get("/").text  # not the diagnostics UI's redirect
    assert c.get("/terminal/static/js/textual.js").status_code == 200
    assert c.get("/terminal/session").status_code == 401
    assert c.post("/terminal/session", json={"token": "nope"}).status_code == 401
    assert c.post("/terminal/session", json={"token": "k3y"}).status_code == 200
    assert c.get("/terminal/session").status_code == 200
    assert c.get("/ops/assets").status_code == 401  # the cookie opens the console, not the API
    assert c.get("/web", follow_redirects=False).headers["location"] == "ui/"
    assert c.get("/health").status_code == 200


def test_the_console_can_be_open_or_off(site, monkeypatch):
    monkeypatch.setenv("SIGINT_API_KEY", "k3y")
    _, c = _served(site, sign_in=False)
    assert c.get("/terminal/session").status_code == 200 and c.get("/ops/assets").status_code == 401
    on, c = _served(site, on=False)
    assert not on and c.get("/", follow_redirects=False).headers["location"] == "docs"
    assert c.get("/terminal/session").status_code == 404


def test_console_options_come_from_the_environment(monkeypatch):
    import sigint.headless
    from sigint.cli import main

    got: dict = {}
    monkeypatch.setattr(sigint.headless, "serve", lambda **kw: got.update(kw) or 0)

    def served(*args):
        main(["serve", *args])
        return got["console"], got["console_sign_in"], got["consoles"]

    assert served() == (True, True, 8)
    monkeypatch.setenv("SIGINT_CONSOLE_SIGN_IN", "false")
    monkeypatch.setenv("SIGINT_CONSOLES", "3")
    assert served() == (True, False, 3)
    assert served("--console-sign-in", "--no-console") == (False, True, 3)
    monkeypatch.setenv("SIGINT_CONSOLE", "0")
    assert served()[0] is False
    monkeypatch.setenv("SIGINT_CONSOLE", "nope")
    build_parser()  # the other commands still work
    with pytest.raises(SystemExit):
        served()


def test_url_and_tab(monkeypatch, capsys):
    import sigint.tui

    seen = {}
    monkeypatch.setattr(sigint.tui, "run_tui", lambda url, **kw: seen.update(kw) or 0)
    assert main(["--url", "http://localhost:8098", "--tab", "alerts"]) == 0
    assert seen["tab"] == "alerts" and seen["ops"].base == "http://localhost:8098"
    assert main(["--tab", "nope"]) == 2


@pytest.mark.parametrize("width", [48, 140])
def test_every_tab_fits_a_phone_and_a_desk(site, width):
    pytest.importorskip("textual")
    from sigint.tui import COLUMNS, FOCUS, SigintTUI

    async def drive():
        app = SigintTUI(site["url"], file=site["file"], refresh=0, splash=False, tab="alerts")
        async with app.run_test(size=(width, 34)) as pilot:
            await pilot.pause(0.3)
            table = app.query_one("#alerts-table")
            assert app.query_one("#tabs").active == "alerts" and app.focused is table
            for i, tab in enumerate(("home", "alerts", "assets", "runs"), 1):
                await pilot.press(str(i))
                await pilot.pause(0.3)
                w = app.query_one(FOCUS[tab])
                assert app.query_one("#tabs").active == tab and w.region.width <= width and w.max_scroll_x == 0, tab
            # turned, or the window dragged: other columns, on the same event
            table.move_cursor(row=2)
            before = app._current()
            await pilot.resize_terminal(188 - width, 34)
            await pilot.pause(0.1)
            wide, few = COLUMNS["alerts-table"]
            assert [k.value for k in table.columns] == [c for c in (wide if width == 48 else few) if c != "label"]  # none has one
            assert app._current() is before and table.cursor_row == 2 and table.row_count == len(app.events)

    _run(drive())


def test_home_says_what_needs_a_look_and_opens_it(site):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    async def drive():
        app = SigintTUI(site["url"], file=site["file"], refresh=0, splash=False)

        def keys() -> set[str]:
            return {b.binding.description for b in app.screen.active_bindings.values() if b.binding.show}

        async with app.run_test(size=(140, 40)) as pilot:
            assert await _wait(pilot, lambda: app.loaded)
            await pilot.pause(0.2)
            assert app.needs and f"{len(app.needs)} thing" in str(app.query_one("#status").render())
            assert not {"real", "approve", "test sinks", "alerts"} & keys()
            for tab in dict.fromkeys(tab for tab, _ in app.needs if tab):
                await pilot.press("1")
                app.min_sev = "critical"  # a filter that could hide what the line is about
                await pilot.pause(0.1)
                lines = ["".join(s.text for s in strip) for strip in app.screen._compositor.render_strips()]
                says = next(says.plain for at, says in app.needs if at == tab)
                row = next(i for i, line in enumerate(lines) if says in line)
                assert row < 10  # the news is at the top, with no banner over it
                await pilot.click(offset=(lines[row].index(says) + 1, row))
                await pilot.pause(0.2)
                assert app.tab == tab
                if tab == "alerts":
                    assert app.open_only and app.min_sev is None and all(e.open for e in app.events)
            await pilot.press("2")
            await pilot.pause(0.1)
            assert ({"real", "open only"} <= keys()) is bool(app.events) and "approve" not in keys()
            await pilot.press("right_square_bracket")
            await pilot.pause(0.1)
            assert app.tab == "assets" and "remove" in keys() and "real" not in keys()
            before = app.needs
            app.sched = {"error": None, "thread": SimpleNamespace(is_alive=lambda: False), "stop": threading.Event()}
            app._sched_failed("no disk")
            assert app.needs[0][1].plain == "the scheduler is failing: no disk" and len(app.needs) == len(before) + 1
            assert "Needs a look" in str(app.query_one("#needs").content.renderables[0])

    _run(drive())


def test_what_needs_a_look_is_worst_first():
    from sigint.panels import needs

    def asset(name, state="ok", status="active"):
        return {"asset": name, "state": state, "status": status}

    def alert(severity, held=False, sent=True, label=None):
        return SimpleNamespace(severity=severity, held=held, sent=sent, label=label)

    h = {"scheduler": {"last": "2026-01-20", "missed": 2},
         "assets": [asset("A", "stale"), asset("B", "read failing"), asset("C", "waiting for data", "review"), asset("D")]}
    alerts = [alert("warning"), alert("critical"), alert("critical", held=True), alert("critical", sent=False),
              alert("critical", label="false"), alert("critical", label="known")]
    said = [(tab, says.plain) for tab, says in needs(h, alerts, "no disk")]
    assert said == [("runs", "the scheduler is failing: no disk"), ("runs", "the runner is late: 2 runs missed"),
                    ("alerts", "1 critical alert is open"), ("assets", "B can't be read"), ("alerts", "1 alert is open"),
                    ("assets", "A has no new data"), ("assets", "1 asset waits for approval")]
    assert needs({"scheduler": {"last": "2026-01-20", "missed": 0}, "assets": [asset("D")]}, []) == []
    assert [tab for tab, _ in needs({"scheduler": {}, "assets": []}, [])] == [""]


def test_the_list_stays_on_its_alert_when_a_new_one_comes(site):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    async def drive():
        app = SigintTUI(site["url"], file=site["file"], refresh=0, splash=False, tab="alerts")
        async with app.run_test(size=(140, 40)) as pilot:
            assert await _wait(pilot, lambda: len(app.events) > 1)
            every = list(app.events)
            app.ops.events = lambda **_: every[1:]
            app.action_refresh()
            await pilot.pause(0.2)
            was = app._current()
            app.ops.events = lambda **_: every
            app.action_refresh()
            await pilot.pause(0.2)
            assert app._current().id == was.id and app.query_one("#alerts-table").cursor_row == 1

    _run(drive())


def test_brackets_in_the_data_are_only_text(tmp_path):
    pytest.importorskip("textual")
    from sigint.assets import Asset
    from sigint.tui import SigintTUI

    url = f"sqlite:///{tmp_path}/s.db"
    AssetRegistry.from_url(url).put(Asset(id="[/x] pump [b", tags={"[/t] flow": "[/t] flow"}, status="active"))

    async def drive():
        app = SigintTUI(url, refresh=0, splash=False, tab="assets")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.5)
            assert "[/x] pump [b" in str(app.query_one("#asset-detail").render())
            await pilot.press("delete")
            await pilot.pause(0.2)
            assert "[/x] pump [b" in str(app.screen.query_one("Static").render())

    _run(drive())


def test_brackets_in_a_pop_up_are_only_text():
    """Pop-ups read markup by default, and an asset's id is anyone's text."""
    import ast
    from pathlib import Path

    import sigint

    for f in Path(sigint.__file__).parent.glob("tui*.py"):
        for call in ast.walk(ast.parse(f.read_text())):
            if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "notify":
                plain = isinstance(call.args[0], ast.Constant) or any(k.arg == "markup" for k in call.keywords)
                assert plain, f"{f.name}:{call.lineno} shows data as markup"


def test_the_state_stores_password_is_never_shown():
    from sigint.console import no_password

    assert no_password("redis://:hunter2@redis:6379/0") == "redis://redis:6379/0"
    assert no_password("postgresql://me:p@ss@db/sigint") == "postgresql://db/sigint"
    assert no_password("sqlite:////data/a@b.db") == "sqlite:////data/a@b.db"
    assert no_password("memory://") == "memory://"


def test_console_goes_to_another_piece(tmp_path, monkeypatch):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    monkeypatch.setenv("OPS_OS_LINKS", "conn=http://nuc:8110,sigint=:8098")
    opened = []
    monkeypatch.setattr(SigintTUI, "open_url", lambda self, url, new_tab=True: opened.append(url))

    async def drive():
        app = SigintTUI(f"sqlite:///{tmp_path}/s.db", refresh=0, splash=False)
        async with app.run_test(size=(48, 34)) as pilot:
            await pilot.pause(0.2)
            await pilot.press("n")  # from onboarding, which has the whole screen
            await pilot.pause(0.2)
            await pilot.press("f9")
            assert type(app.screen).__name__ == "Switcher"
            await pilot.press("escape", "escape")
            await pilot.pause(0.2)
            await pilot.press("0", "2", "1")  # 2 is this one
            await pilot.pause(0.2)
            assert opened == ["http://nuc:8110"] and len(app.screen_stack) == 1

    _run(drive())


def test_home_changes_with_an_approval(site, tmp_path):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    url = f"sqlite:///{tmp_path}/state.db"
    reg, store = AssetRegistry.from_url(url), make_store(url)
    onboard(site["data"].loc[:"2026-01-20"], reg, store)
    a = reg.get("ESP-01")
    a.status = "review"
    reg.put(a)

    async def drive():
        app = SigintTUI(url, refresh=0, splash=False, tab="assets")
        async with app.run_test(size=(140, 40)) as pilot:
            assert await _wait(pilot, lambda: app.loaded)
            assert "1 asset waits for approval" in [says.plain for _, says in app.needs]
            app.query_one("#assets-table").move_cursor(row=[x.id for x in app.assets].index("ESP-01"))
            await pilot.pause(0.1)
            await pilot.press("a")
            await pilot.pause(0.1)
            assert "1 asset waits for approval" not in [says.plain for _, says in app.needs]

    _run(drive())


def test_a_row_or_tab_heard_after_the_terminal_closed_is_left_alone(site):
    """Textual takes the screens away before it has handled every message, so a late one finds none."""
    pytest.importorskip("textual")
    from textual.widgets import DataTable, TabbedContent
    from textual.widgets.data_table import RowKey

    from sigint.tui import SigintTUI

    async def drive():
        app = SigintTUI(site["url"], refresh=0, splash=False, tab="assets")
        async with app.run_test(size=(140, 46)) as pilot:
            assert await _wait(pilot, lambda: app.loaded)
            rows = {name: app.query_one(f"#{name}", DataTable) for name in ("alerts-table", "assets-table")}
            tabs = app.query_one("#tabs", TabbedContent)
            tab = TabbedContent.TabActivated(tabs, tabs.get_tab("alerts"))
        assert not app.screen_stack
        for name, heard in (("alerts-table", app._alert_highlighted), ("assets-table", app._asset_highlighted)):
            heard(DataTable.RowHighlighted(rows[name], 0, RowKey("ESP-01")))
        app._tab_activated(tab)

    asyncio.run(drive())
