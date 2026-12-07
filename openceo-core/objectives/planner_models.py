"""Single global Objective Planner contract (autonomy epic TASK-2026-00110).

The planner (Muse Code headless, one fresh run per cycle) returns
:class:`PlannerResult` JSON; Pydantic validates the shape and
:func:`validate_planner_result` applies the deterministic rules from
``openceo-core/objectives/routing_policy.md`` §17. Invalid output never
persists. The machine contract is JSON only: there is no YAML mirror.

Not to be confused with the Tier S ticket planner (Claude/Codex plan for
one ticket): this module decides *which tickets exist* for an objective.
It moves out of Tier S with the objective engine (TASK-2026-00117).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Awaitable, Callable, Collection, Literal, Mapping, Sequence

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

__all__ = [
    "DevTier",
    "InformationGap",
    "ObjectiveStatus",
    "Oracle",
    "OracleRef",
    "OracleType",
    "PlannedCost",
    "PlannedTicket",
    "PlannerResult",
    "ProposedTool",
    "find_local_cycles",
    "load_policy_text",
    "parse_planner_result",
    "validate_planner_result",
]

from enum import Enum


class ObjectiveStatus(str, Enum):
    ACTIVE = "active"
    COMPLETE_CANDIDATE = "complete_candidate"
    BLOCKED = "blocked"
    CAPABILITY_GAP = "capability_gap"


class DevTier(str, Enum):
    TIER_S = "tier_s"
    TIER_A = "tier_a"
    TIER_B = "tier_b"
    TIER_C = "tier_c"


class OracleType(str, Enum):
    PREEXISTING_TESTS = "preexisting_tests"
    CONTRACT_OR_SCHEMA = "contract_or_schema"
    BUG_REPRODUCTION = "bug_reproduction"
    SEPARATE_TICKET_TESTS = "separate_ticket_tests"
    PLANNER_EXECUTABLE_SPEC = "planner_executable_spec"
    BUILDER_TESTS = "builder_tests"


def _string_list_nonblank(value: list[str]) -> list[str]:
    for item in value:
        if not str(item).strip():
            raise ValueError("must not contain blank items")
    return value


#: ``roadmap_remaining`` is the planner's outlook (policy §12): one short note
#: per foreseen step. The whole list is pasted into every later planning prompt
#: and into the Objective capsule, so its size is bounded (TASK-2026-00183).
#: The prompt and the policy quote these numbers; a test keeps them aligned.
ROADMAP_MAX_LINES = 10
ROADMAP_MAX_CHARS = 300


def _roadmap_within_bounds(value: list[str]) -> list[str]:
    if len(value) > ROADMAP_MAX_LINES:
        raise ValueError(
            f"roadmap_remaining carries at most {ROADMAP_MAX_LINES} lines, "
            f"got {len(value)}: keep the next steps that matter, one line each")
    for index, item in enumerate(value, start=1):
        size = len(str(item).strip())
        if size > ROADMAP_MAX_CHARS:
            raise ValueError(
                f"roadmap_remaining line {index} has {size} characters "
                f"(max {ROADMAP_MAX_CHARS}): one short line per step, naming "
                "what it depends on")
    return value


class InformationGap(BaseModel):
    gap: str = Field(min_length=1)
    materiality: Literal["low", "medium", "high", "critical"]
    resolution: str = Field(min_length=1)

    @field_validator("gap", "resolution")
    @classmethod
    def _fields_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class OracleRef(BaseModel):
    """Semantic reference emitted by the planner.

    Before execution, the orchestrator resolves file/artifact references to
    their canonical IDs/paths and freezes hashes for qualifying oracle
    inputs (any simple tier, policy §24).
    """

    ref: str = Field(min_length=1)
    description: str | None = None

    @field_validator("ref")
    @classmethod
    def _ref_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class Oracle(BaseModel):
    type: OracleType
    refs: list[OracleRef] = Field(min_length=1)


#: A planner cycle proposes at most two missing boundary tools (policy
#: §16): each one opens an owner question, and the Owner approves them
#: one by one.
PROPOSED_TOOLS_MAX = 2


class ProposedTool(BaseModel):
    """A missing boundary tool the planner proposes (TASK-2026-00206).

    The Owner approves through the single human channel; approval
    creates the dev ticket that builds the tool. The planner proposes
    only for a genuine boundary (a secret, a lock, or a business-record
    write the agent cannot do itself) — never for technical failures.
    """

    name: str = Field(min_length=1, max_length=120)
    need: str = Field(min_length=1, max_length=1000)
    spec: str = Field(default="", max_length=2000)
    origin_task_id: str | None = None

    @field_validator("name", "need")
    @classmethod
    def _fields_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("origin_task_id")
    @classmethod
    def _optional_fields_nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value


class PlannedCost(BaseModel):
    """New spend the work declares, in the mandate currency.

    ``amount`` is a decimal string or int; None means unknown, which
    escalates to the Owner and is never treated as zero. Float and bool
    are rejected: money is never binary (TASK-2026-00207).
    """

    label: str = Field(min_length=1)
    amount: str | int | None = None

    @field_validator("label")
    @classmethod
    def _label_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("amount", mode="before")
    @classmethod
    def _amount_is_money(cls, value: Any) -> str | int | None:
        if value is None:
            return None
        if isinstance(value, bool) or isinstance(value, float):
            raise ValueError("amount must be a decimal string or int, "
                             f"got {type(value).__name__}")
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, AttributeError) as exc:
            raise ValueError(
                f"amount is not a number: {value!r}") from exc
        if number < 0:
            raise ValueError("amount must not be negative")
        return value


class ResearchDecision(BaseModel):
    needed: bool
    reason: str = Field(min_length=1)
    brief_ids: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("reason")
    @classmethod
    def _reason_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("research reason must not be blank")
        return value

    @field_validator("brief_ids")
    @classmethod
    def _briefs_nonblank(cls, value: list[str]) -> list[str]:
        return _string_list_nonblank(value)


class DeepCriteria(BaseModel):
    coverage_gap: str = Field(min_length=1, pattern=r"\S")
    independent_verification: str = Field(min_length=1, pattern=r"\S")
    decision_stakes: str = Field(min_length=1, pattern=r"\S")
    paid_budget_usd: Decimal = Field(gt=0, allow_inf_nan=False)

    @field_validator("paid_budget_usd", mode="before")
    @classmethod
    def _budget_is_decimal(cls, value: Any) -> Any:
        if isinstance(value, (bool, float)):
            raise ValueError("paid budget must be decimal money, never float/bool")
        return value


class PlannedTicket(BaseModel):
    local_ref: str = Field(min_length=1)
    title: str = Field(min_length=1)
    target_agent: str = Field(min_length=1)
    work_type: str = Field(min_length=1)

    goal: str = Field(min_length=1)
    why_now: str = Field(min_length=1)

    inputs: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)

    acceptance_criteria: list[str] = Field(min_length=1)
    expected_artifacts: list[str] = Field(min_length=1)
    blocked_by: list[str] = Field(default_factory=list)

    coding_tool: DevTier | None = None
    tier_reason: str | None = None
    oracle: Oracle | None = None
    research: ResearchDecision | None = None
    research_mode: Literal["quick", "deep"] = "quick"
    deep_criteria: DeepCriteria | None = None

    # Per-ticket review switch (00249): on/off, omit = on. The planner
    # also decides off for A/B/C work a review round cannot pay for
    # (TASK-2026-00492); every off carries review_reason.
    review: Literal["on", "off"] | None = None
    review_reason: str | None = None

    # Verification/decisión tickets whose legitimate success is zero
    # changes (TASK-2026-00566): the planner sets it when an empty diff
    # with hecho+evidencia is a valid close. The engines propagate it
    # to params and accept 0 files only with the flag; without it the
    # no-changes guard stays intact.
    allow_empty_diff: bool = False

    # Suggested skill for any agent (TASK-2026-00198): a hint, the agent
    # decides. Checked against the real role skills by TASK-2026-00203.
    skill: str | None = None

    # New spend this ticket declares, in the mandate currency
    # (TASK-2026-00207). The engine checks it against the mandate
    # before persisting or launching anything.
    costs: list[PlannedCost] = Field(default_factory=list)

    # Required only when coding_tool == tier_s.
    why_consensus_is_needed: str | None = None
    why_single_session_is_insufficient: str | None = None

    # Required when coding_tool is tier_a or tier_b (policy §§21/26):
    # what breaks if the default tier executes this ticket. Accepted
    # (not required) for tier_s, whose pair already answers it (§20);
    # rejected for tier_c (the default needs no such statement, so one
    # means the planner meant A/B) and for non-dev.
    why_not_c: str | None = None

    # Tier S v2 §8.4 carry-over (not in the §B schema): pre-existing inbox
    # findings this ticket claims. The orchestrator marks them assigned.
    includes_findings: list[str] = Field(default_factory=list)

    # Adoption (TASK-2026-00174): complete the contract of an existing
    # tierless linked child instead of creating a ticket. The entry
    # carries the full contract (tier when dev, acceptance, artefacts);
    # title/goal/why_now ride along unused and blocked_by/includes are
    # rejected (completions drain backlog, they take no deps and claim
    # no findings).
    completes_task_id: str | None = None

    @field_validator("local_ref", "title", "target_agent", "work_type",
                     "goal", "why_now")
    @classmethod
    def _fields_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("tier_reason", "why_consensus_is_needed",
                     "why_single_session_is_insufficient", "why_not_c",
                     "completes_task_id", "skill", "review", "review_reason")
    @classmethod
    def _optional_fields_nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("inputs", "constraints", "out_of_scope",
                     "acceptance_criteria", "expected_artifacts",
                     "blocked_by", "includes_findings")
    @classmethod
    def _lists_nonblank(cls, value: list[str]) -> list[str]:
        return _string_list_nonblank(value)

    @model_validator(mode="after")
    def validate_routing_contract(self) -> "PlannedTicket":
        is_dev = self.target_agent == "dev"
        if self.target_agent != "research" and (
                self.research_mode != "quick" or self.deep_criteria):
            raise ValueError("research mode/criteria belong to research tickets")
        if self.research_mode == "deep" and self.deep_criteria is None:
            raise ValueError("deep requires all four named §47 criteria")
        if self.deep_criteria is not None and self.research_mode != "deep":
            raise ValueError("deep criteria require mode deep")
        if self.research is not None:
            if not is_dev:
                raise ValueError("research decision belongs to downstream DEV")
            if self.research.needed and not self.research.brief_ids:
                raise ValueError("§9: emit research first; put DEV in roadmap_remaining")
            if not self.research.needed and self.research.brief_ids:
                raise ValueError("unneeded research carries no briefs")

        if not is_dev:
            if self.coding_tool is not None:
                raise ValueError(
                    "coding_tool is only valid when target_agent == 'dev'")
            if self.oracle is not None:
                raise ValueError(
                    "oracle is only valid for DEV tickets")
            if self.tier_reason is not None:
                raise ValueError("tier_reason is only valid for DEV tickets")
            if self.why_consensus_is_needed is not None:
                raise ValueError(
                    "Tier-S justification is only valid for DEV tickets")
            if self.why_single_session_is_insufficient is not None:
                raise ValueError(
                    "Tier-S justification is only valid for DEV tickets")
            if self.why_not_c is not None:
                raise ValueError("why_not_c is only valid for DEV tickets")
            if self.review is not None:
                raise ValueError("review is only valid for DEV tickets")
            if self.review_reason is not None:
                raise ValueError(
                    "review_reason is only valid for DEV tickets")
            if self.allow_empty_diff:
                raise ValueError(
                    "allow_empty_diff is only valid for DEV tickets")
            return self

        if self.coding_tool is None:
            raise ValueError("DEV tickets require coding_tool")
        if not self.tier_reason:
            raise ValueError("DEV tickets require tier_reason")

        if self.coding_tool == DevTier.TIER_S:
            if not self.why_consensus_is_needed:
                raise ValueError("Tier S requires why_consensus_is_needed")
            if not self.why_single_session_is_insufficient:
                raise ValueError(
                    "Tier S requires why_single_session_is_insufficient")
            if self.review == "off":
                raise ValueError(
                    "tier_s always reviews and rejects review=off: drop "
                    "the override or keep the A/B/C tier for the fast path")

        if self.coding_tool in (DevTier.TIER_A, DevTier.TIER_B):
            if not self.why_not_c:
                raise ValueError(
                    f"{self.coding_tool.value} requires why_not_c: name "
                    "what breaks if the default tier executes it")

        # Tier C is the default (policy §25): no oracle and no
        # justification required. A declared oracle of any type is
        # evidence; only qualifying types freeze (§24), which the
        # orchestrator enforces, not this schema. A why_not_c on a C
        # ticket contradicts itself: the planner meant tier_a/tier_b.
        if self.coding_tool == DevTier.TIER_C and self.why_not_c:
            raise ValueError(
                "tier_c is the default and carries no why_not_c: choose "
                "tier_a/tier_b for it or drop the statement")

        if self.review == "off" and not self.review_reason:
            raise ValueError(
                "review=off requires review_reason: why this ticket needs "
                "no review round, or the user's explicit instruction")

        if self.allow_empty_diff:
            if self.oracle is not None:
                raise ValueError(
                    "allow_empty_diff rejects oracle: an oracle judges a "
                    "candidate implementation, and zero changes leave "
                    "nothing to judge")
            if self.includes_findings:
                raise ValueError(
                    "allow_empty_diff claims no findings: a claimed "
                    "finding needs its fix in the diff")

        return self


class PlaybookUpdateProposal(BaseModel):
    """A planner-proposed change to an approved playbook (TASK-2026-00217).

    The Owner approves through the single human channel; approval
    versions the playbook in git.
    """

    playbook: str = Field(min_length=1, max_length=64)
    change: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("playbook", "change", "reason")
    @classmethod
    def _fields_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()


class PlannerResult(BaseModel):
    objective_status: ObjectiveStatus
    state_summary: str = Field(min_length=1)

    information_gaps: list[InformationGap] = Field(default_factory=list)
    tickets: list[PlannedTicket] = Field(default_factory=list, max_length=3)
    roadmap_remaining: list[str] = Field(default_factory=list)
    proposed_tools: list[ProposedTool] = Field(
        default_factory=list, max_length=PROPOSED_TOOLS_MAX
    )

    # Objective-level spend this plan declares, in the mandate currency
    # (TASK-2026-00207): shared costs no single ticket owns.
    costs: list[PlannedCost] = Field(default_factory=list)

    # Approved playbook this plan follows, with explained deviations
    # (TASK-2026-00217): validated against the approved names.
    playbook: str | None = None
    playbook_deviations: list[str] = Field(default_factory=list)
    proposed_playbook_update: PlaybookUpdateProposal | None = None

    @field_validator("state_summary")
    @classmethod
    def _summary_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("roadmap_remaining")
    @classmethod
    def _roadmap_bounded(cls, value: list[str]) -> list[str]:
        return _roadmap_within_bounds(_string_list_nonblank(value))

    @field_validator("playbook")
    @classmethod
    def _playbook_nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value.strip() if value is not None else None

    @field_validator("playbook_deviations")
    @classmethod
    def _deviations_nonblank(cls, value: list[str]) -> list[str]:
        return _string_list_nonblank(value)

    @model_validator(mode="after")
    def validate_objective_state(self) -> "PlannerResult":
        if self.objective_status == ObjectiveStatus.COMPLETE_CANDIDATE \
                and self.tickets:
            raise ValueError("complete_candidate must not create child tickets")

        if self.objective_status in {
            ObjectiveStatus.BLOCKED,
            ObjectiveStatus.CAPABILITY_GAP,
        } and self.tickets:
            raise ValueError(
                f"{self.objective_status.value} should not create executable "
                "child tickets")

        refs = [ticket.local_ref for ticket in self.tickets]
        if len(refs) != len(set(refs)):
            raise ValueError("ticket local_ref values must be unique")

        return self


def parse_planner_result(text: str) -> PlannerResult:
    """Parse planner JSON output. Raises ValueError when malformed."""
    try:
        data = json.loads(text or "")
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"invalid PLANNER_RESULT.json: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("PLANNER_RESULT.json must be a JSON object")
    try:
        return PlannerResult.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: "
            f"{error['msg']}" for error in exc.errors()[:8])
        raise ValueError(f"invalid PlannerResult: {details}") from exc


def find_local_cycles(tickets: Sequence[PlannedTicket]) -> list[str]:
    """Dependency cycles over this result's local_refs (pure)."""
    keys = {ticket.local_ref for ticket in tickets}
    edges = {ticket.local_ref:
             [dep for dep in ticket.blocked_by if dep in keys]
             for ticket in tickets}
    errors: list[str] = []
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(node: str, stack: list[str]) -> None:
        if node in done:
            return
        if node in visiting:
            errors.append(f"blocked_by cycle: {' -> '.join([*stack, node])}")
            return
        visiting.add(node)
        for dep in edges.get(node, []):
            visit(dep, [*stack, node])
        visiting.discard(node)
        done.add(node)

    for key in edges:
        visit(key, [])
    return errors


