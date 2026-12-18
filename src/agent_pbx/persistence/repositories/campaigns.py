"""Campaign writes shared by the Store and coordinator transactions."""

import json
import sqlite3
from typing import Any, Iterator
import uuid


def insert_operator_campaign(
    conn: sqlite3.Connection,
    campaign_id: str,
    operator_agent_id: str,
    title: str,
    objective: str,
    criteria: list[str],
    assignments: list[dict[str, Any]],
    current: float,
    *,
    origin: dict[str, Any] | None = None,
    assignment_ids: Iterator[str] | None = None,
) -> None:
    """Insert the campaign within the caller's transaction."""
    conn.execute(
        """
        INSERT INTO operator_campaigns
            (campaign_id, operator_agent_id, title, objective,
             criteria_json, status, summary, created_at, updated_at,
             completed_at)
        VALUES (?, ?, ?, ?, ?, 'running', NULL, ?, ?, NULL)
        """,
        (
            campaign_id,
            operator_agent_id,
            title,
            objective,
            json.dumps(criteria),
            current,
            current,
        ),
    )
    for assignment in assignments:
        assignment_id = str(uuid.uuid4()) if assignment_ids is None else next(assignment_ids)
        target_agent_id = str(assignment["target_agent_id"])
        assignment_title = str(
            assignment.get("title") or f"Assignment for {target_agent_id}"
        )
        conn.execute(
            """
            INSERT INTO operator_campaign_assignments
                (assignment_id, campaign_id, target_agent_id, operator_fork_id,
                 fork_track_id, delivery_topology, title, prompt, criteria_json,
                 state, last_report_id,
                 last_command_id, created_at, updated_at, completed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, ?, NULL)
            """,
            (
                assignment_id,
                campaign_id,
                target_agent_id,
                assignment.get("operator_fork_id"),
                assignment.get("fork_track_id"),
                str(assignment.get("delivery_topology") or "operator_fork"),
                assignment_title,
                str(assignment["prompt"]),
                json.dumps(assignment.get("criteria") or []),
                current,
                current,
            ),
        )
    conn.execute(
        """
        INSERT INTO operator_campaign_events
            (campaign_id, assignment_id, operator_agent_id,
             target_agent_id, event_type, summary, detail_json,
             report_id, command_id, created_at)
        VALUES (?, NULL, ?, NULL, 'campaign_started', ?, ?, NULL, NULL, ?)
        """,
        (
            campaign_id,
            operator_agent_id,
            f"Campaign started: {title}",
            json.dumps({"objective": objective, "criteria": criteria, **({"origin": origin} if origin else {})}),
            current,
        ),
    )
