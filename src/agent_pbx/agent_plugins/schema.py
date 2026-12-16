"""Additive plugin tables. Existing Agent and Operator records remain separate."""

PLUGIN_DDL = """
CREATE TABLE IF NOT EXISTS plugin_types (
    id TEXT PRIMARY KEY,
    origin TEXT NOT NULL,
    active_digest TEXT REFERENCES plugin_revisions(digest)
);
CREATE TABLE IF NOT EXISTS plugin_revisions (
    digest TEXT PRIMARY KEY,
    plugin_id TEXT NOT NULL REFERENCES plugin_types(id),
    wheel_sha256 TEXT NOT NULL,
    package_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS plugin_instances (
    id TEXT PRIMARY KEY,
    plugin_id TEXT NOT NULL REFERENCES plugin_types(id),
    project TEXT NOT NULL,
    config_json TEXT NOT NULL,
    grants_json TEXT NOT NULL,
    grant_digest TEXT,
    paused INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS plugin_schedules (
    instance_id TEXT PRIMARY KEY REFERENCES plugin_instances(id),
    expression TEXT NOT NULL,
    revision INTEGER NOT NULL,
    next_due INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS plugin_runs (
    id TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL REFERENCES plugin_instances(id),
    trigger TEXT NOT NULL CHECK(trigger IN ('manual','schedule')),
    schedule_revision INTEGER,
    due INTEGER,
    manual_key TEXT,
    queued_at INTEGER NOT NULL,
    deadline INTEGER NOT NULL,
    artifact TEXT REFERENCES plugin_revisions(digest),
    config_json TEXT NOT NULL,
    grants_json TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    coalesced_from INTEGER,
    claim TEXT,
    supervisor TEXT,
    started_at INTEGER,
    finished_at INTEGER,
    result_json TEXT,
    cleanup_required INTEGER NOT NULL DEFAULT 0,
    cleanup_receipt TEXT,
    UNIQUE(instance_id, schedule_revision, due),
    UNIQUE(instance_id, manual_key)
);
CREATE TABLE IF NOT EXISTS plugin_alerts (
    instance_id TEXT NOT NULL REFERENCES plugin_instances(id),
    key TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES plugin_runs(id),
    severity TEXT NOT NULL,
    count INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    seen_at INTEGER,
    acknowledged_at INTEGER,
    resolved_at INTEGER,
    PRIMARY KEY(instance_id, key)
);
CREATE TABLE IF NOT EXISTS plugin_opportunity_seen (
    instance_id TEXT NOT NULL REFERENCES plugin_instances(id),
    source_kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES plugin_runs(id),
    PRIMARY KEY(instance_id, source_kind, item_id)
);
CREATE TABLE IF NOT EXISTS plugin_scheduler_health (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    last_tick INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS plugin_due_by_time ON plugin_schedules(next_due);
CREATE INDEX IF NOT EXISTS plugin_runs_admission ON plugin_runs(state, deadline, queued_at);
CREATE INDEX IF NOT EXISTS plugin_runs_history ON plugin_runs(instance_id, queued_at DESC);
CREATE INDEX IF NOT EXISTS plugin_alerts_attention ON plugin_alerts(resolved_at, acknowledged_at, updated_at);
"""
