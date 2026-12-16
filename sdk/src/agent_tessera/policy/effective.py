"""Merge an agent policy with the baselines that apply to it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from types import MappingProxyType

from agent_tessera.errors import PolicyError
from agent_tessera.policy.models import (
    AgentPolicy,
    ApprovalRule,
    BaselinePolicy,
    CallerConstraint,
    CallerConstraintRule,
    CircuitBreakerSpec,
    Condition,
    Delegation,
    EffectsSpec,
    EffectTag,
    OnMissing,
    PrincipalMode,
    QuotaSpec,
    SpawnGrant,
    SpawnNarrowing,
    parse_duration,
)
from agent_tessera.types import ActionKind

_SECTIONS: tuple[tuple[ActionKind, str], ...] = (
    (ActionKind.MODEL, "models"),
    (ActionKind.TOOL, "tools"),
    (ActionKind.DATA, "data"),
)
_STRICTNESS: dict[str, int] = {"flag": 0, "warn": 1, "block": 2}


@dataclass(frozen=True, slots=True)
class PatternRule:
    """A glob pattern and the rule identifier that produced it.

    Attributes:
        pattern: Shell-style glob matched against a resource name.
        rule: Identifier of the policy entry, such as `agent:tools.allow[0]`.
        literal: Whether `pattern` contains no `*`, `?`, or `[`.
    """

    pattern: str
    rule: str
    literal: bool = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Record whether the pattern is an exact resource name."""
        object.__setattr__(
            self,
            "literal",
            "*" not in self.pattern and "?" not in self.pattern and "[" not in self.pattern,
        )


@dataclass(frozen=True, slots=True)
class ApprovalPatternRule:
    """An approval glob, its conditions, and whether it also grants access.

    Attributes:
        pattern: Shell-style glob matched against a resource name.
        when: Conditions that must all hold before approval is required.
        grants: `True` when the agent policy contributed the entry. Baseline
            entries never grant.
        rule: Identifier of the policy entry.
    """

    pattern: str
    when: tuple[Condition, ...]
    grants: bool
    rule: str


@dataclass(frozen=True, slots=True)
class LimitValue:
    """One numeric limit and the rule that set it.

    Attributes:
        value: Limit threshold. Integers are stored as floats.
        rule: Identifier of the policy entry that supplied the value.
    """

    value: float
    rule: str


@dataclass(frozen=True, slots=True)
class OperatingWindow:
    """Local clock window copied from `autonomy.active_hours`.

    Attributes:
        tz: IANA time zone name.
        days: Weekdays the window covers. Monday is 0 and Sunday is 6.
        start_minute: First allowed minute of the local day, inclusive.
        end_minute: First minute outside the window. When this is earlier
            than `start_minute`, the window crosses midnight.

    Example:
        ```python
        window = OperatingWindow("Europe/Madrid", frozenset({0, 1, 2, 3, 4}), 8 * 60, 20 * 60)
        assert 0 in window.days
        ```
    """

    tz: str
    days: frozenset[int]
    start_minute: int
    end_minute: int


@dataclass(frozen=True, slots=True)
class QuotaLimit:
    """One merged quota and the rule that supplied its ceiling.

    Attributes:
        name: Quota name from the source that set `max`.
        metric: What the counter measures.
        window: How long the counter covers.
        scope: Who shares the counter.
        max: Smallest ceiling among sources with the same key.
        kinds: Action kinds that count, sorted. `None` counts every kind.
        resources: Resource globs that count, sorted. `None` counts every
            resource.
        on_exhausted: `deny` or `suspend`, from the source that set `max`.
        rule: Identifier such as `agent:limits.quotas[daily-tokens]`.

    Example:
        ```python
        quota = QuotaLimit(
            "daily-tokens",
            "tokens",
            "day",
            "agent",
            10,
            ("model",),
            None,
            "deny",
            "agent:limits.quotas[daily-tokens]",
        )
        assert quota.max == 10
        ```
    """

    name: str
    metric: str
    window: str
    scope: str
    max: float
    kinds: tuple[ActionKind, ...] | None
    resources: tuple[str, ...] | None
    on_exhausted: str
    rule: str


@dataclass(frozen=True, slots=True)
class CircuitLimit:
    """Merged circuit breaker.

    Attributes:
        denials: Smallest denial count among the sources that set a breaker.
        window_seconds: Shortest window, in seconds.
        action: `revoke_run` when any source asks for it, otherwise `suspend`.
        rule: Identifier of the source that set `denials`.

    Example:
        ```python
        breaker = CircuitLimit(3, 300, "revoke_run", "baseline/prod:circuit_breaker")
        assert breaker.action == "revoke_run"
        ```
    """

    denials: int
    window_seconds: int
    action: str
    rule: str


@dataclass(frozen=True, slots=True)
class EffectiveControls:
    """Quotas, caps, effects, and autonomy after baseline merge.

    Attributes:
        autonomy: Agent autonomy level. Baselines do not change it.
        active_hours: Operating window, or `None` when the agent may act at
            any time.
        max_output_tokens: Smallest per-call output cap.
        max_input_tokens: Smallest per-call input cap.
        max_tool_arg_bytes: Smallest per-call tool-argument cap.
        max_in_flight_model_calls: Smallest in-flight model-call cap.
        max_in_flight_tool_calls: Smallest in-flight tool-call cap.
        max_concurrent_runs: Smallest concurrent-run cap.
        run_max_duration: Smallest run duration, in seconds.
        run_max_steps: Smallest run step cap.
        run_max_cost_usd: Smallest run spend cap.
        quotas: Merged quotas. Same metric, window, scope, kinds, and
            resources keep the smaller `max`.
        circuit_breaker: Merged breaker, or `None`.
        effect_deny: Denied effect tags, agent entries first. Each item is
            `(tag, rule)`.
        effect_require_approval: Effect tags that require approval, agent
            entries first. Each item is `(tag, rule)`.
        effect_classify: Classification patterns in first-seen order. Each
            item is `(pattern, tags, rule)`. Tags from every source are united.

    Example:
        ```python
        controls = EffectiveControls(
            "interactive",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            (),
            None,
            (),
            (),
            (),
        )
        assert controls.autonomy == "interactive"
        assert controls.quotas == ()
        ```
    """

    autonomy: str
    active_hours: OperatingWindow | None
    max_output_tokens: LimitValue | None
    max_input_tokens: LimitValue | None
    max_tool_arg_bytes: LimitValue | None
    max_in_flight_model_calls: LimitValue | None
    max_in_flight_tool_calls: LimitValue | None
    max_concurrent_runs: LimitValue | None
    run_max_duration: LimitValue | None
    run_max_steps: LimitValue | None
    run_max_cost_usd: LimitValue | None
    quotas: tuple[QuotaLimit, ...]
    circuit_breaker: CircuitLimit | None
    effect_deny: tuple[tuple[EffectTag, str], ...]
    effect_require_approval: tuple[tuple[EffectTag, str], ...]
    effect_classify: tuple[tuple[str, frozenset[EffectTag], str], ...]


