"""Operability regression: every agenda fires, refresh is fresh or fail-closed (#1083).

Pins with doubles (no live models, Owner rule 2026-10-14) what Slice 1
fixed live: the shared kernel fires each of the six production agendas,
the free-router refresh publishes fresh or fails closed, and the cron
block stays idempotent. It also pins the research-schedule inventory
contract the runbook and the post-restart verification rely on.

Complements, never duplicates, the frozen oracles
(``test_schedule_kernel.py``, ``test_model_routing_benchmarks.py``): the
oracle proves the kernel mechanics with generic doubles; here the six
production agenda names fire together under one real kernel, and the
refresh paths run through the real ``run_update`` plumbing.
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

import pytest

CORE_DIR = Path(__file__).resolve().parents[1] / "openceo-core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from model_routing import refresh as router_refresh  # noqa: E402
from model_routing import schedule as router_schedule  # noqa: E402
from model_routing import sources as router_sources  # noqa: E402
from model_routing import terms as router_terms  # noqa: E402
from model_routing.models import (  # noqa: E402
    Capabilities,
    CatalogDocument,
    CatalogEntry,
    Confidentiality,
    Deployment,
    RouterPolicy,
)
from model_routing.publish import (  # noqa: E402
    PublishError,
    mark_catalog_stale,
    publish_catalog,
)
from research.schedule_agenda import ResearchScheduleAgenda  # noqa: E402
from research.scheduler import (  # noqa: E402
    ResearchScheduleRequest,
    build_schedule_document,
)
from schedule_kernel import Claim, Outcome, ScheduleKernel  # noqa: E402

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)

# The six agendas main.py registers on the shared kernel, in boot order.
PRODUCTION_AGENDAS = (
    "research",
    "horizon",
    "ceo",
    "objectives-recovery",
    "dispatcher",
    "mechanic-heartbeat",
)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class _Clock:
    def __init__(self, start: datetime = NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


class _VirtualWaiter:
    """Parked wait with call recording; overdue work never needs a budget."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.calls: list[float | None] = []

    async def __call__(self, event: asyncio.Event, timeout: float | None) -> bool:
        self.calls.append(timeout)
        if event.is_set():
            return True
        await event.wait()
        return True

    def assert_no_spin(self) -> None:
        bad = [t for t in self.calls if t is not None and t <= 0]
        assert bad == [], f"kernel waited non-positive timeouts: {bad}"


class _AgendaDouble:
    """Minimal agenda double: one store, serial lane, recorded runs."""

    def __init__(self, name: str, clock: _Clock) -> None:
        self.name = name
        self.lanes = 1
        self._clock = clock
        self.store: dict[str, dict] = {}
        self.runs: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self._boot = ""

    def seed_overdue(self, item_id: str) -> None:
        self.store[item_id] = {"due": self._clock() - timedelta(seconds=10),
                               "state": "idle", "boot_id": None}

    async def next_due(self):
        await asyncio.sleep(0)
        dues = [row["due"] for row in self.store.values() if row["state"] == "idle"]
        return min(dues, default=None, key=_aware)

    async def claim_due(self, now, limit):
        await asyncio.sleep(0)
        now = _aware(now)
        ready = sorted(
            (item_id for item_id, row in self.store.items()
             if row["state"] == "idle" and _aware(row["due"]) <= now),
            key=lambda item_id: (_aware(self.store[item_id]["due"]), item_id))
        claims = []
        for item_id in ready[:limit]:
            row = self.store[item_id]
            row["state"] = "running"
            row["boot_id"] = self._boot
            claims.append(Claim(item_id, self._boot, 1))
        return claims

    async def run(self, claim):
        await asyncio.sleep(0)
        self.runs.append(claim.item_id)
        gate = self.gates.get(claim.item_id)
        if gate is not None:
            await gate.wait()
        return Outcome(ok=True, result=claim.item_id)

    async def settle(self, claim, outcome):
        await asyncio.sleep(0)
        row = self.store.get(claim.item_id)
        if row is not None and row.get("boot_id") == claim.boot_id:
            row["state"] = "done"

    async def recover_at_boot(self, boot_id):
        await asyncio.sleep(0)
        self._boot = boot_id
        released = 0
        for row in self.store.values():
            if row["state"] == "running" and row.get("boot_id") != boot_id:
                row["state"] = "idle"
                released += 1
        return released


