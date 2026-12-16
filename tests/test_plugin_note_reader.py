from types import SimpleNamespace

import pytest

from agent_pbx.agent_messaging import MessagingIdentity, messaging_identity
from agent_pbx.agent_plugins.note_reader import NOTE_READ_TOOL, PluginNoteReader
from agent_pbx.mcp_tools import build_mcp_server
from agent_pbx.store import Store
from agent_pbx.tui import AgentPBXTUI


@pytest.mark.parametrize("advertised", [False, True])
@pytest.mark.asyncio
async def test_managed_seat_launch_uses_only_the_admitted_optional_note_tool(monkeypatch, advertised):
    monkeypatch.setenv("AGENT_PBX_MESSAGING_ENABLED", "1")
    monkeypatch.setenv("AGENT_PBX_SCOPE_PERMISSIONS_ENABLED", "0")

    class Client:
        async def post(self, *args, **kwargs):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"token": "fixture-token"})

    async def catalogue(_client, _url, _token, required):
        assert NOTE_READ_TOOL not in required
        return set(required) | ({NOTE_READ_TOOL} if advertised else set())

    tui = SimpleNamespace(token="fixture", api_client=Client, capture_panel_enabled=False,
                          dm_scope_review_enabled=False, plugin_panel_enabled=True,
                          verify_scoped_message_catalogue=catalogue)
    config, _ = await AgentPBXTUI.prepare_agent_message_launch(
        tui, "codex-plugin-coordinator", "retained-thread", "http://127.0.0.1:8765/mcp", caller=True,
    )
    assert (NOTE_READ_TOOL in config) is advertised


@pytest.mark.asyncio
async def test_named_reads_use_the_exact_managed_seat_and_approved_scope(tmp_path):
    state = "starting"
    scopes = {
        "private-caller": {"agent_type": "caller", "project": "private-project"},
        "operator-0": {"agent_type": "operator", "metadata": {"operator_role": "root"}},
    }
    note = {"id": "note-id", "parent_id": "folder", "title": "Ops Runbook", "updated_time": 1,
            "decryption_pending": False, "is_conflict": False, "body": "Private reference", "revision": "r1"}
    matches = [note]
    calls = []

    def get(scope, note_id):
        calls.append((scope, note_id))
        return note

    def artifact(agent, thread, *, starting=False):
        if (agent, thread) == ("codex-plugin-coordinator", "retained-thread") and (
            state == "on" or state == "starting" and starting
        ):
            return "installed-artifact"
        return None

    joplin = SimpleNamespace(list_notes_for_project=lambda _: matches, list_notes_for_agent=lambda _: matches,
                             get_note_for_project=get, get_note_for_agent=get)
    reader = PluginNoteReader(SimpleNamespace(get_agent=scopes.get), joplin,
                              SimpleNamespace(scope_artifact=artifact),
                              '{"codex-plugin-coordinator":{"private-caller":"project:private-project",'
                              '"operator-0":"operator"}}')
    store = Store(tmp_path / "pbx.sqlite")
    store.init()
    mcp = build_mcp_server(store, plugin_notes=reader)
    actor = MessagingIdentity("codex-plugin-coordinator", "retained-thread", "caller", "credential")
    arguments = {"source_agent_id": "private-caller", "title": "ops runbook"}

    for wrong in (None, MessagingIdentity("other", actor.session_id, "caller", "credential"),
                  MessagingIdentity(actor.agent_id, "different", "caller", "credential")):
        with_credential = messaging_identity.set(wrong)
        try:
            assert NOTE_READ_TOOL not in {tool.name for tool in await mcp.list_tools()}
            with pytest.raises(ValueError, match="approved read scopes"):
                await mcp.call_tool(NOTE_READ_TOOL, arguments)
        finally:
            messaging_identity.reset(with_credential)

    with_credential = messaging_identity.set(actor)
    try:
        assert NOTE_READ_TOOL in {tool.name for tool in await mcp.list_tools()}
        with pytest.raises(ValueError, match="active managed Agent"):
            await mcp.call_tool(NOTE_READ_TOOL, arguments)
        state = "on"
        result = await mcp.call_tool(NOTE_READ_TOOL, arguments)
        assert "Private reference" in str(result)
        assert calls == [("private-project", "note-id")]
        assert reader.read(actor, "operator-0", "Ops Runbook")["scope"] == "operator"
        note["body"] = "é" * 15_000
        first = reader.read(actor, "private-caller", "Ops Runbook")
        offset = first["next_offset"]
        assert offset == 12_288
        with pytest.raises(ValueError, match="revision changed"):
            reader.read(actor, "private-caller", "Ops Runbook", offset=offset, revision="old")
        last = reader.read(actor, "private-caller", "Ops Runbook", offset=offset, revision=first["revision"])
        assert first["body"] + last["body"] == note["body"] and last["next_offset"] is None
        matches.append({**note, "id": "duplicate"})
        with pytest.raises(ValueError, match="ambiguous"):
            reader.read(actor, "private-caller", "Ops Runbook")
        matches.pop()
        note["decryption_pending"] = True
        with pytest.raises(ValueError, match="encryption"):
            reader.read(actor, "private-caller", "Ops Runbook")
        scopes["private-caller"]["project"] = "changed-project"
        with pytest.raises(ValueError, match="outside"):
            reader.read(actor, "private-caller", "Ops Runbook")
        state = "off"
        assert NOTE_READ_TOOL not in {tool.name for tool in await mcp.list_tools()}
    finally:
        messaging_identity.reset(with_credential)
