#!/usr/bin/env python3
"""Run a recognized Slice-local check and persist its machine record.

Functional verification still belongs to the Slice's core flows and QualityGate
system verification.  ``regression`` and ``contract`` are small, explicitly
named impact checks; arbitrary commands are not registered as new check kinds.

Usage:
    python workflow/core/capture-slice-checks.py \
        --slice SLICE-001 --attempt 1 [--out <evidence.json>] [--json]

Exit codes:
    0  lint passed (or was not applicable)
    1  lint failed; the evidence record is still written
    2  the capture itself could not run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[2]
STATE_FILE = REPO_ROOT / ".auto-development" / "workflow-state.json"
SOURCE_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
# Kept byte-for-byte equivalent to workflow_coordinator.source_snapshot: the
# coordinator recomputes the same changed-file set when it replays this record,
# so a divergence here would reject honest evidence.
IGNORED_PARTS = {"node_modules", ".next", "__pycache__", "test-results"}
IGNORED_SUFFIXES = {".md", ".txt", ".log", ".pyc", ".tsbuildinfo"}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Load the same canonical inventory for CLI and importlib-based consumers.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from development_snapshot import source_snapshot


def load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"no workflow state at {STATE_FILE}")
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"cannot read workflow state: {exc}")


def changed_files(baseline: dict[str, str], current: dict[str, str]) -> list[str]:
    return sorted(
        name
        for name in set(baseline) | set(current)
        if baseline.get(name) != current.get(name)
    )


# The child's output is captured as bytes and decoded here, once, in this
# thread. Python's default text mode would decode with the machine's locale
# codec (the Windows console codepage among them), so a byte a real lint run
# legitimately printed could instead abort a reader thread and leave the log
# looking empty. The policy is recorded in the log itself.
DECODE_POLICY = "utf-8 (errors=backslashreplace)"


def configure_stdio() -> None:
    """Make this process's own stdio UTF-8, so its report cannot fail to print."""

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


def render_output(command: str, completed: subprocess.CompletedProcess) -> str:
    """Keep both streams in the one log, with a header stating how they were read."""

    return (
        f"$ {command}\n"
        f"# captured as bytes, decoded as {DECODE_POLICY}\n"
        f"===== stdout ({len(completed.stdout or b'')} bytes) =====\n"
        f"{decode_output(completed.stdout)}\n"
        f"===== stderr ({len(completed.stderr or b'')} bytes) =====\n"
        f"{decode_output(completed.stderr)}\n"
    )


