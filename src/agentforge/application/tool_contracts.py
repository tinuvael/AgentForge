"""Typed public tool catalog shared by MCP and bounded Director clients."""

from dataclasses import dataclass

from pydantic import BaseModel

from agentforge.application.contracts import (
    AgentsPage,
    CandidateSuggestions,
    Capabilities,
    CleanupCodingArguments,
    CouncilArguments,
    DelegateArguments,
    DelegateCouncilArguments,
    NoArguments,
    OnboardingStatus,
    PageArguments,
    PrepareOnboarding,
    ProjectsPage,
    Status,
    SuggestArguments,
    TaskArguments,
    TaskProgress,
    TaskSnapshot,
    WorkersPage,
)
from agentforge.coding.models import CodingDiff, CodingResult
from agentforge.councils.models import CouncilSnapshot
from agentforge.specialists.models import (
    Artifact,
    ArtifactChunk,
    ArtifactPage,
    ArtifactQuery,
    JobQuery,
    RetrieveArtifact,
    SubmitToolJob,
    ToolJob,
    ToolPage,
    ToolQuery,
)
from agentforge.workflows.models import SubmitWorkflow, Workflow, WorkflowQuery


@dataclass(frozen=True)
class ToolContract:
    name: str
    operation: str
    description: str
    arguments: type[BaseModel]
    response: type[BaseModel]
    read_only: bool = True


ONBOARDING_TOOL_CONTRACTS = (
    ToolContract(
        "list_onboarding_workers",
        "list_onboarding_workers",
        "List operator-allowed local inference Workers for an unknown exact Git root. "
        "Select one explicitly.",
        PageArguments,
        WorkersPage,
    ),
    ToolContract(
        "prepare_local_project",
        "prepare_local_project",
        "Prepare or recheck owner review for an exact absolute Git root and explicit "
        "Worker. Use when list_projects has no authorized exact-root binding. "
        "Pending grants no access. Give the request ID to the owner for gateway "
        "onboarding-review. After approval, reuse the Project.",
        PrepareOnboarding,
        OnboardingStatus,
        False,
    ),
)


