#!/usr/bin/env python3
"""Run one slice test command and persist machine-readable red/green evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def semantic_sha256_file(path: Path) -> str:
    source = path.read_text(encoding="utf-8", errors="replace")
    output: list[str] = []
    index = 0
    quote: str | None = None
    escaped = False
    while index < len(source):
        char = source[index]
        if quote:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if char in {'"', "'", "`"}:
            quote = char
            output.append(char)
            index += 1
            continue
        if source.startswith("//", index):
            newline = source.find("\n", index)
            index = len(source) if newline == -1 else newline
            continue
        if source.startswith("/*", index):
            end = source.find("*/", index + 2)
            index = len(source) if end == -1 else end + 2
            continue
        if char.isspace():
            index += 1
            continue
        output.append(char)
        index += 1
    return hashlib.sha256("".join(output).encode("utf-8")).hexdigest()


def safe_filename_part(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value)


# The child's output is captured as bytes and decoded here, once, in this
# thread. Python's default text mode would decode with the machine's locale
# codec (the Windows console codepage among them), so a byte a real test legitimately
# printed could instead abort a reader thread and leave the log looking empty.
DECODE_POLICY = "utf-8 (errors=backslashreplace)"


def configure_stdio() -> None:
    """Make this process's own stdio UTF-8, so the JSON report cannot fail to print."""

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (ValueError, OSError):  # a redirected stream may not be reconfigurable
            pass


def decode_output(raw: bytes | None) -> str:
    """Decode captured bytes explicitly; an absent stream is not a failure."""

    if raw is None:
        return ""
    return raw.decode("utf-8", errors="backslashreplace")


def render_output(command: list[str], completed: subprocess.CompletedProcess) -> str:
    """Keep both streams in the one log, stating how they were read.

    A passing test with non-UTF-8 output stays a passing test: the bytes are
    kept as visible escapes instead of failing the capture.
    """

    return (
        f"$ {' '.join(command)}\n"
        f"# captured as bytes, decoded as {DECODE_POLICY}\n"
        f"===== stdout ({len(completed.stdout or b'')} bytes) =====\n"
        f"{decode_output(completed.stdout)}\n"
        f"===== stderr ({len(completed.stderr or b'')} bytes) =====\n"
        f"{decode_output(completed.stderr)}\n"
    )


def atomic_write_text(path: Path, content: str) -> None:
    """Write beside the destination and atomically replace it."""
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


def project_path(root: Path, raw: str, *, must_exist: bool = False) -> Path:
    candidate = Path(raw)
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path is outside the project: {raw}") from exc
    if must_exist and not resolved.is_file():
        raise ValueError(f"file does not exist: {raw}")
    return resolved


def verify_existing_identity(path: Path, expected: dict[str, str]) -> None:
    """Evidence files are immutable; use --run-id for a separate capture."""
    if not path.exists():
        return
    raise ValueError(
        f"evidence identity differs or is immutable; pass a unique --run-id for a new capture: {path}"
    )


