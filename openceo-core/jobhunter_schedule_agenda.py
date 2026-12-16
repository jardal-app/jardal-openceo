"""Job Hunter ticks -> global schedule kernel adapter (TASK-2026-01150).

Registers the ``jobhunter`` agenda (``lanes=2``, one per candidate)
on every boot. The agenda stays inert until a profile arms its
local intent from Job Hunter Setup → Agenda: while nothing is
armed, ``next_due`` returns a near-future re-consult due and
``claim_due`` claims nothing, so arming takes effect on the next
kernel pass with no restart and no terminal. A disarmed profile is
never read for ticks and never written.

The tick logic is jardal-job-hunter's ``src/jobhunter/kernel_agenda.py``,
taken from the tree it publishes on this host or, without one, from
the sibling checkout, which always holds the data; this module is a
thin async adapter over its fail-closed sync calls. When the code or
the import is unavailable, every method degrades to no-work ("off
stays off") and logs once at construction.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from schedule_kernel.agenda import Claim, Outcome

logger = logging.getLogger(__name__)

__all__ = ["JobHunterScheduleAgenda", "JOBHUNTER_ROOT"]


def _checkout_root() -> Path:
    """Sibling jardal-job-hunter checkout on this host, if present."""
    return Path(__file__).resolve().parents[2] / "jardal-job-hunter"


JOBHUNTER_ROOT = _checkout_root()
#: Written by Job Hunter's ``deploy/release.sh``: tickets edit the checkout.
JOBHUNTER_RELEASE = Path.home() / ".local/share/jobhunter/release"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class JobHunterScheduleAgenda:
    """Job Hunter profile ticks for the kernel: two lanes, cold on wake.

    ``lanes = 2`` matches the two candidate profiles; each claim seals
    one profile run (``item_id`` carries profile plus run id, the
    SQLite run id orders as ``fencing_token``). ``hot_on_wake`` stays
    ``False``: dues come from each profile's ``sched_state``.
    """

    name = "jobhunter"
    lanes = 2
    hot_on_wake = False

    def __init__(self) -> None:
        self._boot_id: str | None = None
        self._calls: Any = None
        self._wake_path = None
        try:
            released = (JOBHUNTER_RELEASE / "src").is_dir()
            source = (JOBHUNTER_RELEASE if released else JOBHUNTER_ROOT) / "src"
            module = source / "jobhunter" / "kernel_agenda.py"
            if not module.is_file():
                raise ImportError(f"missing {module}")
            sys.path.insert(0, str(source))
            from jobhunter import kernel_agenda

            self._calls = kernel_agenda
            with suppress(ImportError):
                from jobhunter.kernel_wake import wake_path
                self._wake_path = wake_path()
        except Exception as exc:  # noqa: BLE001 - inert agenda, never a boot failure
            logger.warning("jobhunter agenda inert: %s", exc)

    @property
    def ready(self) -> bool:
        """Whether the Job Hunter code backing this agenda loaded."""
        return self._calls is not None

    @contextmanager
    def bind_wake(self, wake):
        path = self._wake_path
        if path is None:
            yield
            return
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK) as server:
            try:
                if path.is_socket():
                    path.unlink()
                server.bind(str(path))
            except OSError:
                logger.warning("Job Hunter schedule wake socket unavailable", exc_info=True)
                yield
                return
            loop = asyncio.get_running_loop()

            def receive() -> None:
                with suppress(BlockingIOError):
                    server.recv(32)
                    wake(self.name)

            loop.add_reader(server.fileno(), receive)
            try:
                yield
            finally:
                loop.remove_reader(server.fileno())
                path.unlink(missing_ok=True)

    async def next_due(self) -> datetime | None:
        """Nearest armed due, else a re-consult due; None when inert."""
        if self._calls is None:
            return None
        now = _utcnow()
        root = str(JOBHUNTER_ROOT)
        discovery = await asyncio.to_thread(self._calls.agenda_next_due, root, now)
        gmail_due = getattr(self._calls, "gmail_next_due", None)
        gmail = await asyncio.to_thread(gmail_due, root, now) if gmail_due else None
        return min((due for due in (discovery, gmail) if due is not None), default=None)

    async def claim_due(self, now: datetime, limit: int) -> list[Claim]:
        """Atomically claim up to ``limit`` due armed occurrences."""
        if self._calls is None or self._boot_id is None or limit <= 0:
            return []
        root = str(JOBHUNTER_ROOT)
        gmail_claim = getattr(self._calls, "gmail_claim", None)
        gmail = await asyncio.to_thread(gmail_claim, root, now, limit) if gmail_claim else []
        remaining = limit - len(gmail)
        claimed = (await asyncio.to_thread(self._calls.agenda_claim, root, now, remaining)
                   if remaining else [])
        return [Claim(item_id=f"jobhunter:gmail:{pid}:{kind}:{run_id}",
                      boot_id=self._boot_id, fencing_token=run_id,
                      payload={"profile": pid, "run_id": run_id, "gmail": kind})
                for pid, kind, run_id in gmail] + [
                Claim(item_id=f"jobhunter:{pid}:{run_id}",
                      boot_id=self._boot_id, fencing_token=run_id,
                      payload={"profile": pid, "run_id": run_id})
                for pid, run_id in claimed]

    async def run(self, claim: Claim) -> Outcome:
        """One discovery-plus-matching tick; the row settles either way."""
        payload = claim.payload if isinstance(claim.payload, dict) else {}
        profile, run_id = payload.get("profile"), payload.get("run_id")
        if profile is None or run_id is None:
            return Outcome(ok=False, error="claim without profile run")
        if kind := payload.get("gmail"):
            result = await asyncio.to_thread(
                self._calls.gmail_run, str(JOBHUNTER_ROOT), profile, kind, run_id)
        else:
            result = await asyncio.to_thread(
                self._calls.agenda_run, str(JOBHUNTER_ROOT), profile, run_id)
        if result["ok"]:
            return Outcome(ok=True, result=result["note"])
        return Outcome(ok=False, error=result["note"])

    async def settle(self, claim: Claim, outcome: Outcome) -> None:
        """Complete the claimed row if still open."""
        payload = claim.payload if isinstance(claim.payload, dict) else {}
        profile, run_id = payload.get("profile"), payload.get("run_id")
        if profile is None or run_id is None or payload.get("gmail"):
            return
        await asyncio.to_thread(
            self._calls.agenda_settle, str(JOBHUNTER_ROOT), profile,
            run_id, outcome.ok)

    async def recover_at_boot(self, boot_id: str) -> int:
        """Remember ``boot_id`` first, then release pre-boot armed runs."""
        self._boot_id = boot_id
        if self._calls is None:
            return 0
        now = _utcnow()
        root = str(JOBHUNTER_ROOT)
        released = await asyncio.to_thread(self._calls.agenda_recover, root, now)
        gmail_recover = getattr(self._calls, "gmail_recover", None)
        return released + (await asyncio.to_thread(gmail_recover, root, now) if gmail_recover else 0)
