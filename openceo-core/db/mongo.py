from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import BulkWriteError, DuplicateKeyError

from ceo.loop import MAX_PENDING_REASONS
from horizon.privacy import mirror_exclusion_filter
from objectives import recovery_policy as recovery_mod
from research.contracts import (
    TERMINAL_STATUSES,
    ResearchIdempotencyConflict,
    ResearchJobStatus,
    ResearchTransitionError,
    can_transition,
)
from settings import Settings
from state import (
    OPEN_TICKET_STATUSES,
    WAIT_QUOTA,
    WAIT_QUOTA_RESERVED,
    DevSessionStatus,
    TaskStatus,
    WorkflowRunStatus,
)

logger = logging.getLogger(__name__)

#: Markers written by :meth:`MongoRepository.mark_interrupted_tasks` on the
#: runs and tickets a restart killed. The boot orphan-lock pass matches on
#: them, so they must stay the single source of truth for both writers and
#: readers (#582).
_RESTART_RUN_FAILURE = "interrupted by service restart"
_RESTART_TASK_ERROR = "Service restart interrupted task execution"

#: Task statuses that end execution for good: their waiting Tier S runs
#: can never resume (TASK-2026-00162).
_TERMINAL_TASK_STATUSES = frozenset({
    TaskStatus.COMPLETED.value,
    TaskStatus.CANCELLED.value,
    TaskStatus.FAILED.value,
    TaskStatus.CONVERTED.value,
})


