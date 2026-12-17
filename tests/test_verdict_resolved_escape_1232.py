"""Resolved-park escape for the verdict-park classifier (01232).

Root cause of OBJ-0C08DA01 burning its recovery budget on a
``visual_judge`` loop: the recovery-context prompt orders the planner to
test the previous park first and to say when it is resolved, but
``classify_verdict_park`` (TASK-2026-00951) stuck the previous visual
prefix through ANY text without a concrete human action. A planner
that obeyed the prompt ("Previous visual_judge park is resolved: ...")
was re-parked ``visual_judge`` anyway, so the objective spent two
engine retries plus a spurious recovery ticket instead of parking
``blocked`` for the Owner signal it was actually asking for.

Contract after this ticket:
- a resolved-park declaration with no current wedge named breaks the
  sticky visual prefix (planner ``blocked`` parks ``blocked``);
- negations ("not resolved", "unresolved") never count as resolved;
- a current wedge marker still wins over the declaration;
- vague text with no declaration still sticks (00951 preserved);
- the recovery ticket description carries ``roadmap_remaining``, the
  classifier input the ESTADO line truncates away.

Logic/contract only, with doubles; no live model calls (Owner order
2026-10-14).
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

CORE_DIR = Path(__file__).resolve().parents[1] / "openceo-core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from objectives import engine as engine_mod  # noqa: E402
from objectives import recovery_policy as policy  # noqa: E402
from objectives.planner_models import (  # noqa: E402
    ObjectiveStatus,
    PlannerResult,
)
from objectives.service import ObjectiveService  # noqa: E402

#: Exact waiting-reason detail of the OBJ-0C08DA01 park (the planner
#: summary sliced to 300 chars by ``_objective_park``).
TICKET_1232_DETAIL = (
    "Previous visual_judge park is resolved: TASK-2026-01183 re-verified "
    "HEAD e0b7d4a read-only (679 passed, empty diff, git diff --check "
    "clean) and TASK-2026-01184 gave the live submissions-panel verdict "
    "via real browser; HEAD is still e0b7d4a with only the pre-existing "
    "D .runtime/merge.lock. Acceptance"
)


def _visual_doc() -> dict[str, Any]:
    return {"objective_id": "OBJ-0C08DA01",
            "waiting_reason": "visual_judge: judge failed for approvals"}


class ResolvedEscapeTests(unittest.TestCase):
    def test_ticket_detail_breaks_stickiness(self) -> None:
        self.assertEqual(len(TICKET_1232_DETAIL), 300)
        self.assertIsNone(policy.classify_verdict_park(
            _visual_doc(), TICKET_1232_DETAIL, []))

    def test_resolved_variants_break_stickiness(self) -> None:
        texts = [
            "previous visual park is resolved; waiting on the exact next step",
            "the previous judge wedge is over, verdict given for approvals",
            "verdict approved for the panel; acceptance needs a human check",
            "visual wedge cleared on head; still blocked on rollout approval",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertIsNone(
                    policy.classify_verdict_park(_visual_doc(), text, []),
                    text)

    def test_negations_keep_stickiness(self) -> None:
        texts = [
            "previous visual park NOT resolved, still failing",
            "visual wedge unresolved, gate still failing",
            "park is not yet resolved; no verdict approval",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(
                    policy.classify_verdict_park(_visual_doc(), text, []),
                    "visual_judge", text)

    def test_current_wedge_wins_over_declaration(self) -> None:
        texts = [
            "previous park is resolved but judge captures missing again",
            "verdict given for the panel; no judge available for overview",
            "previous visual park resolved, yet verdict missing, gate down",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(
                    policy.classify_verdict_park(_visual_doc(), text, []),
                    "visual_judge", text)

    def test_vague_text_without_declaration_still_sticks(self) -> None:
        self.assertEqual(
            policy.classify_verdict_park(
                _visual_doc(), "still failing, needs Owner help", []),
            "visual_judge")

    def test_fresh_objective_without_prefix_stays_blocked(self) -> None:
        self.assertIsNone(policy.classify_verdict_park(
            {}, TICKET_1232_DETAIL, []))


class ResolvedParkRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolved_blocked_parks_blocked(self) -> None:
        doc = {"objective_id": "OBJ-X", "project": "jardal-job-hunter",
               "status": "active",
               "waiting_reason": "visual_judge: judge failed for approvals"}
        patches: list = []

        async def _patch_objective(objective_id: str, updates: dict):
            patches.append((objective_id, dict(updates)))
            doc.update(updates)
            return dict(doc)

        repo = SimpleNamespace(patch_objective=_patch_objective)
        env = SimpleNamespace(objectives=repo, notify=None, ceo_wake=None)
        result = PlannerResult(
            objective_status=ObjectiveStatus.BLOCKED,
            state_summary=TICKET_1232_DETAIL, roadmap_remaining=[])
        with patch.object(engine_mod, "create_tool_proposal_questions",
                          AsyncMock(return_value=None)), \
                patch.object(engine_mod, "create_playbook_update_questions",
                             AsyncMock(return_value=None)):
            outcome = await engine_mod._record_and_apply_plan(
                env, doc, "OBJ-X", result,
                closed_before=2, policy_sha="test")
        self.assertEqual(outcome["reason"], "blocked")
        self.assertTrue(str(doc["waiting_reason"]).startswith("blocked:"))
        self.assertEqual(doc["status"], "waiting")


class RecoveryRoadmapTests(unittest.TestCase):
    def _description(self, objective: dict[str, Any]) -> str:
        service = ObjectiveService.__new__(ObjectiveService)
        return service._recovery_ticket_description(
            objective, "jardal-job-hunter", [],
            {"attempts": 2, "exhausted": True})

    def test_roadmap_remaining_reaches_the_ticket(self) -> None:
        text = self._description({
            "objective_id": "OBJ-0C08DA01", "status": "waiting",
            "waiting_reason": f"visual_judge: {TICKET_1232_DETAIL}",
            "roadmap_remaining": [
                "Owner opens the headed browser once per ATS profile",
                "re-run the no-login boards end to end"]})
        self.assertIn("ROADMAP RESTANTE", text)
        self.assertIn("Owner opens the headed browser once per ATS profile",
                      text)
        self.assertIn("re-run the no-login boards end to end", text)

    def test_empty_roadmap_omits_the_section(self) -> None:
        text = self._description({
            "objective_id": "OBJ-X", "status": "waiting",
            "waiting_reason": "visual_judge: judge failed",
            "roadmap_remaining": []})
        self.assertNotIn("ROADMAP RESTANTE", text)
        self.assertIn("MANDATO DE RECUPERACIÓN", text)


if __name__ == "__main__":
    unittest.main()