class _ResearchRepoDouble:
    """In-memory research repo: claim/next_due/patch/recover/expire/list.

    Same method shapes the production agenda speaks to; ``list`` mirrors
    ``MongoRepository.list_research_schedules`` (unfiltered inventory
    sorted by ``next_run_at``) so this file pins the exact query the
    runbook and the post-restart verification rely on.
    """

    def __init__(self) -> None:
        self.schedules: dict[str, dict] = {}

    async def get_research_schedule(self, schedule_id: str) -> dict | None:
        row = self.schedules.get(schedule_id)
        return dict(row) if row else None

    async def claim_next_research_schedule(
        self, *, lease_owner: str, lease_seconds: int, now: datetime,
        boot_id: str | None = None,
    ) -> dict | None:
        due = [
            row for row in self.schedules.values()
            if row.get("status") == "active" and row.get("run_state") == "idle"
            and _aware(row["next_run_at"]) <= _aware(now)
        ]
        if not due:
            return None
        due.sort(key=lambda row: _aware(row["next_run_at"]))
        row = due[0]
        row["run_state"] = "running"
        row["lease_owner"] = lease_owner
        row["lease_expires_at"] = _aware(now) + timedelta(seconds=lease_seconds)
        row["scheduled_for"] = row.get("scheduled_for") or row["next_run_at"]
        row["fencing_token"] = int(row.get("fencing_token") or 0) + 1
        if boot_id is not None:
            row["claimed_boot_id"] = boot_id
        return dict(row)

    async def patch_research_schedule(
        self, schedule_id: str, updates: dict, *,
        lease_owner: str | None = None, fencing_token: int | None = None,
        now: datetime | None = None,
    ) -> dict | None:
        row = self.schedules.get(schedule_id)
        if row is None:
            return None
        if lease_owner is not None and (
            row.get("lease_owner") != lease_owner or row.get("run_state") != "running"
        ):
            return None
        if fencing_token is not None and int(row.get("fencing_token") or 0) != int(fencing_token):
            return None
        row.update(updates)
        return dict(row)

    async def next_research_schedule_due_at(self) -> datetime | None:
        active = [
            row for row in self.schedules.values()
            if row.get("status") == "active" and row.get("run_state") == "idle"
        ]
        if not active:
            return None
        return min(_aware(row["next_run_at"]) for row in active)

    async def recover_research_schedules_for_boot(
        self, boot_id: str, *, now: datetime | None = None
    ) -> int:
        moment = _aware(now) if now is not None else NOW
        recovered = 0
        for row in self.schedules.values():
            if row.get("run_state") != "running":
                continue
            if row.get("claimed_boot_id") == boot_id:
                continue
            row["run_state"] = "idle"
            row["lease_owner"] = None
            row["lease_expires_at"] = None
            row["claimed_boot_id"] = None
            row["pending_reconcile"] = True
            row["last_error"] = "recovered_after_restart"
            if row.get("status") == "active" and _aware(row["next_run_at"]) <= moment:
                row["next_run_at"] = moment
            recovered += 1
        return recovered

    async def expire_research_schedules(self, now: datetime) -> int:
        count = 0
        for row in self.schedules.values():
            expires_at = row.get("expires_at")
            if row.get("status") == "active" and expires_at and _aware(expires_at) <= _aware(now):
                row["status"] = "expired"
                count += 1
        return count

    async def list_research_schedules(
        self, *, statuses: list[str] | None = None, limit: int = 50,
    ) -> list[dict]:
        rows = list(self.schedules.values())
        if statuses:
            rows = [row for row in rows if row.get("status") in statuses]
        rows.sort(key=lambda row: _aware(row["next_run_at"]))
        return [dict(row) for row in rows[:max(1, int(limit))]]


def _seed_schedule(repo: _ResearchRepoDouble, *, run_at: datetime, **overrides) -> dict:
    payload: dict = {"workflow": "research.watch_tick", "interval_seconds": 1800}
    payload.update(overrides)
    doc = build_schedule_document(
        project_key="p", owner_id="o", purpose="watch",
        spec=ResearchScheduleRequest(**payload), dedupe_key=None, now=NOW,
    )
    doc["next_run_at"] = run_at
    repo.schedules[doc["schedule_id"]] = doc
    return doc


