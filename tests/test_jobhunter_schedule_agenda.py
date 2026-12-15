"""Job Hunter agenda of the global schedule kernel (TASK-2026-01150).

Contract only, with a stubbed sibling checkout; no live kernel, no
real profiles. Proves the always-registered but inert-until-armed
design: a missing checkout degrades to no-work without failing the
boot, claims seal the boot id with one lane per profile, run/settle
delegate to the sibling tick logic, and a claim without its payload
is rejected.
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

CORE_DIR = Path(__file__).resolve().parents[1] / "openceo-core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

import jobhunter_schedule_agenda as JH  # noqa: E402
from schedule_kernel import Claim, ScheduleKernel  # noqa: E402

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)

STUB = '''
calls = []
DUE = None
CLAIMED = []
RUN = {"ok": True, "note": "n"}
RECOVERED = 0


def agenda_next_due(root, now):
    calls.append(("next_due", root))
    return DUE


def agenda_claim(root, now, limit):
    calls.append(("claim", root, limit))
    return CLAIMED[:limit]


def agenda_run(root, profile_id, run_id, now=None, http=None):
    calls.append(("run", profile_id, run_id))
    return dict(RUN)


def agenda_settle(root, profile_id, run_id, ok):
    calls.append(("settle", profile_id, run_id, ok))


def agenda_recover(root, now):
    calls.append(("recover", root))
    return RECOVERED
'''


class JobHunterAgendaTest(unittest.TestCase):
    def setUp(self):
        self._root = JH.JOBHUNTER_ROOT

    def tearDown(self):
        JH.JOBHUNTER_ROOT = self._root
        for name in [n for n in sys.modules if n.split(".")[0] == "jobhunter"
                     and n != "jobhunter_schedule_agenda"]:
            del sys.modules[name]
        sys.path[:] = [p for p in sys.path if "jobhunter-stub" not in p]

    def _stub_root(self, tmp):
        root = Path(tmp) / "jobhunter-stub"
        pkg = root / "src" / "jobhunter"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "kernel_agenda.py").write_text(STUB)
        return root

    def _agenda(self, root):
        JH.JOBHUNTER_ROOT = Path(root)
        return JH.JobHunterScheduleAgenda()

    def test_missing_checkout_is_inert(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            agenda = self._agenda(Path(tmp) / "absent")
            self.assertFalse(agenda.ready)
            self.assertEqual(agenda.name, "jobhunter")
            self.assertEqual(agenda.lanes, 2)
            self.assertIsNone(asyncio.run(agenda.next_due()))
            self.assertEqual(asyncio.run(agenda.claim_due(NOW, 2)), [])
            self.assertEqual(asyncio.run(agenda.recover_at_boot("b1")), 0)

    def test_ready_delegates_and_seals_boot(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = self._stub_root(tmp)
            agenda = self._agenda(root)
            self.assertTrue(agenda.ready)
            stub = agenda._calls
            stub.DUE = NOW + timedelta(seconds=60)
            stub.CLAIMED = [("programmer", 7)]
            self.assertEqual(asyncio.run(agenda.next_due()), stub.DUE)
            # No boot sealed yet: nothing is claimed.
            self.assertEqual(asyncio.run(agenda.claim_due(NOW, 2)), [])
            self.assertEqual(asyncio.run(agenda.recover_at_boot("b1")), 0)
            [claim] = asyncio.run(agenda.claim_due(NOW, 2))
            self.assertEqual(claim.item_id, "jobhunter:programmer:7")
            self.assertEqual(claim.boot_id, "b1")
            self.assertEqual(claim.fencing_token, 7)
            self.assertEqual(claim.payload,
                             {"profile": "programmer", "run_id": 7})
            outcome = asyncio.run(agenda.run(claim))
            self.assertTrue(outcome.ok)
            asyncio.run(agenda.settle(claim, outcome))
            self.assertIn(("settle", "programmer", 7, True), stub.calls)
            kernel = ScheduleKernel()
            kernel.register(agenda)
            self.assertIn("jobhunter", kernel.status()["agendas"])

    def test_run_failure_maps_to_error_outcome(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            agenda = self._agenda(self._stub_root(tmp))
            agenda._calls.RUN = {"ok": False, "note": "OSError: down"}
            asyncio.run(agenda.recover_at_boot("b1"))
            claim = Claim(item_id="jobhunter:programmer:3", boot_id="b1",
                          fencing_token=3,
                          payload={"profile": "programmer", "run_id": 3})
            outcome = asyncio.run(agenda.run(claim))
            self.assertFalse(outcome.ok)
            self.assertEqual(outcome.error, "OSError: down")

    def test_claim_without_payload_is_rejected(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            agenda = self._agenda(self._stub_root(tmp))
            asyncio.run(agenda.recover_at_boot("b1"))
            claim = Claim(item_id="jobhunter:programmer:3", boot_id="b1",
                          fencing_token=3, payload=None)
            outcome = asyncio.run(agenda.run(claim))
            self.assertFalse(outcome.ok)
            asyncio.run(agenda.settle(claim, outcome))  # no crash, no call
            self.assertNotIn("run", [c[0] for c in agenda._calls.calls])


if __name__ == "__main__":
    unittest.main()
