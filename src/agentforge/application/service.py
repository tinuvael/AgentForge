"""One composition root and shared application operations for external adapters."""

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from importlib.metadata import version
from typing import Literal
from uuid import UUID

from sqlalchemy import Engine

from agentforge.agents import Agent, AgentRuntime, repository_toolset
from agentforge.application.companion import CompanionQueries
from agentforge.application.contracts import (
    AgentInfo,
    AgentsPage,
    Capabilities,
    ExecutionSummary,
    ProjectInfo,
    ProjectsPage,
    Status,
    TaskProgress,
    TaskSnapshot,
    WorkerInfo,
    WorkersPage,
)
from agentforge.application.councils import CouncilService
from agentforge.application.dashboard import DashboardQueries
from agentforge.application.definitions import shipped_agents
from agentforge.application.errors import ServiceError
from agentforge.coding.config import load_coding
from agentforge.coding.service import CodingWorkspaceManager
from agentforge.coding.tools import coding_toolset
from agentforge.core.capabilities import describe
from agentforge.core.inference import Provider
from agentforge.core.policy import DEFAULT_TASK_POLICY, TaskPolicy
from agentforge.db.coding import WorkspaceRepository
from agentforge.db.councils import CouncilRepository
from agentforge.db.database import create_database_engine, create_session_factory
from agentforge.db.diagnostics import DiagnosticsRepository
from agentforge.db.index import IndexRepository
from agentforge.db.projects import ProjectRepository
from agentforge.db.resources import ResourceRepository
from agentforge.db.specialists import SpecialistRepository
from agentforge.db.tasks import TaskRepository
from agentforge.db.telemetry import TelemetryRepository
from agentforge.index.service import ProjectIndex
from agentforge.projects.service import ProjectRegistry
from agentforge.providers.factory import create_providers
from agentforge.specialists.models import load_specialists
from agentforge.specialists.service import SpecialistService
from agentforge.tasks.engine import TaskEngine
from agentforge.tasks.models import TERMINAL_STATES, Task
from agentforge.tasks.observation import Notice, ObservationUnavailable, task_timeline
from agentforge.telemetry.service import TelemetryService
from agentforge.tools.service import RepositoryTools
from agentforge.workers.config import WorkersConfig, load_workers
from agentforge.workers.diagnostic_service import WorkerDiagnosticsService
from agentforge.workers.policy import WorkerPolicy, literal_loopback


def snapshot(task: Task) -> TaskSnapshot:
    result = task.execution_result
    return TaskSnapshot(
        **{
            name: getattr(task, name)
            for name in TaskSnapshot.model_fields
            if name != "execution_summary"
        },
        execution_summary=ExecutionSummary(
            steps=result.steps,
            tool_call_count=result.tool_call_count,
            tool_output_bytes=result.tool_output_bytes,
        )
        if result
        else None,
    )


