"""Transport-independent Project Registry operations."""

from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from uuid import UUID, uuid4

from agentforge.core.policy import EgressPolicy
from agentforge.db.projects import ProjectRepository
from agentforge.projects.backends import SafeFilesystemBackend, select_backend
from agentforge.projects.errors import (
    InvalidProjectName,
    InvalidProjectPath,
    ProjectAlreadyRegistered,
    ProjectNotFound,
)
from agentforge.projects.git import inspect_git
from agentforge.projects.models import Project, ProjectInspection


class ProjectRegistry:
    def __init__(
        self,
        repository: ProjectRepository,
        *,
        base_directory: str | Path | None = None,
        filesystem: SafeFilesystemBackend | None = None,
    ) -> None:
        self._repository = repository
        self.filesystem = filesystem if filesystem is not None else select_backend()
        # Capture once so later process chdir calls cannot change registration.
        self._base_directory = self.filesystem.canonical_root(
            Path.cwd() if base_directory is None else base_directory,
            base_directory=Path.cwd(),
        )

    def register_project(self, name: str, root_path: str | Path) -> Project:
        name = name.strip()
        if not name or len(name) > 255:
            raise InvalidProjectName("Project name must contain 1 to 255 characters")
        root = self.filesystem.canonical_root(
            root_path, base_directory=self._base_directory
        )
        if self._repository.find_by_root(root) is not None:
            raise ProjectAlreadyRegistered("Project root is already registered")
        try:
            observed = self.filesystem.observe_root(root)
        except OSError:
            raise InvalidProjectPath("Project root cannot be observed") from None
        return self._repository.add(
            Project(
                uuid4(),
                name,
                root,
                datetime.now(UTC),
                observed,
            )
        )

    def observe_exact_git_root(self, path):
        supplied = Path(path)
        root = self.filesystem.canonical_root(path, base_directory=self._base_directory)
        if supplied != root or root == root.parent:
            raise InvalidProjectPath("Supply the canonical Git checkout root")
        identity = self.filesystem.observe_root(root)
        with self.filesystem.anchored_root(root, identity) as handle:
            marker = self.filesystem.stat(handle, ".git")
            if identity.kind == "posix" and not (
                S_ISDIR(marker.st_mode) or S_ISREG(marker.st_mode)
            ):
                raise InvalidProjectPath("Git metadata must not be a symlink")
            git = inspect_git(handle)
            if git.status != "repository" or git.repository_root != root:
                raise InvalidProjectPath("Supply the exact Git checkout root")
        return root, identity

    def ensure_observed_root(self, root, identity):
        """Reuse or register a root already reviewed by the local operator."""
        with self.filesystem.anchored_root(root, identity):
            project = self._repository.find_by_root(root)
            if project is None:
                try:
                    return self._repository.add(
                        Project(
                            uuid4(), root.name[:255], root, datetime.now(UTC), identity
                        )
                    )
                except ProjectAlreadyRegistered:
                    project = self._repository.find_by_root(root)
            if project is None or project.root_identity != identity:
                raise InvalidProjectPath("The approved root identity changed")
            return project

    def set_egress_policy(
        self, project_id: UUID | str, policy: EgressPolicy
    ) -> Project:
        """Trusted operator API only; never exposed to model tools or remote clients.

        Stop executors before administrative changes, as with registration.
        """
        policy = EgressPolicy.model_validate(policy.model_dump())
        if not self._repository.set_egress(self._id(project_id), policy):
            raise ProjectNotFound("Project ID is not registered")
        return self.get_project(project_id)

    def count_projects(self) -> int:
        return self._repository.count()

    def list_summaries(self, *, limit: int = 25, offset: int = 0):
        if (
            type(limit) is not int
            or not 1 <= limit <= 101
            or type(offset) is not int
            or not 0 <= offset <= 1_000_000
        ):
            raise ValueError("Invalid Project summary bounds")
        return self._repository.summaries(limit=limit, offset=offset)

    def list_projects(
        self, *, limit: int | None = None, offset: int = 0
    ) -> list[Project]:
        if (
            limit is not None and (type(limit) is not int or not 1 <= limit <= 1000)
        ) or (type(offset) is not int or offset < 0):
            raise ValueError("Invalid Project list bounds")
        return self._repository.list(limit=limit, offset=offset)

    def get_project(self, project_id: UUID | str) -> Project:
        project = self._repository.get(self._id(project_id))
        if project is None:
            raise ProjectNotFound("Project ID is not registered")
        return project

    def remove_project(self, project_id: UUID | str) -> None:
        if not self._repository.remove(self._id(project_id)):
            raise ProjectNotFound("Project ID is not registered")

    def inspect_project(self, project_id: UUID | str) -> ProjectInspection:
        with self.open_root(project_id) as (project, root_fd):
            inspection = ProjectInspection(project=project, git=inspect_git(root_fd))
        return inspection

    def resolve_path(self, project_id: UUID | str, candidate: str | Path) -> Path:
        project = self.get_project(project_id)
        return self.filesystem.resolve_path(
            project.root_path, candidate, expected=project.root_identity
        )

    @contextmanager
    def open_root(self, project_id: UUID | str):
        """Provide a platform capability for the recorded directory identity."""
        project = self.get_project(project_id)
        with self.filesystem.anchored_root(
            project.root_path, project.root_identity
        ) as fd:
            yield project, fd

    @staticmethod
    def _id(project_id: UUID | str) -> UUID:
        try:
            return project_id if isinstance(project_id, UUID) else UUID(project_id)
        except (ValueError, TypeError, AttributeError):
            raise ProjectNotFound("Project ID is not registered") from None
