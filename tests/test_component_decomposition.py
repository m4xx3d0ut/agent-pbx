from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.workerbee_application import WorkerBeeApplicationService


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_component_boundaries.py"
CONTRACT = ROOT / "tests" / "fixtures" / "component_decomposition_v1.json"
TUI_COMPAT = ROOT / "tests" / "fixtures" / "tui_compat_v1.json"
API_ROUTE_INVENTORY = ROOT / "tests" / "fixtures" / "api_route_inventory_v1.json"

ROUTE_OWNERSHIP = {
    "evidence_audit": {
        ("POST", "/v1/evidence/preview"),
        ("POST", "/v1/evidence/exports"),
        ("POST", "/v1/evidence/verify"),
        ("POST", "/v1/evidence/retention/preview"),
        ("POST", "/v1/evidence/{export_id}/joplin-render"),
    },
    "operator_kb_v2": {
        ("POST", "/v1/operator/kb/bundle-v2/export"),
        ("POST", "/v1/operator/kb/bundle-v2/preview"),
        ("POST", "/v1/operator/kb/bundle-v2/import"),
        ("POST", "/v1/operator/kb/bundle-v2/git-tree"),
    },
    "durable_helpers": {
        ("GET", "/v1/operator/helpers"),
        ("POST", "/v1/operator/helpers/propose"),
        ("POST", "/v1/operator/helpers/{helper_id}/validate"),
        ("POST", "/v1/operator/helpers/{helper_id}/transition"),
        ("POST", "/v1/operator/helpers/{helper_id}/export"),
        ("POST", "/v1/operator/helpers/import"),
        ("POST", "/v1/operator/helpers/{helper_id}/invocation"),
        ("GET", "/v1/operator/helpers/measurements"),
    },
    "dynamic_resources": {
        ("GET", "/v1/operator/resources"),
        ("POST", "/v1/operator/resources/request"),
        ("POST", "/v1/operator/resources/{request_id}/approve"),
        ("POST", "/v1/operator/resources/{request_id}/acquire"),
        ("POST", "/v1/operator/resources/{request_id}/use"),
        ("POST", "/v1/operator/resources/{request_id}/release"),
        ("POST", "/v1/operator/resources/{request_id}/recover"),
    },
    "protected_provider_diagnostics": {
        ("POST", "/v2/operator/protected-provider/diagnose"),
    },
    "github": {
        ("GET", "/v1/agents/{agent_id}/pull-requests/status"),
        ("GET", "/v1/agents/{agent_id}/pull-requests"),
        ("GET", "/v1/agents/{agent_id}/pull-requests/{number}"),
        ("POST", "/v1/agents/{agent_id}/pull-requests/{number}/review-request"),
        (
            "POST",
            "/v1/agents/{agent_id}/pull-requests/{number}/workerbee-validation-request",
        ),
        ("POST", "/v1/agents/{agent_id}/pull-requests/{number}/merge"),
        ("GET", "/v1/agents/{agent_id}/issues/status"),
        ("GET", "/v1/agents/{agent_id}/issues"),
        ("GET", "/v1/agents/{agent_id}/issues/{number}"),
        ("POST", "/v1/agents/{agent_id}/issues/{number}/mitigation-request"),
        ("POST", "/v1/agents/{agent_id}/issues/{number}/clear"),
    },
}


def _checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("component_boundary_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_component_boundary_checker_passes() -> None:
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "Component decomposition boundaries passed."


def test_dependency_direction_has_no_forbidden_edges() -> None:
    assert _checker().dependency_errors() == []


def test_internal_agent_pbx_import_graph_is_acyclic() -> None:
    assert _checker().internal_import_cycle_errors() == []


def test_internal_import_cycle_guard_fails_closed(tmp_path: Path) -> None:
    checker = _checker()
    package = tmp_path / "src" / "agent_pbx"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "left.py").write_text(
        "from .right import value\nvalue = 'left'\n",
        encoding="utf-8",
    )
    (package / "right.py").write_text(
        "from .left import value\nvalue = 'right'\n",
        encoding="utf-8",
    )
    checker.ROOT = tmp_path

    errors = checker.internal_import_cycle_errors()

    assert len(errors) == 1
    assert "agent_pbx.left" in errors[0]
    assert "agent_pbx.right" in errors[0]


