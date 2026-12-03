#!/usr/bin/env python3
"""Runtime leases for auto-development expert dispatches; never writes workflow-state.json."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any


DISPATCH_DIR = ".auto-development/workflow-dispatches"
REQUIREMENT_AGENT = "requirements-analyst"
REQUIREMENT_CLARIFY_STAGE = "RequirementClarify"


@contextmanager
def dispatch_operation_lock(path: Path):
    """Short advisory lock; a leftover lock file never represents ownership."""
    lock_path = path.with_suffix(path.suffix + ".runtime.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            if handle.read(1) == b"":
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def identity_of(state: dict[str, Any], dispatch: Any) -> dict[str, Any] | None:
    """Build the dispatch identity from an explicit dispatch record.

    Callers that must reconcile a lease after the state was already committed
    pass the dispatch snapshot they captured before the save.
    """

    workflow_id = state.get("workflowId")
    if not isinstance(workflow_id, str) or not workflow_id:
        return None
    requirement = state.get("requirement") or {}
    if requirement.get("status") != "ready":
        rounds = requirement.get("clarifyRounds", 0)
        if not isinstance(rounds, int) or isinstance(rounds, bool) or rounds < 0:
            return None
        plan_dir = str(state.get("planDir") or ".auto-development")
        attempt = rounds + 1
        if isinstance(dispatch, dict) and dispatch.get("stage") == REQUIREMENT_CLARIFY_STAGE:
            attempt = dispatch.get("attempt", attempt)
        return {
            "workflowId": workflow_id,
            "stage": REQUIREMENT_CLARIFY_STAGE,
            "agent": REQUIREMENT_AGENT,
            "attempt": attempt,
            "resultFile": (Path(plan_dir) / "clarify-request.json").as_posix(),
            "dispatchToken": f"clarify-round-{attempt}",
        }
    if not isinstance(dispatch, dict):
        return None
    stage = dispatch.get("stage")
    agent = dispatch.get("agent")
    attempt = dispatch.get("attempt")
    if not isinstance(stage, str) or not isinstance(agent, str):
        return None
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        return None
    return {
        "workflowId": workflow_id,
        "stage": stage,
        "agent": agent,
        "attempt": attempt,
        "resultFile": dispatch.get("resultFile"),
        "sliceId": dispatch.get("sliceId"),
        "dispatchToken": (
            f"{stage}-{dispatch.get('sliceId')}-attempt-{attempt}"
            if dispatch.get("sliceId")
            else f"{stage}-attempt-{attempt}"
        ),
    }


def dispatch_identity(state: dict[str, Any]) -> dict[str, Any] | None:
    return identity_of(state, state.get("activeDispatch"))


def dispatch_lease_path(root: Path, identity: dict[str, Any]) -> Path:
    raw = f"{identity['workflowId']}\0{identity['dispatchToken']}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return root / DISPATCH_DIR / f"{digest}.json"


def read_dispatch_lease(root: Path, state: dict[str, Any]) -> dict[str, Any] | None:
    status, lease = read_dispatch_lease_diagnostic(root, state)
    return lease if status == "ok" else None


def read_dispatch_lease_diagnostic(
    root: Path, state: dict[str, Any]
) -> tuple[str, dict[str, Any] | None]:
    """Read a lease while preserving the difference between missing and broken."""

    identity = dispatch_identity(state)
    if identity is None:
        return "unreadable", None
    path = dispatch_lease_path(root, identity)
    try:
        lease = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing", None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return "unreadable", None
    if not isinstance(lease, dict):
        return "unreadable", None
    if any(
        lease.get(key) != identity[key]
        for key in ("workflowId", "stage", "agent", "attempt", "dispatchToken")
    ):
        return "unreadable", None
    return "ok", lease


def workflow_agent_ids(root: Path, workflow_id: str) -> set[str]:
    """Return every expert identity ever leased by this workflow."""

    result: set[str] = set()
    directory = root / DISPATCH_DIR
    for path in directory.glob("*.json") if directory.is_dir() else ():
        try:
            lease = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(lease, dict) or lease.get("workflowId") != workflow_id:
            continue
        agent_id = lease.get("agentId")
        if isinstance(agent_id, str) and agent_id:
            result.add(agent_id)
        result.update(
            item
            for item in lease.get("previousAgentIds") or []
            if isinstance(item, str) and item
        )
    return result


def write_dispatch_lease(path: Path, lease: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".dispatch-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(lease, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def claim_dispatch(
    root: Path, state: dict[str, Any], session_id: str | None, tool_use_id: str | None
) -> tuple[bool, dict[str, Any]]:
    """Atomically claim one Agent launch for the current stage attempt."""
    identity = dispatch_identity(state)
    if identity is None:
        raise ValueError("activeDispatch has no valid workflow/stage/attempt identity")
    path = dispatch_lease_path(root, identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    lease = {
        **identity,
        "sessionId": session_id,
        "toolUseId": tool_use_id,
        "agentId": None,
        "status": "launching",
        "claimedAt": now_iso(),
        "lastHeartbeatAt": now_iso(),
        "generation": 1,
        "startedAt": None,
        "firstToolAt": None,
        # A normal launch owns this marker.  Explicit takeover clears it so the
        # next real launcher may adopt the prepared generation without allowing
        # a second normal caller to overwrite the first one's identity.
        "launchClaimedAt": now_iso(),
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        existing = read_dispatch_lease(root, state) or {"status": "unknown"}
        same_tool_call = bool(tool_use_id) and existing.get("toolUseId") == tool_use_id
        same_session = existing.get("sessionId") == session_id
        return same_tool_call and same_session and existing.get("status") == "launching", existing

    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(lease, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return True, lease


def claim_dispatch_launch(
    root: Path, state: dict[str, Any], session_id: str | None, tool_use_id: str | None
) -> tuple[bool, dict[str, Any] | None]:
    """Record one Agent launch for the current generation.

    A launch record prepared by an explicit takeover already exists at the same
    path, so an unstarted record for the current generation is adopted instead of
    refused. Recording a launch is an observation: it never changes generation,
    executor or workflow state.
    """

    claimed, lease = claim_dispatch(root, state, session_id, tool_use_id)
    if claimed:
        return True, lease
    identity = dispatch_identity(state)
    if identity is None:
        return False, lease
    path = dispatch_lease_path(root, identity)
    with dispatch_operation_lock(path):
        current = read_dispatch_lease(root, state)
        if current is None:
            return False, None
        generation = int((state.get("activeDispatch") or {}).get("executionGeneration", 1))
        if current.get("agentId") or int(current.get("generation", 1)) != generation:
            return False, current
        if current.get("status") not in {"launching", "resuming"}:
            return False, current
        # Only a takeover-prepared launch may be adopted here.  A regular launch
        # already won the O_EXCL race in claim_dispatch; replacing its
        # session/tool identity would grant the same generation to a competitor
        # before SubagentStart arrives.
        if not current.get("takenOverAt") or current.get("launchClaimedAt") is not None:
            return False, current
        current.update(
            {
                "sessionId": session_id,
                "toolUseId": tool_use_id,
                "status": "launching",
                "claimedAt": now_iso(),
                "launchClaimedAt": now_iso(),
                "lastHeartbeatAt": now_iso(),
            }
        )
        write_dispatch_lease(path, current)
        return True, current


def retry_fingerprint(root: Path, state: dict[str, Any]) -> str:
    """Ignore volatile execution metadata when detecting identical failed handoffs."""
    def stable(value):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items()
                    if not key.endswith("At") and key not in {"runnerPid", "pid", "evidenceSha256", "runnerIdentity", "processIdentity"}}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value
    dispatch = dispatch_identity(state) or {}
    values = []
    paths = [dispatch.get(field) or (state.get("activeDispatch") or {}).get(field)
             for field in ("resultFile", "evidenceFile")]
    if dispatch.get("stage") == "SlicePlanning":
        paths.append(str(Path(state["planDir"]) / "slice-plan.json"))
        paths.append(str(Path(state["planDir"]) / "planning" / f"attempt-{dispatch.get('attempt')}-changes.json"))
    for relative in paths:
        try:
            target = (root / relative).resolve()
            target.relative_to(root.resolve())
            raw = target.read_text(encoding="utf-8")
            try:
                values.append(stable(json.loads(raw)))
            except ValueError:
                values.append(raw)
        except (OSError, TypeError, ValueError):
            values.append("missing")
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def retry_is_exhausted(root: Path, state: dict[str, Any], lease: dict[str, Any]) -> bool:
    return (int(lease.get("executionFailureResumeCount", 0)) >= 3 or
            (lease.get("retryFingerprint") == retry_fingerprint(root, state)
            and int(lease.get("noProgressResumeCount", 0)) >= 3))


def is_unstarted_dispatch(lease: dict[str, Any] | None) -> bool:
    """An unbound launch is unstarted; a bound expert may be thinking before its first tool."""
    return bool(
        isinstance(lease, dict)
        and lease.get("status") in {"launching", "resuming"}
        and not lease.get("agentId")
        and not lease.get("firstToolAt")
    )


def mark_dispatch_returned(
    root: Path,
    state: dict[str, Any],
    session_id: str | None,
    tool_use_id: str | None,
    *,
    agent_id: str | None = None,
    result_ready: bool,
    outcome: str,
    execution_note: str | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Record foreground Agent return even when SubagentStop did not fire.

    The native host normally returns the Agent tool-use id.  Some host adapters
    return only the already-bound agent id, so that form is accepted only when
    the current lease has the same unique binding.  A missing or conflicting
    identity is still fenced; the active lease is never copied into an unknown
    callback.
    """
    identity = dispatch_identity(state)
    if identity is None:
        return False, "The workflow has no active expert dispatch.", None
    path = dispatch_lease_path(root, identity)
    with dispatch_operation_lock(path):
        lease = read_dispatch_lease(root, state)
        if lease is None:
            return False, "Current dispatch has no launch lease.", None
        if lease.get("sessionId") and session_id and lease["sessionId"] != session_id:
            return False, "Current Claude session does not own this dispatch.", lease
        bound_agent_id = lease.get("agentId")
        previous_agent_ids = {
            value for value in (lease.get("previousAgentIds") or []) if isinstance(value, str)
        }
        if agent_id and (
            (bound_agent_id and bound_agent_id != agent_id)
            or agent_id in previous_agent_ids
        ):
            lease.setdefault("staleReturnEvents", []).append({
                "toolUseId": tool_use_id, "agentId": agent_id, "at": now_iso(),
                "returnOutcome": "stale_event_fenced", "generation": lease.get("generation", 0),
            })
            write_dispatch_lease(path, lease)
            return False, "Agent return agent_id does not uniquely own the active dispatch.", lease
        if tool_use_id:
            if lease.get("toolUseId") != tool_use_id:
                lease.setdefault("staleReturnEvents", []).append({
                    "toolUseId": tool_use_id, "agentId": agent_id, "at": now_iso(),
                    "returnOutcome": "stale_event_fenced", "generation": lease.get("generation", 0),
                })
                write_dispatch_lease(path, lease)
                return False, "Agent return requires the exact active tool_use_id.", lease
            return_identity = "tool_use_id"
        elif agent_id and bound_agent_id == agent_id and agent_id not in previous_agent_ids:
            # The bound agent id is unique for this workflow generation.  This
            # is an adapter for hosts that omit tool_use_id, not a relaxation
            # for an unbound or ambiguous callback.
            return_identity = "agent_id"
        else:
            lease.setdefault("staleReturnEvents", []).append({
                "toolUseId": tool_use_id, "agentId": agent_id, "at": now_iso(),
                "returnOutcome": "stale_event_fenced", "generation": lease.get("generation", 0),
            })
            write_dispatch_lease(path, lease)
            return False, "Agent return requires the exact active tool_use_id or the bound agent_id.", lease
        if lease.get("status") in {"stopped", "result_ready", "awaiting_resume"}:
            return True, "", lease
        if lease.get("status") not in {"launching", "resuming", "running"}:
            return False, "Agent return cannot change this lease status.", lease
        lease.update(
            {
                "status": "result_ready" if result_ready else "awaiting_resume",
                "returnedAt": now_iso(),
                "returnOutcome": outcome,
                "returnIdentitySource": return_identity,
                "lastHeartbeatAt": now_iso(),
            }
        )
        if execution_note is not None:
            lease["executionNote"] = execution_note
        write_dispatch_lease(path, lease)
        return True, "", lease


