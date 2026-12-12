"""Unexpected pedido failures yield to the mechanic; personal scope stays private."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

CORE = Path(__file__).resolve().parents[1] / "openceo-core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from settings import Settings  # noqa: E402
from objectives.service import ObjectiveService  # noqa: E402
from state import TaskStatus  # noqa: E402
from task_service import TaskService  # noqa: E402


class _FakeHub:
    async def broadcast(self, event: str, payload: dict) -> None:
        return None


class _FakeRepo:
    def __init__(self, task: dict[str, Any]) -> None:
        self.task = dict(task)

    async def get_task(self, task_id: str):
        return dict(self.task) if task_id == self.task["task_id"] else None

    async def patch_task(self, task_id: str, updates: dict, *, expected_status=None):
        if expected_status is not None and self.task["status"] != expected_status:
            return None
        for key, value in updates.items():
            if key.startswith("params."):
                self.task["params"][key.removeprefix("params.")] = value
            else:
                self.task[key] = value
        return dict(self.task)


def _company_task(**overrides: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "task_id": "task-1", "project": "proj", "agent": "ceo",
        "source": "api", "title": "Pedido Shop necesita checkout",
        "description": "Descripcion", "attachments": [],
        "priority": "high", "status": TaskStatus.WAITING.value,
        "steps": [], "params": {"planner_attempts": 3},
    }
    task.update(overrides)
    return task


def _service(task: dict[str, Any]) -> tuple[TaskService, _FakeRepo, list]:
    repo = _FakeRepo(task)
    service = TaskService(
        settings=Settings(), repo=repo, graph=None,
        realtime_hub=_FakeHub(), notion=None, rate_monitor=None)
    wakes: list = []
    service.set_ceo_wake(wakes.append)
    return service, repo, wakes


class PedidoMechanicHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_unregistered_project_conversion_yields_before_creating_an_objective(self) -> None:
        service, repo, _ = _service(_company_task(status="in_progress"))
        config = MagicMock()
        config.has_project.return_value = False
        service.set_objective_service(ObjectiveService(repo, service, config, Settings()))
        service.comment_on_ticket = AsyncMock()
        mechanic = MagicMock()
        service.set_mechanic_wake(mechanic)

        result = await service._plan_pedido_convert(repo.task, {"state_summary": "needs a plan"})

        config.load_project.assert_not_called()
        self.assertEqual(result["status"], "waiting")
        self.assertIn("unknown project proj", result["error"])
        mechanic.assert_called_once_with("task-1", "gave_up", "execution_exception")

    async def test_unknown_project_return_persists_mechanic_handoff(self) -> None:
        verdict = {"resultado": "bloqueado", "motivo": "checkout inaccessible"}
        service, repo, _ = _service(_company_task(
            status="failed", objective_id="OBJ-1", params={"agent_result": verdict}))
        repo.get_objective = AsyncMock(return_value={"project": "proj", "status": "active"})
        config = MagicMock()
        config.has_project.return_value = False
        service.set_objective_service(ObjectiveService(repo, service, config, Settings()))
        service.comment_on_ticket = AsyncMock()
        mechanic = MagicMock()
        service.set_mechanic_wake(mechanic)

        result = await service._trigger_objective_return(repo.task, {"agent_result": verdict})

        self.assertEqual(result["status"], "waiting")
        self.assertIsNone(result["completed_at"])
        self.assertEqual(repo.task["params"]["mechanic_pending"], "gave_up")
        self.assertEqual(repo.task["params"]["agent_result"], verdict)
        self.assertIn("unknown-project", repo.task["error"])
        self.assertIn("checkout inaccessible", repo.task["error"])
        mechanic.assert_called_once_with("task-1", "gave_up", "execution_exception")

    async def test_late_handoff_keeps_a_concurrent_completion(self) -> None:
        service, repo, _ = _service(_company_task(status="failed"))
        mechanic = MagicMock()
        service.set_mechanic_wake(mechanic)
        service.comment_on_ticket = AsyncMock()
        patch_task = repo.patch_task

        async def complete_before_patch(task_id, updates, **conditions):
            repo.task["status"] = "completed"
            return await patch_task(task_id, updates, **conditions)

        repo.patch_task = complete_before_patch
        result = await service._park_execution_error(
            "task-1", "planner unavailable", expected_status="failed")

        self.assertIsNone(result)
        self.assertEqual(repo.task["status"], "completed")
        mechanic.assert_not_called()
        service.comment_on_ticket.assert_not_awaited()

    async def test_failed_pedido_wakes_mechanic_without_a_ceo_incident(self) -> None:
        service, repo, wakes = _service(_company_task())
        mechanic = MagicMock()
        service.set_mechanic_wake(mechanic)
        result = await service._park_execution_error("task-1", "invalid planner output")
        self.assertEqual(result["status"], TaskStatus.WAITING.value)
        self.assertIsNone(result["resume_at"])
        mechanic.assert_called_once_with("task-1", "gave_up", "execution_exception")
        self.assertEqual(wakes, [])

    async def test_cancelled_pedido_is_not_reopened(self) -> None:
        service, repo, wakes = _service(
            _company_task(status=TaskStatus.CANCELLED.value))
        mechanic = MagicMock()
        service.set_mechanic_wake(mechanic)
        result = await service._park_execution_error("task-1", "late failure")
        self.assertEqual(result["status"], TaskStatus.CANCELLED.value)
        mechanic.assert_not_called()
        self.assertEqual(wakes, [])

    async def test_personal_scope_pedido_stays_out_of_company_agents(self) -> None:
        service, repo, wakes = _service(_company_task(params={"horizon_scope": "personal"}))
        mechanic = MagicMock()
        service.set_mechanic_wake(mechanic)
        result = await service._park_execution_error("task-1", "private failure")
        self.assertEqual(result["status"], TaskStatus.FAILED.value)
        mechanic.assert_not_called()
        self.assertEqual(wakes, [])


if __name__ == "__main__":
    unittest.main()
