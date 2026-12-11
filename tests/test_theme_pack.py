from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from textual.color import Color
from textual.widgets import DataTable, Select, TextArea

from agent_pbx.tui import AgentPBXTUI
from agent_pbx.ui.theme_registry import THEME_BY_NAME


NEW_THEMES = (
    "dracula", "catppuccin-latte", "catppuccin-frappe", "catppuccin-macchiato",
    "catppuccin-mocha", "github-light-default", "github-dark-default",
    "solarized-light", "solarized-dark",
)


def rendered_contrast_ratio(style) -> float:
    def luminance(color) -> float:
        channels = [channel / 255 for channel in color.get_truecolor()]
        linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
        return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

    low, high = sorted((luminance(style.color), luminance(style.bgcolor)))
    return (high + 0.05) / (low + 0.05)


def isolated_app(settings_file: Path, **kwargs) -> AgentPBXTUI:
    app = AgentPBXTUI(server="http://127.0.0.1:1", settings_file=settings_file, **kwargs)
    for name in ("refresh_agents", "refresh_events", "refresh_selected_agent", "stream_events", "stream_events_v2"):
        setattr(app, name, AsyncMock())
    return app


@pytest.mark.parametrize("name", NEW_THEMES)
def test_each_theme_launches_from_environment_and_restores_saved_choice(
    name: str, monkeypatch, tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_PBX_TUI_THEME", name.upper().replace("-", "_"))
    app = isolated_app(path)
    assert app.theme == name
    registered = app.available_themes[name]
    spec = THEME_BY_NAME[name]
    assert registered.dark is spec.dark
    assert registered.primary == spec.palette["primary"]
    assert registered.foreground == spec.palette["foreground"]
    assert registered.background == spec.palette["background"]
    app.set_ui_theme(name)
    assert json.loads(path.read_text())["theme"] == name
    monkeypatch.delenv("AGENT_PBX_TUI_THEME")
    assert isolated_app(path).theme == name


def test_unknown_environment_value_preserves_saved_theme(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"theme": "catppuccin-mocha"}))
    monkeypatch.setenv("AGENT_PBX_TUI_THEME", "not-a-registered-theme")
    assert isolated_app(path).theme == "catppuccin-mocha"


async def test_every_theme_palette_callback_and_exact_slash_command_selects_its_own_preset(tmp_path: Path) -> None:
    app = isolated_app(tmp_path / "settings.json")
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        commands = {command.title: command for command in app.get_system_commands(app.screen)}
        composer = app.query_one("#message", TextArea)
        for name in NEW_THEMES:
            commands["/theme " + name].callback()
            assert app.theme == name
        for name in NEW_THEMES:
            app.set_ui_theme("cyberpunk")
            composer.text = "/theme " + name
            await app.send_input()
            await pilot.pause()
            assert app.theme == name
            assert composer.text == ""


async def test_settings_switch_all_presets_recolors_rows_and_preserves_session_view(tmp_path: Path) -> None:
    app = isolated_app(tmp_path / "settings.json", theme_name="cyberpunk")
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        app.agents = {
            f"caller-{index:03}": {
                "agent_id": f"caller-{index:03}", "agent_type": "caller",
                "project": "preview", "status": "waiting", "status_stale": True,
                "last_seen_at": 0.0, "metadata": {"pbx_mode": "report"},
            }
            for index in range(40)
        }
        app.agents["operator"] = {
            "agent_id": "operator", "agent_type": "operator", "project": "preview",
            "status": "waiting", "workflow_state": "waiting", "workflow_label": "WAIT",
            "last_seen_at": 0.0, "metadata": {"pbx_mode": "report"},
        }
        app.render_agents()
        callers = app.query_one("#agents", DataTable)
        operators = app.query_one("#operators", DataTable)
        callers.move_cursor(row=20, animate=False, scroll=False)
        callers.scroll_to(y=12, animate=False, force=True)
        app.selected_agent_id = "caller-020"
        composer = app.query_one("#message", TextArea)
        composer.text = "Draft prompt stays intact while trying themes."
        composer.focus()
        await pilot.pause()
        before_geometry = (app.query_one("#left").size, app.query_one("#right").size)
        before_position = (app.agent_id_at_cursor(), callers.cursor_row, callers.scroll_y)
        state_cells = (
            (callers, "caller-020", app.rendered_agent_columns.index("Agent")),
            (operators, "operator", app.rendered_operator_columns.index("State")),
        )
        before_text = [table.get_row(key)[column].plain for table, key, column in state_cells]
        for name in (*NEW_THEMES, "cyberpunk"):
            app.action_settings()
            await pilot.pause()
            selector = app.screen.query_one("#theme-mode", Select)
            selector.value = name
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert app.theme == name
            assert composer.text == "Draft prompt stays intact while trying themes."
            assert app.selected_agent_id == "caller-020"
            assert (app.agent_id_at_cursor(), callers.cursor_row, callers.scroll_y) == before_position
            assert (app.query_one("#left").size, app.query_one("#right").size) == before_geometry
            assert [table.get_row(key)[column].plain for table, key, column in state_cells] == before_text
            if name in NEW_THEMES:
                spec = THEME_BY_NAME[name]
                cursor = callers.get_component_rich_style("datatable--cursor")
                expected = Color.parse(spec.selection_foreground)
                assert cursor.color.get_truecolor() == (expected.r, expected.g, expected.b)
                callers.focus()
                await pilot.pause()
                header = callers.get_component_rich_style("datatable--header")
                assert rendered_contrast_ratio(header) >= 4.5
                composer.focus()
                await pilot.pause()
            warning = THEME_BY_NAME[name].semantic_colors["yellow"] if name in NEW_THEMES else "yellow"
            assert all(str(table.get_row(key)[column].style) == "bold " + warning for table, key, column in state_cells)