class MongoRepository:
    """Persistence layer for task and dev-session lifecycle state."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: AsyncIOMotorClient | None = None

    async def connect(self) -> None:
        self._client = AsyncIOMotorClient(self._settings.MONGODB_URL)
        await self.ensure_indexes()

    async def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    @property
    def db(self):
        if self._client is None:
            raise RuntimeError("MongoRepository not connected")
        return self._client[self._settings.MONGODB_DATABASE]

    @property
    def tasks(self):
        return self.db["tasks"]

    @property
    def dev_sessions(self):
        return self.db["dev_sessions"]

    @property
    def user_context(self):
        return self.db["user_context"]

    @property
    def agent_status(self):
        return self.db["agent_status"]

    @property
    def browser_tasks(self):
        return self.db["browser_tasks"]

    @property
    def task_reviews(self):
        return self.db["task_reviews"]

    @property
    def workflow_runs(self):
        return self.db["workflow_runs"]

    @property
    def tier_s_runs(self):
        return self.db["tier_s_runs"]

    @property
    def findings_inbox(self):
        return self.db["findings_inbox"]

    @property
    def erp_event_inbox(self):
        return self.db["erp_event_inbox"]

    @property
    def erp_event_outbox(self):
        return self.db["erp_event_outbox"]

    @property
    def erp_event_cursors(self):
        return self.db["erp_event_cursors"]

    @property
    def dev_objectives(self):
        return self.db["objectives"]

    @property
    def dev_missions(self):
        return self.db["missions"]

    @property
    def repo_locks(self):
        return self.db["repo_locks"]

    @property
    def dispatcher_backup(self):
        return self.db["dispatcher_backup"]

    @property
    def ceo_reviews(self):
        return self.db["ceo_reviews"]

    @property
    def ceo_review_trigger(self):
        return self.db["ceo_review_trigger"]

    @property
    def users(self):
        return self.db["users"]

    @property
    def groups(self):
        return self.db["groups"]

    @property
    def counters(self):
        return self.db["counters"]

    @property
    def projects(self):
        return self.db["projects"]

    @property
    def project_presets(self):
        return self.db["project_presets"]

    # ------------------------- Research (TASK-2026-00056) -------------------------
    # Colecciones propias del servicio research. Deliberadamente separadas de
    # ``tasks``: un job de research NO es un ticket de negocio y no pasa por el
    # observador de estado de Jardal ERP.

    @property
    def research_jobs(self):
        return self.db["research_jobs"]

    @property
    def research_budget_accounts(self):
        return self.db["research_budget_accounts"]

    @property
    def research_usage(self):
        return self.db["research_usage"]

    @property
    def research_subscriptions(self):
        return self.db["research_subscriptions"]

    @property
    def research_schedules(self):
        return self.db["research_schedules"]

    @property
    def research_sessions(self):
        return self.db["research_sessions"]

    @property
    def research_watch_events(self):
        return self.db["research_watch_events"]

    # ------------------------- Horizon (espacio personal) -------------------------
    # Cada documento lleva user_id y su indice. El aislamiento no depende del
    # nombre del proyecto: vive en el filtro por propietario y en el gate de
    # privacidad de ``horizon.privacy``.

    @property
    def horizon_profile(self):
        return self.db["horizon_profile"]

    @property
    def horizon_objectives(self):
        return self.db["horizon_objectives"]

    @property
    def horizon_captures(self):
        return self.db["horizon_captures"]

    @property
    def horizon_actions(self):
        return self.db["horizon_actions"]

    @property
    def horizon_events(self):
        return self.db["horizon_events"]

    @property
    def horizon_plans(self):
        return self.db["horizon_plans"]

    @property
    def horizon_triggers(self):
        return self.db["horizon_triggers"]

    async def ensure_indexes(self) -> None:
        await self.tasks.create_index([("task_id", ASCENDING)], unique=True)
        await self.tasks.create_index([("status", ASCENDING), ("resume_at", ASCENDING)])
        await self.tasks.create_index([("project", ASCENDING), ("created_at", DESCENDING)])
        await self.tasks.create_index(
            [("project", ASCENDING), ("workflow_key", ASCENDING), ("created_at", DESCENDING)],
            name="idx_project_workflow_key",
        )
        await self.tasks.create_index(
            [("phase", ASCENDING), ("status", ASCENDING), ("updated_at", DESCENDING)],
            name="idx_phase_status_updated",
        )
        await self.tasks.create_index(
            [("source", ASCENDING), ("source_id", ASCENDING)],
            unique=True,
            partialFilterExpression={"source_id": {"$gt": ""}},
        )
        # Index for mirror reconciliation queries
        await self.tasks.create_index(
            [("post_actions_executed", ASCENDING), ("source", ASCENDING), ("created_at", ASCENDING)],
            name="idx_mirror_pending",
        )
        # Unique ticket number (partial so existing nulls don't break)
        await self.tasks.create_index(
            [("ticket_number", ASCENDING)],
            unique=True,
            partialFilterExpression={"ticket_number": {"$exists": True}},
        )
        # Multikey index for user visibility across all roles
        await self.tasks.create_index([("involved_user_ids", ASCENDING)])
        # DeadlineWatch (TASK-2026-00383, §13.5): hung attempts. The
        # resume side reuses the (status, resume_at) index above.
        await self.tasks.create_index(
            [("status", ASCENDING), ("attempt_deadline_at", ASCENDING)],
            name="idx_deadline_attempt",
        )
        # QA review queries
        await self.tasks.create_index(
            [("qa_review_required", ASCENDING), ("qa_review_state", ASCENDING), ("updated_at", DESCENDING)],
            name="idx_qa_review_pending",
        )

        await self.dev_sessions.create_index([("session_id", ASCENDING)], unique=True)
        await self.dev_sessions.create_index([("project", ASCENDING), ("created_at", DESCENDING)])
        await self.dev_sessions.create_index([("project", ASCENDING), ("status", ASCENDING), ("created_at", ASCENDING)])
        await self.dev_sessions.create_index([("user_id", ASCENDING), ("created_at", DESCENDING)])

        await self.user_context.create_index([("user_id", ASCENDING)], unique=True)

        await self.agent_status.create_index([("updated_at", ASCENDING)])
        await self.browser_tasks.create_index([("task_id", ASCENDING)], unique=True)
        await self.browser_tasks.create_index([("status", ASCENDING), ("created_at", ASCENDING)])
        await self.task_reviews.create_index([("review_id", ASCENDING)], unique=True)
        await self.task_reviews.create_index([("task_id", ASCENDING), ("created_at", DESCENDING)])
        await self.task_reviews.create_index([("project", ASCENDING), ("created_at", DESCENDING)])

        await self.workflow_runs.create_index([("run_id", ASCENDING)], unique=True)
        await self.workflow_runs.create_index([("task_id", ASCENDING), ("created_at", DESCENDING)])
        await self.workflow_runs.create_index([("workflow", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)])
        await self.workflow_runs.create_index([("status", ASCENDING), ("updated_at", DESCENDING)])

        await self.tier_s_runs.create_index([("run_id", ASCENDING)], unique=True)
        await self.tier_s_runs.create_index([("task_id", ASCENDING), ("updated_at", DESCENDING)])
        await self.tier_s_runs.create_index([("owner_id", ASCENDING), ("updated_at", DESCENDING)])
        await self.findings_inbox.create_index([("project", ASCENDING), ("status", ASCENDING)])
        await self.findings_inbox.create_index([("project", ASCENDING), ("file", ASCENDING)])
        await self.erp_event_outbox.create_index([("state", ASCENDING), ("attempts", ASCENDING)])
        await self.dev_missions.create_index([("mission_id", ASCENDING)], unique=True)
        await self.dev_missions.create_index([("project", ASCENDING), ("status", ASCENDING)])
        await self.dev_objectives.create_index([("objective_id", ASCENDING)], unique=True)
        await self.dev_objectives.create_index([("project", ASCENDING), ("status", ASCENDING)])
        # Objective recovery on the global schedule kernel (ticket #570):
        # the agenda's only wait query is the nearest waiting due.
        await self.dev_objectives.create_index(
            [("status", ASCENDING), ("recovery.due_at", ASCENDING)],
            name="idx_dev_objectives_recovery_due",
        )
        await self.ceo_reviews.create_index([("review_id", ASCENDING)], unique=True)
        await self.ceo_reviews.create_index([("at", DESCENDING)])
        await self.agent_status.create_index(
            [("slot", ASCENDING)], unique=True,
            partialFilterExpression={"slot": {"$type": "string"}},
        )
        await self.tasks.create_index(
            [("status", ASCENDING), ("completed_at", DESCENDING)],
            name="idx_tasks_recently_closed",
        )
        await self.tasks.create_index(
            [("blocked_by", ASCENDING), ("status", ASCENDING)],
            name="idx_tasks_blocked_by",
        )
        await self.tasks.create_index(
            [("objective_id", ASCENDING), ("status", ASCENDING)],
            name="idx_tasks_objective",
        )
        await self.tasks.create_index(
            [("params.mission_id", ASCENDING), ("created_at", DESCENDING)],
            name="idx_tasks_mission",
            partialFilterExpression={"params.mission_id": {"$exists": True}},
        )
        # An agent return reads its run's badge refusals (TASK-2026-00571).
        await self.db["mcp_calls"].create_index(
            [("ticket", ASCENDING), ("ok", ASCENDING)],
            name="idx_mcp_calls_ticket_ok",
        )
        await self.tier_s_runs.create_index(
            [("active_repo", ASCENDING)], unique=True,
            partialFilterExpression={"active_repo": {"$type": "string"}},
        )
        await self.tier_s_runs.create_index([("cleanup_at", ASCENDING)])

        # Common execution lock: one document per repo. The TTL index is a
        # backstop for crashed holders; live code takes over expired locks
        # directly in acquire_repo_lock.
        await self.repo_locks.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)

        # Auth indexes
        await self.users.create_index([("user_id", ASCENDING)], unique=True)
        await self.users.create_index([("username", ASCENDING)], unique=True)
        await self.users.create_index([("email", ASCENDING)], unique=True)
        await self.users.create_index([("is_client", ASCENDING), ("allowed_projects", ASCENDING)])
        await self.groups.create_index([("group_id", ASCENDING)], unique=True)
        await self.groups.create_index([("name", ASCENDING)], unique=True)

        # Projects index
        await self.projects.create_index([("name", ASCENDING)], unique=True)

        # Presets index
        await self.project_presets.create_index([("project", ASCENDING), ("name", ASCENDING)], unique=True)

        # Horizon: el propietario encabeza todos los indices porque toda
        # consulta del espacio personal filtra por user_id.
        await self.horizon_profile.create_index([("user_id", ASCENDING)], unique=True)
        await self.horizon_objectives.create_index(
            [("user_id", ASCENDING), ("status", ASCENDING), ("priority", ASCENDING)],
            name="idx_horizon_objectives_owner_status",
        )
        await self.horizon_objectives.create_index(
            [("user_id", ASCENDING), ("source_key", ASCENDING)],
            unique=True,
            partialFilterExpression={"source_key": {"$type": "string"}},
            name="idx_horizon_objectives_source_key",
        )
        await self.horizon_captures.create_index(
            [("user_id", ASCENDING), ("captured_at", DESCENDING)],
            name="idx_horizon_captures_owner_time",
        )
        # Deduplicacion de capturas: un pendiente repetido no crea trabajo dos veces.
        await self.horizon_captures.create_index(
            [("user_id", ASCENDING), ("dedupe_key", ASCENDING)],
            unique=True,
            name="idx_horizon_captures_dedupe",
        )
        await self.horizon_actions.create_index(
            [("user_id", ASCENDING), ("status", ASCENDING), ("priority", ASCENDING)],
            name="idx_horizon_actions_owner_status",
        )
        # Deduplicacion de eventos: repetir un recibo no duplica progreso.
        await self.horizon_events.create_index(
            [("user_id", ASCENDING), ("source_id", ASCENDING)],
            unique=True,
            name="idx_horizon_events_source",
        )
        await self.horizon_events.create_index(
            [("user_id", ASCENDING), ("occurred_at", DESCENDING)],
            name="idx_horizon_events_owner_time",
        )

        # Planes: el indice parcial es la garantia dura de que existe UNA sola
        # version vigente por usuario (seccion 9.10). El indice por (user_id,
        # version) es distinto: impide que dos escritores acunen la misma
        # version. Ninguno de los dos basta solo.
        await self.horizon_plans.create_index(
            [("user_id", ASCENDING)],
            unique=True,
            partialFilterExpression={"is_current": True},
            name="idx_horizon_plans_current",
        )
        await self.horizon_plans.create_index(
            [("user_id", ASCENDING), ("version", ASCENDING)],
            unique=True,
            name="idx_horizon_plans_version",
        )
        await self.horizon_plans.create_index(
            [("user_id", ASCENDING), ("date_key", DESCENDING), ("version", DESCENDING)],
            name="idx_horizon_plans_owner_date",
        )

        # Disparadores: (status, next_run_at) es la unica consulta del timer, y
        # la clave de deduplicacion impide que un evento repetido cree trabajo
        # dos veces.
        await self.horizon_triggers.create_index(
            [("status", ASCENDING), ("next_run_at", ASCENDING)],
            name="idx_horizon_triggers_due",
        )
        await self.horizon_triggers.create_index(
            [("user_id", ASCENDING), ("dedupe_key", ASCENDING)],
            unique=True,
            name="idx_horizon_triggers_dedupe",
        )
        await self.horizon_triggers.create_index(
            [("user_id", ASCENDING), ("created_at", DESCENDING)],
            name="idx_horizon_triggers_owner_time",
        )

        # ------------------------- Research -------------------------
        # Idempotencia de solicitudes: indice **parcial** solo para claves presentes.
        # Sin clave se admite un job nuevo (no se bloquean consultas nuevas con un
        # indice unico sobre un campo vacio) y la identidad queda scoped por
        # proyecto/owner/proposito. El campo se omite en el documento cuando no hay
        # clave, de modo que ``$type: string`` excluye exactamente esos casos.
        await self.research_jobs.create_index(
            [
                ("project_key", ASCENDING),
                ("owner_id", ASCENDING),
                ("purpose", ASCENDING),
                ("idempotency_key", ASCENDING),
            ],
            unique=True,
            partialFilterExpression={"idempotency_key": {"$type": "string"}},
            name="idx_research_jobs_idempotency",
        )
        await self.research_jobs.create_index(
            [("research_id", ASCENDING)], unique=True, name="idx_research_jobs_identity"
        )
        await self.research_jobs.create_index(
            [("status", ASCENDING), ("created_at", ASCENDING)],
            name="idx_research_jobs_queue",
        )
        await self.research_jobs.create_index(
            [("project_key", ASCENDING), ("owner_id", ASCENDING), ("created_at", DESCENDING)],
            name="idx_research_jobs_owner_time",
        )
        await self.research_jobs.create_index(
            [("lease_expires_at", ASCENDING)],
            name="idx_research_jobs_lease",
        )
        # Libro de uso: append-only e idempotente por operacion. Sin TTL: la
        # autoridad de gasto no se borra sola.
        await self.research_usage.create_index([("operation_id", ASCENDING)], unique=True)
        await self.research_usage.create_index(
            [("provider", ASCENDING), ("recorded_at", DESCENDING)],
            name="idx_research_usage_provider_time",
        )
        await self.research_usage.create_index(
            [("project_key", ASCENDING), ("recorded_at", DESCENDING)],
            name="idx_research_usage_project_time",
        )
        # La autoridad de saldo usa ``_id`` como clave natural (proveedor:cuenta).
        await self.research_subscriptions.create_index(
            [("project_key", ASCENDING), ("owner_id", ASCENDING), ("purpose", ASCENDING)],
            name="idx_research_subs_scope",
        )
        await self.research_sessions.create_index(
            [("research_id", ASCENDING), ("owner_id", ASCENDING)],
            name="idx_research_sessions_scope",
        )
        # Schedules (TASK-2026-00068). Sin TTL: la expiracion es un estado explicito y
        # un TTL borraria schedules activos. La toma es atomica sobre un solo documento,
        # y (status, run_state, next_run_at) es la unica consulta del timer.
        await self.research_schedules.create_index(
            [("schedule_id", ASCENDING)], unique=True, name="idx_research_schedules_identity"
        )
        await self.research_schedules.create_index(
            [("dedupe_key", ASCENDING)],
            unique=True,
            partialFilterExpression={"dedupe_key": {"$type": "string"}},
            name="idx_research_schedules_dedupe",
        )
        await self.research_schedules.create_index(
            [("status", ASCENDING), ("run_state", ASCENDING), ("next_run_at", ASCENDING)],
            name="idx_research_schedules_due",
        )
        await self.research_schedules.create_index(
            [("project_key", ASCENDING), ("owner_id", ASCENDING), ("created_at", DESCENDING)],
            name="idx_research_schedules_owner_time",
        )
        await self.research_schedules.create_index(
            [("run_state", ASCENDING), ("lease_expires_at", ASCENDING)],
            name="idx_research_schedules_lease",
        )
        # Retencion de jobs terminales (TASK-2026-00069). El campo ``expires_at`` solo
        # lo escribe la transicion a un estado terminal, asi que un job vivo (queued,
        # running) no tiene el campo y el TTL jamas lo toca. La dedup de ocurrencias
        # vive en ``research_watch_events``, no aqui: borrar un job no la pierde.
        await self.research_jobs.create_index(
            [("expires_at", ASCENDING)],
            expireAfterSeconds=0,
            name="idx_research_jobs_ttl",
        )
        # Eventos de suscripcion: dedup durable de items. La clave unica es la autoridad
        # de "ya lo vi"; el TTL es **deslizante** (ver ``touch_research_watch_events``)
        # para que un item que sigue listado en la fuente no se vuelva a emitir como
        # nuevo al vencer su registro.
        await self.research_watch_events.create_index(
            [("subscription_id", ASCENDING), ("event_key", ASCENDING)],
            unique=True,
            name="idx_research_watch_events_identity",
        )
        await self.research_watch_events.create_index(
            [("subscription_id", ASCENDING), ("item_key", ASCENDING)],
            name="idx_research_watch_events_item",
        )
        await self.research_watch_events.create_index(
            [("subscription_id", ASCENDING), ("status", ASCENDING), ("first_seen_at", ASCENDING)],
            name="idx_research_watch_events_pending",
        )
        await self.research_watch_events.create_index(
            [("expires_at", ASCENDING)],
            expireAfterSeconds=0,
            name="idx_research_watch_events_ttl",
        )

    # ------------------------- tasks -------------------------

    async def create_task(self, doc: dict[str, Any]) -> dict[str, Any]:
        await self.tasks.insert_one(doc)
        return await self.get_task(doc["task_id"])

    async def assert_business_authority(self, provider: str) -> None:
        mismatch = {"params._mirrors.business.provider": {"$exists": True, "$ne": provider}}
        row = await self.tasks.find_one({**mismatch, **mirror_exclusion_filter()}, {"_id": 1})
        if row:
            raise RuntimeError("Business authority mismatch: complete and verify the directed link migration before startup.")

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = await self.tasks.find_one({"task_id": task_id})
        return self._clean(row)

    async def get_task_by_ticket_number(self, ticket_number: int, project: str | None = None) -> dict[str, Any] | None:
        query: dict[str, Any] = {"ticket_number": ticket_number}
        if project:
            query["project"] = project
        row = await self.tasks.find_one(query)
        if not row and project:
            # Fallback across projects if not found in current project
            row = await self.tasks.find_one({"ticket_number": ticket_number})
        return self._clean(row)

    async def find_task_by_business_name(self, name: str) -> dict[str, Any] | None:
        """Execution task by its Jardal ERP mirror name (tool locks, 00208)."""
        row = await self.tasks.find_one({"$or": [{"params._mirrors.business.name": name}, {"params._mirrors.business": {"$exists": False}, "params._mirrors.erpnext.name": name}]})
        return self._clean(row)

    async def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.tasks.find({}, sort=[("created_at", -1)]).limit(limit)
        return [self._clean(row) async for row in rows]

    async def list_tasks_by_status(self, status: TaskStatus, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.tasks.find({"status": status.value}, sort=[("created_at", 1)]).limit(limit)
        return [self._clean(row) async for row in rows]

    async def list_heartbeat_tasks(self, limit: int = 500) -> list[dict[str, Any]]:
        """The mechanic heartbeat's single bounded query (TASK-2026-00553).

        Waiting tickets plus queued ones held by a dependency, which the
        dispatcher parks without leaving ``queued``; both through ``status``.
        """
        rows = self.tasks.find(
            {"$or": [{"status": TaskStatus.WAITING.value},
                     {"status": TaskStatus.QUEUED.value,
                      "blocked_by.0": {"$exists": True}}]},
            sort=[("created_at", 1)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def list_tasks_needing_human(self, limit: int = 50) -> list[dict[str, Any]]:
        """Bandeja Requiere humano (misma fuente que HumanInbox, TASK-2026-00041).

        Tickets en ``waiting`` (cualquier fase) mas QA pendiente o con cambios
        pedidos. El cockpit de Horizon (F5, TASK-2026-00120) lee de aqui: una
        sola consulta acotada en vez de las tres de la vista. El alcance
        personal queda fuera: una delegacion privada no es una decision de
        empresa y "nada personal sale".
        """
        query: dict[str, Any] = {
            **mirror_exclusion_filter(),
            "$or": [
                {"status": TaskStatus.WAITING.value},
                {"qa_review_state": "pending"},
                {"qa_review_state": "changes_requested"},
            ],
        }
        rows = self.tasks.find(query, sort=[("updated_at", DESCENDING)]).limit(
            max(1, int(limit))
        )
        return [self._clean(row) async for row in rows]

    async def list_recently_closed_tasks(self, limit: int = 10) -> list[dict[str, Any]]:
        """Tickets de empresa cerrados, del mas reciente al mas viejo.

        Fuente del "que avanzo" del cockpit (F5). Solo ``completed`` con fecha
        de cierre conocida; sin alcance personal.
        """
        query: dict[str, Any] = {
            **mirror_exclusion_filter(),
            "status": TaskStatus.COMPLETED.value,
            "completed_at": {"$ne": None},
        }
        rows = self.tasks.find(query, sort=[("completed_at", DESCENDING)]).limit(
            max(1, int(limit))
        )
        return [self._clean(row) async for row in rows]

    async def list_blocked_tasks(self, limit: int = 20) -> list[dict[str, Any]]:
        """Tickets de empresa bloqueados ("que esta bloqueado", F5).

        Fallidos o escalados, mas los aparcados en Working por secreto
        ausente (TASK-2026-00142: marcador ``params.secret_block`` con estado
        no terminal). Sin alcance personal. ``interrupted`` no entra: es pausa
        del runtime, no bloqueo de negocio.
        """
        query: dict[str, Any] = {
            **mirror_exclusion_filter(),
            "$or": [
                {
                    "status": {
                        "$in": [TaskStatus.FAILED.value, TaskStatus.ESCALATED.value]
                    }
                },
                {
                    "status": {
                        "$nin": [
                            TaskStatus.COMPLETED.value,
                            TaskStatus.CANCELLED.value,
                            TaskStatus.CONVERTED.value,
                        ]
                    },
                    "params.secret_block.secret": {"$exists": True, "$ne": ""},
                },
            ],
        }
        rows = self.tasks.find(query, sort=[("updated_at", DESCENDING)]).limit(
            max(1, int(limit))
        )
        return [self._clean(row) async for row in rows]

    async def list_tasks_missing_notion_mirror(self, limit: int = 200) -> list[dict[str, Any]]:
        query = {
            "source": {"$ne": "notion"},
            "post_actions_executed": {"$ne": "notion_mirror_created"},
            # El espacio personal de Horizon nunca se proyecta a un espejo
            # externo. Sin este filtro, el safety net de arranque publicaria
            # datos privados en el primer reinicio del servicio.
            **mirror_exclusion_filter(),
            "$or": [
                {"params._mirrors.notion.page_id": {"$exists": False}},
                {"params._mirrors.notion.page_id": ""},
                {"params": {"$exists": False}},
            ],
        }
        rows = self.tasks.find(query, sort=[("created_at", 1)]).limit(limit)
        return [self._clean(row) async for row in rows]

    async def patch_task(self, task_id: str, updates: dict[str, Any], *,
                         expected_status: str | None = None) -> dict[str, Any] | None:
        if not updates:
            return await self.get_task(task_id)

        updates["updated_at"] = datetime.now(timezone.utc)
        # ``.value``: str() of a TaskStatus member is 'TaskStatus.X' (§8.2).
        raw_status = updates.get("status")
        status = (str(getattr(raw_status, "value", raw_status) or "")
                  if "status" in updates else "")
        filt: dict[str, Any] = {"task_id": task_id}
        if status and status != TaskStatus.CANCELLED.value:
            # Cancel-fencing net (TASK-2026-00177): a business
            # cancellation is terminal, so no execution write may move a
            # ticket OUT of cancelled -- not even to another terminal
            # label (a completed relabel would reopen it to force runs).
            # Cancelling itself always lands. The filter makes the check
            # atomic with the write: no read-then-write race.
            filt["status"] = {"$ne": TaskStatus.CANCELLED.value}
        if expected_status is not None:
            filt["status"] = {**filt.get("status", {}), "$eq": expected_status}
        result = await self.tasks.update_one(filt, {"$set": updates})
        if result.matched_count == 0:
            if expected_status is not None:
                return None
            task = await self.get_task(task_id)
            if task is None:
                if status in _TERMINAL_TASK_STATUSES:
                    await self._close_waiting_tier_s_runs(task_id, status)
                await self._notify_status_observer(None, updates)
                return None
            logger.warning(
                "patch_task fenced: ticket %s is cancelled; refusing %s",
                task_id, status or "<no status>",
            )
            return task
        if status in _TERMINAL_TASK_STATUSES:
            await self._close_waiting_tier_s_runs(task_id, status)
        task = await self.get_task(task_id)
        await self._notify_status_observer(task, updates)
        return task

    async def _close_waiting_tier_s_runs(self, task_id: str, status: str) -> None:
        """A terminal task leaves no resumable Tier S run behind (TASK-2026-00162).

        Only ``waiting`` runs: a ``running`` one is either alive (its cycle
        patches itself on exit) or dead after a restart (boot reconcile in
        :meth:`mark_interrupted_tasks`). Same placement rationale as the status
        observer: every transition passes here. Never fails the task patch.
        """
        try:
            await self.tier_s_runs.update_many(
                {"task_id": task_id, "status": "waiting"},
                {"$set": {"status": "superseded",
                          "superseded_reason": f"task {status}",
                          "active_repo": None,
                          "updated_at": datetime.now(timezone.utc)}},
            )
        except Exception:
            logger.warning("Tier S runs of %s could not be closed", task_id,
                           exc_info=True)

    def set_status_observer(self, observer: Any | None) -> None:
        """Instala el observador de cambios de estado (uno solo, opcional).

        El observador se asigna desde fuera y se lee con `getattr` dentro de
        `_notify_status_observer`, nunca se crea en `__init__`: los dobles de test
        construyen el repositorio sin llamar a `super().__init__()`, y un atributo del
        constructor no existiria ahi.
        """
        self._status_observer = observer

    async def _notify_status_observer(self, task: dict[str, Any] | None, updates: dict[str, Any]) -> None:
        """Avisa de una transicion de estado para propagarla al sistema de negocio.

        Violacion de capas consciente: la persistencia dispara una notificacion. Se hace
        AQUI y no en `TaskService.patch_task` porque este metodo es el unico camino por el
        que pasan TODAS las transiciones, incluidas las que se saltan el embudo oficial
        (el gate de rate limit, `run_task`, la revision de QA, el outcome de un workflow).
        Engancharse en el embudo perderia esas transiciones en silencio.

        El observador es opcional, se ejecuta fuera del camino critico y no puede lanzar:
        un fallo suyo no debe romper un `patch_task`.
        """
        if task is None or "status" not in updates:
            return
        observer = getattr(self, "_status_observer", None)
        if observer is None:
            return
        try:
            await observer(task)
        except Exception:
            logger.warning(
                "El observador de estado fallo para el ticket %s",
                task.get("task_id"),
                exc_info=True,
            )

    async def due_waiting_tasks(self, now_utc: datetime) -> list[dict[str, Any]]:
        rows = self.tasks.find(
            {
                "status": TaskStatus.WAITING.value,
                "resume_at": {"$lte": now_utc},
            },
            sort=[("resume_at", ASCENDING)],
        )
        return [self._clean(row) async for row in rows]

    async def deadline_candidates(
        self, now_utc: datetime, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Tasks holding a deadline (TASK-2026-00383, §13.5).

        Indexed by ``idx_deadline_attempt`` and the pre-existing
        ``(status, resume_at)`` index: in-progress attempts with a real
        deadline plus waiting tasks with a real resume. No sort is
        requested (each $or branch would sort differently and cleared
        ``None`` deadlines would float first); the watch orders the
        bounded result in memory.
        """
        from reliability.deadlines import deadline_candidates_filter
        rows = self.tasks.find(deadline_candidates_filter())
        docs = [self._clean(row) async for row in rows]
        return docs[: max(1, int(limit or 500))]

    # ------------------------- Dispatcher (F3, TASK-2026-00113) -------------------------

    #: The backup collection holds at most one document: while ready tickets
    #: wait for a slot it carries the next due time; with an empty queue the
    #: dispatcher deletes it, so no timer exists. No index beyond ``_id``.
    DISPATCHER_BACKUP_DOC_ID = "backup"

    async def claim_queued_ticket(self, task_id: str) -> dict[str, Any] | None:
        """Atomically take a queued ticket for execution (conditional update).

        Only one claimant wins: concurrent dispatch cycles get ``None`` when
        the ticket is no longer queued. This is a single atomic update, not a
        fencing token with expiry: crash recovery is the startup
        ``mark_interrupted_tasks`` plus the dispatcher's bounded reconcile,
        and an explicit manual ``POST /run`` (force) stays outside the claim
        by design, serializing on the per-task lock instead. The win
        notifies the status observer like ``patch_task`` so Jardal ERP still
        sees the Working transition.
        """
        if not task_id:
            return None
        now = datetime.now(timezone.utc)
        row = await self.tasks.find_one_and_update(
            {"task_id": task_id, "status": TaskStatus.QUEUED.value},
            {"$set": {
                "status": TaskStatus.IN_PROGRESS.value,
                "started_at": now,
                "waiting_reason": None,
                "resume_at": None,
                "updated_at": now,
            }},
            return_document=ReturnDocument.AFTER,
        )
        task = self._clean(row)
        await self._notify_status_observer(task, {"status": TaskStatus.IN_PROGRESS.value})
        return task

    async def get_dispatcher_backup(self) -> dict[str, Any] | None:
        return self._clean(await self.dispatcher_backup.find_one(
            {"_id": self.DISPATCHER_BACKUP_DOC_ID}))

    async def ensure_dispatcher_backup(
        self, next_run_at: datetime, reason: str = ""
    ) -> dict[str, Any]:
        """Create or refresh the single backup trigger. Returns the document."""
        now = datetime.now(timezone.utc)
        await self.dispatcher_backup.update_one(
            {"_id": self.DISPATCHER_BACKUP_DOC_ID},
            {"$set": {
                "next_run_at": next_run_at,
                "reason": str(reason or ""),
                "updated_at": now,
            }},
            upsert=True,
        )
        row = await self.get_dispatcher_backup()
        return row or {"_id": self.DISPATCHER_BACKUP_DOC_ID,
                       "next_run_at": next_run_at}

    async def clear_dispatcher_backup(self) -> bool:
        """Delete the backup trigger. True when one existed."""
        result = await self.dispatcher_backup.delete_one(
            {"_id": self.DISPATCHER_BACKUP_DOC_ID})
        return result.deleted_count == 1

    async def clear_quota_park_resumes(self) -> int:
        """Drop ``resume_at`` on quota-parked queued tickets (fresh quota).

        Called after ``RateMonitor.on_ticket_completed`` refreshes quota: a
        park written from the stale cache must not resume-hold the ticket
        until a stale reset instant. Keeps the reason; the dispatcher
        re-evaluates on the following wake. Returns the cleared count.
        """
        result = await self.tasks.update_many(
            {
                "status": TaskStatus.QUEUED.value,
                "waiting_reason": {"$in": [WAIT_QUOTA, WAIT_QUOTA_RESERVED]},
                "resume_at": {"$ne": None},
            },
            {"$set": {"resume_at": None, "updated_at": datetime.now(timezone.utc)}},
        )
        return result.modified_count

    # ------------------------- CEO reviews (F4, TASK-2026-00119) -------------------------

    #: The trigger collection holds at most one document (the next
    #: scheduled review plus pending reactive reasons). No index
    #: beyond ``_id``.
    CEO_TRIGGER_DOC_ID = "trigger"

    async def get_ceo_trigger(self) -> dict[str, Any] | None:
        return self._clean(await self.ceo_review_trigger.find_one(
            {"_id": self.CEO_TRIGGER_DOC_ID}))

    async def save_ceo_trigger(self, doc: dict[str, Any]) -> None:
        """Create or replace the single CEO trigger document."""
        payload = dict(doc)
        payload.pop("_id", None)
        payload["updated_at"] = datetime.now(timezone.utc)
        await self.ceo_review_trigger.update_one(
            {"_id": self.CEO_TRIGGER_DOC_ID},
            {"$set": payload},
            upsert=True,
        )

    async def ensure_ceo_trigger(
        self, doc: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Rebuild a missing/corrupt trigger preserving live pendings (#575R1F1).

        One atomic upsert: schedule fields are set, the seal is dropped
        (a rebuild counts as a release, like the recovery), and the live
        ``pending_reasons`` are kept — a flush pushed between the agenda
        read and this write survives. On insert (no document yet) the
        snapshot seeds the list; on update with a missing list the
        snapshot fills it.
        """
        payload = dict(doc)
        payload.pop("_id", None)
        snapshot = payload.pop("pending_reasons", [])
        snapshot = list(snapshot) if isinstance(snapshot, list) else []
        payload["claimed_boot_id"] = None
        payload["updated_at"] = datetime.now(timezone.utc)
        row = await self.ceo_review_trigger.find_one_and_update(
            {"_id": self.CEO_TRIGGER_DOC_ID},
            [{"$set": {
                **payload,
                "pending_reasons": {
                    "$ifNull": ["$pending_reasons", snapshot]},
            }}],
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def claim_ceo_trigger(self, boot_id: str) -> dict[str, Any] | None:
        """Atomically seal the single CEO trigger for this boot (ticket #575).

        The kernel agenda calls it after deciding a review is due: only an
        unsealed trigger — or one sealed by this same boot — can be sealed.
        Re-sealing the own boot is self-healing: a settle that failed to
        land (store hiccup between the review and its patch) must not wedge
        the agenda until the next restart. A foreign seal is never adopted;
        ``recover_ceo_trigger_for_boot`` owns it. ``claimed_boot_id`` is the
        only new field: additive, optional, no data migration.
        """
        row = await self.ceo_review_trigger.find_one_and_update(
            {
                "_id": self.CEO_TRIGGER_DOC_ID,
                "claimed_boot_id": {"$in": [None, boot_id]},
            },
            {"$set": {"claimed_boot_id": boot_id,
                      "updated_at": datetime.now(timezone.utc)}},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def push_ceo_pending_reasons(
        self, reasons: list[str]
    ) -> dict[str, Any] | None:
        """Atomically append staged wake reasons (ticket #575).

        One update, no read: the push never touches the seal, so a wake
        landing mid-review cannot clobber the running claim, and concurrent
        flushes cannot lose each other's reasons. Capped at
        ``MAX_PENDING_REASONS`` like the loop merge (newest win); dedupe
        happens at review time in the merge. Upserts a skeleton when the
        trigger does not exist yet: the agenda ensure fills the schedule in
        without dropping these reasons.
        """
        texts = [str(reason or "").strip() for reason in reasons or []]
        texts = [text for text in texts if text]
        if not texts:
            return await self.get_ceo_trigger()
        row = await self.ceo_review_trigger.find_one_and_update(
            {"_id": self.CEO_TRIGGER_DOC_ID},
            {
                "$push": {"pending_reasons": {
                    "$each": texts, "$slice": -MAX_PENDING_REASONS}},
                "$set": {"updated_at": datetime.now(timezone.utc)},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def settle_ceo_trigger(
        self, boot_id: str, updates: dict[str, Any], *,
        reviewed: int = 0,
        reviewed_reasons: list[Any] | None = None,
    ) -> dict[str, Any] | None:
        """One fenced patch: record the review and release the seal (#575).

        Only lands when this boot still owns the seal; a stale settle
        (``None``) is ignored. With ``reviewed_reasons`` (the claim-time
        snapshot) the patch subtracts it by multiset — one surviving
        copy per reviewed entry, order kept — so arrivals from during
        the run survive even when the capped push evicted already
        reviewed oldest entries (#575R1F2). Without it (failure path,
        ``reviewed=0``) it drops the ``reviewed`` prefix; a plain
        value-based pull would drop every copy of a re-arrival, the
        multiset keeps one.
        """
        payload = dict(updates)
        payload.pop("_id", None)
        payload.pop("pending_reasons", None)
        payload["claimed_boot_id"] = None
        payload["updated_at"] = datetime.now(timezone.utc)
        if reviewed_reasons is None:
            drop = max(0, int(reviewed))
            pending_expr: dict[str, Any] = {"$slice": [
                {"$ifNull": ["$pending_reasons", []]}, drop, 1000]}
        else:
            snapshot = list(reviewed_reasons)
            pending_expr = {"$let": {"vars": {"kept": {"$reduce": {
                "input": {"$ifNull": ["$pending_reasons", []]},
                "initialValue": {
                    "remaining": snapshot, "kept": []},
                "in": {"$let": {
                    "vars": {"idx": {"$indexOfArray": [
                        "$$value.remaining", "$$this"]}},
                    "in": {"$cond": [
                        {"$eq": ["$$idx", -1]},
                        {"remaining": "$$value.remaining", "kept": {
                            "$concatArrays": ["$$value.kept", ["$$this"]]}},
                        {"remaining": {"$concatArrays": [
                            {"$slice": ["$$value.remaining", "$$idx"]},
                            {"$slice": ["$$value.remaining",
                                        {"$add": ["$$idx", 1]},
                                        {"$size": "$$value.remaining"}]},
                        ]}, "kept": "$$value.kept"},
                    ]},
                }},
            }}}, "in": "$$kept.kept"}}
        row = await self.ceo_review_trigger.find_one_and_update(
            {"_id": self.CEO_TRIGGER_DOC_ID, "claimed_boot_id": boot_id},
            [{"$set": {**payload, "pending_reasons": pending_expr}}],
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def recover_ceo_trigger_for_boot(self, boot_id: str) -> int:
        """Release the CEO seal of another boot, no age threshold (#575).

        The CEO agenda calls it once from ``recover_at_boot``: with a single
        instance per host, a seal of an older boot is orphaned at once (D3
        of TASK-2026-00441). Only a sealed foreign row matches, like the
        objectives sister.
        """
        result = await self.ceo_review_trigger.update_one(
            {"_id": self.CEO_TRIGGER_DOC_ID,
             "claimed_boot_id": {"$exists": True,
                                 "$nin": [None, boot_id]}},
            {"$set": {"claimed_boot_id": None,
                      "updated_at": datetime.now(timezone.utc)}},
        )
        return int(result.modified_count or 0)

    async def save_ceo_review(self, record: dict[str, Any]) -> None:
        """Append one review record (Horizon reads the latest)."""
        payload = dict(record)
        payload.pop("_id", None)
        await self.ceo_reviews.insert_one(payload)

    async def latest_ceo_review(self) -> dict[str, Any] | None:
        """Latest published CEO review, or None when none ran yet."""
        rows = self.ceo_reviews.find({}, sort=[("at", DESCENDING)]).limit(1)
        found = [self._clean(row) async for row in rows]
        return found[0] if found else None

    async def list_open_company_titles(self, limit: int = 200) -> list[str]:
        """Open company ticket titles for the CEO duplicate check.

        Bounded projection (title only), personal scope excluded.
        """
        query: dict[str, Any] = {
            **mirror_exclusion_filter(),
            "status": {"$in": sorted(OPEN_TICKET_STATUSES)},
        }
        rows = self.tasks.find(
            query, projection={"title": 1},
        ).limit(max(1, int(limit)))
        return [
            str(row.get("title") or "")
            async for row in rows
            if str(row.get("title") or "").strip()
        ]

    async def list_mission_tickets(
        self, mission_id: str, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Tickets that name a mission (pedidos, escalations), newest first.

        Mission liveness reads it (TASK-2026-00594) through
        ``idx_tasks_mission``: status and identity only.
        """
        rows = self.tasks.find(
            {"params.mission_id": str(mission_id or "")},
            projection={"task_id": 1, "status": 1, "created_at": 1},
            sort=[("created_at", DESCENDING)],
        ).limit(max(1, int(limit)))
        return [self._clean(row) async for row in rows]

    async def list_recent_research_results(
        self, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Recently completed research jobs, newest first (CEO signal)."""
        query: dict[str, Any] = {"status": "completed"}
        rows = self.research_jobs.find(
            query, sort=[("updated_at", DESCENDING)],
        ).limit(max(1, int(limit)))
        out = []
        async for row in rows:
            result = row.get("result") or {}
            out.append({
                "research_id": str(row.get("research_id") or ""),
                "question": str(row.get("question") or ""),
                "summary": str(result.get("summary") or ""),
                "project_key": str(row.get("project_key") or ""),
            })
        return out

    async def list_tasks_needing_jardal_erp_sync(self, limit: int = 200) -> list[dict[str, Any]]:
        """Tickets con el enlace de negocio roto, para reconciliar al arrancar.

        Casa nombre sin registrar, `pending_status` real y estado actual nunca
        empujado (`status != status_pushed`: el push se perdio entre el cambio
        y el envio, p. ej. un restart vacio la cola en memoria). Solo mira
        tickets donde la integracion **ya intento** enlazar (existe
        `params._mirrors.erpnext`). NO hace backfill de los tickets historicos que nunca
        pasaron por Jardal ERP: eso inventaria registros de negocio hacia atras, que es justo
        lo que el contrato prohibe. Es reparacion de intentos propios, no migracion.

        Lleva el filtro de privacidad de Horizon desde el primer commit. Sin el, la
        reconciliacion publicaria datos personales en el primer reinicio — el mismo fallo
        que ya se corrigio para el espejo de Notion (`tests/test_horizon_privacy.py`).

        Acotada por `limit`: es reconciliacion de arranque, no un barrido periodico.
        """
        query: dict[str, Any] = {
            "$or": [
                {"params._mirrors.business": {"$exists": True}, "$or": [
                    {"params._mirrors.business.name": {"$in": [None, ""]}},
                    {"params._mirrors.business.pending_status": {"$exists": True, "$nin": [None, ""]}},
                    {"params._mirrors.business.name": {"$nin": [None, ""]},
                     "$expr": {"$ne": ["$status", "$params._mirrors.business.status_pushed"]}},
                ]},
                {"params._mirrors.business": {"$exists": False}, "params._mirrors.erpnext": {"$exists": True}, "$or": [
                    {"params._mirrors.erpnext.name": {"$in": [None, ""]}},
                    {"params._mirrors.erpnext.pending_status": {"$exists": True, "$nin": [None, ""]}},
                    {"params._mirrors.erpnext.name": {"$nin": [None, ""]},
                     "$expr": {"$ne": ["$status", "$params._mirrors.erpnext.status_pushed"]}},
                ]},
            ],
            **mirror_exclusion_filter(),
        }
        rows = self.tasks.find(query).limit(limit)
        return [self._clean(row) async for row in rows]

    async def list_tasks_with_pending_status(self, project: str, limit: int = 200) -> list[dict[str, Any]]:
        """Tickets del proyecto con un push de estado diferido (TASK-2026-01018).

        Solo `pending_status` real bajo cualquier espejo (canonico o legado):
        es la cascada por evento la que los reintenta al empujarse un cierre,
        no un barrido. Acotada por `limit`, como la de arranque.
        """
        query: dict[str, Any] = {
            "project": project,
            "$or": [
                {"params._mirrors.business.pending_status": {"$exists": True, "$nin": [None, ""]}},
                {"params._mirrors.erpnext.pending_status": {"$exists": True, "$nin": [None, ""]}},
            ],
            **mirror_exclusion_filter(),
        }
        rows = self.tasks.find(query).limit(max(1, int(limit)))
        return [self._clean(row) async for row in rows]

    async def list_tasks_pending_visibility(self, limit: int = 200) -> list[dict[str, Any]]:
        """Tickets con visibilidad derivada pendiente (00146 + 00147).

        El flag lo deja el worker cuando Jardal ERP está caído; la
        reconciliación de arranque los reencola. `$exists` + `$nin` para que
        solo casen valores presentes y no vacíos (los `$ne`/`$nin` solos
        también casarían la clave ausente). Con el filtro de privacidad de
        Horizon como la consulta vecina. Acotada: arranque, no barrido.
        """
        query: dict[str, Any] = {
            "$or": [
                {"params._mirrors.business.pending_visibility": {"$exists": True, "$nin": [None, ""]}},
                {"params._mirrors.business": {"$exists": False}, "params._mirrors.erpnext.pending_visibility": {"$exists": True, "$nin": [None, ""]}},
            ],
            **mirror_exclusion_filter(),
        }
        rows = self.tasks.find(query).limit(limit)
        return [self._clean(row) async for row in rows]

    async def mark_interrupted_tasks(self) -> int:
        tier_result = await self.tasks.update_many(
            {"status": TaskStatus.IN_PROGRESS.value, "coding_tool": "tier_s"},
            {"$set": {"status": TaskStatus.WAITING.value,
                      "waiting_reason": "Tier S interrumpido por reinicio; relanza el ticket (abre un intento nuevo)",
                      "resume_at": None, "updated_at": datetime.now(timezone.utc)}},
        )
        # Single instance (CLAUDE.md §3): no cycle survives a restart, so a
        # run still marked live died with the old process. Close it and free
        # its repo marker, or the unique ``active_repo`` index would refuse
        # the next run on that repo (TASK-2026-00162).
        await self.tier_s_runs.update_many(
            {"status": {"$in": ["running", "active", "resuming"]}},
            {"$set": {"status": "failed",
                      "failure": _RESTART_RUN_FAILURE,
                      "active_repo": None,
                      "updated_at": datetime.now(timezone.utc)}},
        )
        result = await self.tasks.update_many(
            {"status": TaskStatus.IN_PROGRESS.value},
            {
                "$set": {
                    "status": TaskStatus.INTERRUPTED.value,
                    "error": _RESTART_TASK_ERROR,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
        # The dead holders can never release their repo lock (TTL 24h), so
        # without this pass every retry parks on ``repo_busy`` until the
        # ticket stalls (live: #558). Never fails boot.
        try:
            await self.release_restart_orphan_repo_locks()
        except Exception:
            logger.warning("Restart orphan lock release failed", exc_info=True)
        return result.modified_count + tier_result.modified_count

    async def release_restart_orphan_repo_locks(self, limit: int = 500) -> int:
        """Boot reconcile: free repo locks held by executions a restart killed.

        One bounded pass, never a sweep loop. Deletes exactly the orphan
        holders: ``tier-s:<run_id>`` of Tier S runs carrying the restart
        failure marker and ``<task_id>`` of tickets carrying the restart
        error marker. Waiting tickets are never matched, so a simple tier's
        deliberately retained lock across a resumable wait (``session.py``:
        touch on wait-with-resume) survives the reboot. Safe to run before
        the dispatcher admits anything, and idempotent: a second pass
        deletes nothing new.
        """
        bound = max(1, int(limit))
        run_rows = self.tier_s_runs.find(
            {"status": "failed", "failure": _RESTART_RUN_FAILURE},
            {"run_id": 1},
        ).limit(bound)
        run_ids = sorted(
            {str(row.get("run_id") or "") async for row in run_rows} - {""})
        task_rows = self.tasks.find(
            {"status": TaskStatus.INTERRUPTED.value,
             "error": _RESTART_TASK_ERROR},
            {"task_id": 1},
        ).limit(bound)
        task_ids = sorted(
            {str(row.get("task_id") or "") async for row in task_rows} - {""})
        holders = [f"tier-s:{run_id}" for run_id in run_ids] + task_ids
        freed = 0
        for holder in holders:
            try:
                result = await self.repo_locks.delete_many(
                    {"holder": holder})
                freed += int(result.deleted_count)
            except Exception:
                logger.warning(
                    "Restart orphan lock release failed for %s",
                    holder, exc_info=True)
        return freed

    async def apply_restart_recovery(
        self,
        task_id: str,
        *,
        status: str,
        waiting_reason: str | None,
        recovery_meta: dict[str, Any],
    ) -> bool:
        """Rewrite one interrupted ticket. True when it still was interrupted.

        Silent by design, like :meth:`mark_interrupted_tasks`: a restart is
        not a business transition, so the observer never sees the requeue
        (queued would push Open over a Working ticket) and the next claim
        matches ``status_pushed``. Besides the status fields only
        ``params._recovery`` is touched, so artifacts, approvals and
        confirmed effects survive; the interruption ``error`` is cleared
        (voice/cockpit fall back to it, and the event now lives in
        ``params._recovery``). The conditional filter makes a second boot
        pass a no-op.
        """
        if not task_id or not status:
            return False
        result = await self.tasks.update_one(
            {"task_id": task_id, "status": TaskStatus.INTERRUPTED.value},
            {"$set": {
                "status": str(status),
                "waiting_reason": waiting_reason,
                "resume_at": None,
                "error": None,
                "params._recovery": dict(recovery_meta or {}),
                "updated_at": datetime.now(timezone.utc),
            }},
        )
        return result.matched_count == 1

    async def close_orphan_tier_s_runs(self, limit: int = 500) -> int:
        """Boot reconcile: waiting Tier S runs whose task already ended.

        Runs orphaned before the terminal-task hook of :meth:`patch_task`
        existed (F7 pilot: 16 on a cancelled task), or by writes that bypass
        it, can never resume. One bounded pass at boot closes them; there is
        no periodic sweep (TASK-2026-00162).
        """
        rows = self.tier_s_runs.find(
            {"status": "waiting"}, {"task_id": 1}).limit(limit)
        task_ids = sorted({str(row.get("task_id") or "") async for row in rows} - {""})
        if not task_ids:
            return 0
        ended = sorted({
            str(row.get("task_id"))
            async for row in self.tasks.find(
                {"task_id": {"$in": task_ids},
                 "status": {"$in": sorted(_TERMINAL_TASK_STATUSES)}},
                {"task_id": 1})
        })
        if not ended:
            return 0
        result = await self.tier_s_runs.update_many(
            {"status": "waiting", "task_id": {"$in": ended}},
            {"$set": {"status": "superseded",
                      "superseded_reason": "task ended (boot reconcile)",
                      "active_repo": None,
                      "updated_at": datetime.now(timezone.utc)}},
        )
        return int(result.modified_count)

    async def find_task_by_source(self, source: str, source_id: str) -> dict[str, Any] | None:
        row = await self.tasks.find_one({"source": source, "source_id": source_id})
        return self._clean(row)

    async def create_task_review(self, doc: dict[str, Any]) -> dict[str, Any]:
        await self.task_reviews.insert_one(doc)
        return await self.get_task_review(doc["review_id"])

    async def get_task_review(self, review_id: str) -> dict[str, Any] | None:
        row = await self.task_reviews.find_one({"review_id": review_id})
        return self._clean(row)

    async def list_task_reviews(self, task_id: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.task_reviews.find({"task_id": task_id}, sort=[("created_at", -1)]).limit(limit)
        return [self._clean(row) async for row in rows]

    # ------------------------- workflow runs -------------------------

    # ------------------------- Tier S attempts -------------------------

    async def create_tier_s_run(self, doc: dict[str, Any]) -> dict[str, Any]:
        await self.tier_s_runs.insert_one(doc)
        return self._clean(doc)

    async def get_tier_s_run(self, run_id: str) -> dict[str, Any] | None:
        return self._clean(await self.tier_s_runs.find_one({"run_id": run_id}))

    async def active_tier_s_run(self, owner_id: str) -> dict[str, Any] | None:
        row = await self.tier_s_runs.find_one(
            {"owner_id": owner_id, "active_repo": {"$type": "string"}},
            sort=[("updated_at", DESCENDING)],
        )
        return self._clean(row)

    async def active_tier_s_run_for_repo(self, repo_path: str) -> dict[str, Any] | None:
        return self._clean(await self.tier_s_runs.find_one({"active_repo": repo_path}))

    async def active_tier_s_run_for_task(self, task_id: str) -> dict[str, Any] | None:
        """Latest non-terminal Tier S run for a task (cancel endpoint)."""
        row = await self.tier_s_runs.find_one(
            {"task_id": task_id, "status": {"$in": ["running", "waiting"]}},
            sort=[("updated_at", DESCENDING)],
        )
        return self._clean(row)

    async def live_tier_s_run_for_project(self, project: str) -> dict[str, Any] | None:
        """Latest Tier S run still holding its repo (active/running/waiting).

        Terminal runs clear ``active_repo``; only a string value means the run
        owns live tmux sessions that cleanup must spare.
        """
        return self._clean(await self.tier_s_runs.find_one(
            {"project": project, "active_repo": {"$type": "string"}},
            sort=[("updated_at", DESCENDING)],
        ))

    # ------------------------- Repo execution lock -------------------------

    async def acquire_repo_lock(self, repo: str, holder: str, ttl_seconds: int = 86400) -> dict[str, Any] | None:
        """Atomically take the per-repo execution lock shared by every tier.

        Tier S design §11.1. Re-acquiring as the same ``holder`` refreshes
        the lease. Returns the lock document, or None when another live
        holder owns it.
        """
        now = datetime.now(timezone.utc)
        try:
            row = await self.repo_locks.find_one_and_update(
                {"_id": repo, "$or": [{"holder": holder}, {"expires_at": {"$lte": now}}]},
                {"$set": {"holder": holder, "acquired_at": now,
                          "expires_at": now + timedelta(seconds=ttl_seconds)}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            # No match but the _id exists (or a concurrent upsert won): the
            # lock is held by another live holder.
            return None
        if row is not None and row.get("holder") == holder:
            return self._clean(row)
        return None

    async def release_repo_lock(self, repo: str, holder: str) -> bool:
        """Release the repo lock, but only if ``holder`` owns it."""
        result = await self.repo_locks.delete_one({"_id": repo, "holder": holder})
        return result.deleted_count == 1

    async def touch_repo_lock(self, repo: str, holder: str, ttl_seconds: int = 86400) -> bool:
        """Extend a lock owned by ``holder`` (waiting retains the lock)."""
        now = datetime.now(timezone.utc)
        result = await self.repo_locks.update_one(
            {"_id": repo, "holder": holder},
            {"$set": {"expires_at": now + timedelta(seconds=ttl_seconds)}},
        )
        return result.modified_count == 1

    async def repo_lock_holder(self, repo: str) -> dict[str, Any] | None:
        return self._clean(await self.repo_locks.find_one({"_id": repo}))

    async def interrupted_tier_s_runs(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.tier_s_runs.find({"active_repo": {"$type": "string"},
                                     "status": {"$in": ["active", "running", "resuming"]}}).limit(limit)
        return [self._clean(row) async for row in rows]

    async def list_tier_s_waits(self, project: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.tier_s_runs.find(
            {"project": project, "status": "waiting"},
            sort=[("updated_at", DESCENDING)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def answer_tier_s_question(self, owner_id: str, answer: str) -> dict[str, Any] | None:
        row = await self.tier_s_runs.find_one_and_update(
            {"owner_id": owner_id, "active_repo": {"$type": "string"},
             "status": "waiting", "question": {"$type": "object"},
             "human_answer": None},
            {"$set": {"human_answer": answer, "status": "resuming",
                      "updated_at": datetime.now(timezone.utc)}},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def resumable_tier_s_run(self, task_id: str) -> dict[str, Any] | None:
        """Latest resumable run, including an interrupted production step."""
        return self._clean(await self.tier_s_runs.find_one(
            {"task_id": task_id, "$or": [
                {"status": "waiting", "checkpoint.phase": {"$in": ["review", "build", "close"]}},
                {"status": {"$in": ["waiting", "running"]}, "checkpoint.phase": "production"},
            ]},
            sort=[("updated_at", DESCENDING)],
        ))

    async def supersede_tier_s_runs(self, task_id: str, keep_run_id: str) -> int:
        """Close a task's other open runs when a new run starts (TASK-2026-00162).

        One task has at most one live cycle (the dispatcher claim is atomic),
        so every other open run of the task can never resume: it goes
        terminal and drops its ``active_repo`` marker (unique per repo).
        """
        result = await self.tier_s_runs.update_many(
            {"task_id": task_id, "run_id": {"$ne": keep_run_id},
             "status": {"$in": ["waiting", "running", "active", "resuming"]}},
            {"$set": {"status": "superseded",
                      "superseded_reason": f"run {keep_run_id}",
                      "superseded_by": keep_run_id,
                      "active_repo": None,
                      "updated_at": datetime.now(timezone.utc)}},
        )
        return int(result.modified_count)

    async def patch_tier_s_run(self, run_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        patch = {**updates, "updated_at": datetime.now(timezone.utc)}
        await self.tier_s_runs.update_one({"run_id": run_id}, {"$set": patch})
        return await self.get_tier_s_run(run_id)

    # ------------------------- Review slots (F3) -------------------------

    async def get_agent_status(self, key: str) -> dict[str, Any] | None:
        """Slot availability doc (``review:<label>``), or None when fresh."""
        return self._clean(await self.agent_status.find_one({"slot": key}))

    async def set_agent_status(self, key: str, state: dict[str, Any]) -> None:
        await self.agent_status.update_one(
            {"slot": key},
            {"$set": {**state, "slot": key,
                      "updated_at": datetime.now(timezone.utc)}},
            upsert=True,
        )

    # ------------------------- Findings inbox (F4) -------------------------

    async def get_findings_entry(self, fp: str) -> dict[str, Any] | None:
        return self._clean(await self.findings_inbox.find_one({"_id": fp}))

    async def upsert_findings_entry(self, fp: str, entry: dict[str, Any]) -> None:
        await self.findings_inbox.update_one(
            {"_id": fp},
            {"$set": {**entry, "_id": fp,
                      "updated_at": datetime.now(timezone.utc)}},
            upsert=True,
        )

    async def list_open_findings_for_files(
        self, files: list[str], limit: int = 15,
    ) -> list[dict[str, Any]]:
        rows = self.findings_inbox.find(
            {"status": "open", "file": {"$in": files}},
            sort=[("severity_max", ASCENDING)],
        ).limit(max(1, limit))
        return [self._clean(row) async for row in rows]

    # ------------------------- Missions (00218) -------------------------

    async def create_mission(self, doc: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        stored = {**doc, "created_at": now, "updated_at": now}
        await self.dev_missions.insert_one(stored)
        return self._clean(stored)

    async def get_mission(self, mission_id: str) -> dict[str, Any] | None:
        return self._clean(
            await self.dev_missions.find_one({"mission_id": mission_id}))

    async def patch_mission(
        self, mission_id: str, updates: dict[str, Any],
    ) -> dict[str, Any] | None:
        patch = {**updates, "updated_at": datetime.now(timezone.utc)}
        await self.dev_missions.update_one(
            {"mission_id": mission_id}, {"$set": patch})
        return await self.get_mission(mission_id)

    async def list_active_missions(
        self, project: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Active missions, optionally scoped to one project."""
        query: dict[str, Any] = {"status": "active"}
        if project:
            query["project"] = project
        rows = self.dev_missions.find(
            query, sort=[("created_at", ASCENDING)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    # ------------------------- Dev objectives (F6) -------------------------

    async def create_objective(self, doc: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        stored = {**doc, "created_at": now, "updated_at": now}
        await self.dev_objectives.insert_one(stored)
        return self._clean(stored)

    async def get_objective(self, objective_id: str) -> dict[str, Any] | None:
        return self._clean(
            await self.dev_objectives.find_one({"objective_id": objective_id}))

    async def patch_objective(
        self, objective_id: str, updates: dict[str, Any],
    ) -> dict[str, Any] | None:
        patch = {**updates, "updated_at": datetime.now(timezone.utc)}
        await self.dev_objectives.update_one(
            {"objective_id": objective_id}, {"$set": patch})
        return await self.get_objective(objective_id)

    async def list_active_objectives(
        self, project: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Active objectives, optionally scoped to one project.

        Backs the deterministic admission limits and the duplicate check of
        company-level objectives (TASK-2026-00117). Covered by the
        (project, status) index; bounded by `limit`, never a sweep.
        """
        query: dict[str, Any] = {"status": "active"}
        if project:
            query["project"] = project
        rows = self.dev_objectives.find(
            query, sort=[("created_at", ASCENDING)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def list_boot_resumable_objectives(
        self, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Objectives a restart may resume: actives, reviews + parks.

        Backs the objective boot resume (TASK-2026-00396): ``final_review``
        rows are orphaned by definition at boot, ``waiting`` rows resume
        only when the deterministic check proves their wedge cleared,
        and ``active`` rows ride along so clean orphans resume while
        gapped ones are left alone (TASK-2026-00406).
        Bounded by `limit`, never a sweep.
        """
        rows = self.dev_objectives.find(
            {"status": {"$in": ["active", "final_review", "waiting"]}},
            sort=[("created_at", ASCENDING)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def claim_objective_recovery(
        self, objective_id: str, due_at: Any, *, count_attempt: bool = True,
    ) -> dict[str, Any] | None:
        """Compare-and-set claim of one due recovery (TASK-2026-00481).

        Only a waiting objective whose persisted due time still matches can
        be claimed: the timer and a concurrent close can never plan twice.
        The winner becomes active with the attempt already counted, so the
        park that follows sees the next backoff. A deploy resume
        (``count_attempt=False``) is not a retry and spends no attempt.
        """
        now = datetime.now(timezone.utc)
        update: dict[str, Any] = {
            "$set": {
                "status": "active",
                "waiting_reason": None,
                "recovery.last_attempt_at": now.isoformat(),
                "recovery.due_at": None,
                "updated_at": now,
            },
            "$unset": {"recovery.deploy": ""},
        }
        if count_attempt:
            update["$inc"] = {"recovery.attempts": 1}
        row = await self.dev_objectives.find_one_and_update(
            {
                "objective_id": objective_id,
                "status": "waiting",
                "recovery.due_at": due_at,
            },
            update,
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row) if row is not None else None

    async def next_objective_recovery_due_at(self) -> datetime | None:
        """Nearest recovery due of a waiting, unsealed objective (#570, #586).

        The wait query of the objectives agenda: ``waiting`` + no
        ``claimed_boot_id`` seal + a persisted due, oldest first. The due
        is an ISO string (``recovery_policy`` writes it); an unparsable
        value is not a due the kernel can wait on.

        Spent parks carry no due but the claim query takes them, so while
        an unsealed no-due exhausted park exists the agenda is due now:
        otherwise a backlog of them drains at most one per wake and the
        rest stall (the wake's hot flag is consumed by the first claim
        and the lane end re-wakes without heat). A paced exhausted park
        (future due) keeps waiting on its due, not now.
        """
        now = datetime.now(timezone.utc)
        spent = await self.dev_objectives.find_one(
            {
                "status": "waiting",
                "claimed_boot_id": None,
                "recovery.exhausted": True,
                "recovery.due_at": None,
            },
            {"_id": 1},
        )
        nearest: datetime | None = None
        rows = (
            self.dev_objectives.find(
                {
                    "status": "waiting",
                    "claimed_boot_id": None,
                    "recovery.due_at": {"$ne": None},
                },
                sort=[("recovery.due_at", ASCENDING)],
            ).limit(1)
        )
        async for row in rows:
            recovery = row.get("recovery") or {}
            nearest = recovery_mod.parse_due(recovery.get("due_at"))
        if spent is not None and (nearest is None or nearest > now):
            return now
        return nearest

    async def list_due_objective_recoveries(
        self, now: datetime, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Waiting objectives the agenda may seal now: past dues + spent parks.

        Past dues compare as ISO strings (the policy always writes the
        same ``+00:00`` shape, so lexicographic order is chronological).
        Spent parks carry no due (``None``) but still need their ticket
        round: they ride along so the decision — not the query — resolves
        them, as the old tick did when it scanned every waiting objective.
        A paced spent park (future due after a #586 pacing) keeps waiting
        on its due: the exhausted branch takes only no-due or past-due
        parks, so any other wake never retries its ticket round early
        (#588).
        """
        now_iso = now.astimezone(timezone.utc).isoformat()
        rows = (
            self.dev_objectives.find(
                {
                    "status": "waiting",
                    "claimed_boot_id": None,
                    "$or": [
                        {"recovery.due_at": {"$ne": None, "$lte": now_iso}},
                        {
                            "recovery.exhausted": True,
                            "$or": [
                                {"recovery.due_at": None},
                                {"recovery.due_at": {"$lte": now_iso}},
                            ],
                        },
                    ],
                },
                sort=[("recovery.due_at", ASCENDING)],
            ).limit(max(1, int(limit)))
        )
        return [self._clean(row) async for row in rows]

    async def seal_objective_recovery(
        self, objective_id: str, due_at: Any, boot_id: str
    ) -> dict[str, Any] | None:
        """Atomic boot-stamped seal of one due recovery (ticket #570).

        Only a waiting, unsealed objective whose persisted due still
        matches can be sealed: the seal reserves the item for this boot's
        agenda lane while the existing ``claim_objective_recovery`` keeps
        spending the attempt when the run replans. ``claimed_boot_id`` is
        the only new field: additive, optional, no data migration.
        """
        now = datetime.now(timezone.utc)
        row = await self.dev_objectives.find_one_and_update(
            {
                "objective_id": objective_id,
                "status": "waiting",
                "claimed_boot_id": None,
                "recovery.due_at": due_at,
            },
            {"$set": {"claimed_boot_id": boot_id, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def release_objective_recovery_claim(
        self, objective_id: str, boot_id: str
    ) -> dict[str, Any] | None:
        """Release one seal, only when this boot still owns it.

        The fence is the seal alone: a settled objective may be ``active``
        (replanned) or ``waiting`` (re-parked with its next due). A stale
        settle (``None``) is ignored.
        """
        row = await self.dev_objectives.find_one_and_update(
            {"objective_id": objective_id, "claimed_boot_id": boot_id},
            {"$set": {"claimed_boot_id": None,
                      "updated_at": datetime.now(timezone.utc)}},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def release_objective_recovery_claims_for_boot(
        self, boot_id: str
    ) -> int:
        """Release every seal of another boot, with no age threshold (#570).

        The objectives agenda calls it once from ``recover_at_boot``: with
        a single instance per host, any seal of an older boot is orphaned
        at once (D3 of TASK-2026-00441). Unlike the trigger/schedule
        sisters, ``$ne`` alone would also match the field-less rest state,
        so sealed rows are selected explicitly; any status qualifies.
        """
        result = await self.dev_objectives.update_many(
            {"claimed_boot_id": {"$exists": True, "$nin": [None, boot_id]}},
            {"$set": {"claimed_boot_id": None,
                      "updated_at": datetime.now(timezone.utc)}},
        )
        return int(result.modified_count or 0)

    async def mark_objective_deploys_due_for_boot(self, now: datetime) -> int:
        """Due now every deploy park requested before this boot (ticket #570).

        The boot a deploy park waited for already happened: the fix is
        live, so the park is resumable at once instead of at its retry due
        — the same immediacy the old tick had when it scanned every
        waiting objective on its first pass. The decision still says
        ``resume``; this only moves the due the agenda waits on.
        """
        moment = now.astimezone(timezone.utc)
        result = await self.dev_objectives.update_many(
            {
                "status": "waiting",
                "recovery.deploy.requested_at": {"$lt": moment.isoformat()},
            },
            {"$set": {"recovery.due_at": moment.isoformat(),
                      "updated_at": moment}},
        )
        return int(result.modified_count or 0)

    async def list_tasks_by_objective(
        self, objective_id: str, limit: int = 100,
    ) -> list[dict[str, Any]]:
        rows = self.tasks.find(
            {"objective_id": objective_id},
            sort=[("created_at", ASCENDING)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def list_tasks_blocked_by(
        self, task_id: str, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Waiting/queued tickets listing ``task_id`` in ``blocked_by``."""
        rows = self.tasks.find(
            {"blocked_by": task_id,
             "status": {"$in": ["waiting", "queued"]}},
            sort=[("created_at", ASCENDING)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def tasks_with_dependents(self, task_ids: list[str]) -> set[str]:
        """Subset of ``task_ids`` with waiting/queued tickets behind them.

        Una sola consulta para la urgencia "bloqueo" del cockpit (F5,
        TASK-2026-00120): sin esto habria una consulta por decision en bandeja.
        """
        ids = [str(t) for t in (task_ids or []) if str(t or "").strip()]
        if not ids:
            return set()
        rows = self.tasks.find(
            {"blocked_by": {"$in": ids}, "status": {"$in": ["waiting", "queued"]}},
            sort=[("created_at", ASCENDING)],
        ).limit(max(1, len(ids) * 4))
        blocked: set[str] = set()
        async for row in rows:
            for blocker in row.get("blocked_by") or []:
                if str(blocker) in ids:
                    blocked.add(str(blocker))
        return blocked

    async def latest_blocked_runs(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Ultimo run BLOCKED_HUMAN por ticket, para la bandeja F5.

        Dice que esperas YAML puede reanudar una respuesta del dueno sin una
        consulta por ticket.
        """
        ids = [str(t) for t in (task_ids or []) if str(t or "").strip()]
        if not ids:
            return {}
        rows = self.workflow_runs.find(
            {"task_id": {"$in": ids}, "status": WorkflowRunStatus.BLOCKED_HUMAN.value},
            sort=[("created_at", DESCENDING)],
        ).limit(max(1, len(ids) * 2))
        latest: dict[str, dict[str, Any]] = {}
        async for row in rows:
            key = str(row.get("task_id") or "")
            if key and key not in latest:
                latest[key] = self._clean(row)
        return latest

    async def expired_tier_s_runs(self, now: datetime, repo_path: str,
                                  limit: int = 50) -> list[dict[str, Any]]:
        rows = self.tier_s_runs.find({"cleanup_at": {"$lte": now}, "active_repo": None,
                                     "repo_path": repo_path}).limit(limit)
        return [self._clean(row) async for row in rows]

    async def expired_tier_s_runs_any(self, now: datetime, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.tier_s_runs.find({"cleanup_at": {"$lte": now}, "active_repo": None}).limit(limit)
        return [self._clean(row) async for row in rows]

    async def create_workflow_run(self, doc: dict[str, Any]) -> dict[str, Any]:
        await self.workflow_runs.insert_one(doc)
        return await self.get_workflow_run(doc["run_id"])

    async def get_workflow_run(self, run_id: str) -> dict[str, Any] | None:
        row = await self.workflow_runs.find_one({"run_id": run_id})
        return self._clean(row)

    async def list_workflow_runs(
        self,
        *,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {}
        if task_id:
            query["task_id"] = task_id
        if status:
            query["status"] = status
        rows = self.workflow_runs.find(query, sort=[("created_at", -1)]).limit(limit)
        return [self._clean(row) async for row in rows]

    async def latest_workflow_run_for_task(self, task_id: str) -> dict[str, Any] | None:
        row = await self.workflow_runs.find_one({"task_id": task_id}, sort=[("created_at", DESCENDING)])
        return self._clean(row)

    async def patch_workflow_run(self, run_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        if not updates:
            return await self.get_workflow_run(run_id)
        updates["updated_at"] = datetime.now(timezone.utc)
        await self.workflow_runs.update_one({"run_id": run_id}, {"$set": updates})
        return await self.get_workflow_run(run_id)

    # ------------------------- dev sessions -------------------------

    async def create_dev_session(self, doc: dict[str, Any]) -> dict[str, Any]:
        await self.dev_sessions.insert_one(doc)
        return await self.get_dev_session(doc["session_id"])

    async def get_dev_session(self, session_id: str) -> dict[str, Any] | None:
        row = await self.dev_sessions.find_one({"session_id": session_id})
        return self._clean(row)

    async def list_dev_sessions(
        self,
        project: str | None = None,
        user_id: str | None = None,
        status: DevSessionStatus | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {}
        if project:
            query["project"] = project
        if user_id:
            query["user_id"] = user_id
        if status:
            query["status"] = status.value

        rows = self.dev_sessions.find(query, sort=[("created_at", -1)]).limit(limit)
        return [self._clean(row) async for row in rows]

    async def patch_dev_session(self, session_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        if not updates:
            return await self.get_dev_session(session_id)

        updates["updated_at"] = datetime.now(timezone.utc)
        await self.dev_sessions.update_one({"session_id": session_id}, {"$set": updates})
        return await self.get_dev_session(session_id)

    async def append_dev_message(self, session_id: str, message: dict[str, Any]) -> dict[str, Any] | None:
        await self.dev_sessions.update_one(
            {"session_id": session_id},
            {
                "$push": {"messages": message},
                "$set": {"updated_at": datetime.now(timezone.utc)},
            },
        )
        return await self.get_dev_session(session_id)

    async def find_active_project_session(
        self,
        project: str,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        query: dict[str, Any] = {
            "project": project,
            "status": {
                "$in": [
                    DevSessionStatus.RUNNING.value,
                    DevSessionStatus.WAITING_USER.value,
                ]
            },
        }
        if user_id:
            query["user_id"] = user_id

        row = await self.dev_sessions.find_one(
            query,
            sort=[("created_at", 1)],
        )
        return self._clean(row)

    async def find_latest_user_open_session(
        self,
        user_id: str,
        project: str | None = None,
    ) -> dict[str, Any] | None:
        query: dict[str, Any] = {
            "user_id": user_id,
            "status": {
                "$in": [
                    DevSessionStatus.RUNNING.value,
                    DevSessionStatus.WAITING_USER.value,
                ]
            },
        }
        if project:
            query["project"] = project

        row = await self.dev_sessions.find_one(query, sort=[("updated_at", DESCENDING)])
        return self._clean(row)

    async def find_latest_user_session(
        self,
        user_id: str,
        project: str | None = None,
    ) -> dict[str, Any] | None:
        query: dict[str, Any] = {"user_id": user_id}
        if project:
            query["project"] = project
        row = await self.dev_sessions.find_one(query, sort=[("updated_at", DESCENDING)])
        return self._clean(row)

    async def mark_interrupted_dev_sessions(self) -> int:
        result = await self.dev_sessions.update_many(
            {
                "status": {
                    "$in": [
                        DevSessionStatus.RUNNING.value,
                    ]
                }
            },
            {
                "$set": {
                    "status": DevSessionStatus.WAITING_USER.value,
                    "waiting_reason": "Service restart: session paused, waiting for user resume",
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
        return result.modified_count

    # ------------------------- project selection -------------------------

    async def set_selected_project(self, user_id: str, project: str) -> dict[str, Any]:
        payload = {
            "user_id": user_id,
            "selected_project": project,
            "updated_at": datetime.now(timezone.utc),
        }
        await self.user_context.update_one({"user_id": user_id}, {"$set": payload}, upsert=True)
        return payload

    async def get_selected_project(self, user_id: str) -> str | None:
        row = await self.user_context.find_one({"user_id": user_id})
        if not row:
            return None
        return str(row.get("selected_project")) if row.get("selected_project") else None

    async def set_active_dev_chat_session(self, user_id: str, session_id: str, project: str) -> dict[str, Any]:
        payload = {
            "user_id": user_id,
            "active_dev_session_id": session_id,
            "active_dev_project": project,
            "active_dev_mode": "session",
            "updated_at": datetime.now(timezone.utc),
        }
        await self.user_context.update_one({"user_id": user_id}, {"$set": payload}, upsert=True)
        # Also persist in project_sessions map so we can restore when switching projects
        await self.user_context.update_one(
            {"user_id": user_id},
            {"$set": {f"project_sessions.{project}": session_id}},
        )
        row = await self.user_context.find_one({"user_id": user_id})
        return self._clean(row) or payload

    async def clear_active_dev_chat_session(self, user_id: str) -> dict[str, Any]:
        await self.user_context.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "user_id": user_id,
                    "active_dev_mode": "conversation",
                    "updated_at": datetime.now(timezone.utc),
                },
                "$unset": {
                    "active_dev_session_id": "",
                    "active_dev_project": "",
                },
            },
            upsert=True,
        )
        row = await self.user_context.find_one({"user_id": user_id})
        return self._clean(row) or {"user_id": user_id, "active_dev_mode": "conversation"}

    async def get_active_dev_chat_session(
        self,
        user_id: str,
    ) -> tuple[str | None, str | None]:
        row = await self.user_context.find_one({"user_id": user_id})
        if not row:
            return None, None
        session_id = str(row.get("active_dev_session_id")) if row.get("active_dev_session_id") else None
        project = str(row.get("active_dev_project")) if row.get("active_dev_project") else None
        return session_id, project

    async def set_active_ticket(
        self,
        user_id: str,
        ticket_number: int,
        task_id: str,
        project: str,
    ) -> dict[str, Any]:
        payload = {
            "active_ticket_number": ticket_number,
            "active_ticket_id": task_id,
            "active_ticket_project": project,
            "updated_at": datetime.now(timezone.utc),
        }
        await self.user_context.update_one({"user_id": user_id}, {"$set": payload}, upsert=True)
        return payload

    async def get_active_ticket(self, user_id: str) -> dict[str, Any] | None:
        row = await self.user_context.find_one({"user_id": user_id})
        if not row or not row.get("active_ticket_id"):
            return None
        return {
            "ticket_number": row.get("active_ticket_number"),
            "task_id": row.get("active_ticket_id"),
            "project": row.get("active_ticket_project"),
        }

    async def clear_active_ticket(self, user_id: str) -> None:
        await self.user_context.update_one(
            {"user_id": user_id},
            {
                "$unset": {
                    "active_ticket_number": "",
                    "active_ticket_id": "",
                    "active_ticket_project": "",
                },
                "$set": {
                    "updated_at": datetime.now(timezone.utc),
                },
            },
        )

    async def get_project_session(self, user_id: str, project: str) -> str | None:
        """Return the saved session_id for a specific project, if any."""
        row = await self.user_context.find_one({"user_id": user_id})
        if not row:
            return None
        sessions_map = row.get("project_sessions") or {}
        val = sessions_map.get(project)
        return str(val) if val else None

    async def get_all_project_sessions(self, user_id: str) -> dict[str, str]:
        """Return {project: session_id} for all tracked projects."""
        row = await self.user_context.find_one({"user_id": user_id})
        if not row:
            return {}
        return dict(row.get("project_sessions") or {})

    async def clear_project_session(self, user_id: str, project: str) -> None:
        """Remove a single project entry from project_sessions."""
        await self.user_context.update_one(
            {"user_id": user_id},
            {"$unset": {f"project_sessions.{project}": ""}},
        )

    # ------------------------- pending preset (waiting for dictation) -------------------------

    async def get_pending_preset(self, user_id: str) -> dict[str, Any] | None:
        """Get pending preset waiting for dictation."""
        row = await self.user_context.find_one({"user_id": user_id})
        if not row:
            return None
        return row.get("pending_preset")

    async def set_pending_preset(
        self,
        user_id: str,
        preset_name: str,
        session_name: str,
        initial_prompt: str,
        project: str,
    ) -> None:
        """Store pending preset waiting for continuation / dictation."""
        doc = {
            "name": preset_name,
            "session_name": session_name,
            "initial_prompt": initial_prompt,
            "project": project,
            "created_at": datetime.now(timezone.utc),
        }
        await self.user_context.update_one(
            {"user_id": user_id},
            {"$set": {"pending_preset": doc}},
            upsert=True,
        )

    async def clear_pending_preset(self, user_id: str) -> None:
        """Clear pending preset."""
        await self.user_context.update_one(
            {"user_id": user_id},
            {"$unset": {"pending_preset": ""}},
        )

    async def get_next_ticket_number(self) -> int:
        """Atomically increment and return the next ticket number."""
        result = await self.counters.find_one_and_update(
            {"_id": "ticket_number"},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(result["seq"])

    # ------------------------- project presets -------------------------

    async def get_project_presets(self, project: str) -> list[dict[str, Any]]:
        """Return all dynamic presets saved for a project in MongoDB."""
        rows = self.project_presets.find({"project": project}, sort=[("name", 1)])
        return [self._clean(r) async for r in rows]

    async def save_project_preset(
        self,
        project: str,
        name: str,
        prompt: str = "",
        cmd: str = "",
        description: str = "",
        tmux: bool = True,
    ) -> dict[str, Any]:
        """Upsert a project preset (prompt for dev tmux session)."""
        prompt_val = (prompt or cmd).strip()
        doc = {
            "project": project,
            "name": name.strip().lower(),
            "prompt": prompt_val,
            "cmd": prompt_val,
            "description": description.strip(),
            "tmux": bool(tmux),
            "updated_at": datetime.now(timezone.utc),
        }
        await self.project_presets.update_one(
            {"project": project, "name": doc["name"]},
            {"$set": doc},
            upsert=True,
        )
        row = await self.project_presets.find_one({"project": project, "name": doc["name"]})
        return self._clean(row)

    async def delete_project_preset(self, project: str, name: str) -> bool:
        """Delete a project preset."""
        res = await self.project_presets.delete_one({"project": project, "name": name.strip().lower()})
        return res.deleted_count > 0

    # ------------------------- open tasks helpers -------------------------

    async def get_open_tasks_for_project(self, project: str, limit: int = 10) -> list[dict[str, Any]]:
        """Get active non-completed tasks for a project."""
        query = {
            "project": project,
            "status": {"$in": ["queued", "in_progress", "waiting", "escalated"]},
        }
        rows = self.tasks.find(query, sort=[("created_at", -1)]).limit(limit)
        return [self._clean(r) async for r in rows]

    async def count_open_tasks_for_project(self, project: str) -> int:
        """Count active non-completed tasks for a project."""
        query = {
            "project": project,
            "status": {"$in": ["queued", "in_progress", "waiting", "escalated"]},
        }
        return await self.tasks.count_documents(query)

    # ------------------------- Horizon (espacio personal) -------------------------
    # Toda lectura y escritura filtra por user_id: es la unica barrera que
    # separa el espacio personal del resto de la organizacion.

    async def get_horizon_profile(self, user_id: str) -> dict[str, Any] | None:
        row = await self.horizon_profile.find_one({"user_id": user_id})
        return self._clean(row)

    async def upsert_horizon_profile(self, doc: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        payload = dict(doc)
        payload.pop("_id", None)
        # created_at solo puede vivir en $setOnInsert: Mongo rechaza el mismo
        # campo en $set y $setOnInsert ("would create a conflict"). Asi la fecha
        # de alta se fija una vez y una reimportacion no la reescribe.
        payload.pop("created_at", None)
        await self.horizon_profile.update_one(
            {"user_id": payload["user_id"]},
            {"$set": {**payload, "updated_at": now}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        return await self.get_horizon_profile(payload["user_id"]) or payload

    async def list_horizon_objectives(
        self,
        user_id: str,
        *,
        statuses: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"user_id": user_id}
        if statuses:
            query["status"] = {"$in": statuses}
        rows = self.horizon_objectives.find(query, sort=[("priority", ASCENDING)])
        return [self._clean(row) async for row in rows]

    async def get_horizon_objective_by_source_key(
        self,
        user_id: str,
        source_key: str,
    ) -> dict[str, Any] | None:
        if not source_key:
            return None
        row = await self.horizon_objectives.find_one({"user_id": user_id, "source_key": source_key})
        return self._clean(row)

    async def upsert_horizon_objective(self, doc: dict[str, Any]) -> dict[str, Any]:
        """Upsert por clave natural. La importacion nunca duplica objetivos."""
        now = datetime.now(timezone.utc)
        payload = dict(doc)
        payload.pop("_id", None)
        payload.pop("created_at", None)
        key = {"user_id": payload["user_id"], "source_key": payload.get("source_key")}
        await self.horizon_objectives.update_one(
            key,
            {"$set": {**payload, "updated_at": now}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        row = await self.horizon_objectives.find_one(key)
        return self._clean(row) or payload

    async def update_horizon_milestone(
        self,
        *,
        user_id: str,
        objective_id: str,
        milestone_id: str,
        updates: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Actualiza un hito concreto preservando el resto del objetivo."""
        now = datetime.now(timezone.utc)
        set_fields = {f"milestones.$.{key}": value for key, value in updates.items()}
        set_fields["updated_at"] = now
        result = await self.horizon_objectives.update_one(
            {
                "user_id": user_id,
                "objective_id": objective_id,
                "milestones.milestone_id": milestone_id,
            },
            {"$set": set_fields},
        )
        if result.matched_count == 0:
            return None
        objective = await self.horizon_objectives.find_one(
            {"user_id": user_id, "objective_id": objective_id}
        )
        clean = self._clean(objective)
        if not clean:
            return None
        for milestone in clean.get("milestones") or []:
            if str(milestone.get("milestone_id")) == milestone_id:
                return milestone
        return None

    async def create_horizon_action(self, doc: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        payload = dict(doc)
        payload.pop("_id", None)
        payload.setdefault("created_at", now)
        payload["updated_at"] = now
        await self.horizon_actions.insert_one(dict(payload))
        return payload

    async def list_horizon_actions(
        self,
        user_id: str,
        *,
        statuses: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"user_id": user_id}
        if statuses:
            query["status"] = {"$in": statuses}
        rows = self.horizon_actions.find(query, sort=[("priority", ASCENDING)]).limit(limit)
        return [self._clean(row) async for row in rows]

    async def count_horizon_actions(self, user_id: str) -> int:
        return await self.horizon_actions.count_documents({"user_id": user_id})

    async def create_horizon_capture(self, doc: dict[str, Any]) -> dict[str, Any]:
        payload = dict(doc)
        payload.pop("_id", None)
        await self.horizon_captures.insert_one(dict(payload))
        return payload

    async def get_horizon_capture_by_dedupe_key(
        self,
        user_id: str,
        dedupe_key: str,
    ) -> dict[str, Any] | None:
        row = await self.horizon_captures.find_one({"user_id": user_id, "dedupe_key": dedupe_key})
        return self._clean(row)

    async def list_horizon_captures(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.horizon_captures.find(
            {"user_id": user_id}, sort=[("captured_at", DESCENDING)]
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def create_horizon_event(self, doc: dict[str, Any]) -> dict[str, Any]:
        payload = dict(doc)
        payload.pop("_id", None)
        await self.horizon_events.insert_one(dict(payload))
        return payload

    async def get_horizon_event_by_source(
        self,
        user_id: str,
        source_id: str,
    ) -> dict[str, Any] | None:
        row = await self.horizon_events.find_one({"user_id": user_id, "source_id": source_id})
        return self._clean(row)

    # ------------------------- Horizon: planes -------------------------

    async def create_horizon_plan(self, doc: dict[str, Any]) -> dict[str, Any]:
        payload = dict(doc)
        payload.pop("_id", None)
        payload.setdefault("is_current", False)
        await self.horizon_plans.insert_one(dict(payload))
        return payload

    async def get_horizon_plan(self, plan_id: str) -> dict[str, Any] | None:
        row = await self.horizon_plans.find_one({"plan_id": plan_id})
        return self._clean(row)

    async def get_current_horizon_plan(self, user_id: str) -> dict[str, Any] | None:
        """Devuelve el plan vigente, con respaldo por version.

        Publicar es marcar-y-luego-insertar, asi que existe una ventana de
        milisegundos sin ningun plan marcado (y permanente si el proceso muere
        ahi). El respaldo por version mas alta cierra las dos: desde el lector,
        siempre hay exactamente un plan vigente.
        """
        row = await self.horizon_plans.find_one({"user_id": user_id, "is_current": True})
        if row is not None:
            return self._clean(row)
        fallback = await self.horizon_plans.find_one(
            {"user_id": user_id}, sort=[("version", DESCENDING)]
        )
        return self._clean(fallback)

    async def list_recent_horizon_plans(
        self, user_id: str, limit: int = 2
    ) -> list[dict[str, Any]]:
        rows = (
            self.horizon_plans.find({"user_id": user_id}, sort=[("version", DESCENDING)])
            .limit(max(1, int(limit)))
        )
        return [self._clean(row) async for row in rows]

    async def next_horizon_plan_version(self, user_id: str) -> int:
        row = await self.horizon_plans.find_one(
            {"user_id": user_id}, sort=[("version", DESCENDING)]
        )
        if not row:
            return 1
        return int(row.get("version") or 0) + 1

    async def set_current_horizon_plan(
        self, user_id: str, plan_id: str
    ) -> dict[str, Any] | None:
        """Marca un plan como vigente y retira el anterior.

        El orden importa: primero se retira el vigente y despues se marca el
        nuevo. Al reves, el indice unico parcial lanzaria ``DuplicateKeyError``
        mientras el anterior siguiera marcado, y la excepcion seria el camino
        normal en vez de la excepcion.
        """
        now = datetime.now(timezone.utc)
        try:
            await self.horizon_plans.update_many(
                {"user_id": user_id, "is_current": True, "plan_id": {"$ne": plan_id}},
                {"$set": {"is_current": False, "superseded_by": plan_id, "superseded_at": now}},
            )
            result = await self.horizon_plans.update_one(
                {"user_id": user_id, "plan_id": plan_id},
                {"$set": {"is_current": True, "superseded_by": None, "superseded_at": None}},
            )
        except DuplicateKeyError:
            # Otro escritor gano la carrera. Lo obsoleto se descarta; que se
            # recoloque es decision de quien publica, no de esta capa.
            return None
        if result.matched_count == 0:
            return None
        return await self.get_horizon_plan(plan_id)

    async def patch_horizon_plan(
        self, plan_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        payload = dict(updates)
        payload.pop("_id", None)
        await self.horizon_plans.update_one({"plan_id": plan_id}, {"$set": payload})
        return await self.get_horizon_plan(plan_id)

    async def push_horizon_plan_aviso(
        self, plan_id: str, aviso: dict[str, Any], *, keep: int = 20
    ) -> dict[str, Any] | None:
        """Agrega un aviso al plan, conservando solo los ultimos.

        Es lo que permite resolver un "hecho" tardio contra la accion que se le
        mostro al usuario, sin una tercera coleccion.
        """
        await self.horizon_plans.update_one(
            {"plan_id": plan_id},
            {"$push": {"avisos": {"$each": [dict(aviso)], "$slice": -abs(int(keep))}}},
        )
        return await self.get_horizon_plan(plan_id)

    # ------------------------- Horizon: disparadores -------------------------

    async def create_horizon_trigger(self, doc: dict[str, Any]) -> dict[str, Any] | None:
        payload = dict(doc)
        payload.pop("_id", None)
        now = datetime.now(timezone.utc)
        payload.setdefault("created_at", now)
        payload["updated_at"] = now
        try:
            await self.horizon_triggers.insert_one(dict(payload))
        except DuplicateKeyError:
            # La clave natural ya existia: no es un error, es la deduplicacion
            # haciendo su trabajo.
            return None
        return payload

    async def get_horizon_trigger_by_dedupe(self, dedupe_key: str) -> dict[str, Any] | None:
        row = await self.horizon_triggers.find_one({"dedupe_key": dedupe_key})
        return self._clean(row)

    async def list_due_horizon_triggers(
        self, now: datetime, limit: int = 20
    ) -> list[dict[str, Any]]:
        rows = (
            self.horizon_triggers.find(
                {"status": "pending", "next_run_at": {"$lte": now}},
                sort=[("next_run_at", ASCENDING)],
            ).limit(max(1, int(limit)))
        )
        return [self._clean(row) async for row in rows]

    async def next_horizon_trigger_due_at(self) -> datetime | None:
        rows = (
            self.horizon_triggers.find({"status": "pending"}, sort=[("next_run_at", ASCENDING)])
            .limit(1)
        )
        async for row in rows:
            return row.get("next_run_at")
        return None

    async def mark_horizon_trigger_running(
        self, trigger_id: str, *, boot_id: str | None = None
    ) -> dict[str, Any] | None:
        """Toma atomica del disparador. Devuelve None si otro ya lo tomo.

        Con ``boot_id`` (Agenda del kernel, ticket #567) la toma ademas sella el
        campo aditivo opcional ``claimed_boot_id`` para que ``recover_*_for_boot``
        libere por propiedad de arranque en vez de por edad. Sin ``boot_id`` la
        toma es la de siempre.
        """
        now = datetime.now(timezone.utc)
        claimed: dict[str, Any] = {
            "status": "running",
            "started_at": now,
            "updated_at": now,
        }
        if boot_id is not None:
            claimed["claimed_boot_id"] = boot_id
        row = await self.horizon_triggers.find_one_and_update(
            {"trigger_id": trigger_id, "status": "pending"},
            {"$set": claimed},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def patch_horizon_trigger(
        self, trigger_id: str, updates: dict[str, Any], *, boot_id: str | None = None
    ) -> dict[str, Any] | None:
        """Aplica cambios. Con ``boot_id``, solo si la toma sigue siendo de este arranque.

        La valla es ``(status=running, claimed_boot_id)``: un settle viejo no puede
        cerrar una toma que la recuperacion ya libero. Sin ``boot_id`` el parche es
        el de siempre (bucle aislado y caminos sin reclamar).
        """
        payload = dict(updates)
        payload.pop("_id", None)
        payload["updated_at"] = datetime.now(timezone.utc)
        query: dict[str, Any] = {"trigger_id": trigger_id}
        if boot_id is not None:
            query["status"] = "running"
            query["claimed_boot_id"] = boot_id
        row = await self.horizon_triggers.find_one_and_update(
            query,
            {"$set": payload},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def list_horizon_triggers(
        self, user_id: str, *, statuses: list[str] | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"user_id": user_id}
        if statuses:
            query["status"] = {"$in": statuses}
        rows = (
            self.horizon_triggers.find(query, sort=[("next_run_at", ASCENDING)])
            .limit(max(1, int(limit)))
        )
        return [self._clean(row) async for row in rows]

    async def recover_stale_horizon_triggers(self, cutoff: datetime) -> int:
        """Devuelve a la cola lo que quedo a medias por una caida.

        Un disparador en ``running`` mas viejo que el margen pertenece a un
        proceso que ya no existe. Se reintenta con la espera creciente que
        corresponda, o se declara si ya agoto sus intentos.
        """
        now = datetime.now(timezone.utc)
        stale = self.horizon_triggers.find({"status": "running", "started_at": {"$lt": cutoff}})
        recovered = 0
        async for row in stale:
            attempts = int(row.get("attempts") or 0) + 1
            max_attempts = int(row.get("max_attempts") or 3)
            exhausted = attempts >= max_attempts
            await self.horizon_triggers.update_one(
                {"trigger_id": row.get("trigger_id")},
                {
                    "$set": {
                        "status": "failed" if exhausted else "pending",
                        "attempts": attempts,
                        "next_run_at": now,
                        "last_error": "recovered_after_restart",
                        "updated_at": now,
                    }
                },
            )
            recovered += 1
        return recovered

    async def recover_horizon_triggers_for_boot(
        self, boot_id: str, *, now: datetime | None = None
    ) -> int:
        """Libera las tomas de otro arranque, sin umbral de edad (ticket #567).

        La Agenda Horizon la llama una vez desde ``recover_at_boot`` con el
        ``boot_id`` fresco del kernel: con instancia unica por flock, todo
        ``running`` de otro arranque esta huerfano al instante (D3 de
        TASK-2026-00441). ``$ne`` tambien iguala documentos sin
        ``claimed_boot_id`` (tomas del bucle aislado o manuales). Misma
        liquidacion que ``recover_stale_*``: un intento mas, se declara al
        agotar, y un solo catch-up (``next_run_at=ahora``).
        """
        moment = now or datetime.now(timezone.utc)
        recovered = 0
        stale = self.horizon_triggers.find(
            {"status": "running", "claimed_boot_id": {"$ne": boot_id}}
        )
        async for row in stale:
            attempts = int(row.get("attempts") or 0) + 1
            max_attempts = int(row.get("max_attempts") or 3)
            exhausted = attempts >= max_attempts
            await self.horizon_triggers.update_one(
                {"trigger_id": row.get("trigger_id"), "status": "running"},
                {
                    "$set": {
                        "status": "failed" if exhausted else "pending",
                        "attempts": attempts,
                        "next_run_at": moment,
                        "claimed_boot_id": None,
                        "last_error": "recovered_after_restart",
                        "updated_at": moment,
                    }
                },
            )
            recovered += 1
        return recovered

    async def expire_horizon_triggers(self, now: datetime) -> int:
        """Descarta avisos obsoletos (seccion 9.7) en vez de ejecutarlos."""
        result = await self.horizon_triggers.update_many(
            {
                "status": "pending",
                "expires_at": {"$ne": None, "$lte": now},
            },
            {
                "$set": {
                    "status": "expired",
                    "finished_at": now,
                    "last_error": "expired_before_run",
                    "updated_at": now,
                }
            },
        )
        return int(result.modified_count or 0)

    # ------------------------- Horizon: acciones -------------------------

    async def get_horizon_action(self, action_id: str) -> dict[str, Any] | None:
        row = await self.horizon_actions.find_one({"action_id": action_id})
        return self._clean(row)

    async def get_horizon_action_by_task_id(
        self, user_id: str, task_id: str
    ) -> dict[str, Any] | None:
        row = await self.horizon_actions.find_one({"user_id": user_id, "task_id": task_id})
        return self._clean(row)

    async def patch_horizon_action(
        self, action_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        payload = dict(updates)
        payload.pop("_id", None)
        payload["updated_at"] = datetime.now(timezone.utc)
        row = await self.horizon_actions.find_one_and_update(
            {"action_id": action_id},
            {"$set": payload},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    # ---------------- Research jobs (TASK-2026-00056 / 00058) ----------------
    # Un job de research NO es un ticket de negocio: ninguna de estas operaciones
    # escribe en ``tasks`` ni pasa por ``_notify_status_observer``. Deliberadamente
    # separado, porque mezclarlos haria que un ciclo automatico creara tickets.

    async def create_research_job(self, doc: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Inserta un job. Devuelve ``(documento, creado)``.

        Idempotencia: misma clave + mismo fingerprint devuelve el original; misma
        clave + fingerprint incompatible lanza conflicto (no es una segunda
        ejecucion). Sin clave se genera una identidad nueva y no colisiona con nadie.
        """
        payload = dict(doc)
        payload.pop("_id", None)
        try:
            await self.research_jobs.insert_one(payload)
            return self._clean(dict(payload)), True
        except DuplicateKeyError:
            existing = await self._find_research_job_by_scope(
                project_key=payload.get("project_key"),
                owner_id=payload.get("owner_id"),
                purpose=payload.get("purpose"),
                idempotency_key=payload.get("idempotency_key"),
            )
            if existing is None:
                # La colision no vino de la clave idempotente (p. ej. research_id
                # repetido): no es una deduplicacion, es un fallo real.
                raise
            if existing.get("request_fingerprint") != payload.get("request_fingerprint"):
                raise ResearchIdempotencyConflict(
                    "La clave idempotente ya existe con un payload distinto"
                )
            return existing, False

    async def get_research_job(self, research_id: str) -> dict[str, Any] | None:
        return self._clean(await self.research_jobs.find_one({"research_id": research_id}))

    async def find_research_job_by_idempotency(
        self,
        *,
        project_key: str,
        owner_id: str,
        purpose: str,
        idempotency_key: str | None,
    ) -> dict[str, Any] | None:
        return await self._find_research_job_by_scope(
            project_key=project_key,
            owner_id=owner_id,
            purpose=purpose,
            idempotency_key=idempotency_key,
        )

    async def _find_research_job_by_scope(
        self,
        *,
        project_key: str | None,
        owner_id: str | None,
        purpose: str | None,
        idempotency_key: str | None,
    ) -> dict[str, Any] | None:
        if not idempotency_key:
            # Sin clave no hay identidad idempotente que buscar: dos consultas nuevas
            # iguales son dos jobs distintos por diseno.
            return None
        row = await self.research_jobs.find_one(
            {
                "project_key": project_key,
                "owner_id": owner_id,
                "purpose": purpose,
                "idempotency_key": idempotency_key,
            }
        )
        return self._clean(row)

    async def transition_research_job(
        self,
        research_id: str,
        new_status: ResearchJobStatus | str,
        *,
        updates: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Transicion por CAS: valida la tabla y no pisa una carrera.

        Devuelve el documento nuevo, o ``None`` si el job no existe o si otro
        escritor gano la carrera (el estado ya no era el leido).
        """
        current = await self.get_research_job(research_id)
        if current is None:
            return None
        current_status = ResearchJobStatus(current["status"])
        target = ResearchJobStatus(new_status)
        if not can_transition(current_status, target):
            raise ResearchTransitionError(
                f"Transicion no permitida {current_status.value} -> {target.value}"
            )
        now = datetime.now(timezone.utc)
        payload: dict[str, Any] = {"status": target.value, "updated_at": now}
        if target is ResearchJobStatus.RUNNING and not current.get("started_at"):
            payload["started_at"] = now
        if target.value in {s.value for s in TERMINAL_STATUSES}:
            payload["finished_at"] = now
            retention_days = int(getattr(self._settings, "RESEARCH_JOB_RETENTION_DAYS", 0) or 0)
            if retention_days > 0:
                # TTL de campo solo-terminal: un job vivo no tiene ``expires_at``.
                payload["expires_at"] = now + timedelta(days=retention_days)
        if updates:
            payload.update(updates)
        payload.pop("_id", None)
        row = await self.research_jobs.find_one_and_update(
            {"research_id": research_id, "status": current_status.value},
            {"$set": payload},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def patch_research_job(
        self, research_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        payload = dict(updates)
        payload.pop("_id", None)
        payload.pop("status", None)  # el estado solo cambia por transicion validada
        payload["updated_at"] = datetime.now(timezone.utc)
        row = await self.research_jobs.find_one_and_update(
            {"research_id": research_id},
            {"$set": payload},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def claim_next_research_job(
        self,
        *,
        lease_owner: str,
        lease_seconds: int,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Toma atomica de un job encolado.

        ``find_one_and_update`` evita que dos despachadores tomen el mismo job. No
        limita por si solo la concurrencia global: eso es un slot que administra el
        servicio.
        """
        moment = now or datetime.now(timezone.utc)
        row = await self.research_jobs.find_one_and_update(
            {"status": ResearchJobStatus.QUEUED.value},
            {
                "$set": {
                    "status": ResearchJobStatus.RUNNING.value,
                    "lease_owner": lease_owner,
                    "lease_expires_at": moment + timedelta(seconds=lease_seconds),
                    "started_at": moment,
                    "updated_at": moment,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("created_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def list_research_jobs_with_expired_lease(
        self, cutoff: datetime, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Jobs `running` cuya concesion vencio: candidatos a recuperacion tras un crash.

        Acotado por ``limit``: es recuperacion de arranque, no un barrido periodico.
        """
        rows = self.research_jobs.find(
            {
                "status": ResearchJobStatus.RUNNING.value,
                "lease_expires_at": {"$lte": cutoff},
            },
            sort=[("lease_expires_at", ASCENDING)],
        ).limit(limit)
        return [self._clean(row) async for row in rows]

    async def patch_research_job_heartbeat(
        self, research_id: str, *, lease_owner: str, lease_seconds: int
    ) -> bool:
        """Renueva la concesion solo si sigue siendo nuestra (fencing por owner)."""
        now = datetime.now(timezone.utc)
        result = await self.research_jobs.update_one(
            {
                "research_id": research_id,
                "status": ResearchJobStatus.RUNNING.value,
                "lease_owner": lease_owner,
            },
            {"$set": {"lease_expires_at": now + timedelta(seconds=lease_seconds), "updated_at": now}},
        )
        return bool(getattr(result, "modified_count", 0))

    # --------------- Research schedules (TASK-2026-00068) ---------------
    # Igual que los jobs: nada de esto escribe en ``tasks`` ni pasa por el observador
    # de Jardal ERP. Un tick de schedule es ejecucion, no un ticket de negocio.

    async def create_research_schedule(
        self, doc: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Inserta un schedule. Devuelve ``(documento, creado)``.

        Idempotente por ``dedupe_key`` (indice parcial) y por ``schedule_id``. Volver a
        crear el mismo schedule devuelve el existente; el store decide si el spec
        incompatible es un conflicto.
        """
        payload = dict(doc)
        payload.pop("_id", None)
        try:
            await self.research_schedules.insert_one(dict(payload))
            return self._clean(dict(payload)), True
        except DuplicateKeyError:
            existing = await self._find_research_schedule_by_dedupe(payload.get("dedupe_key"))
            if existing is None:
                existing = await self.get_research_schedule(payload.get("schedule_id"))
            if existing is None:
                raise
            return existing, False

    async def get_research_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        return self._clean(await self.research_schedules.find_one({"schedule_id": schedule_id}))

    async def _find_research_schedule_by_dedupe(
        self, dedupe_key: str | None
    ) -> dict[str, Any] | None:
        if not dedupe_key:
            return None
        return self._clean(await self.research_schedules.find_one({"dedupe_key": dedupe_key}))

    async def find_research_schedule_by_dedupe(
        self, dedupe_key: str | None
    ) -> dict[str, Any] | None:
        return await self._find_research_schedule_by_dedupe(dedupe_key)

    async def list_research_schedules(
        self,
        *,
        project_key: str | None = None,
        owner_id: str | None = None,
        statuses: list[str] | None = None,
        limit: int = 50,
        workflows: list[str] | None = None,
        created_by_consumer: str | None = None,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {}
        if project_key is not None:
            query["project_key"] = project_key
        if owner_id is not None:
            query["owner_id"] = owner_id
        if statuses:
            query["status"] = {"$in": list(statuses)}
        if workflows:
            query["workflow"] = {"$in": list(workflows)}
        if created_by_consumer is not None:
            query["created_by_consumer"] = created_by_consumer
        rows = (
            self.research_schedules.find(query, sort=[("next_run_at", ASCENDING)])
            .limit(max(1, int(limit)))
        )
        return [self._clean(row) async for row in rows]

    async def claim_next_research_schedule(
        self,
        *,
        lease_owner: str,
        lease_seconds: int,
        now: datetime | None = None,
        boot_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Toma atomica del schedule vencido. Devuelve None si no hay ninguno.

        La condicion es ``(status=active, run_state=idle, next_run_at <= now)`` y la
        mutacion ocurre en la **misma** operacion sobre el **mismo** documento: dos
        dispatchers no pueden tomar la misma ocurrencia. ``scheduled_for`` congela el
        vencimiento ejecutado y el ``fencing_token`` se incrementa para que un ejecutor
        viejo no cierre una toma que ya no es suya.

        Con ``boot_id`` (Agenda del kernel, ticket #564) la toma ademas sella el
        campo aditivo opcional ``claimed_boot_id`` para que ``recover_*_for_boot``
        libere por propiedad de arranque en vez de por edad. Sin ``boot_id`` el
        pipeline es el de siempre.
        """
        moment = now or datetime.now(timezone.utc)
        claimed: dict[str, Any] = {
            "run_state": "running",
            "lease_owner": lease_owner,
            "lease_expires_at": moment + timedelta(seconds=lease_seconds),
            # Retry/recovery keeps the original occurrence identity.
            "scheduled_for": {"$ifNull": ["$scheduled_for", "$next_run_at"]},
            "fencing_token": {"$add": [{"$ifNull": ["$fencing_token", 0]}, 1]},
            "updated_at": moment,
        }
        if boot_id is not None:
            claimed["claimed_boot_id"] = boot_id
        row = await self.research_schedules.find_one_and_update(
            {
                "status": "active",
                "run_state": "idle",
                "next_run_at": {"$lte": moment},
            },
            [{"$set": claimed}],
            sort=[("next_run_at", ASCENDING), ("priority", DESCENDING)],
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def patch_research_schedule(
        self,
        schedule_id: str,
        updates: dict[str, Any],
        *,
        lease_owner: str | None = None,
        fencing_token: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Aplica cambios. Con fencing, solo si la toma sigue siendo la de este ejecutor."""
        payload = dict(updates)
        payload.pop("_id", None)
        payload["updated_at"] = now or datetime.now(timezone.utc)
        query: dict[str, Any] = {"schedule_id": schedule_id}
        if lease_owner is not None:
            query["lease_owner"] = lease_owner
            query["run_state"] = "running"
        if fencing_token is not None:
            query["fencing_token"] = int(fencing_token)
        row = await self.research_schedules.find_one_and_update(
            query, {"$set": payload}, return_document=ReturnDocument.AFTER
        )
        return self._clean(row)

    async def set_research_schedule_status(
        self,
        schedule_id: str,
        status: str,
        *,
        now: datetime | None = None,
        reason: str | None = None,
    ) -> dict[str, Any] | None:
        """Pausa, reanuda o cancela. Cancelar libera el lease para no dejar colgado.

        ``reason`` explica por que el sistema (no el owner) detuvo la suscripcion, p. ej.
        ``access_revoked``. Reanudar lo limpia: un motivo viejo no describe el estado.
        """
        moment = now or datetime.now(timezone.utc)
        payload: dict[str, Any] = {
            "status": status,
            "status_reason": reason,
            "updated_at": moment,
        }
        if status == "cancelled":
            payload["run_state"] = "idle"
            payload["lease_owner"] = None
            payload["lease_expires_at"] = None
            # Un schedule cancelado libera su identidad: volver a suscribirse a lo mismo crea
            # una suscripcion nueva en lugar de devolver la cancelada como "idempotente". El
            # indice es parcial sobre strings, asi que ``None`` lo saca de la unicidad.
            payload["dedupe_key"] = None
        # Los terminales son estables: una pausa tardia (p. ej. tras un tick en vuelo) no
        # puede resucitar un schedule ya cancelado o expirado. La condicion va en la misma
        # operacion que la mutacion; no hay lectura previa que pueda quedar vieja.
        row = await self.research_schedules.find_one_and_update(
            {"schedule_id": schedule_id, "status": {"$nin": ["cancelled", "expired"]}},
            {"$set": payload},
            return_document=ReturnDocument.AFTER,
        )
        return self._clean(row)

    async def next_research_schedule_due_at(self) -> datetime | None:
        """Proximo vencimiento de un schedule activo, sin despertar ni ejecutar nada."""
        rows = (
            self.research_schedules.find(
                {"status": "active", "run_state": "idle"},
                sort=[("next_run_at", ASCENDING)],
            ).limit(1)
        )
        async for row in rows:
            return row.get("next_run_at")
        return None

    async def recover_stale_research_schedules(
        self, cutoff: datetime, *, now: datetime | None = None
    ) -> int:
        """Recupera **solo** leases vencidas al arrancar, con **un** catch-up util."""
        moment = now or datetime.now(timezone.utc)
        recovered = 0
        stale = self.research_schedules.find(
            {"run_state": "running", "lease_expires_at": {"$lte": cutoff}}
        )
        async for row in stale:
            patch: dict[str, Any] = {
                "run_state": "idle",
                "lease_owner": None,
                "lease_expires_at": None,
                # La reentrega no se afirma como exactly-once: el handler debe reconciliar
                # el cursor/la adquisicion antes de repetir gasto.
                "pending_reconcile": True,
                "last_error": "recovered_after_restart",
                "updated_at": moment,
            }
            next_at = row.get("next_run_at")
            if next_at is not None and next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)
            if row.get("status") == "active" and (next_at is None or next_at <= moment):
                # Un solo catch-up: se ejecuta una vez ahora y el posterior vencimiento
                # queda futuro, en vez de una rafaga por cada intervalo perdido.
                patch["next_run_at"] = moment
            await self.research_schedules.update_one(
                {"schedule_id": row.get("schedule_id"), "run_state": "running"},
                {"$set": patch},
            )
            recovered += 1
        return recovered

    async def recover_research_schedules_for_boot(
        self, boot_id: str, *, now: datetime | None = None
    ) -> int:
        """Libera las tomas de otro arranque, sin umbral de edad (ticket #564).

        La Agenda research la llama una vez desde ``recover_at_boot`` con el
        ``boot_id`` fresco del kernel: con instancia unica por flock, todo
        ``running`` de otro arranque esta huerfano al instante (D3 de
        TASK-2026-00441). ``$ne`` tambien iguala documentos sin
        ``claimed_boot_id`` (tomas del scheduler viejo o manuales). Un solo
        catch-up por elemento atrasado, como ``recover_stale_*``.
        """
        moment = now or datetime.now(timezone.utc)
        recovered = 0
        stale = self.research_schedules.find(
            {"run_state": "running", "claimed_boot_id": {"$ne": boot_id}}
        )
        async for row in stale:
            patch: dict[str, Any] = {
                "run_state": "idle",
                "lease_owner": None,
                "lease_expires_at": None,
                "claimed_boot_id": None,
                # La reentrega no se afirma como exactly-once: el handler debe reconciliar
                # el cursor/la adquisicion antes de repetir gasto.
                "pending_reconcile": True,
                "last_error": "recovered_after_restart",
                "updated_at": moment,
            }
            next_at = row.get("next_run_at")
            if next_at is not None and next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)
            if row.get("status") == "active" and (next_at is None or next_at <= moment):
                # Un solo catch-up: se ejecuta una vez ahora y el posterior vencimiento
                # queda futuro, en vez de una rafaga por cada intervalo perdido.
                patch["next_run_at"] = moment
            await self.research_schedules.update_one(
                {"schedule_id": row.get("schedule_id"), "run_state": "running"},
                {"$set": patch},
            )
            recovered += 1
        return recovered

    async def expire_research_schedules(self, now: datetime) -> int:
        """Expira schedules vencidos sin borrarlos: un TTL borraria activos."""
        result = await self.research_schedules.update_many(
            {"status": "active", "expires_at": {"$ne": None, "$lte": now}},
            # Expirar tambien libera la identidad (ver ``set_research_schedule_status``).
            {"$set": {"status": "expired", "dedupe_key": None, "updated_at": now}},
        )
        return int(getattr(result, "modified_count", 0) or 0)

    # --------------- Research watch events (TASK-2026-00069) ---------------
    # Un evento es un item de una fuente vigilada que el tick ya vio. Es la autoridad
    # de dedup y la cola de admision: nada de esto toca ``tasks``.

    async def find_research_watch_events_by_item(
        self, subscription_id: str, item_keys: list[str]
    ) -> list[dict[str, Any]]:
        """Eventos ya vistos para esos items (todas sus versiones de contenido)."""
        if not item_keys:
            return []
        rows = self.research_watch_events.find(
            {"subscription_id": subscription_id, "item_key": {"$in": list(item_keys)}}
        )
        return [self._clean(row) async for row in rows]

    async def insert_research_watch_events(self, docs: list[dict[str, Any]]) -> list[str]:
        """Inserta eventos nuevos y devuelve los ``event_key`` que **si** se insertaron.

        Un solo viaje (``insert_many`` desordenado) en vez de uno por evento: un baseline de
        cientos de items no debe consumir el lease del tick. Idempotente: un evento que ya
        existe (reentrega tras un crash) se ignora por la clave unica sin abortar el resto.
        """
        payloads = []
        for doc in docs:
            payload = dict(doc)
            payload.pop("_id", None)
            payloads.append(payload)
        if not payloads:
            return []
        try:
            await self.research_watch_events.insert_many(payloads, ordered=False)
            return [str(p["event_key"]) for p in payloads]
        except BulkWriteError as exc:
            errors = (exc.details or {}).get("writeErrors") or []
            if any(error.get("code") != 11000 for error in errors):
                raise  # solo los duplicados son esperables; cualquier otra cosa es un fallo real
            failed = {int(error["index"]) for error in errors}
            return [str(p["event_key"]) for index, p in enumerate(payloads) if index not in failed]

    async def touch_research_watch_events(
        self,
        subscription_id: str,
        event_keys: list[str],
        *,
        seen_at: datetime,
        expires_at: datetime | None,
    ) -> int:
        """TTL deslizante: un item que sigue en la fuente no caduca como "nuevo"."""
        if not event_keys:
            return 0
        update: dict[str, Any] = {"last_seen_at": seen_at}
        if expires_at is not None:
            update["expires_at"] = expires_at
        result = await self.research_watch_events.update_many(
            {"subscription_id": subscription_id, "event_key": {"$in": list(event_keys)}},
            {"$set": update},
        )
        return int(getattr(result, "modified_count", 0) or 0)

    async def list_pending_research_watch_events(
        self, subscription_id: str, limit: int
    ) -> list[dict[str, Any]]:
        """Eventos por admitir, del mas viejo al mas nuevo: no se saltan items."""
        rows = (
            self.research_watch_events.find(
                {"subscription_id": subscription_id, "status": "pending"},
                sort=[("first_seen_at", ASCENDING), ("event_key", ASCENDING)],
            )
            .limit(max(1, int(limit)))
        )
        return [self._clean(row) async for row in rows]

    async def count_research_watch_events(
        self, subscription_id: str, *, status: str | None = None
    ) -> int:
        query: dict[str, Any] = {"subscription_id": subscription_id}
        if status is not None:
            query["status"] = status
        return int(await self.research_watch_events.count_documents(query))

    async def mark_research_watch_events(
        self,
        subscription_id: str,
        event_keys: list[str],
        status: str,
        *,
        research_id: str | None = None,
        only_from: str | None = None,
        now: datetime | None = None,
    ) -> int:
        """Cambia el estado de un lote. ``only_from`` evita pisar un estado ya decidido."""
        if not event_keys:
            return 0
        query: dict[str, Any] = {
            "subscription_id": subscription_id,
            "event_key": {"$in": list(event_keys)},
        }
        if only_from is not None:
            query["status"] = only_from
        update: dict[str, Any] = {
            "status": status,
            "updated_at": now or datetime.now(timezone.utc),
        }
        if research_id is not None:
            update["research_id"] = research_id
        result = await self.research_watch_events.update_many(query, {"$set": update})
        return int(getattr(result, "modified_count", 0) or 0)

    async def drop_pending_research_watch_events(
        self, subscription_id: str, *, now: datetime | None = None
    ) -> int:
        """Descarta lo no admitido (al cancelar): un job ya admitido no se toca."""
        result = await self.research_watch_events.update_many(
            {"subscription_id": subscription_id, "status": "pending"},
            {"$set": {"status": "dropped", "updated_at": now or datetime.now(timezone.utc)}},
        )
        return int(getattr(result, "modified_count", 0) or 0)

    async def list_research_watch_events(
        self,
        subscription_id: str,
        *,
        statuses: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"subscription_id": subscription_id}
        if statuses:
            query["status"] = {"$in": list(statuses)}
        rows = (
            self.research_watch_events.find(query, sort=[("first_seen_at", DESCENDING)])
            .limit(max(1, int(limit)))
        )
        return [self._clean(row) async for row in rows]

    @staticmethod
    def _clean(doc: dict[str, Any] | None) -> dict[str, Any] | None:
        if doc is None:
            return None
        doc.pop("_id", None)
        return doc
