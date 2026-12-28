"""The keyboard console: Sigint's interactive interface, opened by ``sigint`` with no command.

(The other way to run Sigint is headless, ``sigint serve``: see :mod:`sigint.headless`.)

It opens on a splash of the ``sigint`` banner (any key skips it), then four tabs:

* **Home**: what needs a look, worst first, each line a way to its tab; the site at a glance (assets, runner, events)
  and the latest events.
* **Alerts**: events from the event log; the highlighted one is charted and explained below. ``t`` / ``f`` / ``k``
  label it real, false alarm or expected (``u`` clears), ``o`` shows only open events, ``s`` cycles the minimum
  severity.
* **Assets**: the registry and how each asset is, the ones with a problem first; the highlighted asset's last pull,
  errors, monitors and a sparkline per tag. ``a`` approves it (active), ``z`` pauses it, ``delete`` removes it and its
  monitors' state (after a confirmation).
* **Runs**: the scheduler, where events are forwarded (``--sink``, ``--sinks`` or ``SIGINT_SINKS``), and the run log.
  ``T`` sends a test alert through each sink and shows what was delivered.

``x`` opens Explore for the highlighted asset (or the ``--file``): charts with anomalies marked, a profile, the
process map from discovery, and threshold tuning (see :mod:`sigint.tui_explore`).

``n`` onboards assets (source, review, fit) and ``p`` starts or stops a scheduler inside the console, so a blank
state can be taken all the way to live monitoring here (see :mod:`sigint.tui_onboard`).

``1``-``4`` switch tabs, the arrow keys move, ``enter`` jumps to the detail pane, ``r`` refreshes, ``?`` shows the
keys and ``q`` quits. Built on `Textual <https://textual.textualize.io>`_ (``pip install 'sigint-ops[tui]'``); it
runs in the terminal, over SSH, with no server.

The console reads data and writes only Sigint's own state: labels, asset status, thresholds, and the assets and
monitors it onboards.
"""

from __future__ import annotations

import io
import threading
from collections.abc import Callable
from typing import Any

from rich.console import Console
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.theme import Theme as TextualTheme
from textual.widgets import DataTable, Footer, Header, Static, TabbedContent, TabPane

from .console import ACCENT, ACCENT_SOFT, BAD, CANVAS, DIM, GOOD, INK, LINE, NARROW, PANEL, THEME, WARN
from .panels import looks, needs
from .projects import Picking

# The shared areed145 dark tokens as a Textual theme, so Textual's own parts (the footer's keys, the tab underline,
# inputs, buttons and scrollbars) match the rest of the screen.
TEXTUAL_THEME = TextualTheme(
    name="areed145-dark", dark=True, primary=ACCENT, secondary=ACCENT, accent=ACCENT, foreground=INK,
    background=CANVAS, surface=PANEL, panel=PANEL, success=GOOD, warning=WARN, error=BAD,
    variables={"block-cursor-background": ACCENT_SOFT, "block-cursor-foreground": INK,
               "footer-key-foreground": ACCENT, "border": LINE, "border-blurred": LINE},
)
SEV_HEX = {"critical": f"bold {BAD}", "warning": WARN, "info": ACCENT}
LABEL_HEX = {"true": f"bold {BAD}", "false": INK, "known": DIM}
STATE_HEX = {"ok": GOOD, "stale": WARN, "read failing": BAD, "run failing": BAD, "monitor errors": BAD,
             "paused": DIM, "waiting for data": DIM}


def paint(renderable: Any, width: int) -> Text:
    """Render a rich renderable that uses Sigint's theme into plain styled Text that any rich host can show."""
    buf = io.StringIO()
    con = Console(theme=THEME, file=buf, width=max(40, width), force_terminal=True, color_system="truecolor",
                  highlight=False, markup=False)  # brackets in a tag or an asset are only text
    con.print(renderable)
    return Text.from_ansi(buf.getvalue().rstrip("\n"))


class Panel(Static):
    """A Static that re-renders its panel at its own width (on resize too).

    :meth:`show` draws a renderable made here; :meth:`fetch` draws one of the operations layer's views
    (:meth:`sigint.ops.Ops.view`) in a worker thread, so a slow view (data to load, a back-test, a server across the
    network) never holds the console up.
    """

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._make = None
        self._req: tuple | None = None
        self._gen = 0

    def _width(self) -> int:
        return (self.size.width or self.app.size.width) - 1

    def show(self, make) -> None:
        self._req = None
        self._gen += 1
        self._make = make
        self._paint()

    def fetch(self, ops: Any, name: str, wait: Any = None, done: Any = None, **params) -> None:
        """Draw ``ops.view(name, width, **params)`` here; ``wait`` shows meanwhile, ``done()`` runs once drawn."""
        self._make = None
        self._gen += 1
        self._req = (ops, name, params, done)
        if wait is not None:
            self.update(paint(wait, self._width()))
        self._fetch()

    def _fetch(self) -> None:
        if self._req is None:
            return
        ops, name, params, _ = self._req
        self._fetch_worker(self._gen, ops, name, params, self._width())

    @work(thread=True, exclusive=True, group="panel")
    def _fetch_worker(self, gen: int, ops: Any, name: str, params: dict, w: int) -> None:
        try:
            out = paint(ops.view(name, w, **params), w)
        except Exception as e:
            out = Text(f"could not draw this: {e.args[0] if e.args else type(e).__name__}", BAD)
        self.app.call_from_thread(self._fetched, gen, out)

    def _fetched(self, gen: int, out: Text) -> None:
        if gen != self._gen or self._req is None:
            return  # something newer was asked for meanwhile
        self.update(out)
        done = self._req[3]
        if done is not None:
            done()

    def _paint(self) -> None:
        if self._make is None:
            return
        w = self._width()
        try:
            self.update(paint(self._make(w), w))
        except Exception as e:  # keep the console up whatever one panel does
            self.update(Text(f"could not draw this: {type(e).__name__}: {e}", BAD))

    def on_resize(self) -> None:
        if self._req is not None:
            self._fetch()
        else:
            self._paint()


