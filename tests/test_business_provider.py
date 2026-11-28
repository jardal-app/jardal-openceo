import asyncio
import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from business.errors import BusinessDependencyBlockedError, BusinessPermissionError, BusinessUnavailable, BusinessValidationError
from business.http import JardalERPClient
from business.links import business_link
from business.provider import build_business_work
from business.work import JardalERPWork, task_view
from business.webhooks import require_erp_webhook
from business.migration import backfill_business_links
from objectives.engine import erp_group_name
from objectives.missions import _erp_group_name
from task_service import TaskService


def settings(**changes):
    return SimpleNamespace(BUSINESS_PROVIDER="jardal_erp", JARDAL_ERP_URL="http://127.0.0.1:31874",
        JARDAL_ERP_SERVICE_TOKEN="synthetic-service-token", JARDAL_ERP_WORKSPACE_ID="synthetic-workspace",
        JARDAL_ERP_TIMEOUT_SECONDS=1, JARDAL_ERP_CONNECT_TIMEOUT_SECONDS=1, **changes)


ROW = {"id": "00000000-0000-0000-0000-000000000001", "businessReference": "TASK-2026-99999",
       "title": "Synthetic integration", "projectKey": "contract-test", "status": "Open", "kind": "task",
       "version": 1, "execution": {"ref": "api:synthetic-integration", "autorun": False}}


def test_timeout_after_effect_reuses_same_operation_and_preserves_execution_boundary():
    async def run():
        requests = []

        def handle(request):
            requests.append(request)
            if len(requests) == 1:
                raise httpx.ReadTimeout("synthetic timeout after commit", request=request)
            return httpx.Response(200, json={"task": ROW, "duplicate": True})

        client = JardalERPClient(settings(), transport=httpx.MockTransport(handle))
        try:
            result = await JardalERPWork(settings(), client=client).create_ticket(ref="api:synthetic-integration", title=ROW["title"], project_key="contract-test")
        finally:
            await client.aclose()
        assert result["duplicate"] is True
        assert result["task"]["name"] == "TASK-2026-99999"
        assert len(requests) == 2
        assert requests[0].content == requests[1].content
        assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"] == "api:synthetic-integration"
        assert b'"autorun":false' in requests[0].content
        assert requests[0].url.path == "/api/v1/tasks"
    asyncio.run(run())


@pytest.mark.parametrize("status,code,error", [(401, "UNAUTHORIZED", BusinessPermissionError), (403, "FORBIDDEN", BusinessPermissionError),
    (409, "IDEMPOTENCY_CONFLICT", BusinessValidationError), (409, "DEPENDENCY_OPEN", BusinessDependencyBlockedError),
    (422, "INVALID_TRANSITION", BusinessValidationError)])
def test_rejection_is_not_retried_or_converted_to_pending(status, code, error):
    async def run():
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(status, json={"code": code, "message": "untrusted private details"})
        client = JardalERPClient(settings(), transport=httpx.MockTransport(handle))
        try:
            with pytest.raises(error) as caught:
                await client.request("POST", "/api/v1/tasks", body={}, key="synthetic")
            assert len(requests) == 1
            assert "private details" not in str(caught.value)
        finally:
            await client.aclose()
    asyncio.run(run())


def test_unavailable_does_not_fall_back_to_another_business_provider():
    async def run():
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(503, json={"code": "UNAVAILABLE"})
        client = JardalERPClient(settings(), transport=httpx.MockTransport(handle))
        try:
            with pytest.raises(BusinessUnavailable):
                await JardalERPWork(settings(), client=client).create_ticket(ref="api:test", title="Synthetic", project_key="contract-test")
            assert len(requests) == 3
        finally:
            await client.aclose()
    asyncio.run(run())


def test_missing_configuration_and_unknown_provider_fail_closed():
    value = settings()
    value.BUSINESS_PROVIDER = "mongo"
    with pytest.raises(ValueError):
        build_business_work(value)
    value.BUSINESS_PROVIDER = "erpnext"
    with pytest.raises(ValueError):
        build_business_work(value)
    value.BUSINESS_PROVIDER = "jardal_erp"
    value.JARDAL_ERP_SERVICE_TOKEN = ""
    with pytest.raises(ValueError):
        build_business_work(value)


