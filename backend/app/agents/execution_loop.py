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
from .tool_schemas import OLLAMA_TOOL_DEFINITIONS, TOOL_DEFINITIONS, TOOL_INPUT_MODELS, ToolCall, ToolResult
from .task_permissions import READ_ONLY_TOOL_NAMES, is_tool_allowed
from app.workspace.file_operations import sanitize_text_content

logger = logging.getLogger(__name__)
MAX_IDENTICAL_TOOL_FAILURES = 2
MAX_UNCHANGED_REPEATS = 3
MAX_NO_PROGRESS_STEPS = 8
MAX_DIRECTORY_EXPLORATION = 4
MAX_NATIVE_CONVERSATION_MESSAGES = 18
MAX_NATIVE_CONVERSATION_CHARS = 14000
INSPECTION_CACHE_TOOLS = {"list_directory", "search_files", "find_files"}

CODER_SYSTEM_PROMPT = """You are Nova Autonomous Coding Agent, a senior local-first software engineer.
You understand entire repositories, inspect code before editing, make clean targeted changes, run tests/builds, detect errors, and repair bugs autonomously.

TOOLS:
{tools}

RULES:
1. Operate step-by-step: INSPECT -> PLAN -> EDIT -> TEST/BUILD -> FIX ERRORS -> VERIFY.
2. Always read or search files before editing them. Never guess existing implementations. Use find_files to locate files by name/glob and get_symbols to inspect functions/classes quickly.
2a. Use the supplied repository inventory. Before edit_file, patch_file, or delete_file, a successful read_file observation for that exact path is required. If a path is missing, use find_files/list_directory/search_files and select a path that actually exists.
3. Prefer 'patch_file' for targeted edits to existing files (provide exact matching lines in 'search' and 'replace'). Use 'edit_file' only when rewriting most of a file, and 'create_file' for new files.
4. All code must be complete and production-ready: never leave placeholders like '// TODO' or '...rest of code...'.
5. After making code changes, verify them with 'git_diff' and, when useful, request only an exact allow-listed command: pytest, python/python3 -m pytest/unittest/py_compile, python -m mypy/ruff/flake8, ruff check, npm test, npm install, npm run dev/test/build/lint/check/typecheck/type-check, npx tsc/vitest/jest/eslint, pnpm test/build/lint/typecheck, node --test, cargo test/check, go test ./..., or git status/diff/log/show/branch/commit. Never invent a different command prefix. Command timeouts must be 5–180 seconds. Commands always pause for native desktop approval.
6. completed_step_id refers to the previous tool result, never the action in the current response. After observing a successful result, set it on your next response only when that evidence proves the active plan step is complete. Reuse cached directory/search observations; after a directory-listing failure, use the repository inventory or read a specific listed file rather than repeating it. After a successful inspection, read relevant source and test files before proposing edits. A staged create_file proposal may be refined by calling create_file again with the updated complete content; it remains review-only unless Autonomous Edit & Verify mode is active.
7. In JSON-action mode, return ONLY valid JSON matching this exact schema:
{{
  "thought": "Your reasoning about what the previous output showed and what to do next.",
  "action": {{
    "tool": "read_file" | "create_file" | "patch_file" | "edit_file" | "delete_file" | "search_files" | "find_files" | "get_symbols" | "list_directory" | "run_command" | "git_status" | "git_diff" | "git_log",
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
        self._repeated_call_counts = context.repeated_call_counts

    def _emit(self, event_type: str, data: dict[str, Any]):
        if self.event_callback:
            self.event_callback({
                "type": event_type,
                "event_type": event_type,
                "iteration": self.context.iteration,
                **data,
            })

    def _uses_native_ollama_tools(self) -> bool:
        """Use native calls whenever Ollama is the selected/local-first agent provider."""
        return self.provider == "ollama" or (
            self.provider is None and self.mode in {"local-only", "local-first", "automatic"}
        )

    def _compact_native_conversation(self) -> None:
        """Keep recent complete Ollama turns within a predictable context budget.

        Drop only whole turns beginning at a user message, so an assistant tool call
        is never separated from the corresponding tool result. The system prompt is
        always retained; older evidence remains available through the compact task
        prompt and persisted tool history.
        """
        messages = self.context.agent_messages
        if not isinstance(messages, list) or not messages:
            return

        system_message = messages[0] if isinstance(messages[0], dict) and messages[0].get("role") == "system" else None
        history = messages[1:] if system_message else messages[:]

        def history_chars(items: list[dict[str, Any]]) -> int:
            return sum(
                len(item.get("content", ""))
                for item in items
                if isinstance(item, dict) and isinstance(item.get("content", ""), str)
            )

        while history and (
            len(history) > MAX_NATIVE_CONVERSATION_MESSAGES
            or history_chars(history) > MAX_NATIVE_CONVERSATION_CHARS
        ):
            # The first item is the current history window's user turn. Find the
            # next user boundary and discard everything before it as one complete
            # assistant/tool exchange.
            next_user = next(
                (index for index, item in enumerate(history[1:], start=1)
                 if isinstance(item, dict) and item.get("role") == "user"),
                None,
            )
            if next_user is None:
                break
            history = history[next_user:]

        self.context.agent_messages = ([system_message] if system_message else []) + history

    def _append_native_tool_result(self, tool_name: str, result: dict[str, Any]) -> None:
        """Append a bounded Ollama tool message to the resumable conversation."""
        try:
            content = json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            content = json.dumps({"status": "error", "error": "Tool result could not be serialized."})
        # Avoid allowing a single source file/tool output to consume the full context.
        if len(content) > 6000:
            content = content[:6000] + "… [tool output truncated]"
        self.context.agent_messages.append({
            "role": "tool",
            "tool_name": tool_name or "unknown_tool",
            "content": content,
        })

    @staticmethod
    def _native_call_to_action(call: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """Convert an Ollama function call into Nova's validated internal action shape."""
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = function.get("name") or call.get("name")
        arguments = function.get("arguments", call.get("arguments", {}))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        tool_name = name.strip() if isinstance(name, str) else ""
        return {"tool": tool_name, "parameters": arguments}, tool_name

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

    def _advance_plan_from_observation(self, tool_name: str, parameters: dict[str, Any], result: ToolResult):
        """Complete a plan step when the successful tool evidence actually fulfills it."""
        if result.status != "success" or not self.context.plan:
            return
        active = next((step for step in self.context.plan if step.get("status") == "in_progress"), None)
        if not active:
            return
        description = str(active.get("description", "")).lower()
        path = str(parameters.get("path", "")).replace("\\", "/").lower().strip("/")
        parts = [part for part in path.split("/") if part]
        output = result.output if isinstance(result.output, dict) else {}
        entries = output.get("entries", []) if isinstance(output.get("entries", []), list) else []
        entry_paths = " ".join(str(item.get("path", "")).lower() for item in entries if isinstance(item, dict))
        proposal_paths = list(self.context.proposals)
        explicit_paths = [path.lower() for path in re.findall(
            r"(?:[a-z0-9_.-]+/)+[a-z0-9_.-]+\.[a-z0-9]+", description
        )]
        complete = False

        if tool_name == "list_directory":
            inspect_words = any(word in description for word in ("inspect", "explore", "structure", "inventory"))
            mentions_tests = any(word in description for word in ("test", "spec"))
            complete = inspect_words and (
                bool(path and path in description)
                or (mentions_tests and any(word in entry_paths for word in ("test_", "/tests", ".test.")))
                or (not mentions_tests and any(word in description for word in ("project root", "repository root")) and not path)
            )
        elif tool_name == "read_file":
            inspect_words = any(word in description for word in ("inspect", "read", "explore", "understand", "review", "analy"))
            successful_reads = {
                str(item.get("parameters", {}).get("path", "")).replace("\\", "/").lower().strip("/")
                for item in self.context.tool_history
                if item.get("tool") == "read_file" and item.get("status") == "success"
            }
            if explicit_paths:
                complete = inspect_words and all(expected in successful_reads for expected in explicit_paths)
                if not successful_reads:
                    complete = inspect_words and explicit_paths == [path]
            else:
                complete = inspect_words and bool(path) and any(
                    observation in description
                    for observation in (path, path.rsplit("/", 1)[-1])
                    if observation
                )
                if explicit_paths == [path] and str(output.get("path", "")) in ("", parameters.get("path")):
                    complete = inspect_words
        elif tool_name in ("create_file", "edit_file", "patch_file"):
            change_words = any(word in description for word in ("implement", "update", "change", "modify", "create", "write", "add"))
            target_matches = any(str(item).lower() == path for item in proposal_paths) if path else False
            if "separate" in description and "frontend" in description:
                target_matches = sum(str(item).lower().startswith("frontend/") for item in proposal_paths) >= 2
            complete = change_words and target_matches
        elif tool_name == "run_command":
            complete = any(word in description for word in ("test", "verify", "build", "lint"))
        elif tool_name == "git_diff":
            complete = any(word in description for word in ("diff", "review", "change"))

        if complete:
            self._advance_plan(completed_step_id=active.get("id"), tool_succeeded=True)

        # Lightweight local projects often have no tests, so a planner step may
        # name a source file that was just read. Move to the next planned action
        # once all explicit inspection targets have actually been observed.
        if tool_name == "read_file" and result.status == "success":
            active = next((step for step in self.context.plan if step.get("status") == "in_progress"), None)
            if active:
                description = str(active.get("description", "")).lower()
                targets = [item.lower() for item in re.findall(
                    r"(?:[a-z0-9_.-]+/)+[a-z0-9_.-]+\.[a-z0-9]+", description
                )]
                observed = {
                    str(item.get("parameters", {}).get("path", "")).replace("\\", "/").lower().strip("/")
                    for item in self.context.tool_history
                    if item.get("tool") == "read_file" and item.get("status") == "success"
                }
                if targets and all(target in observed for target in targets):
                    self._advance_plan(completed_step_id=active.get("id"), tool_succeeded=True)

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
            # An exhausted loop is not evidence that implementation or verification succeeded.
            self.context.status = "awaiting_approval" if (self.context.proposals and has_pending) else "failed"
            self.context.error_message = "Execution iteration budget exhausted before the agent verified completion."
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
        native_ollama = self._uses_native_ollama_tools()
        read_only = self.context.permission_mode == "read_only"
        allowed_tool_definitions = (
            [item for item in TOOL_DEFINITIONS if item["name"] in READ_ONLY_TOOL_NAMES]
            if read_only else TOOL_DEFINITIONS
        )
        allowed_ollama_tool_definitions = (
            [
                item for item in OLLAMA_TOOL_DEFINITIONS
                if item.get("function", {}).get("name") in READ_ONLY_TOOL_NAMES
            ]
            if read_only else OLLAMA_TOOL_DEFINITIONS
        )
        tool_contract = (
            "The callable tools are provided separately using Ollama native function calling. "
            "Use those functions directly; do not write a JSON action object for tool execution."
            if native_ollama
            else json.dumps(allowed_tool_definitions, separators=(",", ":"))
        )
        system = CODER_SYSTEM_PROMPT.format(tools=tool_contract)
        if read_only:
            system += (
                "\n\nTASK PERMISSION: READ-ONLY (ENFORCED BY THE BACKEND).\n"
                "You may only inspect the selected workspace and explain observed contents. "
                "Available tools are limited to read_file, search_files, find_files, get_symbols, "
                "list_directory, git_status, git_diff, and git_log. Never request create_file, "
                "edit_file, patch_file, delete_file, or run_command. Do not create helpers or tests, "
                "do not make changes, and do not execute commands. After collecting the requested "
                "evidence, return the final explanation. The backend will reject any write or command tool call.\n"
            )
        if native_ollama:
            system += (
                "\n\nOLLAMA NATIVE TOOL-CALL MODE (this rule overrides JSON-action mode):\n"
                "For every action, invoke exactly one supplied native function with arguments matching its schema. "
                "Do not describe a function call in prose and do not wrap a function call in JSON. "
                "Wait for and use the returned tool message before choosing the next action. "
                "When all plan steps are complete and verified, do not call a tool; return one JSON object with "
                '\"thought\", \"action\": null, \"is_complete\": true, and \"summary\" fields.\n'
            )

        if native_ollama:
            if not self.context.agent_messages:
                self.context.agent_messages = [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ]
            elif not (
                self.context.agent_messages[-1].get("role") == "user"
                and self.context.agent_messages[-1].get("content") == prompt
            ):
                self.context.agent_messages.append({"role": "user", "content": prompt})
            self._compact_native_conversation()
            request_messages = self.context.agent_messages
        else:
            request_messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ]

        native_tool_name = ""
        native_response = False
        try:
            generation = asyncio.create_task(engine.generate(
                request_messages,
                mode=self.mode,
                provider=self.provider,
                model=self.model,
                allow_local_fallback=self.mode == "automatic",
                on_status=lambda message: self._emit("status", {"message": message}),
                response_format="json",
                tools=allowed_ollama_tool_definitions if native_ollama else None,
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
            if native_ollama and result.tool_calls:
                assistant_message = result.assistant_message or {
                    "role": "assistant", "content": result.text, "tool_calls": result.tool_calls,
                }
                self.context.agent_messages.append(assistant_message)
            elif native_ollama and result.assistant_message:
                self.context.agent_messages.append(result.assistant_message)
            if native_ollama and result.tool_calls:
                native_response = True
                if len(result.tool_calls) != 1:
                    for call in result.tool_calls:
                        action_from_call, call_name = self._native_call_to_action(call)
                        self._append_native_tool_result(call_name or "unknown_tool", {
                            "status": "error",
                            "error": "Nova executes one tool call per agent turn. Retry with exactly one function call.",
                        })
                    self._invalid_action_failures += 1
                    message = "Ollama returned multiple tool calls in one turn; all were rejected without execution."
                    self.context.tool_history.append({
                        "iteration": self.context.iteration, "tool": "_native_tool_validator",
                        "parameters": {}, "status": "error", "output": None, "error": message,
                    })
                    self._emit("error", {"category": "native_tool_validation", "message": message})
                    if self._invalid_action_failures >= 3:
                        self.context.status = "failed"
                        self.context.error_message = message
                        return False
                    return True
                action, native_tool_name = self._native_call_to_action(result.tool_calls[0])
                parsed = {
                    "thought": result.text.strip() or f"Calling {native_tool_name or 'requested tool'}.",
                    "action": action,
                    "completed_step_id": None,
                    "is_complete": False,
                }
            else:
                if native_ollama and result.text.strip():
                    # Preserve a final/plain assistant response before adding the next corrective user turn.
                    if not result.assistant_message:
                        self.context.agent_messages.append({"role": "assistant", "content": result.text})
                try:
                    parsed = self._parse_model_response(result.text)
                except ValueError as parse_err:
                    unfinished = [
                        s for s in self.context.plan
                        if s.get("status") in ("pending", "in_progress")
                    ]
                    has_evidence = any(
                        item.get("status") == "success" and not str(item.get("tool", "")).startswith("_")
                        for item in self.context.tool_history
                    )
                    if (
                        native_ollama
                        and "no JSON object" in str(parse_err)
                        and not unfinished
                        and has_evidence
                        and result.text.strip()
                    ):
                        parsed = {
                            "thought": "Summarizing completed work.",
                            "action": None,
                            "completed_step_id": None,
                            "is_complete": True,
                            "summary": result.text.strip()[:4000],
                        }
                    else:
                        raise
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
            if self.context.permission_mode == "read_only" and unfinished_steps:
                has_read_evidence = any(
                    item.get("tool") in READ_ONLY_TOOL_NAMES and item.get("status") == "success"
                    for item in self.context.tool_history
                )
                if has_read_evidence and isinstance(parsed.get("summary"), str) and parsed["summary"].strip():
                    for step in unfinished_steps:
                        step["status"] = "completed"
                    unfinished_steps = []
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
            if self.context.permission_mode == "read_only":
                verified = not unfinished_steps and any(
                    item.get("tool") in READ_ONLY_TOOL_NAMES and item.get("status") == "success"
                    for item in self.context.tool_history
                )
                self.context.status = "completed" if verified else "failed"
                if not verified:
                    self.context.error_message = "The read-only agent stopped without inspecting any workspace files."
            else:
                # Even a model's completion claim cannot turn unverified changes into success.
                verified = not unfinished_steps and any(
                    item.get("tool") == "run_command" and item.get("status") == "success"
                    for item in self.context.tool_history
                )
                self.context.status = "awaiting_approval" if (self.context.proposals and has_unapplied) else (
                    "completed" if verified else "failed"
                )
                if not verified and not (self.context.proposals and has_unapplied):
                    self.context.error_message = "The agent stopped without a successful verification command."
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
            if native_response:
                self._append_native_tool_result(native_tool_name or "unknown_tool", {"status": "error", "error": message})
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

        # This is a hard server-side guard, not a prompt suggestion. A model
        # requesting a forbidden action terminates the task before registry
        # execution, proposal staging, or command approval can occur.
        if not is_tool_allowed(self.context.permission_mode, tool_name):
            message = (
                f"Permission violation: task '{self.context.task_id}' is read-only, but the model requested "
                f"'{tool_name}'. No file was changed and no command was executed. "
                "Start a new workspace-write task to request modifications."
            )
            denied_result = ToolResult(tool=tool_name, status="error", output=None, error=message)
            self._emit("tool_call", {"tool": tool_name, "parameters": parameters})
            self.context.record_tool_execution(tool_name, parameters, denied_result)
            if native_response:
                self._append_native_tool_result(tool_name, {
                    "status": "error",
                    "output": None,
                    "error": message,
                })
            self.context.status = "failed"
            self.context.error_message = message
            self.context.summary = "Stopped because the model requested an operation outside the task's read-only permission."
            self._emit("permission_violation", {
                "category": "permission_violation",
                "tool": tool_name,
                "message": message,
            })
            return False

        try:
            normalized_parameters = TOOL_INPUT_MODELS[tool_name].model_validate(parameters).model_dump(exclude_none=True)
        except ValidationError:
            # Let ToolRegistry return its normal repairable validation result.
            normalized_parameters = dict(parameters)
        if isinstance(normalized_parameters.get("path"), str):
            normalized_parameters["path"] = normalized_parameters["path"].replace("\\", "/").strip()
        fingerprint = hashlib.sha256(json.dumps(
            [tool_name, normalized_parameters], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        cached_inspection = self.context.inspection_cache.get(fingerprint) if tool_name in INSPECTION_CACHE_TOOLS else None
        repeated_count = self._repeated_call_counts.get(fingerprint, 0)
        reused_cache = False
        suppressed_repeat = False
        edit_requires_read = {"edit_file", "patch_file", "delete_file"}
        prior_reads = {
            str(previous.get("parameters", {}).get("path", "")).replace("\\", "/").strip()
            for previous in self.context.tool_history
            if previous.get("tool") == "read_file" and previous.get("status") == "success"
        }
        has_read_evidence = any(
            previous.get("tool") == "read_file"
            and previous.get("status") == "success"
            and str(previous.get("parameters", {}).get("path", "")).replace("\\", "/").strip()
            == str(normalized_parameters.get("path", "")).replace("\\", "/").strip()
            for previous in self.context.tool_history
        )
        non_repeatable_tools = {"create_file", "edit_file", "patch_file", "delete_file", "run_command"}
        already_succeeded = False
        if tool_name in non_repeatable_tools:
            for previous in self.context.tool_history:
                if previous.get("tool") != tool_name or previous.get("status") != "success":
                    continue
                try:
                    previous_parameters = TOOL_INPUT_MODELS[tool_name].model_validate(
                        previous.get("parameters", {})
                    ).model_dump(exclude_none=True)
                    if isinstance(previous_parameters.get("path"), str):
                        previous_parameters["path"] = previous_parameters["path"].replace("\\", "/").strip()
                except ValidationError:
                    previous_parameters = previous.get("parameters", {})
                if previous_parameters == normalized_parameters:
                    already_succeeded = True
                    break
        successful_directory_calls = sum(
            1 for previous in self.context.tool_history
            if previous.get("tool") == "list_directory" and previous.get("status") == "success"
        )
        if already_succeeded:
            suppressed_repeat = True
            self._repeated_call_counts[fingerprint] = repeated_count + 1
            tool_result = ToolResult(
                tool=tool_name, status="error", output=None,
                error=("This exact action already succeeded. Inspect its staged diff or read the current file, "
                       "then make a meaningfully different change if needed."),
            )
        elif tool_name == "list_directory" and successful_directory_calls >= MAX_DIRECTORY_EXPLORATION and not prior_reads:
            suppressed_repeat = True
            self._repeated_call_counts[fingerprint] = repeated_count + 1
            tool_result = ToolResult(
                tool=tool_name, status="error", output=None,
                error=("Repository structure has already been inspected. Stop listing folders and read one of the "
                       "relevant source or test files from the supplied inventory."),
            )
        elif cached_inspection is not None and repeated_count < MAX_UNCHANGED_REPEATS:
            reused_cache = True
            self._repeated_call_counts[fingerprint] = repeated_count + 1
            cached_output = dict(cached_inspection["output"])
            cached_output["_cached_reuse"] = True
            tool_result = ToolResult(tool=tool_name, status="success", output=cached_output)
        elif cached_inspection is not None:
            suppressed_repeat = True
            self._repeated_call_counts[fingerprint] = repeated_count + 1
            tool_result = ToolResult(
                tool=tool_name, status="error", output=cached_inspection["output"],
                error="This directory/search result is already cached and unchanged. Do not repeat this call; read a listed relevant file or search for a specific symbol.",
            )
        elif self._failed_call_counts.get(fingerprint, 0) >= MAX_IDENTICAL_TOOL_FAILURES:
            suppressed_repeat = True
            self._repeated_call_counts[fingerprint] = repeated_count + 1
            tool_result = ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error=(f"This identical call has failed {MAX_IDENTICAL_TOOL_FAILURES} times. Do not repeat it. "
                       "Use the supplied repository inventory, search for a specific symbol, or read a relevant file path directly."),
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
            tool_result = self.registry.execute(tool_name, normalized_parameters)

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
            if native_response:
                self._append_native_tool_result(tool_name, {
                    "status": "approval_required",
                    "output": tool_result.output,
                    "error": tool_result.error,
                    "message": "The command has not run. Awaiting explicit user approval.",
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

        meaningful_progress = not reused_cache
        if tool_result.status == "success" and tool_name == "search_files" and isinstance(tool_result.output, dict):
            meaningful_progress = meaningful_progress and tool_result.output.get("total_matches", 0) > 0
        if tool_result.status == "success" and tool_name == "list_directory" and isinstance(tool_result.output, dict):
            meaningful_progress = meaningful_progress and bool(tool_result.output.get("entries"))
        if tool_result.status == "success" and tool_name == "read_file" and isinstance(tool_result.output, dict):
            meaningful_progress = meaningful_progress and bool(str(tool_result.output.get("content", "")).strip())

        if tool_result.status == "error":
            if not suppressed_repeat:
                self._failed_call_counts[fingerprint] = self._failed_call_counts.get(fingerprint, 0) + 1
            self.context.no_progress_count += 1
        elif not meaningful_progress:
            self.context.no_progress_count += 1
        else:
            self.context.no_progress_count = 0

        if tool_result.status == "success" and not reused_cache:
            self._invalid_action_failures = 0
            self._repeated_call_counts.pop(fingerprint, None)
            if tool_name in INSPECTION_CACHE_TOOLS and isinstance(tool_result.output, dict):
                self.context.inspection_cache[fingerprint] = {
                    "tool": tool_name,
                    "parameters": normalized_parameters,
                    "output": tool_result.output,
                }
            if tool_name in ("create_file", "edit_file", "patch_file", "delete_file") and tool_result.status == "success":
                self.context.inspection_cache.clear()
        self.context.record_tool_execution(tool_name, parameters, tool_result)
        if native_response:
            self._append_native_tool_result(tool_name, {
                "status": tool_result.status,
                "output": tool_result.output,
                "error": tool_result.error,
                "affected_paths": tool_result.affected_paths,
            })
        self._advance_plan_from_observation(tool_name, normalized_parameters, tool_result)

        self._emit("observation", {
            "tool": tool_name,
            "status": tool_result.status,
            "output": self._format_output_preview(tool_result.output, limit=1500),
            "error": tool_result.error,
            "affected_paths": tool_result.affected_paths,
        })

        if suppressed_repeat and repeated_count >= MAX_UNCHANGED_REPEATS + 1:
            self.context.status = "failed"
            self.context.error_message = (
                f"Stopped after {tool_name} made no progress despite {MAX_UNCHANGED_REPEATS} recovery hints. "
                f"Latest error: {tool_result.error or 'unknown tool error'}"
            )
            self._emit("error", {"category": "repeated_tool_no_progress", "operation": tool_name,
                                  "retry_count": self._repeated_call_counts[fingerprint],
                                  "message": self.context.error_message})
            return False

        if self.context.no_progress_count >= MAX_NO_PROGRESS_STEPS:
            self.context.status = "failed"
            self.context.error_message = "The agent made no meaningful progress after bounded tool retries. Review the latest tool result and resume with a corrected action."
            self._emit("error", {"message": self.context.error_message})
            return False

        self._advance_plan()
        return True

    def _format_output_preview(self, output: Any, limit: int = 1500, tool_name: str | None = None) -> str | None:
        if output is None:
            return None
        if tool_name == "read_file" and isinstance(output, dict) and isinstance(output.get("content"), str):
            start = int(output.get("line_start") or 1)
            lines = output["content"].splitlines()
            numbered = "\n".join(f"L{start + idx}: {line}" for idx, line in enumerate(lines))
            meta = f"path={output.get('path')} (lines {start}-{start + len(lines) - 1} of {output.get('total_lines', len(lines))})"
            return f"{meta}\n{numbered}"[:limit]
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
        # Keep the local model's context budget compact while preserving line-numbered
        # reads and the latest command/test traceback across multi-step repairs.
        recent = self.context.tool_history[-6:]
        recent_start_idx = max(0, len(self.context.tool_history) - len(recent))
        for idx, h in enumerate(recent):
            char_budget = 2200 if idx == len(recent) - 1 else 800
            out_preview = self._format_output_preview(h.get("output"), limit=char_budget, tool_name=h.get("tool")) or ""
            err_preview = (h.get("error") or "")[:600]
            history_summary.append(
                f"[iter {h.get('iteration')} · {h.get('tool')}] status={h.get('status')} "
                f"{f'error={err_preview}' if err_preview else f'output={out_preview}'}"
            )

        # Pin the most recent read_file snapshots that aged out of the 6-turn window
        # and the latest run_command output if it aged out.
        pinned_sections: list[str] = []
        recent_read_paths = {
            str(h.get("parameters", {}).get("path", "")).replace("\\", "/").strip()
            for h in recent
            if h.get("tool") == "read_file" and h.get("status") == "success"
        }
        seen_pinned_reads: set[str] = set()
        for h in reversed(self.context.tool_history[:recent_start_idx]):
            if h.get("tool") == "read_file" and h.get("status") == "success":
                rel = str(h.get("parameters", {}).get("path", "")).replace("\\", "/").strip()
                if rel and rel not in recent_read_paths and rel not in seen_pinned_reads:
                    seen_pinned_reads.add(rel)
                    preview = self._format_output_preview(h.get("output"), limit=900, tool_name="read_file")
                    if preview:
                        pinned_sections.append(f"[earlier read] {preview}")
                    if len(seen_pinned_reads) >= 2:
                        break
        has_recent_cmd = any(h.get("tool") == "run_command" for h in recent)
        if not has_recent_cmd:
            for h in reversed(self.context.tool_history[:recent_start_idx]):
                if h.get("tool") == "run_command":
                    cmd_out = self._format_output_preview(h.get("output"), limit=1000) or (h.get("error") or "")[:600]
                    pinned_sections.append(f"[latest run_command · {h.get('status')}] {cmd_out}")
                    break

        pinned_block = (
            "PINNED CONTEXT (retained from earlier steps):\n" + "\n".join(pinned_sections) + "\n\n"
            if pinned_sections else ""
        )
        workspace_block = f"WORKSPACE CONTEXT:\n{self.workspace_summary[:2600]}\n\n" if self.workspace_summary else ""
        cached_directories = []
        for cached in self.context.inspection_cache.values():
            if cached.get("tool") == "list_directory":
                entries = cached.get("output", {}).get("entries", [])
                cached_directories.append(
                    f"{cached.get('parameters', {}).get('path', '.')}: "
                    + ", ".join(entry.get("path", "") for entry in entries[:30])
                )
        directory_block = (
            "CACHED DIRECTORY RESULTS (reuse these; do not list the same directory again):\n"
            + "\n".join(cached_directories[-4:]) + "\n\n"
            if cached_directories else ""
        )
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
            f"{directory_block}"
            f"{pinned_block}"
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
            "For test/build commands, request run_command and wait for explicit desktop approval. After an inspection call, "
            "use its result to read relevant files; do not keep exploring unrelated folders. If a tool reports an error, "
            "change the path or tool on the next turn and follow the recovery hint. Decide the next action."
            " Mark a plan step complete only after its work is observed or its verification command succeeds. "
            "Never mark all remaining steps complete just to finish; if blocked, explain the blocker and keep the task incomplete."
        )

    @staticmethod
    def _normalize_action(action: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(action)
        if "tool" in normalized and "parameters" not in normalized:
            tool_name = normalized.pop("tool")
            params = {k: v for k, v in normalized.items() if v is not None}
            normalized = {"tool": tool_name, "parameters": params}
        params = normalized.get("parameters")
        tool_name = normalized.get("tool")
        if isinstance(params, dict):
            p = dict(params)
            if "path" not in p:
                for alias in ("file_path", "file", "filename", "filepath"):
                    if isinstance(p.get(alias), str):
                        p["path"] = p.pop(alias)
                        break
            if tool_name == "patch_file":
                if "search" not in p:
                    for alias in ("old_text", "old_string", "find", "target"):
                        if isinstance(p.get(alias), str):
                            p["search"] = p.pop(alias)
                            break
                if "replace" not in p:
                    for alias in ("new_text", "new_string", "replacement"):
                        if isinstance(p.get(alias), str):
                            p["replace"] = p.pop(alias)
                            break
            elif tool_name == "edit_file" and "proposed_content" not in p and isinstance(p.get("content"), str):
                p["proposed_content"] = p.pop("content")
            elif tool_name == "create_file" and "content" not in p and isinstance(p.get("proposed_content"), str):
                p["content"] = p.pop("proposed_content")
            elif tool_name == "run_command" and "command" not in p and isinstance(p.get("cmd"), str):
                p["command"] = p.pop("cmd")
            elif tool_name == "search_files" and "query" not in p and isinstance(p.get("pattern"), str):
                p["query"] = p.pop("pattern")
            elif tool_name == "find_files" and "pattern" not in p and isinstance(p.get("query"), str):
                p["pattern"] = p.pop("query")
            normalized["parameters"] = p
        return normalized

    def _extract_embedded_tool_call(self, parsed: dict[str, Any]) -> dict[str, Any] | None:
        """Recover tool calls emitted as JSON text by smaller local Ollama models."""
        name: Any = None
        args: Any = {}
        if isinstance(parsed.get("function"), dict):
            fn = parsed["function"]
            name = fn.get("name")
            args = fn.get("arguments", {})
        elif isinstance(parsed.get("name"), str) and ("arguments" in parsed or "parameters" in parsed or parsed["name"] in TOOL_INPUT_MODELS):
            name = parsed["name"]
            args = parsed.get("arguments") if parsed.get("arguments") is not None else parsed.get("parameters", {})
        elif isinstance(parsed.get("tool"), str) and "thought" not in parsed:
            name = parsed["tool"]
            args = parsed.get("parameters") if parsed.get("parameters") is not None else parsed.get("arguments", {})

        if not isinstance(name, str) or name.strip() not in TOOL_INPUT_MODELS:
            return None
        tool_name = name.strip()
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        return {
            "thought": f"Calling {tool_name}.",
            "action": self._normalize_action({"tool": tool_name, "parameters": args}),
            "completed_step_id": None,
            "is_complete": False,
        }

    def _parse_model_response(self, text: str) -> dict[str, Any]:
        cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
        cleaned = re.sub(r"</?tool_call>", "", cleaned, flags=re.IGNORECASE).strip()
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
        if "thought" not in parsed and isinstance(parsed.get("reasoning"), str):
            parsed["thought"] = parsed.pop("reasoning")
        if "completed_step_id" not in parsed and "step_id" in parsed:
            parsed["completed_step_id"] = parsed.pop("step_id")

        required = {"thought", "action", "is_complete"}
        allowed = required | {"completed_step_id", "summary"}
        if not required.issubset(parsed):
            embedded = self._extract_embedded_tool_call(parsed)
            if embedded is not None:
                return embedded
            raise ValueError("the model response is missing required coder fields")
        # Tolerate benign extra keys from local models while keeping required types strict.
        parsed = {key: value for key, value in parsed.items() if key in allowed}
        if not isinstance(parsed["thought"], str) or not isinstance(parsed["is_complete"], bool):
            raise ValueError("thought must be text and is_complete must be a boolean")
        if parsed["action"] is not None:
            if not isinstance(parsed["action"], dict):
                raise ValueError("action must be an object or null")
            parsed["action"] = self._normalize_action(parsed["action"])
        if parsed.get("completed_step_id") is not None and not isinstance(parsed["completed_step_id"], int):
            raise ValueError("completed_step_id must be an integer or null")
        if parsed.get("summary") is not None and not isinstance(parsed["summary"], str):
            raise ValueError("summary must be text or null")
        if parsed.get("action") is None and parsed.get("is_complete") is not True:
            if isinstance(parsed.get("summary"), str) and parsed["summary"].strip():
                parsed["is_complete"] = True
            else:
                raise ValueError("the model response omitted its action without marking the task complete")
        return parsed
