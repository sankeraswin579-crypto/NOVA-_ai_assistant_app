import difflib
import hashlib
import re

def content_hash(content: str) -> str:
    """Compute SHA-256 hex digest of normalized content."""
    # Normalize CRLF to LF for deterministic hashing across platforms
    normalized = content.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

def compute_unified_diff(
    original_content: str,
    proposed_content: str,
    filepath: str,
) -> dict:
    """
    Compute standard unified diff and line-level changes.
    Returns:
        {
            "filepath": str,
            "unified_diff": str,
            "additions": int,
            "deletions": int,
            "original_hash": str,
            "proposed_hash": str,
            "is_new_file": bool,
            "is_deleted": bool,
            "hunks": list[dict],
        }
    """
    orig_normalized = original_content.replace("\r\n", "\n")
    prop_normalized = proposed_content.replace("\r\n", "\n")

    orig_hash = content_hash(original_content) if original_content else ""
    prop_hash = content_hash(proposed_content) if proposed_content else ""

    orig_lines = orig_normalized.splitlines(keepends=True) if original_content else []
    prop_lines = prop_normalized.splitlines(keepends=True) if proposed_content else []

    is_new = len(orig_lines) == 0 and len(prop_lines) > 0
    is_deleted = len(orig_lines) > 0 and len(prop_lines) == 0

    from_file = f"a/{filepath}" if not is_new else "/dev/null"
    to_file = f"b/{filepath}" if not is_deleted else "/dev/null"

    diff_lines = list(difflib.unified_diff(
        orig_lines,
        prop_lines,
        fromfile=from_file,
        tofile=to_file,
        lineterm="\n",
    ))

    unified_diff_str = "".join(diff_lines)

    additions = 0
    deletions = 0
    hunks = []
    current_hunk = None

    for line in diff_lines:
        if line.startswith("@@"):
            # Parse hunk header: @@ -old_start,old_count +new_start,new_count @@
            match = re.match(r"^@@\s*-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s*@@", line)
            if match:
                current_hunk = {
                    "header": line.strip(),
                    "old_start": int(match.group(1)),
                    "old_lines": int(match.group(2) or 1),
                    "new_start": int(match.group(3)),
                    "new_lines": int(match.group(4) or 1),
                    "lines": [],
                }
                hunks.append(current_hunk)
        elif current_hunk is not None:
            if line.startswith("+") and not line.startswith("+++"):
                additions += 1
                current_hunk["lines"].append({"type": "add", "content": line[1:]})
            elif line.startswith("-") and not line.startswith("---"):
                deletions += 1
                current_hunk["lines"].append({"type": "delete", "content": line[1:]})
            else:
                current_hunk["lines"].append({"type": "context", "content": line[1:] if line.startswith(" ") else line})

    return {
        "filepath": filepath,
        "unified_diff": unified_diff_str,
        "additions": additions,
        "deletions": deletions,
        "original_hash": orig_hash,
        "proposed_hash": prop_hash,
        "is_new_file": is_new,
        "is_deleted": is_deleted,
        "hunks": hunks,
    }