def write_log(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Capture a recognized Slice-local check")
    parser.add_argument("--slice", required=True, help="Slice id, e.g. SLICE-001")
    parser.add_argument("--name", choices=("lint", "regression", "contract"), default="lint")
    parser.add_argument("--command", default=None, help="Exact command for regression/contract checks")
    parser.add_argument("--files", nargs="*", default=None, help="Actual files covered by a regression/contract check")
    parser.add_argument("--attempt", type=int, default=None, help="Attempt number; defaults to the dispatch")
    parser.add_argument("--out", default=None, help="Evidence path; defaults to the dispatch evidence file")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    state = load_state()
    dispatch = state.get("activeDispatch") or {}
    if dispatch.get("sliceId") != args.slice:
        raise SystemExit(f"Slice {args.slice} is not the active dispatch")
    attempt = args.attempt if args.attempt is not None else dispatch.get("attempt")
    if not isinstance(attempt, int) or attempt < 1:
        raise SystemExit("a positive attempt number is required")

    snapshot = source_snapshot(REPO_ROOT)
    baseline = dispatch.get("sourceBaseline")
    if not isinstance(baseline, dict):
        baseline = {}
    applicable = sorted(
        name
        for name in changed_files(baseline, snapshot)
        if name.endswith(SOURCE_SUFFIXES) and (REPO_ROOT / name).is_file()
    )

    lint_tool = None
    if args.name != "lint":
        if not isinstance(args.command, str) or not args.command.strip():
            raise SystemExit("--command is required for regression and contract checks")
        check_files = sorted({Path(file_name).as_posix() for file_name in (args.files or [])})
        if not check_files:
            raise SystemExit("--files is required for regression and contract checks")
        for file_name in check_files:
            path_value = Path(file_name)
            if path_value.is_absolute() or ".." in path_value.parts:
                raise SystemExit(f"check file must be project-relative: {file_name}")
            target = (REPO_ROOT / file_name).resolve()
            try:
                target.relative_to(REPO_ROOT)
            except ValueError as exc:
                raise SystemExit(f"check file is outside the project: {file_name}") from exc
            if not target.is_file():
                raise SystemExit(f"check file does not exist: {file_name}")
    else:
        profile_path = REPO_ROOT / "verification-profile.json"
        try:
            profile = json.loads(profile_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            profile = {}
        lint_tool = next(
            (check for check in profile.get("checks", [])
             if isinstance(check, dict) and check.get("id") == "lint"),
            None,
        )
        check_files = applicable if lint_tool else []

    out_path = Path(args.out) if args.out else Path(
        state["planDir"]
    ) / "slice-checks" / f"{args.slice}-attempt-{attempt}-{args.name}.json"
    if not out_path.is_absolute():
        out_path = REPO_ROOT / out_path
    log_path = out_path.with_suffix(".log")

    command: str | None
    exit_code: int | None
    status: str
    log_text: str
    if args.name == "lint" and not check_files:
        # No lint program is declared by the target profile. Syntax checks are
        # useful verification but are not lint evidence, so keep this check
        # honestly not applicable instead of substituting another kind of gate.
        command = None
        exit_code = None
        status = "not_applicable"
        log_text = "no lint check is configured by verification-profile.json\n"
    else:
        if args.name == "lint" and lint_tool:
            if (not isinstance(lint_tool.get("program"), str) or not lint_tool["program"]
                    or not isinstance(lint_tool.get("args"), list)
                    or any(not isinstance(value, str) for value in lint_tool["args"])):
                raise SystemExit("verification profile lint check requires program and string args")
            argv = [lint_tool["program"], *lint_tool["args"]]
            command = json.dumps(argv, ensure_ascii=False)
            completed = subprocess.run(argv, cwd=REPO_ROOT, capture_output=True, check=False)
            exit_code = completed.returncode
            status = "passed" if exit_code == 0 else "failed"
            log_text = render_output(command, completed)
        else:
            command = args.command.strip()
            argv = shlex.split(command)
            if not argv:
                raise SystemExit("check command is empty")
            completed = subprocess.run(argv, cwd=REPO_ROOT, capture_output=True, check=False)
            exit_code = completed.returncode
            status = "passed" if exit_code == 0 else "failed"
            log_text = render_output(command, completed)

    record = {
        "version": 1,
        "workflowId": state["workflowId"],
        "requirementHash": (state.get("requirement") or {}).get("hash"),
        "sliceId": args.slice,
        "attempt": attempt,
        "runId": f"{args.slice}-attempt-{attempt}-{now_iso()}",
        "name": args.name,
        "status": status,
        "command": command,
        "exitCode": exit_code,
        "files": check_files,
        "fileHashes": {name: sha256_file(REPO_ROOT / name) for name in check_files},
        "logFile": log_path.relative_to(REPO_ROOT).as_posix(),
        "capturedAt": now_iso(),
    }
    try:
        write_log(log_path, log_text)
        out_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        # A record that cannot keep its log is not evidence: report the capture
        # failure instead of handing over a success with a missing log.
        print(f"cannot persist slice lint evidence: {exc}", file=sys.stderr)
        return 2

    result = {
        "ok": status != "failed",
        "sliceId": args.slice,
        "attempt": attempt,
        "status": status,
        "evidence": out_path.relative_to(REPO_ROOT).as_posix(),
        "files": check_files,
        "exitCode": exit_code,
        "logFile": record["logFile"],
        "localChecks": [{
            "name": record["name"], "status": record["status"],
            "command": record["command"], "exitCode": record["exitCode"],
            "files": record["files"], "evidence": out_path.relative_to(REPO_ROOT).as_posix(),
        }],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{args.name} {status}: {len(check_files)} file(s) -> {result['evidence']}")
    return 1 if status == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
