import json
from typing import Any
from app.ai_engine import engine


PLANNER_SYSTEM_PROMPT = """You are the Nova Architect & Planning Agent.
Analyze the user's coding request and create an ordered, actionable implementation plan.
Return ONLY a JSON array of step objects. Each step object must have:
- "id": integer starting from 1
- "description": clear, concrete action (e.g. "Inspect existing auth models in backend/app/models.py", "Create JWT helper module in backend/app/auth.py", "Modify main router to attach auth endpoints")
- "status": "pending"

Never include markdown backticks or commentary outside the JSON array. Keep the plan between 3 and 7 focused steps."""


async def generate_initial_plan(
    goal: str,
    project_name: str,
    workspace_summary: str = "",
    mode: str = "local-only",
    provider: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    """Generate structured implementation steps for a coding task."""
    prompt = (
        f"Project: {project_name}\n"
        f"Goal: {goal}\n\n"
        f"Workspace Overview:\n{workspace_summary or 'Standard multi-file application structure.'}\n\n"
        "Generate the step-by-step implementation plan."
    )

    # Provider errors must reach the UI. Silently turning a Gemini quota error or
    # missing Ollama model into a plausible-looking plan hides a failed run.
    result = await engine.generate(
        [
            {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        mode=mode,
        provider=provider,
        model=model,
        allow_local_fallback=mode == "automatic",
    )

    text = result.text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        text = text.strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, list) and all(isinstance(item, dict) and "description" in item for item in parsed):
        for i, step in enumerate(parsed):
            step["id"] = i + 1
            step["status"] = "pending"
        return parsed

    # Keep a deterministic plan for models that answer in prose or malformed JSON.
    return [
        {"id": 1, "description": "Explore project files and directory structure", "status": "pending"},
        {"id": 2, "description": "Inspect existing implementations and related modules", "status": "pending"},
        {"id": 3, "description": "Formulate and stage required code modifications", "status": "pending"},
        {"id": 4, "description": "Verify consistency and generate unified diffs", "status": "pending"},
    ]