def _effective_horizon(horizon: Any) -> tuple[int, int] | None:
    """Coerce a [min, max] horizon; None when malformed."""
    if horizon is None:
        return (1, 3)
    try:
        low, high = int(horizon[0]), int(horizon[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if low < 0 or high < low:
        return None
    return (low, high)


async def _validate_completion(
    errors: list[str],
    where: str,
    ticket: "PlannedTicket",
    task_exists: Callable[[str], Awaitable[bool]],
) -> None:
    """Deterministic rules for a contract completion (TASK-2026-00174).

    Completions reference instead of creating: no duplicate-title or
    same-tier-retry checks (those govern new work) and no deps or
    claimed findings. Tier presence for dev rides on the Pydantic
    routing contract; existence is checked here; tierless/linked/open
    suitability is enforced at apply time (it can change between
    prompt and patch, so it skips instead of failing the plan).
    """
    if ticket.blocked_by:
        errors.append(f"{where}: completions take no blocked_by")
    if ticket.includes_findings:
        errors.append(f"{where}: completions claim no findings")
    try:
        exists = await task_exists(str(ticket.completes_task_id or ""))
    except Exception:  # noqa: BLE001
        exists = False
    if not exists:
        errors.append(f"{where}: completes unknown "
                      f"{str(ticket.completes_task_id or '')!r}")


def eligible_dev_tiers(config: Mapping[str, Any]) -> tuple[str, ...] | None:
    if config.get("active_tiers_only") is not True:
        return None
    holds = config.get("tier_holds") or {}
    return tuple(tier.value for tier in DevTier if tier.value not in holds) or None


def dev_tier_prompt(config: Mapping[str, Any]) -> str:
    holds = config.get("tier_holds") or {}
    inactive = ", ".join(f"{tier} ({reason})" for tier, reason in holds.items())
    eligible = eligible_dev_tiers(config)
    if eligible is not None:
        rule = (
            f"Flexible routing. Select DEV coding_tool only from: {', '.join(eligible)}. "
            "Apply the normal technical preferences within this list. If the "
            "preferred tier is inactive, use the best eligible tier even for "
            "money, security or maximum-assurance work. Keep all acceptance "
            "and risk controls and explain the fallback in tier_reason. "
            "If C is inactive, why_not_c may cite that."
        )
    else:
        rule = (
            "Use the technical tier required by the work. An inactive tier can "
            "still be assigned and the ticket waits for its reactivation."
        )
    return (
        f"DEV TIER AVAILABILITY (applies only to target_agent == dev)\n"
        f"Administratively inactive: {inactive or 'none'}. {rule}\n"
        "Quota windows, cooldowns and occupied slots are temporary admission "
        "waits. They do not change tier eligibility. Humans and other agents "
        "never receive a DEV tier."
    )


async def validate_planner_result(
    result: PlannerResult,
    *,
    agents: Mapping[str, Any],
    open_titles: Collection[str],
    task_exists: Callable[[str], Awaitable[bool]],
    material_failures: Sequence[Any] | None = None,
    horizon: Any = None,
    skills: Mapping[str, Collection[str]] | None = None,
    playbooks: Collection[str] | None = None,
    unreleasable: Mapping[str, str] | None = None,
    research_briefs: Collection[str] = (),
    pending_research: Collection[str] = (),
    eligible_dev_tiers: Collection[str] | None = None,
) -> list[str]:
    """Deterministic validation (routing policy §17). Returns errors.

    ``agents`` is the authoritative registry (name → {enabled, reason?});
    ``open_titles`` holds open-sibling titles; ``task_exists`` resolves
    non-local ``blocked_by`` targets; ``material_failures`` lists
    ``{title, tier}`` pairs recorded by earlier material failures (fed by
    TASK-2026-00116) for the same-tier-retry rule; ``horizon`` is the
    configured [min, max] ticket horizon (default [1, 3]); ``skills``
    maps each agent to its suggestable skill names (TASK-2026-00203):
    a suggested skill must name one of its target's (active or draft).
    Agents missing from the map, or no map at all, skip the skill check.
    ``unreleasable`` maps existing tickets a new ticket must not wait on
    to the reason (failed, converted, cancelled or doomed;
    TASK-2026-00580).
    """
    errors: list[str] = []
    bounds = _effective_horizon(horizon)
    if bounds is None:
        return ["planner horizon is misconfigured "
                "(global objective_planner.ticket_horizon)"]
    low, high = bounds
    seen_tools: set[str] = set()
    for proposal in result.proposed_tools:
        lowered = proposal.name.strip().lower()
        if lowered in seen_tools:
            errors.append(
                f"proposed_tools names must be unique, got "
                f"{proposal.name!r} twice (policy §17)")
        seen_tools.add(lowered)
    if playbooks is not None:
        approved = set(playbooks)
        if result.playbook and result.playbook not in approved:
            errors.append(
                f"playbook {result.playbook!r} is not an approved "
                "playbook (policy §17)")
        update = result.proposed_playbook_update
        if update is not None and update.playbook not in approved:
            errors.append(
                f"proposed_playbook_update names {update.playbook!r}, "
                "which is not an approved playbook (policy §17)")
    if result.objective_status != ObjectiveStatus.ACTIVE:
        return errors  # Pydantic already enforced no tickets.
    creations = [ticket for ticket in result.tickets
                 if not ticket.completes_task_id]
    completions = [ticket for ticket in result.tickets
                   if ticket.completes_task_id]
    if len(creations) + len(completions) < low:
        errors.append(f"active status requires at least {low} ticket(s) "
                      "(policy §37: only blocked/capability_gap/"
                      "complete_candidate carry no tickets)")
    if len(creations) > high:
        errors.append(f"planning horizon is {low}-{high} tickets, got "
                      f"{len(creations)} new")
    if len(completions) > high:
        errors.append(f"planning horizon admits at most {high} contract "
                      f"completions, got {len(completions)}")
    refs = {ticket.local_ref for ticket in result.tickets}
    completion_tasks = {ticket.local_ref: str(ticket.completes_task_id or "")
                        for ticket in result.tickets
                        if ticket.completes_task_id}
    normalized_open = {str(title).strip().lower() for title in open_titles}
    seen_titles = set(normalized_open)
    failed = set()
    for entry in (material_failures or []):
        if not isinstance(entry, Mapping):
            continue
        failed.add((str(entry.get("title") or "").strip().lower(),
                    str(entry.get("tier") or "")))
    for ticket in result.tickets:
        where = f"ticket {ticket.local_ref!r}"
        if (eligible_dev_tiers is not None and ticket.coding_tool
                and ticket.coding_tool.value not in eligible_dev_tiers):
            errors.append(
                f"{where}: {ticket.coding_tool.value} is administratively inactive. "
                f"Choose from {', '.join(sorted(eligible_dev_tiers))} "
                "and justify the selected tier.")
        if ticket.research is not None:
            for brief in ticket.research.brief_ids:
                if brief not in research_briefs:
                    errors.append(f"{where}: research brief {brief!r} is not a "
                                  "private brief from completed research in this objective")
        if ticket.coding_tool == DevTier.TIER_S:
            research_refs = {*pending_research, *(item.local_ref for item in
                             result.tickets if item.target_agent == "research")}
            dependencies = set(ticket.blocked_by)
            for _ in result.tickets:
                dependencies.update(dep for item in result.tickets
                                    if item.local_ref in dependencies for dep in item.blocked_by)
            if research_refs.intersection(dependencies):
                errors.append(f"{where}: §9 research first, then replan; "
                              "do not pre-create downstream Tier S")
        spec = agents.get(ticket.target_agent)
        if not isinstance(spec, Mapping):
            errors.append(f"{where}: unknown target_agent "
                          f"{ticket.target_agent!r}")
        elif not spec.get("enabled", False):
            reason = str(spec.get("reason") or "agent disabled").strip()
            errors.append(f"{where}: target_agent "
                          f"{ticket.target_agent!r} is disabled ({reason})")
        if ticket.skill and skills is not None \
                and ticket.target_agent in skills:
            known = set(skills[ticket.target_agent] or [])
            if ticket.skill not in known:
                errors.append(
                    f"{where}: skill {ticket.skill!r} is not a skill of "
                    f"agent {ticket.target_agent!r} (active or draft)")
        if ticket.completes_task_id:
            await _validate_completion(
                errors, where, ticket, task_exists)
            continue
        for dep in ticket.blocked_by:
            if dep in completion_tasks:
                errors.append(
                    f"{where}: blocked_by names completion {dep!r}; "
                    f"depend on {completion_tasks[dep]!r} instead")
                continue
            if dep in refs:
                continue
            why = (unreleasable or {}).get(str(dep))
            if why:
                errors.append(
                    f"{where}: blocked_by {dep!r} is {why}; depend on the "
                    "ticket that carries that work, or drop the dependency")
                continue
            try:
                exists = await task_exists(str(dep))
            except Exception:  # noqa: BLE001
                exists = False
            if not exists:
                errors.append(f"{where}: blocked_by unknown {dep!r}")
        normalized_title = ticket.title.strip().lower()
        if normalized_title in seen_titles:
            errors.append(f"{where}: duplicates an open ticket")
        seen_titles.add(normalized_title)
        tier = ticket.coding_tool.value if ticket.coding_tool else ""
        if (normalized_title, tier) in failed:
            errors.append(
                f"{where}: same-tier retry after a material failure "
                f"({tier}); split the ticket or change its contract/"
                "oracle/scope first")
    errors.extend(find_local_cycles(result.tickets))
    return errors


#: The planner prompt carries at most this many characters of the policy
#: (:func:`policy_prompt_text`); anything longer is cut off, tail first, and
#: the tail is where the compact runtime kernel (§42) lives.
POLICY_PROMPT_MAX_CHARS = 60000


def policy_file(policy_path: str | Path | None = None) -> Path:
    """Where the planner reads its policy: ``policy_path`` or the shipped file.

    The policy is part of the planner's prompt, so by default it ships next to
    this module (TASK-2026-00181) and travels with the code in any deployment
    (host, Docker image) instead of living under docs/.
    """
    if policy_path is None:
        return Path(__file__).resolve().with_name("routing_policy.md")
    return Path(policy_path)


def load_policy_core(policy_path: str | Path | None = None) -> str:
    """Read the core policy file only ("" when unreadable)."""
    try:
        text = policy_file(policy_path).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text if text.strip() else ""


def policy_detail_files(
        policy_path: str | Path | None = None) -> list[tuple[str, Path]]:
    """Per-agent detail files next to the core policy, sorted by agent.

    For a ``<stem>.md`` core the details live in ``<stem>.d/*.md``
    (shipped: ``routing_policy.d/dev.md`` and
    ``routing_policy.d/research.md`` next to ``routing_policy.md``);
    the agent name is the file stem. A core without a ``.d`` dir
    simply has no details.
    """
    core = policy_file(policy_path)
    folder = core.parent / (core.stem + ".d")
    try:
        names = sorted(path.name for path in folder.iterdir()
                       if path.suffix == ".md")
    except OSError:
        return []
    return [(Path(name).stem, folder / name) for name in names]


def _read_detail(name: str, path: Path) -> str | None:
    """One detail text, None when it is missing, unreadable or empty."""
    del name
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return text if text.strip() else None


def load_policy_details(
        policy_path: str | Path | None = None) -> list[tuple[str, str]] | None:
    """Per-agent detail texts in filename order; None when one is broken.

    None fails closed upstream: :func:`load_policy_text` returns "" and
    the cycle refuses to plan blind, exactly like a missing core.
    """
    found = []
    for name, path in policy_detail_files(policy_path):
        text = _read_detail(name, path)
        if text is None:
            return None
        found.append((name, text))
    return found


def compose_policy(core: str, details: list[str]) -> str:
    """Full normative text: parts joined by exactly one blank line."""
    parts = [core.rstrip("\n")] + [item.rstrip("\n") for item in details]
    return "\n\n".join(parts) + "\n"


def load_policy_text(policy_path: str | Path | None = None) -> str:
    """Read the full normative policy: core plus every per-agent detail.

    "" when the core or any detail is missing, unreadable or empty.
    """
    core = load_policy_core(policy_path)
    details = load_policy_details(policy_path)
    if not core or details is None:
        return ""
    return compose_policy(core, [text for _, text in details])


def policy_detail_index(
        staged: Sequence[tuple[str, str | Path]]) -> str:
    """Prompt block naming the staged per-agent detail files ("" when none).

    Each entry pairs an agent with the absolute path the planner run
    can read: the engine stages the exact hashed texts under the
    objective scratch.
    """
    files = [(str(name), str(path)) for name, path in staged]
    if not files:
        return ""
    lines = ["AGENT POLICY DETAIL (read the agent's file before assigning "
             "it work; for target_agent == dev, reading it is MANDATORY "
             "to choose the tier):"]
    lines.extend(f"- {name}: {path}" for name, path in files)
    return "\n".join(lines)


def policy_prompt_text(policy_text: str) -> str:
    """Exactly the policy text the planner prompt carries (one definition)."""
    return (policy_text or "").strip()[:POLICY_PROMPT_MAX_CHARS]


def policy_fingerprint(policy_text: str) -> str:
    """Short SHA-256 (12 hex) of a policy text ("" when empty).

    Each planning run stores it (``planning_runs[].policy_sha``) over the
    composed policy (core plus every per-agent detail), so a decision can
    be traced to the policy version it saw: the core pasted in the prompt
    plus the detail files staged for on-demand reading. The hash covers
    the whole text, never the prompt cut (TASK-2026-00201 review): a
    grown detail set must not hide changes past the prompt budget.
    Plain hashing: no model call, and it never enters the prompt.
    """
    text = (policy_text or "").strip()
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class PolicyStatus:
    """Health of the planner policy files (:func:`check_policy`)."""

    ok: bool
    path: str
    chars: int
    sha: str
    problem: str = ""
    files: tuple[str, ...] = ()


def check_policy(policy_path: str | Path | None = None) -> PolicyStatus:
    """Is the policy readable and does its core fit the prompt untruncated?

    Covers the core file plus every per-agent detail: a broken detail
    fails the check like a broken core. ``chars`` counts the core (the
    always-pasted part); ``sha`` fingerprints the composed whole
    (over the budget, the full core alone); ``files`` lists every
    covered file, core first.
    """
    path = policy_file(policy_path)
    core = load_policy_core(policy_path)
    if not core:
        return PolicyStatus(
            False, str(path), 0, "",
            "the file is missing, unreadable or empty")
    chars = len(core.strip())
    if chars > POLICY_PROMPT_MAX_CHARS:
        return PolicyStatus(
            False, str(path), chars, policy_fingerprint(core),
            f"{chars} characters exceed the prompt budget of "
            f"{POLICY_PROMPT_MAX_CHARS}: the tail (the compact runtime "
            "kernel) would be cut off")
    files = [str(path)]
    texts = []
    for name, detail_path in policy_detail_files(policy_path):
        text = _read_detail(name, detail_path)
        if text is None:
            return PolicyStatus(
                False, str(path), chars, "",
                f"detail {name} ({detail_path}) is missing, unreadable "
                "or empty")
        files.append(str(detail_path))
        texts.append(text)
    return PolicyStatus(
        True, str(path), chars,
        policy_fingerprint(compose_policy(core, texts)), "",
        tuple(files))


def log_policy_status(
    policy_path: str | Path | None, log: Any,
) -> PolicyStatus:
    """Boot-time report of :func:`check_policy` on ``log`` (a logger).

    INFO with the fingerprint when healthy, ERROR saying what will happen
    otherwise. It never raises and never blocks startup: the planner keeps
    failing closed per cycle (``plan_objective``), this only says so early.
    """
    status = check_policy(policy_path)
    if status.ok:
        log.info("Planner routing policy: %s (%d chars, sha %s)",
                 status.path, status.chars, status.sha)
    elif status.chars > POLICY_PROMPT_MAX_CHARS:
        log.error(
            "Planner routing policy PROBLEM at %s: %s. The planner would "
            "run with the core truncated to the prompt budget (sha %s).",
            status.path, status.problem, status.sha)
    else:
        log.error(
            "Planner routing policy PROBLEM at %s: %s. Objective planning "
            "parks with 'config' (refusing to plan blind) until it is fixed.",
            status.path, status.problem)
    return status
