import json
import os
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from starlette.testclient import TestClient

from agentforge.application.access import ClientPolicy, Policies
from agentforge.application.service import Application
from agentforge.core.inference import GenerationResult
from agentforge.core.worker import Worker
from agentforge.db.database import create_database_engine, create_session_factory
from agentforge.db.tasks import TaskRepository
from agentforge.gateway.auth import CredentialStore, fingerprint, save_policies
from agentforge.gateway.server import GatewayConfig, create_gateway
from agentforge.projects.git import git_environment
from agentforge.workers.config import WorkersConfig

REQUESTER = "test-desktop-" + "a" * 48
OWNER = "test-owner-" + "b" * 48
TOOLS = (
    "list_onboarding_workers",
    "prepare_local_project",
    "list_projects",
    "delegate_task",
    "get_task",
    "watch_task",
    "list_specialist_tools",
)


class FixtureProvider:
    name = "ollama"

    async def generate(self, worker, request):
        return GenerationResult(content="Read-only fixture result", model=worker.model)


@pytest.fixture
def onboarding(database, tmp_path):
    _, url = database
    auth = tmp_path / "clients.json"
    policies = Policies(
        clients=(
            ClientPolicy(
                client_id="desktop",
                token_sha256=fingerprint(REQUESTER),
                tools=TOOLS,
                agents=("repo_explorer", "coder"),
                coding_submit=True,
                onboarding_workers=("local", "outside", "cloud", "text-only"),
            ),
            ClientPolicy(
                client_id="owner",
                token_sha256=fingerprint(OWNER),
                onboarding_owner=True,
            ),
        )
    )
    save_policies(auth, policies, expected=None)
    store = CredentialStore(auth)
    workers = WorkersConfig(
        workers=tuple(
            Worker(
                id=name,
                provider="ollama",
                model="fixture",
                endpoint=endpoint,
                trust=trust,
                supports_tools=tools,
            )
            for name, endpoint, trust, tools in (
                ("local", "http://127.0.0.1:11434", "local", True),
                ("outside", "http://192.0.2.1:11434", "local", True),
                ("cloud", "http://127.0.0.1:11434", "cloud", True),
                ("text-only", "http://127.0.0.1:11434", "local", False),
            )
        )
    )
    app = create_gateway(
        lambda: Application(
            create_database_engine(url),
            workers,
            providers={"ollama": FixtureProvider()},
        ),
        store,
        GatewayConfig(),
    )
    return app, store


def git_root(path):
    path.mkdir()
    (path / "README.md").write_text("Local fixture\n", encoding="utf-8")
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(path)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    return path.resolve()


def auth(token):
    return {"Authorization": f"Bearer {token}"}


class Mcp:
    def __init__(self, http):
        self.http = http
        self.headers = {
            **auth(REQUESTER),
            "Accept": "application/json, text/event-stream",
        }
        response = self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        self.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
        self.headers["MCP-Protocol-Version"] = "2025-03-26"
        self.request("notifications/initialized", {}, notification=True)

    def request(self, method, params, *, notification=False):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            payload["id"] = 1
        response = self.http.post("/mcp", headers=self.headers, json=payload)
        response.raise_for_status()
        return response

    def result(self, method, params):
        response = self.request(method, params)
        if response.headers["Content-Type"].startswith("text/event-stream"):
            message = next(
                line[6:]
                for line in response.text.splitlines()
                if line.startswith("data: ")
            )
            return json.loads(message)["result"]
        return response.json()["result"]

    def call(self, name, **args):
        result = self.result("tools/call", {"name": name, "arguments": args})
        if result["isError"]:
            return json.loads(result["content"][0]["text"])["code"]
        return result["structuredContent"]


def http_client(app, *, peer="127.0.0.1"):
    return TestClient(app, base_url="http://127.0.0.1:8766", client=(peer, 50000))