class Application:
    """Construct once, start once, close once. No migrations or health probes.

    The Database Engine passed here is owned by this application. TaskEngine's
    per-database kernel lock also rejects independently composed executors.
    """

    def __init__(
        self,
        database: Engine,
        workers: WorkersConfig,
        *,
        agents: Sequence[Agent] | None = None,
        coding_config=None,
        specialist_config=None,
        providers: Mapping[str, Provider] | None = None,
        concurrency: int = 1,
    ):
        agents = (
            tuple(agents)
            if agents is not None
            else shipped_agents(
                coding_enabled=coding_config is not None,
                ssh_codex_enabled=any(w.kind == "ssh_codex" for w in workers.workers),
            )
        )
        self.database = database
        sessions = create_session_factory(database)
        self.projects = ProjectRegistry(ProjectRepository(sessions))
        self.index = ProjectIndex(self.projects, IndexRepository(sessions))
        self.repository_tools = RepositoryTools(self.projects)
        self.specialists = (
            SpecialistService(
                specialist_config, SpecialistRepository(sessions), self.projects
            )
            if specialist_config is not None
            else None
        )
        self.coding = (
            CodingWorkspaceManager(
                self.projects, WorkspaceRepository(sessions), coding_config
            )
            if coding_config
            else None
        )
        self.telemetry = TelemetryService(TelemetryRepository(sessions))
        # Discovery and execution consume the same definitions, not MCP copies.
        self._workers = {w.id: w for w in workers.workers}
        self._agents = {a.id: a for a in agents}
        self._agent_info = tuple(
            AgentInfo(
                agent_id=a.id,
                name=a.name,
                description=a.description[:2000],
                allowed_tools=a.allowed_tools,
                limits=a.limits,
                workspace_mode=a.workspace_mode,
            )
            for a in sorted(agents, key=lambda a: a.id)
        )
        # Only composed resources are owned here; injected Providers retain caller
        # ownership. Factory constructors are lazy, without open HTTP resources.
        self._owned_providers = create_providers(workers) if providers is None else {}
        self.worker_diagnostics = WorkerDiagnosticsService(
            workers,
            providers if providers is not None else self._owned_providers,
            DiagnosticsRepository(sessions),
        )
        self.worker_policy = WorkerPolicy(
            workers,
            self.projects,
            ResourceRepository(sessions),
            self.worker_diagnostics,
        )
        self._worker_info = tuple(
            WorkerInfo(
                worker_id=w.id,
                kind=w.kind,
                provider=w.provider,
                model=w.model,
                context_window=w.context_window,
                supports_tools=w.supports_tools,
                supports_streaming=w.supports_streaming,
                deployment_label=w.deployment_label,
                capabilities=describe(w),
                trust=self.worker_policy.trust(w),
                provider_connection=w.provider_connection or "inline:" + w.id,
            )
            for w in sorted(workers.workers, key=lambda w: w.id)
        )
        runtime = AgentRuntime(
            worker_policy=self.worker_policy,
            projects=self.projects,
            workers=workers,
            agents=agents,
            providers=providers if providers is not None else self._owned_providers,
            tools=repository_toolset(self.index, self.repository_tools),
            coding_tools=coding_toolset() if self.coding else None,
        )
        task_repository = TaskRepository(sessions)
        self.tasks = TaskEngine(
            task_repository,
            runtime,
            concurrency=concurrency,
            workspaces=self.coding,
            specialists=self.specialists,
            specialist_repository=SpecialistRepository(sessions),
        )
        if self.specialists is not None:
            self.specialists.engine = self.tasks
        from agentforge.db.workflows import WorkflowRepository
        from agentforge.workflows.service import WorkflowService

        self.workflows = WorkflowService(self, WorkflowRepository(sessions))
        self.tasks.workflows = self.workflows
        self.councils = CouncilService(
            CouncilRepository(sessions),
            self.tasks,
            self.projects,
            self._agents,
            self._workers,
            self.telemetry,
        )
        self.dashboard = DashboardQueries(self.projects, self.tasks, self.telemetry)
        self.companion = CompanionQueries(self)
        self._started = False
        self._closed = False
        self._shutdown_task: asyncio.Task | None = None

    @classmethod
    def from_config(
        cls,
        *,
        database_url: str,
        workers_path: str,
        concurrency: int = 1,
        coding_path: str | None = None,
        specialists_path: str | None = None,
    ):
        workers = load_workers(workers_path)
        database = create_database_engine(database_url)
        try:
            return cls(
                database,
                workers,
                concurrency=concurrency,
                coding_config=load_coding(coding_path) if coding_path else None,
                specialist_config=load_specialists(specialists_path)
                if specialists_path
                else None,
            )
        except BaseException:
            database.dispose()
            raise

    async def start(self):
        if self._closed:
            raise ServiceError("service_unavailable")
        if not self._started:
            try:
                await self.tasks.start()  # Includes interrupted-task recovery, once.
            except BaseException:
                await self.close()
                raise
            self._started = True

    async def _shutdown(self):
        try:
            try:
                await self.worker_diagnostics.close()
            finally:
                await self.tasks.close()
        finally:
            try:
                results = await asyncio.gather(
                    *(
                        provider.aclose()
                        for provider in self._owned_providers.values()
                        if hasattr(provider, "aclose")
                    ),
                    return_exceptions=True,
                )
                if any(isinstance(result, BaseException) for result in results):
                    raise ServiceError("service_unavailable")
            finally:
                self.database.dispose()

    async def close(self):
        self._closed = True
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown())
        # Shield both executor cleanup and database disposal from client disconnect.
        await asyncio.shield(self._shutdown_task)

    def status(self) -> Status:
        counts = self.tasks.active_counts()
        available = self.tasks.available
        return Status(
            available=available,
            task_engine_available=available,
            version=version("agentforge"),
            project_count=self.projects.count_projects(),
            worker_count=len(self._workers),
            agent_count=len(self._agents),
            queued_tasks=counts.get("queued", 0),
            running_tasks=counts.get("running", 0),
        )

    def capabilities(self) -> Capabilities:
        return Capabilities(
            responsibility=(
                "Durable execution/control plane; the external "
                "director evaluates results."
            ),
            worker_selection="explicit_project_agent_worker_required",
            task_operations=("delegate_task", "get_task", "watch_task", "cancel_task"),
            council_operations=("delegate_council", "get_council", "cancel_council"),
            coding_operations=(
                "get_coding_workspace",
                "get_coding_diff",
                "cleanup_coding_workspace",
            )
            if self.coding
            else (),
            workflow_operations=(
                "submit_workflow",
                "get_workflow",
                "pause_workflow",
                "resume_workflow",
                "cancel_workflow",
            ),
            specialist_operations=(
                "list_specialist_tools",
                "submit_tool_job",
                "get_tool_job",
                "cancel_tool_job",
                "list_artifacts",
                "inspect_artifact",
                "retrieve_artifact",
            )
            if self.specialists
            else (),
            repository_access="central_host_agent_allowlisted_isolated_write"
            if self.coding
            else "central_host_agent_allowlisted_read_only",
            telemetry="terminal_task_status_only; metrics_via_python_service",
            limitations=(
                "No routing, ranking, fallback, judging or answer sharing.",
                "Worker capabilities are configuration, not observed availability.",
                "Delegation submits asynchronously; the director watches, "
                "polls or cancels.",
                "Repository tools require POSIX descriptors or native Windows "
                "local NTFS handles; unsupported filesystems fail closed.",
                "Ollama and the text/tool Chat Completions protocol are shipped.",
                "Trusted stdio or authenticated HTTP; one process per database, no "
                "distributed lease.",
                "No raw trace, reasoning, raw responses or telemetry analytics "
                "over MCP.",
            ),
        )

    def list_projects(self, *, limit: int = 100, offset: int = 0) -> ProjectsPage:
        # Registry only. No disk discovery, Git subprocesses, index scan or file reads.
        values = self.projects.list_projects(limit=limit + 1, offset=offset)
        return ProjectsPage(
            projects=tuple(
                ProjectInfo(
                    project_id=p.id,
                    name=p.name,
                    root_path=str(p.root_path),
                    created_at=p.created_at,
                )
                for p in values[:limit]
            ),
            next_offset=offset + limit if len(values) > limit else None,
        )

    def submit_workflow(self, **fields):
        return self.workflows.submit(**fields)

    def get_workflow(self, *, workflow_id):
        return self.workflows.repository.get(workflow_id)

    def pause_workflow(self, *, workflow_id):
        return self.workflows.control(workflow_id, "pause")

    def resume_workflow(self, *, workflow_id):
        return self.workflows.control(workflow_id, "resume")

    def cancel_workflow(self, *, workflow_id):
        return self.workflows.control(workflow_id, "cancel")

    def specialist_service(self):
        if self.specialists is None:
            raise ServiceError("specialist_unavailable")
        return self.specialists

    def list_specialist_tools(self, **fields):
        return self.specialist_service().list_tools(**fields)

    def submit_tool_job(self, **fields):
        if not self.tasks.available:
            raise ServiceError("service_unavailable")
        return self.specialist_service().submit(**fields)

    def get_tool_job(self, **fields):
        return self.specialist_service().get(**fields)

    def cancel_tool_job(self, **fields):
        return self.specialist_service().cancel(**fields)

    def list_artifacts(self, **fields):
        return self.specialist_service().artifacts(**fields)

    def inspect_artifact(self, **fields):
        return self.specialist_service().inspect(**fields)

    def retrieve_artifact(self, **fields):
        return self.specialist_service().retrieve(**fields)

    def list_workers(
        self, *, limit: int = 100, offset: int = 0, authorized_ids=None
    ) -> WorkersPage:
        values = tuple(
            w
            for w in self._worker_info
            if authorized_ids is None or w.worker_id in authorized_ids
        )
        return WorkersPage(
            workers=values[offset : offset + limit],
            next_offset=offset + limit if len(values) > offset + limit else None,
        )

    def suggest_workers(self, *, authorized_ids=None, **arguments):
        from agentforge.application.selection import suggest

        return suggest(self, authorized_ids=authorized_ids, **arguments)

    def list_agents(
        self, *, limit: int = 100, offset: int = 0, authorized_ids=None
    ) -> AgentsPage:
        values = tuple(
            a
            for a in self._agent_info
            if authorized_ids is None or a.agent_id in authorized_ids
        )
        return AgentsPage(
            agents=values[offset : offset + limit],
            next_offset=offset + limit if len(values) > offset + limit else None,
        )

    def agent_definition(self, agent_id):
        return self._agents.get(agent_id)

    def local_onboarding_target(self, worker_id):
        worker = self._workers.get(worker_id)
        agent = self.agent_definition("repo_explorer")
        if (
            not agent
            or agent.workspace_mode != "project_readonly"
            or not worker
            or worker.kind != "inference_worker"
            or worker.supports_tools is not True
            or self.worker_policy.trust(worker) != "local"
        ):
            return None
        connection = self.worker_policy.connection(worker)
        endpoint = connection.base_url if connection else worker.endpoint
        # Require a numeric loopback address for onboarding, without DNS aliases.
        if endpoint and endpoint.host != "localhost" and literal_loopback(endpoint):
            return self.worker_policy.binding(worker)["target_fingerprint"]
        return None

    def configuration_counts(self, *, worker_ids, agent_ids):
        return (
            len(set(self._workers).intersection(worker_ids)),
            len(set(self._agents).intersection(agent_ids)),
        )

    def delegate_task(
        self,
        *,
        project_id: UUID,
        agent_id: str,
        worker_id: str,
        task: str,
        client_id: str | None = None,
        task_policy: TaskPolicy = DEFAULT_TASK_POLICY,
        _dispatch_id=None,
        _execution_limits=None,
    ) -> TaskSnapshot:
        if not self.tasks.available:
            raise ServiceError("service_unavailable")
        # Preserve missing/storage error categories.
        self.projects.get_project(project_id)
        if agent_id not in self._agents:
            raise ServiceError("agent_not_found")
        if worker_id not in self._workers:
            raise ServiceError("worker_not_found")
        return snapshot(
            self.tasks.submit(
                project_id=project_id,
                agent_id=agent_id,
                worker_id=worker_id,
                task=task,
                _dispatch_id=_dispatch_id,
                _execution_limits=_execution_limits,
                task_policy=task_policy,
                client_id=client_id,
            )
        )

    def get_task(self, *, task_id: UUID) -> TaskSnapshot:
        return snapshot(self.tasks.get_task(task_id))

    def task_progress(
        self, *, task_id: UUID, observation: Notice | Literal["snapshot"] = "snapshot"
    ) -> TaskProgress:
        task = self.tasks.get_task(task_id)
        timeline, truncated = task_timeline(task, self.tasks.observer)
        terminal = task.state in TERMINAL_STATES
        if observation == "terminal" and not terminal:
            observation = "resync"
        return TaskProgress(
            task_id=task.task_id,
            state=task.state,
            reason=task.reason,
            error_code=task.error_code,
            cancellation_requested=task.cancellation_requested_at is not None,
            terminal=terminal,
            observation="terminal"
            if terminal and observation not in {"shutdown", "unavailable"}
            else observation,
            resync_required=terminal
            or observation
            in {"snapshot", "resync", "terminal", "shutdown", "unavailable"}
            or truncated,
            truncated=truncated,
            timeline=timeline,
        )

    @asynccontextmanager
    async def watch_task(
        self, *, task_id: UUID
    ) -> AsyncIterator[AsyncIterator[TaskProgress]]:
        """Own a bounded subscription; callers must use the async context manager.

        All database reads finish before yielding/waiting. Disconnect/cancellation
        only releases this observer and never cancels the underlying Task.
        """
        initial = self.task_progress(task_id=task_id)
        if initial.terminal:

            async def terminal():
                yield initial

            updates = terminal()
            try:
                yield updates
            finally:
                await updates.aclose()
            return
        try:
            # No await between identity validation and subscription registration.
            with self.tasks.observer.subscribe(initial.task_id) as queue:

                async def progress():
                    while True:
                        notice = await queue.get()
                        current = self.task_progress(
                            task_id=initial.task_id, observation=notice
                        )
                        yield current
                        if current.terminal or notice in {"shutdown", "unavailable"}:
                            return

                updates = progress()
                try:
                    yield updates
                finally:
                    await updates.aclose()
        except ObservationUnavailable:
            raise ServiceError("service_unavailable") from None

    def cancel_task(self, *, task_id: UUID) -> TaskSnapshot:
        return snapshot(self.tasks.cancel_task(task_id))

    def delegate_council(self, **arguments):
        return self.councils.submit(**arguments)

    def get_council(self, *, council_id: UUID):
        return self.councils.get(council_id)

    def cancel_council(self, *, council_id: UUID):
        return self.councils.cancel(council_id)

    def get_coding_workspace(self, *, task_id: UUID):
        self.tasks.get_task(task_id)
        if self.coding is None:
            raise ServiceError("coding_unavailable")
        return self.coding.get(task_id)

    def get_coding_summary(self, *, task_id: UUID):
        """Retained bounded facts, with no worktree reads or diff generation."""
        self.tasks.get_task(task_id)
        if self.coding is None:
            raise ServiceError("coding_unavailable")
        return self.coding.get(task_id, inspect_current=False)

    def get_coding_diff(self, *, task_id: UUID):
        self.tasks.get_task(task_id)
        if self.coding is None:
            raise ServiceError("coding_unavailable")
        return self.coding.diff(task_id)

    def cleanup_coding_workspace(self, *, task_id: UUID, workspace_id: UUID):
        with self.tasks.storage_access():
            task = self.tasks.get_task(task_id)
            if self.coding is None or task.state not in TERMINAL_STATES:
                raise ServiceError("coding_unavailable")
            return self.coding.cleanup(task_id, workspace_id)
