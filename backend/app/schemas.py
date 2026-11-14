from datetime import datetime
from typing import Literal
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
    conversation_id: int | None = None
    project_name: str | None = Field(default=None, max_length=255)
    project_files: list[ProjectFileContext] = Field(default_factory=list, max_length=8)
    mode: Literal["local-only", "local-first", "cloud-first"] | None = None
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

class WriterRequest(BaseModel):
    action: Literal["generate", "rewrite", "grammar", "summarize", "expand", "tone", "document-qa"]
    text: str = Field(min_length=1, max_length=20000)
    tone: str = Field(default="professional", max_length=80)
    document_ids: list[int] = Field(default_factory=list, max_length=50)
    mode: Literal["local-only", "local-first", "cloud-first"] | None = None
    provider: Literal["ollama", "gemini", "openai", "groq", "anthropic"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)