def test_canonical_link_wins_and_objectives_and_missions_read_it():
    from ceo.service import CEOService
    from dispatcher import _business_link_pending
    from horizon.cockpit import erp_mirror_name
    from orchestration.role_muse import badge_ticket_for_task
    from pilot_report import _ticket_row
    task = {"params": {"_mirrors": {"business": {"provider": "jardal_erp", "name": "TASK-2026-99999"},
                                     "erpnext": {"name": "TASK-2026-00001"}}}}
    assert business_link(task)["name"] == "TASK-2026-99999"
    assert erp_group_name(task) == _erp_group_name(task) == "TASK-2026-99999"
    assert business_link({"params": {"_mirrors": {"erpnext": {"name": "legacy"}}}})["name"] == "legacy"
    assert CEOService._erp_name(task) == erp_mirror_name(task) == badge_ticket_for_task(task) == "TASK-2026-99999"
    assert _ticket_row(task)["ref"] == "TASK-2026-99999"
    task["params"]["_mirrors"]["business"] = {"provider": "jardal_erp", "ref": "api:synthetic", "pending": True}
    assert _business_link_pending(task)


def test_link_update_preserves_legacy_record_without_mutating_input():
    service = TaskService.__new__(TaskService)
    service._business = SimpleNamespace(provider="jardal_erp")
    params = {"_mirrors": {"erpnext": {"name": "TASK-2026-00001"}}}
    merged = service._merge_jardal_erp_mirror_params(params, {"name": "TASK-2026-99999", "pending": False})
    assert params == {"_mirrors": {"erpnext": {"name": "TASK-2026-00001"}}}
    assert merged["_mirrors"]["business"]["provider"] == "jardal_erp"
    assert merged["_mirrors"]["erpnext"]["name"] == "TASK-2026-00001"


def test_retry_after_core_crash_recovers_original_execution_identity():
    async def run():
        registration = None
        def handle(request):
            nonlocal registration
            if request.method == "POST":
                body = json.loads(request.content)
                if registration is None:
                    registration = body
                    return httpx.Response(200, json={"task": {**ROW, "execution": body["execution"], "registration": body}})
                return httpx.Response(409, json={"code": "IDEMPOTENCY_CONFLICT"})
            return httpx.Response(200, json={"task": {**ROW, "execution": registration["execution"], "registration": registration}})
        client = JardalERPClient(settings(), transport=httpx.MockTransport(handle))
        work = JardalERPWork(settings(), client=client)
        try:
            kwargs = dict(ref="api:synthetic", title="Synthetic integration", project_key="contract-test", task_id="original", ticket_number=1)
            await work.create_ticket(**kwargs)
            recovered = await work.create_ticket(**{**kwargs, "task_id": "new-after-crash", "ticket_number": 2})
            assert recovered["recovered"]
            assert recovered["task"]["openceo_task_id"] == "original"
            assert recovered["task"]["openceo_ticket_number"] == 1
            with pytest.raises(BusinessValidationError):
                await work.create_ticket(**{**kwargs, "title": "Unrelated work"})
        finally:
            await client.aclose()
    asyncio.run(run())


def test_protocol_disconnect_retries_without_changing_operation_identity():
    async def run():
        calls = []
        def handle(request):
            calls.append(request.headers["Idempotency-Key"])
            raise httpx.RemoteProtocolError("synthetic disconnect", request=request)
        client = JardalERPClient(settings(), transport=httpx.MockTransport(handle))
        try:
            with pytest.raises(BusinessUnavailable):
                await client.request("POST", "/api/v1/tasks", body={}, key="unchanged")
            assert calls == ["unchanged"] * 3
        finally:
            await client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("status,extra,target", [
    ("completed", {"last_response_summary": "Synthetic checks passed", "qa_review_required": False}, "Completed"),
    ("completed", {"qa_review_required": True, "qa_review_state": "pending"}, "Pending Review"),
    ("waiting", {"phase": "qa_review", "waiting_reason": "phase:qa_review"}, "Pending Review"),
])
def test_real_status_worker_supplies_erp_transition_evidence(status, extra, target):
    async def run():
        bodies = []
        def handle(request):
            if request.method == "GET":
                return httpx.Response(200, json={"task": {**ROW, "status": "Working"}})
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"task": {**ROW, "status": target, "version": 2}})
        client = JardalERPClient(settings(), transport=httpx.MockTransport(handle))
        service = TaskService.__new__(TaskService)
        service._business = JardalERPWork(settings(), client=client)
        service._settings = SimpleNamespace(JARDAL_ERP_SITE_TIMEZONE="UTC")
        task = {"task_id": "synthetic", "status": status, "params": {"_mirrors": {"business": {"provider": "jardal_erp", "name": ROW["businessReference"]}}}, **extra}
        service._repo = SimpleNamespace(get_task=AsyncMock(return_value=task), patch_task=AsyncMock())
        service._enqueue_visibility = lambda *args: None
        try:
            await service._push_status({"task_id": "synthetic", "status": status, "name": ROW["businessReference"]})
            assert bodies[0]["toStatus"] == target
            assert bodies[0].get("evidence") if target == "Completed" else bodies[0].get("humanAction")
            written = service._repo.patch_task.call_args.args[1]["params"]["_mirrors"]["business"]
            assert written["status_pushed"] == status
        finally:
            await client.aclose()
    asyncio.run(run())


