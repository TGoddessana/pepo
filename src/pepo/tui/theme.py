"""pepo's Textual theme: color tokens from docs/05 (areas by background, one accent per row,
three text brightness levels, one color per status). Contracts v1: only the integrator edits.

Use in TCSS as $status-working etc. and $pane-sidebar / $pane-main / $pane-panel for areas.
Text levels are Textual's own: $text, $text-muted, $text-disabled.
"""

from __future__ import annotations

from textual.theme import Theme

TOKENS = {
    # areas (sidebar and right panel one step lighter than the main area)
    "pane-main": "#0f1115",
    "pane-sidebar": "#171a21",
    "pane-panel": "#171a21",
    "pane-bar": "#1f232b",  # title and status bars
    "pane-row-focus": "#232937",  # focused row background
    "pane-row-select": "#1c2230",  # selected worktree's two rows
    "pane-row-hover": "#1e222b",  # row under the mouse
    "button": "#2d3442",  # small buttons on a row (the sidebar's "+") and the menus they open
    "field": "#262c37",  # the sidebar's search field
    "field-focus": "#34415c",
    "field-text": "#a3abb8",
    "focus-bar": "#4c8dff",  # left bar on the focused row
    "section-label": "#8b93a1",  # bold grey uppercase section titles
    "section-title": "#ffffff",  # the sidebar's section titles: brighter, as they cannot be bigger
    "fold-mark": "#7d8590",  # "v" / "›" before a row that folds
    # status colors (docs/05 status table)
    "status-working": "#3fb950",
    "status-needs": "#e3b341",
    "status-waiting": "#58a6ff",
    "status-done": "#2f7d43",
    "status-failed": "#f85149",
    "status-idle": "#6e7681",
    # chat
    "speaker-you": "#c9d1d9",
    "speaker-bot": "#58a6ff",
    "speaker-tool": "#8b93a1",
    "badge-key": "#30363d",  # number key badges on cards
}

PEPO_DARK = Theme(
    name="pepo-dark",
    primary="#4c8dff",
    secondary="#58a6ff",
    accent="#4c8dff",
    warning="#e3b341",
    error="#f85149",
    success="#3fb950",
    foreground="#d6dbe3",
    background=TOKENS["pane-main"],
    surface=TOKENS["pane-main"],
    panel=TOKENS["pane-sidebar"],
    dark=True,
    variables=dict(TOKENS),
)

# v2.9 (docs/08 section 1, "테마"): the light version. SAME token names as TOKENS, so theme.tcss
# does not change. Every text token holds 4.5:1 on the backgrounds it is drawn on (checked in
# tests/tui/test_v29_lane3_appearance.py).
LIGHT_TOKENS = {
    "pane-main": "#fafbfc",
    "pane-sidebar": "#eff1f5",
    "pane-panel": "#eff1f5",
    "pane-bar": "#e3e7ee",
    "pane-row-focus": "#d3e1f8",
    "pane-row-select": "#e1e9f6",
    "pane-row-hover": "#e6eaf1",
    "button": "#d3d9e3",
    "field": "#e0e4eb",
    "field-focus": "#c6d5ef",
    "field-text": "#454d5a",
    "focus-bar": "#1f5fd6",
    "section-label": "#4f5866",
    "section-title": "#0b0e14",
    "fold-mark": "#4d5766",
    "status-working": "#16672a",
    "status-needs": "#7d4a00",
    "status-waiting": "#0550ae",
    "status-done": "#27613a",
    "status-failed": "#b51c27",
    "status-idle": "#555d6b",
    "speaker-you": "#1f2328",
    "speaker-bot": "#0550ae",
    "speaker-tool": "#4f5866",
    "badge-key": "#d5dae4",
}

PEPO_LIGHT = Theme(
    name="pepo-light",
    primary="#1f5fd6",
    secondary="#0550ae",
    accent="#1f5fd6",
    warning="#7d4a00",
    error="#b51c27",
    success="#16672a",
    foreground="#1f2430",
    background=LIGHT_TOKENS["pane-main"],
    surface=LIGHT_TOKENS["pane-main"],
    panel=LIGHT_TOKENS["pane-sidebar"],
    dark=False,
    variables=dict(LIGHT_TOKENS),
)

THEMES = [PEPO_DARK, PEPO_LIGHT]
THEME_NAMES = {"dark": PEPO_DARK.name, "light": PEPO_LIGHT.name}

# Python code draws with TOKENS (the dark values) in Rich styles, many of them kept in module
# constants (DIM = TOKENS["section-label"]). In the light theme a filter swaps each dark token
# color for its light twin on the way to the screen, so the whole app follows a theme change at
# once without touching those 40 call sites. Also "#ffffff" (tabs.py: the active tab).
_HARD_WHITE = "#ffffff"
DARK_TO_LIGHT: dict[str, str] = {}
for _name, _dark in TOKENS.items():
    DARK_TO_LIGHT.setdefault(_dark.lower(), LIGHT_TOKENS[_name])
DARK_TO_LIGHT.setdefault(_HARD_WHITE, LIGHT_TOKENS["section-title"])


def _hex_of(color: object) -> str | None:
    try:
        t = color.get_truecolor()  # type: ignore[attr-defined]
    except Exception:
        return None
    return f"#{t.red:02x}{t.green:02x}{t.blue:02x}"


def lighten_style(style: object, cache: dict[object, object] | None = None) -> object:
    """A rich Style with each dark token color replaced by its light twin (same style if none)."""
    from rich.color import Color
    from rich.style import Style

    if cache is not None and style in cache:
        return cache[style]
    out = style
    if isinstance(style, Style):
        changes: dict[str, object] = {}
        for attr in ("color", "bgcolor"):
            c = getattr(style, attr)
            # only a color written as an RGB value; "default" and the 16 ANSI colors are left
            if c is not None and c.type.name == "TRUECOLOR":
                twin = DARK_TO_LIGHT.get(_hex_of(c) or "")
                if twin:
                    changes[attr] = Color.parse(twin)
        if changes:
            out = style + Style(**changes)
    if cache is not None:
        cache[style] = out
    return out


def install_light_filter(app: object) -> None:
    """Add LightFilter to a Textual app (same seam as glyphs.install_ascii_filter). It does
    nothing while the app's theme is not "pepo-light" and reads that on every frame."""
    from textual.filter import LineFilter

    cache: dict[object, object] = {}

    class LightFilter(LineFilter):
        @property  # type: ignore[override]
        def enabled(self) -> bool:
            return getattr(app, "theme", None) == PEPO_LIGHT.name

        @enabled.setter
        def enabled(self, value: bool) -> None:  # LineFilter.__init__ sets it; the theme decides
            pass

        def apply(self, segments, background):  # type: ignore[no-untyped-def]
            from rich.segment import Segment

            out = []
            for seg in segments:
                if seg.control or seg.style is None:
                    out.append(seg)
                else:
                    out.append(Segment(seg.text, lighten_style(seg.style, cache), seg.control))  # type: ignore[arg-type]
            return out

    app._filters.append(LightFilter())  # type: ignore[attr-defined]  # Textual 8.2.8: App._filters
