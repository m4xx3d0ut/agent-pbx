"""Owner-granted, read-only Joplin lookup for managed plugin Agents."""

from __future__ import annotations

import json

from ..agent_messaging import MessagingIdentity
from ..joplin import JoplinApiError, JoplinScopeError
from .contracts import text

NOTE_READ_TOOL = "pbx_plugin_read_joplin_note"
NOTE_SCOPES_ENV = "AGENT_PBX_PLUGIN_JOPLIN_READ_SCOPES"
MAX_NOTE_BYTES = 24_576


class PluginNoteReader:
    def __init__(self, store, joplin, seats, config: str):
        self.store = store
        self.joplin = joplin
        self.seats = seats
        grants = json.loads(config)
        if not isinstance(grants, dict):
            raise ValueError("plugin Joplin policy must map plugin Agent IDs to read scopes")
        self.grants: dict[str, dict[str, str]] = {}
        for agent, scopes in grants.items():
            text(agent, 128)
            if not isinstance(scopes, dict):
                raise ValueError("plugin Joplin read scopes must map Agent IDs to exact scope bindings")
            self.grants[agent] = {text(source, 128): text(binding, 256) for source, binding in scopes.items()}

    def admitted(self, actor: MessagingIdentity | None, *, starting: bool = False) -> bool:
        return bool(
            actor is not None and actor.credential_id and actor.agent_type == "caller"
            and self.grants.get(actor.agent_id)
            and self.seats.scope_artifact(actor.agent_id, actor.session_id, starting=starting)
        )

    def _source(self, actor: MessagingIdentity, source_agent_id: str) -> tuple[dict, str]:
        binding = self.grants[actor.agent_id].get(source_agent_id)
        source = self.store.get_agent(source_agent_id) if binding else None
        if source and source.get("agent_type") == "operator":
            if binding == "operator" and source.get("metadata", {}).get("operator_role", "root") == "root":
                return source, "operator"
        elif source and source.get("agent_type") == "caller":
            project = source.get("project")
            if project and binding == f"project:{project}":
                return source, "project"
        raise ValueError("this Joplin scope is outside the managed Agent's approved read scopes")

    def read(self, actor: MessagingIdentity | None, source_agent_id: str, title: str, *,
             offset: int = 0, revision: str | None = None) -> dict:
        if actor is None or not self.admitted(actor):
            raise ValueError("Joplin lookup requires an active managed Agent with approved read scopes")
        text(source_agent_id, 128)
        title = text(title, 240)
        if type(offset) is not int or offset < 0 or (offset and revision is None):
            raise ValueError("continuing a note requires a character offset and its exact revision")
        source, kind = self._source(actor, source_agent_id)
        artifact = self.seats.scope_artifact(actor.agent_id, actor.session_id)
        if artifact is None:
            raise ValueError("managed Agent changed during Joplin lookup")
        try:
            if kind == "operator":
                notes = self.joplin.list_notes_for_agent(source)
            else:
                notes = self.joplin.list_notes_for_project(source["project"])
            matches = [item for item in notes if item["title"].casefold() == title.casefold()]
            if not matches:
                raise ValueError("no note with that title in the approved Joplin scope")
            if len(matches) != 1:
                raise ValueError("note title is ambiguous in the approved Joplin scope")
            selected = matches[0]
            if selected["decryption_pending"] or selected["is_conflict"]:
                raise ValueError("resolve Joplin encryption or conflict before reading this note")
            if kind == "operator":
                note = self.joplin.get_note_for_agent(source, selected["id"])
            else:
                note = self.joplin.get_note_for_project(source["project"], selected["id"])
        except (JoplinApiError, JoplinScopeError) as exc:
            raise ValueError("Joplin note unavailable in the approved scope") from exc
        if (
            self.seats.scope_artifact(actor.agent_id, actor.session_id) != artifact
            or self._source(actor, source_agent_id)[1] != kind
            or note["parent_id"] != selected["parent_id"]
            or note["title"] != selected["title"] or note["updated_time"] != selected["updated_time"]
            or note["decryption_pending"] or note["is_conflict"]
        ):
            raise ValueError("Joplin note or authorized scope changed during lookup")
        if revision is not None and note["revision"] != revision:
            raise ValueError("note revision changed. Start the lookup again")
        body = note["body"]
        if offset > len(body):
            raise ValueError("offset is outside the note")
        page = body[offset:offset + MAX_NOTE_BYTES].encode()[:MAX_NOTE_BYTES].decode(errors="ignore")
        end = offset + len(page)
        return {"source_agent_id": source_agent_id, "scope": kind, "note_id": note["id"],
                "title": note["title"], "revision": note["revision"], "body": page,
                "offset": offset, "total_chars": len(body), "next_offset": end if end < len(body) else None}