@dataclass(frozen=True, slots=True)
class RequiredGuardrail:
    """A guardrail the agent must run, with the strictest missing-action.

    Attributes:
        name: Guardrail name, such as `input.prompt_injection`.
        on_missing: Strictest `on_missing` among the sources that require it.
        rule: Identifier of the source that supplied that strictness.
    """

    name: str
    on_missing: OnMissing
    rule: str


@dataclass(frozen=True, slots=True)
class EffectivePolicy:
    """The agent policy after applicable baselines have constrained it.

    Attributes:
        agent: Agent name.
        environment: Environment name.
        owner: Accountable owner, or `None`.
        version: `sha256:` plus the hex digest of the canonical merged input.
        applied_baselines: Names of baselines that matched, sorted.
        allow: Grant patterns for every action kind.
        deny: Deny patterns for every action kind. Agent entries come first.
        approvals: Approval patterns for every action kind.
        may_be_invoked_by: Patterns for agents that may call this one.
        delegation: On-behalf-of settings from the agent policy.
        max_steps_per_task: Smallest step limit that any source set.
        tokens_per_day: Smallest daily token limit that any source set.
        cost_usd_per_day: Smallest daily spend limit that any source set.
        calls_per_minute: Per-pattern call caps, sorted by pattern.
        required_guardrails: Required guardrails, sorted by name.
        capture_content: Whether audit events may store prompts and responses.
        controls: Merged quotas, caps, effect tags, and autonomy.
        max_chain_depth: Most agents in a chain that reaches this one,
            including this agent. `None` sets no limit.
        allow_reentry: Whether this agent may appear twice in one chain.
        caller_constraint: `own`, `intersect`, or per-caller rules.
        peer_allows: Allow globs for other agents, keyed by agent name and
            action kind. Empty in offline mode. The bundle supplies these
            when `caller_constraint` is `intersect`.
        cap_to_supervisor: Whether model and tool calls must also match the
            resolved supervisor's grants.
        supervisor_grants: Allow globs keyed by supervisor id and action
            kind. Empty until a bundle supplies them.
        supervision_required: Whether a missing supervisor denies every action.
        max_unacknowledged_seconds: Shortest dead-man duration, in seconds.
            `None` disables it.
        spawn_grants: Templates this agent may start. Empty grants no spawn.
        attenuation_allows: Extra allow sets a spawned child must also match.
            Empty for every policy that was not produced by `attenuate`.
            Each mapping lists globs by action kind. A kind that is present
            must match one of its globs. A kind that is absent is not further
            narrowed.
    """

    agent: str
    environment: str
    owner: str | None
    version: str
    applied_baselines: tuple[str, ...]
    allow: Mapping[ActionKind, tuple[PatternRule, ...]]
    deny: Mapping[ActionKind, tuple[PatternRule, ...]]
    approvals: Mapping[ActionKind, tuple[ApprovalPatternRule, ...]]
    may_be_invoked_by: tuple[PatternRule, ...]
    delegation: Delegation
    max_steps_per_task: LimitValue | None
    tokens_per_day: LimitValue | None
    cost_usd_per_day: LimitValue | None
    calls_per_minute: tuple[tuple[str, LimitValue], ...]
    required_guardrails: tuple[RequiredGuardrail, ...]
    capture_content: bool
    controls: EffectiveControls
    max_chain_depth: int | None
    allow_reentry: bool
    caller_constraint: CallerConstraint | tuple[CallerConstraintRule, ...]
    peer_allows: Mapping[str, Mapping[ActionKind, tuple[str, ...]]] = field(default_factory=dict)
    cap_to_supervisor: bool = False
    supervisor_grants: Mapping[str, Mapping[ActionKind, tuple[str, ...]]] = field(
        default_factory=dict
    )
    supervision_required: bool = False
    max_unacknowledged_seconds: int | None = None
    spawn_grants: tuple[SpawnGrant, ...] = ()
    attenuation_allows: tuple[Mapping[ActionKind, tuple[str, ...]], ...] = ()


def build_effective_policy(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy] = (),
) -> EffectivePolicy:
    """Merge an agent policy with every baseline that selects it.

    Args:
        agent: Agent policy that grants permissions.
        baselines: Candidate baselines. Only those whose selector matches are
            applied, in name order.

    Returns:
        The effective policy used for evaluation.

    Raises:
        PolicyError: If two baselines share a name, or an applied baseline
            requires an owner and the agent names none.

    Example:
        ```python
        from agent_tessera.policy.effective import build_effective_policy
        from agent_tessera.policy.models import AgentPolicy

        policy = AgentPolicy.model_validate(
            {
                "apiVersion": "tessera/v1",
                "kind": "AgentPolicy",
                "metadata": {"agent": "bot"},
            }
        )
        effective = build_effective_policy(policy)
        assert effective.agent == "bot"
        assert effective.version.startswith("sha256:")
        ```
    """
    _reject_duplicate_baselines(baselines)
    applicable = tuple(
        sorted(
            (baseline for baseline in baselines if baseline.spec.selector.matches(agent.metadata)),
            key=lambda baseline: baseline.metadata.name,
        )
    )
    for baseline in applicable:
        if baseline.spec.require_owner and agent.metadata.owner is None:
            raise PolicyError(f"owner required by baseline {baseline.metadata.name}")
    return EffectivePolicy(
        agent=agent.metadata.agent,
        environment=agent.metadata.environment,
        owner=agent.metadata.owner,
        version=_version(agent, applicable),
        applied_baselines=tuple(baseline.metadata.name for baseline in applicable),
        allow=_allow(agent),
        deny=_deny(agent, applicable),
        approvals=_approvals(agent, applicable),
        may_be_invoked_by=_patterns(
            agent.spec.agents.may_be_invoked_by,
            "agent:agents.may_be_invoked_by",
        ),
        delegation=agent.spec.delegation,
        max_steps_per_task=_minimum_limit(agent, applicable, "max_steps_per_task"),
        tokens_per_day=_minimum_limit(agent, applicable, "tokens_per_day"),
        cost_usd_per_day=_minimum_limit(agent, applicable, "cost_usd_per_day"),
        calls_per_minute=_calls_per_minute(agent, applicable),
        required_guardrails=_guardrails(agent, applicable),
        capture_content=agent.spec.audit.capture_content,
        controls=_controls(agent, applicable),
        max_chain_depth=agent.spec.agents.max_chain_depth,
        allow_reentry=agent.spec.agents.allow_reentry,
        caller_constraint=agent.spec.agents.caller_constraint,
        cap_to_supervisor=agent.spec.supervision.cap_to_supervisor,
        supervision_required=_supervision_required(agent, applicable),
        max_unacknowledged_seconds=_ack_limit(agent, applicable),
        spawn_grants=agent.spec.agents.may_spawn,
    )


