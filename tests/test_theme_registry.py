from __future__ import annotations

import pytest

from agent_pbx.ui.theme_registry import (
    THEME_BY_NAME,
    THEME_SPECS,
    resolve_theme_selector,
    theme_choices,
)


NEW_THEMES = {
    "dracula": True,
    "catppuccin-latte": False,
    "catppuccin-frappe": True,
    "catppuccin-macchiato": True,
    "catppuccin-mocha": True,
    "github-light-default": False,
    "github-dark-default": True,
    "solarized-light": False,
    "solarized-dark": True,
}


def contrast_ratio(foreground: str, background: str) -> float:
    def luminance(value: str) -> float:
        channels = [int(value[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4 for channel in channels]
        return sum(channel * weight for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

    low, high = sorted((luminance(foreground), luminance(background)))
    return (high + 0.05) / (low + 0.05)


def test_catalog_keeps_existing_choices_and_adds_all_nine_presets() -> None:
    choices = list(theme_choices())
    assert choices[:4] == [
        ("Cyberpunk", "cyberpunk"),
        ("Cyberpunk Accessible", "cyberpunk-accessible"),
        ("Minimal", "minimal"),
        ("Cosmec Crisp", "cosmec-crisp"),
    ]
    assert choices[-1] == ("1337", "1337")
    assert len(choices) == len({value for _, value in choices}) == 14
    assert set(NEW_THEMES) <= {value for _, value in choices}
    assert {spec.name for spec in THEME_SPECS} == set(THEME_BY_NAME)
    assert theme_choices("matrix")[-1] == ("matrix", "matrix")


@pytest.mark.parametrize("name,dark", NEW_THEMES.items())
def test_new_presets_have_readable_text_and_selection(name: str, dark: bool) -> None:
    spec = THEME_BY_NAME[name]
    assert spec.dark is dark
    assert spec.frame is True
    assert spec.selection_foreground is not None
    assert contrast_ratio(spec.selection_foreground, spec.palette["primary"]) >= 4.5
    assert contrast_ratio(spec.palette["foreground"], spec.palette["background"]) >= 4.5


@pytest.mark.parametrize("value,expected", [
    ("github", "cyberpunk"),
    ("github dark", "cyberpunk"),
    ("github-dark", "cyberpunk"),
    ("default", "cyberpunk"),
    ("", "cyberpunk"),
    ("black-white", "minimal"),
    ("black_white", "minimal"),
    ("bw", "minimal"),
    ("monochrome", "minimal"),
    ("accessible", "cyberpunk-accessible"),
    ("deuteranopia", "cyberpunk-accessible"),
    ("Cosmec Crisp", "cosmec-crisp"),
    ("GITHUB_LIGHT_DEFAULT", "github-light-default"),
    ("Catppuccin Mocha", "catppuccin-mocha"),
])
def test_selector_compatibility_and_new_names(value: str, expected: str) -> None:
    assert resolve_theme_selector(value) == expected


def test_custom_names_and_unknown_fallback_remain_compatible() -> None:
    for value in ("leet", "1337", "Ocean Sky", "ocean sky"):
        assert resolve_theme_selector(value, custom_name="Ocean Sky") == "Ocean Sky"
    assert resolve_theme_selector("unregistered") == "cyberpunk"
    assert resolve_theme_selector("unregistered", default=None) is None
    assert resolve_theme_selector("github-dark-default") == "github-dark-default"
    assert resolve_theme_selector("github-dark") == "cyberpunk"


@pytest.mark.parametrize("name,expected", [
    ("cyberpunk", {
        "primary": "#00e5ff", "secondary": "#9b5cff", "warning": "#fcee09",
        "error": "#ff2e88", "success": "#38ff9c", "accent": "#ff3df2",
        "foreground": "#f2f7ff", "background": "#070b16", "surface": "#101826",
        "panel": "#1a102a", "boost": "#2b174b",
    }),
    ("cyberpunk-accessible", {
        "primary": "#5ee7ff", "secondary": "#c6a8ff", "warning": "#ffd166",
        "error": "#ff6b9d", "success": "#8bdcff", "accent": "#ff87d7",
        "foreground": "#f4fbff", "background": "#03141c", "surface": "#0a2630",
        "panel": "#102f3d", "boost": "#17495a",
    }),
    ("minimal", {
        "primary": "#ffffff", "secondary": "#c0c0c0", "warning": "#ffff00",
        "error": "#ff0000", "success": "#00ff00", "accent": "#ffffff",
        "foreground": "#ffffff", "background": "#000000", "surface": "#000000",
        "panel": "#000000", "boost": "#ffffff",
    }),
])
def test_pauls_original_palette_values_are_preserved(name: str, expected: dict[str, str]) -> None:
    palette = THEME_BY_NAME[name].palette
    assert {key: palette[key] for key in expected} == expected



@pytest.mark.parametrize("custom_name", ("dracula", "Dracula", "Catppuccin Mocha"))
def test_custom_theme_name_collision_has_one_settings_choice(custom_name: str) -> None:
    choices = theme_choices(custom_name)
    resolved = [resolve_theme_selector(value, custom_name=custom_name) for _, value in choices]
    assert len(resolved) == len(set(resolved))
    assert resolved.count(custom_name) == 1
    assert choices[-1] == (custom_name, custom_name)
