"""Read only the note revision explicitly attached to an admitted handoff."""

import time
from typing import Any

from .agent_messaging import MessagingIdentity
from .schemas import JoplinNoteResponse


def read_handoff_note(
    store: Any, joplin: Any, actor: MessagingIdentity, handoff_id: str, note_id: str,
) -> dict[str, Any]:
    handoff = store.get_operator_handoff(handoff_id)
    if not handoff or handoff["status"] not in {"acknowledged", "running"}:
        raise ValueError("shared note requires an acknowledged handoff")
    if handoff.get("expires_at") is not None and handoff["expires_at"] <= time.time():
        raise ValueError("shared note handoff expired")
    fork_id = handoff.get("target_operator_fork_id")
    fork = store.get_operator_fork(fork_id) if fork_id else None
    if (
        actor.agent_type != "operator" or not fork
        or fork.get("fork_agent_id") != actor.agent_id
        or fork.get("fork_codex_session_id") != actor.session_id
        or fork.get("logical_operator_agent_id") != handoff["target_operator_agent_id"]
    ):
        raise ValueError("shared note is outside this exact assigned fork")
    matches = [
        item for item in handoff.get("artifact_bundle") or []
        if isinstance(item, dict) and item.get("kind") == "joplin_note"
        and item.get("note_id") == note_id
    ]
    if len(matches) != 1 or not matches[0].get("revision"):
        raise ValueError("the handoff must name this note and its exact revision")
    source_id = handoff.get("source_operator_agent_id")
    if not source_id or source_id != handoff["source_agent_id"]:
        raise ValueError("shared note must come from the proposing Operator's note scope")
    source = store.get_agent(source_id)
    if not source:
        raise ValueError("shared note source scope no longer exists")
    note = joplin.get_note_for_agent(source, note_id)
    if note.get("revision") != matches[0]["revision"]:
        raise ValueError("shared note revision changed; propose an updated handoff attachment")
    return JoplinNoteResponse.model_validate(note).model_dump()