def test_future_component_ownership_rules_reject_absolute_and_relative_bypasses(
    tmp_path: Path,
) -> None:
    checker = _checker()
    examples = {
        "src/agent_pbx/ui/screens/modal.py": "from ...store import Store\n",
        "src/agent_pbx/ui/controllers/runtime.py": (
            "from ...persistence.repositories.runtime import RuntimeRepository\n"
        ),
        "src/agent_pbx/api_routes/agents.py": "from ..store import Store\n",
        "src/agent_pbx/persistence/repositories/agents.py": (
            "from ...api import create_app\n"
        ),
    }
    for relative, source in examples.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    checker.ROOT = tmp_path

    errors = checker.ownership_errors()

    assert len(errors) == 4
    assert any("ui/screens/modal.py" in error and "agent_pbx.store" in error for error in errors)
    assert any(
        "ui/controllers/runtime.py" in error
        and "agent_pbx.persistence.repositories" in error
        for error in errors
    )

    controller_cycle = tmp_path / "src/agent_pbx/ui/controllers/cycle.py"
    controller_cycle.write_text("from ...tui import AgentPBXTUI\n", encoding="utf-8")
    cycle_errors = checker.ownership_errors()
    assert any(
        "ui/controllers/cycle.py" in error and "agent_pbx.tui" in error
        for error in cycle_errors
    )
    assert any("api_routes/agents.py" in error and "agent_pbx.store" in error for error in errors)
    assert any(
        "persistence/repositories/agents.py" in error and "agent_pbx.api" in error
        for error in errors
    )


def test_store_schema_and_transaction_inventory_are_versioned() -> None:
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))

    assert contract["schema"] == "agent-pbx.component-decomposition-contract/v1"
    assert (
        contract["baseline_commit"]
        == "56f46179863fed13f339ab3e55481a895b994921"
    )
    assert contract["review_targets"] == _checker().REVIEW_TARGETS
    assert contract["ownership_rules"] == _checker().OWNERSHIP_RULES
    assert set(contract["extracted_module_maxima"]) == set(
        _checker().EXTRACTED_MODULE_CEILING_TARGETS
    )
    assert (
        contract["extracted_module_maxima"]
        == _checker().collect_extracted_module_inventory()
    )
    assert contract["store_contract"] == _checker().collect_store_contract()
    assert contract["store_contract"]["schema_version"] == 46
    assert len(contract["store_contract"]["begin_immediate_methods"]) == 36
    assert len(contract["store_contract"]["method_declarations"]) == 369
    assert contract["store_contract"]["connection"] == {
        "foreign_keys": 1,
        "in_transaction_on_open": False,
        "isolation_level": "",
        "journal_mode": "wal",
        "row_factory": "sqlite3.Row",
    }


def test_api_route_method_and_operation_id_inventory_is_versioned() -> None:
    expected = json.loads(API_ROUTE_INVENTORY.read_text(encoding="utf-8"))

    assert expected == _checker().collect_api_route_inventory()
    assert len(expected) == 288
    assert len(
        {
            (item["method"], item["path"], item["operation_id"])
            for item in expected
        }
    ) == len(expected)


def test_tui_widget_action_tab_and_keymap_ownership_is_versioned() -> None:
    expected = json.loads(TUI_COMPAT.read_text(encoding="utf-8"))
    actual = _checker().collect_tui_compatibility()

    assert expected == actual
    assert expected["schema"] == "agent-pbx.tui-compatibility-contract/v1"
    assert expected["widget_owner"] == "AgentPBXTUI.compose"
    assert len(expected["widgets"]) == 248
    assert {
        "dm-scope-banner:Button",
        "agent-actions:HorizontalScroll",
        "operator-actions:HorizontalScroll",
        "compact-hotkeys:Static",
        "main-hotkeys:Footer",
    }.issubset(expected["widgets"])
    assert len(expected["tabs"]) == 11
    assert expected["action_owner"] == "AgentPBXTUI"
    assert len(expected["bound_actions"]) == 32
    assert expected["keymap_owner"] == "AgentPBXTUI.BINDINGS"
    assert len(expected["bindings"]) == 35
    assert expected["terminal_focus_ownership"] == {
        "policy_owner": "AgentPBXTUI.pbx_owns_key_under_terminal_focus",
        "policy_sha256": "c97587d8268fe77a42ccf09d37881002df868451b766576ca49717654a1609fe",
        "priority_gate_owner": "AgentPBXTUI._check_bindings",
        "priority_gate_sha256": "fe2abe03b49763f41add3f6c4096debf8a3dcef0279a1bbca8be78e125cc55cb",
    }


def test_tui_method_identity_ignores_version_specific_empty_type_parameters() -> None:
    checker = _checker()
    tree = checker._tree(ROOT / "src" / "agent_pbx" / "tui.py")
    app = checker._class_node(tree, "AgentPBXTUI")
    method = checker._class_method(app, "pbx_owns_key_under_terminal_focus")
    expected = checker._method_sha256(method)
    if "type_params" not in method._fields:
        method._fields = (*method._fields, "type_params")
    method.type_params = []

    assert checker._method_sha256(method) == expected


