#!/usr/bin/env python3
"""Execute one planned v1.2 core flow and persist machine-readable evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# Kept byte-for-byte equivalent to workflow_coordinator.source_snapshot: the
# coordinator recomputes the same snapshot when it replays this record, so a
# divergence here would reject honest evidence.


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# Load the same canonical inventory for CLI and importlib-based consumers.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from development_snapshot import source_snapshot


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write(path: Path, content: str) -> None:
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


def safe_filename(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value)


# The child's output is captured as bytes and decoded here, once, in this
# thread. Python's default text mode would decode with the machine's locale
# codec (the Windows console codepage among them), so a byte a real test legitimately
# printed could instead abort a reader thread and leave the log looking empty.
# The policy is recorded in the log itself, so the record says how it was read.
DECODE_POLICY = "utf-8 (errors=backslashreplace)"


def configure_stdio() -> None:
    """Make this process's own stdio UTF-8.

    The JSON handed back on stdout contains the child's output, so it must not
    be re-encoded with the console's codepage on the way out.
    """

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
    """Write both streams to the one log, with a header that states how they were read.

    The two streams are separated and their byte counts are written, so an empty
    log is a recorded fact instead of a silent None, and one stream can never
    hide the other.
    """

    return (
        f"$ {command}\n"
        f"# captured as bytes, decoded as {DECODE_POLICY}\n"
        f"===== stdout ({len(completed.stdout or b'')} bytes) =====\n"
        f"{decode_output(completed.stdout)}\n"
        f"===== stderr ({len(completed.stderr or b'')} bytes) =====\n"
        f"{decode_output(completed.stderr)}\n"
    )


def ensure_new_capture(*paths: Path) -> None:
    existing = next((path for path in paths if path.exists()), None)
    if existing is None:
        return
    # The immutability verdict comes from the evidence JSON, not from whichever
    # file happens to exist first: a phase=environment record (never a real
    # run) may be replaced, and a real run's capture never carries phase.
    evidence = next((path for path in paths if path.suffix == ".json"), None)
    if evidence is not None and evidence.exists():
        try:
            prior = json.loads(evidence.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            prior = None
        if isinstance(prior, dict) and prior.get("phase") == "environment":
            return
    raise ValueError(
        "core-flow evidence is immutable; pass a unique --run-id for a new capture: "
        f"{existing}"
    )


def replace_environment_capture(*paths: Path) -> None:
    """Remove the previous phase=environment evidence so it can be rewritten."""

    for path in paths:
        if not path.exists():
            continue
        try:
            prior = json.loads(path.read_text(encoding="utf-8")) if path.suffix == ".json" else None
        except (OSError, UnicodeDecodeError, ValueError):
            prior = None
        if prior is not None and prior.get("phase") == "environment":
            path.unlink()


PLANNED_TEST_FILE_PATTERN = re.compile(r"[\w./-]+\.(?:spec|test)\.[cm]?[jt]sx?$")


def planned_test_files(command: str) -> list[str]:
    """Repo-relative test paths the verification command names, best effort.

    Mirrors the intent of run-system-verification.mjs input-preflight, which only
    covers the declared requiredFiles: the two checks run on different bases and
    do not have to agree, they only share the failure code. Absolute paths and
    URLs legitimately escape this precheck.
    """

    tokens: list[str] = []
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return []
    files: list[str] = []
    for token in tokens:
        if token.startswith("-"):
            continue
        if PLANNED_TEST_FILE_PATTERN.fullmatch(token) and "/" in token:
            files.append(token)
    return files


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Execute one planned v1.2 core flow")
    parser.add_argument("--workflow-id", required=True)
    parser.add_argument("--slice", dest="slice_id", required=True)
    parser.add_argument("--core-flow", required=True, action="append", help="Repeat for flows sharing one batch verificationCommand.")
    parser.add_argument(
        "--run-id",
        help="Unique attempt identifier; creates an immutable evidence filename.",
    )
    args = parser.parse_args()

    root = Path.cwd().resolve()
    state_file = root / ".auto-development" / "workflow-state.json"

    def fail(code: str, message: str) -> int:
        print(json.dumps({"ok": False, "code": code, "message": message}, ensure_ascii=False), file=sys.stderr)
        return 2

    try:
        state_text = state_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return fail("STATE_MISSING", "Workflow state does not exist. Run --init first.")
    except (OSError, UnicodeDecodeError) as exc:
        return fail("STATE_UNREADABLE", f"Workflow state cannot be read; diagnose it before reinitializing: {exc}")
    try:
        state = json.loads(state_text)
    except json.JSONDecodeError as exc:
        return fail("STATE_UNREADABLE", f"Workflow state is not valid JSON; diagnose it before reinitializing: {exc}")
    if not isinstance(state, dict):
        return fail("STATE_UNREADABLE", "Workflow state must be a JSON object; diagnose it before reinitializing.")
    try:
        if state.get("version") != "4" or state.get("workflowMode") != "vertical-slices":
            raise ValueError("capture-core-flow requires an active auto-development v4 workflow")
        dispatch = state.get("activeDispatch") or {}
        if state.get("workflowId") != args.workflow_id:
            raise ValueError("workflow-id does not match workflow state")
        if dispatch.get("stage") != "SliceExecution" or dispatch.get("sliceId") != args.slice_id:
            raise ValueError("slice does not match the active dispatch")
        plan_path = project_path(root, str(state.get("slicePlanFile")), must_exist=True)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        if plan.get("version") != "1.2":
            raise ValueError("capture-core-flow requires slice-plan version 1.2")
        selected = next((item for item in plan.get("slices", []) if item.get("id") == args.slice_id), None)
        if not isinstance(selected, dict):
            raise ValueError("slice is not present in the active plan")
        requested = set(args.core_flow)
        flows = [item for item in selected.get("coreFlows", []) if item.get("id") in requested]
        if len(flows) != len(requested) or any(not isinstance(f.get('verificationCommand'), str) for f in flows):
            raise ValueError("core flow is not declared by the active slice")
        flow = flows[0]
        command = flow["verificationCommand"].strip()
        if not command:
            raise ValueError("core flow verification command is empty")
        if any(f['verificationCommand'].strip() != command for f in flows):
            raise ValueError('Batched flows must declare the same verificationCommand; do not substitute commands during capture.')
        plan_dir = project_path(root, str(state["planDir"]))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        return fail("CAPTURE_INPUT_INVALID", str(exc))

    evidence_dir = plan_dir / "evidence" / args.slice_id
    stem = f"core-{safe_filename('-'.join(args.core_flow))}"
    if args.run_id:
        safe_run_id = safe_filename(args.run_id)
        if not safe_run_id or safe_run_id != args.run_id.replace(".", "_"):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "message": "--run-id may contain only letters, numbers, dot, hyphen, or underscore",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        stem = f"{stem}-run-{safe_run_id}"
    output_path = evidence_dir / f"{stem}.log"
    evidence_path = evidence_dir / f"{stem}.json"
    try:
        ensure_new_capture(output_path, evidence_path)
    except ValueError as exc:
        print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    attempt = dispatch.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        print(json.dumps({"ok": False, "message": "the active dispatch has no valid attempt"}, ensure_ascii=False), file=sys.stderr)
        return 2
    # Pre-execution precheck: a verification command naming a test file that does
    # not exist would run, fail, and leave failed evidence that the next attempt
    # cannot overwrite. Failing here costs nothing and writes no evidence.
    missing_planned = [
        name for name in planned_test_files(command) if not (root / name).is_file()
    ]
    if missing_planned:
        print(
            json.dumps(
                {
                    "ok": False,
                    "code": "PLANNED_TEST_FILE_MISSING",
                    "message": "Planned test file(s) do not exist: " + ", ".join(missing_planned),
                    "missing": missing_planned,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    started = now_iso()
    before_snapshot = source_snapshot(root)
    try:
        command_argv = shlex.split(command, posix=True)
        completed = subprocess.run(
            command if os.name == 'nt' else command_argv,
            shell=os.name == 'nt',
            cwd=root,
            capture_output=True,
            check=False,
        )
    except (OSError, ValueError) as exc:
        # The command never ran, so this is an environment failure, not a test
        # result: record it as a phase=environment evidence so downstream sees
        # why nothing executable happened. outputSha256 stays null because there
        # is no real output to bind.
        ended = now_iso()
        log_text = f"$ {command}\n# never executed: {exc}\n"
        try:
            replace_environment_capture(output_path, evidence_path)
            atomic_write(output_path, log_text)
            payload: dict[str, Any] = {
                "workflowId": state["workflowId"],
                "requirementHash": state["requirement"]["hash"],
                "sliceId": args.slice_id,
                "attempt": attempt,
                "coreFlowId": flow['id'],
                "command": command,
                "status": "failed",
                "exitCode": None,
                "phase": "environment",
                "reason": f"cannot execute core flow: {exc}",
                "startedAt": started,
                "endedAt": ended,
                "outputFile": output_path.relative_to(root).as_posix(),
                "outputSha256": None,
            }
            atomic_write(evidence_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        except OSError as write_exc:
            print(
                json.dumps(
                    {"ok": False, "message": f"cannot persist environment failure evidence: {write_exc}"},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        print(
            json.dumps(
                {
                    "ok": False,
                    "message": f"cannot execute core flow: {exc}",
                    "evidence": evidence_path.relative_to(root).as_posix(),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    ended = now_iso()
    after_snapshot = source_snapshot(root)
    try:
        atomic_write(output_path, render_output(command, completed))
    except OSError as exc:
        # The exit code is the process's own result and the log is this
        # capture's: a capture that cannot keep its output has no evidence to
        # hand over, so it must not report that run as observed.
        print(
            json.dumps({"ok": False, "message": f"cannot write the core flow output log: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    payload: dict[str, Any] = {
        "workflowId": state["workflowId"],
        "requirementHash": state["requirement"]["hash"],
        "sliceId": args.slice_id,
        "attempt": attempt,
        "coreFlowId": flow['id'],
        "entryPoint": flow.get("entryPoint"),
        "observableAssertions": flow.get("observableAssertions"),
        "command": command,
        "status": "passed" if completed.returncode == 0 else "failed",
        "exitCode": completed.returncode,
        "startedAt": started,
        "endedAt": ended,
        "outputFile": output_path.relative_to(root).as_posix(),
        "outputSha256": sha256_file(output_path),
        # The execution must not mutate tracked source. Test output that is a
        # business-expected artifact belongs in an untracked output directory.
        "beforeSnapshot": before_snapshot,
        "afterSnapshot": after_snapshot,
    }
    if completed.returncode == 127:
        # Command not found is an environment failure even though the shell
        # could report it: classify it so downstream separates it from a real
        # failing test.
        payload["phase"] = "environment"
    drifted = sorted(
        name for name in set(before_snapshot) | set(after_snapshot)
        if before_snapshot.get(name) != after_snapshot.get(name)
    )
    if drifted:
        payload["inputDrift"] = drifted
    if len(flows) > 1:
        payload['flows'] = [{'coreFlowId': f['id'], 'entryPoint': f.get('entryPoint'),
                             'observableAssertions': f.get('observableAssertions')} for f in flows]
    try:
        atomic_write(evidence_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        print(
            json.dumps({"ok": False, "message": f"cannot persist core flow evidence: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    if drifted:
        print(
            json.dumps(
                {
                    "ok": False,
                    "message": (
                        "The core flow changed tracked source while it ran, so this record cannot "
                        "prove anything about the current input. Move the produced files into an "
                        "untracked output directory and capture again with a new --run-id."
                    ),
                    "drifted": drifted,
                    "evidence": evidence_path.relative_to(root).as_posix(),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(
            {
                "ok": completed.returncode == 0,
                "evidence": evidence_path.relative_to(root).as_posix(),
                "exitCode": completed.returncode,
                "verificationEvidence": [{"id": f['id'], "acIds": f['acIds'], "seamId": f['seamId'],
                    "command": command, "mode": "verification", "status": payload['status'],
                    "exitCode": completed.returncode, "evidence": evidence_path.relative_to(root).as_posix()} for f in flows],
            },
            ensure_ascii=False,
        )
    )
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
