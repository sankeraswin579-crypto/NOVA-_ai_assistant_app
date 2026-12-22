from datetime import datetime
from typing import Any, Literal
from pathlib import PurePosixPath
from pydantic import BaseModel, Field, model_validator

class ProjectFileContext(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    content: str = Field(max_length=10000)

class IndexedFileContext(ProjectFileContext):
    """Project file slice used for repository indexing, which may be partial."""
    truncated: bool = False

def validate_project_paths(files: list[ProjectFileContext]) -> None:
    paths = set()
    for file in files:
        normalized = file.path.replace("\\", "/")
        path = PurePosixPath(normalized)
        if path.is_absolute() or ":" in normalized or ".." in path.parts or file.path in paths:
            raise ValueError("Project paths must be unique and stay inside the project.")
        if any(
            segment.lower().startswith(".env") or any(
                marker in segment.lower() for marker in ("secret", "credential", "token", "password", "private.key")
            )
            for segment in path.parts
        ):
            raise ValueError("Sensitive files cannot be included.")
        paths.add(file.path)

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    conversation_id: int | None = Field(default=None, gt=0)
    project_name: str | None = Field(default=None, max_length=255)
    project_files: list[ProjectFileContext] = Field(default_factory=list, max_length=8)
    mode: Literal["local-only", "cloud-only", "automatic", "local-first", "cloud-first"] | None = None
    provider: Literal["ollama", "gemini", "openai", "groq", "anthropic"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def validate_project_context(self):
        if sum(len(file.content) for file in self.project_files) > 40000:
            raise ValueError("Project context cannot exceed 40,000 characters.")
        validate_project_paths(self.project_files)
        return self

class ProjectProposalRequest(BaseModel):
    task: str = Field(min_length=1, max_length=4000)
    project_files: list[ProjectFileContext] = Field(min_length=1, max_length=8)
    agent_context: str = Field(default="", max_length=20000)

    @model_validator(mode="after")
    def validate_project_context(self):
        if sum(len(file.content) for file in self.project_files) > 40000:
            raise ValueError("Project context cannot exceed 40,000 characters.")
        validate_project_paths(self.project_files)
        return self

class ProjectTestExplanationRequest(ProjectProposalRequest):
    task: str = Field(min_length=1, max_length=10000)

class AgentExecutionRequest(BaseModel):
    agent: Literal["architect", "qa", "security"]
    task: str = Field(min_length=1, max_length=10000)
    project_files: list[ProjectFileContext] = Field(default_factory=list, max_length=8)
    agent_context: str = Field(default="", max_length=20000)
    project_name: str = Field(default="", max_length=255)
    project_key: str | None = Field(default=None, max_length=160)

    @model_validator(mode="after")
    def validate_project_context(self):
        if sum(len(file.content) for file in self.project_files) > 40000:
            raise ValueError("Project context cannot exceed 40,000 characters.")
        validate_project_paths(self.project_files)
        return self

class AgentRunCreate(BaseModel):
    task: str = Field(min_length=1, max_length=4000)
    project_name: str = Field(default="", max_length=255)

class AgentRunEventCreate(BaseModel):
    agent: Literal["architect", "developer", "qa", "security", "supervisor"]
    status: Literal["running", "completed", "failed", "approval"]
    message: str = Field(min_length=1, max_length=20000)

class AgentRunEventOut(AgentRunEventCreate):
    created_at: datetime

class AgentRunStatusUpdate(BaseModel):
    status: Literal["completed", "failed", "cancelled"]

class AgentRunOut(BaseModel):
    id: int
    task: str
    project_name: str
    status: str
    events: list[AgentRunEventOut]
    created_at: datetime
    updated_at: datetime

class ProjectChangeProposal(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    original_content: str = Field(max_length=20000)
    proposed_content: str = Field(max_length=200000)
    summary: str = Field(min_length=1, max_length=1000)

class ProjectProposalOut(BaseModel):
    changes: list[ProjectChangeProposal] = Field(max_length=8)

class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    created_at: datetime
    model_config = {"from_attributes": True}

class ConversationOut(BaseModel):
    id: int
    title: str
    created_at: datetime
    messages: list[MessageOut] = []
    model_config = {"from_attributes": True}

class NoteIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(default="", max_length=100000)

class NoteOut(BaseModel):
    id: int
    title: str
    content: str
    created_at: datetime
    updated_at: datetime
    model_config = {"from_attributes": True}

class UserMemoryIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)

class UserMemoryOut(BaseModel):
    id: int
    content: str
    created_at: datetime
    updated_at: datetime
    model_config = {"from_attributes": True}

class DocumentIn(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=500000)

class RepositoryIndexRequest(BaseModel):
    project_name: str = Field(default="", max_length=255)
    project_files: list[IndexedFileContext] = Field(min_length=1, max_length=400)

    @model_validator(mode="after")
    def validate_repository_context(self):
        if sum(len(file.content) for file in self.project_files) > 1200000:
            raise ValueError("Repository index context cannot exceed 1,200,000 characters.")
        validate_project_paths(self.project_files)
        return self

class ProjectMemoryIn(BaseModel):
    project_name: str = Field(default="", max_length=255)
    conventions: str = Field(default="", max_length=4000)
    decisions: list[str] = Field(default_factory=list, max_length=50)
    known_issues: list[str] = Field(default_factory=list, max_length=50)
    project_files: list[IndexedFileContext] = Field(default_factory=list, max_length=400)

    @model_validator(mode="after")
    def validate_memory(self):
        if any(len(item) > 300 for item in (*self.decisions, *self.known_issues)):
            raise ValueError("Project memory entries cannot exceed 300 characters each.")
        if sum(len(file.content) for file in self.project_files) > 1200000:
            raise ValueError("Repository index context cannot exceed 1,200,000 characters.")
        validate_project_paths(self.project_files)
        return self

class ProjectMemoryOut(BaseModel):
    project_key: str
    project_name: str
    architecture_brief: str
    conventions: str
    decisions: list[str] = []
    known_issues: list[str] = []
    file_count: int
    index: dict = {}
    created_at: datetime
    updated_at: datetime

class WorkspaceLanguage(BaseModel):
    language: str
    file_count: int
    percentage: float

class WorkspaceFramework(BaseModel):
    name: str
    version: str | None = None
    category: str

class WorkspaceArchitectureSummaryRequest(BaseModel):
    project_name: str = Field(min_length=1, max_length=255)
    languages: list[WorkspaceLanguage] = Field(default_factory=list)
    frameworks: list[WorkspaceFramework] = Field(default_factory=list)
    entry_points: list[str] = Field(default_factory=list, max_length=20)
    top_directories: list[str] = Field(default_factory=list, max_length=50)
    total_files: int = Field(default=0, ge=0)

class WorkspaceArchitectureSummaryOut(BaseModel):
    summary: str
    model: str

class CodingTaskCreate(BaseModel):
    task: str = Field(min_length=1, max_length=10000)
    project_name: str = Field(default="", max_length=255)
    workspace_path: str = Field(min_length=1, max_length=2000)
    cloud_context_consent: bool = False
    permission_mode: Literal["auto", "read_only", "workspace_write"] = "auto"

class CodingTaskPlanRequest(BaseModel):
    workspace_summary: str = Field(default="", max_length=20000)
    mode: Literal["local-only", "cloud-only", "automatic", "local-first", "cloud-first"] | None = None
    provider: Literal["ollama", "gemini", "openai", "groq", "anthropic"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)

class CodingTaskStepRequest(BaseModel):
    max_iterations: int = Field(default=12, ge=1, le=30)
    mode: Literal["local-only", "cloud-only", "automatic", "local-first", "cloud-first"] | None = None
    provider: Literal["ollama", "gemini", "openai", "groq", "anthropic"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)
    auto_apply: bool = False
    workspace_summary: str = Field(default="", max_length=20000)

class CodingTaskReviewRequest(BaseModel):
    mode: Literal["local-only", "cloud-only", "automatic", "local-first", "cloud-first"] | None = None
    provider: Literal["ollama", "gemini", "openai", "groq", "anthropic"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)

class ProjectDiffReviewRequest(BaseModel):
    diff: str = Field(min_length=1, max_length=80000)
    goal: str = Field(default="Review workspace changes", max_length=4000)
    mode: Literal["local-only", "cloud-only", "automatic", "local-first", "cloud-first"] | None = None
    provider: Literal["ollama", "gemini", "openai", "groq", "anthropic"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)
    cloud_context_consent: bool = False

class CodingTaskApprovalRequest(BaseModel):
    approved_paths: list[str] | None = None

class CodingTaskToolResultRequest(BaseModel):
    approval_id: str = Field(min_length=16, max_length=128)
    approved: bool
    exit_code: int | None = None
    output: str = Field(default="", max_length=12000)

class CodingTaskRollbackRequest(BaseModel):
    checkpoint_id: str | None = None
    force: bool = False

class CodingTaskEventOut(BaseModel):
    id: int
    task_id: int
    iteration: int
    agent_role: str
    event_type: str
    tool_name: str | None = None
    tool_input: str | None = None
    tool_output: str | None = None
    message: str
    created_at: datetime
    model_config = {"from_attributes": True}

class CheckpointOut(BaseModel):
    id: str
    task_id: int
    project_name: str
    proposal_set_id: str
    files_manifest: list[dict[str, Any]]
    status: str
    created_at: datetime

class CodingTaskOut(BaseModel):
    id: int
    task: str
    project_name: str
    workspace_path: str
    status: str
    plan: list[dict[str, Any]]
    proposals: list[dict[str, Any]]
    proposal_set_id: str | None = None
    summary: str | None = None
    error_message: str | None = None
    execution_state: dict[str, Any] = Field(default_factory=dict)
    cloud_context_consent: bool = False
    created_at: datetime
    updated_at: datetime
    events: list[CodingTaskEventOut] = []
    checkpoints: list[CheckpointOut] = []

class WriterRequest(BaseModel):
    action: Literal["generate", "rewrite", "grammar", "summarize", "expand", "tone", "document-qa"]
    text: str = Field(min_length=1, max_length=20000)
    tone: str = Field(default="professional", max_length=80)
    document_ids: list[int] = Field(default_factory=list, max_length=50)
    mode: Literal["local-only", "cloud-only", "automatic", "local-first", "cloud-first"] | None = None
    provider: Literal["ollama", "gemini", "openai", "groq", "anthropic"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)


class OllamaConfigUpdate(BaseModel):
    base_url: str | None = Field(default=None, min_length=1, max_length=255)
    model: str | None = Field(default=None, max_length=160)
    embedding_model: str | None = Field(default=None, max_length=160)
    num_ctx: int | None = Field(default=None, ge=2048, le=131072)
    num_predict: int | None = Field(default=None, ge=256, le=32768)
    keep_alive: str | None = Field(default=None, max_length=32)
    coding_temperature: float | None = Field(default=None, ge=0.0, le=1.0)


class OllamaPullRequest(BaseModel):
    model: str = Field(min_length=1, max_length=160)


class PersonalTaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    notes: str = Field(default="", max_length=4000)
    due_date: str | None = Field(default=None, max_length=40)
    priority: Literal["low", "medium", "high"] = "medium"


class PersonalTaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    notes: str | None = Field(default=None, max_length=4000)
    due_date: str | None = Field(default=None, max_length=40)
    priority: Literal["low", "medium", "high"] | None = None
    status: Literal["open", "done"] | None = None


class PersonalTaskOut(BaseModel):
    id: int
    title: str
    notes: str
    due_date: str | None = None
    priority: str
    status: str
    created_at: datetime
    updated_at: datetime
    model_config = {"from_attributes": True}