TOOL_CONTRACTS = (
    ToolContract(
        "submit_workflow",
        "submit_workflow",
        "Submit an immutable bounded DAG with explicit targets and references. "
        "An idempotency key recovers submission. Privileged steps wait for "
        "trusted operator scope review.",
        SubmitWorkflow,
        Workflow,
        False,
    ),
    ToolContract(
        "get_workflow",
        "get_workflow",
        "Inspect step states, child IDs, attempts and artifact provenance.",
        WorkflowQuery,
        Workflow,
    ),
    ToolContract(
        "pause_workflow",
        "pause_workflow",
        "Stop new dispatch; accepted children may finish.",
        WorkflowQuery,
        Workflow,
        False,
    ),
    ToolContract(
        "resume_workflow",
        "resume_workflow",
        "Recheck authorization and observe existing children before dispatch.",
        WorkflowQuery,
        Workflow,
        False,
    ),
    ToolContract(
        "cancel_workflow",
        "cancel_workflow",
        "Stop dispatch and request owned child cancellation through existing APIs.",
        WorkflowQuery,
        Workflow,
        False,
    ),
    ToolContract(
        "list_specialist_tools",
        "list_specialist_tools",
        "Permitted opt-in specialist tools, independent of Workers. Discovery "
        "supports explicit simulated and opt-in real adapters; "
        "configured is not host acceptance.",
        ToolQuery,
        ToolPage,
    ),
    ToolContract(
        "submit_tool_job",
        "submit_tool_job",
        "Submit an explicit specialist job with required request UUID and "
        "idempotency key. Select a configured adapter explicitly. Real ComfyUI "
        "accepts approved seed/text; local Blender accepts reference_blockout/depth.",
        SubmitToolJob,
        ToolJob,
        False,
    ),
    ToolContract(
        "get_tool_job",
        "get_tool_job",
        "Inspect durable specialist state, cancellation, outputs and safe "
        "failure category.",
        JobQuery,
        ToolJob,
    ),
    ToolContract(
        "cancel_tool_job",
        "cancel_tool_job",
        "Durably request specialist cancellation. Completed results remain terminal.",
        JobQuery,
        ToolJob,
        False,
    ),
    ToolContract(
        "list_artifacts",
        "list_artifacts",
        "List permitted project artifact metadata. No binary content or private paths.",
        ToolQuery,
        ArtifactPage,
    ),
    ToolContract(
        "inspect_artifact",
        "inspect_artifact",
        "Verify a permitted artifact and inspect hash, format and synthetic "
        "provenance.",
        ArtifactQuery,
        Artifact,
    ),
    ToolContract(
        "retrieve_artifact",
        "retrieve_artifact",
        "Explicit authorized binary retrieval: at most 49152 bytes per "
        "base64 chunk. Never insert binary content into ordinary model "
        "context.",
        RetrieveArtifact,
        ArtifactChunk,
    ),
    ToolContract(
        "suggest_workers",
        "suggest_workers",
        (
            "Advisory eligible Workers and scoped capability/policy evidence for one "
            "Project and Agent; no inference, ranking, reservation or selection."
        ),
        SuggestArguments,
        CandidateSuggestions,
    ),
    ToolContract(
        "get_coding_workspace",
        "get_coding_workspace",
        (
            "Inspect one Task's persisted coding identity and bounded factual "
            "observations; private workspace paths omitted. Validation captures "
            "remain untrusted text."
        ),
        TaskArguments,
        CodingResult,
    ),
    ToolContract(
        "get_coding_diff",
        "get_coding_diff",
        (
            "Retrieve the current central bounded coding diff, including new "
            "files and explicit truncation."
        ),
        TaskArguments,
        CodingDiff,
    ),
    ToolContract(
        "cleanup_coding_workspace",
        "cleanup_coding_workspace",
        (
            "Explicitly remove a terminal Task's managed worktree, retaining "
            "its task branch. Destructive; supply both matching IDs."
        ),
        CleanupCodingArguments,
        CodingResult,
        False,
    ),
    ToolContract(
        "delegate_council",
        "delegate_council",
        "Durably submit the same request independently on 2 to 16 explicitly selected "
        "Workers; returns promptly, without judging or sharing answers.",
        DelegateCouncilArguments,
        CouncilSnapshot,
        False,
    ),
    ToolContract(
        "get_council",
        "get_council",
        "Ordered participant states and completed answers; terminal means all Tasks "
        "are terminal, including mixed outcomes. No request text, trace or reasoning.",
        CouncilArguments,
        CouncilSnapshot,
    ),
    ToolContract(
        "cancel_council",
        "cancel_council",
        "Cancel remaining participants via queued/cooperative Task cancellation; "
        "terminal participants remain unchanged. Safe to repeat.",
        CouncilArguments,
        CouncilSnapshot,
        False,
    ),
    ToolContract(
        "agentforge_status",
        "status",
        "Compact control-plane status; no Worker probes.",
        NoArguments,
        Status,
    ),
    ToolContract(
        "describe_capabilities",
        "capabilities",
        "Factual capabilities and limitations; no routing advice.",
        NoArguments,
        Capabilities,
    ),
    ToolContract(
        "list_projects",
        "list_projects",
        "Page of registered Projects; roots for the trusted local director; "
        "Git not probed.",
        PageArguments,
        ProjectsPage,
    ),
    ToolContract(
        "list_workers",
        "list_workers",
        "Configured Worker capabilities in ID order; no endpoints, health "
        "probes or ranking.",
        PageArguments,
        WorkersPage,
    ),
    ToolContract(
        "list_agents",
        "list_agents",
        "Actual Agent definitions, allowed tools and runtime limits.",
        PageArguments,
        AgentsPage,
    ),
    ToolContract(
        "delegate_task",
        "delegate_task",
        "Submit an explicit Project/Agent/Worker request; return queued "
        "durable identity promptly.",
        DelegateArguments,
        TaskSnapshot,
        False,
    ),
    ToolContract(
        "get_task",
        "get_task",
        "Durable snapshot and completed answer; no trace or reasoning.",
        TaskArguments,
        TaskSnapshot,
    ),
    ToolContract(
        "watch_task",
        "watch_task",
        "Observe one Task using request-scoped MCP progress when a progressToken "
        "is supplied; otherwise return latest safe metadata promptly. No replay "
        "or answer content. Cancelling this watch does not cancel the Task.",
        TaskArguments,
        TaskProgress,
    ),
    ToolContract(
        "cancel_task",
        "cancel_task",
        "Cancel queued work or request cooperative running cancellation; "
        "never force-kill remote inference.",
        TaskArguments,
        TaskSnapshot,
        False,
    ),
)
