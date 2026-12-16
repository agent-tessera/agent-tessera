"""Spawn grants issue a child credential that names the parent."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from tessera_server.app import create_app
from tessera_server.config import Settings
from tessera_server.db.migrate import downgrade_database, upgrade_database
from tessera_server.db.models import Instance
from tessera_server.db.session import make_engine, session_factory
from tessera_server.services.keys import verify_runtime_token
from tessera_server.services.secrets import create_admin_key

_PARENT = "ab" * 16
_CHILD = "cd" * 16
_GRANDCHILD = "ef" * 16
_SECOND = "12" * 16


@pytest.fixture
def api(database_url: str) -> Iterator[tuple[TestClient, dict[str, str], Settings]]:
    upgrade_database(database_url)
    engine = make_engine(database_url)
    try:
        with session_factory(engine)() as session:
            token = create_admin_key(session, "ops")
    finally:
        engine.dispose()
    settings = Settings(
        database_url=database_url,
        issuer="http://127.0.0.1:8700",
        org="default",
        kek=b"k" * 32,
        dev=False,
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            yield client, {"Authorization": f"Bearer {token}"}, settings
    finally:
        downgrade_database(database_url)


def test_spawn_nests_the_parent_and_cascade_revokes(
    api: tuple[TestClient, dict[str, str], Settings],
) -> None:
    client, headers, settings = api
    parent_id, helper_id, researcher_id = _family(client, headers, max_concurrent=None)
    parent_token = _runtime(client, headers, parent_id, _PARENT)
    spawned = _spawn(client, parent_token, "helper", _CHILD, run_id="run-1")
    assert spawned.status_code == 200
    body = spawned.json()
    assert body["agent"] == "helper"
    claims = _claims(settings, str(body["access_token"]))
    assert claims["sub"] == "tessera://default/prod/helper"
    assert claims["inst"] == _CHILD
    assert claims["act"] == {"sub": "tessera://default/prod/orchestrator"}
    child = _instance(settings, _CHILD)
    assert child.parent_instance_id == _PARENT
    assert child.parent_run_id == "run-1"
    assert child.agent_id == helper_id
    refreshed = client.post(
        "/v1/token",
        headers={"Authorization": f"Bearer {body['access_token']}"},
        json={"grant_type": "refresh"},
    )
    assert refreshed.status_code == 200
    again = _claims(settings, str(refreshed.json()["access_token"]))
    assert again["act"] == {"sub": "tessera://default/prod/orchestrator"}
    nested = _spawn(client, str(body["access_token"]), "researcher", _GRANDCHILD, run_id="run-1")
    assert nested.status_code == 200
    deeper = _claims(settings, str(nested.json()["access_token"]))
    assert deeper["act"] == {
        "sub": "tessera://default/prod/helper",
        "act": {"sub": "tessera://default/prod/orchestrator"},
    }
    revoked = client.post(f"/v1/instances/{_PARENT}:revoke", headers=headers)
    assert revoked.status_code == 200
    assert _instance(settings, _CHILD).revoked is True
    assert _instance(settings, _GRANDCHILD).revoked is True
    assert researcher_id


def test_spawn_refuses_a_missing_grant_and_a_full_cap(
    api: tuple[TestClient, dict[str, str], Settings],
) -> None:
    client, headers, _settings = api
    parent_id, _helper_id, _researcher_id = _family(client, headers, max_concurrent=1)
    parent_token = _runtime(client, headers, parent_id, _PARENT)
    first = _spawn(client, parent_token, "helper", _CHILD, run_id=None)
    assert first.status_code == 200
    second = _spawn(client, parent_token, "helper", _SECOND, run_id=None)
    assert second.status_code == 403
    assert second.json()["error"]["code"] == "limit"
    other = _spawn(client, parent_token, "researcher", _GRANDCHILD, run_id=None)
    assert other.status_code == 403
    assert other.json()["error"]["code"] == "not_granted"
    incomplete = client.post(
        "/v1/token",
        headers={"Authorization": f"Bearer {parent_token}"},
        json={"grant_type": "spawn", "template": "helper"},
    )
    assert incomplete.status_code == 422


def test_suspending_the_parent_revokes_the_child(
    api: tuple[TestClient, dict[str, str], Settings],
) -> None:
    client, headers, settings = api
    parent_id, _helper_id, _researcher_id = _family(client, headers, max_concurrent=None)
    parent_token = _runtime(client, headers, parent_id, _PARENT)
    spawned = _spawn(client, parent_token, "helper", _CHILD, run_id=None)
    assert spawned.status_code == 200
    suspended = client.post(f"/v1/agents/{parent_id}:suspend", headers=headers)
    assert suspended.status_code == 200
    assert _instance(settings, _CHILD).revoked is True
    assert _instance(settings, _PARENT).revoked is False


def _family(
    client: TestClient,
    headers: dict[str, str],
    *,
    max_concurrent: int | None,
) -> tuple[str, str, str]:
    parent = _agent(client, headers, "orchestrator")
    helper = _agent(client, headers, "helper")
    researcher = _agent(client, headers, "researcher")
    parent_policy = _policy("orchestrator", "helper", max_concurrent)
    assert _put(client, headers, parent, parent_policy).status_code == 200
    assert _put(client, headers, helper, _policy("helper", "researcher", None)).status_code == 200
    assert _put(client, headers, researcher, _policy("researcher", None, None)).status_code == 200
    for agent_id in (parent, helper, researcher):
        assert client.post(f"/v1/agents/{agent_id}:activate", headers=headers).status_code == 200
    return parent, helper, researcher


def _policy(agent: str, template: str | None, max_concurrent: int | None) -> str:
    agents = ""
    if template is not None:
        cap = "" if max_concurrent is None else f"\n        max_concurrent: {max_concurrent}"
        agents = f"  agents:\n    may_spawn:\n      - template: {template}{cap}\n"
    return (
        "apiVersion: tessera/v1\n"
        "kind: AgentPolicy\n"
        "metadata:\n"
        f"  agent: {agent}\n"
        "  environment: prod\n"
        "spec:\n"
        "  tools:\n"
        "    allow: [web.search]\n"
        f"{agents}"
    )


def _agent(client: TestClient, headers: dict[str, str], name: str) -> str:
    owner = client.post(
        "/v1/owners",
        headers=headers,
        json={"type": "user", "email": f"{name}@example.com", "display_name": name},
    )
    assert owner.status_code == 200
    created = client.post(
        "/v1/agents",
        headers=headers,
        json={"name": name, "environment": "prod", "owner_id": owner.json()["id"]},
    )
    assert created.status_code == 200
    return str(created.json()["id"])


def _put(client: TestClient, headers: dict[str, str], agent_id: str, text: str):
    return client.put(
        f"/v1/agents/{agent_id}/policy",
        headers={**headers, "Content-Type": "application/yaml"},
        content=text,
    )


def _runtime(client: TestClient, headers: dict[str, str], agent_id: str, instance_id: str) -> str:
    issued = client.post(
        f"/v1/agents/{agent_id}/registration-tokens",
        headers=headers,
        json={"reusable": True, "expires_in": 3600},
    )
    assert issued.status_code == 200
    registered = client.post(
        "/v1/token",
        json={
            "grant_type": "registration",
            "registration_token": issued.json()["token"],
            "instance_id": instance_id,
            "host": "app",
            "runtime": {"sdk": "0.9.1"},
        },
    )
    assert registered.status_code == 200
    return str(registered.json()["access_token"])


def _spawn(
    client: TestClient,
    token: str,
    template: str,
    instance_id: str,
    *,
    run_id: str | None,
):
    body: dict[str, object] = {
        "grant_type": "spawn",
        "template": template,
        "instance_id": instance_id,
        "host": "app",
        "runtime": {"sdk": "0.9.1"},
    }
    if run_id is not None:
        body["run_id"] = run_id
    return client.post(
        "/v1/token",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )


def _claims(settings: Settings, token: str) -> dict[str, object]:
    engine = make_engine(settings.database_url)
    try:
        with session_factory(engine)() as session:
            return dict(verify_runtime_token(session, settings, token))
    finally:
        engine.dispose()


def _instance(settings: Settings, instance_id: str) -> Instance:
    engine = make_engine(settings.database_url)
    try:
        with session_factory(engine)() as session:
            row = session.get(Instance, instance_id)
            assert row is not None
            session.expunge(row)
            return row
    finally:
        engine.dispose()
