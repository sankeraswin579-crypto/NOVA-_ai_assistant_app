import asyncio
import json
import logging
import secrets
from typing import Any, Callable

from pydantic import ValidationError

from app.ai_engine import engine
from .task_context import TaskContext
from .tool_registry import ToolRegistry
from .tool_schemas import TOOL_DEFINITIONS, ToolCall, ToolResult

logger = logging.getLogger(__name__)

CODER_SYSTEM_PROMPT = """You are Nova Autonomous Coding Agent, a senior local-first software engineer.
You understand entire repositories, inspect code before editing, make clean targeted changes, run tests/builds, detect errors, and repair bugs autonomously.

TOOLS:
{tools}

RULES:
1. Operate step-by-step: INSPECT -> PLAN -> EDIT -> TEST/BUILD -> FIX ERRORS -> VERIFY.
2. Always read or search files before editing them. Never guess existing implementations.
3. Prefer 'patch_file' for targeted edits to existing files (provide exact matching lines in 'search' and 'replace'). Use 'edit_file' only when rewriting most of a file, and 'create_file' for new files.
4. All code must be complete and production-ready: never leave placeholders like '// TODO' or '...rest of code...'.
5. After making code changes, verify them with 'git_diff' and, when useful, request only an exact allow-listed command: pytest, python -m pytest/unittest/py_compile/mypy/ruff/flake8, npm test, npm install, npm run dev/test/build/lint/typecheck, npx tsc/vitest/jest, node --test, cargo test/check, go test ./..., or git status/diff/log/show/branch/commit. Never invent a different command prefix. Command timeouts must be 5–180 seconds. Commands always pause for native desktop approval.
6. Return ONLY valid JSON matching this exact schema:
{{
  "thought": "Your reasoning about what the previous output showed and what to do next.",
  "action": {{
    "tool": "read_file" | "create_file" | "patch_file" | "edit_file" | "delete_file" | "search_files" | "list_directory" | "run_command" | "git_status" | "git_diff" | "git_log",
    "parameters": {{ ... }}
  }} | null,
  "completed_step_id": null,
  "is_complete": true | false,
  "summary": "Clear summary of changes and verification results if complete, or null if still working"
}}

When all required changes are made and verified, set "action": null, "is_complete": true, and provide a concise "summary".
"""


