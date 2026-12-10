"""Cycle-free Textual theme construction and optional frame styling."""

from __future__ import annotations

from textual.theme import Theme

from .preferences import COSMEC_CRISP_TUI_THEME
from .theme import COSMEC_CRISP_PALETTE, PBX_PALETTE, textual_palette


CYBERPUNK_PALETTE = textual_palette()
CYBERPUNK_ACCESSIBLE_PALETTE = textual_palette(PBX_PALETTE)
MINIMAL_PALETTE = {
    "primary": "#ffffff",
    "secondary": "#c0c0c0",
    "warning": "#ffff00",
    "error": "#ff0000",
    "success": "#00ff00",
    "accent": "#ffffff",
    "foreground": "#ffffff",
    "background": "#000000",
    "surface": "#000000",
    "panel": "#000000",
    "boost": "#ffffff",
}
DEFAULT_CUSTOM_PALETTE = {
    "primary": "#00ff00",
    "secondary": "#00ff00",
    "warning": "#00ff00",
    "error": "#00ff00",
    "success": "#00ff00",
    "accent": "#00ff00",
    "foreground": "#00ff00",
    "background": "#000000",
    "surface": "#000000",
    "panel": "#000000",
    "boost": "#00ff00",
}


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


THEME_COSMEC_CRISP = build_theme(
    COSMEC_CRISP_TUI_THEME, textual_palette(COSMEC_CRISP_PALETTE), dark=False
)


def is_cosmec_crisp_theme_selector(theme: str) -> bool:
    normalized = theme.strip().lower().replace("_", "-").replace(" ", "-")
    return normalized == COSMEC_CRISP_TUI_THEME


def agent_row_style(theme_name: str, style: str) -> str:
    if theme_name != COSMEC_CRISP_TUI_THEME:
        return style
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
    return " ".join(colors.get(part, part) for part in style.split())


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
