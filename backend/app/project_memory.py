"""Project memory: the stored engineering context of one local project.

Rows keep the architecture brief produced by :mod:`app.repo_intel` together with
conventions, decisions and known issues so later agent runs start from what the
project already knows instead of re-deriving it. Only derived index data and
user-written notes are stored; raw project file contents never are.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from sqlalchemy.orm import Session

from .models import ProjectMemory

MAX_PROJECT_KEY_CHARS = 120
MAX_MEMORY_BRIEF_CHARS = 8000
MAX_BRIEF_SECTION_CHARS = 4000
MAX_CONVENTIONS_CHARS = 1500
MAX_LIST_ITEMS = 12

_KEY_PATTERN = re.compile(r"[^a-z0-9._-]+")


def normalize_project_key(value: str) -> str:
    """Slugify a project name into a stable storage key."""
    key = _KEY_PATTERN.sub("-", (value or "").strip().lower()).strip("-.")
    if not key:
        raise ValueError("A project name is required to store project memory.")
    return key[:MAX_PROJECT_KEY_CHARS]


def _load_list(raw: str) -> list[str]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, str)]


def serialize_memory(memory: ProjectMemory) -> dict:
    index = {}
    try:
        index = json.loads(memory.index_json or "{}")
    except (TypeError, ValueError):
        index = {}
    return {
        "project_key": memory.project_key,
        "project_name": memory.project_name,
        "architecture_brief": memory.architecture_brief,
        "conventions": memory.conventions,
        "decisions": _load_list(memory.decisions),
        "known_issues": _load_list(memory.known_issues),
        "file_count": memory.file_count,
        "index": index,
        "created_at": memory.created_at,
        "updated_at": memory.updated_at,
    }


def memory_brief(memory: ProjectMemory) -> str:
    """Render stored memory as a bounded prompt section for local agents."""
    sections = [f"Project memory for {memory.project_name or memory.project_key}:"]
    if memory.architecture_brief:
        sections.append("Architecture map:\n" + memory.architecture_brief[:MAX_BRIEF_SECTION_CHARS])
    if memory.conventions.strip():
        sections.append("Conventions and constraints:\n" + memory.conventions.strip()[:MAX_CONVENTIONS_CHARS])
    decisions = _load_list(memory.decisions)[:MAX_LIST_ITEMS]
    if decisions:
        sections.append("Recorded decisions:\n" + "\n".join(f"- {item}" for item in decisions))
    known_issues = _load_list(memory.known_issues)[:MAX_LIST_ITEMS]
    if known_issues:
        sections.append("Known issues:\n" + "\n".join(f"- {item}" for item in known_issues))
    return "\n\n".join(sections)[:MAX_MEMORY_BRIEF_CHARS]


def get_memory(db: Session, project_key: str) -> ProjectMemory | None:
    key = normalize_project_key(project_key)
    return db.query(ProjectMemory).filter(ProjectMemory.project_key == key).first()


def upsert_memory(
    db: Session,
    project_key: str,
    *,
    project_name: str = "",
    conventions: str = "",
    decisions: list[str] | None = None,
    known_issues: list[str] | None = None,
    index: dict | None = None,
) -> ProjectMemory:
    """Create or update the memory row for one project and return it."""
    key = normalize_project_key(project_key)
    memory = db.query(ProjectMemory).filter(ProjectMemory.project_key == key).first()
    if memory is None:
        memory = ProjectMemory(project_key=key)
        db.add(memory)
    memory.project_name = (project_name or memory.project_name or key)[:255]
    memory.conventions = (conventions or "")[:MAX_BRIEF_SECTION_CHARS]
    memory.decisions = json.dumps([item[:300] for item in (decisions or [])][:50])
    memory.known_issues = json.dumps([item[:300] for item in (known_issues or [])][:50])
    if index:
        memory.architecture_brief = (index.get("brief") or "")[:MAX_BRIEF_SECTION_CHARS]
        memory.file_count = int(index.get("indexed_files") or 0)
        memory.index_json = json.dumps(index)[:2_000_000]
    memory.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(memory)
    return memory