def _supervision_required(agent: AgentPolicy, baselines: Sequence[BaselinePolicy]) -> bool:
    """Return whether a missing supervisor denies every action.

    Args:
        agent: Agent policy.
        baselines: Baselines that apply to the agent.

    Returns:
        `True` when the agent or any baseline requires a supervisor.
    """
    if agent.spec.supervision.required:
        return True
    return any(baseline.spec.supervision.required for baseline in baselines)


def _ack_limit(agent: AgentPolicy, baselines: Sequence[BaselinePolicy]) -> int | None:
    """Return the shortest dead-man duration.

    Args:
        agent: Agent policy.
        baselines: Baselines that apply to the agent.

    Returns:
        Seconds, or `None` when nobody sets `max_unacknowledged`.
    """
    texts = [agent.spec.supervision.max_unacknowledged]
    texts.extend(baseline.spec.supervision.max_unacknowledged for baseline in baselines)
    parsed = [parse_duration(text) for text in texts if text]
    if not parsed:
        return None
    return min(parsed)


def _reject_duplicate_baselines(baselines: Sequence[BaselinePolicy]) -> None:
    """Raise when two baselines use the same name.

    Args:
        baselines: Baselines supplied by the caller, applied or not.

    Raises:
        PolicyError: If a name appears more than once.
    """
    seen: set[str] = set()
    for baseline in baselines:
        name = baseline.metadata.name
        if name in seen:
            raise PolicyError(f"duplicate baseline name {name}")
        seen.add(name)


def _source(name: str) -> str:
    """Return the rule-identifier prefix for a baseline.

    Args:
        name: Baseline name.

    Returns:
        `baseline/<name>`.
    """
    return f"baseline/{name}"


def _patterns(values: Sequence[str], prefix: str) -> tuple[PatternRule, ...]:
    """Build indexed pattern rules.

    Args:
        values: Glob patterns in policy order.
        prefix: Rule identifier without the index, such as `agent:tools.allow`.

    Returns:
        One rule per pattern.
    """
    return tuple(PatternRule(pattern, f"{prefix}[{index}]") for index, pattern in enumerate(values))


def _allow(agent: AgentPolicy) -> Mapping[ActionKind, tuple[PatternRule, ...]]:
    """Collect grant patterns from the agent policy.

    Args:
        agent: Agent policy.

    Returns:
        Allow rules for every action kind. Baselines never add grants.
    """
    allowed: dict[ActionKind, tuple[PatternRule, ...]] = {
        kind: _patterns(getattr(agent.spec, section).allow, f"agent:{section}.allow")
        for kind, section in _SECTIONS
    }
    allowed[ActionKind.AGENT] = _patterns(
        agent.spec.agents.may_invoke,
        "agent:agents.may_invoke",
    )
    return MappingProxyType(allowed)


