"""Un checkpoint irrecuperable reconstruye desde cero (#1159).

Antes, `_restore_simple_checkpoint` devolvía WAITING sin `resume_at` y con
el `dev_checkpoint` obsoleto intacto cuando la rama no existía, su tip
cambió o el checkout fallaba. Cada reintento repetía
_open->restore->mismo wait: una espera sin salida que `stall.py`
clasifica como `gave_up` (vivo: TASK-2026-01110). Contrato:

- la restauración fallida suelta el registro obsoleto, aparta la rama
  superviviente (si existe) como kept-work vía `_keep_candidate` sin
  fiarse de su contenido, y abre una rama fresca como si no hubiera
  checkpoint;
- la pérdida de scratch degrada a reconstruir, nunca a esperar sin resume.

Git real y ejecutores simulados; sin modelos, red ni Docker.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "openceo-core"))

from agents.dev.session import (
    CodingStepResult,
    DevSessionManager,
    _SimpleBranch,
)
from state import CodingTool, TaskStatus

OLD_BRANCH = "tier/tier_c-t1159-stale"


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


def manager() -> DevSessionManager:
    settings = SimpleNamespace(DEV_EXECUTION_MODE="cli")
    return DevSessionManager(settings, MagicMock(), repo=None)


def dev_project(repo, **dev) -> dict:
    return {"project": {"repos": [{"local_path": str(repo)}]}, "dev": dev}


def stale_checkpoint(repo, branch=OLD_BRANCH, head_sha=None) -> dict:
    base = git(repo, "rev-parse", "HEAD")
    return {
        "branch": branch, "base": "main", "base_sha": base, "ref": "t1159",
        "head_sha": head_sha or "0" * 40,
        "oracle_frozen": None, "oracle_baseline_red": "",
        "build_done": False, "artifacts": {},
    }


class ScriptedBuilder:
    """Stand-in for ``dev._step_code``: writes into the tree, then answers."""

    def __init__(self, repo: Path, turns: list[dict]) -> None:
        self.repo = repo
        self.turns = list(turns)

    async def __call__(self, task, config, tool, *, prompt_prefix: str = "",
                       retry: bool = True):
        turn = self.turns.pop(0)
        for rel, text in turn.get("writes", {}).items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return CodingStepResult(
            step={"step": "code", "status": "ok"},
            prompt="p", summary="s",
            agent_result=turn.get("verdict"),
            cost_run={"engine": "tier_c", "duration_s": 1.0})


async def run_simple(dev, repo, builder, task, **dev_cfg):
    dev._step_code = builder
    with patch("agents.dev.session.run_gates", return_value=[]):
        return await dev._run_simple_tool(
            task, dev_project(repo, **dev_cfg), CodingTool.TIER_C, {})


def test_a_missing_checkpoint_branch_opens_a_fresh_branch(repo):
    dev = manager()
    task = {"task_id": "t-1159", "title": "probe",
            "params": {"dev_checkpoint": stale_checkpoint(repo)}}
    opened = dev._open_simple_branch(
        task, dev_project(repo), CodingTool.TIER_C, repo)
    assert isinstance(opened, _SimpleBranch)
    assert opened.branch != OLD_BRANCH
    assert git(repo, "branch", "--show-current") == opened.branch
    assert "dev_checkpoint" not in task["params"]
    assert git(repo, "branch", "--list", "stale-checkpoint/*") == ""
    assert git(repo, "branch", "--list", OLD_BRANCH) == ""


def test_a_moved_tip_is_set_aside_as_kept_work_and_rebuilt_fresh(repo):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", OLD_BRANCH)
    (repo / "tracked.txt").write_text("stale work\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "checkpoint commit")
    recorded = git(repo, "rev-parse", "HEAD")
    (repo / "tracked.txt").write_text("stale work plus drift\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "drift after the checkpoint")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    assert recorded != tip

    dev = manager()
    checkpoint = stale_checkpoint(repo, head_sha=recorded)
    assert checkpoint["base_sha"] == base
    task = {"task_id": "t-1159", "title": "probe",
            "params": {"dev_checkpoint": checkpoint}}
    opened = dev._open_simple_branch(
        task, dev_project(repo), CodingTool.TIER_C, repo)
    assert isinstance(opened, _SimpleBranch)
    assert opened.branch != OLD_BRANCH
    assert "dev_checkpoint" not in task["params"]

    kept = task["params"]["kept_work"]
    assert kept["branch"] == f"stale-checkpoint/{OLD_BRANCH}"
    assert kept["kind"] == "stale-checkpoint"
    assert kept["head_sha"] == tip
    assert kept["files"] == 1
    # Nothing deleted silently: the survivor's tip is reachable on the
    # kept branch with its content, and the stale name is out of the way.
    assert git(repo, "rev-parse", kept["branch"]) == tip
    assert git(repo, "show", f"{kept['branch']}:tracked.txt") == (
        "stale work plus drift")
    assert git(repo, "branch", "--list", OLD_BRANCH) == ""
    assert git(repo, "branch", "--show-current") == opened.branch


@run_async
async def test_a_run_with_a_stale_checkpoint_completes_instead_of_parking(repo):
    git(repo, "checkout", "-qb", OLD_BRANCH)
    (repo / "tracked.txt").write_text("stale work\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "checkpoint commit")
    recorded = git(repo, "rev-parse", "HEAD")
    (repo / "tracked.txt").write_text("stale work plus drift\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "drift after the checkpoint")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")

    builder = ScriptedBuilder(repo, [{
        "writes": {"tracked.txt": "fresh rebuild\n",
                   ".openceo/HANDOFF.md": "rebuilt summary"},
        "verdict": {"resultado": "hecho", "motivo": "rebuilt from scratch",
                    "entregables": ["tracked.txt"],
                    "evidencia": "rebuilt; gates mocked green"},
    }])
    task = {"task_id": "t-1159", "title": "probe",
            "params": {"dev_checkpoint": stale_checkpoint(
                repo, head_sha=recorded)}}
    output = await run_simple(manager(), repo, builder, task)
    assert output.status == TaskStatus.COMPLETED, (
        output.waiting_reason or output.error)
    assert "dev_checkpoint" not in (output.params or {})
    assert (repo / "tracked.txt").read_text() == "fresh rebuild\n"
    kept_branch = f"stale-checkpoint/{OLD_BRANCH}"
    assert git(repo, "rev-parse", kept_branch) == tip
    assert git(repo, "show", f"{kept_branch}:tracked.txt") == (
        "stale work plus drift")


def test_a_valid_checkpoint_still_restores_instead_of_rebuilding(repo):
    dev = manager()
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", OLD_BRANCH)
    (repo / "tracked.txt").write_text("checkpointed work\n")
    (repo / ".openceo").mkdir(exist_ok=True)
    (repo / ".openceo" / "HANDOFF.md").write_text("saved summary")
    params: dict = {}
    dev._save_simple_checkpoint(
        _SimpleBranch(repo, OLD_BRANCH, "main", base, "t1159"), params)
    task = {"task_id": "t-1159", "title": "probe", "params": params}
    restored = dev._restore_simple_checkpoint(
        repo, params["dev_checkpoint"], task)
    assert isinstance(restored, _SimpleBranch)
    assert restored.branch == OLD_BRANCH
    assert "dev_checkpoint" in task["params"]
    assert (repo / "tracked.txt").read_text() == "checkpointed work\n"
    assert isinstance(dev._open_simple_branch(
        {"task_id": "t-1159", "title": "probe", "params": dict(params)},
        dev_project(repo), CodingTool.TIER_C, repo), _SimpleBranch)
