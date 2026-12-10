"""Built-in PBX frame themes, source palettes, and compatible selectors.

Palette provenance (verified 2026-12-09):
* Dracula: https://spec.draculatheme.com/#sec-Standard
* Catppuccin palette 1.8.0:
  https://github.com/catppuccin/palette/blob/main/palette.json
* GitHub Theme 6.6.0 uses Primer Primitives 11.10.1:
  https://github.com/primer/github-vscode-theme/blob/main/src/colors.js
  https://github.com/primer/github-vscode-theme/blob/main/package.json
  https://unpkg.com/@primer/primitives@11.10.1/dist/docs/functional/themes/light.json
  https://unpkg.com/@primer/primitives@11.10.1/dist/docs/functional/themes/dark.json
* Solarized: https://ethanschoonover.com/solarized/#the-values

These are PBX UI adaptations, not syntax/terminal theme replacements. Source
accent values stay intact in palettes. Separate Rich status foregrounds may
be shaded for readable labels on PBX surfaces. Solarized uses its emphasized
base01/base1 body text; selection text may use black/white for contrast.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from .theme import (
    COSMEC_CRISP_PALETTE,
    CYBERPUNK_PALETTE,
    PBX_PALETTE,
    textual_palette,
)


@dataclass(frozen=True, slots=True)
class ThemeSpec:
    name: str
    label: str
    palette: Mapping[str, str]
    dark: bool = True
    aliases: tuple[str, ...] = ()
    frame: bool = False
    selection_foreground: str | None = None
    border: str | None = None
    semantic_colors: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "palette", MappingProxyType(dict(self.palette)))
        if self.semantic_colors is not None:
            object.__setattr__(
                self, "semantic_colors", MappingProxyType(dict(self.semantic_colors))
            )


# Preserve the original Minimal and dynamic custom slots exactly.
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


_CATPPUCCIN = {
    "latte": {
        "pink": "#ea76cb",
        "mauve": "#8839ef",
        "red": "#d20f39",
        "yellow": "#df8e1d",
        "green": "#40a02b",
        "teal": "#179299",
        "blue": "#1e66f5",
        "text": "#4c4f69",
        "subtext1": "#5c5f77",
        "subtext0": "#6c6f85",
        "overlay0": "#9ca0b0",
        "surface2": "#acb0be",
        "surface1": "#bcc0cc",
        "surface0": "#ccd0da",
        "base": "#eff1f5",
        "mantle": "#e6e9ef",
        "crust": "#dce0e8"
    },
    "frappe": {
        "pink": "#f4b8e4",
        "mauve": "#ca9ee6",
        "red": "#e78284",
        "yellow": "#e5c890",
        "green": "#a6d189",
        "teal": "#81c8be",
        "blue": "#8caaee",
        "text": "#c6d0f5",
        "subtext1": "#b5bfe2",
        "subtext0": "#a5adce",
        "overlay0": "#737994",
        "surface2": "#626880",
        "surface1": "#51576d",
        "surface0": "#414559",
        "base": "#303446",
        "mantle": "#292c3c",
        "crust": "#232634"
    },
    "macchiato": {
        "pink": "#f5bde6",
        "mauve": "#c6a0f6",
        "red": "#ed8796",
        "yellow": "#eed49f",
        "green": "#a6da95",
        "teal": "#8bd5ca",
        "blue": "#8aadf4",
        "text": "#cad3f5",
        "subtext1": "#b8c0e0",
        "subtext0": "#a5adcb",
        "overlay0": "#6e738d",
        "surface2": "#5b6078",
        "surface1": "#494d64",
        "surface0": "#363a4f",
        "base": "#24273a",
        "mantle": "#1e2030",
        "crust": "#181926"
    },
    "mocha": {
        "pink": "#f5c2e7",
        "mauve": "#cba6f7",
        "red": "#f38ba8",
        "yellow": "#f9e2af",
        "green": "#a6e3a1",
        "teal": "#94e2d5",
        "blue": "#89b4fa",
        "text": "#cdd6f4",
        "subtext1": "#bac2de",
        "subtext0": "#a6adc8",
        "overlay0": "#6c7086",
        "surface2": "#585b70",
        "surface1": "#45475a",
        "surface0": "#313244",
        "base": "#1e1e2e",
        "mantle": "#181825",
        "crust": "#11111b"
    }
}

_GITHUB = {
    "light": {
        "fgColor-default": "#1f2328",
        "fgColor-muted": "#59636e",
        "fgColor-accent": "#0969da",
        "fgColor-attention": "#9a6700",
        "fgColor-danger": "#d1242f",
        "fgColor-success": "#1a7f37",
        "fgColor-done": "#8250df",
        "bgColor-default": "#ffffff",
        "bgColor-muted": "#f6f8fa",
        "bgColor-inset": "#f6f8fa",
        "bgColor-accent-emphasis": "#0969da",
        "borderColor-default": "#d1d9e0"
    },
    "dark": {
        "fgColor-default": "#f0f6fc",
        "fgColor-muted": "#9198a1",
        "fgColor-accent": "#4493f8",
        "fgColor-attention": "#d29922",
        "fgColor-danger": "#f85149",
        "fgColor-success": "#3fb950",
        "fgColor-done": "#ab7df8",
        "bgColor-default": "#0d1117",
        "bgColor-muted": "#151b23",
        "bgColor-inset": "#010409",
        "bgColor-accent-emphasis": "#1f6feb",
        "borderColor-default": "#3d444d"
    }
}


def _luminance(color: str) -> float:
    rgb = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in rgb]
    return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def _contrast(first: str, second: str) -> float:
    low, high = sorted((_luminance(first), _luminance(second)))
    return (high + 0.05) / (low + 0.05)


def _selection_foreground(palette: Mapping[str, str]) -> str:
    primary = palette["primary"]
    for candidate in (palette["background"], palette["foreground"]):
        if _contrast(primary, candidate) >= 4.5:
            return candidate
    return max(("#000000", "#ffffff"), key=lambda color: _contrast(primary, color))


def _status_foreground(color: str, background: str) -> str:
    """Shade only the PBX label foreground; retain the source palette value."""

    if _contrast(color, background) >= 5:
        return color
    target = max((0, 255), key=lambda value: _contrast(f"#{value:02x}{value:02x}{value:02x}", background))
    rgb = [int(color[index : index + 2], 16) for index in (1, 3, 5)]
    for step in range(1, 101):
        shaded = "#" + "".join(f"{round(channel + (target - channel) * step / 100):02x}" for channel in rgb)
        if _contrast(shaded, background) >= 5:
            return shaded
    return color


def _semantic_colors(palette: Mapping[str, str], review: str) -> dict[str, str]:
    colors = {
        "yellow": palette["warning"],
        "red": palette["error"],
        "bright_red": palette["error"],
        "magenta": review,
        "#b58cff": review,
        "cyan": palette["primary"],
        "green": palette["success"],
        "#41d6c3": palette["success"],
    }
    return {token: _status_foreground(color, palette["surface"]) for token, color in colors.items()}


def _preset(
    name: str,
    label: str,
    palette: dict[str, str],
    *,
    dark: bool = True,
    aliases: tuple[str, ...] = (),
    border: str,
    review: str,
) -> ThemeSpec:
    return ThemeSpec(
        name=name, label=label, palette=palette, dark=dark, aliases=aliases,
        frame=True, border=border,
        selection_foreground=_selection_foreground(palette),
        semantic_colors=_semantic_colors(palette, review),
    )


def _catppuccin(flavor: str, label: str, *, dark: bool = True) -> ThemeSpec:
    colors = _CATPPUCCIN[flavor]
    palette = {
        "primary": colors["blue"],
        "secondary": colors["subtext1"],
        "warning": colors["yellow"],
        "error": colors["red"],
        "success": colors["green"],
        "accent": colors["mauve"],
        "foreground": colors["text"],
        "background": colors["base"],
        "surface": colors["base"],
        "panel": colors["mantle"],
        "boost": colors["surface0"],
    }
    aliases = ("catppuccin-frappé",) if flavor == "frappe" else ()
    return _preset(
        f"catppuccin-{flavor}", label, palette, dark=dark, aliases=aliases,
        border=colors["overlay0"], review=colors["mauve"],
    )


def _github(mode: str, label: str, *, dark: bool) -> ThemeSpec:
    colors = _GITHUB[mode]
    palette = {
        "primary": colors["fgColor-accent"],
        "secondary": colors["fgColor-muted"],
        "warning": colors["fgColor-attention"],
        "error": colors["fgColor-danger"],
        "success": colors["fgColor-success"],
        "accent": colors["fgColor-done"],
        "foreground": colors["fgColor-default"],
        "background": colors["bgColor-default"],
        "surface": colors["bgColor-default"],
        "panel": colors["bgColor-muted"],
        "boost": colors["bgColor-muted"],
    }
    return _preset(
        f"github-{mode}-default", label, palette, dark=dark,
        border=colors["borderColor-default"], review=colors["fgColor-done"],
    )


_DRACULA_PALETTE = {
    "primary": "#bd93f9",
    "secondary": "#8be9fd",
    "warning": "#f1fa8c",
    "error": "#ff5555",
    "success": "#50fa7b",
    "accent": "#ff79c6",
    "foreground": "#f8f8f2",
    "background": "#282a36",
    "surface": "#282a36",
    "panel": "#44475a",
    "boost": "#44475a",
}

# The canonical Solarized accents remain exact. PBX uses emphasized body tones
# and separately adapts status text where these accents are too faint as labels.
_SOLARIZED_LIGHT = {
    "primary": "#268bd2",
    "secondary": "#073642",
    "warning": "#b58900",
    "error": "#dc322f",
    "success": "#859900",
    "accent": "#2aa198",
    "foreground": "#586e75",
    "background": "#fdf6e3",
    "surface": "#fdf6e3",
    "panel": "#eee8d5",
    "boost": "#eee8d5",
}
_SOLARIZED_DARK = {
    "primary": "#268bd2",
    "secondary": "#93a1a1",
    "warning": "#b58900",
    "error": "#dc322f",
    "success": "#859900",
    "accent": "#2aa198",
    "foreground": "#93a1a1",
    "background": "#002b36",
    "surface": "#002b36",
    "panel": "#073642",
    "boost": "#073642",
}


THEME_SPECS = (
    ThemeSpec(
        "cyberpunk", "Cyberpunk", textual_palette(CYBERPUNK_PALETTE),
        aliases=("", "default", "github", "github dark", "github-dark"),
    ),
    ThemeSpec(
        "cyberpunk-accessible", "Cyberpunk Accessible", textual_palette(PBX_PALETTE),
        aliases=("accessible", "deuteranopia"),
    ),
    ThemeSpec(
        "minimal", "Minimal", MINIMAL_PALETTE,
        aliases=("basic", "black-white", "blackwhite", "bw", "compat", "compatible", "mono", "monochrome"),
    ),
    ThemeSpec(
        "cosmec-crisp", "Cosmec Crisp", textual_palette(COSMEC_CRISP_PALETTE),
        dark=False, frame=True, selection_foreground="#ffffff", border="#d2d2d7",
        semantic_colors={
            "bright_red": COSMEC_CRISP_PALETTE["error"],
            "red": COSMEC_CRISP_PALETTE["error"],
            "magenta": "#8040a0", "#b58cff": "#8040a0",
            "yellow": COSMEC_CRISP_PALETTE["warning"],
            "cyan": COSMEC_CRISP_PALETTE["primary"],
            "green": COSMEC_CRISP_PALETTE["success"],
            "#41d6c3": COSMEC_CRISP_PALETTE["success"],
        },
    ),
    _preset(
        "dracula", "Dracula", _DRACULA_PALETTE,
        border="#6272a4", review="#bd93f9",
    ),
    _catppuccin("latte", "Catppuccin Latte", dark=False),
    _catppuccin("frappe", "Catppuccin Frappé"),
    _catppuccin("macchiato", "Catppuccin Macchiato"),
    _catppuccin("mocha", "Catppuccin Mocha"),
    _github("light", "GitHub Light", dark=False),
    _github("dark", "GitHub Dark", dark=True),
    _preset(
        "solarized-light", "Solarized Light", _SOLARIZED_LIGHT, dark=False,
        border="#93a1a1", review="#6c71c4",
    ),
    _preset(
        "solarized-dark", "Solarized Dark", _SOLARIZED_DARK,
        border="#586e75", review="#6c71c4",
    ),
)
THEME_BY_NAME: Mapping[str, ThemeSpec] = MappingProxyType({spec.name: spec for spec in THEME_SPECS})


def _normalize_selector(value: str) -> str:
    return "-".join(value.strip().casefold().replace("_", "-").split())


_THEME_SELECTORS = {
    _normalize_selector(selector): spec.name
    for spec in THEME_SPECS
    for selector in (spec.name, *spec.aliases)
}


def theme_choices(custom_theme_name: str = "1337") -> list[tuple[str, str]]:
    choices = [
        (spec.label, spec.name)
        for spec in THEME_SPECS
        if resolve_theme_selector(spec.name, custom_name=custom_theme_name) != custom_theme_name
    ]
    return choices + [(custom_theme_name, custom_theme_name)]


def resolve_theme_selector(
    value: str, custom_name: str = "1337", default: str | None = "cyberpunk"
) -> str | None:
    normalized = _normalize_selector(value)
    if normalized in {"1337", "leet", _normalize_selector(custom_name)}:
        return custom_name
    return _THEME_SELECTORS.get(normalized, default)


__all__ = [
    "DEFAULT_CUSTOM_PALETTE", "MINIMAL_PALETTE", "THEME_BY_NAME", "THEME_SPECS",
    "ThemeSpec", "resolve_theme_selector", "theme_choices",
]