async def _inventory(repo: _ResearchRepoDouble) -> dict:
    """The runbook inventory: every schedule, counts, nearest due."""
    rows = await repo.list_research_schedules(limit=1000)
    by_status: dict[str, int] = {}
    by_run_state: dict[str, int] = {}
    for row in rows:
        by_status[row.get("status", "?")] = by_status.get(row.get("status", "?"), 0) + 1
        by_run_state[row.get("run_state", "?")] = by_run_state.get(row.get("run_state", "?"), 0) + 1
    claimable = [
        _aware(row["next_run_at"]) for row in rows
        if row.get("status") == "active" and row.get("run_state") == "idle"
    ]
    return {
        "total": len(rows),
        "by_status": by_status,
        "by_run_state": by_run_state,
        "nearest_claimable_due": min(claimable) if claimable else None,
        "rows": rows,
    }


async def _pump(rounds: int = 300) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


# Kernel fires every agenda --------------------------------------------------


class KernelFiresEveryAgendaTests(unittest.IsolatedAsyncioTestCase):
    """The six production agendas fire together under one real kernel."""

    async def test_all_six_agendas_fire_once_with_overdue_work(self) -> None:
        clock = _Clock()
        waiter = _VirtualWaiter(clock)
        kernel = ScheduleKernel(now_fn=clock, waiter=waiter)
        doubles = {name: _AgendaDouble(name, clock)
                   for name in PRODUCTION_AGENDAS if name != "research"}
        for name, agenda in doubles.items():
            agenda.seed_overdue(f"{name}-item")
            kernel.register(agenda)
        repo = _ResearchRepoDouble()
        handled: list[dict] = []

        async def handler(schedule: dict) -> dict:
            handled.append(schedule)
            return {"ok": True}

        _seed_schedule(repo, run_at=NOW - timedelta(minutes=5))
        kernel.register(ResearchScheduleAgenda(
            repo=repo, handler=handler, now_fn=clock))
        try:
            await kernel.start()
            await _pump()
            for name, agenda in doubles.items():
                self.assertEqual(agenda.runs, [f"{name}-item"], name)
            self.assertEqual(len(handled), 1)
            status = kernel.status()
            # The runbook tooling consumes status() as JSON.
            json.dumps(status)
            self.assertEqual(sorted(status["agendas"]), sorted(PRODUCTION_AGENDAS))
            for name in PRODUCTION_AGENDAS:
                self.assertEqual(status["agendas"][name]["recovered"], 0, name)
                self.assertIsNone(status["agendas"][name]["last_error"], name)
            waiter.assert_no_spin()
        finally:
            await kernel.stop()

    async def test_slow_agenda_does_not_starve_the_other_five(self) -> None:
        clock = _Clock()
        waiter = _VirtualWaiter(clock)
        kernel = ScheduleKernel(now_fn=clock, waiter=waiter)
        doubles = {name: _AgendaDouble(name, clock)
                   for name in PRODUCTION_AGENDAS if name != "research"}
        for name, agenda in doubles.items():
            agenda.seed_overdue(f"{name}-item")
            kernel.register(agenda)
        repo = _ResearchRepoDouble()
        handled: list[dict] = []

        async def handler(schedule: dict) -> dict:
            handled.append(schedule)
            return {"ok": True}

        _seed_schedule(repo, run_at=NOW - timedelta(minutes=5))
        kernel.register(ResearchScheduleAgenda(
            repo=repo, handler=handler, now_fn=clock))
        gate = asyncio.Event()
        doubles["ceo"].gates["ceo-item"] = gate
        try:
            await kernel.start()
            await _pump()
            for name, agenda in doubles.items():
                if name != "ceo":
                    self.assertEqual(agenda.runs, [f"{name}-item"], name)
            self.assertEqual(len(handled), 1)
            self.assertEqual(doubles["ceo"].runs, ["ceo-item"])
            gate.set()
            await _pump()
            row = doubles["ceo"].store["ceo-item"]
            self.assertEqual(row["state"], "done")
            waiter.assert_no_spin()
        finally:
            await kernel.stop()

    async def test_restart_recovers_other_boot_claims_on_every_agenda(self) -> None:
        clock = _Clock()
        waiter = _VirtualWaiter(clock)
        kernel = ScheduleKernel(now_fn=clock, waiter=waiter)
        agenda = _AgendaDouble("objectives-recovery", clock)
        agenda.store["park-1"] = {"due": NOW - timedelta(minutes=1),
                                  "state": "running", "boot_id": "boot-old"}
        kernel.register(agenda)
        repo = _ResearchRepoDouble()
        doc = _seed_schedule(repo, run_at=NOW - timedelta(hours=1))
        doc["run_state"] = "running"
        doc["lease_owner"] = "dead-coordinator"
        doc["lease_expires_at"] = NOW + timedelta(seconds=115)
        doc["claimed_boot_id"] = "boot-old"
        doc["scheduled_for"] = doc["next_run_at"]
        handled: list[dict] = []

        async def handler(schedule: dict) -> dict:
            handled.append(schedule)
            return {"ok": True}

        kernel.register(ResearchScheduleAgenda(
            repo=repo, handler=handler, now_fn=clock))
        try:
            await kernel.start()
            await _pump()
            # One catch-up each, never a burst, never a leftover.
            self.assertEqual(agenda.runs, ["park-1"])
            self.assertEqual(len(handled), 1)
            self.assertTrue(handled[0]["pending_reconcile"])
            status = kernel.status()
            self.assertEqual(
                status["agendas"]["objectives-recovery"]["recovered"], 1)
            self.assertEqual(status["agendas"]["research"]["recovered"], 1)
            for row in repo.schedules.values():
                self.assertNotEqual(
                    (row["run_state"], row.get("claimed_boot_id")),
                    ("running", "boot-old"))
            waiter.assert_no_spin()
        finally:
            await kernel.stop()


