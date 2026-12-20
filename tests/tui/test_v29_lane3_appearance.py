"""v2.9 lane 3, docs/08 section 11 scene 13 (theme System with a light / dark / silent terminal)
and the Appearance page: the light theme's tokens, OSC 11, a theme change at once in the whole app,
glyphs in use and why, and a live glyph change."""

from __future__ import annotations

import os
import pty
import threading
import time

import pytest

from pepo.tui import glyphs, termtheme, termwidth
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.theme import DARK_TO_LIGHT, LIGHT_TOKENS, PEPO_DARK, PEPO_LIGHT, TOKENS, lighten_style
from pepo.tui.widgets.palette import collect
from tests.tui.glyphcheck import glyph_mode
from tests.tui.v29_lane3 import loaded, make_app, new_client, ready, settle

# ------------------------------------------------------------------ the light theme


def lum(h: str) -> float:
    r, g, b = (int(h.lstrip("#")[i : i + 2], 16) / 255 for i in (0, 2, 4))

    def f(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def ratio(a: str, b: str) -> float:
    la, lb = sorted((lum(a), lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


# every token that is drawn as text, and the backgrounds it can sit on
TEXT = (
    "section-label",
    "section-title",
    "fold-mark",
    "field-text",
    "status-working",
    "status-needs",
    "status-waiting",
    "status-done",
    "status-failed",
    "status-idle",
    "speaker-you",
    "speaker-bot",
    "speaker-tool",
)
ROWS = (
    "pane-main",
    "pane-sidebar",
    "pane-bar",
    "pane-row-focus",
    "pane-row-select",
    "pane-row-hover",
)


def test_the_light_theme_has_the_same_token_names_and_is_light():
    assert set(LIGHT_TOKENS) == set(TOKENS)
    assert PEPO_LIGHT.dark is False and PEPO_DARK.dark is True
    assert set(PEPO_LIGHT.variables) == set(PEPO_DARK.variables)
    assert lum(LIGHT_TOKENS["pane-main"]) > 0.8 and lum(TOKENS["pane-main"]) < 0.05


@pytest.mark.parametrize("token", TEXT)
def test_every_text_token_reads_at_4_5_to_1_on_the_rows_it_is_drawn_on(token):
    for bg in ROWS:
        assert ratio(LIGHT_TOKENS[token], LIGHT_TOKENS[bg]) >= 4.5, (token, bg)
    for bg in ("field",) if token == "field-text" else ():
        assert ratio(LIGHT_TOKENS[token], LIGHT_TOKENS[bg]) >= 4.5


def test_default_text_and_button_text_read_in_light():
    fg = PEPO_LIGHT.foreground
    for bg in (*ROWS, "field", "button", "badge-key", "field-focus"):
        assert ratio(fg, LIGHT_TOKENS[bg]) >= 4.5, bg
    assert ratio(LIGHT_TOKENS["pane-main"], LIGHT_TOKENS["focus-bar"]) >= 4.5  # on a main button
    assert ratio(LIGHT_TOKENS["speaker-you"], LIGHT_TOKENS["button"]) >= 4.5


def test_dark_values_that_are_equal_have_equal_light_twins():
    by_value: dict[str, set[str]] = {}
    for name, value in TOKENS.items():
        by_value.setdefault(value.lower(), set()).add(LIGHT_TOKENS[name])
    assert all(len(twins) == 1 for twins in by_value.values())


def test_lighten_style_swaps_dark_token_colors_only():
    from rich.style import Style

    out = lighten_style(Style(color=TOKENS["section-label"], bgcolor=TOKENS["button"], bold=True))
    assert out.color.get_truecolor().hex == LIGHT_TOKENS["section-label"]
    assert out.bgcolor.get_truecolor().hex == LIGHT_TOKENS["button"]
    assert out.bold
    plain = Style(color="green")  # an ANSI color is the terminal's, not ours
    assert lighten_style(plain) == plain
    assert DARK_TO_LIGHT["#ffffff"] == LIGHT_TOKENS["section-title"]


# ------------------------------------------------------------------ OSC 11


@pytest.mark.parametrize(
    "reply,light",
    [
        (b"\x1b]11;rgb:ffff/ffff/ffff\x1b\\", True),
        (b"\x1b]11;rgb:0000/0000/0000\x07", False),
        (b"\x1b]11;rgb:fd/f6/e3\x07", True),  # solarized light
        (b"\x1b]11;rgb:00/2b/36\x1b\\", False),  # solarized dark
        (b"\x1b]11;#1e1e1e\x07", False),
    ],
)
def test_osc11_replies_pick_light_or_dark(reply, light):
    assert termtheme.is_light(termtheme.parse_reply(reply)) is light


@pytest.mark.parametrize(
    "junk", [b"", b"hello", b"\x1b]11;rgb:zz/00/00\x07", b"\x1b]11;rgb:1/2\x07"]
)
def test_osc11_garbage_is_no_answer(junk):
    assert termtheme.parse_reply(junk) is None
    assert termtheme.choose(None) == "dark"


def fake_terminal(reply: bytes | None, cpr: bool = True):
    """A pty whose far end answers what a terminal would: returns (fd of the app side, join)."""
    master, slave = pty.openpty()

    def run() -> None:
        end = time.monotonic() + 1.0
        buf = b""
        while time.monotonic() < end and b"\x1b[6n" not in buf:
            try:
                buf += os.read(master, 256)
            except OSError:
                return
        if reply:
            os.write(master, reply)
        if cpr:
            os.write(master, b"\x1b[1;1R")

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return master, slave, th


@pytest.mark.parametrize(
    "reply,cpr,want",
    [
        (b"\x1b]11;rgb:ffff/ffff/ffff\x1b\\", True, "light"),
        (b"\x1b]11;rgb:1111/1111/1111\x1b\\", True, "dark"),
        (
            None,
            True,
            "dark",
        ),  # only the cursor answer comes back: the terminal does not know OSC 11
        (None, False, "dark"),  # nothing at all
    ],
)
def test_ask_tty_reads_a_real_pty(monkeypatch, reply, cpr, want):
    monkeypatch.delenv("PYTEST_CURRENT_TEST")  # the guard that keeps tests off real terminals
    master, slave, th = fake_terminal(reply, cpr)
    try:
        t0 = time.monotonic()
        rgb = termtheme.ask_tty(timeout=0.4, fd_in=slave, fd_out=slave)
        elapsed = time.monotonic() - t0
    finally:
        th.join(2)
        os.close(master)
        os.close(slave)
    assert termtheme.choose(rgb) == want
    if reply is None and cpr:
        assert elapsed < 0.3  # it did not wait for the timeout
    if not cpr and reply is None:
        assert elapsed >= 0.35  # waited the whole time, then gave up


def test_not_a_tty_is_no_answer(tmp_path):
    f = open(tmp_path / "x", "w+")  # noqa: SIM115
    assert termtheme.ask_tty(fd_in=f.fileno(), fd_out=f.fileno()) is None
    f.close()


# ------------------------------------------------------------------ scene 13: System


@pytest.fixture
def terminal_says(monkeypatch):
    termtheme.reset_for_tests()

    def say(rgb):
        monkeypatch.setattr(termtheme, "ask_background", lambda: rgb)

    yield say
    termtheme.reset_for_tests()


@pytest.mark.parametrize(
    "answer,theme",
    [((1.0, 1.0, 1.0), "pepo-light"), ((0.05, 0.05, 0.08), "pepo-dark"), (None, "pepo-dark")],
)
async def test_scene13_system_follows_the_terminal_background(terminal_says, answer, theme):
    terminal_says(answer)
    client = new_client()  # theme "system" is the default
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await loaded(app)
        await settle(pilot, lambda: app.theme == theme)


async def test_a_forced_theme_ignores_the_terminal(terminal_says):
    terminal_says((1.0, 1.0, 1.0))
    client = new_client()
    client.settings.theme = "dark"
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(app, pilot)
        assert app.shell.settings.theme == "dark"
        assert app.theme == "pepo-dark"


# ------------------------------------------------------------------ the page


async def open_appearance(app, pilot):
    await loaded(app)
    next(i for i in collect(app) if i.key == "act:settings:appearance").run(app)
    await settle(pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded)
    return app.screen


def hexes(app) -> set[str]:
    import re

    return set(re.findall(r"#[0-9a-f]{6}", app.export_screenshot()))


async def test_a_theme_change_applies_at_once_to_the_whole_app(terminal_says):
    terminal_says(None)
    client = new_client()
    client.settings.theme = "dark"
    app = make_app(client)
    async with app.run_test(size=(140, 40)) as pilot:
        await ready(app, pilot)
        dark_only = {v.lower() for v in TOKENS.values()} - {
            v.lower() for v in LIGHT_TOKENS.values()
        }
        # the sidebar draws dark token colors from Python
        await settle(pilot, lambda: hexes(app) & dark_only)
        scr = await open_appearance(app, pilot)
        from pepo.tui.screens.forms import Choice

        theme = scr.query_one("#c-theme", Choice)
        theme.focus()
        theme.pick(2)  # Light
        await settle(pilot, lambda: app.theme == "pepo-light")
        assert client.settings.theme == "light"
        scr.dismiss(None)
        await settle(pilot, lambda: not isinstance(app.screen, SettingsScreen))
        await settle(pilot, lambda: LIGHT_TOKENS["pane-sidebar"] in hexes(app))
        leaked = hexes(app) & dark_only
        assert not leaked, f"dark token colors still drawn in light: {sorted(leaked)}"


async def test_the_page_says_what_glyphs_are_in_use_and_why():
    client = new_client()
    app = make_app(client)
    with glyph_mode("unicode"):
        glyphs.set_mode("unicode", reason="measured: ● and ─ are 1 cell")
        async with app.run_test(size=(140, 40)) as pilot:
            scr = await open_appearance(app, pilot)
            note = str(scr.query_one("#ap-glyph-note").render())
            assert note == "In use: unicode (measured: ● and ─ are 1 cell)."


async def test_glyphs_change_at_once_and_back(monkeypatch):
    """ASCII at once (modes, borders), then unicode again; "auto" takes the start's measurement."""
    from textual import _border

    client = new_client()
    app = make_app(client)
    with glyph_mode("unicode"):
        termwidth._last["measured"] = termwidth.Measured(1, 1)
        round_before = _border.BORDER_CHARS["round"]
        async with app.run_test(size=(140, 40)) as pilot:
            scr = await open_appearance(app, pilot)
            await client.call("settings.update", {"glyphs": "ascii"})
            await settle(pilot, lambda: glyphs.mode() == "ascii")
            assert _border.BORDER_CHARS["round"] != round_before
            assert "In use: ascii (set here)." in str(scr.query_one("#ap-glyph-note").render())
            await client.call("settings.update", {"glyphs": "unicode"})
            await settle(pilot, lambda: glyphs.mode() == "unicode")
            assert _border.BORDER_CHARS["round"] == round_before
            await client.call("settings.update", {"glyphs": "auto"})
            await settle(
                pilot,
                lambda: (
                    "unicode (measured: ● and ─ are 1 cell)"
                    in str(scr.query_one("#ap-glyph-note").render())
                ),
            )
        termwidth._last.clear()


async def test_auto_without_a_measurement_applies_next_start():
    client = new_client()
    app = make_app(client)
    with glyph_mode("unicode"):
        termwidth._last.clear()
        async with app.run_test(size=(140, 40)) as pilot:
            scr = await open_appearance(app, pilot)
            await client.call("settings.update", {"glyphs": "ascii"})
            await settle(pilot, lambda: glyphs.mode() == "ascii")
            await client.call("settings.update", {"glyphs": "auto"})
            await settle(
                pilot,
                lambda: "Applies next start." in str(scr.query_one("#ap-glyph-note").render()),
            )
            assert glyphs.mode() == "ascii"  # nothing changed until the next start


async def test_an_env_glyph_setting_wins_and_the_page_says_so():
    client = new_client()
    client.settings.from_env = {"glyphs": "PEPO_GLYPHS"}
    app = make_app(client)
    with glyph_mode("unicode"):
        async with app.run_test(size=(140, 40)) as pilot:
            scr = await open_appearance(app, pilot)
            await client.call("settings.update", {"glyphs": "ascii"})
            await settle(
                pilot,
                lambda: (
                    "PEPO_GLYPHS is set, so it wins."
                    in str(scr.query_one("#ap-glyph-note").render())
                ),
            )
            assert glyphs.mode() == "unicode"
