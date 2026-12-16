"""Spawned children enforce an attenuated policy."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from agent_tessera import AgentPolicy, Tessera
from agent_tessera.audit import verify_audit_log
from agent_tessera.errors import ConfigError, Denied
from agent_tessera.policy.effective import attenuate, build_effective_policy
from agent_tessera.policy.loader import load_agent_policy
from agent_tessera.remote.connection import ServerConnection, ServerSettings
from agent_tessera.remote.identity import RuntimeCredential
from agent_tessera.types import Action, Effect, Reason


def _policy(agent: str, **spec: object) -> AgentPolicy:
    return AgentPolicy.model_validate(
        {
            "apiVersion": "tessera/v1",
            "kind": "AgentPolicy",
            "metadata": {"agent": agent, "environment": "dev"},
            "spec": spec,
        }
    )


def _parent(**agents: object) -> AgentPolicy:
    rules: dict[str, object] = {"may_spawn": [{"template": "helper"}]}
    rules.update(agents)
    return _policy(
        "orchestrator",
        tools={"allow": ["web.search", "files.read"]},
        agents=rules,
    )


def _helper(**spec: object) -> AgentPolicy:
    body: dict[str, object] = {"tools": {"allow": ["web.search", "shell.run", "files.read"]}}
    body.update(spec)
    return _policy("helper", **body)


def test_spawn_denies_a_tool_the_parent_does_not_grant(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    with Tessera("orchestrator", policy=_parent(), audit_path=audit) as parent:
        child = parent.spawn("helper", policy=_helper())
        child.enforce(Action.tool("web.search"))
        with pytest.raises(Denied) as caught:
            child.enforce(Action.tool("shell.run"))
        assert caught.value.decision.reason is Reason.NOT_GRANTED
        assert caught.value.decision.rule == "spawn:attenuation"
        assert child.parent_instance_id == parent.instance_id
    assert verify_audit_log(audit).ok is True


def test_spawn_denies_a_tool_the_template_does_not_grant(tmp_path: Path) -> None:
    helper = _policy("helper", tools={"allow": ["web.search"]})
    with Tessera("orchestrator", policy=_parent(), audit_path=tmp_path / "audit.jsonl") as parent:
        child = parent.spawn("helper", policy=helper)
        with pytest.raises(Denied) as caught:
            child.enforce(Action.tool("files.read"))
    assert caught.value.decision.reason is Reason.NOT_GRANTED
    assert caught.value.decision.rule is None


def test_spawn_restriction_narrows_and_denies(tmp_path: Path) -> None:
    parent_policy = _policy(
        "orchestrator",
        tools={"allow": ["web.search", "files.read"]},
        agents={
            "may_spawn": [
                {
                    "template": "helper",
                    "tools": {"allow": ["web.search"], "deny": ["files.*"]},
                }
            ]
        },
    )
    with Tessera(
        "orchestrator", policy=parent_policy, audit_path=tmp_path / "audit.jsonl"
    ) as parent:
        child = parent.spawn("helper", policy=_helper())
        child.enforce(Action.tool("web.search"))
        with pytest.raises(Denied) as denied:
            child.enforce(Action.tool("files.read"))
    assert denied.value.decision.reason is Reason.DENY_RULE


def test_spawn_without_a_grant_is_denied(tmp_path: Path) -> None:
    policy = _policy("orchestrator", tools={"allow": ["web.search"]})
    with (
        Tessera("orchestrator", policy=policy, audit_path=tmp_path / "audit.jsonl") as parent,
        pytest.raises(Denied) as caught,
    ):
        parent.spawn("helper", policy=_helper())
    assert caught.value.decision.reason is Reason.NOT_GRANTED
    assert caught.value.decision.action.kind is Action.agent("helper").kind


def test_spawn_caps_concurrency_and_keeps_the_run_count(tmp_path: Path) -> None:
    policy = _policy(
        "orchestrator",
        tools={"allow": ["web.search"]},
        agents={"may_spawn": [{"template": "helper", "max_concurrent": 1, "max_per_run": 1}]},
    )
    with Tessera("orchestrator", policy=policy, audit_path=tmp_path / "audit.jsonl") as parent:
        with pytest.raises(Denied) as missing_run:
            parent.spawn("helper", policy=_helper())
        assert missing_run.value.decision.reason is Reason.LIMIT
        with parent.task("run-1"):
            child = parent.spawn("helper", policy=_helper())
            with pytest.raises(Denied) as capped:
                parent.spawn("helper", policy=_helper())
            assert capped.value.decision.reason is Reason.LIMIT
            child.close()
            with pytest.raises(Denied) as per_run:
                parent.spawn("helper", policy=_helper())
    assert per_run.value.decision.reason is Reason.LIMIT


def test_suspending_the_parent_stops_the_child(tmp_path: Path) -> None:
    with Tessera("orchestrator", policy=_parent(), audit_path=tmp_path / "audit.jsonl") as parent:
        child = parent.spawn("helper", policy=_helper())
        parent.suspend()
        with pytest.raises(Denied) as caught:
            child.enforce(Action.tool("web.search"))
    assert caught.value.decision.reason is Reason.SUSPENDED


def test_revoking_the_parent_run_stops_the_child(tmp_path: Path) -> None:
    policy = _policy(
        "orchestrator",
        tools={"allow": ["web.search"]},
        agents={"may_spawn": [{"template": "helper"}]},
        circuit_breaker={"denials": 1, "window": "1h", "action": "revoke_run"},
    )
    with (
        Tessera("orchestrator", policy=policy, audit_path=tmp_path / "audit.jsonl") as parent,
        parent.task("run-revoke"),
    ):
        child = parent.spawn("helper", policy=_policy("helper", tools={"allow": ["web.search"]}))
        with pytest.raises(Denied):
            parent.enforce(Action.tool("shell.exec"))
        with pytest.raises(Denied) as opened:
            parent.enforce(Action.tool("web.search"))
        assert opened.value.decision.reason is Reason.CIRCUIT_OPEN
        with pytest.raises(Denied) as caught:
            child.enforce(Action.tool("web.search"))
    assert caught.value.decision.reason is Reason.RUN_REVOKED


def test_child_keeps_the_principal_and_cannot_widen_delegation(tmp_path: Path) -> None:
    parent_policy = _policy(
        "orchestrator",
        tools={"allow": ["web.search"]},
        agents={"may_spawn": [{"template": "helper"}]},
        delegation={"allow_on_behalf_of": False},
    )
    helper = _policy(
        "helper",
        tools={"allow": ["web.search"]},
        delegation={"allow_on_behalf_of": True},
    )
    with Tessera(
        "orchestrator", policy=parent_policy, audit_path=tmp_path / "audit.jsonl"
    ) as parent:
        with parent.on_behalf_of("ada"):
            child = parent.spawn("helper", policy=helper)
        decision = child.check(Action.tool("web.search"))
    assert decision.effect is Effect.DENY
    assert decision.reason is Reason.DELEGATION
    assert decision.action.principal is not None
    assert decision.action.principal.user == "ada"


def test_child_cannot_spawn_a_template_the_parent_cannot(tmp_path: Path) -> None:
    helper = _policy(
        "helper",
        tools={"allow": ["web.search"]},
        agents={"may_spawn": [{"template": "searcher"}]},
    )
    searcher = _policy("searcher", tools={"allow": ["web.search"]})
    with Tessera("orchestrator", policy=_parent(), audit_path=tmp_path / "audit.jsonl") as parent:
        child = parent.spawn("helper", policy=helper)
        with pytest.raises(Denied) as caught:
            child.spawn("searcher", policy=searcher)
    assert caught.value.decision.reason is Reason.NOT_GRANTED


def test_closing_the_child_does_not_close_the_parent_audit(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    parent = Tessera("orchestrator", policy=_parent(), audit_path=audit)
    child = parent.spawn("helper", policy=_helper())
    child.close()
    parent.enforce(Action.tool("files.read"))
    parent.close()
    assert verify_audit_log(audit).ok is True


def test_template_name_must_match_the_policy(tmp_path: Path) -> None:
    with Tessera("orchestrator", policy=_parent(), audit_path=tmp_path / "audit.jsonl") as parent:
        with pytest.raises(ConfigError, match="not an agent name"):
            parent.spawn("helper-*", policy=_helper())
        with pytest.raises(ConfigError, match="does not match"):
            parent.spawn("helper", policy=_policy("other", tools={"allow": ["web.search"]}))


def test_empty_may_spawn_is_omitted_from_the_policy_dump() -> None:
    policy = _policy("orchestrator", tools={"allow": ["web.search"]})
    dumped = policy.model_dump(mode="json", by_alias=True)
    assert "may_spawn" not in dumped["spec"]["agents"]
    spawned = _parent()
    assert "may_spawn" in spawned.model_dump(mode="json")["spec"]["agents"]


def test_attenuate_takes_the_smaller_step_limit() -> None:
    parent = build_effective_policy(
        _policy(
            "orchestrator",
            tools={"allow": ["web.search"]},
            agents={"may_spawn": [{"template": "helper"}]},
            limits={"max_steps_per_task": 5},
        )
    )
    template = build_effective_policy(
        _policy("helper", tools={"allow": ["web.search"]}, limits={"max_steps_per_task": 20})
    )
    child = attenuate(parent, template, parent.spawn_grants[0])
    assert child.max_steps_per_task is not None
    assert child.max_steps_per_task.value == 5


def test_server_spawn_keeps_the_narrowed_policy(tmp_path: Path) -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/token":
            return httpx.Response(404)
        body = json.loads(request.content)
        seen.append(body)
        assert request.headers["authorization"] == "Bearer parent-token"
        return httpx.Response(
            200,
            json={
                "access_token": "child-token",
                "token_type": "Bearer",
                "expires_in": 900,
                "agent_id": "helper-1",
                "agent": "helper",
                "environment": "dev",
            },
        )

    parent, connection, original = _connected(tmp_path, handler, fail_mode="closed")
    try:
        child = parent.spawn("helper", policy=_helper())
        try:
            assert child.parent_instance_id == parent.instance_id
            assert child._uploader is not None
            assert child._connection is None
            child.enforce(Action.tool("web.search"))
            with pytest.raises(Denied):
                child.enforce(Action.tool("shell.run"))
            assert seen[0]["grant_type"] == "spawn"
            assert seen[0]["template"] == "helper"
            assert seen[0]["instance_id"] == child.instance_id
        finally:
            child.close()
    finally:
        original.close()
        connection._http.close()
        parent.close()


def test_server_spawn_denial_is_a_local_denial(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"error": {"code": "limit", "message": "spawn limit reached"}},
        )

    parent, connection, original = _connected(tmp_path, handler, fail_mode="open")
    try:
        with pytest.raises(Denied) as caught:
            parent.spawn("helper", policy=_helper())
        assert caught.value.decision.reason is Reason.LIMIT
    finally:
        original.close()
        connection._http.close()
        parent.close()


def test_unreachable_server_stays_local_when_fail_open(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    parent, connection, original = _connected(tmp_path, handler, fail_mode="open")
    try:
        child = parent.spawn("helper", policy=_helper())
        try:
            assert child._uploader is None
            child.enforce(Action.tool("web.search"))
        finally:
            child.close()
    finally:
        original.close()
        connection._http.close()
        parent.close()


def _connected(
    tmp_path: Path,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    fail_mode: str,
) -> tuple[Tessera, ServerConnection, httpx.Client]:
    parent = Tessera("orchestrator", policy=_parent())
    settings = ServerSettings(
        url="http://127.0.0.1:9",
        agent_token=None,
        fail_mode=fail_mode,
        cache_dir=tmp_path / "cache",
        timeout=1.0,
        spool_dir=tmp_path / "spool",
    )
    connection = ServerConnection(
        "orchestrator",
        parent.instance_id,
        settings,
        on_policy=lambda _policy, _status: None,
        on_unusable=lambda: None,
        on_rejected=lambda: None,
    )
    original = connection._http
    connection._http = httpx.Client(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(handler),
    )
    connection._credential = RuntimeCredential(
        "parent-token",
        900,
        "parent-1",
        "orchestrator",
        "dev",
    )
    parent._connection = connection
    parent._fail_mode = fail_mode
    return parent, connection, original


def test_spawn_examples_load() -> None:
    examples = Path(__file__).resolve().parents[2] / "policies" / "examples"
    parent = load_agent_policy(examples / "spawn-parent.yaml")
    helper = load_agent_policy(examples / "spawn-helper.yaml")
    assert parent.spec.agents.may_spawn[0].max_concurrent == 2
    assert helper.metadata.agent == "helper"