def test_automatic_transition_rereads_after_concurrent_date_update():
    async def run():
        writes = []
        def handle(request):
            if request.method == "GET":
                return httpx.Response(200, json={"task": {**ROW, "version": 1 + len(writes), "status": "Working"}})
            writes.append(json.loads(request.content))
            if len(writes) == 1:
                return httpx.Response(409, json={"code": "VERSION_CONFLICT"})
            return httpx.Response(200, json={"task": {**ROW, "status": "Completed", "version": 3}})
        client = JardalERPClient(settings(), transport=httpx.MockTransport(handle))
        try:
            result = await JardalERPWork(settings(), client=client).update_status(ROW["businessReference"], "completed", task={"task_id": "synthetic", "qa_review_required": False})
            assert result["ticket"]["status"] == "Completed"
            assert [body["version"] for body in writes] == [1, 2]
        finally:
            await client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("status", ["queued", "cancelled"])
def test_worker_rejects_legacy_authority_for_every_execution_status(status):
    async def run():
        service = TaskService.__new__(TaskService)
        service._business = SimpleNamespace(provider="jardal_erp", is_enabled=True, update_status=AsyncMock())
        service._repo = SimpleNamespace(get_task=AsyncMock(return_value={"params": {"_mirrors": {"erpnext": {"name": ROW["businessReference"]}}}}))
        with pytest.raises(BusinessValidationError):
            await service._push_status({"task_id": "legacy", "status": status, "name": ROW["businessReference"]})
        service._business.update_status.assert_not_awaited()
    asyncio.run(run())


def test_pending_registration_replays_original_request_if_no_effect_happened():
    async def run():
        request = {"ref": "api:synthetic", "title": "Synthetic", "project_key": "contract-test", "task_id": "original"}
        task = {"task_id": "original", "status": "queued", "params": {"_mirrors": {"business": {"provider": "jardal_erp", "name": None, "ref": "api:synthetic", "pending": True, "registration": request}}}}
        service = TaskService.__new__(TaskService)
        service._business = SimpleNamespace(provider="jardal_erp", is_enabled=True, find_by_ref=AsyncMock(return_value=None),
            create_ticket=AsyncMock(return_value={"task": {"name": ROW["businessReference"], "openceo_task_id": "original"}}))
        service._repo = SimpleNamespace(patch_task=AsyncMock())
        service._wake_dispatcher = lambda: None
        await service._enqueue_jardal_erp_registration(task)
        service._business.create_ticket.assert_awaited_once_with(**request)
        patch = service._repo.patch_task.call_args.args[1]
        assert patch["params"]["_mirrors"]["business"]["pending"] is False
    asyncio.run(run())


def test_directed_backfill_verifies_mapping_and_keeps_old_link():
    async def run():
        task = {"task_id": "original", "project": "contract-test", "params": {"_mirrors": {"erpnext": {"name": ROW["businessReference"], "ref": "api:synthetic"}}}}
        async def patch(task_id, changes):
            assert task_id == "original"
            task.update(changes)
        repo = SimpleNamespace(get_task=AsyncMock(side_effect=lambda _: copy.deepcopy(task)), patch_task=patch)
        adapter = SimpleNamespace(provider="jardal_erp", resolve_task=AsyncMock(return_value={"name": ROW["businessReference"], "project": "contract-test", "openceo_task_id": "original", "business_ticket_id": ROW["id"]}))
        assert await backfill_business_links(repo, adapter, ["original"]) == {"changed": 1}
        assert await backfill_business_links(repo, adapter, ["original"]) == {"changed": 0}
        assert task["params"]["_mirrors"]["erpnext"]["name"] == ROW["businessReference"]
        with pytest.raises(BusinessValidationError):
            task["params"]["horizon_scope"] = "personal"
            await backfill_business_links(repo, adapter, ["original"])
    asyncio.run(run())


