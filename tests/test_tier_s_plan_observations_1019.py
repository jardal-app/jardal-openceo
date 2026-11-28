"""Plan observations the planner never answers reach the builder (01019).

Contract fixed here: every verified observation left without an answer
lands in PLAN_RESPONSE.md as SIN_RESPUESTA and the builder prompt points at
it; the planner answers on its own budget; only an incomplete answer earns
the retry, while a failed session is logged and never relaunched; a past
run's review or answers are never read; the plan reviewer gets criteria.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

CORE = Path(__file__).resolve().parents[1] / "openceo-core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from agents.dev.tier_s import cycle as cycle_mod  # noqa: E402
from agents.dev.tier_s.plan import Plan, PlannedFile  # noqa: E402
from orchestration.live import TIMEOUT_RETURNCODE, ExecResult  # noqa: E402

LOGGER = "agents.dev.tier_s.cycle"
PLAN_MD = "TICKET: t\nGOAL: g\nACCEPTANCE:\n- a1\nSTEPS:\n1. s1\n"
REVIEW_MD = (
    "O1 [WARN] PLAN.md:2 — goal too vague → name the endpoint\n"
    "> GOAL: g\n"
    "O2 [CRITICAL] PLAN.md:4 — acceptance untestable → add the status code\n"
    "> - a1\n"
    "REVIEW_DONE_plan_0\n")
OK = ExecResult(0, 1.0)
REVIEW = ({"PLAN_REVIEW.md": REVIEW_MD}, OK)
OWN_TIMEOUT = ExecResult(
    TIMEOUT_RETURNCODE, 2400.0,
    output_tail="timeout after 2400s: claudej --print",
    usage={"timeout": True})
LIMIT = ExecResult(1, 5.0, output_tail="You've hit your limit · resets 7am")


def _ctx(repo: Path) -> Any:
    return cycle_mod._Ctx(  # noqa: SLF001
        ticket={"task_id": "t", "title": "T", "description": "D",
                "acceptance": ["a1"], "params": {}},
        repo=repo, ref="t", run_id="run", branch="b", base_branch="main",
        base_sha="s", budgets={}, timeouts={"planner": 40, "plan_review": 15},
        waiting_cfg={}, auto_merge=True, budget_exclude=[], gate_specs=[],
        roles={})


def _plan() -> Plan:
    return Plan(
        ticket="t", objective="", goal="g", acceptance=("a1",),
        files=(PlannedFile(path="a.py", operation="modify", reason="r"),),
        contracts=(), decisions=(), steps=("s1",),
        estimate_files=1, estimate_lines=10, out_of_scope=())


class _Script:
    """Each step writes its .openceo artifacts, then returns its result."""

    def __init__(self, repo: Path,
                 steps: tuple[tuple[dict[str, str], ExecResult], ...]) -> None:
        self.tier = repo / ".openceo"
        self.steps = list(steps)
        self.calls: list[tuple[str, str, int]] = []

    async def run(self, role: str, prompt: str, workdir: Path,
                  timeout_s: int) -> ExecResult:
        del workdir
        self.calls.append((role, prompt, timeout_s))
        writes, result = self.steps.pop(0)
        for name, text in writes.items():
            (self.tier / name).write_text(text, encoding="utf-8")
        return result


class PlanReviewForwardingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.tier = self.repo / ".openceo"
        self.tier.mkdir()
        (self.tier / "PLAN.md").write_text(PLAN_MD, encoding="utf-8")

    async def _review(self, *steps: tuple[dict[str, str], ExecResult],
                      ) -> tuple[_Script, dict[str, int]]:
        script = _Script(self.repo, steps)
        runs = MagicMock()
        runs.patch_run = AsyncMock()
        cycle = cycle_mod.TierSCycle(runs, MagicMock(), MagicMock(), script)
        cycle._record_session = MagicMock()  # noqa: SLF001
        await cycle._plan_review(_ctx(self.repo), _plan())  # noqa: SLF001
        return script, runs.patch_run.call_args.args[1]["plan_review"]

    def _response(self) -> str:
        return (self.tier / "PLAN_RESPONSE.md").read_text(encoding="utf-8")

    def _roles(self, script: _Script) -> list[str]:
        return [call[0] for call in script.calls]

    async def test_failed_session_forwards_every_observation(self) -> None:
        with self.assertLogs(LOGGER, "WARNING"):
            script, stats = await self._review(REVIEW, ({}, OWN_TIMEOUT))
        self.assertEqual(self._roles(script), ["plan_reviewer", "planner"])
        text = self._response()
        self.assertIn("O1: SIN_RESPUESTA — [WARN] PLAN.md:2 — goal too vague "
                      "→ name the endpoint", text)
        self.assertIn("O2: SIN_RESPUESTA — [CRITICAL] PLAN.md:4 — acceptance "
                      "untestable → add the status code", text)
        self.assertEqual(stats["no_response"], 2)

    async def test_provider_failure_is_logged_and_not_relaunched(self) -> None:
        with self.assertLogs(LOGGER, "WARNING") as logs:
            script, _stats = await self._review(REVIEW, ({}, LIMIT))
        self.assertEqual(self._roles(script), ["plan_reviewer", "planner"])
        self.assertIn("exit 1", logs.output[0])
        self.assertIn("hit your limit", logs.output[0])

    async def test_planner_answers_on_its_own_budget(self) -> None:
        answers = "O1: ACEPTADA — named\nO2: ACEPTADA — added\n"
        script, _stats = await self._review(
            REVIEW, ({"PLAN_RESPONSE.md": answers}, OK))
        self.assertEqual([call[2] for call in script.calls],
                         [15 * 60, 40 * 60])

    async def test_answers_written_before_a_failure_count(self) -> None:
        with self.assertLogs(LOGGER, "WARNING"):
            _script, stats = await self._review(
                REVIEW, ({"PLAN_RESPONSE.md": "O1: ACEPTADA — named\n"},
                         OWN_TIMEOUT))
        text = self._response()
        self.assertIn("O1: ACEPTADA — named", text)
        self.assertNotIn("O1: SIN_RESPUESTA", text)
        self.assertIn("O2: SIN_RESPUESTA", text)
        self.assertEqual((stats["accepted"], stats["no_response"]), (1, 1))

    async def test_incomplete_answer_gets_one_retry(self) -> None:
        script, stats = await self._review(
            REVIEW, ({"PLAN_RESPONSE.md": "O1: ACEPTADA — named\n"}, OK),
            ({}, OK))
        self.assertEqual(self._roles(script),
                         ["plan_reviewer", "planner", "planner"])
        self.assertIn("PLAN_RESPONSE.md is incomplete", script.calls[2][1])
        self.assertIn("[2]", script.calls[2][1])
        text = self._response()
        self.assertIn("O2: SIN_RESPUESTA", text)
        self.assertNotIn("O1: SIN_RESPUESTA", text)
        self.assertEqual(stats["no_response"], 1)

    async def test_complete_answer_forwards_nothing(self) -> None:
        answers = "O1: ACEPTADA — named\nO2: RECHAZADA — status is fixed\n"
        script, stats = await self._review(
            REVIEW, ({"PLAN_RESPONSE.md": answers}, OK))
        self.assertEqual(self._roles(script), ["plan_reviewer", "planner"])
        self.assertNotIn("SIN_RESPUESTA", self._response())
        self.assertEqual(
            (stats["accepted"], stats["rejected"], stats["no_response"]),
            (1, 1, 0))

    async def test_a_past_runs_answers_are_never_read(self) -> None:
        (self.tier / "PLAN_RESPONSE.md").write_text(
            "O1: ACEPTADA — old ticket\nO2: ACEPTADA — old ticket\n",
            encoding="utf-8")
        with self.assertLogs(LOGGER, "WARNING"):
            _script, stats = await self._review(REVIEW, ({}, LIMIT))
        self.assertNotIn("old ticket", self._response())
        self.assertEqual((stats["accepted"], stats["no_response"]), (0, 2))

    async def test_a_past_runs_review_is_never_read(self) -> None:
        (self.tier / "PLAN_REVIEW.md").write_text(REVIEW_MD, encoding="utf-8")
        script, stats = await self._review(({}, OK))
        self.assertEqual(self._roles(script), ["plan_reviewer"])
        self.assertEqual(stats["observations"], 0)


class PlanPromptTests(unittest.TestCase):
    def _builder_prompt(self, response: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".openceo").mkdir()
            (repo / ".openceo" / "PLAN_RESPONSE.md").write_text(
                response, encoding="utf-8")
            return cycle_mod.TierSCycle._builder_prompt(  # noqa: SLF001
                None, _ctx(repo), _plan())

    def test_builder_is_told_about_unanswered_observations(self) -> None:
        prompt = self._builder_prompt(
            "O1: ACEPTADA — named\n"
            "O2: SIN_RESPUESTA — [WARN] PLAN.md:2 — vague → name it\n")
        self.assertIn("marked SIN_RESPUESTA", prompt)
        self.assertIn("Deviations from plan", prompt)

    def test_fully_answered_plan_adds_no_notice(self) -> None:
        self.assertNotIn("SIN_RESPUESTA",
                         self._builder_prompt("O1: ACEPTADA — named\n"))

    def test_plan_reviewer_gets_the_criteria(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompt = cycle_mod.TierSCycle._plan_review_prompt(  # noqa: SLF001
                None, _ctx(Path(tmp)), _plan())
        for criterion in ("architecture or contract decision",
                          "visual composition stays with the builder",
                          "edge cases", "exist in the code"):
            with self.subTest(criterion=criterion):
                self.assertIn(criterion, prompt)


if __name__ == "__main__":
    unittest.main()
