"""Textual theme construction and frame styling from the shared catalog."""

from __future__ import annotations

from textual.dom import DOMNode
from textual.theme import Theme

from .theme import COSMEC_CRISP_PALETTE, PBX_PALETTE, textual_palette
from .theme_registry import (
    DEFAULT_CUSTOM_PALETTE,
    MINIMAL_PALETTE,
    THEME_BY_NAME,
    THEME_SPECS,
    ThemeSpec,
    resolve_theme_selector,
)


CYBERPUNK_PALETTE = textual_palette()
CYBERPUNK_ACCESSIBLE_PALETTE = textual_palette(PBX_PALETTE)


def build_theme(
    name: str, palette: dict[str, str], *, dark: bool = True
) -> Theme:
    return Theme(
        name=name,
        primary=palette["primary"],
        secondary=palette["secondary"],
        warning=palette["warning"],
        error=palette["error"],
        success=palette["success"],
        accent=palette["accent"],
        foreground=palette["foreground"],
        background=palette["background"],
        surface=palette["surface"],
        panel=palette["panel"],
        boost=palette["boost"],
        dark=dark,
    )


def build_catalog_theme(spec: ThemeSpec) -> Theme:
    theme = build_theme(spec.name, dict(spec.palette), dark=spec.dark)
    if spec.frame and spec.name != "cosmec-crisp":
        theme.variables["button-color-foreground"] = spec.selection_foreground or spec.palette["foreground"]
    return theme


STATIC_THEMES = tuple(build_catalog_theme(spec) for spec in THEME_SPECS)
THEMES_BY_NAME = {theme.name: theme for theme in STATIC_THEMES}
THEME_COSMEC_CRISP = THEMES_BY_NAME["cosmec-crisp"]
PACK_SPECS = tuple(spec for spec in THEME_SPECS if spec.frame and spec.name != "cosmec-crisp")


def is_cosmec_crisp_theme_selector(theme: str) -> bool:
    normalized = theme.strip().lower().replace("_", "-").replace(" ", "-")
    return normalized == "cosmec-crisp"


def apply_frame_classes(app: DOMNode, theme_name: str, custom_name: str) -> None:
    # The app is an ancestor of every screen, including modals opened later.
    for spec in PACK_SPECS:
        app.set_class(theme_name == spec.name and theme_name != custom_name, f"theme-{spec.name}")


def agent_row_style(theme_name: str, style: str, custom_name: str | None = None) -> str:
    if theme_name == "cosmec-crisp":
        # Preserve the original Cosmec Crisp mapping exactly.
        colors = {
            "bright_red": COSMEC_CRISP_PALETTE["error"],
            "red": COSMEC_CRISP_PALETTE["error"],
            "magenta": "#8040a0",
            "#b58cff": "#8040a0",
            "yellow": COSMEC_CRISP_PALETTE["warning"],
            "cyan": COSMEC_CRISP_PALETTE["primary"],
            "green": COSMEC_CRISP_PALETTE["success"],
            "#41d6c3": COSMEC_CRISP_PALETTE["success"],
        }
    else:
        spec = THEME_BY_NAME.get(theme_name)
        if spec is None or not spec.frame or theme_name == custom_name:
            return style
        colors = spec.semantic_colors or {}
    return " ".join(colors.get(part, part) for part in style.split())


