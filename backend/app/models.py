from datetime import datetime, timezone


def _utcnow():
    """Return current UTC datetime. Using a function avoids the Python 3.12
    deprecation of ``datetime.utcnow`` when used as a SQLAlchemy column default."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

from sqlalchemy import Boolean, Column, Integer, String, Text, DateTime, ForeignKey
from sqlalchemy.orm import relationship
from .database import Base

class Conversation(Base):
    __tablename__ = "conversations"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(160), default="New conversation", nullable=False)
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    messages = relationship("Message", back_populates="conversation", cascade="all, delete-orphan", order_by="Message.id")

class Message(Base):
    __tablename__ = "messages"
    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False)
    role = Column(String(20), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    conversation = relationship("Conversation", back_populates="messages")

class Note(Base):
    __tablename__ = "notes"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

class UserMemory(Base):
    __tablename__ = "user_memories"
    id = Column(Integer, primary_key=True, index=True)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

class Document(Base):
    __tablename__ = "documents"
    id = Column(Integer, primary_key=True, index=True)
    filename = Column(String(255), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=_utcnow, nullable=False)

class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    embedding = Column(Text, nullable=False)
    embedding_model = Column(String(160), nullable=False)
    document = relationship("Document", backref="chunks")

class ProjectMemory(Base):
    __tablename__ = "project_memory"
    id = Column(Integer, primary_key=True, index=True)
    project_key = Column(String(160), unique=True, index=True, nullable=False)
    project_name = Column(String(255), nullable=False, default="")
    architecture_brief = Column(Text, nullable=False, default="")
    conventions = Column(Text, nullable=False, default="")
    decisions = Column(Text, nullable=False, default="[]")
    known_issues = Column(Text, nullable=False, default="[]")
    index_json = Column(Text, nullable=False, default="{}")
    file_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

class AgentRun(Base):
    __tablename__ = "agent_runs"
    id = Column(Integer, primary_key=True, index=True)
    task = Column(Text, nullable=False)
    project_name = Column(String(255), nullable=False, default="")
    status = Column(String(20), nullable=False, default="running")
    events = Column(Text, nullable=False, default="[]")
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

class CodingTask(Base):
    __tablename__ = "coding_tasks"
    id = Column(Integer, primary_key=True, index=True)
    task = Column(Text, nullable=False)
    project_name = Column(String(255), nullable=False, default="")
    workspace_path = Column(Text, nullable=False, default="")
    status = Column(String(40), nullable=False, default="queued")
    plan = Column(Text, nullable=False, default="[]")
    proposals = Column(Text, nullable=False, default="{}")
    execution_state = Column(Text, nullable=False, default="{}")
    cloud_context_consent = Column(Boolean, nullable=False, default=False)
    proposal_set_id = Column(String(64), nullable=True)
    summary = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    events = relationship("CodingTaskEvent", back_populates="task", cascade="all, delete-orphan", order_by="CodingTaskEvent.id")
    checkpoints = relationship("CodingCheckpoint", back_populates="task", cascade="all, delete-orphan", order_by="CodingCheckpoint.created_at.desc()")

class CodingTaskEvent(Base):
    __tablename__ = "coding_task_events"
    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("coding_tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    iteration = Column(Integer, default=0, nullable=False)
    agent_role = Column(String(40), nullable=False, default="orchestrator")
    event_type = Column(String(40), nullable=False, default="thought")
    tool_name = Column(String(60), nullable=True)
    tool_input = Column(Text, nullable=True)
    tool_output = Column(Text, nullable=True)
    message = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, default=_utcnow, nullable=False)

    task = relationship("CodingTask", back_populates="events")

class CodingCheckpoint(Base):
    __tablename__ = "checkpoints"
    id = Column(String(64), primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("coding_tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    project_name = Column(String(255), nullable=False, default="")
    proposal_set_id = Column(String(64), nullable=False)
    files_manifest = Column(Text, nullable=False, default="[]")
    status = Column(String(40), nullable=False, default="active")
    created_at = Column(DateTime, default=_utcnow, nullable=False)

    task = relationship("CodingTask", back_populates="checkpoints")

class PersonalTask(Base):
    __tablename__ = "personal_tasks"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(240), nullable=False)
    notes = Column(Text, nullable=False, default="")
    due_date = Column(String(40), nullable=True)
    priority = Column(String(16), nullable=False, default="medium")
    status = Column(String(16), nullable=False, default="open")
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
