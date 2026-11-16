from datetime import datetime
import json
import logging
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.models import CodingCheckpoint, CodingTask, CodingTaskEvent
from app.workspace.checkpoint_manager import (
    RollbackError,
    StaleFileError,
    apply_proposals_atomically,
    prepare_checkpoint_manifest,
    rollback_checkpoint_manifest,
)
from .execution_loop import ExecutionLoop
from .planner import generate_initial_plan
from .task_context import TaskContext
from .tool_registry import ToolRegistry

logger = logging.getLogger(__name__)


class CodingAgentOrchestrator:
    """Coordinates autonomous coding workflows, persistent state, approvals and rollbacks."""

    def __init__(self, db: Session):
        self.db = db

    def create_task(
        self,
        task_text: str,
        project_name: str,
        workspace_path: str,
    ) -> CodingTask:
        """Initialize a new autonomous coding task record."""
        task = CodingTask(
            task=task_text,
            project_name=project_name,
            workspace_path=workspace_path,
            status="queued",
            plan="[]",
            proposals="{}",
        )
        self.db.add(task)
        self.db.commit()
        self.db.refresh(task)
        return task

    async def initialize_and_plan(
        self,
        task_id: int,
        workspace_summary: str = "",
        mode: str = "local-only",
        provider: str | None = None,
        model: str | None = None,
    ) -> CodingTask:
        """Produce initial plan and update task state."""
        task = self.db.query(CodingTask).filter(CodingTask.id == task_id).first()
        if not task:
            raise ValueError(f"Coding task {task_id} not found.")

        task.status = "planning"
        self._record_event(task.id, 0, "orchestrator", "plan", "Formulating initial implementation plan.")
        self.db.commit()

        plan = await generate_initial_plan(
            task.task,
            task.project_name,
            workspace_summary=workspace_summary,
            mode=mode,
            provider=provider,
            model=model,
        )

        task.plan = json.dumps(plan)
        task.status = "executing"
        self._record_event(task.id, 0, "orchestrator", "plan", f"Plan formulated with {len(plan)} steps.")
        self.db.commit()
        self.db.refresh(task)
        return task

    async def run_autonomous_loop(
        self,
        task_id: int,
        max_iterations: int = 10,
        mode: str = "local-only",
        provider: str | None = None,
        model: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> CodingTask:
        """Execute the autonomous PLAN -> ACT -> OBSERVE loop until completion or review pause."""
        task = self.db.query(CodingTask).filter(CodingTask.id == task_id).first()
        if not task:
            raise ValueError(f"Coding task {task_id} not found.")

        # Reconstruct TaskContext
        context = TaskContext(
            task_id=task.id,
            goal=task.task,
            project_name=task.project_name,
            workspace_root=task.workspace_path,
            max_iterations=max_iterations,
        )
        context.plan = json.loads(task.plan) if task.plan else []
        if task.proposals:
            proposals_dict = json.loads(task.proposals)
            if isinstance(proposals_dict, dict):
                context.proposals = proposals_dict

        registry = ToolRegistry(task.workspace_path)

        def event_handler(event_data: dict[str, Any]):
            event_type = event_data.get("event_type", "observation")
            message = event_data.get("thought") or event_data.get("message") or f"Executed {event_data.get('tool')}"
            self._record_event(
                task_id=task.id,
                iteration=event_data.get("iteration", 0),
                agent_role="developer",
                event_type=event_type,
                message=message,
                tool_name=event_data.get("tool"),
                tool_input=json.dumps(event_data.get("parameters")) if event_data.get("parameters") else None,
                tool_output=str(event_data.get("output")) if event_data.get("output") else None,
            )
            if on_event:
                on_event(event_data)

        loop = ExecutionLoop(
            context=context,
            registry=registry,
            event_callback=event_handler,
            mode=mode,
            provider=provider,
            model=model,
        )

        should_continue = True
        while should_continue:
            should_continue = await loop.step()

        # Sync back to DB
        task.status = context.status
        task.plan = json.dumps(context.plan)
        task.proposals = json.dumps(context.proposals)
        task.proposal_set_id = context.proposal_set_id
        task.summary = context.summary
        task.error_message = context.error_message
        task.updated_at = datetime.utcnow()
        self.db.commit()
        self.db.refresh(task)
        return task

    def apply_approved_changes(
        self,
        task_id: int,
        approved_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Apply approved change proposals atomically with checkpointing."""
        task = self.db.query(CodingTask).filter(CodingTask.id == task_id).first()
        if not task:
            raise ValueError(f"Coding task {task_id} not found.")

        if task.status not in ("awaiting_approval", "executing"):
            raise ValueError(f"Task cannot be applied in status '{task.status}'.")

        proposals_dict = json.loads(task.proposals) if task.proposals else {}
        if not proposals_dict:
            raise ValueError("No proposals available to apply.")

        all_proposals = list(proposals_dict.values())
        if approved_paths is not None:
            approved_set = set(approved_paths)
            proposals_to_apply = [p for p in all_proposals if p["path"] in approved_set]
        else:
            proposals_to_apply = all_proposals

        if not proposals_to_apply:
            raise ValueError("No approved proposals to apply.")

        task.status = "applying"
        self.db.commit()

        # 1. Create Checkpoint Manifest
        checkpoint_data = prepare_checkpoint_manifest(
            workspace_root=task.workspace_path,
            task_id=task.id,
            project_name=task.project_name,
            proposal_set_id=task.proposal_set_id or "set-0",
            proposals=proposals_to_apply,
        )

        checkpoint = CodingCheckpoint(
            id=checkpoint_data["checkpoint_id"],
            task_id=task.id,
            project_name=task.project_name,
            proposal_set_id=checkpoint_data["proposal_set_id"],
            files_manifest=json.dumps(checkpoint_data["files_manifest"]),
            status="active",
        )
        self.db.add(checkpoint)
        self.db.commit()

        # 2. Atomically Apply Proposals to Workspace
        try:
            result = apply_proposals_atomically(
                workspace_root=task.workspace_path,
                proposals=proposals_to_apply,
                checkpoint=checkpoint_data,
            )
            task.status = "completed"
            self._record_event(
                task.id, 0, "orchestrator", "approval",
                f"Successfully applied {len(proposals_to_apply)} files with checkpoint {checkpoint.id}."
            )
            self.db.commit()
            return {
                "success": True,
                "checkpoint_id": checkpoint.id,
                "applied_files": result["applied_files"],
            }
        except Exception as err:
            task.status = "failed"
            task.error_message = str(err)
            self._record_event(task.id, 0, "orchestrator", "error", f"Apply failed: {err}")
            self.db.commit()
            raise

    def rollback(
        self,
        task_id: int,
        checkpoint_id: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Roll back a task's checkpoint safely."""
        task = self.db.query(CodingTask).filter(CodingTask.id == task_id).first()
        if not task:
            raise ValueError(f"Coding task {task_id} not found.")

        query = self.db.query(CodingCheckpoint).filter(CodingCheckpoint.task_id == task_id)
        if checkpoint_id:
            checkpoint = query.filter(CodingCheckpoint.id == checkpoint_id).first()
        else:
            checkpoint = query.order_by(CodingCheckpoint.created_at.desc()).first()

        if not checkpoint:
            raise ValueError("No checkpoint found to rollback.")

        checkpoint_data = {
            "checkpoint_id": checkpoint.id,
            "files_manifest": json.loads(checkpoint.files_manifest),
        }

        result = rollback_checkpoint_manifest(
            workspace_root=task.workspace_path,
            checkpoint=checkpoint_data,
            force=force,
        )

        checkpoint.status = "rolled_back"
        task.status = "rolled_back"
        self._record_event(
            task.id, 0, "orchestrator", "approval",
            f"Rolled back checkpoint {checkpoint.id} ({len(result['reverted_files'])} files reverted)."
        )
        self.db.commit()
        return result

    def cancel(self, task_id: int) -> CodingTask:
        """Cancel an in-progress task."""
        task = self.db.query(CodingTask).filter(CodingTask.id == task_id).first()
        if not task:
            raise ValueError(f"Coding task {task_id} not found.")
        task.status = "cancelled"
        self._record_event(task.id, 0, "orchestrator", "approval", "Task was cancelled by the user.")
        self.db.commit()
        self.db.refresh(task)
        return task

    def _record_event(
        self,
        task_id: int,
        iteration: int,
        agent_role: str,
        event_type: str,
        message: str,
        tool_name: str | None = None,
        tool_input: str | None = None,
        tool_output: str | None = None,
    ):
        event = CodingTaskEvent(
            task_id=task_id,
            iteration=iteration,
            agent_role=agent_role,
            event_type=event_type,
            message=message,
            tool_name=tool_name,
            tool_input=tool_input,
            tool_output=tool_output,
        )
        self.db.add(event)
