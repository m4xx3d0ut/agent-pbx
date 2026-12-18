import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import secrets
import tempfile

import httpx

from agent_pbx.api import create_app
from agent_pbx.config import ServerConfig
from agent_pbx.source_references import initialize, read


CATALOGS = {
    "plugin": ("https://github.com/m4xx3d0ut/agent-pbx-plugin-repo.git",
               "19a52e04b76b679598ee337d625e5c112c93c10f"),
    "theme": ("https://github.com/m4xx3d0ut/agent-pbx-theme-repo.git",
              "82e7d2595ad6cc6539735f0242fe311ec18aba2b"),
}
PLUGIN_COMMIT = "8a2f1f7e9bbdb074c4b304e48eb5bfb849949b97"
PLUGIN_WHEEL = "97cdef85f0e45cb3d02cbf12f8f056747ca7c34fe3d4dde71c13ae007e0b5a9c"
ROOT = "/v1/catalogs"


async def request(client, method, path, **options):
    response = await client.request(method, path, **options)
    assert response.is_success, (method, path, response.status_code, response.json().get("detail"))
    return response.json()


async def qualify(directory):
    os.environ["AGENT_PBX_MESSAGING_ENABLED"] = "1"
    os.environ["AGENT_PBX_DM_SCOPE_REQUESTS"] = "1"
    os.environ["AGENT_PBX_COORDINATOR_AGENT"] = "codex-plugin-apbx"
    token = secrets.token_hex(32)
    disabled = create_app(ServerConfig(db_path=directory / "off.sqlite", token=token))
    enabled = create_app(ServerConfig(db_path=directory / "on.sqlite", token=token, agent_plugins_enabled=True),
                         plugin_daemon_owner=True)
    assert any(getattr(route, "path", "") == f"{ROOT}/plugin/seats/{{namespace}}/worksets"
               for route in enabled.routes)
    auth = {"Authorization": f"Bearer {token}"}
    for app, remote, headers, expected in [
        (disabled, "127.0.0.1", auth, 404),
        (enabled, "127.0.0.1", {}, 401),
        (enabled, "192.0.2.1", auth, 403),
    ]:
        transport = httpx.ASGITransport(app=app, client=(remote, 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://fixture", headers=headers) as client:
            assert (await client.get(f"{ROOT}/plugin")).status_code == expected
    transport = httpx.ASGITransport(app=enabled, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture", headers=auth) as client:
        proof = {}
        for kind, (url, expected_head) in CATALOGS.items():
            roster = await request(client, "POST", f"{ROOT}/{kind}/repositories", json={"url": url})
            repository, = roster["repositories"]
            assert repository["error"] is None, (kind, repository["error"])
            assert repository["commit_id"] == expected_head
            entries = repository["entries"]
            assert entries
            proof[kind] = {"commit": expected_head, "entries": [entry["id"] for entry in entries]}
            if kind == "plugin":
                entry, = [entry for entry in entries if entry["source"]["commit"] == PLUGIN_COMMIT]
                assert entry["wheel"]["sha256"] == PLUGIN_WHEEL
                package = await request(client, "POST", f"{ROOT}/plugin/install",
                                        json={"url": url, "commit": expected_head, "entry_id": entry["id"]})
                active = await request(client, "POST", f"{ROOT}/plugin/activate", json={
                    "plugin_id": entry["id"], "artifact": package["artifact"], "expected": None,
                    "reviewed_capabilities": package["capabilities"],
                    "reviewed_managed_capabilities": package["managed_capabilities"],
                })
                assert package["wheel_sha256"] == PLUGIN_WHEEL
                assert active["seats"] == []
                assert active["installed"][0]["artifact"] == package["artifact"]
                worksets = await client.get(f"{ROOT}/plugin/seats/apbx/worksets")
                assert worksets.status_code == 404
                proof[kind].update(apbx_version=package["version"], wheel=PLUGIN_WHEEL,
                                   package_activated=True, absent_seat_refused=True)
            else:
                entry = entries[0]
                await request(client, "POST", f"{ROOT}/theme/install",
                              json={"url": url, "commit": expected_head, "entry_id": entry["id"]})
                active = await request(client, "PUT", f"{ROOT}/theme/active", json={"entry_id": entry["id"]})
                assert active["active"] == entry["id"]
                proof[kind]["selected"] = active["active"]
    references = directory / "references"
    expected = initialize(references, "v2.9.1", "7aea65bfc0ad57c598fdb35e2531f6f979d32752",
                          "edde132edf5232baf44cdc7fb7553134cd6a9967")
    assert read(references) == expected and expected.wiki_match == "supplemental"
    proof["references"] = asdict(expected)
    return proof


with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as scratch:
    tempfile.tempdir = scratch
    print(json.dumps(asyncio.run(qualify(Path(scratch))), indent=2, sort_keys=True))
