"""Loopback-only onboarding. Model requests and owner decisions are separate."""

import ipaddress
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from agentforge.application.access import ProjectGrant
from agentforge.application.contracts import Contract, OnboardingStatus
from agentforge.application.errors import ServiceError
from agentforge.gateway.auth import save_policies
from agentforge.projects.errors import (
    ProjectError,
    ProjectNotFound,
    ProjectStorageError,
)
from agentforge.projects.identity import RootIdentity

TTL_SECONDS = 900
MAX_REQUESTS = 128
MAX_PER_CLIENT = 8


def numeric_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def local_request(request, config):
    return (
        numeric_loopback(config.host)
        and not config.trusted_tls_proxy
        and request is not None
        and request.client is not None
        and numeric_loopback(request.client.host)
    )


class Decision(Contract):
    review_id: UUID
    decision: Literal["approve", "reject"]


@dataclass(frozen=True)
class Review:
    review_id: UUID
    owner: str
    root: Path
    identity: RootIdentity
    target: str


@dataclass
class Intent:
    request_id: UUID
    requester: str
    path: Path
    worker: str
    expires: float
    status: OnboardingStatus
    review: Review | None = None


class Onboarding:
    def __init__(self, application, credentials):
        self.app, self.credentials = application, credentials
        self.intents: dict[UUID, Intent] = {}

    def eligible(self, client):
        if (
            "repo_explorer" not in client.agents
            or "delegate_task" not in client.tools
            or "prepare_local_project" not in client.tools
        ):
            return set()
        return {
            worker
            for worker in client.onboarding_workers
            if self.app.local_onboarding_target(worker)
        }

    def workers(self, client, **page):
        return self.app.list_workers(authorized_ids=self.eligible(client), **page)

    def expire(self):
        now = time.monotonic()
        for key in tuple(self.intents):
            if self.intents[key].expires <= now:
                del self.intents[key]

    def prepare(self, client, *, root_path, worker_id):
        if worker_id not in self.eligible(client):
            raise ServiceError("access_denied")
        # No filesystem or Git probe of unauthorized roots on an MCP call.
        parts = re.split(r"[/\\]", root_path)
        path = Path(root_path)
        if (
            any(ord(c) < 32 or ord(c) == 127 for c in root_path)
            or any(p in {".", ".."} for p in parts)
            or not path.is_absolute()
            or path == path.parent
            or root_path.startswith(("//", "\\\\"))
        ):
            raise ServiceError("invalid_arguments")
        for grant in client.projects:
            try:
                project = self.app.projects.get_project(grant.project_id)
            except ProjectNotFound:
                continue
            if project.root_path == path:
                if worker_id not in grant.workers or (
                    grant.onboarding_target
                    and grant.onboarding_target
                    != self.app.local_onboarding_target(worker_id)
                ):
                    raise ServiceError("access_denied")
                return OnboardingStatus(state="approved", project_id=project.id)
        self.expire()
        owned = [i for i in self.intents.values() if i.requester == client.token_sha256]
        for intent in owned:
            if intent.path == path and intent.worker == worker_id:
                # Once approved, only the live grant can authorize rediscovery.
                if intent.status.state == "approved":
                    raise ServiceError("access_denied")
                return intent.status
        if len(owned) >= MAX_PER_CLIENT or len(self.intents) >= MAX_REQUESTS:
            raise ServiceError("resource_limit")
        request_id = uuid4()
        status = OnboardingStatus(state="pending", request_id=request_id)
        self.intents[request_id] = Intent(
            request_id,
            client.token_sha256,
            path,
            worker_id,
            time.monotonic() + TTL_SECONDS,
            status,
        )
        return status

    def intent(self, request_id):
        self.expire()
        if request_id not in self.intents:
            raise ServiceError("access_denied")
        return self.intents[request_id]

    def observe(self, intent):
        try:
            return self.app.projects.observe_exact_git_root(intent.path)
        except ProjectStorageError:
            raise ServiceError("storage_unavailable") from None
        except (ProjectError, OSError, ValueError, RuntimeError):
            raise ServiceError("invalid_arguments") from None

    def review(self, request_id, owner):
        intent = self.intent(request_id)
        if intent.status.state != "pending":
            return intent.status.model_dump(mode="json")
        client = self.credentials.principal(intent.requester)
        if intent.worker not in self.eligible(client):
            raise ServiceError("access_denied")
        root, identity = self.observe(intent)
        review = Review(
            uuid4(),
            owner,
            root,
            identity,
            self.app.local_onboarding_target(intent.worker),
        )
        intent.review = review
        return {
            **intent.status.model_dump(mode="json"),
            "review_id": str(review.review_id),
            "root_path": str(root),
            "worker_id": intent.worker,
            "client_id": client.client_id,
            "agent_id": "repo_explorer",
            "egress": "local_only",
        }

    def decide(self, request_id, owner, decision):
        intent = self.intent(request_id)
        review = intent.review
        if (
            not review
            or review.review_id != decision.review_id
            or review.owner != owner
        ):
            raise ServiceError("access_denied")
        state = "approved" if decision.decision == "approve" else "rejected"
        if intent.status.state == state:
            return intent.status
        if intent.status.state != "pending":
            raise ServiceError("access_denied")
        project_id = self.approve(intent, review) if state == "approved" else None
        intent.status = OnboardingStatus(
            state=state, request_id=request_id, project_id=project_id
        )
        return intent.status

    def approve(self, intent, review):
        before = self.credentials.load()
        owner = self.credentials.principal(review.owner)
        client = self.credentials.principal(intent.requester)
        if (
            not owner.onboarding_owner
            or owner not in before.clients
            or client not in before.clients
            or intent.worker not in self.eligible(client)
            or self.app.local_onboarding_target(intent.worker) != review.target
        ):
            raise ServiceError("access_denied")
        if self.observe(intent) != (review.root, review.identity):
            raise ServiceError("access_denied")
        if len(client.projects) >= 256:
            raise ServiceError("resource_limit")
        # Operate in the sole running Gateway. A policy-write conflict can leave
        # a registered but ungranted root. A retry reuses it and never widens an
        # existing grant, including after a lost response.
        project = self.app.projects.ensure_observed_root(review.root, review.identity)
        for grant in client.projects:
            if grant.project_id == project.id:
                if intent.worker not in grant.workers or (
                    grant.onboarding_target and grant.onboarding_target != review.target
                ):
                    raise ServiceError("access_denied")
                return project.id
        grant = ProjectGrant(
            project_id=project.id,
            workers=(intent.worker,),
            onboarding_target=review.target,
        )
        updated = client.model_copy(update={"projects": (*client.projects, grant)})
        after = before.model_copy(
            update={
                "clients": tuple(updated if c == client else c for c in before.clients)
            }
        )
        save_policies(self.credentials.path, after, expected=before)
        return project.id
