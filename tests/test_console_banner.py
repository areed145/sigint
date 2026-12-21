"""The banner and the console's colors: the radar scope in the logo's colors, everything else in the shared
areed145 dark tokens."""

import io
import re
from pathlib import Path

from rich.console import Console

from sigint import console, termplot


def _render() -> str:
    buf = io.StringIO()
    console.print_banner(Console(file=buf, width=100, force_terminal=True, color_system="truecolor"))
    return buf.getvalue()


def _sgr(hex_color: str) -> str:
    r, g, b = (int(hex_color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    return f"38;2;{r};{g};{b}"


def test_banner_has_the_scope_lettering_and_version():
    from sigint import __version__

    out = _render()
    assert "██" in out and "┼" in out and "●" in out and f"v{__version__}" in out


def test_the_scope_is_seven_lines_with_a_color_for_every_character():
    assert len(console.MARK) == len(console.PAINT) == 7
    for line, paint in zip(console.MARK, console.PAINT, strict=True):
        assert len(line) == len(paint)
        for ch, key in zip(line, paint, strict=True):
            assert (ch == " ") == (key == " ")
            assert key == " " or key in console.MARK_COLORS


def test_banner_draws_the_green_lock_and_amber_lamp():
    out = _render()
    for key in ("b", "r", "x", "s", "L", "A"):
        assert _sgr(console.MARK_COLORS[key].split()[-1]) in out
    assert _sgr("#f87171") not in out  # the old red contact is gone


def test_chrome_uses_the_shared_dark_tokens():
    assert (console.CANVAS, console.PANEL, console.LINE) == ("#111217", "#181b1f", "#2c2f35")
    assert (console.INK, console.DIM) == ("#f3f1ee", "#9fa1ab")
    assert (console.ACCENT, console.ACCENT_SOFT) == ("#36e8ff", "#163237")
    assert (console.GOOD, console.WARN, console.BAD) == ("#4ade80", "#fbbf24", "#f87171")


def test_chart_series_follow_the_shared_order():
    # cyan, pink, green, orange, violet, amber
    assert termplot.SERIES_COLORS == ["#36e8ff", "#f17aa6", "#4fc28e", "#fb923c", "#b392f0", "#fbbf24"]


def test_colors_are_named_once():
    """The console's screens take every color from console.py, so a new look is a change in one place."""
    src = Path(console.__file__).parent
    for name in ("tui.py", "tui_onboard.py", "tui_explore.py", "cli.py", "ops.py", "view.py"):
        assert not re.findall(r"#[0-9a-fA-F]{6}\b", (src / name).read_text()), name