def _deny(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> Mapping[ActionKind, tuple[PatternRule, ...]]:
    """Collect deny patterns, agent first and then baselines by name.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        Deny rules for every action kind. Agent calls have no deny list.
    """
    denied: dict[ActionKind, tuple[PatternRule, ...]] = {}
    for kind, section in _SECTIONS:
        rules = list(_patterns(getattr(agent.spec, section).deny, f"agent:{section}.deny"))
        for baseline in baselines:
            source = _source(baseline.metadata.name)
            rules.extend(
                _patterns(getattr(baseline.spec, section).deny, f"{source}:{section}.deny")
            )
        denied[kind] = tuple(rules)
    denied[ActionKind.AGENT] = ()
    return MappingProxyType(denied)


def _approval_rules(
    rules: Sequence[ApprovalRule],
    prefix: str,
    *,
    grants: bool,
) -> tuple[ApprovalPatternRule, ...]:
    """Build approval rules from one policy section.

    Args:
        rules: Approval rules from a resource section.
        prefix: Rule identifier without the index.
        grants: Whether these entries also grant the resource.

    Returns:
        Approval pattern rules in policy order.
    """
    return tuple(
        ApprovalPatternRule(
            pattern=rule.name,
            when=rule.when,
            grants=grants,
            rule=f"{prefix}[{index}]",
        )
        for index, rule in enumerate(rules)
    )


def _approvals(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> Mapping[ActionKind, tuple[ApprovalPatternRule, ...]]:
    """Collect approval patterns, agent entries first.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        Approval rules for every action kind. Agent calls have none.
    """
    approvals: dict[ActionKind, tuple[ApprovalPatternRule, ...]] = {}
    for kind, section in _SECTIONS:
        rules = list(
            _approval_rules(
                getattr(agent.spec, section).require_approval,
                f"agent:{section}.require_approval",
                grants=True,
            )
        )
        for baseline in baselines:
            source = _source(baseline.metadata.name)
            rules.extend(
                _approval_rules(
                    getattr(baseline.spec, section).require_approval,
                    f"{source}:{section}.require_approval",
                    grants=False,
                )
            )
        approvals[kind] = tuple(rules)
    approvals[ActionKind.AGENT] = ()
    return MappingProxyType(approvals)


def _minimum_limit(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
    field: str,
) -> LimitValue | None:
    """Return the smallest set value for one scalar limit.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.
        field: Limit field name.

    Returns:
        The minimum value. On a tie the agent rule is kept. `None` when no
        source sets the limit.
    """
    chosen = _limit_value(getattr(agent.spec.limits, field), f"agent:limits.{field}")
    for baseline in baselines:
        source = _source(baseline.metadata.name)
        candidate = _limit_value(
            getattr(baseline.spec.limits, field),
            f"{source}:limits.{field}",
        )
        if candidate is None:
            continue
        if chosen is None or candidate.value < chosen.value:
            chosen = candidate
    return chosen


def _limit_value(value: int | float | None, rule: str) -> LimitValue | None:
    """Wrap a limit when a source set one.

    Args:
        value: Raw limit, or `None` when unset.
        rule: Rule identifier for the source.

    Returns:
        The wrapped limit, or `None`.
    """
    if value is None:
        return None
    return LimitValue(float(value), rule)


def _calls_per_minute(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> tuple[tuple[str, LimitValue], ...]:
    """Union per-pattern call caps, keeping the smaller value.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        `(pattern, limit)` pairs sorted by pattern.
    """
    chosen: dict[str, LimitValue] = {}

    def consider(pattern: str, value: int, rule: str) -> None:
        candidate = LimitValue(float(value), rule)
        current = chosen.get(pattern)
        if current is None or candidate.value < current.value:
            chosen[pattern] = candidate

    for pattern, value in agent.spec.limits.calls_per_minute.items():
        consider(pattern, value, f"agent:limits.calls_per_minute[{pattern}]")
    for baseline in baselines:
        source = _source(baseline.metadata.name)
        for pattern, value in baseline.spec.limits.calls_per_minute.items():
            consider(pattern, value, f"{source}:limits.calls_per_minute[{pattern}]")
    return tuple(sorted(chosen.items()))


def _guardrails(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> tuple[RequiredGuardrail, ...]:
    """Union required guardrails and keep the strictest missing-action.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        Required guardrails sorted by name. Equal strictness keeps the agent.
    """
    chosen: dict[str, RequiredGuardrail] = {}

    def consider(names: Sequence[str], on_missing: OnMissing, prefix: str) -> None:
        for index, name in enumerate(names):
            candidate = RequiredGuardrail(name, on_missing, f"{prefix}[{index}]")
            current = chosen.get(name)
            if current is None or _STRICTNESS[on_missing] > _STRICTNESS[current.on_missing]:
                chosen[name] = candidate

    consider(
        agent.spec.guardrails.required,
        agent.spec.guardrails.on_missing,
        "agent:guardrails.required",
    )
    for baseline in baselines:
        source = _source(baseline.metadata.name)
        consider(
            baseline.spec.guardrails.required,
            baseline.spec.guardrails.on_missing,
            f"{source}:guardrails.required",
        )
    return tuple(chosen[name] for name in sorted(chosen))


def _controls(agent: AgentPolicy, baselines: Sequence[BaselinePolicy]) -> EffectiveControls:
    """Merge v0.3 caps, quotas, effects, and the agent operating window.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        The merged controls. Numeric caps keep the smallest value. On a tie
        the agent rule is kept.
    """
    return EffectiveControls(
        autonomy=agent.metadata.autonomy.level,
        active_hours=_operating_window(agent),
        max_output_tokens=_nested_limit(agent, baselines, "per_call", "max_output_tokens"),
        max_input_tokens=_nested_limit(agent, baselines, "per_call", "max_input_tokens"),
        max_tool_arg_bytes=_nested_limit(agent, baselines, "per_call", "max_tool_arg_bytes"),
        max_in_flight_model_calls=_nested_limit(
            agent, baselines, "concurrency", "max_in_flight_model_calls"
        ),
        max_in_flight_tool_calls=_nested_limit(
            agent, baselines, "concurrency", "max_in_flight_tool_calls"
        ),
        max_concurrent_runs=_nested_limit(agent, baselines, "concurrency", "max_concurrent_runs"),
        run_max_duration=_duration_limit(agent, baselines),
        run_max_steps=_nested_limit(agent, baselines, "run", "max_steps"),
        run_max_cost_usd=_nested_limit(agent, baselines, "run", "max_cost_usd"),
        quotas=_merged_quotas(agent, baselines),
        circuit_breaker=_merged_circuit(agent, baselines),
        effect_deny=_merged_effect_list(agent, baselines, "deny"),
        effect_require_approval=_merged_effect_list(agent, baselines, "require_approval"),
        effect_classify=_merged_classify(agent, baselines),
    )


def _nested_limit(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
    group: str,
    field: str,
) -> LimitValue | None:
    """Return the smallest set value for one nested limit.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.
        group: Limit group, such as `per_call` or `run`.
        field: Field inside that group.

    Returns:
        The minimum value. On a tie the agent rule is kept. `None` when no
        source sets the limit.
    """
    chosen = _limit_value(
        getattr(getattr(agent.spec.limits, group), field),
        f"agent:limits.{group}.{field}",
    )
    for baseline in baselines:
        source = _source(baseline.metadata.name)
        candidate = _limit_value(
            getattr(getattr(baseline.spec.limits, group), field),
            f"{source}:limits.{group}.{field}",
        )
        if candidate is None:
            continue
        if chosen is None or candidate.value < chosen.value:
            chosen = candidate
    return chosen


def _duration_limit(agent: AgentPolicy, baselines: Sequence[BaselinePolicy]) -> LimitValue | None:
    """Return the shortest run duration, in seconds.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        The minimum duration. On a tie the agent rule is kept. `None` when no
        source sets `run.max_duration`.
    """
    chosen = _seconds_limit(agent.spec.limits.run.max_duration, "agent:limits.run.max_duration")
    for baseline in baselines:
        source = _source(baseline.metadata.name)
        candidate = _seconds_limit(
            baseline.spec.limits.run.max_duration,
            f"{source}:limits.run.max_duration",
        )
        if candidate is None:
            continue
        if chosen is None or candidate.value < chosen.value:
            chosen = candidate
    return chosen


def _seconds_limit(value: str | None, rule: str) -> LimitValue | None:
    """Wrap a duration string as a number of seconds.

    Args:
        value: Duration text, or `None` when unset.
        rule: Rule identifier for the source.

    Returns:
        The wrapped duration, or `None`.
    """
    if value is None:
        return None
    return LimitValue(float(parse_duration(value)), rule)


def _merged_quotas(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> tuple[QuotaLimit, ...]:
    """Keep the smaller ceiling for each quota key.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        Merged quotas in first-seen order. The key is metric, window, scope,
        kinds, and resources.
    """
    chosen: dict[tuple[object, ...], QuotaLimit] = {}
    for source, quotas in _quota_sources(agent, baselines):
        for quota in quotas:
            candidate = _quota_limit(quota, source)
            current = chosen.get(_quota_key(quota))
            if current is None or candidate.max < current.max:
                chosen[_quota_key(quota)] = candidate
    return tuple(chosen.values())


def _quota_sources(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> tuple[tuple[str, tuple[QuotaSpec, ...]], ...]:
    """List quota sections, agent first and then baselines by name.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        `(source, quotas)` pairs.
    """
    sources = [("agent", agent.spec.limits.quotas)]
    sources.extend(
        (_source(baseline.metadata.name), baseline.spec.limits.quotas) for baseline in baselines
    )
    return tuple(sources)


def _quota_limit(quota: QuotaSpec, source: str) -> QuotaLimit:
    """Copy one quota into the merged form.

    Args:
        quota: Quota from one policy document.
        source: `agent` or `baseline/<name>`.

    Returns:
        The quota with a rule identifier.
    """
    return QuotaLimit(
        name=quota.name,
        metric=quota.metric,
        window=quota.window,
        scope=quota.scope,
        max=quota.max,
        kinds=None if quota.kinds is None else tuple(sorted(quota.kinds, key=str)),
        resources=None if quota.resources is None else tuple(sorted(quota.resources)),
        on_exhausted=quota.on_exhausted,
        rule=f"{source}:limits.quotas[{quota.name}]",
    )


def _quota_key(quota: QuotaSpec) -> tuple[object, ...]:
    """Return the identity used to merge two quotas.

    Args:
        quota: Quota from one policy document.

    Returns:
        Metric, window, scope, and sorted kind and resource filters.
    """
    kinds = None if quota.kinds is None else tuple(sorted(quota.kinds, key=str))
    resources = None if quota.resources is None else tuple(sorted(quota.resources))
    return (quota.metric, quota.window, quota.scope, kinds, resources)


def _merged_circuit(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> CircuitLimit | None:
    """Combine circuit breakers by the strictest count, window, and action.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        The merged breaker. `None` when no source sets one. `revoke_run`
        wins over `suspend`.
    """
    denials: LimitValue | None = None
    window: LimitValue | None = None
    action = "suspend"
    for source, breaker in _circuit_sources(agent, baselines):
        if breaker is None:
            continue
        rule = f"{source}:circuit_breaker"
        candidate_denials = LimitValue(float(breaker.denials), rule)
        candidate_window = LimitValue(float(parse_duration(breaker.window)), rule)
        if denials is None or candidate_denials.value < denials.value:
            denials = candidate_denials
        if window is None or candidate_window.value < window.value:
            window = candidate_window
        if breaker.action == "revoke_run":
            action = "revoke_run"
    if denials is None or window is None:
        return None
    return CircuitLimit(int(denials.value), int(window.value), action, denials.rule)


def _circuit_sources(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> tuple[tuple[str, CircuitBreakerSpec | None], ...]:
    """List circuit breakers, agent first and then baselines by name.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        `(source, breaker)` pairs. `breaker` is `None` when that source sets
        none.
    """
    sources: list[tuple[str, CircuitBreakerSpec | None]] = [("agent", agent.spec.circuit_breaker)]
    sources.extend(
        (_source(baseline.metadata.name), baseline.spec.circuit_breaker) for baseline in baselines
    )
    return tuple(sources)


def _merged_effect_list(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
    field: str,
) -> tuple[tuple[EffectTag, str], ...]:
    """Append effect tags, keeping the first source for each tag.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.
        field: `deny` or `require_approval`.

    Returns:
        `(tag, rule)` pairs in first-seen order.
    """
    chosen: list[tuple[EffectTag, str]] = []
    seen: set[str] = set()
    for source, effects in _effect_sources(agent, baselines):
        for tag in getattr(effects, field):
            if tag in seen:
                continue
            seen.add(tag)
            chosen.append((tag, f"{source}:effects.{field}"))
    return tuple(chosen)


def _merged_classify(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> tuple[tuple[str, frozenset[EffectTag], str], ...]:
    """Union classification tags for each pattern.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        `(pattern, tags, rule)` triples. The rule names the first source that
        wrote the pattern. Tags from later sources are added.
    """
    chosen: dict[str, tuple[set[EffectTag], str]] = {}
    for source, effects in _effect_sources(agent, baselines):
        for pattern, tags in effects.classify.items():
            current = chosen.get(pattern)
            if current is None:
                chosen[pattern] = (set(tags), f"{source}:effects.classify")
                continue
            current[0].update(tags)
    return tuple((pattern, frozenset(tags), rule) for pattern, (tags, rule) in chosen.items())


def _effect_sources(
    agent: AgentPolicy,
    baselines: Sequence[BaselinePolicy],
) -> tuple[tuple[str, EffectsSpec], ...]:
    """List effect sections, agent first and then baselines by name.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        `(source, effects)` pairs.
    """
    sources: list[tuple[str, EffectsSpec]] = [("agent", agent.spec.effects)]
    sources.extend(
        (_source(baseline.metadata.name), baseline.spec.effects) for baseline in baselines
    )
    return tuple(sources)


_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _operating_window(agent: AgentPolicy) -> OperatingWindow | None:
    """Copy the agent's operating window into weekday numbers.

    Args:
        agent: Agent policy.

    Returns:
        The window, or `None` when the agent has no `active_hours`.
    """
    hours = agent.metadata.autonomy.active_hours
    if hours is None:
        return None
    return OperatingWindow(
        tz=hours.tz,
        days=frozenset(_weekday_numbers(hours.days)),
        start_minute=_clock_minute(hours.from_),
        end_minute=_clock_minute(hours.to),
    )


def _weekday_numbers(days: tuple[str, ...]) -> tuple[int, ...]:
    """Expand weekday names and ranges to Monday-based indexes.

    Args:
        days: Tokens such as `mon` or `mon-fri`.

    Returns:
        Weekday indexes. Monday is 0.
    """
    chosen: list[int] = []
    for token in days:
        if token in _WEEKDAYS:
            chosen.append(_WEEKDAYS.index(token))
            continue
        start, _, end = token.partition("-")
        for index in range(_WEEKDAYS.index(start), _WEEKDAYS.index(end) + 1):
            if index not in chosen:
                chosen.append(index)
    return tuple(chosen)


def _clock_minute(value: str) -> int:
    """Convert `HH:MM` to minutes after midnight.

    Args:
        value: Clock time validated by the policy schema.

    Returns:
        Minutes from 0 through 1439.
    """
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def _version(agent: AgentPolicy, baselines: Sequence[BaselinePolicy]) -> str:
    """Hash the agent policy and the baselines that were applied.

    Args:
        agent: Agent policy.
        baselines: Applicable baselines, already sorted by name.

    Returns:
        `sha256:` plus 64 hex characters.
    """
    canonical = json.dumps(
        {
            "agent": agent.model_dump(mode="json", by_alias=True),
            "baselines": [
                baseline.model_dump(mode="json", by_alias=True) for baseline in baselines
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return f"sha256:{digest}"


_AUTONOMY_RANK = {"assistive": 0, "interactive": 1, "supervised": 2, "autonomous": 3}
_NO_MATCH = "\x00"
_NARROWING_KINDS: tuple[tuple[ActionKind, str], ...] = (
    (ActionKind.MODEL, "models"),
    (ActionKind.TOOL, "tools"),
    (ActionKind.DATA, "data"),
    (ActionKind.AGENT, "agents"),
)


def attenuate(
    parent: EffectivePolicy,
    template: EffectivePolicy,
    grant: SpawnGrant,
) -> EffectivePolicy:
    """Build the policy a spawned child is allowed to enforce.

    The child starts from the template and then loses anything the parent
    does not grant, plus the grant's own allow intersection and denies.
    Numeric limits take the smaller value. The child's spawn grants are the
    template grants that sit inside the parent's grants, with the smaller
    concurrency caps.

    Args:
        parent: Effective policy of the agent calling `spawn`.
        template: Effective policy of the registered template.
        grant: The `may_spawn` entry that authorized this spawn.

    Returns:
        The attenuated policy. Its version is a digest of the two inputs
        and the grant.

    Example:
        ```python
        from agent_tessera.policy.effective import attenuate, build_effective_policy
        from agent_tessera.policy.models import AgentPolicy

        parent = build_effective_policy(
            AgentPolicy.model_validate(
                {
                    "apiVersion": "tessera/v1",
                    "kind": "AgentPolicy",
                    "metadata": {"agent": "orchestrator"},
                    "spec": {
                        "tools": {"allow": ["web.search"]},
                        "agents": {"may_spawn": [{"template": "helper"}]},
                    },
                }
            )
        )
        template = build_effective_policy(
            AgentPolicy.model_validate(
                {
                    "apiVersion": "tessera/v1",
                    "kind": "AgentPolicy",
                    "metadata": {"agent": "helper"},
                    "spec": {"tools": {"allow": ["web.search", "shell.run"]}},
                }
            )
        )
        child = attenuate(parent, template, parent.spawn_grants[0])
        assert child.agent == "helper"
        assert child.attenuation_allows
        ```
    """
    groups: list[Mapping[ActionKind, tuple[str, ...]]] = [_grant_patterns(parent)]
    restriction = _restriction_allows(grant)
    if restriction is not None:
        groups.append(restriction)
    return replace(
        template,
        version=_attenuated_version(parent, template, grant),
        deny=_merge_denies(template, parent, grant),
        delegation=_tighter_delegation(parent.delegation, template.delegation),
        max_steps_per_task=_min_limit(parent.max_steps_per_task, template.max_steps_per_task),
        tokens_per_day=_min_limit(parent.tokens_per_day, template.tokens_per_day),
        cost_usd_per_day=_min_limit(parent.cost_usd_per_day, template.cost_usd_per_day),
        calls_per_minute=_merge_rates(parent.calls_per_minute, template.calls_per_minute),
        required_guardrails=_merge_guardrails(
            parent.required_guardrails,
            template.required_guardrails,
        ),
        capture_content=parent.capture_content and template.capture_content,
        controls=_tighter_controls(parent.controls, template.controls),
        max_chain_depth=_min_optional_int(parent.max_chain_depth, template.max_chain_depth),
        allow_reentry=parent.allow_reentry and template.allow_reentry,
        cap_to_supervisor=parent.cap_to_supervisor or template.cap_to_supervisor,
        supervisor_grants=_spawn_supervisor_grants(parent, template),
        supervision_required=parent.supervision_required or template.supervision_required,
        max_unacknowledged_seconds=_min_optional_int(
            parent.max_unacknowledged_seconds,
            template.max_unacknowledged_seconds,
        ),
        spawn_grants=_narrow_spawns(parent.spawn_grants, template.spawn_grants),
        attenuation_allows=tuple(groups),
    )


def _grant_patterns(policy: EffectivePolicy) -> Mapping[ActionKind, tuple[str, ...]]:
    """Return the globs that grant each action kind.

    Approval rules that grant are included. Baseline approval rules do not
    grant, so they are left out.

    Args:
        policy: Effective policy whose grants form one attenuation set.

    Returns:
        Allow globs for every action kind. An empty tuple grants nothing
        of that kind.
    """
    grouped: dict[ActionKind, tuple[str, ...]] = {}
    for kind in ActionKind:
        patterns = [rule.pattern for rule in policy.allow[kind]]
        patterns.extend(rule.pattern for rule in policy.approvals[kind] if rule.grants)
        grouped[kind] = tuple(patterns)
    return MappingProxyType(grouped)


def _restriction_allows(grant: SpawnGrant) -> Mapping[ActionKind, tuple[str, ...]] | None:
    """Return the grant's extra allow intersection, if it has one.

    Args:
        grant: Spawn grant that may narrow the child.

    Returns:
        Globs for the kinds the grant lists under `allow`. `None` when every
        allow list is empty.
    """
    grouped: dict[ActionKind, tuple[str, ...]] = {}
    for kind, _name in _NARROWING_KINDS:
        allow = _narrowing(grant, kind).allow
        if allow:
            grouped[kind] = allow
    if not grouped:
        return None
    return MappingProxyType(grouped)


def _narrowing(grant: SpawnGrant, kind: ActionKind) -> SpawnNarrowing:
    """Return the narrowing for one action kind.

    Args:
        grant: Spawn grant.
        kind: Action kind to read.

    Returns:
        The matching narrowing.
    """
    options = {
        ActionKind.MODEL: grant.models,
        ActionKind.TOOL: grant.tools,
        ActionKind.DATA: grant.data,
        ActionKind.AGENT: grant.agents,
    }
    return options[kind]


def _merge_denies(
    template: EffectivePolicy,
    parent: EffectivePolicy,
    grant: SpawnGrant,
) -> Mapping[ActionKind, tuple[PatternRule, ...]]:
    """Unite template, parent, and grant denies.

    Args:
        template: Template policy.
        parent: Parent policy.
        grant: Spawn grant whose `deny` lists are added last.

    Returns:
        Deny rules for every action kind.
    """
    denied: dict[ActionKind, tuple[PatternRule, ...]] = {}
    names = dict(_NARROWING_KINDS)
    for kind in ActionKind:
        rules = list(template.deny[kind])
        rules.extend(parent.deny[kind])
        rules.extend(
            PatternRule(pattern, f"spawn:{names[kind]}.deny[{index}]")
            for index, pattern in enumerate(_narrowing(grant, kind).deny)
        )
        denied[kind] = tuple(rules)
    return MappingProxyType(denied)


def _tighter_delegation(parent: Delegation, template: Delegation) -> Delegation:
    """Return the delegation settings both policies allow.

    Args:
        parent: Parent delegation.
        template: Template delegation.

    Returns:
        A delegation the child cannot use more widely than either source.
    """
    if parent.user_groups and template.user_groups:
        groups = tuple(sorted(set(parent.user_groups) & set(template.user_groups)))
    elif parent.user_groups:
        groups = parent.user_groups
    else:
        groups = template.user_groups
    principal: PrincipalMode
    if "forbidden" in {parent.principal, template.principal}:
        principal = "forbidden"
    elif "required" in {parent.principal, template.principal}:
        principal = "required"
    else:
        principal = "optional"
    return Delegation(
        allow_on_behalf_of=parent.allow_on_behalf_of and template.allow_on_behalf_of,
        user_groups=groups,
        principal=principal,
    )


def _min_limit(left: LimitValue | None, right: LimitValue | None) -> LimitValue | None:
    """Return the smaller numeric limit.

    Args:
        left: One source's limit. `None` sets no limit.
        right: The other source's limit. `None` sets no limit.

    Returns:
        The limit with the smaller value, or the only one that is set.
    """
    if left is None:
        return right
    if right is None:
        return left
    return left if left.value <= right.value else right


def _min_optional_int(left: int | None, right: int | None) -> int | None:
    """Return the smaller integer cap.

    Args:
        left: One cap. `None` sets no cap.
        right: The other cap. `None` sets no cap.

    Returns:
        The smaller cap, or the only one that is set.
    """
    if left is None:
        return right
    if right is None:
        return left
    return min(left, right)


def _merge_rates(
    parent: tuple[tuple[str, LimitValue], ...],
    template: tuple[tuple[str, LimitValue], ...],
) -> tuple[tuple[str, LimitValue], ...]:
    """Keep the smaller per-minute cap for each pattern.

    Args:
        parent: Parent call caps.
        template: Template call caps.

    Returns:
        Caps sorted by pattern. A pattern set on only one side is kept.
    """
    rates: dict[str, LimitValue] = {}
    for pattern, limit in (*template, *parent):
        current = rates.get(pattern)
        if current is None or limit.value < current.value:
            rates[pattern] = limit
    return tuple(sorted(rates.items()))


def _merge_guardrails(
    parent: tuple[RequiredGuardrail, ...],
    template: tuple[RequiredGuardrail, ...],
) -> tuple[RequiredGuardrail, ...]:
    """Unite required guardrails and keep the stricter missing-action.

    Args:
        parent: Parent guardrails.
        template: Template guardrails.

    Returns:
        Guardrails sorted by name.
    """
    by_name: dict[str, RequiredGuardrail] = {}
    for item in (*template, *parent):
        current = by_name.get(item.name)
        if current is None or _STRICTNESS[item.on_missing] > _STRICTNESS[current.on_missing]:
            by_name[item.name] = item
    return tuple(by_name[name] for name in sorted(by_name))


def _tighter_controls(parent: EffectiveControls, template: EffectiveControls) -> EffectiveControls:
    """Return controls the child cannot exceed.

    Args:
        parent: Parent controls.
        template: Template controls.

    Returns:
        Controls with the smaller numeric caps, the less autonomous level,
        and the union of effect denies and quotas.
    """
    return replace(
        template,
        autonomy=_lower_autonomy(parent.autonomy, template.autonomy),
        active_hours=_tighter_window(parent.active_hours, template.active_hours),
        max_output_tokens=_min_limit(parent.max_output_tokens, template.max_output_tokens),
        max_input_tokens=_min_limit(parent.max_input_tokens, template.max_input_tokens),
        max_tool_arg_bytes=_min_limit(parent.max_tool_arg_bytes, template.max_tool_arg_bytes),
        max_in_flight_model_calls=_min_limit(
            parent.max_in_flight_model_calls,
            template.max_in_flight_model_calls,
        ),
        max_in_flight_tool_calls=_min_limit(
            parent.max_in_flight_tool_calls,
            template.max_in_flight_tool_calls,
        ),
        max_concurrent_runs=_min_limit(parent.max_concurrent_runs, template.max_concurrent_runs),
        run_max_duration=_min_limit(parent.run_max_duration, template.run_max_duration),
        run_max_steps=_min_limit(parent.run_max_steps, template.run_max_steps),
        run_max_cost_usd=_min_limit(parent.run_max_cost_usd, template.run_max_cost_usd),
        quotas=template.quotas + parent.quotas,
        circuit_breaker=_tighter_breaker(parent.circuit_breaker, template.circuit_breaker),
        effect_deny=_union_tags(template.effect_deny, parent.effect_deny),
        effect_require_approval=_union_tags(
            template.effect_require_approval,
            parent.effect_require_approval,
        ),
        effect_classify=template.effect_classify + parent.effect_classify,
    )


def _lower_autonomy(parent: str, template: str) -> str:
    """Return the less autonomous of two levels.

    Args:
        parent: Parent autonomy level.
        template: Template autonomy level.

    Returns:
        The level with the lower rank. An unknown level stays the template.
    """
    parent_rank = _AUTONOMY_RANK.get(parent)
    template_rank = _AUTONOMY_RANK.get(template)
    if parent_rank is None or template_rank is None:
        return template
    return parent if parent_rank <= template_rank else template


def _tighter_window(
    parent: OperatingWindow | None,
    template: OperatingWindow | None,
) -> OperatingWindow | None:
    """Return the operating window the child must stay inside.

    Args:
        parent: Parent window. `None` means the parent may act at any time.
        template: Template window. `None` means the template may act at any time.

    Returns:
        The only window that is set. When both are set, the parent window.
    """
    if parent is None:
        return template
    return parent


def _tighter_breaker(
    parent: CircuitLimit | None,
    template: CircuitLimit | None,
) -> CircuitLimit | None:
    """Return the breaker that opens sooner.

    Args:
        parent: Parent breaker. `None` disables it.
        template: Template breaker. `None` disables it.

    Returns:
        The breaker with the smaller denial count. `revoke_run` wins when
        either source asks for it. `None` only when both are unset.
    """
    if parent is None:
        return template
    if template is None:
        return parent
    denials = parent if parent.denials <= template.denials else template
    action = "revoke_run" if "revoke_run" in {parent.action, template.action} else "suspend"
    return CircuitLimit(
        denials.denials,
        min(parent.window_seconds, template.window_seconds),
        action,
        denials.rule,
    )


def _union_tags(
    first: tuple[tuple[EffectTag, str], ...],
    second: tuple[tuple[EffectTag, str], ...],
) -> tuple[tuple[EffectTag, str], ...]:
    """Unite effect-tag rules, keeping the first rule for each tag.

    Args:
        first: Tags that take priority.
        second: Tags added when they are not already present.

    Returns:
        The combined tag rules.
    """
    seen: set[str] = set()
    united: list[tuple[EffectTag, str]] = []
    for tag, rule in (*first, *second):
        if tag in seen:
            continue
        seen.add(tag)
        united.append((tag, rule))
    return tuple(united)


def _spawn_supervisor_grants(
    parent: EffectivePolicy,
    template: EffectivePolicy,
) -> Mapping[str, Mapping[ActionKind, tuple[str, ...]]]:
    """Return the supervisor grants a capped child must match.

    Args:
        parent: Parent policy.
        template: Template policy.

    Returns:
        The parent's grants when the parent caps calls, otherwise the
        template's grants.
    """
    if parent.cap_to_supervisor:
        return parent.supervisor_grants
    return template.supervisor_grants


def _narrow_spawns(
    parent: tuple[SpawnGrant, ...],
    template: tuple[SpawnGrant, ...],
) -> tuple[SpawnGrant, ...]:
    """Drop template spawn grants the parent does not cover.

    Args:
        parent: Grants the parent holds.
        template: Grants the template holds.

    Returns:
        Template grants whose template glob sits inside a parent grant,
        with the smaller caps and the united narrowing.
    """
    kept: list[SpawnGrant] = []
    for grant in template:
        ceiling = _covering_grant(parent, grant.template)
        if ceiling is None:
            continue
        kept.append(_stricter_grant(grant, ceiling))
    return tuple(kept)


def _covering_grant(grants: tuple[SpawnGrant, ...], template: str) -> SpawnGrant | None:
    """Return the first parent grant that covers a template glob.

    Args:
        grants: Parent spawn grants.
        template: Template glob from the child grant.

    Returns:
        The covering grant, or `None` when the child could spawn something
        the parent cannot.
    """
    for grant in grants:
        if _pattern_within(template, grant.template):
            return grant
    return None


def _pattern_within(child: str, parent: str) -> bool:
    """Return whether every name matching `child` also matches `parent`.

    A literal child name is tested against the parent glob. A child glob is
    kept only when it equals the parent glob, or the parent glob is `*`.
    That refuses a child glob that might name something outside the parent.

    Args:
        child: Template glob on the nested grant.
        parent: Template glob on the parent grant.

    Returns:
        `True` when the child grant is inside the parent grant.
    """
    if parent == "*":
        return True
    if any(char in "*?[" for char in child):
        return child == parent
    if any(char in "*?[" for char in parent):
        return fnmatchcase(child, parent)
    return child == parent


def _stricter_grant(grant: SpawnGrant, ceiling: SpawnGrant) -> SpawnGrant:
    """Intersect one spawn grant with the parent grant that covers it.

    Args:
        grant: Template grant.
        ceiling: Parent grant that covers `grant.template`.

    Returns:
        A grant the child cannot use more widely than either source.
    """
    return grant.model_copy(
        update={
            "max_concurrent": _min_optional_int(grant.max_concurrent, ceiling.max_concurrent),
            "max_per_run": _min_optional_int(grant.max_per_run, ceiling.max_per_run),
            "models": _stricter_narrowing(grant.models, ceiling.models),
            "tools": _stricter_narrowing(grant.tools, ceiling.tools),
            "data": _stricter_narrowing(grant.data, ceiling.data),
            "agents": _stricter_narrowing(grant.agents, ceiling.agents),
        }
    )


def _stricter_narrowing(child: SpawnNarrowing, ceiling: SpawnNarrowing) -> SpawnNarrowing:
    """Intersect two narrowings.

    Args:
        child: Template narrowing.
        ceiling: Parent narrowing.

    Returns:
        The united denies and the allow lists that both sides accept.
        An empty intersection allows nothing of that kind.
    """
    return SpawnNarrowing(
        allow=_narrow_allow(child.allow, ceiling.allow),
        deny=tuple(dict.fromkeys((*child.deny, *ceiling.deny))),
    )


def _narrow_allow(child: tuple[str, ...], ceiling: tuple[str, ...]) -> tuple[str, ...]:
    """Intersect two allow lists.

    Args:
        child: Template allow globs. Empty adds no constraint.
        ceiling: Parent allow globs. Empty adds no constraint.

    Returns:
        The globs that remain. A single unmatchable glob when both lists
        were non-empty and nothing survived.
    """
    if not ceiling:
        return child
    if not child:
        return ceiling
    kept = [pattern for pattern in child if any(_pattern_within(pattern, cap) for cap in ceiling)]
    if kept:
        return tuple(kept)
    return (_NO_MATCH,)


def _attenuated_version(
    parent: EffectivePolicy,
    template: EffectivePolicy,
    grant: SpawnGrant,
) -> str:
    """Hash the inputs that define an attenuated policy.

    Args:
        parent: Parent policy.
        template: Template policy.
        grant: Spawn grant that authorized the child.

    Returns:
        `sha256:` plus 64 hex characters.
    """
    canonical = json.dumps(
        {
            "grant": grant.model_dump(mode="json"),
            "parent": parent.version,
            "template": template.version,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return f"sha256:{digest}"


__all__ = [
    "ApprovalPatternRule",
    "CircuitLimit",
    "EffectiveControls",
    "EffectivePolicy",
    "LimitValue",
    "OperatingWindow",
    "PatternRule",
    "QuotaLimit",
    "RequiredGuardrail",
    "attenuate",
    "build_effective_policy",
]