def _luminance(color: str) -> float:
    channels = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
    return sum(v * weight for v, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def _contrast(foreground: str, background: str) -> float:
    low, high = sorted((_luminance(foreground), _luminance(background)))
    return (high + 0.05) / (low + 0.05)


def _on_color(background: str, spec: ThemeSpec) -> str:
    candidates = (spec.palette["foreground"], spec.palette["background"])
    foreground = max(candidates, key=lambda color: _contrast(color, background))
    if _contrast(foreground, background) < 4.5:
        foreground = max(("#000000", "#ffffff"), key=lambda color: _contrast(color, background))
    return foreground


def _pack_css(spec: ThemeSpec) -> str:
    prefix = f"AgentPBXTUI.theme-{spec.name}"
    border = spec.border or spec.palette["secondary"]
    selection = spec.selection_foreground or _on_color(spec.palette["primary"], spec)
    css = f"""
    {prefix} #left, {prefix} #right {{
        border: solid {border};
        background: $surface;
    }}
    {prefix} Screen.attention-flash #left, {prefix} Screen.attention-flash #right {{
        border: solid $warning;
    }}
    {prefix} Header, {prefix} Footer {{ background: $panel; color: $foreground; }}
    {prefix} DataTable > .datatable--header {{
        background: $panel; color: $secondary; text-style: bold;
    }}
    {prefix} DataTable > .datatable--cursor {{ background: $primary; color: {selection}; }}
    {prefix} Tab.-active {{ background: $boost; color: $foreground; text-style: bold; }}
    {prefix} #composer, {prefix} #agent-id, {prefix} #message, {prefix} #tmux-message {{
        border: tall {border};
    }}
    {prefix} #message:focus, {prefix} #tmux-message:focus {{ border: tall $primary; }}
    {prefix} NavigationTextArea .text-area--selection,
    {prefix} FollowUpTextArea .text-area--selection {{
        background: $primary; color: {selection};
    }}
    {prefix} #codex-runtime-status, {prefix} #codex-runtime-topology,
    {prefix} #pbx-terminal-surface, {prefix} #pbx-editor-terminal, {prefix} #tmux-stream {{
        background: #0a2630; color: #f4fbff;
    }}
    """
    for variant, role in (("primary", "primary"), ("success", "success"), ("warning", "warning"), ("error", "error")):
        foreground = _on_color(spec.palette[role], spec)
        css += f"""
        {prefix} Button.-{variant}, {prefix} Button.-{variant}:hover,
        {prefix} Button.-{variant}.-active {{
            background: ${role}; color: {foreground};
        }}
        """
    return css


COSMEC_CRISP_CSS = """
    /* Keep geometry and controls intact; soften only the Cosmec Crisp frame. */
    Screen.cosmec-crisp-theme #left,
    Screen.cosmec-crisp-theme #right {
        border: round #d2d2d7;
        background: $surface;
    }

    Screen.cosmec-crisp-theme.attention-flash #left,
    Screen.cosmec-crisp-theme.attention-flash #right {
        border: solid $warning;
    }

    Screen.cosmec-crisp-theme Header,
    Screen.cosmec-crisp-theme Footer {
        background: $panel;
        color: $foreground;
    }

    Screen.cosmec-crisp-theme DataTable > .datatable--header {
        background: $panel;
        color: $secondary;
        text-style: bold;
    }

    Screen.cosmec-crisp-theme DataTable > .datatable--cursor {
        background: $primary;
        color: white;
    }

    Screen.cosmec-crisp-theme Tab.-active {
        background: $boost;
        color: $primary;
        text-style: bold;
    }

    Screen.cosmec-crisp-theme #composer,
    Screen.cosmec-crisp-theme #agent-id,
    Screen.cosmec-crisp-theme #message,
    Screen.cosmec-crisp-theme #tmux-message {
        border: tall #d2d2d7;
    }

    Screen.cosmec-crisp-theme #message:focus,
    Screen.cosmec-crisp-theme #tmux-message:focus {
        border: tall $primary;
    }

    /* Runtime Rich spans and native terminal colors target a dark canvas. */
    Screen.cosmec-crisp-theme #codex-runtime-status,
    Screen.cosmec-crisp-theme #codex-runtime-topology,
    Screen.cosmec-crisp-theme #pbx-terminal-surface,
    Screen.cosmec-crisp-theme #pbx-editor-terminal,
    Screen.cosmec-crisp-theme #tmux-stream {
        background: #0a2630;
        color: #f4fbff;
    }

"""

THEME_CSS = COSMEC_CRISP_CSS + "".join(_pack_css(spec) for spec in PACK_SPECS)
