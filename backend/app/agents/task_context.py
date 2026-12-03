import hashlib
import json
from typing import Any


class TaskContext:
    """Maintains in-memory execution state and accumulated proposals for a coding task."""

    def __init__(
        self,
        task_id: int,
        goal: str,
        project_name: str,
        workspace_root: str,
        max_iterations: int = 12,
    ):
        self.task_id = task_id
        self.goal = goal
        self.project_name = project_name
        self.workspace_root = workspace_root
        self.max_iterations = max_iterations
        self.iteration = 0
        self.status = "queued"
        self.plan: list[dict[str, Any]] = []
        self.tool_history: list[dict[str, Any]] = []
        self.proposals: dict[str, dict[str, Any]] = {}
        self.pending_approval: dict[str, Any] | None = None
        self.provider: str | None = None
        self.model: str | None = None
        self.summary: str = ""
        self.error_message: str | None = None
        self.failed_call_counts: dict[str, int] = {}

    @property
    def proposal_set_id(self) -> str:
        """Compute deterministic immutable hash of current proposal set."""
        if not self.proposals:
            return ""
        sorted_items = sorted(self.proposals.items(), key=lambda x: x[0])
        raw = "|".join(
            f"{path}:{p.get('proposed_hash','')}:{p.get('action','')}"
            for path, p in sorted_items
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def set_plan(self, steps: list[dict[str, Any]]):
        self.plan = steps

    def update_plan_step(self, step_id: int, status: str):
        for step in self.plan:
            if step.get("id") == step_id:
                step["status"] = status
                break

    def record_tool_execution(self, tool_name: str, parameters: dict[str, Any], result: Any):
        record = {
            "iteration": self.iteration,
            "tool": tool_name,
            "parameters": parameters,
            "status": getattr(result, "status", "success"),
            "output": getattr(result, "output", str(result)),
            "error": getattr(result, "error", None),
        }
        self.tool_history.append(record)

        # If tool generated or updated a file proposal, store it
        if getattr(result, "status", "") == "success" and tool_name in (
            "create_file", "edit_file", "patch_file", "delete_file",
        ):
            proposal = result.output
            if isinstance(proposal, dict) and "path" in proposal:
                self.proposals[proposal["path"]] = proposal

    def serialize_state(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "project_name": self.project_name,
            "status": self.status,
            "iteration": self.iteration,
            "max_iterations": self.max_iterations,
            "plan": self.plan,
            "tool_history": self.tool_history,
            "pending_approval": self.pending_approval,
            "provider": self.provider,
            "model": self.model,
            "proposals": list(self.proposals.values()),
            "proposal_set_id": self.proposal_set_id,
            "summary": self.summary,
            "error_message": self.error_message,
            "failed_call_counts": self.failed_call_counts,
        }
