#!/usr/bin/env python3
"""Explicit auto-development lifecycle observation and interruption recovery.

Nothing here runs automatically. A missing Start/Stop/Return callback can never be
the only reason a workflow stalls, so every mutating operation is available from
this command line alone:

    workflow-recovery.py --record-launch --expect-generation N --json
    workflow-recovery.py --bind-agent AGENT_ID --expect-generation N --json
    workflow-recovery.py --record-return AGENT_ID --expect-generation N \
        --execution-state exited --execution-note "host completion/stop result" --json
    workflow-recovery.py --inspect --json
    workflow-recovery.py --takeover --expect-generation N --session-id ID \
        --execution-state exited --execution-note "..." [--executor main-agent] [--force] --json

`--executor` switches the executor of a SliceExecution dispatch only; clarification
rounds always belong to the requirement expert and reject it with
TAKEOVER_EXECUTOR_INVALID.
    workflow-recovery.py --bind-agent AGENT_ID --expect-generation N --session-id ID --json

`--execution-state` records what the main agent established about the old execution,
and a takeover only accepts `exited`: an execution that is not confirmed stopped keeps
its authority. `--force` records that the main agent itself confirmed the exit; it is
required when the recorded host state cannot prove one - an unrecorded state, or a
launch record that is still open. It never replaces exit verification.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any


SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent.parent
HOOKS_DIR = REPO_ROOT / "workflow" / "core"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

from workflow_recovery import has_handoff, inspect_recovery  # noqa: E402


def load_coordinator():
    spec = importlib.util.spec_from_file_location(
        "workflow_coordinator", SCRIPTS_DIR / "workflow-coordinator.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def update_session_owner(workflow_id: str, session_id: str, root: Path) -> None:
    """Record which session owns this workflow; a diagnostic, never a gate."""

    if not workflow_id or not session_id:
        return
    digest = hashlib.sha256(workflow_id.encode("utf-8")).hexdigest()
    target = root / ".auto-development" / "workflow-sessions" / f"{digest}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".tmp-", suffix=".json", dir=str(target.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(
                {"workflowId": workflow_id, "sessionId": session_id, "boundAt": now_iso()},
                handle,
                ensure_ascii=False,
                indent=2,
            )
            handle.write("\n")
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="auto-development explicit interruption recovery")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--inspect", action="store_true", help="Read-only scene report.")
    mode.add_argument("--takeover", action="store_true", help="Transfer execution authority explicitly.")
    mode.add_argument("--bind-agent", metavar="AGENT_ID", help="Record the host-returned execution identity.")
    mode.add_argument("--record-launch", action="store_true", help="Before launching on a host without callbacks, record the launch attempt.")
    mode.add_argument("--record-return", metavar="AGENT_ID", help="Record a bound expert's confirmed host exit without taking over.")
    parser.add_argument("--expect-generation", type=int, default=None)
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--execution-state", default=None, choices=["exited"])
    parser.add_argument("--execution-note", default=None)
    parser.add_argument("--executor", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    module = load_coordinator()
    coordinator = module.Coordinator(root)
    session_id = args.session_id or os.environ.get("CLAUDE_SESSION_ID")
    if session_id:
        state = coordinator.load_state()
        update_session_owner(str((state or {}).get("workflowId") or ""), session_id, root)
    try:
        if args.inspect:
            result = inspect_recovery(coordinator, HOOKS_DIR)
        else:
            with coordinator.lock():
                if args.takeover:
                    result = coordinator.takeover_dispatch(
                        expect_generation=args.expect_generation,
                        session_id=session_id,
                        execution_state=args.execution_state,
                        execution_note=args.execution_note,
                        executor=args.executor,
                        force=args.force,
                    )
                elif args.record_launch or args.record_return:
                    state = coordinator.require_state()
                    dispatch = state.get("activeDispatch") or {}
                    generation = dispatch.get("executionGeneration", 1)
                    if not dispatch or dispatch.get("agent") == "main-agent":
                        raise module.WorkflowError("An active expert dispatch is required.", "DISPATCH_MISSING")
                    if args.expect_generation != generation:
                        raise module.WorkflowError("Provide the current --expect-generation.", "BIND_GENERATION_CONFLICT")
                    runtime = coordinator.runtime_module()
                    if args.record_launch:
                        lease = runtime.read_dispatch_lease(root, state)
                        eligibility = coordinator.dispatch_launch_eligibility(state, dispatch, lease)
                        if not eligibility["allowed"]:
                            raise module.WorkflowError(eligibility["detail"], "DISPATCH_ACTIVE")
                        marked, lease = runtime.claim_dispatch_launch(root, state, session_id, None)
                        reason = "A launch attempt is already recorded; inspect before retrying."
                    else:
                        if args.execution_state != "exited" or not (args.execution_note or "").strip():
                            raise module.WorkflowError("Record the observed host exit with --execution-state exited and --execution-note.", "EXECUTION_EXIT_REQUIRED")
                        marked, reason, lease = runtime.mark_dispatch_returned(
                            root, state, session_id, None, agent_id=args.record_return,
                            result_ready=has_handoff(root, state), outcome="main_observed_exit",
                            execution_note=args.execution_note,
                        )
                    if not marked:
                        raise module.WorkflowError(reason, "LIFECYCLE_RECORD_REJECTED")
                    result = {"ok": True, "action": "launch_recorded" if args.record_launch else "return_recorded",
                              "generation": generation, "leaseStatus": lease["status"]}
                else:
                    result = coordinator.bind_execution(
                        args.bind_agent,
                        expect_generation=args.expect_generation,
                        session_id=session_id,
                    )
    except module.WorkflowError as exc:
        error = {"ok": False, "code": exc.code, "message": str(exc), "errors": exc.details}
        print(json.dumps(error, ensure_ascii=False, indent=2))
        return 2
    except (OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "code": "IO_OR_JSON_ERROR", "message": str(exc)}, ensure_ascii=False, indent=2))
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"action={result.get('action')} stage={result.get('stage')} generation={result.get('generation')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
