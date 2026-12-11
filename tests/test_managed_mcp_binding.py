from pathlib import Path

import pytest

from agent_pbx.mcp_tools import build_mcp_server
from agent_pbx.schemas import AgentRegisterRequest
from agent_pbx.store import Store


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pane", "bootstrap", "prior_thread", "expected_thread"),
    (
        ("%12", "bootstrap-a", None, "session-new"),
        ("%13", "bootstrap-a", None, None),
        ("%12", "bootstrap-b", None, None),
        ("%12", "bootstrap-a", "session-retained", "session-retained"),
    ),
)
async def test_managed_bootstrap_mcp_binds_only_the_expected_empty_mapping(
    tmp_path: Path,
    pane: str,
    bootstrap: str,
    prior_thread: str | None,
    expected_thread: str | None,
) -> None:
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    entity = "managed-watch"
    store.create_managed_agent_runtime(
        AgentRegisterRequest(
            agent_id=entity,
            project="watch",
            metadata={"tmux_pane_id": "%12", "managed_bootstrap_id": "bootstrap-a"},
        ),
        runtime_mapping={
            "server_mode": "dedicated",
            "server_id": "fixture",
            "socket_path": str(tmp_path / "runtime.sock"),
            "session_name": entity,
            "pane_id": "%12",
            "codex_session_id": prior_thread,
            "cwd": str(tmp_path),
            "state": "ready",
            "metadata": {"managed_launch": True, "managed_bootstrap_id": "bootstrap-a"},
        },
    )
    mcp = build_mcp_server(store)

    await mcp.call_tool(
        "pbx_register_agent",
        {
            "agent_id": entity,
            "project": "watch",
            "metadata": {
                "tmux_pane_id": pane,
                "managed_bootstrap_id": bootstrap,
                "codex_session_id": "session-new",
            },
        },
    )

    mapping = store.get_tmux_runtime_mapping(entity)
    assert mapping is not None
    assert mapping["pane_id"] == "%12"
    assert mapping["codex_session_id"] == expected_thread
