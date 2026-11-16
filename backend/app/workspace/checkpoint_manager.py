import json
import os
from pathlib import Path
import secrets
import shutil
import uuid
from typing import Any

from .diff_engine import content_hash
from .file_operations import (
    WorkspaceSecurityError,
    resolve_safe_workspace_path,
    sanitize_text_content,
)


class StaleFileError(RuntimeError):
    """Raised when a file on disk has changed since proposal generation."""
    pass


class RollbackError(RuntimeError):
    """Raised when rolling back a checkpoint fails or encounters subsequent edits."""
    pass


def prepare_checkpoint_manifest(
    workspace_root: str,
    task_id: int,
    project_name: str,
    proposal_set_id: str,
    proposals: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Prepare a checkpoint snapshot record before applying proposals.
    Records current file content, original hash, and proposed hash.
    """
    checkpoint_id = f"cp-{uuid.uuid4().hex[:12]}"
    files_manifest = []

    for proposal in proposals:
        path = proposal["path"]
        action = proposal.get("action", "edit")
        proposed_content = proposal.get("proposed_content", "")
        proposed_h = content_hash(proposed_content) if action != "delete" else ""

        original_content = None
        orig_h = ""

        try:
            full_path = resolve_safe_workspace_path(workspace_root, path, allow_create=True)
            if full_path.exists() and full_path.is_file():
                with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                    original_content = f.read()
                orig_h = content_hash(original_content)
            elif action != "create":
                raise FileNotFoundError(f"Original file for {action} not found: '{path}'")
        except FileNotFoundError:
            if action != "create":
                raise

        files_manifest.append({
            "path": path,
            "action": action,
            "original_content": original_content,
            "original_hash": orig_h,
            "applied_hash": proposed_h,
        })

    return {
        "checkpoint_id": checkpoint_id,
        "task_id": task_id,
        "project_name": project_name,
        "proposal_set_id": proposal_set_id,
        "files_manifest": files_manifest,
    }


def apply_proposals_atomically(
    workspace_root: str,
    proposals: list[dict[str, Any]],
    checkpoint: dict[str, Any],
) -> dict[str, Any]:
    """
    Atomically apply approved proposals to the workspace.
    Enforces stale-file checks.
    If any file write fails, automatically rolls back previously written files in the batch.
    """
    root_path = Path(workspace_root).resolve()
    manifest_by_path = {item["path"]: item for item in checkpoint.get("files_manifest", [])}

    # 1. Pre-validation: Stale check for all files in the batch
    for proposal in proposals:
        path = proposal["path"]
        record = manifest_by_path.get(path)
        if not record:
            raise WorkspaceSecurityError(f"Proposal for '{path}' has no corresponding checkpoint record.")

        action = record["action"]
        target_path = resolve_safe_workspace_path(workspace_root, path, allow_create=True)

        if action in ("edit", "delete"):
            if not target_path.exists():
                raise StaleFileError(f"File '{path}' was deleted before changes could be applied.")
            with open(target_path, "r", encoding="utf-8", errors="replace") as f:
                current_disk_content = f.read()
            current_disk_hash = content_hash(current_disk_content)
            if current_disk_hash != record["original_hash"]:
                raise StaleFileError(f"Stale content detected in '{path}'. The file was modified since the proposal was created.")
        elif action == "create":
            if target_path.exists() and not proposal.get("overwrite", False):
                raise StaleFileError(f"File '{path}' already exists on disk. Creation requires explicit overwrite.")

    # 2. Apply modifications with rollback recovery
    applied_paths: list[str] = []
    temp_files: list[Path] = []

    try:
        for proposal in proposals:
            path = proposal["path"]
            action = proposal.get("action", "edit")
            proposed_content = proposal.get("proposed_content", "")

            # Ensure sanitized content
            sanitized, has_sensitive = sanitize_text_content(proposed_content)
            if has_sensitive:
                raise WorkspaceSecurityError(f"Proposed changes for '{path}' contain sensitive credentials or tokens.")

            target_path = resolve_safe_workspace_path(workspace_root, path, allow_create=True)

            if action == "delete":
                if target_path.exists():
                    target_path.unlink()
                applied_paths.append(path)
            else:
                # Ensure parent directories exist safely
                target_path.parent.mkdir(parents=True, exist_ok=True)

                # Write to temp file first
                tmp_suffix = f".nova-{secrets.token_hex(4)}.tmp"
                temp_path = target_path.with_name(f"{target_path.name}{tmp_suffix}")
                temp_files.append(temp_path)

                with open(temp_path, "w", encoding="utf-8") as f:
                    f.write(sanitized)

                # Atomic replace
                temp_path.replace(target_path)
                applied_paths.append(path)

        return {
            "applied": True,
            "checkpoint_id": checkpoint["checkpoint_id"],
            "applied_files": applied_paths,
        }

    except Exception as err:
        # Roll back any files already written in this operation
        for path in applied_paths:
            record = manifest_by_path.get(path)
            if not record:
                continue
            try:
                target_path = resolve_safe_workspace_path(workspace_root, path, allow_create=True)
                if record["action"] == "create":
                    if target_path.exists():
                        target_path.unlink()
                elif record["original_content"] is not None:
                    with open(target_path, "w", encoding="utf-8") as f:
                        f.write(record["original_content"])
            except Exception:
                pass

        # Cleanup leftover temp files
        for tmp in temp_files:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass

        raise RuntimeError(f"Atomic file modification failed and was rolled back: {err}") from err


def rollback_checkpoint_manifest(
    workspace_root: str,
    checkpoint: dict[str, Any],
    force: bool = False,
) -> dict[str, Any]:
    """
    Roll back an applied checkpoint to its original state.
    Protects against silently overwriting subsequent user edits unless force=True.
    """
    manifest = checkpoint.get("files_manifest", [])
    if not manifest:
        raise RollbackError("Checkpoint contains no files to rollback.")

    # 1. Verification pass: detect if files were modified after application
    if not force:
        for item in manifest:
            path = item["path"]
            action = item["action"]
            applied_hash = item["applied_hash"]

            try:
                target_path = resolve_safe_workspace_path(workspace_root, path, allow_create=True)
                if action in ("create", "edit"):
                    if not target_path.exists():
                        raise RollbackError(f"Cannot rollback: '{path}' was removed after application.")
                    with open(target_path, "r", encoding="utf-8", errors="replace") as f:
                        curr = f.read()
                    if content_hash(curr) != applied_hash:
                        raise RollbackError(
                            f"File '{path}' was modified after this task was completed. "
                            "Rollback aborted to prevent overwriting your subsequent edits."
                        )
            except Exception as e:
                if isinstance(e, RollbackError):
                    raise
                raise RollbackError(f"Error checking '{path}' for rollback: {e}")

    # 2. Execution pass: revert files
    reverted_paths = []
    for item in manifest:
        path = item["path"]
        action = item["action"]
        original_content = item["original_content"]
        target_path = resolve_safe_workspace_path(workspace_root, path, allow_create=True)

        if action == "create":
            if target_path.exists():
                target_path.unlink()
            reverted_paths.append(path)
        elif action in ("edit", "delete"):
            if original_content is not None:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with open(target_path, "w", encoding="utf-8") as f:
                    f.write(original_content)
                reverted_paths.append(path)

    return {
        "rolled_back": True,
        "checkpoint_id": checkpoint["checkpoint_id"],
        "reverted_files": reverted_paths,
    }