def read_state(root: Path) -> dict[str, Any]:
    state_path = root / ".auto-development" / "workflow-state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read workflow state: {exc}") from exc
    if state.get("version") != "4" or state.get("workflowMode") != "vertical-slices":
        raise ValueError("capture-check requires an active auto-development v4 workflow")
    return state


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Capture one executed vertical-slice test check")
    parser.add_argument("--workflow-id", required=True)
    parser.add_argument("--slice", dest="slice_id", required=True)
    parser.add_argument("--ac", dest="ac_id", required=True)
    parser.add_argument("--seam", dest="seam_id", required=True)
    parser.add_argument(
        "--phase",
        required=True,
        choices=("red", "green", "characterization-before", "characterization-after"),
    )
    parser.add_argument("--test-name", required=True)
    parser.add_argument("--test-file", required=True)
    parser.add_argument("--expected-failure")
    parser.add_argument("--observed-behavior")
    parser.add_argument(
        "--run-id",
        help="Unique attempt identifier; creates an immutable attempt-scoped evidence filename.",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("a command is required after --")
    if args.phase == "red" and not args.expected_failure:
        parser.error("--phase red requires --expected-failure")
    if args.phase in {"green", "characterization-after"} and not args.observed_behavior:
        parser.error(f"--phase {args.phase} requires --observed-behavior")

    root = Path.cwd().resolve()
    try:
        state = read_state(root)
        dispatch = state.get("activeDispatch") or {}
        if state.get("workflowId") != args.workflow_id:
            raise ValueError("workflow-id does not match workflow state")
        if dispatch.get("sliceId") != args.slice_id or dispatch.get("stage") != "SliceExecution":
            raise ValueError("slice does not match the active dispatch")
        slice_plan_path = project_path(root, str(state.get("slicePlanFile")), must_exist=True)
        plan = json.loads(slice_plan_path.read_text(encoding="utf-8"))
        selected = next((item for item in plan.get("slices", []) if item.get("id") == args.slice_id), None)
        if selected is None or args.ac_id not in selected.get("acIds", []):
            raise ValueError("acceptance criterion is not owned by the active slice")
        seams = selected.get("testSeams")
        seam = next(
            (
                item
                for item in seams or []
                if isinstance(item, dict) and item.get("id") == args.seam_id
            ),
            None,
        )
        if not isinstance(seam, dict):
            raise ValueError("seam is not declared by the active slice")
        test_file = project_path(root, args.test_file, must_exist=True)
        declared_test_files = {
            str(project_path(root, path)).replace("\\", "/")
            for path in seam.get("testFiles", [])
            if isinstance(path, str)
        }
        if str(test_file).replace("\\", "/") not in declared_test_files:
            raise ValueError("test file is not declared by the selected seam")
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    plan_dir = project_path(root, str(state["planDir"]))
    evidence_dir = (plan_dir / "evidence" / args.slice_id).resolve()
    try:
        evidence_dir.relative_to(plan_dir.resolve())
    except ValueError as exc:
        print(json.dumps({"ok": False, "message": "evidence directory is outside the plan directory"}), file=sys.stderr)
        return 2
    evidence_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{safe_filename_part(args.ac_id)}-{safe_filename_part(args.seam_id)}-{safe_filename_part(args.phase)}"
    if args.run_id:
        safe_run_id = safe_filename_part(args.run_id)
        if not safe_run_id or safe_run_id != args.run_id.replace(".", "_"):
            print(
                json.dumps(
                    {"ok": False, "message": "--run-id may contain only letters, numbers, dot, hyphen, or underscore"},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        stem = f"{stem}-run-{safe_run_id}"
    output_path = evidence_dir / f"{stem}.log"
    evidence_path = evidence_dir / f"{stem}.json"
    identity = {
        "workflowId": state["workflowId"],
        "requirementHash": state["requirement"]["hash"],
        "sliceId": args.slice_id,
        "acceptanceCriterion": args.ac_id,
        "seamId": args.seam_id,
        "phase": args.phase,
    }
    try:
        verify_existing_identity(evidence_path, identity)
        if output_path.exists():
            raise ValueError(f"evidence log already exists; pass a unique --run-id for a new capture: {output_path}")
    except ValueError as exc:
        print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    started = now_iso()
    # Bytes, not text: the child's exit code is its own result and must never be
    # decided by whether this process could decode what the child printed.
    completed = subprocess.run(command, cwd=root, capture_output=True, check=False)
    ended = now_iso()
    if args.phase == "red" and completed.returncode == 0:
        print(
            json.dumps(
                {
                    "ok": False,
                    "message": "red evidence requires a non-zero exitCode; no invalid evidence was recorded",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    try:
        atomic_write_text(output_path, render_output(command, completed))
    except OSError as exc:
        # A capture that cannot keep its output has no evidence to hand over.
        print(
            json.dumps({"ok": False, "message": f"cannot write the check output log: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    payload = {
        **identity,
        "testName": args.test_name,
        "command": command,
        "expectedFailure": args.expected_failure,
        "observedBehavior": args.observed_behavior,
        "startedAt": started,
        "endedAt": ended,
        "exitCode": completed.returncode,
        "outputFile": output_path.relative_to(root).as_posix(),
        "testFile": test_file.relative_to(root).as_posix(),
        "testFileSha256": sha256_file(test_file),
        "testFileSemanticSha256": semantic_sha256_file(test_file),
    }
    try:
        atomic_write_text(evidence_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        print(
            json.dumps({"ok": False, "message": f"cannot persist check evidence: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    result = {
        "ok": (completed.returncode != 0 if args.phase == "red" else completed.returncode == 0),
        "evidence": evidence_path.relative_to(root).as_posix(),
        "exitCode": completed.returncode,
    }
    print(json.dumps(result, ensure_ascii=False))
    if args.phase == "red":
        return 0 if completed.returncode != 0 else 1
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
