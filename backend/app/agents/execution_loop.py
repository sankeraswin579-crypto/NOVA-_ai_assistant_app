import asyncio
import json
import logging
import hashlib
import re
import secrets
from typing import Any, Callable

from pydantic import ValidationError

from app.ai_engine import AIEngineError, engine
from .task_context import TaskContext
from .tool_registry import ToolRegistry
from .tool_schemas import TOOL_DEFINITIONS, ToolCall, ToolResult
from app.workspace.file_operations import sanitize_text_content

logger = logging.getLogger(__name__)

CODER_SYSTEM_PROMPT = """You are Nova Autonomous Coding Agent, a senior local-first software engineer.
You understand entire repositories, inspect code before editing, make clean targeted changes, run tests/builds, detect errors, and repair bugs autonomously.

TOOLS:
{tools}

RULES:
1. Operate step-by-step: INSPECT -> PLAN -> EDIT -> TEST/BUILD -> FIX ERRORS -> VERIFY.
2. Always read or search files before editing them. Never guess existing implementations.
2a. Use the supplied repository inventory. Before edit_file, patch_file, or delete_file, a successful read_file observation for that exact path is required. If a path is missing, use list_directory/search_files and select a path that actually exists.
3. Prefer 'patch_file' for targeted edits to existing files (provide exact matching lines in 'search' and 'replace'). Use 'edit_file' only when rewriting most of a file, and 'create_file' for new files.
4. All code must be complete and production-ready: never leave placeholders like '// TODO' or '...rest of code...'.
5. After making code changes, verify them with 'git_diff' and, when useful, request only an exact allow-listed command: pytest, python -m pytest/unittest/py_compile/mypy/ruff/flake8, npm test, npm install, npm run dev/test/build/lint/typecheck, npx tsc/vitest/jest, node --test, cargo test/check, go test ./..., or git status/diff/log/show/branch/commit. Never invent a different command prefix. Command timeouts must be 5–180 seconds. Commands always pause for native desktop approval.
6. completed_step_id refers to the previous tool result, never the action in the current response. After observing a successful result, set it on your next response only when that evidence proves the active plan step is complete. After a failed call, correct the action; never repeat the same tool and parameters. A staged create_file proposal may be refined by calling create_file again with the updated complete content; it remains review-only and does not write the workspace file.
7. Return ONLY valid JSON matching this exact schema:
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
        self._failed_call_counts = context.failed_call_counts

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
        if isinstance(completed_step_id, int) and tool_succeeded:
            active = next((s for s in self.context.plan if s.get("status") == "in_progress"), None)
            if active and active.get("id") == completed_step_id:
                active["status"] = "completed"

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
                message = str(parse_err)
                self._emit("error", {"category": "structured_output", "retry_count": self._parse_failures,
                                      "provider": self.context.provider, "model": self.context.model,
                                      "operation": "parse_model_response",
                                      "message": f"Malformed model response; retry {self._parse_failures}/2. {message}"})
                self.context.tool_history.append({
                    "iteration": self.context.iteration,
                    "tool": "_parser",
                    "parameters": {},
                    "status": "error",
                    "output": None,
                    "error": f"{message} Return exactly one complete JSON object matching the schema.",
                })
                return True
            self.context.status = "failed"
            self.context.error_message = f"Local model could not produce a complete tool request after 3 attempts: {parse_err}"
            self._emit("error", {"category": "structured_output", "retry_count": self._parse_failures,
                                  "provider": self.context.provider, "model": self.context.model,
                                  "operation": "parse_model_response", "message": self.context.error_message})
            return False
        except AIEngineError as err:
            self.context.status = "failed"
            self.context.error_message = str(err)
            self._emit("error", {"category": "provider", "provider": self.context.provider or self.provider,
                                  "model": self.context.model or self.model, "operation": "generate",
                                  "message": str(err)})
            return False
        except Exception as err:
            logger.exception(
                "Autonomous coding generation failed (task_id=%s, iteration=%s)",
                self.context.task_id,
                self.context.iteration,
            )
            self.context.status = "failed"
            self.context.error_message = f"Model generation error: {err}"
            self._emit("error", {"category": "provider_or_execution", "provider": self.context.provider,
                                  "model": self.context.model, "operation": "generate", "message": str(err)})
            return False

        thought = parsed.get("thought", "")
        self._emit("thought", {"thought": thought})

        is_complete = parsed.get("is_complete")
        action = parsed.get("action")
        completed_step_id = parsed.get("completed_step_id")
        if completed_step_id is not None and self.context.tool_history:
            previous_result = self.context.tool_history[-1]
            has_successful_evidence = (
                previous_result.get("status") == "success"
                and not str(previous_result.get("tool", "")).startswith("_")
            )
            self._advance_plan(
                completed_step_id=completed_step_id,
                tool_succeeded=has_successful_evidence,
            )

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
            unfinished_steps = [
                step for step in self.context.plan
                if step.get("status") in ("pending", "in_progress")
            ]
            if unfinished_steps:
                self._invalid_action_failures += 1
                message = (
                    "The model marked the task complete while plan steps remain unverified. "
                    "Inspect the current diff, request and review relevant checks, then complete "
                    "each remaining step explicitly."
                )
                self.context.tool_history.append({
                    "iteration": self.context.iteration,
                    "tool": "_completion_guard",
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
                self._emit("error", {"message": message + " Retrying with a verification reminder."})
                return True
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

        fingerprint = hashlib.sha256(json.dumps(
            [tool_name, parameters], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        non_repeatable_tools = {"create_file", "edit_file", "patch_file", "delete_file", "run_command"}
        repeated_call = any(
            previous.get("tool") == tool_name
            and previous.get("parameters") == parameters
            and (
                previous.get("status") == "error"
                or tool_name in non_repeatable_tools
            )
            for previous in self.context.tool_history
        )
        edit_requires_read = {"edit_file", "patch_file", "delete_file"}
        has_read_evidence = any(
            previous.get("tool") == "read_file"
            and previous.get("status") == "success"
            and previous.get("parameters", {}).get("path") == parameters.get("path")
            for previous in self.context.tool_history
        )
        if repeated_call or self._failed_call_counts.get(fingerprint, 0):
            tool_result = ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error="Repeated the identical tool call. Use its recorded observation and choose a corrected operation.",
            )
        elif tool_name in edit_requires_read and not has_read_evidence:
            tool_result = ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error=(
                    f"Read '{parameters.get('path', '')}' successfully before editing or deleting it. "
                    "If the path is not in the repository inventory, inspect the directory or search for the correct file."
                ),
            )
        else:
            tool_result = self.registry.execute(tool_name, parameters)

        self._emit("tool_call", {
            "tool": tool_name,
            "parameters": parameters,
        })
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
            self.context.record_tool_execution(tool_name, parameters, tool_result)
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

        if tool_result.status == "error":
            self._invalid_action_failures += 1
            self._failed_call_counts[fingerprint] = self._failed_call_counts.get(fingerprint, 0) + 1
        else:
            self._invalid_action_failures = 0
        self.context.record_tool_execution(tool_name, parameters, tool_result)

        self._emit("observation", {
            "tool": tool_name,
            "status": tool_result.status,
            "output": self._format_output_preview(tool_result.output, limit=1500),
            "error": tool_result.error,
            "affected_paths": tool_result.affected_paths,
        })

        if self._failed_call_counts.get(fingerprint, 0) >= 3:
            self.context.status = "failed"
            self.context.error_message = (
                f"Stopped after the same {tool_name} operation failed three times. "
                f"Latest error: {tool_result.error or 'unknown tool error'}"
            )
            self._emit("error", {"category": "repeated_tool_failure", "operation": tool_name,
                                  "retry_count": self._failed_call_counts[fingerprint],
                                  "message": self.context.error_message})
            return False

        if self._invalid_action_failures >= 3:
            self.context.status = "failed"
            self.context.error_message = "The model repeated invalid or unsuccessful tool calls three times. Review the latest tool error and retry with a corrected action."
            self._emit("error", {"message": self.context.error_message})
            return False

        self._advance_plan()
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
        active_step = next((step for step in self.context.plan if step.get("status") == "in_progress"), None)
        active_step_block = (
            f"ACTIVE PLAN STEP: id={active_step.get('id')} — {active_step.get('description')}\n"
            "Complete only this step. Set completed_step_id on a later turn after its successful observation; "
            "if a tool failed, choose a corrected action and leave completed_step_id null.\n\n"
            if active_step else ""
        )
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
            f"{active_step_block}"
            f"CURRENT ACCUMULATED CHANGES ({len(self.context.proposals)} files):\n"
            f"{chr(10).join(proposals_summary[:20]) if proposals_summary else 'No changes staged yet.'}\n\n"
            f"RECENT TOOL OBSERVATIONS:\n"
            f"{chr(10).join(history_summary) if history_summary else 'No tools executed yet.'}\n\n"
            f"Iteration {self.context.iteration}/{self.context.max_iterations}. Make exactly one tool call for the active step, then wait for its observation. "
            "Do not generate multiple files in one action. Prefer patch_file for a targeted change and keep generated file content limited to one file. "
            "For test/build commands, request run_command and wait for explicit desktop approval. Decide the next action."
            " Mark a plan step complete only after its work is observed or its verification command succeeds. "
            "Never mark all remaining steps complete just to finish; if blocked, explain the blocker and keep the task incomplete."
        )

    def _parse_model_response(self, text: str) -> dict[str, Any]:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("empty response: the model returned no JSON object")
        if cleaned.startswith("```") and cleaned.endswith("```"):
            lines = cleaned.splitlines()
            cleaned = "\n".join(lines[1:-1]).strip()
        start_idx = cleaned.find("{")
        if start_idx < 0:
            raise ValueError("the model returned no JSON object")
        decoder = json.JSONDecoder()
        try:
            parsed, end_idx = decoder.raw_decode(cleaned, start_idx)
        except json.JSONDecodeError as error:
            category = "truncated" if error.pos >= len(cleaned) - 1 else "malformed"
            safe_text, _ = sanitize_text_content(text)
            excerpt = re.sub(r"(?i)(api[_ -]?key\s*[:=]\s*)\S+", r"\1[redacted]", safe_text)[:240]
            raise ValueError(f"{category} JSON ({error.msg} at character {error.pos}); response excerpt: {excerpt}") from error
        tail = cleaned[end_idx:]
        for offset, char in enumerate(tail):
            if char == "{":
                try:
                    decoder.raw_decode(tail, offset)
                except json.JSONDecodeError:
                    continue
                raise ValueError("multiple JSON objects were returned; expected exactly one")

        if not isinstance(parsed, dict):
            raise ValueError("the model response must be a JSON object")
        required = {"thought", "action", "is_complete"}
        allowed = required | {"completed_step_id", "summary"}
        if not required.issubset(parsed) or set(parsed) - allowed:
            raise ValueError("the model response is missing required coder fields")
        if not isinstance(parsed["thought"], str) or not isinstance(parsed["is_complete"], bool):
            raise ValueError("thought must be text and is_complete must be a boolean")
        if parsed["action"] is not None and not isinstance(parsed["action"], dict):
            raise ValueError("action must be an object or null")
        if parsed.get("completed_step_id") is not None and not isinstance(parsed["completed_step_id"], int):
            raise ValueError("completed_step_id must be an integer or null")
        if parsed.get("summary") is not None and not isinstance(parsed["summary"], str):
            raise ValueError("summary must be text or null")
        if parsed.get("action") is None and parsed.get("is_complete") is not True:
            raise ValueError("the model response omitted its action without marking the task complete")
        return parsed
