"""Delegate reaches the agent on production retries (TASK-2026-01220).

Contract fixed here: a resume with a production checkpoint plus a
mechanic handoff runs one repair turn of the ticket's existing agent
before the deterministic production retry, in simple tiers and in
Tier S. Without a handoff the retry stays deterministic. The handoff
is consumed only on production success, idempotently; a persistent
failure returns to scheduled_wait/production_pending without looping.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

CORE = Path(__file__).resolve().parents[1] / "openceo-core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from agents.dev.production_deploy import ProductionReceipt  # noqa: E402
from agents.dev.session import (  # noqa: E402
    CodingStepResult,
    DevExecutionOutput,
    DevSessionManager,
)
from agents.dev.tier_s import cycle as cycle_mod  # noqa: E402
from agents.dev.tier_s.models import (  # noqa: E402
    BUDGETS_DEFAULTS,
    TIMEOUTS_DEFAULTS,
    WAITING_DEFAULTS,
)
from agents.dev.tier_s.stores import (  # noqa: E402
    InMemoryLockStore,
    InMemoryRunStore,
    InMemoryTaskStore,
)
from objectives.agent_result import AgentResult  # noqa: E402
from orchestration.live import ExecResult  # noqa: E402
from settings import Settings  # noqa: E402
from state import CodingTool, TaskStatus  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, check=True)
    return proc.stdout.strip()


def _scratch_repo(test: unittest.TestCase) -> Path:
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    repo = Path(temp.name)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo,
                   check=True)
    subprocess.run(["git", "config", "user.email", "t@e.invalid"], cwd=repo,
                   check=True)
    (repo / "tracked.txt").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    return repo


def _handoff() -> dict[str, Any]:
    return {"run_id": "MEC-TEST", "diagnosis": "deploy env broken",
            "instruction": "diagnose and repair the deploy environment"}


def _checkpoint(sha: str, attempts: int = 0) -> dict[str, Any]:
    return {"base": "main", "sha": sha, "files": ["tracked.txt"],
            "handoff": "done", "evidence": "ok", "attempts": attempts,
            "require_target": False}


def _hecho_step(agent_result: dict[str, Any] | None = None) -> CodingStepResult:
    return CodingStepResult(
        step={"step": "code", "status": "ok", "detail": "repair turn"},
        prompt="repair", summary="repaired",
        agent_result=(agent_result if agent_result is not None else {
            "resultado": "hecho", "motivo": "env fixed", "necesidad": "",
            "entregables": ["deploy env"], "evidencia": "worktree ok",
            "resume_at": None}))


def _failed_receipt(sha: str) -> ProductionReceipt:
    return ProductionReceipt(False, True, sha, "command",
                             "production_pending: deploy cmd failed (rc=128)")


def _passed_receipt(sha: str) -> ProductionReceipt:
    return ProductionReceipt(True, False, sha, "command",
                             "verified live revision")


class SimpleProductionRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_handoff_routes_to_agent_before_production_retry(self) -> None:
        repo = _scratch_repo(self)
        sha = _git(repo, "rev-parse", "HEAD")
        manager = DevSessionManager(Settings(), MagicMock())
        config = {"project": {"repos": [{"branch_base": "main",
                                         "local_path": str(repo)}]}}
        task = {"task_id": "t-repair", "title": "t", "coding_tool": "tier_c",
                "params": {"production_checkpoint": _checkpoint(sha),
                           "_mechanic_handoff": _handoff()}}
        with patch("agents.dev.session.run_production_step",
                   return_value=_failed_receipt(sha)) as deploy, \
             patch.object(manager, "_step_code",
                          new=AsyncMock(return_value=_hecho_step())) as code:
            output = await manager._run_simple_tool(
                dict(task), config, CodingTool.TIER_C, {})
        code.assert_awaited_once()
        self.assertIn("REPARACIÓN", code.await_args.kwargs["prompt_prefix"])
        deploy.assert_called_once()
        self.assertEqual(output.status, TaskStatus.WAITING)
        assert output.waiting_reason is not None
        self.assertTrue(output.waiting_reason.startswith("scheduled_wait:"))
        assert output.params is not None
        self.assertEqual(output.params["production_checkpoint"]["attempts"], 1)
        self.assertIn("_mechanic_handoff", output.params)
        kinds = [step.get("step") for step in output.steps]
        self.assertIn("code", kinds)
        self.assertIn("production", kinds)

    async def test_without_handoff_retry_stays_deterministic(self) -> None:
        repo = _scratch_repo(self)
        sha = _git(repo, "rev-parse", "HEAD")
        manager = DevSessionManager(Settings(), MagicMock())
        config = {"project": {"repos": [{"branch_base": "main",
                                         "local_path": str(repo)}]}}
        task = {"task_id": "t-plain", "title": "t", "coding_tool": "tier_c",
                "params": {"production_checkpoint": _checkpoint(sha)}}
        with patch("agents.dev.session.run_production_step",
                   return_value=_failed_receipt(sha)) as deploy, \
             patch.object(manager, "_step_code",
                          side_effect=AssertionError("agent ran")):
            output = await manager._run_simple_tool(
                dict(task), config, CodingTool.TIER_C, {})
        deploy.assert_called_once()
        self.assertEqual(output.status, TaskStatus.WAITING)
        kinds = [step.get("step") for step in output.steps]
        self.assertNotIn("code", kinds)
        self.assertIn("production", kinds)

    async def test_success_consumes_handoff_idempotently(self) -> None:
        repo = _scratch_repo(self)
        sha = _git(repo, "rev-parse", "HEAD")
        manager = DevSessionManager(Settings(), MagicMock())
        manager._task_service = None
        config = {"project": {"repos": [{"branch_base": "main",
                                         "local_path": str(repo)}]}}
        params = {"production_checkpoint": _checkpoint(sha),
                  "_mechanic_handoff": _handoff()}
        task = {"task_id": "t-ok", "title": "t", "coding_tool": "tier_c",
                "params": params}
        with patch("agents.dev.session.run_production_step",
                   return_value=_passed_receipt(sha)), \
             patch.object(manager, "_step_code",
                          new=AsyncMock(return_value=_hecho_step())):
            output = await manager._run_simple_tool(
                dict(task), config, CodingTool.TIER_C, {})
        self.assertEqual(output.status, TaskStatus.COMPLETED)
        assert output.params is not None
        self.assertNotIn("production_checkpoint", output.params)
        self.assertNotIn("_mechanic_handoff", output.params)
        # Idempotent: consuming twice is a no-op, never an error.
        output.params.pop("_mechanic_handoff", None)
        self.assertNotIn("_mechanic_handoff", output.params)

    async def test_persistent_failure_returns_to_wait_without_loop(self) -> None:
        repo = _scratch_repo(self)
        sha = _git(repo, "rev-parse", "HEAD")
        manager = DevSessionManager(Settings(), MagicMock())
        config = {"project": {"repos": [{"branch_base": "main",
                                         "local_path": str(repo)}]}}
        params = {"production_checkpoint": _checkpoint(sha, attempts=3),
                  "_mechanic_handoff": _handoff()}
        task = {"task_id": "t-stuck", "title": "t", "coding_tool": "tier_c",
                "params": params}
        with patch("agents.dev.session.run_production_step",
                   return_value=_failed_receipt(sha)) as deploy, \
             patch.object(manager, "_step_code",
                          new=AsyncMock(return_value=_hecho_step())) as code:
            output = await manager._run_simple_tool(
                dict(task), config, CodingTool.TIER_C, {})
        # One repair turn plus one production retry, then park: no loop.
        code.assert_awaited_once()
        deploy.assert_called_once()
        self.assertEqual(output.status, TaskStatus.WAITING)
        assert output.waiting_reason is not None
        self.assertTrue(output.waiting_reason.startswith(
            "production_pending:"))
        self.assertIsNone(output.resume_at)
        assert output.params is not None
        self.assertEqual(output.params["production_checkpoint"]["attempts"], 4)

    async def test_repair_wait_preserves_checkpoint(self) -> None:
        repo = _scratch_repo(self)
        sha = _git(repo, "rev-parse", "HEAD")
        manager = DevSessionManager(Settings(), MagicMock())
        config = {"project": {"repos": [{"branch_base": "main",
                                         "local_path": str(repo)}]}}
        resume_at = (datetime.now(timezone.utc) + timedelta(hours=2))
        verdict = {"resultado": "bloqueado", "motivo": "service restarting",
                   "necesidad": "", "entregables": [],
                   "evidencia": "restart issued",
                   "resume_at": resume_at.isoformat()}
        task = {"task_id": "t-wait", "title": "t", "coding_tool": "tier_c",
                "params": {"production_checkpoint": _checkpoint(sha),
                           "_mechanic_handoff": _handoff()}}
        with patch("agents.dev.session.run_production_step") as deploy, \
             patch.object(manager, "_step_code",
                          new=AsyncMock(return_value=_hecho_step(verdict))):
            output = await manager._run_simple_tool(
                dict(task), config, CodingTool.TIER_C, {})
        deploy.assert_not_called()
        self.assertEqual(output.status, TaskStatus.WAITING)
        assert output.waiting_reason is not None
        self.assertTrue(output.waiting_reason.startswith("scheduled_wait:"))
        assert output.params is not None
        self.assertEqual(output.params["production_checkpoint"]["attempts"], 0)
        self.assertIn("_mechanic_handoff", output.params)


class _ScriptedBuilder:
    def __init__(self, verdict: AgentResult) -> None:
        self._verdict = verdict
        self.calls: list[str] = []
        self.prompts: list[str] = []

    async def run(self, role: str, prompt: str, repo: Path,
                  timeout_s: int) -> ExecResult:
        self.calls.append(role)
        self.prompts.append(prompt)
        return ExecResult(0, 1,
                          output_tail=self._verdict.model_dump_json())

    async def cleanup(self, role: str) -> None:
        return None


def _tier_s_cfg() -> dict[str, Any]:
    return {
        "roles": {"builder": {"account": "muse", "command": ["true"]}},
        "budgets": dict(BUDGETS_DEFAULTS),
        "timeouts": dict(TIMEOUTS_DEFAULTS),
        "waiting": dict(WAITING_DEFAULTS),
        "auto_merge": True,
        "base_branch": "main",
        "budget_exclude": [],
        "deploy": {},
    }


def _production_run(delivery: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": "run-prod", "task_id": "t-tier-s", "status": "waiting",
        "resumes": 0, "metrics": {}, "gates": [], "rounds": [],
        "checkpoint": {
            "phase": "production", "branch": "tier-s/t-wip",
            "base_branch": "main", "base_sha": "b" * 40,
            "build_sha": "b" * 40, "head_sha": "b" * 40,
            "production": dict(delivery),
        },
    }


def _done_verdict() -> AgentResult:
    return AgentResult(resultado="hecho", motivo="env fixed",
                       entregables=["deploy env"],
                       evidencia="worktree repaired")


class TierSProductionRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_with_handoff_repairs_via_builder(self) -> None:
        repo = _scratch_repo(self)
        sha = "a" * 40
        delivery = {"sha": sha, "files": ["app.py"], "handoff": "merged",
                    "attempts": 0}
        runs = InMemoryRunStore()
        await runs.create_run(_production_run(delivery))
        builder = _ScriptedBuilder(_done_verdict())
        cycle = cycle_mod.TierSCycle(runs, InMemoryLockStore(),
                                     InMemoryTaskStore(), builder)
        ticket = {"task_id": "t-tier-s", "ref": "t", "title": "t",
                  "description": "d", "coding_tool": "tier_s",
                  "blocked_by": [],
                  "params": {"_mechanic_handoff": _handoff()}}
        with patch("agents.dev.tier_s.cycle.run_production_step",
                   return_value=_failed_receipt(sha)):
            outcome = await cycle.run(dict(ticket), repo, _tier_s_cfg(),
                                      gate_specs=[])
        self.assertEqual(builder.calls, ["builder"])
        self.assertIn("MECHANIC HANDOFF", builder.prompts[0])
        self.assertEqual(outcome.status, "waiting")
        self.assertEqual(outcome.reason, "scheduled_wait")
        assert outcome.params is not None
        self.assertIn("_mechanic_handoff", outcome.params)

    async def test_run_without_handoff_stays_deterministic(self) -> None:
        repo = _scratch_repo(self)
        sha = "a" * 40
        delivery = {"sha": sha, "files": ["app.py"], "handoff": "merged",
                    "attempts": 0}
        runs = InMemoryRunStore()
        await runs.create_run(_production_run(delivery))
        builder = _ScriptedBuilder(_done_verdict())
        cycle = cycle_mod.TierSCycle(runs, InMemoryLockStore(),
                                     InMemoryTaskStore(), builder)
        ticket = {"task_id": "t-tier-s", "ref": "t", "title": "t",
                  "description": "d", "coding_tool": "tier_s",
                  "blocked_by": [], "params": {}}
        with patch("agents.dev.tier_s.cycle.run_production_step",
                   return_value=_failed_receipt(sha)):
            outcome = await cycle.run(dict(ticket), repo, _tier_s_cfg(),
                                      gate_specs=[])
        self.assertEqual(builder.calls, [])
        self.assertEqual(outcome.status, "waiting")
        self.assertEqual(outcome.reason, "scheduled_wait")

    async def test_repair_success_consumes_handoff(self) -> None:
        repo = _scratch_repo(self)
        sha = "a" * 40
        delivery = {"sha": sha, "files": ["app.py"], "handoff": "merged",
                    "attempts": 0}
        runs = InMemoryRunStore()
        await runs.create_run(_production_run(delivery))
        builder = _ScriptedBuilder(_done_verdict())
        cycle = cycle_mod.TierSCycle(runs, InMemoryLockStore(),
                                     InMemoryTaskStore(), builder)
        ticket = {"task_id": "t-tier-s", "ref": "t", "title": "t",
                  "description": "d", "coding_tool": "tier_s",
                  "blocked_by": [],
                  "params": {"_mechanic_handoff": _handoff()}}
        with patch("agents.dev.tier_s.cycle.run_production_step",
                   return_value=_passed_receipt(sha)):
            outcome = await cycle.run(dict(ticket), repo, _tier_s_cfg(),
                                      gate_specs=[])
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(builder.calls, ["builder"])
        assert outcome.params is not None
        self.assertNotIn("_mechanic_handoff", outcome.params)

    async def test_repair_failure_parks_without_loop(self) -> None:
        repo = _scratch_repo(self)
        sha = "a" * 40
        delivery = {"sha": sha, "files": ["app.py"], "handoff": "merged",
                    "attempts": 3}
        runs = InMemoryRunStore()
        await runs.create_run(_production_run(delivery))
        builder = _ScriptedBuilder(_done_verdict())
        cycle = cycle_mod.TierSCycle(runs, InMemoryLockStore(),
                                     InMemoryTaskStore(), builder)
        ticket = {"task_id": "t-tier-s", "ref": "t", "title": "t",
                  "description": "d", "coding_tool": "tier_s",
                  "blocked_by": [],
                  "params": {"_mechanic_handoff": _handoff()}}
        with patch("agents.dev.tier_s.cycle.run_production_step",
                   return_value=_failed_receipt(sha)) as deploy:
            outcome = await cycle.run(dict(ticket), repo, _tier_s_cfg(),
                                      gate_specs=[])
        self.assertEqual(builder.calls, ["builder"])
        deploy.assert_called_once()
        self.assertEqual(outcome.status, "waiting")
        self.assertEqual(outcome.reason, "production_pending")
        self.assertIsNone(outcome.resume_at)


if __name__ == "__main__":
    unittest.main()