# Research inventory for the runbook -----------------------------------------


class ResearchInventoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_inventory_lists_every_schedule_with_counts_and_nearest_due(self) -> None:
        repo = _ResearchRepoDouble()
        clock = _Clock()
        overdue = _seed_schedule(repo, run_at=NOW - timedelta(minutes=5))
        future = _seed_schedule(repo, run_at=NOW + timedelta(hours=1))
        stuck = _seed_schedule(repo, run_at=NOW - timedelta(hours=1))
        stuck["run_state"] = "running"
        stuck["lease_owner"] = "dead-coordinator"
        stuck["lease_expires_at"] = NOW + timedelta(seconds=115)
        stuck["claimed_boot_id"] = "boot-old"
        stuck["scheduled_for"] = stuck["next_run_at"]
        paused = _seed_schedule(repo, run_at=NOW + timedelta(hours=2))
        paused["status"] = "paused"
        repo.schedules[paused["schedule_id"]] = paused
        expired = _seed_schedule(
            repo, run_at=NOW + timedelta(hours=3),
            expires_at=NOW - timedelta(minutes=1))
        handled: list[dict] = []

        async def handler(schedule: dict) -> dict:
            handled.append(schedule)
            return {"ok": True}

        agenda = ResearchScheduleAgenda(repo=repo, handler=handler, now_fn=clock)
        before = await _inventory(repo)
        self.assertEqual(before["total"], 5)
        self.assertEqual(before["by_status"].get("active"), 4)
        self.assertEqual(before["by_run_state"].get("running"), 1)
        # Sorted by next_run_at: the stuck catch-up sorts first.
        self.assertEqual(before["rows"][0]["schedule_id"], stuck["schedule_id"])
        # The agenda due matches the inventory nearest claimable due.
        await agenda.recover_at_boot("boot-new")
        self.assertEqual(await agenda.next_due(), before["nearest_claimable_due"])
        self.assertEqual(_aware(overdue["next_run_at"]), NOW - timedelta(minutes=5))
        after = await _inventory(repo)
        # Post-restart verification: nothing running from another boot,
        # the stuck row waits for its single catch-up, the expired row left.
        self.assertEqual(after["by_run_state"].get("running", 0), 0)
        self.assertEqual(after["by_status"].get("expired"), 1)
        self.assertEqual(
            (await repo.get_research_schedule(stuck["schedule_id"]))["pending_reconcile"],
            True)
        self.assertEqual(
            [row["schedule_id"] for row in await repo.list_research_schedules(
                statuses=["active"], limit=100)],
            [overdue["schedule_id"], stuck["schedule_id"], future["schedule_id"]])
        self.assertEqual(handled, [])


# Free-router freshness: fresh publish or fail-closed --------------------------


@pytest.fixture()
def isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    return tmp_path


def _dep(deployment_id, provider="openrouter", observed_at=None, **overrides):
    base = {
        "deployment_id": deployment_id,
        "provider": provider,
        "route_type": "external_free",
        "allowed_client": "configured_opencode_or_gateway",
        "provider_id": provider,
        "model_id": "m",
        "gateway_model_id": "m:free",
        "free_offered": True,
        "free_verified": True,
        "healthy": True,
        "input_price_usd": 0.0,
        "output_price_usd": 0.0,
        "approved_confidentiality": [Confidentiality.PUBLIC],
        "source": "synthetic",
        "observed_at": observed_at,
    }
    base.update(overrides)
    return Deployment(**base)