@pytest.mark.parametrize("name", ("catppuccin-latte", "catppuccin-mocha", "solarized-light"))
async def test_theme_frame_keeps_attention_and_native_editor_surfaces(name: str, tmp_path: Path) -> None:
    app = isolated_app(tmp_path / "settings.json", theme_name=name)
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        for widget_id in ("codex-runtime-status", "codex-runtime-topology", "pbx-terminal-surface", "pbx-editor-terminal", "tmux-stream"):
            widget = app.query_one("#" + widget_id)
            assert widget.styles.background == Color.parse("#0a2630")
            assert widget.styles.color == Color.parse("#f4fbff")
        assert app.query_one("#editor", TextArea).theme == "monokai"
        app.screen.add_class("attention-flash")
        await pilot.pause()
        warning = Color.parse(THEME_BY_NAME[name].palette["warning"])
        for widget_id in ("left", "right"):
            widget = app.query_one("#" + widget_id)
            border_style, border_color = widget.styles.border_top
            assert border_style == "solid"
            # Textual's HSL/RGB conversion can round a channel down by one.
            actual = (border_color.r, border_color.g, border_color.b)
            expected = (warning.r, warning.g, warning.b)
            assert all(abs(left - right) <= 1 for left, right in zip(actual, expected))



@pytest.mark.parametrize("custom_name", ("dracula", "Dracula", "Catppuccin Mocha"))
async def test_existing_custom_theme_name_collision_keeps_palette_and_commands(
    custom_name: str, monkeypatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("AGENT_PBX_TUI_CUSTOM_THEME_NAME", custom_name)
    monkeypatch.setenv("AGENT_PBX_TUI_THEME", custom_name)
    monkeypatch.setenv("AGENT_PBX_TUI_CUSTOM_PRIMARY", "#11ff11")
    monkeypatch.setenv("AGENT_PBX_TUI_CUSTOM_FOREGROUND", "#e5e5e5")
    monkeypatch.setenv("AGENT_PBX_TUI_CUSTOM_BACKGROUND", "#050505")
    monkeypatch.setenv("AGENT_PBX_TUI_CUSTOM_SURFACE", "#050505")
    app = isolated_app(tmp_path / "settings.json")
    assert app.available_themes[custom_name].primary == "#11ff11"
    assert app.available_themes[custom_name].background == "#050505"
    cells = app.style_agent_row(["caller"], {"status_stale": True}, ("Agent",))
    assert str(cells[0].style) == "bold yellow"
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        assert app.theme == custom_name
        app.action_settings()
        await pilot.pause()
        selector = app.screen.query_one("#theme-mode", Select)
        assert selector.value == custom_name
        options = [value for _, value in selector._options]
        resolved_options = [app.resolve_theme(value) for value in options]
        assert len(resolved_options) == len(set(resolved_options))
        assert resolved_options.count(custom_name) == 1
        await pilot.press("escape")
        await pilot.pause()
        commands = [command for command in app.get_system_commands(app.screen) if command.title.startswith("/theme ")]
        resolved_commands = [app.resolve_theme(command.title.removeprefix("/theme ")) for command in commands]
        assert len(resolved_commands) == len(set(resolved_commands))
        assert resolved_commands.count(custom_name) == 1
        own_command = next(command for command in commands if command.title == "/theme " + custom_name)
        app.set_ui_theme("cyberpunk")
        own_command.callback()
        assert app.theme == custom_name
        app.set_ui_theme("cyberpunk")
        composer = app.query_one("#message", TextArea)
        composer.text = "/theme " + custom_name
        await app.send_input()
        await pilot.pause()
        assert app.theme == custom_name
        assert composer.text == ""
        assert app.query_one("#left").styles.border_top[1] == Color.parse("#00ff00")
        assert app.query_one("#message", TextArea).styles.background == Color.parse("#050505")
