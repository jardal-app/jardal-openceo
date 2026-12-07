"""Single resolver for the task routing field ``coding_tool``.

Tier S design v2 §3 (TASK-2026-00102, F0.1): ``TaskDocument.coding_tool`` is
the only routing field, written once at creation with a tier letter
(``tier_s``/``tier_a``/``tier_b``/``tier_c``) and read only through
:func:`resolve_coding_tool`, at the top level only.

Retired by TASK-2026-00138 (the migration ran dry with nothing left to
promote): the numeric tiers, the pre-v2 provider values and the
``params``/``project``/``tier`` fallback sources, together with the ingest
normalization and the one-shot migration. New code must never write them;
stale values resolve to ``None`` so the caller waits with
``routing_missing`` (or explicit dev takes the safe C default at
dispatch, TASK-2026-00204).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from state import CodingTool

#: Typed wait reason when no routing value resolves (design §3.2, §14.2).
#: The ticket is not dispatched; there is no fallback.
ROUTING_MISSING_REASON = "routing_missing"
TIER_INACTIVE_REASON = "tier_inactive"

#: Default Tier C executor chain (design v2 §3.1, §17.1): first available.
TIER_C_CHAIN: tuple[str, ...] = ("muse", "dsh", "claudep")


def dev_tier_holds(
    dev: Mapping[str, Any], inactive_accounts: str, paused_tiers: str,
) -> dict[str, str]:
    accounts = {entry.strip().lower() for entry in inactive_accounts.split(",")}
    paused = {entry.strip().lower() for entry in paused_tiers.split(",")}
    tiers = dev.get("tiers") or {}
    tier_s = dev.get("tier_s") or {}
    holds = {
        tier.value: "tier paused in configuration"
        for tier in CodingTool if tier.value in paused
    }

    def inactive(spec: Mapping[str, Any], account: str = "") -> bool:
        name = str(spec.get("account") or spec.get("label") or account).lower()
        return spec.get("active") is False or bool(name and name in accounts)

    roles = tier_s.get("roles") or {}
    required = {
        "planner": roles.get("planner"),
        "plan-reviewer": roles.get("plan_reviewer") or roles.get("plan-reviewer"),
        "builder": roles.get("builder"),
    }
    for role, spec in required.items():
        if not spec or inactive(spec):
            holds.setdefault("tier_s", f"required role {role} is missing or inactive")
    if inactive(tier_s):
        holds.setdefault("tier_s", "tier disabled in configuration")
    for tier, default_account in (("tier_a", "claudej"), ("tier_b", "codexf")):
        if inactive(tiers.get(tier) or {}, default_account):
            holds.setdefault(tier, "configured executor is inactive")
    tier_c = tiers.get("tier_c") or {}
    if inactive(tier_c) or not active_tier_c_chain(tier_c, accounts):
        holds.setdefault("tier_c", "no active executor in the configured chain")
    return holds


def active_tier_c_chain(
    tier: Mapping[str, Any], inactive_accounts: set[str],
) -> list[str]:
    links = tier.get("chain", TIER_C_CHAIN)
    return [
        link for link in links if link
        and (tier.get(link) or {}).get("active") is not False
        and str((tier.get(link) or {}).get("account") or link).lower()
        not in inactive_accounts
    ]


def tier_hold_reason(tool: CodingTool | None, holds: Mapping[str, str]) -> str | None:
    if tool is not None and tool.value in holds:
        return f"{TIER_INACTIVE_REASON}: {tool.value}: {holds[tool.value]}"
    return None


def _coerce_tier(value: Any) -> CodingTool | None:
    """Exact tier letter, or None."""
    if value is None:
        return None
    if isinstance(value, CodingTool):
        return value
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    try:
        return CodingTool(normalized)
    except ValueError:
        return None


@dataclass(frozen=True)
class RoutingDecision:
    """Result of :func:`resolve_coding_tool`.

    ``source`` is ``root`` (top-level field, the only source),
    ``explicit_default`` (built by the dev session for explicit dev
    without a tier, not the resolver) or ``none``.
    """

    tool: CodingTool | None
    source: str
    detail: str


def resolve_coding_tool(task: Mapping[str, Any] | None) -> RoutingDecision:
    """Resolve the execution tier for a task. The only routing reader.

    Reads the top-level ``coding_tool`` field only. Anything else —
    including unknown or retired values — resolves to ``None`` so the
    caller waits with ``routing_missing`` instead of dispatching.
    """
    task = task or {}
    raw_root = task.get("coding_tool")
    tool = _coerce_tier(raw_root)
    if tool is not None:
        return RoutingDecision(tool, "root", f"coding_tool={tool.value!r}")
    if raw_root is not None and str(raw_root).strip() != "":
        return RoutingDecision(None, "none", f"invalid coding_tool={raw_root!r}")
    return RoutingDecision(None, "none", "no routing value")


def resolved_tool_name(task: Mapping[str, Any] | None) -> str:
    """Tier value for slot/quota accounting."""
    decision = resolve_coding_tool(task)
    return decision.tool.value if decision.tool is not None else ""


def select_tier_c_link(
    availability: Mapping[str, bool],
    chain: Sequence[str] = TIER_C_CHAIN,
) -> str:
    """First available Tier C executor (design v2 §3.1).

    Pure: ``availability`` maps link name to probed availability and
    ``chain`` is the configured order. Falls back to the last link so the
    caller always has an executor; the links after the first are reactive
    (tried until they fail), so a conservative probe must not veto them.
    """
    ordered = [str(link) for link in chain if str(link)]
    if not ordered:
        raise ValueError("Tier C chain is empty")
    for link in ordered:
        if availability.get(link, False):
            return link
    return ordered[-1]