# the lists' columns, and the ones a phone's width shows, in order: the detail below has the rest
COLUMNS = {
    "alerts-table": (("id", "asset", "monitor", "severity", "start", "lasted", "peak / thr", "state", "label"),
                     ("asset", "severity", "start")),
    "assets-table": (("asset", "health", "status", "last data", "open", "24 h", "monitors", "template", "last run"),
                     ("asset", "health", "status")),
}
FOCUS = {"home": "#home-scroll", "alerts": "#alerts-table", "assets": "#assets-table", "runs": "#runs-scroll"}
TABS = list(FOCUS)
# the actions that aren't for every tab, with the tab they are for ("" where it is more than the tab that decides)
ON_TABS = {"label": "alerts", "toggle_open": "alerts", "cycle_severity": "alerts", "explain": "alerts", "asset_status": "assets",
           "remove_asset": "assets", "test_sinks": "runs", "explore": "", "scheduler": ""}
MOVED = {"health": "assets", "sinks": "runs", "detectors": "home"}  # tabs there used to be, and where to go now

HELP = f"""[b {ACCENT}]Keys[/]

  [b]1 2 3 4[/]      Home, Alerts, Assets, Runs; [b]\\[[/] and [b]][/] step
  [b]↑ ↓ PgUp PgDn[/] move in the list
  [b]enter[/]        jump to the detail pane (tab or esc to come back)
  [b]r[/]            refresh now
  [b]N[/]            another project, or all of them, when there are several
  [b]0[/]            go to another piece of Ops OS, when it is set up
  [b]n[/]            onboard assets: source, review, fit
  [b]p[/]            start / stop the scheduler (runs in this console)
  [b]x[/]            explore the highlighted asset (or --file): chart,
               profile, discover, tune

  [b {ACCENT}]Alerts[/]
  [b]t[/] real   [b]f[/] false alarm   [b]k[/] expected   [b]u[/] clear label
  [b]o[/]          only open events
  [b]s[/]          minimum severity: any, warning, critical
  [b]e[/]          jump to the explanation below the list

  [b {ACCENT}]Assets[/]
  [b]a[/] approve   [b]z[/] pause   [b]delete[/] remove (asks first)

  [b {ACCENT}]Runs[/]
  [b]T[/]          send a test alert through every sink

  [b]?[/] this help    [b]q[/] quit

Labels go to the monitor too, so Explore's Tune tab can use them.
Acknowledging and routing alerts happen downstream, not here.

[dim]press any key[/]"""


class HelpScreen(ModalScreen):
    DEFAULT_CSS = f"""
    HelpScreen {{ align: center middle; background: {CANVAS} 60%; }}
    HelpScreen > VerticalScroll {{ width: 72; max-width: 96%; height: auto; max-height: 96%; padding: 1 3; background: {PANEL};
                                   border: round {ACCENT}; }}
    """

    def compose(self) -> ComposeResult:
        yield VerticalScroll(Static(HELP))

    def on_key(self, event) -> None:
        if event.key not in ("up", "down", "pageup", "pagedown"):
            event.stop()
            self.dismiss()

    def on_click(self) -> None:
        self.dismiss()


class ConfirmScreen(ModalScreen):
    """A yes/no question: ``y`` answers yes, any other key no."""

    DEFAULT_CSS = f"""
    ConfirmScreen {{ align: center middle; background: {CANVAS} 60%; }}
    ConfirmScreen > Static {{ width: 64; max-width: 96%; padding: 1 3; background: {PANEL}; border: round {BAD}; }}
    """

    def __init__(self, question: Text):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        yield Static(self.question)

    def on_key(self, event) -> None:
        event.stop()
        self.dismiss(event.key == "y")