def bind_refusal(
    root: Path, state: dict[str, Any], lease: dict[str, Any] | None, agent_id: str
) -> tuple[str, str] | None:
    """Return ``(code, message)`` when this identity may not own the dispatch.

    One rule is shared by the Start observer and the explicit ``--bind-agent``
    command, so neither can accept a scene the other refuses. Binding only
    records the real identity of a launch the current generation already holds:
    it never revives a closed lease, never replaces a bound executor and never
    re-admits an identity a takeover already fenced. A missing lease is not
    answered here, because the state's own records still speak when the observer
    lease is gone.
    """

    if not isinstance(lease, dict):
        return None
    dispatch = state.get("activeDispatch") or {}
    generation = int(dispatch.get("executionGeneration", 1))
    lease_generation = int(lease.get("generation", 1))
    if lease_generation != generation:
        return (
            "bind_generation_mismatch",
            f"The launch lease records generation {lease_generation} while the state records "
            f"{generation}. An interrupted takeover is finished by replaying it, never by binding "
            "across generations.",
        )
    status = lease.get("status")
    if status in {"stopped", "result_ready", "awaiting_resume", "consumed"}:
        return (
            "bind_lease_closed",
            f"Lease status {status} is a closed or pending recovery, not a launchable authorization. "
            "Binding never revives it, even for the same agent id.",
        )
    if status not in {"launching", "resuming", "running"}:
        return (
            "bind_lease_unavailable",
            f"Lease status {status or 'invalid'} cannot accept a bind.",
        )
    existing = lease.get("agentId")
    if existing and existing != agent_id:
        return (
            "bind_agent_occupied",
            f"Another execution is already bound ({existing}). Verify it and take the dispatch over "
            "instead of overwriting its identity.",
        )
    if agent_id in (lease.get("previousAgentIds") or []) or agent_id in (
        dispatch.get("previousAgentIds") or []
    ):
        return (
            "bind_agent_fenced",
            "That agent id was already fenced for this dispatch; it cannot own the current generation.",
        )
    return None


