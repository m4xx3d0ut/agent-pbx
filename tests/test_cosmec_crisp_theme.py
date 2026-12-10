from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

from textual.color import Color
from textual.widgets import DataTable, Select, TextArea

from agent_pbx.tui import AgentPBXTUI
from agent_pbx.ui.theme import COSMEC_CRISP_PALETTE


def test_cosmec_crisp_theme_launch_and_persistence(monkeypatch, tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_PBX_TUI_THEME", "Cosmec Crisp")
    app = AgentPBXTUI(server="http://127.0.0.1:1", settings_file=settings)
    assert app.theme == "cosmec-crisp"
    assert app.available_themes["cosmec-crisp"].dark is False
    app.set_ui_theme("cosmec-crisp")
    assert json.loads(settings.read_text())["theme"] == "cosmec-crisp"
    monkeypatch.delenv("AGENT_PBX_TUI_THEME")
    restored = AgentPBXTUI(server="http://127.0.0.1:1", settings_file=settings)
    assert restored.theme == "cosmec-crisp"
    restored.set_ui_theme("cyberpunk")
    assert restored.theme == "cyberpunk"
    assert restored.available_themes["cyberpunk"].dark is True


async def test_cosmec_crisp_theme_settings_and_exact_command_preserve_layout(tmp_path: Path) -> None:
    app = AgentPBXTUI(
        server="http://127.0.0.1:1", settings_file=tmp_path / "settings.json"
    )
    app.refresh_agents = AsyncMock()
    app.refresh_events = AsyncMock()
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        left_size = app.query_one("#left").size
        right_size = app.query_one("#right").size
        composer = app.query_one("#message", TextArea)
        composer.text = "/theme cosmec-crisp"
        await app.send_input()
        await pilot.pause()
        assert app.theme == "cosmec-crisp"
        assert app.screen.has_class("cosmec-crisp-theme")
        assert composer.text == ""
        assert app.query_one("#left").size == left_size
        assert app.query_one("#right").size == right_size
        assert app.query_one("#codex-runtime-status").styles.background == Color.parse("#0a2630")
        for widget_id in ("pbx-terminal-surface", "pbx-editor-terminal", "tmux-stream"):
            widget = app.query_one("#" + widget_id)
            assert widget.styles.background == Color.parse("#0a2630")
            assert widget.styles.color == Color.parse("#f4fbff")
        titles = {command.title for command in app.get_system_commands(app.screen)}
        assert "/theme cosmec-crisp" in titles
        app.action_settings()
        await pilot.pause()
        theme = app.screen.query_one("#theme-mode", Select)
        assert theme.value == "cosmec-crisp"
        theme.value = "minimal"
        await pilot.pause()
        assert app.theme == "minimal"
        theme.value = "cosmec-crisp"
        await pilot.pause()
        assert app.theme == "cosmec-crisp"
        await pilot.press("escape")
        await pilot.pause()
        app.set_ui_theme("cyberpunk")
        await pilot.pause()
        assert not app.screen.has_class("cosmec-crisp-theme")


def test_cosmec_crisp_agent_rows_keep_status_text_with_readable_colors(tmp_path: Path) -> None:
    app = AgentPBXTUI(
        server="http://127.0.0.1:1", theme_name="cosmec-crisp",
        settings_file=tmp_path / "settings.json",
    )
    agent = {"agent_id": "review", "status_stale": True}
    cells = app.style_agent_row(["review", "stale"], agent, ("Agent", "State"))
    assert [cell.plain for cell in cells] == ["review", "stale"]
    assert all(cell.style == "bold " + COSMEC_CRISP_PALETTE["warning"] for cell in cells)
    app.set_ui_theme("cyberpunk")
    cells = app.style_agent_row(["review", "stale"], agent, ("Agent", "State"))
    assert all(cell.style == "bold yellow" for cell in cells)


async def test_settings_theme_roundtrip_recolors_populated_rows(tmp_path: Path) -> None:
    app = AgentPBXTUI(
        server="http://127.0.0.1:1", theme_name="cyberpunk",
        settings_file=tmp_path / "settings.json",
    )
    app.refresh_agents = AsyncMock()
    app.refresh_events = AsyncMock()
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        app.agents = {
            "caller": {
                "agent_id": "caller", "agent_type": "caller", "project": "preview",
                "status": "waiting", "status_stale": True, "last_seen_at": 0.0,
                "metadata": {"pbx_mode": "report"},
            },
            "operator": {
                "agent_id": "operator", "agent_type": "operator", "project": "preview",
                "status": "waiting", "workflow_state": "waiting", "workflow_label": "WAIT",
                "last_seen_at": 0.0, "metadata": {"pbx_mode": "report"},
            },
        }
        app.render_agents()
        tables = (
            (app.query_one("#agents", DataTable), "caller", app.rendered_agent_columns.index("Agent")),
            (app.query_one("#operators", DataTable), "operator", app.rendered_operator_columns.index("State")),
        )
        original_text = [table.get_row(key)[index].plain for table, key, index in tables]
        assert all(table.get_row(key)[index].style == "bold yellow" for table, key, index in tables)
        for theme_name, color in (
            ("cosmec-crisp", COSMEC_CRISP_PALETTE["warning"]),
            ("cyberpunk", "yellow"),
        ):
            app.action_settings()
            await pilot.pause()
            app.screen.query_one("#theme-mode", Select).value = theme_name
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert app.theme == theme_name
            assert [table.get_row(key)[index].plain for table, key, index in tables] == original_text
            assert all(table.get_row(key)[index].style == "bold " + color for table, key, index in tables)
