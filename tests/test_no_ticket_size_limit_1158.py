"""No tier limits a ticket by its files or lines (TASK-2026-01158).

Fakes only: scripted executors, in-memory stores and synthetic git repos.
No network, no CLI, no LLM, no real Tier S cycles.
"""
from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from functools import wraps
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "openceo-core"))

from agents.dev.session import (
    DevExecutionOutput,
    DevSessionManager,
    _SimpleBranch,
)
from agents.dev.tier_s import cycle as cycle_mod
from agents.dev.tier_s.cycle import TierSCycle, _Ctx, _diff_sizes
from agents.dev.tier_s.plan import (
    is_test_path,
    parse_plan,
    validate_plan,
)
from agents.dev.tier_s.stores import (
    InMemoryLockStore,
    InMemoryRunStore,
    InMemoryTaskStore,
)
from objectives import engine as engine_mod
from objectives.agent_result import AgentResult
from orchestration.live import ExecResult
from settings import Settings
from state import CodingTool, TaskStatus

POLICY_DIR = Path(__file__).resolve().parents[1] / "openceo-core" / "objectives"


def run_async(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return run


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    (tmp_path / "tracked.txt").write_text("before\n")
    (tmp_path / ".gitignore").write_text(".openceo/\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def plan_md(lines: int | None) -> str:
    estimate = f"ESTIMATE: files=1 lines={lines}\n" if lines is not None else ""
    return ("TICKET: t\nOBJECTIVE: none\nGOAL: grow tracked.txt\n"
            "ACCEPTANCE:\n- tracked.txt grows\n"
            "FILES:\n- tracked.txt (modify) — the lines go here\n"
            "STEPS:\n1. Append the lines\n"
            f"{estimate}OUT_OF_SCOPE:\n- anything else\n")


def make_ctx(repo) -> _Ctx:
    ctx = _Ctx(
        ticket={"task_id": "t", "ref": "t", "title": "grow", "params": {}},
        repo=repo, ref="t", run_id="run",
        branch="tier-s/t-wip", base_branch="main",
        budgets={"gate_retries": 2},
        timeouts={"planner": 1, "build": 1}, waiting_cfg={},
        auto_merge=False, budget_exclude=[], gate_specs=[], roles={})
    ctx.base_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", ctx.branch)
    return ctx


class ScriptedExecutor:
    """Planner writes PLAN.md; builder writes code, tests and HANDOFF.md."""

    def __init__(self, plan_text: str, code_lines: int = 0,
                 test_lines: int = 0) -> None:
        self.plan_text = plan_text
        self.code_lines = code_lines
        self.test_lines = test_lines
        self.calls: list[str] = []

    async def run(self, role, prompt, workdir, timeout_s):
        del prompt, timeout_s
        self.calls.append(role)
        repo = Path(workdir)
        tier = repo / ".openceo"
        tier.mkdir(exist_ok=True)
        if role == "planner":
            (tier / "PLAN.md").write_text(self.plan_text)
            (tier / "status").write_text("PLAN_READY\n")
            return ExecResult(0, 1.0, signal="PLAN_READY")
        if role == "builder":
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "big.ts").write_text(
                "".join(f"export const v{i} = {i};\n"
                        for i in range(self.code_lines)))
            (repo / "apps" / "web" / "test").mkdir(parents=True,
                                                   exist_ok=True)
            (repo / "apps" / "web" / "test" / "big.test.tsx").write_text(
                "".join(f"it('t{i}', () => {{}});\n"
                        for i in range(self.test_lines)))
            (tier / "HANDOFF.md").write_text("HANDOFF t\nBehavior: grew\n")
            verdict = AgentResult(resultado="hecho", motivo="grew",
                                  entregables=["src/big.ts"],
                                  evidencia="lines written")
            return ExecResult(0, 1.0, output_tail=verdict.model_dump_json())
        raise AssertionError(f"unexpected role {role}")

    async def cleanup(self, role) -> None:
        return None


@pytest.fixture
def conversions(monkeypatch):
    seen: list[dict] = []

    async def fake_convert(env, ticket, cause, sizing_text=""):
        seen.append({"cause": cause, "sizing": sizing_text})
        return {"objective_id": "OBJ-TEST"}

    monkeypatch.setattr(cycle_mod.objectives_mod, "convert_ticket",
                        fake_convert)
    return seen


async def make_cycle(executor) -> TierSCycle:
    runs = InMemoryRunStore()
    await runs.create_run({"run_id": "run", "task_id": "t",
                           "status": "running"})
    return TierSCycle(runs, InMemoryLockStore(), InMemoryTaskStore(),
                      executor, objective_env=object())


@pytest.mark.parametrize("path, expected", [
    ("apps/web/test/login.test.tsx", True),
    ("apps/web/src/__tests__/guard.ts", True),
    ("src/auth/guard.spec.ts", True),
    ("pkg/server_test.go", True),
    ("tests/test_cycle.py", True),
    ("openceo-core/agents/test_helpers.py", True),
    ("conftest.py", True),
    ("apps/web/src/auth/login.ts", False),
    ("src/contest.py", False),
    ("src/testing.ts", False),
])
def test_size_metrics_leave_test_code_out(path, expected):
    assert is_test_path(path) is expected


def test_diff_sizes_skips_nested_js_tests(repo):
    (repo / "apps" / "web" / "test").mkdir(parents=True)
    (repo / "apps" / "web" / "test" / "a.test.tsx").write_text("x\n" * 900)
    (repo / "src").mkdir()
    (repo / "src" / "a.ts").write_text("y\n" * 10)
    base = git(repo, "rev-parse", "HEAD")
    assert _diff_sizes(repo, base, []) == (1, 10)


def test_plan_without_estimate_builds_with_a_warning(repo):
    validation = validate_plan(parse_plan(plan_md(None)), repo)
    assert validation.valid and validation.errors == ()
    assert any("ESTIMATE" in warning for warning in validation.warnings)


def test_plan_of_any_size_is_valid(repo):
    files = "".join(f"- src/part{i}.ts (create) — part {i}\n" for i in range(40))
    text = plan_md(9000).replace(
        "- tracked.txt (modify) — the lines go here\n", files)
    validation = validate_plan(parse_plan(text), repo)
    assert validation.valid and validation.errors == ()
    assert validation.files_counted == 40


@run_async
async def test_tier_s_plans_and_builds_a_large_ticket(repo, conversions):
    executor = ScriptedExecutor(plan_md(3000), code_lines=3000,
                                test_lines=900)
    cycle = await make_cycle(executor)
    ctx = make_ctx(repo)
    plan = await cycle._planning(ctx)
    assert plan is not None and plan.estimate_lines == 3000
    assert await cycle._build(ctx, plan) is True
    assert conversions == [] and ctx.parked_outcome is None
    assert ctx.metrics["lines_real"] == 3000
    assert len(git(repo, "show", f"{ctx.build_sha}:src/big.ts").splitlines()) == 3000


@run_async
async def test_simple_tier_closes_a_large_change(repo):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "work")
    (repo / "src").mkdir()
    for i in range(12):
        (repo / "src" / f"part{i}.py").write_text("VALUE = 1\n" * 250)
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "executor work")
    (repo / ".openceo").mkdir()
    (repo / ".openceo" / "HANDOFF.md").write_text(
        "# Handoff\nSHA:\nFiles changed:\nGates:\nDone.\n")
    manager = DevSessionManager(Settings(), MagicMock())
    manager._task_service = manager._rate_monitor = manager._repo = None
    output = await manager._finish_simple_tool(
        {"task_id": "big", "ref": "big", "title": "Large change",
         "coding_tool": "tier_c", "project": "proj",
         "params": {"tier_reason": "specified work",
                    "work_type": "implementation"}},
        {"project": {"repos": [{"branch_base": "main"}]},
         "dev": {"tier_s": {"budgets": {"gate_retries": 0}}}},
        CodingTool.TIER_C,
        DevExecutionOutput(status=TaskStatus.IN_PROGRESS),
        _SimpleBranch(repo=repo, branch="work", base="main",
                      base_sha=base, ref="big"))
    assert output.status == TaskStatus.COMPLETED, output.error
    merged = git(repo, "diff", "--name-only", base, "main").splitlines()
    assert len([name for name in merged if name.startswith("src/")]) == 12


@run_async
async def test_planners_are_never_told_a_size_limit(repo):
    cycle = await make_cycle(ScriptedExecutor(plan_md(1)))
    policy = (POLICY_DIR / "routing_policy.md").read_text(encoding="utf-8")
    texts = {
        "tier_s": cycle._planner_prompt(make_ctx(repo)),
        "objective": engine_mod._planner_prompt({"anchor": {}}, "", [], "", []),
        "policy": policy[policy.index("## 44."):],
        "dev": (POLICY_DIR / "routing_policy.d" / "dev.md").read_text(
            encoding="utf-8"),
    }
    cap = re.compile(
        r"(≤|<=|default|past|max(imum)?( of)?|up to)\s*\d+\s*(changed |non-test )?"
        r"(files|lines)", re.IGNORECASE)
    for name, text in texts.items():
        assert cap.search(text) is None, name