def _catalog_entry(canonical, *deployments):
    return CatalogEntry(
        family_id="example",
        canonical_model_id=canonical,
        display_name=canonical,
        capabilities=Capabilities(),
        deployments=list(deployments),
    )


def _catalog(*entries):
    return CatalogDocument(
        generated_at=NOW, generator="synthetic-test", entries=list(entries))


def _fresh_terms():
    today = datetime.now(timezone.utc).date().isoformat()
    terms = [
        router_terms.ProviderTerms(
            provider=provider,
            free_tier=True,
            requires_payment_method=False,
            one_time_credit_only=False,
            data_policy="unknown",
            retention="unknown",
            confidentiality_allowed=["public"],
            source="https://example.test/console",
            verified_at=today,
            basis="synthetic test record",
        )
        for provider in router_sources.PROVIDERS
    ]
    free_list = router_terms.OpenCodeFreeList(
        source="https://example.test/models",
        verified_at=today,
        basis="synthetic",
        model_ids=["alpha-free"],
    )
    return router_terms.TermsFile(terms=terms, opencode_free_models=free_list)


def _failing_get(url, headers):
    raise urllib.error.HTTPError(
        url, 500, "HTTP 500", Message(), None)


def test_staleness_tolerates_mixed_naive_and_aware_observations():
    """One naive row next to an aware row must not crash freshness.

    Persisted catalogs may carry naive ISO timestamps next to aware
    ones; ``free-router sources`` reads them through this path, so a
    TypeError here blinds the freshness check itself.
    """
    now = datetime.now(timezone.utc)
    naive_fresh = (now - timedelta(minutes=10)).replace(tzinfo=None)
    catalog = _catalog(
        _catalog_entry(
            "example/mixed",
            _dep("openrouter/example/mixed:free", observed_at=naive_fresh),
            _dep("openrouter/example/mixed-b:free",
                 observed_at=now - timedelta(hours=12)),
        ),
        _catalog_entry(
            "example/mixed-old",
            _dep("groq/old", provider="groq", gateway_model_id="old",
                 observed_at=(now - timedelta(hours=12)).replace(tzinfo=None)),
            _dep("groq/new", provider="groq", gateway_model_id="new",
                 observed_at=now - timedelta(minutes=5)),
        ),
    )
    report = {row.provider: row for row in router_refresh.source_staleness(catalog, now=now)}
    assert report["openrouter"].fresh is True
    assert report["openrouter"].verified == 2
    assert report["groq"].fresh is True
    assert report["groq"].verified == 2


def test_staleness_ttl_boundary_is_inclusive():
    ttl = router_sources.SOURCE_TTLS["openrouter"]
    now = datetime.now(timezone.utc)
    catalog = _catalog(
        _catalog_entry(
            "example/edge",
            _dep("openrouter/example/edge:free", observed_at=now - ttl),
        ),
        _catalog_entry(
            "example/over",
            _dep("groq/over", provider="groq", gateway_model_id="over",
                 observed_at=now - ttl - timedelta(seconds=1)),
        ),
    )
    report = {row.provider: row for row in router_refresh.source_staleness(catalog, now=now)}
    assert report["openrouter"].fresh is True
    assert report["groq"].fresh is False
    assert report["nvidia"].entries == 0
    assert report["nvidia"].fresh is False


def test_update_providers_with_no_usable_source_fails_closed(isolated_home, tmp_path):
    config = tmp_path / "config"
    state = tmp_path / "state"
    config.mkdir()
    publish_catalog(
        _catalog(_catalog_entry(
            "example/alpha",
            _dep("openrouter/example/alpha:free", observed_at=NOW))),
        config)
    before = (config / "catalog.json").read_bytes()
    history_before = sorted((config / "history").glob("catalog-*.json"))
    policy = RouterPolicy()
    with pytest.raises(router_refresh.RefreshError, match="no providers"):
        router_refresh.update_providers(
            config, providers=[], policy=policy,
            terms=_fresh_terms(), get=_failing_get)
    with pytest.raises(router_refresh.RefreshError, match="unsupported provider"):
        router_refresh.update_providers(
            config, providers=["nope"], policy=policy,
            terms=_fresh_terms(), get=_failing_get)
    assert (config / "catalog.json").read_bytes() == before
    assert sorted((config / "history").glob("catalog-*.json")) == history_before
    code, detail = router_refresh.run_update(
        "providers", config, state,
        update=lambda: router_refresh.update_providers(
            config, providers=["openrouter"], policy=policy,
            terms=_fresh_terms(), get=_failing_get))
    assert code == 1
    assert "previous snapshot kept" in detail
    assert "FAIL" in (state / "updater.log").read_text(encoding="utf-8")
    assert (config / "catalog.json").read_bytes() == before


