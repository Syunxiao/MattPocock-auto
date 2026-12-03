#!/usr/bin/env python3
"""Atomically persist progress for the active v4 SliceExecution attempt."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PROGRESS_FIELDS = {
    "version",
    "workflowId",
    "requirementHash",
    "sliceId",
    "attempt",
    "status",
    "phase",
    "completedItems",
    "remainingItems",
    "changedFiles",
    "completedVerificationIds",
    "failedChecks",
    "evidenceFiles",
    "knownIssues",
    "updatedAt",
}
CONTINUATION_FIELDS = {
    "version",
    "workflowId",
    "requirementHash",
    "sliceId",
    "attempt",
    "previousAgentId",
    "completedItems",
    "remainingItems",
    "changedFiles",
    "completedVerificationIds",
    "failedChecks",
    "evidenceFiles",
    "knownIssues",
    "exactNextAction",
    "createdAt",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def resolve_project_path(root: Path, raw: str, *, must_exist: bool = False) -> Path:
    candidate = Path(raw)
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path is outside the project: {raw}") from exc
    if must_exist and not resolved.is_file():
        raise ValueError(f"file does not exist: {raw}")
    return resolved


def read_state(root: Path) -> dict[str, Any]:
    state_path = root / ".auto-development" / "workflow-state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read workflow state: {exc}") from exc
    if not isinstance(state, dict) or state.get("version") != "4" or state.get("workflowMode") != "vertical-slices":
        raise ValueError("slice progress requires an active auto-development v4 workflow")
    dispatch = state.get("activeDispatch") or {}
    if dispatch.get("stage") != "SliceExecution" or not dispatch.get("sliceId"):
        raise ValueError("slice progress requires an active SliceExecution dispatch")
    if not isinstance(dispatch.get("attempt"), int) or isinstance(dispatch.get("attempt"), bool):
        raise ValueError("active dispatch has no valid slice attempt")
    return state


def require_string(payload: dict[str, Any], field: str) -> None:
    if not isinstance(payload.get(field), str) or not payload[field].strip():
        raise ValueError(f"{field} must be a non-empty string")


def validate_identity(payload: dict[str, Any], state: dict[str, Any]) -> None:
    dispatch = state["activeDispatch"]
    expected = {
        "workflowId": state.get("workflowId"),
        "requirementHash": (state.get("requirement") or {}).get("hash"),
        "sliceId": dispatch.get("sliceId"),
        "attempt": dispatch.get("attempt"),
    }
    if any(payload.get(field) != value for field, value in expected.items()):
        raise ValueError("progress identity does not match the active workflow dispatch")


def validate_check_list(value: Any, field: str) -> None:
    if not isinstance(value, list) or any(not isinstance(check, dict) for check in value):
        raise ValueError(f"{field} must be an array of objects")


def validate_common(
    payload: dict[str, Any], fields: set[str], state: dict[str, Any], required_fields: set[str] | None = None
) -> None:
    required = required_fields or fields
    if not required.issubset(payload) or not set(payload).issubset(fields):
        missing = required - set(payload)
        extra = set(payload) - fields
        details = []
        if missing:
            details.append("missing: " + ", ".join(sorted(missing)))
        if extra:
            details.append("unknown: " + ", ".join(sorted(extra)))
        raise ValueError("invalid progress fields (" + "; ".join(details) + ")")
    if payload.get("version") != "1.0":
        raise ValueError("progress version must be 1.0")
    validate_identity(payload, state)
    require_string(payload, "phase" if "phase" in payload else "exactNextAction")
    timestamp_field = "updatedAt" if "updatedAt" in payload else "createdAt"
    require_string(payload, timestamp_field)
    for field in ("completedItems", "remainingItems", "changedFiles", "evidenceFiles"):
        value = payload.get(field)
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError(f"{field} must be an array of non-empty strings")
    verification_ids = payload.get("completedVerificationIds")
    if (
        not isinstance(verification_ids, list)
        or any(not isinstance(item, str) or not item.strip() for item in verification_ids)
        or len(verification_ids) != len(set(verification_ids))
    ):
        raise ValueError("completedVerificationIds must be an array of unique non-empty strings")
    for field in ("failedChecks", "knownIssues"):
        validate_check_list(payload.get(field), field)
    if not isinstance(payload.get("attempt"), int) or isinstance(payload.get("attempt"), bool) or payload["attempt"] < 1:
        raise ValueError("attempt must be a positive integer")


def validate_progress(payload: Any, state: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise ValueError("progress must be a JSON object")
    validate_common(payload, PROGRESS_FIELDS, state)
    if payload.get("status") not in {"draft", "continuation_required"}:
        raise ValueError("progress status must be draft or continuation_required")


def validate_continuation(payload: Any, state: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise ValueError("continuation must be a JSON object")
    validate_common(payload, CONTINUATION_FIELDS, state, CONTINUATION_FIELDS - {"previousAgentId"})
    if "previousAgentId" in payload:
        require_string(payload, "previousAgentId")
    require_string(payload, "exactNextAction")


def progress_paths(root: Path, state: dict[str, Any]) -> tuple[Path, Path]:
    dispatch = state["activeDispatch"]
    plan_dir = resolve_project_path(root, str(state.get("planDir")))
    progress_dir = (plan_dir / "slice-progress").resolve()
    try:
        progress_dir.relative_to(plan_dir.resolve())
    except ValueError as exc:
        raise ValueError("slice progress directory is outside the plan directory") from exc
    slice_id = str(dispatch["sliceId"])
    attempt = int(dispatch["attempt"])
    prefix = f"{slice_id}-attempt-{attempt}"
    return progress_dir / f"{prefix}.json", progress_dir / f"{prefix}-continuation.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="Persist active SliceExecution progress atomically")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", metavar="PROGRESS_JSON")
    group.add_argument("--write-continuation", metavar="CONTINUATION_JSON")
    group.add_argument("--show-current", action="store_true")
    args = parser.parse_args()

    root = Path.cwd().resolve()
    try:
        state = read_state(root)
        progress_path, continuation_path = progress_paths(root, state)
        if args.show_current:
            result = {
                "ok": True,
                "progressFile": progress_path.relative_to(root).as_posix(),
                "continuationFile": continuation_path.relative_to(root).as_posix(),
                "progressExists": progress_path.is_file(),
                "continuationExists": continuation_path.is_file(),
            }
            print(json.dumps(result, ensure_ascii=False))
            return 0

        input_path = resolve_project_path(root, args.write or args.write_continuation, must_exist=True)
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        if args.write:
            validate_progress(payload, state)
            target = progress_path
        else:
            validate_continuation(payload, state)
            target = continuation_path
        atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({"ok": True, "path": target.relative_to(root).as_posix(), "updatedAt": now_iso()}))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