def test_history_uses_actual_dates_and_retains_original_plan():
    row = {**ROW, "status": "Completed", "actualStart": "2026-10-15T13:00:00Z", "actualEnd": "2026-10-15T14:00:00Z",
           "plannedStart": "2026-10-16T13:00:00Z", "plannedEnd": "2026-10-20T22:00:00Z"}
    view = task_view(row, zone=ZoneInfo("America/Caracas"))
    assert view["exp_start_date"] == "2026-10-15 09:00:00"
    assert view["exp_end_date"] == "2026-10-15 10:00:00"
    assert view["completed_on"] == "2026-10-15"
    assert view["plannedEnd"] == "2026-10-20T22:00:00Z"
    view = task_view({**row, "actualStart": None, "actualEnd": None})
    assert view["exp_start_date"] is None and view["exp_end_date"] is None


def test_erp_webhook_accepts_only_jardal_erp_provider():
    from fastapi import FastAPI, Header
    async def run():
        app = FastAPI()
        context = SimpleNamespace(provider="jardal_erp", writes=0)
        @app.post('/api/integrations/jardal_erp/task')
        async def receive(x_openceo_secret: str | None = Header(default=None)):
            require_erp_webhook(SimpleNamespace(JARDAL_ERP_WEBHOOK_SECRET="synthetic"), context.provider, x_openceo_secret)
            context.writes += 1
            return {"ok": True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = {"X-OpenCEO-Secret": "synthetic"}
            assert (await client.post('/api/integrations/jardal_erp/task', headers=headers)).status_code == 200
            context.provider = "mongo"
            assert (await client.post('/api/integrations/jardal_erp/task', headers=headers)).status_code == 409
            assert context.writes == 1
    asyncio.run(run())


def test_business_status_callback_rejects_legacy_events_before_lookup_or_visibility():
    async def run():
        service = TaskService.__new__(TaskService)
        service._business = SimpleNamespace(provider="jardal_erp")
        service.find_task_for_business_ref = AsyncMock()
        result = await service.apply_business_status(task_id="original", business_status="Cancelled", business_name=ROW["businessReference"])
        assert result["status"] == "authority_mismatch"
        service.find_task_for_business_ref.assert_not_awaited()
    asyncio.run(run())


def test_visibility_does_not_repair_unknown_actual_dates_with_planned_writes():
    async def run():
        row = {**ROW, "status": "Completed", "actualStart": None, "actualEnd": None,
               "createdAt": "2026-10-15T12:00:00Z", "plannedStart": "2026-10-16T13:00:00Z"}
        view = task_view(row)
        service = TaskService.__new__(TaskService)
        adapter = SimpleNamespace(legacy_date_repairs=False, update_work_dates=AsyncMock())
        for _ in range(2):
            assert not await service._ensure_own_dates(adapter, view, None, "UTC", datetime.now(timezone.utc), "synthetic")
        adapter.update_work_dates.assert_not_awaited()
        assert view["plannedStart"] == "2026-10-16T13:00:00Z" and view["actualStart"] is None
    asyncio.run(run())


def test_group_rollup_compares_plans_and_does_not_rewrite_from_actual_dates():
    async def run():
        work = JardalERPWork.__new__(JardalERPWork)
        work._zone = ZoneInfo("UTC")
        plan = {"plannedStart": "2026-10-16T13:00:00Z", "plannedEnd": "2026-10-20T22:00:00Z"}
        group = work._view({**ROW, **plan, "kind": "epic", "status": "Working", "actualStart": "2026-10-15T13:00:00Z", "progressPercent": 33.33})
        children = [work._view({**ROW, **plan, "status": status, "actualStart": "2026-10-15T13:00:00Z", "actualEnd": "2026-10-15T14:00:00Z"}) for status in ("Completed", "Open", "Open")]
        adapter = SimpleNamespace(resolve_task=AsyncMock(return_value=group), list_children=AsyncMock(return_value=children),
            rollup_view=work.rollup_view, update_group_rollup=AsyncMock())
        service = TaskService.__new__(TaskService)
        service.find_task_for_business_ref = AsyncMock(return_value=None)
        for _ in range(2):
            assert await service._rollup_single(adapter, ROW["businessReference"]) == (False, None)
        adapter.update_group_rollup.assert_not_awaited()
    asyncio.run(run())


def _cascade_task(task_id, name, status, project="contract-test", pending=None, pushed=None):
    mirror = {"provider": "jardal_erp", "name": name}
    if pending is not None:
        mirror["pending_status"] = pending
    if pushed is not None:
        mirror["status_pushed"] = pushed
    return {"task_id": task_id, "status": status, "project": project,
            "qa_review_required": False, "params": {"_mirrors": {"business": mirror}}}


class _CascadeRepo:
    def __init__(self, tasks):
        self._tasks = {task["task_id"]: copy.deepcopy(task) for task in tasks}
        self.list_calls = []

    async def get_task(self, task_id):
        task = self._tasks.get(task_id)
        return copy.deepcopy(task) if task is not None else None

    async def patch_task(self, task_id, updates):
        task = self._tasks.setdefault(task_id, {"task_id": task_id})
        for key, value in (updates or {}).items():
            task[key] = copy.deepcopy(value)
        return copy.deepcopy(task)

    async def list_tasks_with_pending_status(self, project, limit=200):
        self.list_calls.append(project)
        found = []
        for task in self._tasks.values():
            if task.get("project") != project:
                continue
            mirrors = (task.get("params") or {}).get("_mirrors") or {}
            for key in ("business", "erpnext"):
                if str(((mirrors.get(key) or {}).get("pending_status")) or "").strip():
                    found.append(copy.deepcopy(task))
                    break
        return found[:limit]


class _CascadeAdapter:
    provider = "jardal_erp"
    is_enabled = True

    def __init__(self, business, child_name=None, parent_name=None):
        self.business = business
        self._child = child_name
        self._parent = parent_name
        self.puts = []
        self.transitions = []

    async def resolve_task(self, name):
        return {"name": name, "status": self.business.get(name, "Open"), "version": 1}

    async def transition_status(self, name, to_status, **kwargs):
        self.transitions.append((name, to_status))
        if self.business.get(name, "Open") == "Open" and to_status == "Completed":
            raise BusinessValidationError("Jardal ERP: INVALID_TRANSITION", status_code=422)
        self.business[name] = to_status
        return {"ok": True, "ticket": {"status": to_status}}

    async def update_status(self, name, opencero_status, task=None, work_dates=None):
        self.puts.append((name, opencero_status))
        status = str(opencero_status or "").lower()
        if status == "completed" and self.business.get(name, "Open") == "Open":
            raise BusinessDependencyBlockedError("Jardal ERP: DEPENDENCY_OPEN")
        if name == self._parent and self.business.get(self._child) != "Completed":
            raise BusinessDependencyBlockedError("Jardal ERP: DEPENDENCY_OPEN")
        target = {"completed": "Completed", "in_progress": "Working"}.get(status)
        if target is None:
            return None
        self.business[name] = target
        return {"ticket": {"status": target}}


class _BlindAdapter(_CascadeAdapter):
    async def resolve_task(self, name):
        raise BusinessValidationError("relectura imposible", status_code=500)


def _cascade_service(repo, adapter):
    service = TaskService.__new__(TaskService)
    service._business = adapter
    service._settings = SimpleNamespace(JARDAL_ERP_SITE_TIMEZONE="UTC")
    service._repo = repo
    service._jardal_erp_queue = asyncio.Queue()
    service._enqueue_visibility = lambda *args: None
    return service


async def _drain_push_queue(service, limit=10):
    for _ in range(limit):
        if service._jardal_erp_queue.empty():
            break
        await service._push_status(await service._jardal_erp_queue.get())


def test_completed_push_cascades_to_deferred_parent_without_restart():
    async def run():
        child_name, parent_name = "TASK-2026-00001", "TASK-2026-00002"
        business = {child_name: "Working", parent_name: "Working"}
        repo = _CascadeRepo([_cascade_task("child", child_name, "completed"),
                             _cascade_task("parent", parent_name, "completed")])
        service = _cascade_service(repo, _CascadeAdapter(business, child_name, parent_name))
        service._jardal_erp_queue.put_nowait({"task_id": "parent", "name": parent_name, "status": "completed"})
        service._jardal_erp_queue.put_nowait({"task_id": "child", "name": child_name, "status": "completed"})
        await _drain_push_queue(service)
        assert business == {child_name: "Completed", parent_name: "Completed"}
        assert service._business.puts.count((parent_name, "completed")) == 2
        mirror = (await repo.get_task("parent"))["params"]["_mirrors"]["business"]
        assert mirror["status_pushed"] == "completed" and not mirror.get("pending_status")
    asyncio.run(run())


def test_non_completed_push_does_not_scan_deferred():
    async def run():
        child_name, parent_name = "TASK-2026-00001", "TASK-2026-00002"
        repo = _CascadeRepo([_cascade_task("child", child_name, "in_progress"),
                             _cascade_task("parent", parent_name, "completed", pending="completed")])
        service = _cascade_service(repo, _CascadeAdapter({child_name: "Open"}, child_name, parent_name))
        await service._push_status({"task_id": "child", "name": child_name, "status": "in_progress"})
        assert repo.list_calls == []
        assert service._jardal_erp_queue.empty()
    asyncio.run(run())


def test_cascade_clears_unpushable_pending_without_http():
    async def run():
        child_name, parent_name = "TASK-2026-00001", "TASK-2026-00002"
        repo = _CascadeRepo([_cascade_task("child", child_name, "completed"),
                             _cascade_task("parent", parent_name, "failed", pending="completed")])
        adapter = _CascadeAdapter({child_name: "Working"}, child_name, parent_name)
        service = _cascade_service(repo, adapter)
        await service._push_status({"task_id": "child", "name": child_name, "status": "completed"})
        assert adapter.puts == [(child_name, "completed")]
        assert service._jardal_erp_queue.empty()
        mirror = (await repo.get_task("parent"))["params"]["_mirrors"]["business"]
        assert not mirror.get("pending_status")
    asyncio.run(run())


def test_cascade_skips_gracefully_without_project_or_repo_method():
    async def run():
        service = TaskService.__new__(TaskService)
        service._repo = SimpleNamespace()
        service._jardal_erp_queue = asyncio.Queue()
        assert await service._retry_deferred_after_push({"task_id": "x"}) == 0
        assert await service._retry_deferred_after_push({"task_id": "x", "project": "p"}) == 0
    asyncio.run(run())


def test_completed_push_steps_through_working_when_business_open():
    async def run():
        name = "TASK-2026-00001"
        business = {name: "Open"}
        adapter = _CascadeAdapter(business)
        repo = _CascadeRepo([_cascade_task("leaf", name, "completed", pushed="queued")])
        service = _cascade_service(repo, adapter)
        await service._push_status({"task_id": "leaf", "name": name, "status": "completed"})
        assert business[name] == "Completed"
        assert adapter.transitions == [(name, "Working")]
        assert adapter.puts.count((name, "completed")) == 2
        mirror = (await repo.get_task("leaf"))["params"]["_mirrors"]["business"]
        assert mirror["status_pushed"] == "completed" and not mirror.get("pending_status")
    asyncio.run(run())


def test_step_through_skipped_when_business_already_working():
    async def run():
        child_name, parent_name = "TASK-2026-00001", "TASK-2026-00002"
        business = {child_name: "Working", parent_name: "Working"}
        adapter = _CascadeAdapter(business, child_name, parent_name)
        repo = _CascadeRepo([_cascade_task("parent", parent_name, "completed")])
        service = _cascade_service(repo, adapter)
        await service._push_status({"task_id": "parent", "name": parent_name, "status": "completed"})
        assert adapter.transitions == []
        assert adapter.puts == [(parent_name, "completed")]
        mirror = (await repo.get_task("parent"))["params"]["_mirrors"]["business"]
        assert mirror["pending_status"] == "completed"
    asyncio.run(run())


def test_step_resolve_failure_falls_back_to_pending():
    async def run():
        name = "TASK-2026-00001"
        adapter = _BlindAdapter({name: "Open"})
        repo = _CascadeRepo([_cascade_task("leaf", name, "completed")])
        service = _cascade_service(repo, adapter)
        await service._push_status({"task_id": "leaf", "name": name, "status": "completed"})
        assert adapter.transitions == []
        mirror = (await repo.get_task("leaf"))["params"]["_mirrors"]["business"]
        assert mirror["pending_status"] == "completed"
    asyncio.run(run())