def test_mark_stale_without_catalog_fails_closed_without_writing(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    with pytest.raises(PublishError):
        mark_catalog_stale(config, "source unreachable")
    assert not (config / "catalog.json").exists()
    assert not (config / "history").exists()


def test_run_update_rejects_unknown_kind_without_side_effects(tmp_path):
    config = tmp_path / "config"
    state = tmp_path / "state"
    code, detail = router_refresh.run_update("wat", config, state)
    assert code == 2
    assert "wat" in detail
    assert not config.exists()
    assert not state.exists()


# Cron idempotence --------------------------------------------------------------


def test_cron_reinstall_with_changed_paths_replaces_without_duplicating():
    original = "0 1 * * * other-job\n"
    block_a = router_schedule.render_crontab_block("/venv/a/python", "/repo/a/cli.py", "/s")
    block_b = router_schedule.render_crontab_block("/venv/b/python", "/repo/b/cli.py", "/s")
    installed = router_schedule.install_block(original, block_a)
    assert installed.count(router_schedule.CRON_MARK_BEGIN) == 1
    reinstalled = router_schedule.install_block(installed, block_b)
    assert reinstalled.count(router_schedule.CRON_MARK_BEGIN) == 1
    assert reinstalled.count(router_schedule.CRON_MARK_END) == 1
    assert "/venv/b/python" in reinstalled and "/venv/a/python" not in reinstalled
    assert "other-job" in reinstalled
    assert router_schedule.install_block(reinstalled, block_b) == reinstalled
    assert router_schedule.remove_block(reinstalled) == original
    assert router_schedule.remove_block(original) == original


def test_cron_block_carries_both_spec_times_on_one_log(tmp_path):
    block = router_schedule.render_crontab_block("py", "cli.py", str(tmp_path))
    jobs = [line for line in block.splitlines()
            if line and not line.startswith("#")]
    assert len(jobs) == 2
    benchmarks = [job for job in jobs if "update --benchmarks" in job]
    providers = [job for job in jobs if "update --providers" in job]
    assert len(benchmarks) == 1 and len(providers) == 1
    assert benchmarks[0].startswith("15 2 * * * ")
    assert providers[0].startswith("20 */6 * * * ")
    assert benchmarks[0].rsplit(">>", 1)[1] == providers[0].rsplit(">>", 1)[1]
    assert "updater.log" in benchmarks[0]
    assert all("flock" not in job for job in jobs)
    assert block.startswith(router_schedule.CRON_MARK_BEGIN)
    assert block.rstrip("\n").endswith(router_schedule.CRON_MARK_END)


def test_schedule_main_install_round_trip_with_doubled_crontab(capsys, monkeypatch):
    cell = {"text": "0 1 * * * other-job\n"}
    monkeypatch.setattr(
        router_schedule, "current_crontab", lambda: cell["text"])
    monkeypatch.setattr(
        router_schedule, "save_crontab", lambda text: cell.update(text=text))
    argv = ["--install", "--python", "py", "--cli", "cli", "--state-dir", "/s"]
    assert router_schedule.main(argv) == 0
    assert "installed" in capsys.readouterr().out
    once = cell["text"]
    assert once.count(router_schedule.CRON_MARK_BEGIN) == 1
    assert "other-job" in once
    assert router_schedule.main(argv) == 0
    assert cell["text"] == once
    assert router_schedule.main(["--uninstall"]) == 0
    assert "removed" in capsys.readouterr().out
    assert cell["text"] == "0 1 * * * other-job\n"
    assert router_schedule.main(["--uninstall"]) == 0
    assert "nothing to remove" in capsys.readouterr().out
    assert router_schedule.main(
        ["--python", "py", "--cli", "cli", "--state-dir", "/s"]) == 0
    assert "dry-run" in capsys.readouterr().out
    assert cell["text"] == "0 1 * * * other-job\n"
