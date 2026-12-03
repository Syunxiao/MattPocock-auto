"""Shared read-only inspection helpers for auto-development interruption recovery.

Nothing in this module mutates workflow state, a lease or a process. It separates
two questions that must never be conflated:

* is the handoff complete and valid, so it can be committed?
* is the recorded execution actually still running?

A lease status, a heartbeat or a missing result file answers neither on its own.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from workflow_runtime import (
    REQUIREMENT_CLARIFY_STAGE,
    dispatch_identity,
    read_lease_at,
)


def has_handoff(root: Path, state: dict[str, Any]) -> bool:
    """Lifecycle observation only; commit is the authority for full validation."""
    dispatch = dispatch_identity(state) or {}
    try:
        result = json.loads((root / dispatch["resultFile"]).read_text(encoding="utf-8"))
    except (KeyError, TypeError, ValueError, OSError):
        return False
    if not isinstance(result, dict):
        return False
    if dispatch.get("stage") == REQUIREMENT_CLARIFY_STAGE:
        # A clarify round proves itself with the round it answers and a real status;
        # it is an interaction handoff and never carries a development stage key.
        return (
            result.get("round") == dispatch.get("attempt")
            and result.get("status") in {"needs_clarification", "ready"}
        )
    return all(result.get(key) == dispatch.get(key) for key in ("workflowId", "attempt", "agent")) and (
        result.get("sliceId") == dispatch.get("sliceId") if dispatch.get("sliceId")
        else result.get("stage") == dispatch.get("stage"))


def inspect_recovery(coordinator: Any, hooks_dir: Path) -> dict[str, Any]:
    """Read-only scene report: what is known, what is unknown, what comes next.

    Execution state is reported as ``alive``/``exited``/``unknown`` from the
    recorded host facts only. A lease that still looks running never proves the
    expert is alive, and a missing lease never proves it exited.
    """

    state = coordinator.load_state()
    if state is None:
        return {"action": "completed", "message": "No active workflow state exists."}
    report: dict[str, Any] = {
        "workflowId": state.get("workflowId"),
        "status": state.get("status"),
        "currentStage": state.get("currentStage"),
    }
    if state.get("status") in {"completed", "cancelled"}:
        return {**report, "action": state["status"]}
    dispatch = state.get("activeDispatch")
    if not isinstance(dispatch, dict):
        return {
            **report,
            "action": "no_active_dispatch",
            "nextCommand": (
                "python workflow/core/workflow-coordinator.py --next --json"
            ),
        }

    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    identity = dispatch_identity(state) or {}
    lease = read_lease_at(coordinator.project_root, identity) if identity else None
    inspection = coordinator.execution_inspection(state, dispatch)
    valid, errors = coordinator.handoff_validity(state, dispatch)
    receipt = coordinator.find_commit_receipt(state, dispatch)
    result_file = dispatch.get("resultFile")
    result_exists = bool(result_file) and (coordinator.project_root / str(result_file)).is_file()

    diagnostics = list(inspection["diagnostics"])
    lease_status = (lease or {}).get("status", "missing")
    if lease is None:
        diagnostics.append(
            "There is no launch lease for this dispatch. A missing lease is neither proof "
            "that the execution ran nor proof that it exited."
        )
    elif lease_status in {"launching", "resuming", "running"}:
        diagnostics.append(
            "The lease still looks active, but it is an execution observation record: it does "
            "not prove the expert process is alive."
        )
    if receipt is not None:
        diagnostics.append(
            "State already holds a commit receipt for this result; only the lease may need reconciling."
        )
    elif lease_status == "consumed":
        diagnostics.append(
            "The lease is consumed without a commit receipt. Consumed does not mean committed: "
            "re-validate the result and the execution scene before resubmitting."
        )

    generation = int(dispatch.get("executionGeneration", 1))
    bound_agent_id = (lease or {}).get("agentId")
    lease_generation = int((lease or {}).get("generation", generation))
    # Launch eligibility comes from the coordinator's single dispatch-qualification
    # rule, never from lease fields restated here: a hand-rolled blocked_by once
    # reported "no launch lease" where --next said first_dispatch, contradicting
    # the one rule every other router follows.
    eligibility = coordinator.dispatch_launch_eligibility(state, dispatch, lease)
    launch_blocked_by = None if eligibility["allowed"] else eligibility["reason"]
    if launch_blocked_by:
        diagnostics.append(
            f"A new expert cannot be launched for this attempt because {eligibility['detail']}"
        )
    boundable = (
        lease is not None
        and lease_generation == generation
        and not bound_agent_id
        and lease_status in {"launching", "resuming"}
    )
    if inspection["expert"] == "alive":
        if dispatch.get("executionState") == "alive":
            diagnostics.append(
                "The host reports this execution as still running, and that report is recorded in "
                "state: a takeover is refused outright. Stop the execution that owns it and confirm "
                "the exit before taking the attempt over."
            )
        else:
            diagnostics.append(
                "This generation's launch record is still open, so the host has never recorded this "
                "execution stopping: a takeover is refused without --force. Confirm the execution "
                "that owns it stopped, then take the attempt over with --force and that exit evidence."
            )
    elif inspection["expert"] == "unknown":
        diagnostics.append(
            "No host execution state is recorded for this dispatch. Confirm the old execution stopped "
            "yourself and record that evidence with --force and --execution-note; --force is not an exit proof."
        )
    report.update(
        {
            "stage": dispatch.get("stage"),
            "sliceId": dispatch.get("sliceId"),
            "attempt": dispatch.get("attempt"),
            "agent": dispatch.get("agent"),
            "generation": generation,
            "leaseStatus": lease_status,
            "leaseGeneration": lease_generation,
            "boundAgentId": bound_agent_id,
            "leaseAgentId": bound_agent_id,
            # Reported separately, never merged: a workflow can be running while
            # this stage is still open, this execution was recorded as exited
            # while its lease still names a holder, and a lease can be gone while
            # nothing proves the executor stopped. Reading any single one of these
            # as "the answer" is exactly the conflation this report exists to stop.
            "workflowStatus": state.get("status"),
            "stageStatus": ((state.get("stages") or {}).get(dispatch.get("stage")) or {}).get("status"),
            "dispatchExecutionState": dispatch.get("executionState"),
            "launchBlockedBy": launch_blocked_by,
            "dispatchEligibility": eligibility,
            "execution": {
                "expert": inspection["expert"],
                "runner": inspection["runner"],
                "checkProcess": inspection["checkProcess"],
                "startRecords": inspection.get("startRecords", []),
            },
            "handoff": {"exists": result_exists, "valid": valid, "errors": errors},
            "diagnostics": diagnostics,
        }
    )
    if coordinator.is_clarify_dispatch(dispatch):
        # Clarification is not a development stage, so it must never be reported as
        # a committable stage result: the one clarify router decides whether the
        # round is answered, closed, redispatched or needs a takeover.
        routed = coordinator.clarify_dispatch_action(
            state,
            dispatch,
            lease,
            coordinator.dispatch_summary(state=state, dispatch=dispatch, lease=lease),
        )
        merged = {**report, **routed}
        merged["diagnostics"] = list(
            dict.fromkeys([*diagnostics, *(routed.get("diagnostics") or [])])
        )
        return merged
    # ``--inspect`` must use the same read-only action decision as ``--next``.
    # Keeping a second action tree here made a missing lease look like recovery
    # while --next simultaneously offered a first dispatch.  The report remains
    # richer than the action response, but the executable recommendation has one
    # source of truth and is revalidated by the eventual command.
    decision = coordinator.active_dispatch_action(state)
    routed = {**report, **decision, "action": decision.get("action")}
    routed["diagnostics"] = list(
        dict.fromkeys([*diagnostics, *(decision.get("diagnostics") or [])])
    )
    routed.setdefault("handoffErrors", errors)
    routed.setdefault("nextStep", "Follow the coordinator action above; it is read-only until its command runs.")
    routed.setdefault("takeoverCommand", None)
    routed.setdefault(
        "takeoverPrecondition",
        (
            "A takeover is refused outright while the host records this execution as still running: "
            "stop the execution that owns it and confirm the exit first."
            if inspection["expert"] == "alive" and dispatch.get("executionState") == "alive"
            else "Confirm the host execution state before taking this attempt over."
        ),
    )
    routed.setdefault("bindCommand", (
        "python workflow/core/workflow-recovery.py --bind-agent "
        f"<agent id from the host> --expect-generation {generation} --session-id <session> --json"
    ) if boundable else None)
    routed.setdefault("bindAllowed", boundable)
    return routed