def bind_dispatch_agent(
    root: Path,
    state: dict[str, Any],
    session_id: str | None,
    agent_id: str,
    agent_type: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Attach the actual SubagentStart identity to the already claimed dispatch.

    The refusal reason is returned so the hook can tell the expert why this
    instance is not bound instead of suggesting one blind command.
    """

    identity = dispatch_identity(state)
    if identity is None or identity["agent"] != agent_type:
        return False, "dispatch_identity_mismatch", None
    path = dispatch_lease_path(root, identity)
    with dispatch_operation_lock(path):
        lease = read_dispatch_lease(root, state)
        if lease is None:
            return False, "lease_missing", None
        if lease.get("sessionId") and session_id and lease["sessionId"] != session_id:
            return False, "session_mismatch", lease
        refusal = bind_refusal(root, state, lease, agent_id)
        if refusal is not None:
            return False, refusal[0], lease
        # A takeover prepares the launch record for the new generation. Until the
        # observer records a fresh launch for that generation, an arriving Start
        # cannot be told apart from a late Start of the taken-over execution, so
        # it is only observed: the main agent binds the real identity explicitly.
        taken_over_at = lease.get("takenOverAt")
        claimed_at = lease.get("claimedAt")
        if taken_over_at and not (claimed_at and str(claimed_at) > str(taken_over_at)):
            lease.setdefault("observedStarts", []).append(
                {
                    "agentId": agent_id,
                    "agentType": agent_type,
                    "observedAt": now_iso(),
                    "note": "unrelated to the current launch; bind explicitly with --bind-agent",
                    "generation": lease.get("generation", 1),
                }
            )
            write_dispatch_lease(path, lease)
            return False, "launch_not_observed", lease
        timestamp = now_iso()
        lease.update(
            {
                "agentId": agent_id,
                "status": "running",
                "startedAt": timestamp,
                "firstToolAt": lease.get("firstToolAt"),
                "lastHeartbeatAt": timestamp,
            }
        )
        write_dispatch_lease(path, lease)
        return True, "", lease


def authorize_dispatch_agent(
    root: Path,
    state: dict[str, Any],
    session_id: str | None,
    agent_id: str,
    agent_type: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Require every expert tool call to match the one active dispatch lease."""
    identity = dispatch_identity(state)
    if identity is None:
        return False, "The workflow has no active expert dispatch.", None
    if identity["agent"] != agent_type:
        return (
            False,
            f"Current dispatch requires {identity['agent']}, not {agent_type}.",
            None,
        )
    path = dispatch_lease_path(root, identity)
    with dispatch_operation_lock(path):
        lease = read_dispatch_lease(root, state)
        if lease is None:
            return False, "Current dispatch has no launch lease; the main agent must dispatch it again.", None
        if lease.get("sessionId") and session_id and lease["sessionId"] != session_id:
            return False, "Expert session does not own the active workflow dispatch.", lease
        # State is the authority for execution ownership, so a fenced generation
        # can never keep acting even if its lease record still looks active.
        state_generation = int((state.get("activeDispatch") or {}).get("executionGeneration", 1))
        if int(lease.get("generation", 1)) != state_generation:
            return (
                False,
                f"Stale execution generation {lease.get('generation')}; the active generation is "
                f"{state_generation}. This execution was taken over; report back without writing.",
                lease,
            )
        if lease.get("status") != "running":
            return False, f"Expert dispatch is {lease.get('status', 'invalid')}, not running.", lease
        if lease.get("agentId") != agent_id:
            return (
                False,
                f"Stale or duplicate expert agent_id={agent_id}; active agent_id={lease.get('agentId') or 'none'}.",
                lease,
            )
        timestamp = now_iso()
        if not lease.get("firstToolAt"):
            lease["firstToolAt"] = timestamp
        lease["lastHeartbeatAt"] = timestamp
        write_dispatch_lease(path, lease)
        return True, "", lease


def finish_dispatch_agent(
    root: Path,
    state: dict[str, Any],
    session_id: str | None,
    agent_id: str,
    agent_type: str,
    *, repairable: bool = False,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Seal a returned execution; only coordinator commit validates its handoff."""
    identity = dispatch_identity(state)
    if identity is None:
        return False, "The workflow has no active expert dispatch.", None
    if identity["agent"] != agent_type:
        return False, f"Current dispatch requires {identity['agent']}, not {agent_type}.", None
    path = dispatch_lease_path(root, identity)
    with dispatch_operation_lock(path):
        lease = read_dispatch_lease(root, state)
        if lease is None:
            return False, "Current dispatch has no launch lease.", None
        if lease.get("sessionId") and session_id and lease["sessionId"] != session_id:
            return False, "Expert session does not own the active workflow dispatch.", lease
        if lease.get("agentId") == agent_id and lease.get("status") in {"stopped", "awaiting_resume", "result_ready", "consumed"}:
            return True, "", lease
        if lease.get("status") != "running" or lease.get("agentId") != agent_id:
            return False, "Stale expert cannot stop the active workflow dispatch.", lease
        lease.update({"status": "awaiting_resume" if repairable else "stopped", "stoppedAt": now_iso(), "lastHeartbeatAt": now_iso()})
        if repairable:
            lease["returnOutcome"] = "repairable_handoff"
        write_dispatch_lease(path, lease)
        return True, "", lease


def consume_dispatch_lease(
    root: Path, state: dict[str, Any]
) -> tuple[bool, str, dict[str, Any] | None]:
    """Mark a validated terminal lease as consumed after coordinator commit."""

    return consume_lease_of(root, state, state.get("activeDispatch"))


def consume_lease_of(
    root: Path, state: dict[str, Any], dispatch: Any, *, result_committed: bool = False
) -> tuple[bool, str, dict[str, Any] | None]:
    """Consume the lease of an explicit dispatch snapshot.

    The coordinator commits state before reconciling the lease, so it passes the
    dispatch it captured before clearing activeDispatch. ``result_committed``
    states that the result is already durable: state is the authority for
    ownership, so an observer lease that still looks active is reconciled with a
    diagnostic instead of leaving an action that can never complete.

    The caller may only set ``result_committed`` once it has itself verified both
    preconditions: the handoff it is closing is valid for this generation, and the
    execution that could have written it has a confirmed exit. A ``launching`` or
    ``resuming`` lease is therefore consumable too - that is exactly the shape a
    takeover leaves behind, and refusing it would make a completed round
    impossible to close. What is never consumed here is an unverified execution:
    nothing is killed or probed, the commit is simply recorded.
    """

    identity = identity_of(state, dispatch)
    if identity is None:
        return False, "The workflow has no active expert dispatch.", None
    path = dispatch_lease_path(root, identity)
    with dispatch_operation_lock(path):
        lease = read_lease_at(root, identity)
        if lease is None:
            # A missing observer lease must not invalidate an otherwise valid
            # coordinator commit.
            return True, "", None
        if lease.get("status") == "consumed":
            return True, "", lease
        if lease.get("status") not in {"stopped", "result_ready", "awaiting_resume"}:
            if not (result_committed and lease.get("status") in {"running", "launching", "resuming"}):
                return False, f"Dispatch is {lease.get('status', 'invalid')}, not ready to consume.", lease
            # Never kill or probe the process here: an execution that is really
            # still running is diagnosed on its own. The lease is only an
            # observation record, and the committed result is already durable.
            lease["reconciledAfterCommit"] = True
        timestamp = now_iso()
        lease.update(
            {
                "status": "consumed",
                "consumedAt": timestamp,
                "lastHeartbeatAt": timestamp,
            }
        )
        write_dispatch_lease(path, lease)
        return True, "", lease


def read_lease_at(root: Path, identity: dict[str, Any]) -> dict[str, Any] | None:
    path = dispatch_lease_path(root, identity)
    try:
        lease = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if any(
        lease.get(key) != identity[key]
        for key in ("workflowId", "stage", "agent", "attempt", "dispatchToken")
    ):
        return None
    return lease


def lease_path_for(root: Path, state: dict[str, Any], dispatch: Any) -> Path | None:
    identity = identity_of(state, dispatch)
    return dispatch_lease_path(root, identity) if identity else None