def test_distinct_owner_and_idempotent_approval(
    onboarding, database, registry, tmp_path
):
    app, store = onboarding
    root = git_root(tmp_path / "git fixture")
    with http_client(app) as http:
        client = Mcp(http)
        catalog = {tool["name"] for tool in client.result("tools/list", {})["tools"]}
        assert {"prepare_local_project", "list_onboarding_workers"} <= catalog
        assert not any("approve" in name for name in catalog)
        assert [
            w["worker_id"] for w in client.call("list_onboarding_workers")["workers"]
        ] == ["local"]
        for worker in ("outside", "cloud", "text-only"):
            assert (
                client.call(
                    "prepare_local_project", root_path=str(root), worker_id=worker
                )
                == "access_denied"
            )
        request = {"root_path": str(root), "worker_id": "local"}
        assert (
            client.call("prepare_local_project", **request, approved=True)
            == "invalid_arguments"
        )
        pending = client.call("prepare_local_project", **request)
        assert pending["state"] == "pending"
        assert client.call("prepare_local_project", **request) == pending
        assert client.call("list_projects")["projects"] == []
        assert registry.count_projects() == 0
        route = f"/onboarding/{pending['request_id']}"
        assert http.get(route, headers=auth(REQUESTER)).status_code == 403
        assert (
            http.post(
                route,
                headers=auth(OWNER),
                json={
                    "decision": "approve",
                    "review_id": str(uuid4()),
                },
            ).status_code
            == 403
        )
        review = http.get(route, headers=auth(OWNER)).json()
        assert Path(review["root_path"]) == root and review["worker_id"] == "local"
        decision = {"decision": "approve", "review_id": review["review_id"]}
        assert (
            http.post(route, headers=auth(REQUESTER), json=decision).status_code == 403
        )
        approved = http.post(route, headers=auth(OWNER), json=decision).json()
        assert approved["state"] == "approved"
        assert http.post(route, headers=auth(OWNER), json=decision).json() == approved
        assert (
            client.call("prepare_local_project", **request)["project_id"]
            == approved["project_id"]
        )
        assert len(client.call("list_projects")["projects"]) == 1
        assert registry.count_projects() == 1
        grant = store.client("desktop").projects[0]
        assert (
            grant.onboarding_target
            and grant.workers == ("local",)
            and not grant.specialists
        )
        task = {
            "project_id": approved["project_id"],
            "worker_id": "local",
            "task": "Read README",
        }
        assert client.call("delegate_task", agent_id="coder", **task) == "access_denied"
        assert (
            client.call("list_specialist_tools", project_id=approved["project_id"])
            == "access_denied"
        )
        assert (
            client.call(
                "delegate_task",
                agent_id="repo_explorer",
                **task,
                task_policy={"egress": {"mode": "cloud_allowed"}},
            )
            == "access_denied"
        )
    with http_client(app) as restarted:
        client = Mcp(restarted)
        assert (
            client.call("prepare_local_project", **request)["project_id"]
            == approved["project_id"]
        )
        submitted = client.call("delegate_task", agent_id="repo_explorer", **task)
        saved = TaskRepository(create_session_factory(database[0])).get(
            UUID(submitted["task_id"])
        )
        assert saved.task_policy.egress.mode == "local_only"
        assert not saved.task_policy.egress.allowed_connections


def test_rejection_is_sticky_and_no_grant_is_created(onboarding, registry, tmp_path):
    app, store = onboarding
    root = git_root(tmp_path / "rejected")
    with http_client(app) as http:
        mcp = Mcp(http)
        args = {"root_path": str(root), "worker_id": "local"}
        pending = mcp.call("prepare_local_project", **args)
        route = f"/onboarding/{pending['request_id']}"
        review = http.get(route, headers=auth(OWNER)).json()
        decision = {"decision": "reject", "review_id": review["review_id"]}
        result = http.post(route, headers=auth(OWNER), json=decision).json()
        assert result["state"] == "rejected"
        assert http.post(route, headers=auth(OWNER), json=decision).json() == result
        assert mcp.call("prepare_local_project", **args) == result
        assert (
            http.post(
                route, headers=auth(OWNER), json={**decision, "decision": "approve"}
            ).status_code
            == 403
        )
        assert not store.client("desktop").projects
        assert registry.count_projects() == 0


def test_canonical_checkout_and_approval_recheck(onboarding, tmp_path):
    app, store = onboarding
    root = git_root(tmp_path / "repo")
    subdir = root / "sub"
    subdir.mkdir()
    with http_client(app) as http:
        mcp = Mcp(http)
        for invalid in ("relative/path", str(root) + "/sub/..", "//machine/share"):
            assert (
                mcp.call("prepare_local_project", root_path=invalid, worker_id="local")
                == "invalid_arguments"
            )
        noncanonical = [tmp_path, subdir]
        if os.name != "nt":
            alias = tmp_path / "alias"
            alias.symlink_to(root, target_is_directory=True)
            noncanonical.append(alias)
        for candidate in noncanonical:
            pending = mcp.call(
                "prepare_local_project", root_path=str(candidate), worker_id="local"
            )
            assert (
                http.get(
                    f"/onboarding/{pending['request_id']}", headers=auth(OWNER)
                ).status_code
                == 400
            )
        pending = mcp.call(
            "prepare_local_project", root_path=str(root), worker_id="local"
        )
        route = f"/onboarding/{pending['request_id']}"
        review = http.get(route, headers=auth(OWNER)).json()
        root.rename(root.with_name("old-root"))
        git_root(root)
        assert (
            http.post(
                route,
                headers=auth(OWNER),
                json={
                    "decision": "approve",
                    "review_id": review["review_id"],
                },
            ).status_code
            == 403
        )
        assert not store.client("desktop").projects


def test_remote_peer_has_no_onboarding(onboarding, tmp_path):
    app, _ = onboarding
    with http_client(app, peer="192.0.2.1") as http:
        mcp = Mcp(http)
        tools = {tool["name"] for tool in mcp.result("tools/list", {})["tools"]}
        assert "prepare_local_project" not in tools
        assert (
            mcp.call(
                "prepare_local_project", root_path=str(tmp_path), worker_id="local"
            )
            == "access_denied"
        )
        assert (
            http.get(f"/onboarding/{uuid4()}", headers=auth(OWNER)).status_code == 403
        )
