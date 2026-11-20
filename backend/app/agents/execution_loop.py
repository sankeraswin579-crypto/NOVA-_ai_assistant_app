import json
import logging
from typing import Any, Callable

from app.ai_engine import engine
from .task_context import TaskContext
from .tool_registry import ToolRegistry
from .tool_schemas import TOOL_DEFINITIONS

logger = logging.getLogger(__name__)

CODER_SYSTEM_PROMPT = """You are Nova Autonomous Coding Agent, a world-class software engineer.
You are working on a multi-file coding task. You have tools to inspect files, search, and propose changes.

TOOLS:
{tools}

RULES:
1. Operate step-by-step: PLAN -> ACT -> OBSERVE -> VERIFY.
2. Read and search files before modifying them. Never guess existing implementations.
3. To create a new file, call 'create_file' with complete, clean, production-ready code.
4. To edit an existing file, call 'edit_file' with complete replacement code.
5. All code must be complete: never use placeholders like '// TODO' or '...rest of code...'.
6. Return ONLY valid JSON with this exact schema:
{{
  "thought": "Your reasoning about what to do next and what the prior tool output showed.",
  "action": {{
    "tool": "read_file" | "create_file" | "edit_file" | "search_files" | "list_directory" | "run_command",
    "parameters": {{ ... }}
  }} | null,
  "is_complete": true | false,
  "summary": "Summary of proposed changes if complete, or null if still working"
}}

When all necessary files have been proposed and verified, set "action": null, "is_complete": true, and provide a clear "summary".
"""


class ExecutionLoop:
    """Controls the autonomous PLAN -> ACT -> OBSERVE cycle."""

    def __init__(
        self,
        context: TaskContext,
        registry: ToolRegistry,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        mode: str = "local-only",
        provider: str | None = None,
        model: str | None = None,
    ):
        self.context = context
        self.registry = registry
        self.event_callback = event_callback
        self.mode = mode
        self.provider = provider
        self.model = model

    def _emit(self, event_type: str, data: dict[str, Any]):
        if self.event_callback:
            self.event_callback({
                "iteration": self.context.iteration,
                "event_type": event_type,
                **data,
            })

    async def step(self) -> bool:
        """
        Execute a single iteration of the autonomous loop.
        Returns True if the task should continue, False if completed or halted.
        """
        self.context.iteration += 1
        if self.context.iteration > self.context.max_iterations:
            self.context.status = "awaiting_approval" if self.context.proposals else "failed"
            self.context.summary = "Reached maximum execution iteration budget."
            self._emit("limit_reached", {"message": "Iteration limit reached. Pausing for review."})
            return False

        # Build prompt
        prompt = self._build_turn_prompt()
        system = CODER_SYSTEM_PROMPT.format(tools=json.dumps(TOOL_DEFINITIONS, indent=2))

        try:
            result = await engine.generate(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                mode=self.mode,
                provider=self.provider,
                model=self.model,
            )
            parsed = self._parse_model_response(result.text)
        except Exception as err:
            self.context.error_message = f"Model generation error: {err}"
            self._emit("error", {"message": str(err)})
            return False

        thought = parsed.get("thought", "")
        self._emit("thought", {"thought": thought})

        is_complete = parsed.get("is_complete", False)
        action = parsed.get("action")

        if is_complete or not action:
            self.context.status = "awaiting_approval" if self.context.proposals else "completed"
            self.context.summary = parsed.get("summary") or "Coding task complete. Review proposed changes."
            self._emit("completed", {
                "summary": self.context.summary,
                "proposals_count": len(self.context.proposals),
            })
            return False

        tool_name = action.get("tool")
        parameters = action.get("parameters", {})

        self._emit("tool_call", {
            "tool": tool_name,
            "parameters": parameters,
        })

        # Execute tool
        tool_result = self.registry.execute(tool_name, parameters)
        self.context.record_tool_execution(tool_name, parameters, tool_result)

        self._emit("observation", {
            "tool": tool_name,
            "status": tool_result.status,
            "output": str(tool_result.output)[:1000] if tool_result.output else None,
            "error": tool_result.error,
            "affected_paths": tool_result.affected_paths,
        })

        # Check if plan can advance
        if tool_result.status == "success":
            for step in self.context.plan:
                if step.get("status") == "in_progress":
                    step["status"] = "completed"
                    break

        return True

    def _build_turn_prompt(self) -> str:
        proposals_summary = [
            f"- {p['path']} ({p.get('action')}, +{p.get('additions', 0)}, -{p.get('deletions', 0)})"
            for p in self.context.proposals.values()
        ]

        history_summary = []
        for h in self.context.tool_history[-6:]:
            out_preview = str(h.get('output'))[:400]
            err_preview = h.get('error') or ''
            history_summary.append(
                f"[{h.get('tool')}] status={h.get('status')} {f'error={err_preview}' if err_preview else f'output={out_preview}'}"
            )

        return (
            f"TASK GOAL:\n{self.context.goal}\n\n"
            f"CURRENT PLAN:\n{json.dumps(self.context.plan, indent=2)}\n\n"
            f"CURRENT ACCUMULATED PROPOSALS ({len(self.context.proposals)} files):\n"
            f"{chr(10).join(proposals_summary) if proposals_summary else 'No proposals created yet.'}\n\n"
            f"RECENT TOOL OBSERVATIONS:\n"
            f"{chr(10).join(history_summary) if history_summary else 'No tools executed yet.'}\n\n"
            f"Iteration {self.context.iteration}/{self.context.max_iterations}. Decide the next action."
        )

    def _parse_model_response(self, text: str) -> dict[str, Any]:
        cleaned = text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            cleaned = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:]).strip()

        # If wrapped with arbitrary text, try finding first { and last }
        start_idx = cleaned.find("{")
        end_idx = cleaned.rfind("}")
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            cleaned = cleaned[start_idx : end_idx + 1]

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise ValueError(f"Failed to parse model tool request as JSON: {e}\nRaw output: {text[:200]}")