def test_owned_route_families_remain_complete(tmp_path: Path) -> None:
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))
    actual = {
        (method, route.path)
        for route in app.routes
        if hasattr(route, "methods")
        for method in route.methods
    }

    for family, expected in ROUTE_OWNERSHIP.items():
        missing = expected - actual
        assert not missing, f"{family} lost routes: {sorted(missing)}"


def test_typed_service_container_preserves_legacy_state_and_route_owner(
    tmp_path: Path,
) -> None:
    app = create_app(ServerConfig(db_path=tmp_path / "pbx.sqlite"))

    assert app.state.api_services.config is app.state.config
    assert app.state.api_services.evidence_exports is app.state.evidence_exports
    assert app.state.api_services.operator_service is app.state.operator_service
    assert app.state.api_services.durable_helpers is app.state.durable_helpers
    assert app.state.api_services.dynamic_resources is app.state.dynamic_resources
    assert isinstance(
        app.state.workerbee_application,
        WorkerBeeApplicationService,
    )
    assert (
        app.state.api_services.protected_provider_diagnostics
        is app.state.protected_provider_diagnostics
    )
    evidence_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if route.path.startswith("/v1/evidence/")
    }
    assert evidence_routes
    assert set(evidence_routes.values()) == {"agent_pbx.api_routes.evidence"}
    helper_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if route.path.startswith("/v1/operator/helpers")
    }
    assert helper_routes
    assert set(helper_routes.values()) == {
        "agent_pbx.api_routes.durable_helpers"
    }
    resource_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if route.path.startswith("/v1/operator/resources")
    }
    assert resource_routes
    assert set(resource_routes.values()) == {
        "agent_pbx.api_routes.dynamic_resources"
    }
    kb_v2_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if route.path.startswith("/v1/operator/kb/bundle-v2/")
    }
    assert kb_v2_routes
    assert set(kb_v2_routes.values()) == {
        "agent_pbx.api_routes.operator_kb_v2"
    }
    protected_provider_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if route.path.startswith("/v2/operator/protected-provider/")
    }
    assert protected_provider_routes
    assert set(protected_provider_routes.values()) == {
        "agent_pbx.api_routes.protected_provider"
    }
    github_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if route.path.startswith("/v1/agents/")
        and ("/pull-requests" in route.path or "/issues" in route.path)
    }
    assert github_routes
    assert set(github_routes.values()) == {"agent_pbx.api_routes.github"}
    joplin_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if "/joplin" in route.path
        and not route.path.startswith("/v1/evidence/")
    }
    assert joplin_routes
    assert set(joplin_routes.values()) == {"agent_pbx.api_routes.joplin"}
    file_editor_routes = {
        route.path: route.endpoint.__module__
        for route in app.routes
        if "/files" in route.path
        or "/terminal-editor" in route.path
        or "/runtime-bundle" in route.path
    }
    assert file_editor_routes
    assert set(file_editor_routes.values()) == {
        "agent_pbx.api_routes.file_editor"
    }
    runtime_routes = [
        route
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.runtime"
    ]
    assert len(runtime_routes) == 26
    agent_lifecycle_routes = [
        route
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.agent_lifecycle"
    ]
    assert len(agent_lifecycle_routes) == 35
    workerbee_routes = [
        route
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.workerbee"
    ]
    assert len(workerbee_routes) == 32
    workerbee_cutover_routes = {
        (method, route.path)
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.workerbee_cutover"
        for method in route.methods
    }
    assert workerbee_cutover_routes == {
        ("GET", "/v1/agents/{agent_id}/workerbee"),
        ("GET", "/v2/agents/{agent_id}/workerbee/route"),
        ("GET", "/v2/workerbee/runtime"),
        ("GET", "/v1/workerbee/switch"),
        ("POST", "/v1/workerbee/switch/preview"),
        ("POST", "/v1/workerbee/switch/apply"),
        ("POST", "/v1/workerbee/switch/rollback"),
    }
    operator_routes = [
        route
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.operator"
    ]
    assert len(operator_routes) == 83
    operator_authority_routes = [
        route
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.operator_authority"
    ]
    assert len(operator_authority_routes) == 3
    command_routes = [
        route
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.commands"
    ]
    assert len(command_routes) == 4
    remote_event_routes = [
        route
        for route in app.routes
        if getattr(getattr(route, "endpoint", None), "__module__", "")
        == "agent_pbx.api_routes.remote_events"
    ]
    assert len(remote_event_routes) == 13
