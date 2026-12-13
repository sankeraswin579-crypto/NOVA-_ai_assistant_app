import json
import re
from typing import Any
from app.ai_engine import engine


PLANNER_SYSTEM_PROMPT = """You are the Nova Architect & Planning Agent.
Analyze the user's coding request and create an ordered, actionable implementation plan.
Return ONLY a JSON array of step objects. Each step object must have:
- "id": integer starting from 1
- "description": a clear, concrete action. Use only file paths that appear in the supplied repository inventory; do not assume a conventional framework or invent files.
- "status": "pending"

Plan the user's stated change, not a different feature. Start by reading the most relevant listed source and test files; an inventory that already includes nested paths is enough to select files, so do not plan repeated directory exploration. Then make the smallest related changes, update relevant tests if needed, and verify. Only plan steps directly required by the user's request; do not add unrequested README updates or git commit steps. If the inventory does not identify a likely file, plan one root directory/search inspection instead of guessing a path. Never include markdown backticks or commentary outside the JSON array. Keep the plan between 3 and 7 focused steps."""


def _extract_plan_steps(raw_text: str) -> list[dict[str, Any]] | None:
    text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("[")
        end = text.rfind("]")
        parsed = None
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
        parsed = parsed["steps"]
    if isinstance(parsed, list) and parsed and all(isinstance(item, dict) and "description" in item for item in parsed):
        steps = parsed[:7]
        for i, step in enumerate(steps):
            step["id"] = i + 1
            step["status"] = "pending"
        return steps
    return None


async def generate_initial_plan(
    goal: str,
    project_name: str,
    workspace_summary: str = "",
    mode: str = "local-only",
    provider: str | None = None,
    model: str | None = None,
    permission_mode: str = "workspace_write",
) -> list[dict[str, Any]]:
    """Generate structured implementation steps for a coding task."""
    prompt = (
        f"Project: {project_name}\n"
        f"Goal: {goal}\n\n"
        f"Workspace Overview:\n{workspace_summary or 'No repository inventory was available; inspect the root directory before making assumptions.'}\n\n"
        "Generate the step-by-step implementation plan."
    )
    if permission_mode == "read_only":
        prompt += (
            "\n\nTASK PERMISSION: READ-ONLY. This task may only inspect and explain the selected workspace. "
            "Do not plan file creation, edits, deletion, terminal commands, builds, or tests. "
            "Plan only the necessary file reads, symbol inspection, and repository inspection."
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

    parsed = _extract_plan_steps(result.text)
    if parsed is not None:
        return parsed

    # Keep deterministic, permission-compatible plans for malformed model output.
    if permission_mode == "read_only":
        return [
            {"id": 1, "description": "Inspect the requested files and repository structure", "status": "pending"},
            {"id": 2, "description": "Explain findings using observed file contents", "status": "pending"},
        ]
    return [
        {"id": 1, "description": "Explore project files and directory structure", "status": "pending"},
        {"id": 2, "description": "Inspect existing implementations and related modules", "status": "pending"},
        {"id": 3, "description": "Formulate and stage required code modifications", "status": "pending"},
        {"id": 4, "description": "Verify consistency and generate unified diffs", "status": "pending"},
    ]