class SplashScreen(ModalScreen):
    """The ``sigint`` banner at launch; any key or ``seconds`` later it goes."""

    DEFAULT_CSS = f"""
    SplashScreen {{ align: center middle; background: {CANVAS}; }}
    SplashScreen > Static {{ width: auto; height: auto; padding: 1 4; background: {CANVAS}; }}
    """

    def __init__(self, seconds: float = 2.0):
        super().__init__()
        self.seconds = seconds

    def compose(self) -> ComposeResult:
        from .console import banner

        width = self.app.size.width
        yield Static(paint(banner(width=width), min(100, width - 8)))

    def on_mount(self) -> None:
        self.set_timer(self.seconds, self._close)

    def _close(self) -> None:
        if self.is_current:
            self.dismiss()

    def on_key(self, event) -> None:
        event.stop()
        self._close()

    def on_click(self) -> None:
        self._close()


class SigintTUI(Picking):
    TITLE = "sigint"
    OPEN_SAYS = ("alert is open", "alerts are open")
    ENABLE_COMMAND_PALETTE = False
    CSS = f"""
    Screen {{ background: {CANVAS}; }}
    Header {{ background: {PANEL}; color: {ACCENT}; }}
    Footer {{ background: {PANEL}; }}
    TabbedContent {{ height: 1fr; }}
    Tabs {{ background: {PANEL}; }}
    TabPane {{ padding: 0; }}
    DataTable {{ height: auto; max-height: 45%; background: {CANVAS}; border: round {LINE}; }}
    DataTable:focus {{ border: round {ACCENT}; }}
    DataTable > .datatable--header {{ background: {PANEL}; color: {INK}; text-style: bold; }}
    DataTable > .datatable--cursor {{ background: {ACCENT_SOFT}; }}
    .detail {{ height: 1fr; border: round {LINE}; background: {CANVAS}; padding: 0 1; }}
    .detail:focus-within {{ border: round {ACCENT}; }}
    #home-scroll, #runs-scroll {{
        height: 1fr; border: round {LINE}; padding: 0 1;
    }}
    #runner-panel, #sinks-panel, #asset-health {{ margin-bottom: 1; }}
    #status {{ height: 1; padding: 0 1; background: {PANEL}; color: {DIM}; }}
    """
    BINDINGS = [
        Binding("t", "label('true')", "real"),
        Binding("f", "label('false')", "false alarm"),
        Binding("k", "label('known')", "expected"),
        Binding("u", "label('clear')", "clear label"),
        Binding("o", "toggle_open", "open only"),
        Binding("s", "cycle_severity", "severity"),
        Binding("e", "explain", "explain"),
        Binding("a", "asset_status('active')", "approve"),
        Binding("z", "asset_status('paused')", "pause"),
        Binding("delete", "remove_asset", "remove"),
        Binding("T", "test_sinks", "test sinks"),
        Binding("x", "explore", "explore"),
        Binding("n", "onboard", "onboard"),
        Binding("p", "scheduler", "schedule"),
        Binding("r", "refresh", "refresh"),
        Binding("question_mark", "help", "keys"),
        Binding("q", "quit", "quit"),
        Binding("1", "tab('home')", "home", show=False),
        Binding("2", "tab('alerts')", "alerts", show=False),
        Binding("3", "tab('assets')", "assets", show=False),
        Binding("4", "tab('runs')", "runs", show=False),
        Binding("left_square_bracket", "step(-1)", "tab before", show=False),
        Binding("right_square_bracket", "step(1)", "tab after", show=False),
    ]

    def __init__(self, state_url: str | None = None, file: str | None = None, source: str | None = None,
                 refresh: float = 30.0, now: Any = None, splash: bool = True, sinks: list[str] | None = None,
                 sinks_file: str | None = None, ops: Any = None, tab: str = "home"):
        super().__init__()
        self.first_tab = MOVED.get(tab, tab)
        self.narrow: bool | None = None  # what the lists' columns were last laid out for
        self.register_theme(TEXTUAL_THEME)
        self.theme = TEXTUAL_THEME.name
        from .ops import Ops

        # everything the console reads, writes and draws goes through one operations layer: this process's state,
        # or a running `sigint serve` (sigint --connect URL)
        self.ops = ops if ops is not None else Ops(state_url, file=file, source=source, sinks=sinks,
                                                   sinks_file=sinks_file, now=now)
        self.url = self.ops.url
        if self.remote:
            self.switch_base = self.url
        self.every, self.splash = refresh, splash
        self.last_source, self.last_every = source or "", "15min"
        self.sched: dict[str, Any] | None = None  # the scheduler running in this console
        self.server_sched: dict | None = None  # the server's, with --connect
        self.events: list = []
        self.assets: list = []
        self.asset_health: dict[str, dict] = {}  # by asset
        self.open_only, self.min_sev = False, None
        self.filtered: tuple[bool, str | None] = False, None  # what the alerts shown were read with
        self.loaded = False  # whether anything was read yet
        self.unread = ""  # why the last read failed, or "" when it didn't
        self.needs: list[tuple[str, Text]] = []  # what Home says needs a look, each with the tab that has it
        self.health: dict = {}
        self.opened: list = []  # the open events

    @property
    def remote(self) -> bool:
        return bool(self.ops.remote)

    @property
    def sink_results(self) -> list[dict] | None:
        return self.ops.sink_results

    # ------------------------------------------------------------------ layout
    def compose(self) -> ComposeResult:
        yield Header(icon="")
        with TabbedContent(initial=self.first_tab, id="tabs"):
            with TabPane("1 Home", id="home"):
                yield Static(classes="choices")
                with VerticalScroll(id="home-scroll"):
                    yield Static(id="needs")
                    yield Panel(id="home-panel")
            with TabPane("2 Alerts", id="alerts"):
                yield Static(classes="choices")
                with Vertical():
                    yield DataTable(id="alerts-table", cursor_type="row", zebra_stripes=False)
                    with VerticalScroll(classes="detail", id="alert-scroll"):
                        yield Panel(id="alert-detail")
            with TabPane("3 Assets", id="assets"):
                yield Static(classes="choices")
                with Vertical():
                    yield DataTable(id="assets-table", cursor_type="row")
                    with VerticalScroll(classes="detail", id="asset-scroll"):
                        yield Panel(id="asset-health")
                        yield Panel(id="asset-detail")
            with TabPane("4 Runs", id="runs"):
                with VerticalScroll(id="runs-scroll"):
                    yield Panel(id="runner-panel")
                    yield Panel(id="sinks-panel")
                    yield Panel(id="runs-panel")
        yield Static(id="status")
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        self.sub_title = self._where()
        self._lay_out(self.size.width)
        if self.is_web:  # a page starts without the focus, and the footer would hide the list's keys
            self.call_after_refresh(setattr, self, "app_focus", True)
        self.action_refresh()
        if self.every:
            self.set_interval(self.every, self.action_refresh)
        self.query_one(FOCUS[self.first_tab]).focus()
        if self.splash:
            self.push_screen(SplashScreen(), self._splash_gone)

    def _splash_gone(self, _: Any) -> None:
        self.call_after_refresh(self.refresh_bindings)  # check_action put the footer's keys to sleep

    def _where(self) -> str:
        """The state or the server this console is on; in a browser, the address already says it."""
        return "" if self.is_web else self.ops.name

    def on_resize(self, event) -> None:
        self._lay_out(event.size.width)
        self.call_after_refresh(self.draw_choices)

    def _lay_out(self, width: int) -> None:
        """The lists' columns for this width, with the same rows on the same place when that changes them."""
        narrow = width < NARROW
        if narrow == self.narrow:
            return
        self.narrow = narrow
        for name, fill in (("alerts-table", self._event_rows), ("assets-table", self._asset_rows)):
            row = self._list(name).cursor_row
            fill()
            self._list(name).move_cursor(row=row)

    def _list(self, name: str) -> DataTable:
        return self.screen_stack[0].query_one(f"#{name}", DataTable)  # also while a dialog covers it

    def _fill(self, name: str, rows: dict[str, list]) -> None:
        """Fill a list, each row's cells given for every column. It has the columns this width shows, without those that are
        empty in every row. Text, never markup."""
        wide, few = COLUMNS[name]
        cells = {key: dict(zip(wide, (Text(c) if isinstance(c, str) else c for c in row))) for key, row in rows.items()}
        columns = [c for c in (few if self.narrow else wide)
                   if not rows or any(r[c].plain not in ("", "–") for r in cells.values())]
        t = self._list(name)
        if [k.value for k in t.columns] == columns:
            t.clear()
        else:
            t.clear(columns=True)
            for c in columns:
                t.add_column(c, key=c)
        for key, r in cells.items():
            t.add_row(*(r[c] for c in columns), key=key)

    # ------------------------------------------------------------------ data
    def _status(self, msg: str = "") -> None:
        f = []
        if self.open_only:
            f.append("open only")
        if self.min_sev:
            f.append(f"{self.min_sev}+")
        filt = f"  ·  filter: {', '.join(f)}" if f else ""
        if self.unread and self.remote:
            line = Text(self.unread, BAD)  # what the server does, and how much it holds, isn't known
        else:
            n = len(self.needs)
            says = f"{n} thing{'s' * (n != 1)} to look at" if n else "nothing needs you"
            says = self.unread or (says if self.tab == "home" else f"{len(self.events)} events{filt}")
            line = Text(says if self.loaded or self.unread else "reading", BAD if self.unread else ACCENT)
            line.append("  ·  ", DIM)
            line.append_text(self._sched_text())
        if msg:
            line.append("  ·  ", DIM)
            line.append(msg, DIM)
        self.query_one("#status", Static).update(line)

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "switch" and not isinstance(self.screen, ModalScreen):
            return super().check_action(action, parameters)  # from Explore and Onboard too: they are screens of their own
        if len(self.screen_stack) > 1 and action not in ("quit",):
            return False  # the main screen's keys sleep while onboarding or a dialog is open
        if action in ON_TABS and not self._takes(action, parameters):
            return False  # there is nothing here for it to act on, so it doesn't show
        return super().check_action(action, parameters)

    @property
    def tab(self) -> str:
        return self.screen_stack[0].query_one("#tabs", TabbedContent).active

    def _takes(self, action: str, parameters: tuple) -> bool:
        """Whether a key does something on this tab, to the row it is on."""
        if not self.screen_stack or not self.screen_stack[0].query("#tabs"):
            return False  # the screen isn't there yet
        if action == "scheduler":
            return not self.remote  # the server runs its own
        if action == "explore":
            return self._selected_asset() is not None or bool(self.ops.file)
        if self.tab != ON_TABS[action]:
            return False
        if action in ("label", "explain"):
            rec = self._current()
            return rec is not None and (parameters != ("clear",) or bool(rec.label))
        if action in ("asset_status", "remove_asset"):
            a = next((a for a in self.assets if a.id == self._selected_asset()), None)
            return a is not None and (action == "remove_asset" or a.status != parameters[0])
        return True

    def action_refresh(self) -> None:
        if len(self.screen_stack) > 1:
            return
        try:
            if self.remote:
                if not self.loaded:
                    self.ops.info()
                self.server_sched = self.ops.scheduler()
            self.projects_read(self.ops.projects())
            self._load_alerts()
            self._load_assets()
            self._read_opened()
        except Exception as e:  # a server that went away: say so and keep the last lists
            self._cant_read(e)
            return
        self.unread = ""
        if not self.loaded:
            self.loaded = True
            self.sub_title = self._where()
        self._draw_runs()
        self._draw_sinks()
        self._draw_needs()
        self._draw_home()
        self._status()

    def project_changed(self) -> None:
        self.events, self.assets = [], []  # the other project's: no row of it is held
        self.action_refresh()

    def _reread(self, load: Callable[[], None]) -> bool:
        """Read one list again after a key; whether that worked. When it didn't, the list stays and the status line says why."""
        if self.unread:  # back after a failure: every page is behind, not only this list
            self.action_refresh()
            return not self.unread
        try:
            load()
            self._read_opened()
        except Exception as e:
            self._cant_read(e)
            return False
        self._draw_needs()  # Home says what the key changed
        self._draw_home()
        return True

    def _read_opened(self) -> None:
        self.opened = self.ops.events(open_only=True, **self.of_project)  # whatever the Alerts tab is filtered to

    def _draw_needs(self) -> None:
        self.needs = needs(self.health, self.opened, self._sched_error())
        self.screen_stack[0].query_one("#needs", Static).update(looks(self.needs))

    def _cant_read(self, e: Exception) -> None:
        """Say that nothing could be read, and why. Every page says it when nothing was read before either."""
        why = str(e.args[0]) if e.args else type(e).__name__
        self.unread = why if why.startswith("can't reach") else f"can't read {self.url if self.remote else 'the state'}: {why}"
        if not self.loaded:
            said = Text(self.unread, BAD)
            for page in ("home-panel", "alert-detail", "asset-detail", "runner-panel"):
                self.query_one(f"#{page}", Panel).show(lambda w: said)
        self._status()

    def _load_alerts(self) -> None:
        t = self.query_one("#alerts-table", DataTable)
        keep = t.cursor_row
        held = self.events[keep].id if 0 <= keep < len(self.events) else None
        self.events = self.ops.events(open_only=self.open_only, severity=self.min_sev, **self.of_project)
        self.filtered = self.open_only, self.min_sev
        self._event_rows()
        if self.events:  # on the same alert wherever it is now, since t, f, k and u act on it
            ids = [r.id for r in self.events]
            t.move_cursor(row=ids.index(held) if held in ids else min(keep, len(ids) - 1))
            self._show_event(self.events[t.cursor_row])
        else:
            self.query_one("#alert-detail", Panel).show(
                lambda w: Text("No events here." if self.of_project or self.open_only or self.min_sev else
                               "Nothing in the event log yet. Events appear here once the scheduler has run: press p "
                               "here, or run `sigint serve --source ...` headless.", DIM))

    def _event_rows(self) -> None:
        from .panels import _duration, _when
        from .termplot import fmt_num

        rows: dict[str, list] = {}
        for r in self.events:
            peak = Text(fmt_num(r.peak_score), SEV_HEX.get(r.severity, ""))
            if r.threshold:
                peak.append(f" / {fmt_num(r.threshold)}", DIM)
            label = Text({"true": "real", "false": "false alarm", "known": "expected"}.get(r.label or "", "–"),
                         LABEL_HEX.get(r.label or "", DIM))
            state = Text("held back", DIM) if r.open and r.held else Text(r.state, f"bold {BAD}" if r.open else DIM)
            rows[r.id] = [
                Text(r.id[:7], ACCENT), r.asset, r.monitor, Text(f"● {r.severity}", SEV_HEX.get(r.severity, "")),
                _when(r.start), _duration(r.duration), peak,
                state, label]
        self._fill("alerts-table", rows)
        self.refresh_bindings()  # which keys show depends on the row

    def _load_assets(self) -> None:
        from .panels import worst_first

        t = self.query_one("#assets-table", DataTable)
        row = t.cursor_row
        held = self.assets[row].id if 0 <= row < len(self.assets) else None
        by_id = {a.id: a for a in self.ops.assets(**self.of_project)}
        self.health = self.ops.health(**self.of_project)
        health = [h for h in worst_first(self.health["assets"]) if h["asset"] in by_id]
        self.asset_health = {h["asset"]: h for h in health}
        ids = [*self.asset_health, *(i for i in by_id if i not in self.asset_health)]
        self.assets = assets = [by_id[i] for i in ids]
        self._asset_rows()
        if assets:  # on the same asset wherever it is now, since a, z and delete act on it
            t.move_cursor(row=ids.index(held) if held in ids else min(row, len(ids) - 1))
            self._show_asset(assets[t.cursor_row].id)
        else:
            self.query_one("#asset-health", Panel).show(lambda w: Text(""))
            self.query_one("#asset-detail", Panel).show(lambda w: Text("No assets yet: n onboards them.", DIM))

    def _asset_rows(self) -> None:
        from .panels import _when

        rows: dict[str, list] = {}
        for a in self.assets:
            fitted = sum(m.status == "fitted" for m in a.monitors)
            h = self.asset_health.get(a.id) or {}
            state, n, day = h.get("state", "–"), h.get("open_events", 0), h.get("events_24h", 0)
            rows[a.id] = [
                Text(a.id, ACCENT), Text(state, STATE_HEX.get(state, DIM)),
                Text(a.status, {"active": ACCENT, "review": WARN}.get(a.status, DIM)), _when(h.get("last_data")),
                Text(str(n), f"bold {BAD}" if n else DIM), Text(str(day), "" if day else DIM),
                f"{fitted}/{len(a.monitors)}", a.template or "generic", _when((a.last_run or {}).get("at"))]
        self._fill("assets-table", rows)
        self.refresh_bindings()

    def _draw_home(self) -> None:
        self.query_one("#home-panel", Panel).fetch(self.ops, "home", **self.of_project)

    # ------------------------------------------------------------------ onboarding and scheduling
    def action_onboard(self) -> None:
        from .tui_onboard import OnboardScreen

        self.push_screen(OnboardScreen(source=self.last_source), lambda _r: self._back_to_main())

    def _back_to_main(self) -> None:
        self.sub_title = self._where()
        self.call_after_refresh(self.action_refresh)

    def action_scheduler(self) -> None:
        if self.remote:
            self._status("the server runs its own scheduler: sigint serve --source URL")
            return
        if self.sched is not None and self.sched["thread"].is_alive():
            self.stop_scheduler()
            return
        from .tui_onboard import ScheduleScreen

        src = self.last_source
        if not src:  # an asset onboarded from a historian remembers where
            try:
                refs = [(a.source or {}).get("ref") for a in self.ops.assets()]
            except Exception as e:
                self._cant_read(e)
                return
            src = next((r[5:] if r.startswith("file:") else r for r in refs if r), "")
        self.push_screen(ScheduleScreen(src, self.last_every), lambda _r: self._back_to_main())

    def start_scheduler(self, source: str, every: str) -> str | None:
        """Start the in-console scheduler; returns an error message, or None."""
        from .assets import runnable
        from .runner import Runner

        if self.remote:
            return "the server runs its own scheduler: sigint serve --source URL"
        try:
            if not any(runnable(a) for a in self.ops.assets()):
                return "no active assets yet: press n to onboard some first"
            sinks = self.ops._sinks()
            runner = Runner.from_url(self.url, source, every=every, sinks=[s for _, s in sinks] or None)
            runner.events.load_book()
        except Exception as e:
            return f"can't open {source}: {e.args[0] if e.args else type(e).__name__}"
        for s in runner.events.sinks:
            if hasattr(s, "resume"):
                s.resume()
        stop = threading.Event()

        def body():
            try:
                runner.loop(every=every, stop=stop, on_run=lambda rep: self.call_from_thread(self._on_run, rep))
            except Exception as e:  # keep the console up; show why it stopped
                self.call_from_thread(self._sched_failed, f"{type(e).__name__}: {e}")

        th = threading.Thread(target=body, name="sigint-scheduler", daemon=True)
        self.sched = {"thread": th, "stop": stop, "source": source, "every": every, "runs": 0, "last": None, "runner": runner,
                      "error": None}
        self.last_source, self.last_every = source, every
        if not self.ops.source:
            self.ops.source = source  # for charts
        th.start()
        self._status(f"scheduler started: every {every} from {source}")
        return None

    def stop_scheduler(self) -> None:
        if self.sched is not None:
            self.sched["stop"].set()
            self._status("scheduler stopped")

    def _on_run(self, rep) -> None:
        if self.sched is None:
            return
        self.sched["runs"] += 1
        self.sched["last"] = rep.summary() if hasattr(rep, "summary") else {}
        self.action_refresh()

    def _sched_failed(self, msg: str) -> None:
        if self.sched is not None:
            self.sched["error"] = msg
            if self.health:
                self._draw_needs()
        self._status(f"scheduler stopped: {msg}")

    def _sched_error(self) -> str:
        """Why the scheduler, the server's or this console's, isn't running as it should, or ""."""
        if self.remote:
            s = self.server_sched or {}
            return str(s.get("error") or s["scheduler"]) if s.get("scheduler") in ("failed", "failing") else ""
        s = self.sched or {}
        if s.get("error"):
            return str(s["error"])
        runs = bool(s) and s["thread"].is_alive() and not s["stop"].is_set()
        return str(s["runner"].error) if runs and s["runner"].failures else ""

    def _sched_text(self) -> Text:
        if self.remote:
            s = self.server_sched or {}
            if s.get("scheduler") == "running":
                t = Text(f"● server scheduling every {s.get('every')}", ACCENT)
                t.append(f"  ·  {s.get('runs', 0)} runs", DIM)
                return t
            if s.get("scheduler") in ("failed", "failing"):
                return Text(f"■ server scheduler {s['scheduler']}: {s.get('error')}", BAD)
            return Text("○ server not scheduling (sigint serve --source)", DIM)
        s = self.sched
        if s is None or not s["thread"].is_alive() or s["stop"].is_set():
            if s is not None and s.get("error"):
                return Text("■ scheduler failed  ·  p restart", BAD)
            return Text("○ scheduler off  ·  p start", DIM)
        if s["runner"].failures:
            return Text(f"■ scheduler failing: {s['runner'].error}  ·  retries every {s['every']}", BAD)
        t = Text(f"● scheduling every {s['every']}", ACCENT)
        last = s.get("last") or {}
        t.append(f"  ·  {s['runs']} run{'s' if s['runs'] != 1 else ''}", DIM)
        if last.get("events"):
            t.append(f"  ·  {last['events']} event{'s' if last['events'] != 1 else ''} last run", WARN)
        if last.get("failed"):
            t.append(f"  ·  {len(last['failed'])} failing", BAD)
        return t

    def on_unmount(self) -> None:
        if self.sched is not None:  # widgets are gone: just tell the thread to stop
            self.sched["stop"].set()

    # ------------------------------------------------------------------ sinks
    def _draw_sinks(self) -> None:
        self.query_one("#sinks-panel", Panel).fetch(self.ops, "sinks")

    def action_test_sinks(self) -> None:
        if self.query_one("#tabs", TabbedContent).active != "runs":
            return
        self._status("sending a test alert through each sink…")
        self._test_sinks()

    @work(thread=True, exclusive=True, group="sinks")
    def _test_sinks(self) -> None:
        try:
            res = self.ops.test_sinks()
        except Exception as e:
            self.call_from_thread(self._status, f"sink test failed: {e}")
            return
        ok = sum(r["delivered"] for r in res)
        self.call_from_thread(self._draw_sinks)
        self.call_from_thread(self._status, f"test alert: {ok}/{len(res)} delivered")

    # ------------------------------------------------------------------ explore and asset actions
    def _selected_asset(self) -> str | None:
        tab = self.query_one("#tabs", TabbedContent).active
        if tab == "alerts":
            rec = self._current()
            return rec.asset if rec is not None and any(a.id == rec.asset for a in self.assets) else None
        if tab == "assets":
            t = self.query_one("#assets-table", DataTable)
            assets = self.assets
            if assets and t.cursor_row is not None and t.cursor_row < len(assets):
                return assets[t.cursor_row].id
        return None

    def action_explore(self) -> None:
        from .tui_explore import ExploreScreen

        aid = self._selected_asset()
        file = self.ops.file
        if aid is None and not file:
            self._status("highlight an asset on the Assets tab (or start with --file) to explore")
            return
        self.push_screen(ExploreScreen(self.ops, asset_id=aid, file=file), lambda _r: self._back_to_main())

    def action_asset_status(self, status: str) -> None:
        if self.query_one("#tabs", TabbedContent).active != "assets":
            return
        aid = self._selected_asset()
        if aid is None:
            return
        try:
            self.ops.set_status(aid, status)
        except Exception as e:
            self._status(f"can't: {e.args[0] if e.args else type(e).__name__}")
            return
        self._reread(self._load_assets)
        self._status(f"{aid} {'approved: active' if status == 'active' else 'paused'}")

    def action_remove_asset(self) -> None:
        if self.query_one("#tabs", TabbedContent).active != "assets":
            return
        aid = self._selected_asset()
        if aid is None:
            return

        def done(yes: bool | None) -> None:
            if yes:
                try:
                    self.ops.remove(aid)
                    self._status(f"removed {aid} and its monitors")
                except Exception as e:
                    self._status(f"can't remove {aid}: {e.args[0] if e.args else type(e).__name__}")
            self._back_to_main()

        self.push_screen(ConfirmScreen(Text.assemble(
            "Remove ", (aid, "bold"), " and its monitors' state?\n\nIts events stay in the event log. ",
            ("y", "bold"), " remove  ·  any other key keeps it")), done)

    def _draw_runs(self) -> None:
        self.query_one("#runner-panel", Panel).fetch(self.ops, "health", assets=False)
        self.query_one("#runs-panel", Panel).fetch(self.ops, "runs")

    # ------------------------------------------------------------------ alerts
    def _current(self):
        t = self.query_one("#alerts-table", DataTable)
        if not self.events or t.cursor_row is None or t.cursor_row >= len(self.events):
            return None
        return self.events[t.cursor_row]

    @on(DataTable.RowHighlighted, "#alerts-table")
    def _alert_highlighted(self, ev: DataTable.RowHighlighted) -> None:
        if not self.screen_stack:  # the terminal is closing
            return
        rec = self._current()
        self.refresh_bindings()
        if rec is not None:
            self._show_event(rec)

    def _show_event(self, rec) -> None:
        from rich.console import Group

        from .panels import event_header

        self.query_one("#alert-detail", Panel).fetch(
            self.ops, "event", id=rec.id, height=5,
            wait=Group(event_header(rec), Text("\n  loading the data around this event…", DIM)))

    def action_label(self, label: str) -> None:
        rec = self._current()
        if rec is None or self.query_one("#tabs", TabbedContent).active != "alerts":
            return
        try:
            self.ops.label(rec.id, None if label == "clear" else label)
        except Exception as e:
            self._status(f"can't label it: {e.args[0] if e.args else type(e).__name__}")
            return
        self._reread(self._load_alerts)
        word = {"true": "real", "false": "a false alarm", "known": "expected", "clear": "unlabelled"}[label]
        self._status(f"{rec.id[:7]} marked {word}")

    def action_toggle_open(self) -> None:
        self._filter(not self.open_only, self.min_sev)

    def action_cycle_severity(self) -> None:
        self._filter(self.open_only, {None: "warning", "warning": "critical", "critical": None}[self.min_sev])

    def _filter(self, open_only: bool, min_sev: str | None) -> None:
        """Show only these alerts, or keep the ones shown, and their filter, when they can't be read."""
        self.open_only, self.min_sev = open_only, min_sev
        if self._reread(self._load_alerts):
            self._status()
        else:
            self.open_only, self.min_sev = self.filtered  # the list's own: it can have been read and the assets not

    def action_explain(self) -> None:
        self.query_one("#alert-scroll").focus()

    # ------------------------------------------------------------------ assets
    @on(DataTable.RowHighlighted, "#assets-table")
    def _asset_highlighted(self, ev: DataTable.RowHighlighted) -> None:
        if not self.screen_stack:  # the terminal is closing
            return
        self.refresh_bindings()
        if ev.row_key is not None and ev.row_key.value:
            self._show_asset(ev.row_key.value)

    def _show_asset(self, asset_id: str) -> None:
        from .console import asset_view
        from .panels import asset_health

        a = next((x for x in self.assets if x.id == asset_id), None)
        if a is None:
            return
        h = self.asset_health.get(asset_id)
        self.query_one("#asset-health", Panel).show(lambda w: asset_health(h) if h else Text(""))
        self.query_one("#asset-detail", Panel).fetch(self.ops, "asset", id=asset_id, wait=asset_view(a, self.size.width))

    # ------------------------------------------------------------------ navigation
    def action_tab(self, tab: str) -> None:
        self.query_one("#tabs", TabbedContent).active = tab
        self.query_one(FOCUS[tab]).focus()

    def action_step(self, by: int) -> None:
        self.action_tab(TABS[(TABS.index(self.tab) + by) % len(TABS)])

    def action_look(self, tab: str) -> None:
        """Open the tab that has the rows a line on Home is about: for alerts, the open ones."""
        if tab == "alerts":
            self._filter(True, None)
        self.action_tab(tab)

    def action_detail(self) -> None:
        tab = self.query_one("#tabs", TabbedContent).active
        target = {"alerts": "#alert-scroll", "assets": "#asset-scroll"}.get(tab)
        if target:
            self.query_one(target).focus()

    @on(TabbedContent.TabActivated)
    def _tab_activated(self, ev: TabbedContent.TabActivated) -> None:
        if not self.screen_stack:  # the terminal is closing
            return
        pane = ev.pane.id if ev.pane is not None else None
        target = FOCUS.get(pane)
        self.refresh_bindings()
        if self.loaded or self.unread:
            self._status()
        if self.is_web and pane:
            self.open_url(f"#{pane}", new_tab=False)  # the page puts it in its address (static/terminal.html)
        if target and not (self.focused and ev.pane in self.focused.ancestors):
            self.query_one(target).focus()

    @on(DataTable.RowSelected)
    def _row_selected(self, ev: DataTable.RowSelected) -> None:
        self.action_detail()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def on_key(self, event) -> None:
        if event.key == "escape":
            self.action_tab(self.query_one("#tabs", TabbedContent).active)


def run_tui(state_url: str | None = None, file: str | None = None, source: str | None = None, refresh: float = 30.0,
            splash: bool = True, sinks: list[str] | None = None, sinks_file: str | None = None, ops: Any = None,
            tab: str = "home") -> int:
    """Open the console on ``state_url``, or, with ``ops`` (a :class:`sigint.ops.RemoteOps`), on a running server."""
    app = SigintTUI(state_url, file=file, source=source, refresh=refresh, splash=splash, sinks=sinks,
                    sinks_file=sinks_file, ops=ops, tab=tab)
    app.run()
    return app.return_code or 0  # 1 when it fell over