class ExecutionLoop:
    """Controls the autonomous PLAN -> ACT -> OBSERVE -> VERIFY cycle."""

    def __init__(
        self,
        context: TaskContext,
        registry: ToolRegistry,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        mode: str = "local-only",
        provider: str | None = None,
        model: str | None = None,
        workspace_summary: str = "",
        auto_apply: bool = False,
        on_stage_proposal: Callable[[dict[str, Any]], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ):
        self.context = context
        self.registry = registry
        self.event_callback = event_callback
        self.mode = mode
        self.provider = provider
        self.model = model
        self.workspace_summary = workspace_summary
        self.auto_apply = auto_apply
        self.on_stage_proposal = on_stage_proposal
        self.should_cancel = should_cancel
        self._parse_failures = 0
        self._invalid_action_failures = 0

    def _emit(self, event_type: str, data: dict[str, Any]):
        if self.event_callback:
            self.event_callback({
                "type": event_type,
                "event_type": event_type,
                "iteration": self.context.iteration,
                **data,
            })

    def _advance_plan(self, completed_step_id: int | None = None, tool_succeeded: bool = False):
        if not self.context.plan:
            return
        if isinstance(completed_step_id, int):
            for step in self.context.plan:
                if step.get("id") == completed_step_id:
                    step["status"] = "completed"
        elif tool_succeeded:
            in_prog = next((s for s in self.context.plan if s.get("status") == "in_progress"), None)
            if in_prog:
                in_prog["status"] = "completed"

        # Ensure next pending step is marked in_progress
        if not any(s.get("status") == "in_progress" for s in self.context.plan):
            for step in self.context.plan:
                if step.get("status") == "pending":
                    step["status"] = "in_progress"
                    break

    async def step(self) -> bool:
        """
        Execute a single iteration of the autonomous loop.
        Returns True if the task should continue, False if completed, cancelled, or halted.
        """
        if self.should_cancel and self.should_cancel():
            self.context.status = "cancelled"
            self.context.summary = "Task cancelled by user."
            self._emit("cancelled", {"message": "Task cancelled by user."})
            return False
        if self.context.pending_approval:
            self.context.status = "awaiting_approval"
            return False

        self.context.iteration += 1
        if self.context.iteration > self.context.max_iterations:
            has_pending = any(p.get("action") == "delete" or not self.auto_apply for p in self.context.proposals.values())
            self.context.status = "awaiting_approval" if (self.context.proposals and has_pending) else (
                "completed" if self.context.proposals else "failed"
            )
            self.context.summary = "Reached maximum execution iteration budget."
            self._emit("limit_reached", {"message": "Iteration limit reached. Pausing for review."})
            return False

        # Ensure an initial plan step is active
        if not any(s.get("status") == "in_progress" for s in self.context.plan):
            for step in self.context.plan:
                if step.get("status") == "pending":
                    step["status"] = "in_progress"
                    break

        prompt = self._build_turn_prompt()
        system = CODER_SYSTEM_PROMPT.format(tools=json.dumps(TOOL_DEFINITIONS, separators=(",", ":")))

        try:
            generation = asyncio.create_task(engine.generate([
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                mode=self.mode,
                provider=self.provider,
                model=self.model,
                allow_local_fallback=self.mode == "automatic",
                on_status=lambda message: self._emit("status", {"message": message}),
                response_format="json",
            ))
            while not generation.done():
                if self.should_cancel and self.should_cancel():
                    generation.cancel()
                    await asyncio.gather(generation, return_exceptions=True)
                    self.context.status = "cancelled"
                    self.context.summary = "Task cancelled by user."
                    self._emit("cancelled", {"message": "Task cancelled by user."})
                    return False
                await asyncio.wait({generation}, timeout=0.2)
            result = await generation
            self.context.provider = result.provider
            self.context.model = result.model
            self._emit("provider", {
                "provider": result.provider,
                "model": result.model,
                "message": f"Coding agent is using {result.provider} · {result.model}.",
            })
            if result.fallback_from:
                self._emit("fallback", {
                    "message": f"Provider fallback: {result.fallback_from}",
                })
            parsed = self._parse_model_response(result.text)
            self._parse_failures = 0
        except asyncio.CancelledError:
            if self.should_cancel and self.should_cancel():
                self.context.status = "cancelled"
                self.context.summary = "Task cancelled by user."
                self._emit("cancelled", {"message": self.context.summary})
                return False
            raise
        except ValueError as parse_err:
            self._parse_failures += 1
            if self._parse_failures <= 2:
                self._emit("error", {"message": f"Retrying after malformed JSON response ({self._parse_failures}/2)"})
                self.context.tool_history.append({
                    "iteration": self.context.iteration,
                    "tool": "_parser",
                    "parameters": {},
                    "status": "error",
                    "output": None,
                    "error": "The previous response was empty, malformed, or incomplete JSON. Return one complete JSON object matching the schema. Do not include markdown fences.",
                })
                return True
            self.context.status = "failed"
            self.context.error_message = f"Local model could not produce a complete tool request after 3 attempts: {parse_err}"
            self._emit("error", {"message": self.context.error_message})
            return False
        except Exception as err:
            logger.exception(
                "Autonomous coding generation failed (task_id=%s, iteration=%s)",
                self.context.task_id,
                self.context.iteration,
            )
            self.context.status = "failed"
            self.context.error_message = f"Model generation error: {err}"
            self._emit("error", {"message": str(err)})
            return False

        thought = parsed.get("thought", "")
        self._emit("thought", {"thought": thought})

        is_complete = parsed.get("is_complete")
        action = parsed.get("action")
        completed_step_id = parsed.get("completed_step_id")

        if not isinstance(is_complete, bool) or not isinstance(thought, str) or (action is None and not is_complete):
            self._invalid_action_failures += 1
            message = "Model returned incomplete coder JSON (missing thought, is_complete, or next action)."
            if self._invalid_action_failures < 3:
                self.context.tool_history.append({
                    "iteration": self.context.iteration,
                    "tool": "_validator",
                    "parameters": {},
                    "status": "error",
                    "output": None,
                    "error": message + " Return a complete response with one tool action, or set is_complete=true only when all plan steps are verified.",
                })
                self._emit("error", {"message": message + " Retrying with a schema reminder."})
                return True
            self.context.status = "failed"
            self.context.error_message = message
            self._emit("error", {"message": message})
            return False

        if action is not None and is_complete:
            self.context.status = "failed"
            self.context.error_message = "Model returned both a tool action and is_complete=true; refusing to treat the incomplete task as successful."
            self._emit("error", {"message": self.context.error_message})
            return False
        if is_complete or not action:
            for step in self.context.plan:
                if step.get("status") in ("pending", "in_progress"):
                    step["status"] = "completed"
            has_unapplied = any(
                p.get("action") == "delete" or not p.get("_applied_in_loop")
                for p in self.context.proposals.values()
            )
            self.context.status = "awaiting_approval" if (self.context.proposals and has_unapplied) else "completed"
            self.context.summary = parsed.get("summary") or "Coding task complete. Review changes."
            self._emit("completed", {
                "summary": self.context.summary,
                "proposals_count": len(self.context.proposals),
            })
            return False

        try:
            validated_call = ToolCall.model_validate(action)
        except ValidationError as error:
            message = f"Model returned an invalid tool call: {error.errors()[0]['msg']}"
            self._invalid_action_failures += 1
            self.context.tool_history.append({
                "iteration": self.context.iteration,
                "tool": "_validation",
                "parameters": {},
                "status": "error",
                "output": None,
                "error": message,
            })
            if self._invalid_action_failures >= 3:
                self.context.status = "failed"
                self.context.error_message = message
                self._emit("error", {"message": message})
                return False
            self._emit("error", {"message": message + " Retrying with a schema reminder."})
            return True

        tool_name = validated_call.tool
        parameters = validated_call.parameters

        previous = self.context.tool_history[-1] if self.context.tool_history else None
        if previous and previous.get("tool") == tool_name and json.dumps(
            previous.get("parameters", {}), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ) == json.dumps(parameters, ensure_ascii=False, sort_keys=True, separators=(",", ":")):
            tool_result = ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error="Repeated the identical tool call without using its previous result. Choose a different action based on the last observation.",
            )
        else:
            tool_result = self.registry.execute(tool_name, parameters)

        self._emit("tool_call", {
            "tool": tool_name,
            "parameters": parameters,
        })
        self.context.record_tool_execution(tool_name, parameters, tool_result)
        if tool_result.status == "error":
            self._invalid_action_failures += 1
        else:
            self._invalid_action_failures = 0
        if tool_result.status == "approval_required":
            approval_id = secrets.token_urlsafe(24)
            self.context.pending_approval = {
                "approval_id": approval_id,
                "tool": tool_name,
                "parameters": parameters,
            }
            self.context.status = "awaiting_approval"
            self._emit("approval_required", {
                "approval_id": approval_id,
                "tool": tool_name,
                "parameters": parameters,
                "message": f"Waiting for approval to run: {parameters.get('command', '')}",
            })
            return False

        # In autonomous edit & verify mode, apply non-destructive edits via checkpoint so tests/builds see real code
        if (
            self.auto_apply
            and self.on_stage_proposal
            and tool_result.status == "success"
            and tool_name in ("create_file", "edit_file", "patch_file")
            and isinstance(tool_result.output, dict)
        ):
            try:
                self.on_stage_proposal(tool_result.output)
                tool_result.output["_applied_in_loop"] = True
                if tool_result.output.get("path") in self.context.proposals:
                    self.context.proposals[tool_result.output["path"]]["_applied_in_loop"] = True
            except Exception as apply_err:
                tool_result.status = "error"
                tool_result.error = f"Failed to stage edit in workspace: {apply_err}"

        self._emit("observation", {
            "tool": tool_name,
            "status": tool_result.status,
            "output": self._format_output_preview(tool_result.output, limit=1500),
            "error": tool_result.error,
            "affected_paths": tool_result.affected_paths,
        })

        if self._invalid_action_failures >= 3:
            self.context.status = "failed"
            self.context.error_message = "The model repeated invalid or unsuccessful tool calls three times. Review the latest tool error and retry with a corrected action."
            self._emit("error", {"message": self.context.error_message})
            return False

        self._advance_plan(
            completed_step_id=completed_step_id,
            tool_succeeded=(tool_result.status == "success"),
        )
        return True

    def _format_output_preview(self, output: Any, limit: int = 1500) -> str | None:
        if output is None:
            return None
        if isinstance(output, (dict, list)):
            text = json.dumps(output, ensure_ascii=False)
        else:
            text = str(output)
        return text[:limit]

    def _build_turn_prompt(self) -> str:
        proposals_summary = [
            f"- {p['path']} ({p.get('action')}, +{p.get('additions', 0)}, -{p.get('deletions', 0)}"
            f"{', applied-with-checkpoint' if p.get('_applied_in_loop') else ', pending-approval'})"
            for p in self.context.proposals.values()
        ]

        history_summary = []
        # Keep the local 3B model's default context budget usable. The complete
        # execution state remains in SQLite; only a compact recent window is sent.
        recent = self.context.tool_history[-4:]
        for idx, h in enumerate(recent):
            char_budget = 1800 if idx == len(recent) - 1 else 700
            out_preview = self._format_output_preview(h.get("output"), limit=char_budget) or ""
            err_preview = (h.get("error") or "")[:500]
            history_summary.append(
                f"[iter {h.get('iteration')} · {h.get('tool')}] status={h.get('status')} "
                f"{f'error={err_preview}' if err_preview else f'output={out_preview}'}"
            )

        workspace_block = f"WORKSPACE CONTEXT:\n{self.workspace_summary[:2200]}\n\n" if self.workspace_summary else ""
        mode_note = (
            "EXECUTION MODE: Autonomous Edit & Verify (non-destructive edits are checkpointed and written so run_command tests real files; delete_file stays staged for approval).\n\n"
            if self.auto_apply
            else "EXECUTION MODE: Safe Proposal Mode (edits are staged in memory and readable via read_file until user approves).\n\n"
        )

        return (
            f"TASK GOAL:\n{self.context.goal}\n\n"
            f"{workspace_block}"
            f"{mode_note}"
            f"CURRENT PLAN (only act on the first in-progress step; one tool call per turn):\n"
            f"{json.dumps(self.context.plan, separators=(',', ':'))[:2200]}\n\n"
            f"CURRENT ACCUMULATED CHANGES ({len(self.context.proposals)} files):\n"
            f"{chr(10).join(proposals_summary[:20]) if proposals_summary else 'No changes staged yet.'}\n\n"
            f"RECENT TOOL OBSERVATIONS:\n"
            f"{chr(10).join(history_summary) if history_summary else 'No tools executed yet.'}\n\n"
            f"Iteration {self.context.iteration}/{self.context.max_iterations}. Make exactly one tool call for the active step, then wait for its observation. "
            "Do not generate multiple files in one action. Prefer patch_file for a targeted change and keep generated file content limited to one file. "
            "For test/build commands, request run_command and wait for explicit desktop approval. Decide the next action."
        )

    def _parse_model_response(self, text: str) -> dict[str, Any]:
        cleaned = text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            cleaned = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:]).strip()

        start_idx = cleaned.find("{")
        end_idx = cleaned.rfind("}")
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            cleaned = cleaned[start_idx : end_idx + 1]

        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as e:
            if not text.strip():
                raise ValueError("the model returned an empty response") from e
            raise ValueError(f"invalid JSON ({e.msg} at character {e.pos})") from e

        if not isinstance(parsed, dict):
            raise ValueError("the model response must be a JSON object")
        required = {"thought", "action", "is_complete"}
        if not required.issubset(parsed):
            raise ValueError("the model response is missing required coder fields")
        if parsed.get("action") is None and parsed.get("is_complete") is not True:
            raise ValueError("the model response omitted its action without marking the task complete")
        return parsed
