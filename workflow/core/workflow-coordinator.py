#!/usr/bin/env python3
"""Deterministic state controller for the main-orchestrated auto-development v4 workflow.

The controller never launches Claude or performs stage work. The top-level main
agent is the only orchestrator. Expert agents write attempt-scoped stage-result
files; this controller validates and atomically commits those results.
"""

from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


VERSION = "4"
REQUIREMENT_AGENT = "requirements-analyst"
# Clarification is an interaction, not a development stage: it owns a real
# activeDispatch so it reuses the same identity, lease and takeover chain, but it
# never joins STAGES, AGENTS or the stage statistics.
CLARIFY_STAGE = "RequirementClarify"
CLARIFY_RESULT_FILE = "clarify-request.json"

STAGES = [
    "SlicePlanning",
    "SliceExecution",
    "QualityGate",
]

AGENTS = {
    "SlicePlanning": "development-planner",
    "SliceExecution": "development-implementer",
    "QualityGate": "development-reviewer",
}

# The main agent may execute slices itself; identity must stay distinguishable.
SLICE_EXECUTION_AGENTS = ("development-implementer", "main-agent")
DEFAULT_SLICE_EXECUTOR = "development-implementer"
QUALITY_GATE_AGENT = AGENTS["QualityGate"]

PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
SLICE_PLAN_OPTIONAL_FIELDS = {
    "primaryOutcome",
    "splitRationale",
    "scopeNotes",
    "deferredItems",
    "validationStrategy",
    "uncertaintyNotes",
    "contextFile",
    "coreFlows",
    "riskFlags",
    "changeIntent",
}
SLICE_PLAN_VERSIONS = {"1.2"}
FINDING_CHANGE_TYPES = {"implementation", "test", "contract", "scope", "documentation"}
FINDING_SEVERITIES = {"P0", "P1", "P2", "P3", "info"}
FINDING_DISPOSITIONS = {"actionable", "external_blocker", "informational"}
FINDING_SOURCES = {"system", "review"}
LOCAL_CHECK_NAMES = {"lint", "regression", "contract"}
SLICE_EXECUTION_STAGES = {"SliceExecution"}
QUALITY_GATE_CHECKS = {"system-verification", "standards-review"}
CORE_FLOW_STATUSES = {"passed", "failed", "blocked"}
SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"(?i)\b(?:sk|rk)-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}\b"),
    re.compile(
        r"(?i)[\"']?\b(?:api[_-]?key|app[_-]?secret|client[_-]?secret|access[_-]?token|"
        r"refresh[_-]?token|password|secret|authorization)\b[\"']?\s*[:=]\s*[\"']?"
        r"[A-Za-z0-9_./+=:-]{8,}"
    ),
)
NON_BEHAVIORAL_CORE_COMMANDS = (
    re.compile(r"^(?:(?:python|python3|py|node)\s+-[ce]\b)"),
    re.compile(r"^(?:echo|printf|true|false|exit|type|where|which|ls|dir|test)\b"),
)
WORKFLOW_LAUNCH_DIR = ".auto-development/workflow-launches"
# Refusing a repair says one thing only: no safe automatic fix is available here.
# It never says the main agent lost its own authority to inspect and repair.
NO_SAFE_REPAIR_REASON = "无可安全自动执行的修复（no safe automatic fix available）"
NO_SAFE_REPAIR_NEXT_STEP = (
    "Read the errors above, inspect the workflow state and the expert result directly, and repair "
    "them yourself; a refused automatic repair does not restrict your own tools."
)
# How many times the same external finding may come back before the routing
# treats the loop itself as the finding: at this recurrence the escalations say
# declare-and-redispatch is no longer a way out and the environment must actually
# be repaired. Advisory only — resolve-blocker stays available (refusing it would
# deadlock the gate) and completion stays guarded by EXTERNAL_CONDITION_UNRESOLVED.
EXTERNAL_CONDITION_REPAIR_BUDGET = 3
DEFAULT_VERIFICATION_CHECKS = [
    {"id": "node-tests", "name": "Node tests", "program": "node", "args": ["--test"]},
    {"id": "python-tests", "name": "Python tests", "program": "python", "args": ["-m", "unittest", "discover", "-s", "tests/core", "-p", "test_*.py"]},
]
STANDARDS_REVIEW_AREAS = {
    "requirement-coverage",
    "slice-scope",
    "contracts",
    "error-handling",
    "project-standards",
    "generated-artifacts",
    "unowned-changes",
    "security",
}

SHARED = re.compile(r'^(?:package(?:-lock)?\.json|verification-profile\.json|workflow/|adapters/|scripts/|skills/|AGENTS\.md|CLAUDE\.md|\.agents/|\.claude/|\.codex/)')
SECURITY = re.compile(r'(?:auth|permission|session|token|upload|payment|webhook|middleware|package(?:-lock)?\.json)', re.I)


# Load the same canonical inventory for CLI and importlib-based consumers.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from development_snapshot import source_snapshot


def quoted_files(files: list[str]) -> str:
    # Commands are portable across cmd.exe and POSIX shells; reject shell syntax.
    if any(re.search(r'[\r\n"`$%;&|<>]', f) for f in files):
        raise ValueError('Verification file names must not contain shell metacharacters.')
    return ' '.join('"' + f + '"' for f in files)


def scope_matches(scope_entry: str, path: str) -> bool:
    """Match a plan scope entry (file, directory, or glob) against a repo path.

    Literal matching runs first: a path that equals or falls under the entry
    always matches, even when the entry contains glob metacharacters like the
    ``[id]`` of a dynamic route directory. The glob branch is only a fallback
    for entries that are actual patterns.
    """

    entry = scope_entry.replace('\\', '/').strip().rstrip('/')
    if not entry:
        return False
    if path == entry or path.startswith(entry + '/'):
        return True
    if any(ch in entry for ch in '*?['):
        return fnmatch.fnmatch(path, entry) or fnmatch.fnmatch(path, entry + '/*')
    return False


def slice_owned_files(root: Path, state: dict, item: dict) -> set[str]:
    """Files a slice is accountable for: scope, seams, rework and artifacts."""

    files: set[str] = {
        f for seam in item.get('testSeams', []) for f in seam.get('testFiles', [])
    }
    for entries in (item.get('implementationScope') or {}).values():
        if isinstance(entries, list):
            files.update(entry for entry in entries if isinstance(entry, str))
    slice_state = (state.get('slices') or {}).get(item['id'])
    if isinstance(slice_state, dict):
        files.update(
            value.replace('\\', '/')
            for value in (slice_state.get('reworkFiles') or [])
            if isinstance(value, str)
        )
    result_file = slice_state.get('resultFile') if isinstance(slice_state, dict) else None
    if isinstance(result_file, str):
        try:
            result = json.loads((root / result_file).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            result = {}
        for artifact in result.get('artifacts') or []:
            if isinstance(artifact, dict) and isinstance(artifact.get('path'), str):
                files.add(artifact['path'].replace('\\', '/'))
        for record in result.get('localChecks') or []:
            if isinstance(record, dict):
                files.update(f for f in (record.get('files') or []) if isinstance(f, str))
    return files


def dependent_slice_ids(plan: dict, seeds: set[str]) -> list[str]:
    """Transitive downstream closure over blockedBy. Pure; never touches state."""

    graph = {
        item['id']: [b for b in (item.get('blockedBy') or []) if isinstance(b, str)]
        for item in plan.get('slices', [])
    }
    closure = {seed for seed in seeds if seed in graph}
    changed = True
    while changed:
        changed = False
        for slice_id, blockers in graph.items():
            if slice_id in closure or not any(b in closure for b in blockers):
                continue
            closure.add(slice_id)
            changed = True
    return sorted(closure)


def select_checks(root: Path, state: dict, plan: dict, profile: dict, fallback_files: list[str]) -> dict:
    """Build a project-neutral verification plan from explicit process profiles.

    The workflow template owns coordination and evidence. Each target project owns
    its exact program/argument checks; no framework-specific command is implied.
    Slice core flows are added as argv checks so their acceptance stays covered.
    """
    flows = plan.get("systemFlows") or []
    profile_checks = copy.deepcopy(profile.get("checks") or [])
    checks_by_id = {check.get("id"): check for check in profile_checks}
    flow_files: dict[str, set[str]] = {}
    for flow in flows:
        check_id = flow.get("checkId")
        if check_id not in checks_by_id:
            raise WorkflowError(f"System flow {flow.get('id')} references an unknown verification check.", "VERIFICATION_PROFILE_INVALID")
        flow_files.setdefault(check_id, set()).add(flow["testFile"].replace("\\", "/"))

    snapshot = source_snapshot(root)
    baseline: dict[str, str] = {}
    try:
        baseline_value = json.loads((root / state["planDir"] / "review-baseline.json").read_text(encoding="utf-8"))
        baseline = baseline_value.get("sourceSnapshot") or {}
    except (OSError, json.JSONDecodeError, AttributeError):
        baseline = {}
    changed = sorted(name for name in set(snapshot) | set(baseline) if snapshot.get(name) != baseline.get(name))
    if not changed:
        changed = sorted(set(fallback_files))

    checks: list[dict[str, Any]] = []
    names: set[str] = set()
    for check in profile_checks:
        name = check["name"]
        if name in names:
            raise WorkflowError(f"Duplicate verification check: {name}", "VERIFICATION_PROFILE_INVALID")
        names.add(name)
        check["command"] = json.dumps([check["program"], *check["args"]], ensure_ascii=False, separators=(",", ":"))
        if check.get("id") in flow_files:
            check["requiredFiles"] = sorted(set(check.get("requiredFiles") or []) | flow_files[check["id"]])
        checks.append(check)

    core_commands: set[tuple[str, tuple[str, ...]]] = set()
    core_ids: list[str] = []
    for item in plan.get("slices", []):
        for flow in item.get("coreFlows", []):
            command = flow.get("verificationCommand")
            if not isinstance(command, str) or not command.strip() or not is_behavioral_core_command(command):
                raise WorkflowError(f"Core flow {flow.get('id')} requires an executable verification command.", "VERIFICATION_TARGET_MISSING")
            try:
                argv = shlex.split(command, posix=True)
            except ValueError as exc:
                raise WorkflowError(f"Core flow command is malformed: {flow.get('id')}", "VERIFICATION_TARGET_MISSING") from exc
            if not argv or any(token in {"&&", "||", ";", "|", ">", "<"} for token in argv):
                raise WorkflowError(f"Core flow command must be a program and argument list: {flow.get('id')}", "VERIFICATION_TARGET_MISSING")
            identity = (argv[0], tuple(argv[1:]))
            if identity in core_commands:
                continue
            core_commands.add(identity)
            name = f"core-{item['id']}-{flow['id']}".lower()
            if name in names:
                raise WorkflowError(f"Duplicate core verification check: {name}", "VERIFICATION_PROFILE_INVALID")
            names.add(name)
            core_ids.append(flow["id"])
            checks.append({
                "id": name,
                "name": name,
                "program": argv[0],
                "args": argv[1:],
                "command": json.dumps(argv, ensure_ascii=False, separators=(",", ":")),
                "required": True,
            })

    system_flow_files = sorted({flow["testFile"].replace("\\", "/") for flow in flows})
    slice_ids = sorted(item["id"] for item in plan.get("slices", []))
    return {
        "mode": "full",
        "sourceSnapshot": snapshot,
        "checks": checks,
        "omitted": [],
        "scope": {
            "mode": "full",
            "changedFiles": changed,
            "regressionSliceIds": slice_ids,
            "lintMode": "profile",
            "lintFiles": [],
            "testFiles": [],
            "systemFlowFiles": system_flow_files,
            "coreFlowIds": core_ids,
        },
    }

def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False)


def redact_sensitive(value: Any) -> Any:
    """Remove credential-like values before persisting workflow history/events."""

    if isinstance(value, str):
        redacted = value
        for pattern in SENSITIVE_VALUE_PATTERNS:
            redacted = pattern.sub("[REDACTED]", redacted)
        return redacted
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_sensitive(item) for key, item in value.items()}
    return value


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def semantic_sha256_file(path: Path) -> str:
    """Hash source after removing comments/whitespace outside string literals.

    Evidence must still point at the exact test file.  This second hash only
    prevents a harmless formatting/comment-only change from invalidating a
    captured red/green pair; any executable token change still invalidates it.
    """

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


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_contract_value(value: Any) -> Any:
    """Canonicalize set-like plan collections for execution-contract hashing."""

    if isinstance(value, dict):
        return {key: normalize_contract_value(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        normalized = [normalize_contract_value(item) for item in value]
        return sorted(
            normalized,
            key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
    return value


def slice_definition_hash(item: dict[str, Any]) -> str:
    """Hash only fields that can change what a passed Slice executes or proves."""

    fields = (
        "id",
        "acIds",
        "blockedBy",
        "tddRequired",
        "changeIntent",
        "implementationScope",
        "testSeams",
        "coreFlows",
    )
    contract = {field: item.get(field) for field in fields}
    contract["changeIntent"] = item.get("changeIntent", "behavior_change")
    return canonical_hash(normalize_contract_value(contract))


def consume_current_dispatch_lease(
    project_root: Path, state: dict[str, Any]
) -> tuple[bool, str, dict[str, Any] | None]:
    """Load hook-owned lease support only when a result is actually committed."""

    hooks_dir = Path(__file__).resolve().parent
    runtime_path = hooks_dir / "workflow_runtime.py"
    if not runtime_path.is_file():
        # Standalone validator fixtures intentionally copy only the coordinator.
        # They never own runtime leases, so validation must remain independent.
        return True, "", None
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    from workflow_runtime import consume_dispatch_lease

    return consume_dispatch_lease(project_root, state)


def consume_lease_of_dispatch(
    project_root: Path,
    state: dict[str, Any],
    dispatch: dict[str, Any],
    *,
    result_committed: bool = False,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Reconcile the lease of a dispatch captured before the state was saved."""

    hooks_dir = Path(__file__).resolve().parent
    runtime_path = hooks_dir / "workflow_runtime.py"
    if not runtime_path.is_file():
        return True, "", None
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    from workflow_runtime import consume_lease_of

    return consume_lease_of(project_root, state, dispatch, result_committed=result_committed)


def read_current_dispatch_lease(
    project_root: Path, state: dict[str, Any]
) -> tuple[bool, dict[str, Any] | None]:
    """Read the hook-owned lease without making standalone validators depend on hooks."""

    hooks_dir = Path(__file__).resolve().parent
    runtime_path = hooks_dir / "workflow_runtime.py"
    if not runtime_path.is_file():
        return False, None
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    from workflow_runtime import read_dispatch_lease

    return True, read_dispatch_lease(project_root, state)


def read_current_dispatch_lease_diagnostic(
    project_root: Path, state: dict[str, Any]
) -> tuple[bool, str, dict[str, Any] | None]:
    """Read a lease for diagnostics without collapsing missing and corrupt."""

    hooks_dir = Path(__file__).resolve().parent
    runtime_path = hooks_dir / "workflow_runtime.py"
    if not runtime_path.is_file():
        return False, "unavailable", None
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    from workflow_runtime import read_dispatch_lease_diagnostic

    status, lease = read_dispatch_lease_diagnostic(project_root, state)
    return True, status, lease


def safe_filename_part(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value)


def normalize_command(value: str) -> str:
    """Normalize shell whitespace while preserving the command's meaning."""

    return re.sub(r"\s+", " ", value.strip())


def is_behavioral_core_command(value: str) -> bool:
    normalized = normalize_command(value).lower()
    if any(operator in normalized for operator in ("&&", "||", ";", "|", ">", "<")):
        return False
    return not any(pattern.search(normalized) for pattern in NON_BEHAVIORAL_CORE_COMMANDS)


def elapsed_minutes(started_at: Any) -> float | None:
    if not isinstance(started_at, str) or not started_at.strip():
        return None
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - started).total_seconds() / 60)


class WorkflowError(RuntimeError):
    def __init__(self, message: str, code: str = "WORKFLOW_ERROR", *, details: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.details = details or [{"code": code, "field": "", "message": message}]
        self.code = self.details[0]["code"]


@contextmanager
def platform_file_lock(path: Path) -> Iterator[None]:
    """Hold a short cross-platform exclusive lock."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class Coordinator:
    def __init__(self, project_root: Path | None = None) -> None:
        self.project_root = (project_root or Path.cwd()).resolve()
        self.runtime_dir = self.project_root / ".auto-development"
        self.state_file = self.runtime_dir / "workflow-state.json"
        self.lock_file = self.runtime_dir / ".workflow-v4.lock"

    @contextmanager
    def lock(self) -> Iterator[None]:
        with platform_file_lock(self.lock_file):
            yield

    def resolve_project_path(self, value: str, *, must_exist: bool = False) -> Path:
        candidate = Path(value)
        path = candidate.resolve() if candidate.is_absolute() else (self.project_root / candidate).resolve()
        try:
            path.relative_to(self.project_root)
        except ValueError as exc:
            raise WorkflowError(f"Path is outside the project: {value}", "PATH_OUTSIDE_PROJECT") from exc
        if must_exist and not path.exists():
            raise WorkflowError(f"File does not exist: {value}", "FILE_NOT_FOUND")
        return path

    def load_state(self, *, validate: bool = True) -> dict[str, Any] | None:
        if not self.state_file.exists():
            return None
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Workflow state is unreadable: {exc}", "STATE_UNREADABLE") from exc
        if state.get("version") != VERSION:
            raise WorkflowError(
                f"Workflow state version {state.get('version')!r} is unsupported. "
                "Delete the old .auto-development/workflow-state.json and its plan directory, then run --init again.",
                "LEGACY_STATE",
            )
        if validate:
            self.validate_state(state)
        return state

    def validate_state(self, state: dict[str, Any]) -> None:
        required = {
            "version",
            "workflowId",
            "planDir",
            "status",
            "orchestrator",
            "interactionMode",
            "currentStage",
            "activeDispatch",
            "requirement",
            "stages",
            "events",
        }
        missing = required - set(state)
        if missing:
            raise WorkflowError("Workflow state missing fields: " + ", ".join(sorted(missing)), "STATE_INVALID")
        # ``planDir`` is both a persisted workflow invariant and the target of
        # reset/cleanup.  Validate it through the same boundary helper used by
        # init and reset so a state with no active dispatch cannot hide an
        # escaped or reserved deletion target from --check-state/--status.
        self.resolve_plan_directory(state["planDir"], error_code="STATE_INVALID")
        if state["status"] not in {
            "clarifying",
            "ready",
            "running",
            "blocked",
            "completed",
            "cancelled",
        }:
            raise WorkflowError("Workflow state has an invalid status.", "STATE_INVALID")
        if state["status"] != "completed" and state.get("endTime") not in (None, ""):
            raise WorkflowError(
                "A non-completed workflow cannot retain an endTime; repair the state transition instead of clearing it automatically.",
                "STATE_INCONSISTENT",
            )
        if state["interactionMode"] not in {
            "main-mediated-clarify",
            "none",
        }:
            raise WorkflowError("Workflow state has an invalid interactionMode.", "STATE_INVALID")
        if state["orchestrator"] != "main-agent":
            raise WorkflowError("Workflow orchestrator must be main-agent.", "STATE_INVALID")
        if state["version"] != VERSION:
            raise WorkflowError("Only workflow state version 4 is supported.", "LEGACY_STATE")
        stages = STAGES
        agents = AGENTS
        if state["currentStage"] is not None and state["currentStage"] not in stages:
            raise WorkflowError("Workflow currentStage is invalid.", "STATE_INVALID")
        if set(state["stages"]) != set(stages):
            raise WorkflowError("Workflow state stage set does not match the v4 DAG.", "STATE_INVALID")
        if state.get("workflowMode") != "vertical-slices":
            raise WorkflowError("v4 workflowMode must be vertical-slices.", "STATE_INVALID")
        if state.get("slicePlanVersion") != "1.2":
            raise WorkflowError("v4 workflow state must use Slice plan version 1.2.", "STATE_INVALID")
        requirement = state.get("requirement")
        if not isinstance(requirement, dict) or not {
            "status",
            "clarifyRounds",
            "historyFile",
            "version",
            "hash",
        }.issubset(requirement):
            raise WorkflowError("v4 requirement state is invalid.", "STATE_INVALID")
        if requirement["status"] not in {"draft", "ready"}:
            raise WorkflowError("Requirement status must be draft or ready.", "STATE_INVALID")
        if not isinstance(requirement["clarifyRounds"], int) or requirement["clarifyRounds"] < 0:
            raise WorkflowError("requirement.clarifyRounds must be a non-negative integer.", "STATE_INVALID")
        if not isinstance(state.get("slices"), dict):
            raise WorkflowError("v4 slices state is invalid.", "STATE_INVALID")
        pending_regression = state.get("pendingRegressionSliceIds")
        if not isinstance(pending_regression, list) or any(
            not isinstance(item, str) for item in pending_regression
        ):
            raise WorkflowError("pendingRegressionSliceIds must be an array of Slice ids.", "STATE_INVALID")
        if len(set(pending_regression)) != len(pending_regression):
            raise WorkflowError("pendingRegressionSliceIds must not repeat Slice ids.", "STATE_INVALID")
        unknown_regression = [item for item in pending_regression if item not in state["slices"]]
        if unknown_regression:
            raise WorkflowError(
                "pendingRegressionSliceIds references unknown Slices: " + ", ".join(sorted(unknown_regression)),
                "STATE_INVALID",
            )
        active_slice = state.get("activeSliceId")
        if active_slice is not None and active_slice not in state["slices"]:
            raise WorkflowError("activeSliceId is not present in slices.", "STATE_INVALID")
        for slice_id, slice_state in state["slices"].items():
            if not isinstance(slice_state, dict):
                raise WorkflowError(f"Slice state {slice_id} is invalid.", "STATE_INVALID")
            slice_required = {
                "planVersion", "contextFile", "coreFlowIds",
                "riskFlags",
            }
            if not slice_required.issubset(slice_state):
                raise WorkflowError(
                    f"Slice state {slice_id} is missing v1.2 execution fields.", "STATE_INVALID"
                )
        dispatch = state.get("activeDispatch")
        if dispatch is not None:
            dispatch_required = {"stage", "agent", "attempt", "resultFile", "startedAt"}
            if not isinstance(dispatch, dict) or not dispatch_required.issubset(dispatch):
                raise WorkflowError("activeDispatch is invalid.", "STATE_INVALID")
            if dispatch["stage"] == "RequirementClarify":
                if (
                    requirement["status"] != "draft"
                    or state.get("currentStage") is not None
                    or dispatch["agent"] != REQUIREMENT_AGENT
                ):
                    raise WorkflowError(
                        "RequirementClarify dispatch does not match requirement state.",
                        "STATE_INVALID",
                    )
            elif dispatch["stage"] != state["currentStage"] or (
                # A Slice may be executed by the expert or by the main agent
                # itself; both are legitimate Slice executors for this stage.
                dispatch["agent"] not in SLICE_EXECUTION_AGENTS
                if dispatch["stage"] == "SliceExecution"
                else agents.get(dispatch["stage"]) != dispatch["agent"]
            ):
                raise WorkflowError("activeDispatch does not match currentStage/agent.", "STATE_INVALID")
            if dispatch["stage"] == "SliceExecution":
                if dispatch.get("sliceId") != state.get("activeSliceId"):
                    raise WorkflowError("Slice dispatch does not match activeSliceId.", "STATE_INVALID")
                if dispatch["agent"] not in SLICE_EXECUTION_AGENTS:
                    raise WorkflowError("Slice dispatch agent is not allowed.", "STATE_INVALID")
                dispatch_required = {"contextFile", "coreFlowIds"}
                if not dispatch_required.issubset(dispatch):
                    raise WorkflowError("Slice dispatch is missing v1.2 execution fields.", "STATE_INVALID")
            elif dispatch["stage"] == "QualityGate":
                required_dispatch = {"reportFile", "reviewScope", "evidenceFile", "verificationProfileFile"}
                if not required_dispatch.issubset(dispatch):
                    raise WorkflowError("QualityGate dispatch is missing verification identity.", "STATE_INVALID")
            generation = dispatch.get("executionGeneration", 1)
            if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
                raise WorkflowError("activeDispatch.executionGeneration must be a positive integer.", "STATE_INVALID")
            execution_state = dispatch.get("executionState")
            if execution_state is not None and execution_state not in {"pending", "exited", "alive"}:
                raise WorkflowError("activeDispatch.executionState is invalid.", "STATE_INVALID")
            previous_agents = dispatch.get("previousAgentIds", [])
            if not isinstance(previous_agents, list) or any(
                not isinstance(item, str) for item in previous_agents
            ):
                raise WorkflowError("activeDispatch.previousAgentIds must be an array of agent ids.", "STATE_INVALID")

    def require_state(self) -> dict[str, Any]:
        state = self.load_state()
        if state is None:
            raise WorkflowError("Workflow state does not exist. Run --init first.", "STATE_MISSING")
        return state

    def save_state(self, state: dict[str, Any]) -> None:
        self.validate_state(state)
        state["lastUpdate"] = now_iso()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".workflow-state.", suffix=".json", dir=str(self.runtime_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                tmp.write(json_dumps(state) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, self.state_file)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
        if state.get("status") == "completed":
            self.clear_finalize_pending(state.get("workflowId", ""))

    def finalize_pending_path(self, workflow_id: str) -> Path:
        """Recovery marker written before the acceptance-matrix write in finalize_workflow,
        cleared once the completed state is durably saved. Lets the coordinator heal a
        workflow that crashed between the two writes."""
        return self.runtime_dir / f"finalize-{workflow_id.replace('/', '_')}.pending"

    def clear_finalize_pending(self, workflow_id: str) -> None:
        try:
            os.unlink(self.finalize_pending_path(workflow_id))
        except FileNotFoundError:
            pass

    def finalize_marker_payload(
        self, state: dict[str, Any], commit: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Marker content: the commit identity and result that finalization came from.

        The marker exists so a crash between the derived artifacts and the state
        save can be told apart from a workflow that genuinely finished.
        """

        payload: dict[str, Any] = {
            "workflowId": state.get("workflowId"),
            "requirementHash": (state.get("requirement") or {}).get("hash"),
            "writtenAt": now_iso(),
        }
        if isinstance(commit, dict):
            for field in ("identity", "stage", "sliceId", "attempt", "resultFile", "resultSha256"):
                if commit.get(field) is not None:
                    payload[field] = commit[field]
        return payload

    def read_finalize_marker(self, marker: Path) -> dict[str, Any]:
        try:
            content = marker.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise WorkflowError(
                f"Cannot read the interrupted finalization marker: {exc}", "FINALIZE_MARKER_INVALID"
            ) from exc
        if not content:
            return {}
        try:
            payload = json.loads(content)
        except json.JSONDecodeError:
            # A legacy marker only recorded a timestamp. It carries no identity, so
            # recovery falls back to the state instead of trusting the marker.
            return {}
        return payload if isinstance(payload, dict) else {}

    def latest_commit_receipt(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """The most recent durable receipt in this workflow, if any."""

        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "result.committed":
                continue
            payload = entry.get("payload")
            if isinstance(payload, dict):
                return payload
        return None

    def finalize_marker_receipt(
        self, state: dict[str, Any], marker: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The durable receipt the marker refers to, or None when it never landed."""

        identity = marker.get("identity")
        if not isinstance(identity, str) or not identity:
            return None
        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "result.committed":
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict) or payload.get("identity") != identity:
                continue
            if all(
                not marker.get(field) or payload.get(field) == marker[field]
                for field in ("resultFile", "resultSha256")
            ):
                return payload
        return None

    def finalize_resubmit_action(self, state: dict[str, Any], marker: dict[str, Any]) -> dict[str, Any]:
        """Hand an interrupted finalization without a receipt back as a normal resubmit."""

        result_file = marker.get("resultFile")
        stage = marker.get("stage")
        slice_id = marker.get("sliceId")
        if not isinstance(result_file, str) or not result_file or not isinstance(stage, str) or not stage:
            raise WorkflowError(
                "An interrupted finalization marker without its original result cannot be healed; "
                "resubmit the stage result it came from.",
                "FINALIZE_MARKER_INVALID",
            )
        if isinstance(slice_id, str) and slice_id:
            action = "commit_slice"
            validate_command = (
                "python workflow/core/workflow-coordinator.py "
                f"--validate-slice-result {slice_id} {result_file} --json"
            )
            command = (
                "python workflow/core/workflow-coordinator.py "
                f"--commit-slice {slice_id} {result_file} --json"
            )
        else:
            action = "commit_result"
            validate_command = (
                "python workflow/core/workflow-coordinator.py "
                f"--validate-result {stage} {result_file} --json"
            )
            command = (
                "python workflow/core/workflow-coordinator.py "
                f"--commit-result {stage} {result_file} --json"
            )
        return {
            "action": action,
            "stage": stage,
            "sliceId": slice_id,
            "attempt": marker.get("attempt"),
            "resultFile": result_file,
            "validateCommand": validate_command,
            "commitCommand": command,
            "reason": (
                "The acceptance matrix was written but the commit that produced it was never saved; "
                "the original result is resubmitted instead of finalizing a state whose stage is not passed."
            ),
            "foreground": True,
        }

    def heal_interrupted_finalization(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Recover a finalization interrupted between its artifacts and its state save.

        Derived artifacts are never the commit source: with the receipt the commit
        is durable and only the artifacts are rewritten, without it the original
        result goes back to the main agent. Finalizing a state whose stage was
        never saved as passed would deadlock on the active dispatch, so it is
        never attempted here.
        """

        workflow_id = state.get("workflowId", "")
        marker_path = self.finalize_pending_path(workflow_id)
        if not marker_path.exists():
            return None
        if state.get("status") == "completed":
            self.clear_finalize_pending(workflow_id)
            return None
        marker = self.read_finalize_marker(marker_path)
        receipt = self.finalize_marker_receipt(state, marker)
        if receipt is None:
            if marker.get("identity"):
                return self.finalize_resubmit_action(state, marker)
            # No recorded identity: only a state that is already complete and
            # consistent may be finalized, and finalize_workflow re-checks it.
            report = self.verify_completed_state(state)
            if not report["consistent"]:
                raise WorkflowError(
                    "An interrupted finalization without a recorded commit identity is not healable; "
                    "resubmit the stage result it came from.",
                    "FINALIZE_MARKER_INVALID",
                )
        # finalize_workflow re-validates stages and evidence, so re-running it is
        # safe and raises with a diagnostic if the workflow genuinely cannot complete.
        self.finalize_workflow(state, commit=receipt)
        self.save_state(state)
        return None

    def event(self, state: dict[str, Any], kind: str, payload: dict[str, Any]) -> None:
        state.setdefault("events", []).append(
            {"at": now_iso(), "kind": kind, "payload": redact_sensitive(payload)}
        )

    def init(self, workflow_id: str, plan_dir: str) -> dict[str, Any]:
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            raise WorkflowError("Workflow id must be a non-empty string.", "WORKFLOW_ID_INVALID")
        workflow_id = workflow_id.strip()
        if self.state_file.exists():
            existing = json.loads(self.state_file.read_text(encoding="utf-8"))
            raise WorkflowError(
                f"Workflow state already exists (version={existing.get('version')}, "
                f"status={existing.get('status')}). Delete the existing state and plan directory first.",
                "STATE_EXISTS",
            )
        plan_path = self.resolve_plan_directory(plan_dir)
        plan_path.mkdir(parents=True, exist_ok=True)
        self.capture_review_baseline(plan_path)
        rel_plan_dir = str(plan_path.relative_to(self.project_root))
        stages = STAGES
        started_at = now_iso()
        state = {
            "version": VERSION,
            "workflowId": workflow_id,
            "planDir": rel_plan_dir,
            "status": "clarifying",
            "orchestrator": "main-agent",
            "interactionMode": "main-mediated-clarify",
            "currentStage": None,
            # Round one is dispatched from the start, so the main agent always has
            # one authority to launch, bind, inspect and take over.
            "activeDispatch": self.clarify_dispatch(rel_plan_dir, 1, started_at),
            "replanSnapshotFile": None,
            "startTime": started_at,
            "lastUpdate": started_at,
            "endTime": None,
            "requirement": {
                "status": "draft",
                "clarifyRounds": 0,
                "historyFile": str((plan_path / "clarify-history.json").relative_to(self.project_root)),
                "version": None,
                "hash": None,
            },
            "stages": {
                stage: {
                    "status": "pending",
                    "attempts": 0,
                    "cycleAttempts": 0,
                    "startedAt": None,
                    "completedAt": None,
                    "resultFile": None,
                    "expectedResultFile": None,
                    "error": None,
                }
                for stage in stages
            },
            "blockers": [],
            "reworkCycles": 0,
            "events": [],
        }
        state.update(
            {
                "workflowMode": "vertical-slices",
                "slicePlanFile": None,
                "slicePlanVersion": "1.2",
                "activeSliceId": None,
                "pendingRegressionSliceIds": [],
                "slices": {},
            }
        )
        history = {"workflowId": workflow_id, "rounds": []}
        self.write_atomic_json(plan_path / "clarify-history.json", history)
        self.event(state, "workflow.initialized", {"planDir": rel_plan_dir})
        self.save_state(state)
        return state

    def resolve_plan_directory(self, value: str, *, error_code: str = "PLAN_PATH_INVALID") -> Path:
        """Resolve the only directory that a workflow may create or remove.

        ``resolve_project_path`` is intentionally broader because it is used for
        result files and source inputs.  A plan directory has a narrower contract:
        it must be a real child of the actual ``.auto-development`` directory, and it must not
        overlap the coordinator's own state, lease, or session namespaces.
        """

        if not isinstance(value, str) or not value.strip():
            raise WorkflowError(
                "Plan directory must be a child of .auto-development, for example .auto-development/plan-ID.",
                error_code,
            )
        candidate = Path(value)
        plan_path = candidate.resolve() if candidate.is_absolute() else (self.project_root / candidate).resolve()
        runtime_path = self.runtime_dir.resolve()
        try:
            runtime_path.relative_to(self.project_root)
            plan_path.relative_to(self.project_root)
            plan_path.relative_to(runtime_path)
        except ValueError as exc:
            raise WorkflowError(
                f"Plan directory must remain inside .auto-development and be removable by the coordinator; "
                f"use a path such as .auto-development/plan-ID (received {value}).",
                error_code,
            ) from exc
        if plan_path == runtime_path:
            raise WorkflowError(
                "The .auto-development directory itself is reserved; use a child such as .auto-development/plan-ID.",
                error_code,
            )

        reserved = (
            self.state_file.resolve(),
            (self.runtime_dir / "workflow-sessions").resolve(),
            (self.runtime_dir / "workflow-dispatches").resolve(),
        )
        for path in reserved:
            if plan_path == path or path.is_relative_to(plan_path) or plan_path.is_relative_to(path):
                raise WorkflowError(
                    f"Plan directory overlaps coordinator-managed path {path.relative_to(self.project_root)}; "
                    "use a dedicated .auto-development/plan-ID directory.",
                    error_code,
                )
        if plan_path.name.startswith("finalize-") and plan_path.name.endswith(".pending"):
            raise WorkflowError(
                "Plan directory overlaps a coordinator finalization marker; use a dedicated .auto-development/plan-ID directory.",
                error_code,
            )
        for marker in self.runtime_dir.glob("finalize-*.pending") if self.runtime_dir.is_dir() else ():
            marker_path = marker.resolve()
            if marker_path == plan_path or marker_path.is_relative_to(plan_path) or plan_path.is_relative_to(marker_path):
                raise WorkflowError(
                    f"Plan directory overlaps coordinator-managed path {marker.relative_to(self.project_root)}; "
                    "use a dedicated .auto-development/plan-ID directory.",
                    error_code,
                )
        return plan_path

    def clarify_dispatch(self, plan_dir: str, round_no: int, started_at: str) -> dict[str, Any]:
        """Build the activeDispatch of one clarification round.

        ``attempt`` is this round's execution identity: a same-round takeover
        bumps the generation, never the attempt, so the round and the handoff it
        reads stay stable. The next round is only created after an answer is
        durably recorded.
        """

        return {
            "stage": CLARIFY_STAGE,
            "agent": REQUIREMENT_AGENT,
            "attempt": round_no,
            "resultFile": str(Path(plan_dir) / CLARIFY_RESULT_FILE),
            "startedAt": started_at,
            "executionGeneration": 1,
            "executionState": "pending",
            "previousAgentIds": [],
        }

    def write_atomic_json(self, path: Path, payload: Any) -> None:
        """Write one JSON document without ever truncating the previous one."""

        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json_dumps(payload) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    def reset(self) -> dict[str, Any]:
        """Delete one obsolete workflow and its exact plan directory.

        This is the explicit replacement for the removed migration/archive path.
        It accepts an unsupported state so a broken historical workflow cannot
        trap the main agent behind the version gate.
        """

        if not self.state_file.exists():
            return {"reset": False, "reason": "state_missing"}
        try:
            current = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Workflow state is unreadable: {exc}", "STATE_UNREADABLE") from exc
        workflow_id = current.get("workflowId")
        plan_dir = current.get("planDir")
        plan_path: Path | None = None
        if isinstance(plan_dir, str) and plan_dir.strip():
            plan_path = self.resolve_plan_directory(plan_dir, error_code="RESET_PATH_INVALID")

        self.state_file.unlink()
        removed = [str(self.state_file.relative_to(self.project_root))]
        if plan_path is not None and plan_path.exists():
            shutil.rmtree(plan_path)
            removed.append(str(plan_path.relative_to(self.project_root)))

        if isinstance(workflow_id, str) and workflow_id:
            owner_digest = hashlib.sha256(workflow_id.encode("utf-8")).hexdigest()
            owner_path = self.runtime_dir / "workflow-sessions" / f"{owner_digest}.json"
            if owner_path.exists():
                owner_path.unlink()
                removed.append(str(owner_path.relative_to(self.project_root)))
            for lease_path in (self.runtime_dir / "workflow-dispatches").glob("*.json"):
                try:
                    lease = json.loads(lease_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if lease.get("workflowId") == workflow_id:
                    lease_path.unlink()
                    removed.append(str(lease_path.relative_to(self.project_root)))
                    resume_lock = lease_path.with_suffix(lease_path.suffix + ".resume.lock")
                    if resume_lock.exists():
                        resume_lock.unlink()
                        removed.append(str(resume_lock.relative_to(self.project_root)))
                    runtime_lock = lease_path.with_suffix(lease_path.suffix + ".runtime.lock")
                    if runtime_lock.exists():
                        # Lock files never represent ownership, so removing the
                        # lease of a deleted workflow removes its runtime lock too.
                        runtime_lock.unlink()
                        removed.append(str(runtime_lock.relative_to(self.project_root)))
            # Orphaned runtime locks whose lease is already gone: reset deleted the
            # state first, so no live execution can exist and these are pure residue.
            for runtime_lock in (self.runtime_dir / "workflow-dispatches").glob("*.json.runtime.lock"):
                lease_name = runtime_lock.name[: -len(".runtime.lock")]
                if (self.runtime_dir / "workflow-dispatches" / lease_name).exists():
                    continue
                runtime_lock.unlink()
                removed.append(str(runtime_lock.relative_to(self.project_root)))
            pending = self.finalize_pending_path(workflow_id)
            if pending.exists():
                pending.unlink()
                removed.append(str(pending.relative_to(self.project_root)))
        return {"reset": True, "workflowId": workflow_id, "removed": removed}

    def record_clarify(self, question_file: str, answer_file: str) -> dict[str, Any]:
        """Record one clarification round that was actually asked and answered.

        History and state are two separate writes, so a retry has to recognise
        both boundaries: a round whose history landed but whose state did not is
        completed, and a round whose state already landed is an idempotent
        success that never advances another round.
        """

        state = self.require_state()
        if state["requirement"]["status"] != "draft":
            raise WorkflowError(
                "Requirements are already ready; clarification is closed.",
                "CLARIFY_CLOSED",
            )
        completed_rounds = int(state["requirement"].get("clarifyRounds", 0))
        clarify = self.read_clarify_request(state)
        recorded_round = clarify.get("round")
        if not isinstance(recorded_round, int) or isinstance(recorded_round, bool) or recorded_round < 1:
            raise WorkflowError(
                "The clarify handoff must carry the round it answers.", "CLARIFY_HANDOFF_INVALID"
            )

        question_path = self.resolve_project_path(question_file, must_exist=True)
        answer_path = self.resolve_project_path(answer_file, must_exist=True)
        question = redact_sensitive(self.read_json_or_text(question_path))
        answer = redact_sensitive(self.read_json_or_text(answer_path))
        entry = {
            "round": recorded_round,
            "recordedAt": now_iso(),
            "question": question,
            "answer": answer,
        }

        history = self.read_clarify_history(state)
        existing = next(
            (
                item
                for item in history["rounds"]
                if isinstance(item, dict) and item.get("round") == recorded_round
            ),
            None,
        )
        if existing is not None:
            if existing.get("question") != question or existing.get("answer") != answer:
                raise WorkflowError(
                    f"Round {recorded_round} is already recorded with different questions or answers; "
                    "the original answer is preserved and nothing was overwritten.",
                    "CLARIFY_HISTORY_CONFLICT",
                )
            if completed_rounds >= recorded_round:
                # Both writes landed; a repeated submission is the same answer,
                # so it never advances the round or touches the next dispatch.
                return state
        else:
            expected_round = completed_rounds + 1
            status = clarify.get("status")
            questions = clarify.get("questions")
            if (
                recorded_round != expected_round
                or status != "needs_clarification"
                or not isinstance(questions, list)
                or not questions
                or any(not isinstance(item, str) or not item.strip() for item in questions)
            ):
                raise WorkflowError(
                    "The latest clarify handoff must be a non-empty needs_clarification request "
                    "for the next round.",
                    "CLARIFY_HANDOFF_INVALID",
                )
            self.append_clarify_history(state, entry)

        # The state write is a separate commit; it happens whether the history was
        # appended now or by the interrupted attempt before this one.
        state["requirement"]["clarifyRounds"] = recorded_round
        next_round = recorded_round + 1
        state["activeDispatch"] = self.clarify_dispatch(state["planDir"], next_round, now_iso())
        self.event(state, "clarify.recorded", {"round": recorded_round, "nextRound": next_round})
        self.save_state(state)
        return state

    @staticmethod
    def read_json_or_text(path: Path) -> Any:
        content = path.read_text(encoding="utf-8")
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            return content.strip()

    def read_clarify_history(self, state: dict[str, Any]) -> dict[str, Any]:
        """Read the durable answer history, never rebuilding a damaged one.

        A missing file is a first round. A file that cannot be read, belongs to
        another workflow, or repeats a round is reported instead of being treated
        as empty: the preserved answers are the only copy of what the user said.
        """

        history_path = self.resolve_project_path(state["requirement"]["historyFile"])
        if not history_path.is_file():
            return {"workflowId": state["workflowId"], "rounds": []}
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(
                f"clarify history is unreadable: {exc}", "CLARIFY_HISTORY_UNREADABLE"
            ) from exc
        if not isinstance(history, dict) or not isinstance(history.get("rounds"), list):
            raise WorkflowError(
                "clarify history must be an object with a rounds array.", "CLARIFY_HISTORY_INVALID"
            )
        if history.get("workflowId") != state["workflowId"]:
            raise WorkflowError(
                "clarify history belongs to another workflow; it is preserved, not rebuilt.",
                "CLARIFY_HISTORY_INVALID",
            )
        rounds = [item.get("round") if isinstance(item, dict) else None for item in history["rounds"]]
        if len(set(rounds)) != len(rounds) or any(
            not isinstance(item, int) or isinstance(item, bool) or item < 1 for item in rounds
        ):
            raise WorkflowError(
                "clarify history has unreadable or duplicated rounds.", "CLARIFY_HISTORY_INVALID"
            )
        return history

    def append_clarify_history(self, state: dict[str, Any], entry: dict[str, Any]) -> bool:
        """Append one recorded round exactly once; a replayed handoff never duplicates it.

        The same round with the same persisted question and answer is the same
        submission and keeps its original ``recordedAt``. The same round with
        different content is a conflict: the original answer is never overwritten
        and the caller decides nothing on its own.
        """

        history_path = self.resolve_project_path(state["requirement"]["historyFile"])
        history = self.read_clarify_history(state)
        existing = next(
            (
                item
                for item in history["rounds"]
                if isinstance(item, dict) and item.get("round") == entry.get("round")
            ),
            None,
        )
        if existing is not None:
            if existing.get("question") != entry.get("question") or existing.get("answer") != entry.get("answer"):
                raise WorkflowError(
                    f"Round {entry.get('round')} is already recorded with different questions or answers.",
                    "CLARIFY_HISTORY_CONFLICT",
                )
            return False
        history["rounds"].append(entry)
        self.write_atomic_json(history_path, history)
        return True

    def record_decision(self, state: dict[str, Any], title: str, detail: dict[str, Any]) -> str:
        """Record one autonomous main-agent decision in the human-readable log."""

        target = self.resolve_project_path(str(Path(state["planDir"]) / "decisions.md"))
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"## {now_iso()} — {title}", ""]
        for key, value in detail.items():
            rendered = value if isinstance(value, str) else json_dumps(value)
            lines.append(f"- {key}: {rendered}")
        lines.append("")
        if target.is_file():
            previous = target.read_text(encoding="utf-8")
        else:
            previous = "# 自主决策记录\n\n本文件记录主 Agent 在澄清结束后的自主决定及其依据，不表示用户批准。\n\n"
        target.write_text(previous + "\n".join(lines) + "\n", encoding="utf-8")
        return str(target.relative_to(self.project_root))

    def record_decision_file(self, decision_file: str) -> dict[str, Any]:
        """Append one autonomous decision from a small JSON file to decisions.md."""

        state = self.require_state()
        path = self.resolve_project_path(decision_file, must_exist=True)
        try:
            decision = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Decision file is not readable JSON: {exc}", "DECISION_FILE_INVALID") from exc
        title = decision.get("title") if isinstance(decision, dict) else None
        detail = decision.get("detail") if isinstance(decision, dict) else None
        if not isinstance(title, str) or not title.strip():
            raise WorkflowError("Decision file requires a non-empty title.", "DECISION_FILE_INVALID")
        if not isinstance(detail, dict):
            raise WorkflowError("Decision file requires an object detail.", "DECISION_FILE_INVALID")
        target = self.record_decision(state, title, detail)
        self.event(state, "decision.recorded", {"title": title, "decisionFile": target})
        self.save_state(state)
        return {"workflowId": state["workflowId"], "decisionFile": target}

    def block_requirements(self, reason: str) -> dict[str, Any]:
        state = self.require_state()
        if state["requirement"].get("status") == "ready":
            raise WorkflowError("Requirements are ready; block_requirements is not allowed.", "REQUIREMENT_READY")
        if any(item.get("code") == "REQUIREMENT_BLOCKED" for item in state.get("blockers", [])):
            raise WorkflowError("Requirements are already blocked.", "REQUIREMENT_ALREADY_BLOCKED")
        dispatch = state.get("activeDispatch")
        # A recorded dispatch is not proof of a running execution: blocking is only
        # unsafe while some fact still permits this generation to be alive.
        if isinstance(dispatch, dict) and self.execution_may_be_alive(state, dispatch):
            raise WorkflowError(
                "An expert dispatch may still be running; confirm its exit before blocking requirements.",
                "DISPATCH_ACTIVE",
            )
        # requirement.status only ever records draft/ready; being blocked is a
        # workflow condition carried by state.status and the blocker entry.
        state["status"] = "blocked"
        blocker = {"code": "REQUIREMENT_BLOCKED", "message": reason, "at": now_iso()}
        state["blockers"].append(blocker)
        self.event(state, "requirement.blocked", blocker)
        self.save_state(state)
        return state

    def read_clarify_request(self, state: dict[str, Any]) -> dict[str, Any]:
        clarify_path = self.resolve_project_path(
            str(Path(state["planDir"]) / "clarify-request.json"), must_exist=True
        )
        try:
            clarify = json.loads(clarify_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Cannot read clarify-request.json: {exc}", "CLARIFY_NOT_READABLE") from exc
        if not isinstance(clarify, dict):
            raise WorkflowError("clarify-request.json must be an object.", "CLARIFY_INVALID")
        return clarify

    def validate_requirement_package(
        self, state: dict[str, Any], dispatch: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run the shared requirement validator; it never blocks the main agent from editing."""

        result = subprocess.run(
            [
                sys.executable,
                "workflow/core/validate_requirements.py",
                "--plan-dir",
                state["planDir"],
                "--json",
            ],
            cwd=self.project_root,
            text=True,
            capture_output=True,
            check=False,
        )
        try:
            validation = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise WorkflowError(f"Requirement validator returned invalid JSON: {exc}", "VALIDATOR_ERROR") from exc
        errors = [str(item) for item in (validation.get("errors") or [])]
        if result.returncode != 0 or not validation.get("valid") or errors:
            if not errors:
                errors = [result.stderr.strip() or "unknown error"]
            details = [
                {"code": "REQUIREMENT_INVALID", "field": "requirement-package", "message": error}
                for error in errors
            ]
            raise WorkflowError(
                "Requirement package content is invalid: " + "; ".join(errors),
                "REQUIREMENT_INVALID",
                details=details,
            )

        expected_rounds = int(state["requirement"].get("clarifyRounds", 0))
        actual_rounds = validation.get("clarifyRounds")
        if actual_rounds != expected_rounds:
            dispatch_round = dispatch.get("attempt") if isinstance(dispatch, dict) else None
            detail = {
                "code": "REQUIREMENT_CLARIFY_ROUNDS_MISMATCH",
                "field": "requirement-spec.json.clarifyRounds",
                "expected": expected_rounds,
                "actual": actual_rounds,
                "dispatchRound": dispatch_round,
                "message": (
                    "requirement-spec.json.clarifyRounds must equal the number of clarification "
                    f"rounds recorded in workflow state ({expected_rounds}); got {actual_rounds}."
                ),
            }
            raise WorkflowError(
                detail["message"],
                detail["code"],
                details=[detail],
            )
        return validation

    def validate_clarify_state_consistency(
        self, state: dict[str, Any], dispatch: dict[str, Any]
    ) -> None:
        """Validate the durable clarification facts before a ready handoff can close."""

        history = self.read_clarify_history(state)
        recorded_rounds = int(state["requirement"].get("clarifyRounds", 0))
        history_rounds = [item.get("round") for item in history.get("rounds", [])]
        expected_history = list(range(1, recorded_rounds + 1))
        details: list[dict[str, Any]] = []

        if sorted(history_rounds) != expected_history:
            details.append(
                {
                    "code": "CLARIFY_STATE_INCONSISTENT",
                    "field": "clarify-history.json.rounds",
                    "expected": expected_history,
                    "actual": history_rounds,
                    "message": (
                        "clarify-history.json rounds must contain exactly the answered rounds "
                        f"1..{recorded_rounds}; got {history_rounds}."
                    ),
                }
            )

        expected_dispatch_round = recorded_rounds + 1
        dispatch_round = dispatch.get("attempt")
        if dispatch_round != expected_dispatch_round:
            details.append(
                {
                    "code": "CLARIFY_STATE_INCONSISTENT",
                    "field": "activeDispatch.attempt",
                    "expected": expected_dispatch_round,
                    "actual": dispatch_round,
                    "message": self.clarify_round_drift(state, dispatch),
                }
            )

        if details:
            raise WorkflowError(
                "Clarification dispatch, history, and workflow state are inconsistent.",
                "CLARIFY_STATE_INCONSISTENT",
                details=details,
            )

    def clarify_completion_preflight(
        self, state: dict[str, Any], dispatch: dict[str, Any], *, require_exit: bool = True
    ) -> dict[str, Any]:
        """Run the read-only checks shared by --next and --complete-clarify."""

        self.validate_clarify_state_consistency(state, dispatch)
        expected_round = int(dispatch.get("attempt", 1))
        clarify = self.read_clarify_request(state)
        errors = self.validate_clarify_handoff(clarify, expected_round)
        if clarify.get("status") != "ready":
            errors.append(
                {
                    "code": "CLARIFY_HANDOFF_INVALID",
                    "message": "The latest clarify handoff must be ready before clarification can complete.",
                }
            )
        if errors:
            raise WorkflowError(
                "; ".join(dict.fromkeys(item["message"] for item in errors)),
                "CLARIFY_HANDOFF_INVALID",
                details=errors,
            )
        if require_exit and self.execution_may_be_alive(state, dispatch):
            raise WorkflowError(
                "The clarify dispatch shows no confirmed exit; take it over before completing clarification.",
                "CLARIFY_EXECUTION_ALIVE",
            )
        return self.validate_requirement_package(state, dispatch)

    def complete_clarify(self) -> dict[str, Any]:
        """Close clarification with a ready requirement package; this is not user approval."""

        state = self.require_state()
        if state["requirement"]["status"] == "ready":
            # A replayed handoff must not re-append history or reset stage state.
            return state
        if state["status"] != "clarifying":
            raise WorkflowError(
                "Only a clarifying workflow can complete clarification.",
                "CLARIFY_NOT_ACTIVE",
            )
        dispatch = state.get("activeDispatch")
        if not isinstance(dispatch, dict) or dispatch.get("stage") != CLARIFY_STAGE:
            raise WorkflowError(
                "Clarification must be completed against its own active dispatch.",
                "CLARIFY_DISPATCH_MISSING",
            )
        # The lease is consumed against the dispatch captured here, so the round this
        # command closes is the round that is actually running, not the last one saved.
        # The same read-only preflight is used by --next before it exposes this command.
        validation = self.clarify_completion_preflight(state, dispatch)
        consumed, reason, _lease = consume_lease_of_dispatch(
            self.project_root, state, dispatch, result_committed=True
        )
        if not consumed:
            raise WorkflowError("Cannot consume requirement dispatch lease: " + reason, "DISPATCH_LEASE_INVALID")

        state["status"] = "ready"
        state["interactionMode"] = "none"
        state["currentStage"] = STAGES[0]
        state["activeDispatch"] = None
        state["requirement"].update(
            {
                "status": "ready",
                "version": validation.get("requirementVersion"),
                "hash": validation.get("requirementHash"),
            }
        )
        state["stages"][STAGES[0]]["status"] = "ready"
        self.event(state, "requirement.ready", validation)
        self.save_state(state)
        return state

    def adopt_requirements(self, reason: str) -> dict[str, Any]:
        """Adopt an autonomously changed requirement without asking the user again."""

        if not isinstance(reason, str) or not reason.strip():
            raise WorkflowError(
                "--adopt-requirements requires a meaningful --reason.",
                "ADOPT_REASON_REQUIRED",
            )
        state = self.require_state()
        if state["requirement"]["status"] != "ready":
            raise WorkflowError(
                "Only a ready requirement can be adopted; finish clarification first.",
                "REQUIREMENT_NOT_READY",
            )
        if state.get("activeDispatch"):
            raise WorkflowError(
                "An expert dispatch is active; finish or take over it before adopting requirements.",
                "DISPATCH_ACTIVE",
            )
        previous_hash = state["requirement"].get("hash")
        previous_slices = sorted(state.get("slices", {}))
        # Capture the OLD plan baseline from disk BEFORE the new specification is
        # validated, otherwise a mismatched new spec and old plan cannot be
        # snapshotted and every passed Slice would silently lose its history.
        baseline = self.build_replan_snapshot(
            state, reason="adopt-requirements", affected=set(previous_slices)
        )

        validation = self.validate_requirement_package(state)
        new_hash = validation.get("requirementHash")
        if new_hash == previous_hash:
            return {
                "adopted": False,
                "workflowId": state["workflowId"],
                "requirementHash": previous_hash,
                "reason": "requirement hash unchanged",
            }

        baseline_file = self.write_replan_snapshot(state, baseline, f"adopt-{new_hash[:12]}")
        state["requirement"].update(
            {
                "status": "ready",
                "version": validation.get("requirementVersion"),
                "hash": new_hash,
            }
        )
        # A real requirement change never reuses Slices verified under the old
        # hash; the baseline only keeps their definitions available for review.
        state["slices"] = {}
        state["pendingRegressionSliceIds"] = []
        state["slicePlanFile"] = None
        state["activeSliceId"] = None
        state["activeDispatch"] = None
        state["status"] = "ready"
        state["interactionMode"] = "none"
        state["currentStage"] = "SlicePlanning"
        for stage in STAGES:
            state["stages"][stage].update(
                {
                    "status": "ready" if stage == "SlicePlanning" else "pending",
                    "cycleAttempts": 0,
                    "startedAt": None,
                    "completedAt": None,
                    "resultFile": None,
                    "expectedResultFile": None,
                    "error": None,
                }
            )
        decision_file = self.record_decision(
            state,
            "采纳变化后的需求（自主决定）",
            {
                "reason": redact_sensitive(reason),
                "previousHash": previous_hash,
                "newHash": new_hash,
                "discardedSlices": previous_slices,
                "baseline": baseline_file,
            },
        )
        self.event(
            state,
            "requirement.adopted",
            {
                "reason": redact_sensitive(reason),
                "previousHash": previous_hash,
                "newHash": new_hash,
                "discardedSlices": previous_slices,
                "replanSnapshotFile": baseline_file,
                "decisionFile": decision_file,
            },
        )
        self.save_state(state)
        return {
            "adopted": True,
            "workflowId": state["workflowId"],
            "previousHash": previous_hash,
            "requirementHash": new_hash,
            "replanSnapshotFile": baseline_file,
            "decisionFile": decision_file,
        }

    def blocker_decision_path(
        self, state: dict[str, Any], stage: str, attempt: int, slice_id: str | None = None
    ) -> str:
        target = slice_id or stage
        return (
            Path(state["planDir"])
            / "interaction"
            / f"blocker-resolution-{target}-attempt-{attempt}.json"
        ).as_posix()

    def make_recoverable_blocker(
        self,
        state: dict[str, Any],
        *,
        stage: str,
        attempt: int,
        result_file: str,
        message: str,
        slice_id: str | None = None,
        finding_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        target = slice_id or stage
        return {
            "code": "SLICE_BLOCKED" if slice_id else "STAGE_BLOCKED",
            "stage": stage,
            "sliceId": slice_id,
            "attempt": attempt,
            "resultFile": result_file,
            "message": message,
            # Persisted so the external-condition escalation can count how often
            # the same finding has blocked across attempts (free-form field).
            "findingIds": list(finding_ids or []),
            "at": now_iso(),
            "disposition": "external_blocker",
            "blockerToken": f"{target}-attempt-{attempt}",
            "decisionFile": self.blocker_decision_path(state, stage, attempt, slice_id),
            "resolvedAt": None,
            "resolutionFile": None,
        }

    def latest_recoverable_blocker(self, state: dict[str, Any]) -> dict[str, Any] | None:
        for blocker in reversed(state.get("blockers") or []):
            if (
                isinstance(blocker, dict)
                and blocker.get("code") in {"STAGE_BLOCKED", "SLICE_BLOCKED"}
                and blocker.get("disposition") == "external_blocker"
                and blocker.get("resolvedAt") is None
                and isinstance(blocker.get("decisionFile"), str)
            ):
                return blocker
        return None

    def external_condition_path(
        self, state: dict[str, Any], stage: str, attempt: int, slice_id: str | None, finding_id: str
    ) -> str:
        target = slice_id or stage
        name = safe_filename_part(finding_id)
        return (
            Path(state["planDir"])
            / "interaction"
            / f"blocker-resolution-{target}-attempt-{attempt}-{name}.json"
        ).as_posix()

    def external_finding_entries(self, state: dict[str, Any], finding_id: str) -> list[dict[str, Any]]:
        """Every persisted blocker entry that carries this finding id.

        Counts both EXTERNAL_CONDITION entries and blocked (SLICE/STAGE_BLOCKED)
        entries, regardless of resolved state: re-seeing the same finding after a
        declared resolution is exactly the escalation signal.
        """

        return [
            item
            for item in (state.get("blockers") or [])
            if isinstance(item, dict)
            and (
                item.get("findingId") == finding_id
                or (isinstance(item.get("findingIds"), list) and finding_id in item["findingIds"])
            )
        ]

    def external_finding_recurrence(self, state: dict[str, Any], finding_id: str) -> int:
        return len(self.external_finding_entries(state, finding_id))

    def external_finding_ids(self, findings: list[Any]) -> list[str]:
        """Ordered finding ids marked external_blocker in an expert result."""

        ids: list[str] = []
        for finding in findings or []:
            if isinstance(finding, dict) and finding.get("disposition") == "external_blocker":
                finding_id = finding.get("id")
                if isinstance(finding_id, str) and finding_id.strip() and finding_id not in ids:
                    ids.append(finding_id)
        return ids

    def record_external_conditions(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        result_file: str,
        findings: list[Any],
    ) -> list[dict[str, Any]]:
        """Keep the external half of a mixed result visible without blocking it.

        A result may report a repository fix and an external condition at the same
        time. The actionable half decides rework; the external half must survive as
        an open condition so it is rechecked before the next final verification
        instead of being silently dropped when the workflow keeps moving. Entries
        are deduplicated by commit identity plus finding id, so replaying the same
        commit never registers the same condition twice.
        """

        identity = self.commit_identity(state, dispatch)
        registered = {
            (item.get("identity"), item.get("findingId"))
            for item in (state.get("blockers") or [])
            if isinstance(item, dict)
        }
        added: list[dict[str, Any]] = []
        for finding in findings:
            if not isinstance(finding, dict) or finding.get("disposition") != "external_blocker":
                continue
            finding_id = finding.get("id")
            if not isinstance(finding_id, str) or not finding_id.strip():
                continue
            if (identity, finding_id) in registered:
                continue
            registered.add((identity, finding_id))
            stage = dispatch.get("stage")
            slice_id = dispatch.get("sliceId")
            attempt = int(dispatch.get("attempt", 0))
            # Occurrence number across all attempts: prior persisted entries
            # carrying this finding id (any identity, any resolution state) plus
            # this one. Routing recomputes it live from the same entries.
            recurrence = self.external_finding_recurrence(state, finding_id) + 1
            condition = {
                "code": "EXTERNAL_CONDITION",
                "stage": stage,
                "sliceId": slice_id,
                "attempt": attempt,
                "resultFile": result_file,
                "findingId": finding_id,
                "identity": identity,
                "recurrence": recurrence,
                "message": finding.get("summary") or finding.get("title") or finding_id,
                "at": now_iso(),
                "disposition": "external_blocker",
                "blockerToken": f"external-{slice_id or stage}-attempt-{attempt}-{safe_filename_part(finding_id)}",
                "decisionFile": self.external_condition_path(state, str(stage), attempt, slice_id, finding_id),
                "resolvedAt": None,
                "resolutionFile": None,
            }
            state.setdefault("blockers", []).append(condition)
            added.append(condition)
            self.event(
                state,
                "external.condition_recorded",
                {
                    "stage": stage,
                    "sliceId": slice_id,
                    "attempt": attempt,
                    "findingId": finding_id,
                    "identity": identity,
                    "recurrence": recurrence,
                    "resultFile": result_file,
                },
            )
        return added

    def pending_external_conditions(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Every recorded external condition that has not been verified as resolved."""

        return [
            item
            for item in (state.get("blockers") or [])
            if isinstance(item, dict)
            and item.get("code") == "EXTERNAL_CONDITION"
            and item.get("resolvedAt") is None
        ]

    def external_condition_view(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Read-only summary of the open external conditions for next/inspect."""

        return [
            {
                "findingId": item.get("findingId"),
                "stage": item.get("stage"),
                "sliceId": item.get("sliceId"),
                "attempt": item.get("attempt"),
                # Live recompute, not the stored occurrence number: shows how
                # many entries (including blocked ones and resolved ones) carry
                # this finding id right now.
                "recurrence": self.external_finding_recurrence(state, str(item.get("findingId"))),
                "message": item.get("message"),
                "resultFile": item.get("resultFile"),
                "blockerToken": item.get("blockerToken"),
                "decisionFile": item.get("decisionFile"),
                "resolutionCommand": (
                    "python workflow/core/workflow-coordinator.py "
                    "--resolve-blocker --reason 'verified resolution' --json"
                ),
            }
            for item in self.pending_external_conditions(state)
        ]

    def record_blocker_resolution(self, decision_file: str | None = None, *, reason: str | None = None) -> dict[str, Any]:
        """Resume after the main agent verifies that the blocking condition is resolved."""

        invalid_message = (
            "Provide the verified resolution: --resolve-blocker --reason "
            "'actual verification result' --json."
        )
        invalid_details = [{
            "code": "BLOCKER_RESOLUTION_INVALID",
            "field": "--reason",
            "message": invalid_message,
        }]
        if reason is None and decision_file is None:
            raise WorkflowError(invalid_message, details=invalid_details)
        if reason is not None and (not reason.strip() or reason == "EXPERT_EXECUTION_FAILED"):
            raise WorkflowError(invalid_message, details=invalid_details)

        state = self.require_state()
        if state.get("status") == "completed" or state.get("activeDispatch") is not None:
            raise WorkflowError(
                "No recoverable external blocker is awaiting resolution.",
                "BLOCKER_RESOLUTION_NOT_PENDING",
            )
        blocker = self.latest_recoverable_blocker(state)
        condition = None
        if blocker is not None:
            if state.get("status") != "blocked":
                raise WorkflowError(
                    "A blocked stage or Slice is recorded but the workflow is not blocked.",
                    "STATE_INVALID",
                )
        else:
            # An external condition recorded from a mixed result never blocked the
            # workflow, so it is resolved on its own: the same CLI entry point
            # records the verified resolution without reopening or blocking work.
            pending = self.pending_external_conditions(state)
            if not pending:
                raise WorkflowError(
                    "The workflow has no recoverable stage or slice blocker and no unresolved external condition.",
                    "BLOCKER_RESOLUTION_NOT_PENDING",
                )
            condition = pending[-1]
            blocker = condition
        if reason is not None:
            path = self.resolve_project_path(blocker["decisionFile"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json_dumps({"stage": blocker["stage"], "sliceId": blocker.get("sliceId"),
                "attempt": blocker["attempt"], "blockerToken": blocker["blockerToken"],
                "decision": "resolved", "originalResponse": redact_sensitive(reason)}) + "\n", encoding="utf-8")
        else:
            path = self.resolve_project_path(decision_file, must_exist=True)
        expected_path = self.resolve_project_path(blocker["decisionFile"])
        if path != expected_path:
            raise WorkflowError(
                f"Pass the coordinator-specified decision file: {blocker['decisionFile']}",
                "BLOCKER_RESOLUTION_INVALID",
            )
        decision = self.read_json_or_text(path)
        required = {"stage", "sliceId", "attempt", "blockerToken", "decision", "originalResponse"}
        if (
            not isinstance(decision, dict)
            or set(decision) != required
            or decision.get("decision") != "resolved"
            or not isinstance(decision.get("originalResponse"), str)
            or not decision["originalResponse"].strip()
            or decision.get("stage") != blocker.get("stage")
            or decision.get("sliceId") != blocker.get("sliceId")
            or decision.get("attempt") != blocker.get("attempt")
            or decision.get("blockerToken") != blocker.get("blockerToken")
        ):
            raise WorkflowError(
                "Blocker resolution must exactly match stage, sliceId, attempt, blockerToken and decision=resolved.",
                "BLOCKER_RESOLUTION_INVALID",
            )

        recorded_at = now_iso()
        if condition is not None:
            # Recording the resolution is the whole effect here. The stage and Slice
            # keep whatever status they already had: the workflow never stopped for
            # this condition, and the next final verification is what rechecks it.
            condition["resolvedAt"] = recorded_at
            condition["resolutionFile"] = str(path.relative_to(self.project_root).as_posix())
            self.event(
                state,
                "external.condition_resolved",
                {
                    "stage": condition.get("stage"),
                    "sliceId": condition.get("sliceId"),
                    "attempt": condition.get("attempt"),
                    "findingId": condition.get("findingId"),
                    "resultFile": condition.get("resultFile"),
                    "resolutionFile": condition["resolutionFile"],
                    "originalResponse": redact_sensitive(decision["originalResponse"]),
                },
            )
            self.save_state(state)
            return state

        stage = blocker["stage"]
        slice_id = blocker.get("sliceId")
        if slice_id is None:
            stage_state = state.get("stages", {}).get(stage) or {}
            if (
                stage_state.get("status") != "blocked"
                or stage_state.get("resultFile") != blocker.get("resultFile")
            ):
                raise WorkflowError("Blocked stage no longer matches this decision.", "BLOCKER_RESOLUTION_STALE")
            stage_state.update({"status": "ready", "expectedResultFile": None, "error": None})
        else:
            slice_state = state.get("slices", {}).get(slice_id) or {}
            if (
                slice_state.get("status") != "blocked"
                or slice_state.get("resultFile") != blocker.get("resultFile")
            ):
                raise WorkflowError("Blocked slice no longer matches this decision.", "BLOCKER_RESOLUTION_STALE")
            slice_state.update({"status": "ready", "expectedResultFile": None, "error": None})
            state["stages"]["SliceExecution"]["status"] = "ready"
            state["currentStage"] = "SliceExecution"

        blocker["resolvedAt"] = recorded_at
        blocker["resolutionFile"] = str(path.relative_to(self.project_root).as_posix())
        state["status"] = "ready"
        state["interactionMode"] = "none"
        self.event(
            state,
            "blocker.resolved",
            {
                "stage": stage,
                "sliceId": slice_id,
                "attempt": blocker["attempt"],
                "blockerToken": blocker["blockerToken"],
                "resolutionFile": blocker["resolutionFile"],
                "originalResponse": redact_sensitive(decision["originalResponse"]),
            },
        )
        self.save_state(state)
        return state

    def next_action(self) -> dict[str, Any]:
        """Every routing decision carries the still-open external conditions.

        A condition recorded from a mixed result never blocked the workflow, so it
        would otherwise be invisible on the one surface the main agent reads every
        round. Attaching the read-only view here keeps it in front of the caller
        without adding a second way to change state.
        """

        action = self.route_next_action()
        if isinstance(action, dict):
            state = getattr(self, "_route_state", None)
            if not isinstance(state, dict):
                state = self.require_state()
            action.setdefault("externalConditions", self.external_condition_view(state))
        return action

    def route_next_action(self) -> dict[str, Any]:
        state = self.require_state()
        self._route_state = state
        interrupted = self.heal_interrupted_finalization(state)
        if interrupted is not None:
            return interrupted
        if state["status"] == "blocked":
            blocker = self.latest_recoverable_blocker(state)
            if blocker is not None:
                action = {
                    "action": "blocker_resolution_required",
                    "resolutionCommand": "python workflow/core/workflow-coordinator.py --resolve-blocker --reason 'verified resolution' --json",
                    "stage": blocker.get("stage"),
                    "sliceId": blocker.get("sliceId"),
                    "attempt": blocker.get("attempt"),
                    "planDir": state["planDir"],
                    "decisionFile": blocker.get("decisionFile"),
                    "blockerToken": blocker.get("blockerToken"),
                    "summary": blocker.get("message"),
                    "foreground": False,
                }
                # block → resolve → block again is the most common external loop,
                # so the escalation ladder has to fire on this route too, based on
                # the finding ids the blocker itself persisted.
                escalation = self.external_condition_recheck_action(
                    state, finding_ids=list(blocker.get("findingIds") or [])
                )
                if escalation is not None:
                    if escalation["action"] == "external_condition_stalled":
                        # The stalled rename keeps every resolve field: refusing
                        # the resolution here would deadlock the workflow.
                        action.update(escalation)
                    else:
                        # Same action, escalated advice only.
                        action["nextStep"] = escalation["nextStep"]
                        action["recurrence"] = escalation["recurrence"]
                        action["repairBudget"] = escalation["repairBudget"]
                return action
            return {"action": "blocked", "blockers": state.get("blockers", [])}
        if state["status"] == "completed":
            # A hand-edited completed flag must not survive the same read-only
            # consistency check that finalize_workflow enforces.
            report = self.verify_completed_state(state)
            if not report["consistent"]:
                return {
                    "action": "recovery_required",
                    "stage": "QualityGate",
                    "planDir": state["planDir"],
                    "diagnostics": report["errors"],
                    "nextStep": "Repair the workflow state or rerun the missing verification; completed is not authoritative on its own.",
                    "inspectCommand": "python workflow/core/workflow-recovery.py --inspect --json",
                    "foreground": False,
                }
            return {"action": "completed", "stage": "QualityGate", "acceptanceMatrixFile": report["matrixFile"]}
        if state.get("activeDispatch"):
            return self.active_dispatch_action(state)
        if state["requirement"]["status"] != "ready":
            # `init` and `record_clarify` persist the authorization before this
            # router is reachable. A missing dispatch is therefore state damage,
            # not a first launch: constructing one in memory would make a read-only
            # query appear to authorize an expert that no lease can claim.
            return self.clarify_dispatch_missing_action(state)
        return self.next_action_stages(state)

    def clarify_dispatch_missing_action(self, state: dict[str, Any]) -> dict[str, Any]:
        """Report a missing persisted clarification authorization without repairing it."""

        round_no = int(state["requirement"].get("clarifyRounds", 0)) + 1
        stage_state = (state.get("stages") or {}).get(CLARIFY_STAGE) or {}
        expected_result = str(Path(state["planDir"]) / CLARIFY_RESULT_FILE)
        return {
            "action": "recovery_required",
            "stage": CLARIFY_STAGE,
            "sliceId": None,
            "agent": REQUIREMENT_AGENT,
            "attempt": round_no,
            "resultFile": expected_result,
            "generation": None,
            "leaseStatus": "missing",
            "leaseAgentId": None,
            "workflowStatus": state.get("status"),
            "stageStatus": stage_state.get("status"),
            "dispatchExecutionState": None,
            "foreground": False,
            "boundAgentId": None,
            "launchBlockedBy": "dispatch_missing",
            "dispatchEligibility": {
                "allowed": False,
                "reason": "dispatch_missing",
                "detail": "The persisted clarification dispatch is missing; no expert launch is authorized.",
            },
            "execution": {
                "expert": "absent",
                "runner": "absent",
                "checkProcess": "absent",
                "startRecords": [],
            },
            "diagnostics": [
                "The clarification dispatch is missing from workflow state. The read-only --next query did not construct or authorize a replacement dispatch."
            ],
            "handoffErrors": [{
                "code": "CLARIFY_DISPATCH_MISSING",
                "field": "activeDispatch",
                "expected": "a persisted RequirementClarify dispatch for the current round",
                "actual": None,
                "correction": "Inspect and restore the existing workflow authorization through the coordinator before starting an expert.",
                "message": "Clarification dispatch is missing; no expert may be started.",
            }],
            "nextStep": (
                "Do not start a clarification expert. Inspect the workflow state and recover the missing "
                "persisted dispatch through the existing coordinator recovery path, then run --next again."
            ),
            "inspectCommand": "python workflow/core/workflow-recovery.py --inspect --json",
        }

    def find_commit_receipt(self, state: dict[str, Any], dispatch: dict[str, Any]) -> dict[str, Any] | None:
        """Look up the durable receipt for one commit identity.

        The identity excludes executor and generation so that switching the
        executor inside the same attempt cannot commit the same work twice.
        """

        identity = self.commit_identity(state, dispatch)
        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "result.committed":
                continue
            payload = entry.get("payload")
            if isinstance(payload, dict) and payload.get("identity") == identity:
                return payload
        return None

    def commit_identity(self, state: dict[str, Any], dispatch: dict[str, Any]) -> str:
        return canonical_hash(
            {
                "workflowId": state["workflowId"],
                "requirementHash": state["requirement"].get("hash"),
                "stage": dispatch.get("stage"),
                "sliceId": dispatch.get("sliceId"),
                "attempt": dispatch.get("attempt"),
            }
        )

    def launch_observation(self, state: dict[str, Any], dispatch: dict[str, Any]) -> dict[str, Any] | None:
        """Read the existing pre-launch observation for this dispatch.

        The Agent gate writes this small observation before it tries to claim the
        lease.  It is deliberately not a lease, Start callback or proof that a
        process exists; it only distinguishes a call that was attempted from a
        dispatch that has never reached the host boundary.  Reusing this existing
        carrier keeps a lost lease from being mistaken for a first dispatch.
        """

        workflow_id = str(state.get("workflowId") or "")
        stage = dispatch.get("stage")
        slice_id = dispatch.get("sliceId")
        attempt = dispatch.get("attempt")
        if not workflow_id or not stage or attempt is None:
            return None
        digest = hashlib.sha256(
            f"{workflow_id}:{stage}:{slice_id}:{attempt}".encode("utf-8")
        ).hexdigest()
        path = self.project_root / WORKFLOW_LAUNCH_DIR / f"{digest}.json"
        if not path.is_file():
            return None
        try:
            observed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # The file itself is evidence that the gate reached the launch
            # boundary.  Keep a conservative marker so a damaged observation
            # cannot silently reopen first-dispatch eligibility.
            return {"unreadable": True, "path": path.as_posix()}
        if not isinstance(observed, dict):
            return {"unreadable": True, "path": path.as_posix()}
        try:
            observed_attempt = int(observed.get("attempt", -1))
            observed_generation = int(observed.get("generation", 1))
            dispatch_generation = int(dispatch.get("executionGeneration", 1))
        except (TypeError, ValueError):
            return {"unreadable": True, "path": path.as_posix()}
        if (
            observed.get("workflowId") != workflow_id
            or observed.get("stage") != stage
            or observed.get("sliceId") != slice_id
            or observed_attempt != int(attempt)
            or observed_generation != dispatch_generation
            or observed.get("requestedAgent") != dispatch.get("agent")
        ):
            return None
        return observed

    def handoff_validity(self, state: dict[str, Any], dispatch: dict[str, Any]) -> tuple[bool, list[dict[str, str]]]:
        """Validate the recorded handoff without changing any state."""

        result_file = dispatch.get("resultFile")
        try:
            path = self.resolve_project_path(str(result_file), must_exist=True)
        except WorkflowError as exc:
            return False, (exc.details or [{"code": exc.code, "message": str(exc)}])
        try:
            candidate = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return False, [{"code": "RESULT_INVALID_JSON", "message": str(exc)}]
        errors: list[dict[str, str]] = []
        try:
            if dispatch.get("stage") == CLARIFY_STAGE:
                # Clarification reuses this entry point so recovery can inspect and take
                # over it like any other dispatch, but its handoff is the round request.
                errors.extend(
                    self.validate_clarify_handoff(candidate, int(dispatch.get("attempt", 1)))
                )
            elif dispatch.get("sliceId"):
                self.validate_slice_result(str(dispatch["sliceId"]), str(result_file), candidate=candidate)
            else:
                self.validate_stage_result(state, str(dispatch["stage"]), candidate, path)
        except WorkflowError as exc:
            errors.extend(exc.details or [{"code": exc.code, "message": str(exc)}])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append({"code": "RESULT_INVALID", "message": str(exc)})
        return not errors, errors

    def inspect_quality_processes(
        self, state: dict[str, Any], dispatch: dict[str, Any]
    ) -> tuple[str, str, list[str]]:
        evidence_file = dispatch.get("evidenceFile")
        if not isinstance(evidence_file, str):
            return "absent", "absent", []
        try:
            target = self.resolve_project_path(evidence_file, must_exist=True)
            bundle = json.loads(target.read_text(encoding="utf-8"))
        except (WorkflowError, OSError, json.JSONDecodeError):
            return "absent", "absent", []
        manager = self.process_manager()

        def classify(pid: Any, identity: Any) -> str:
            if pid is None:
                return "absent"
            status = manager.inspect(identity, pid)
            if status == "owned":
                return "running"
            if status == "exited":
                return "exited"
            return "unknown"

        runner_pid = bundle.get("runnerPid")
        if bundle.get("executionState") != "running" and runner_pid is None:
            runner = "exited"
        else:
            runner = classify(runner_pid, bundle.get("runnerIdentity"))
        child = bundle.get("currentCheck") or {}
        check_process = classify(child.get("pid"), child.get("processIdentity"))
        diagnostics: list[str] = []
        if runner == "unknown" or check_process == "unknown":
            diagnostics.append(
                "A process identity could not be verified; missing permission or a reused PID is not an exit."
            )
        return runner, check_process, diagnostics

    def dispatch_start_evidence(
        self, state: dict[str, Any], dispatch: dict[str, Any], lease: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Distinguish a first dispatch from one this generation already started.

        State and the lease observe different halves of one fact: state records the
        bind and the commit, the lease records the launch, the host identity and the
        first tool. An empty ``records`` therefore means the current generation has
        no launch, bind or handoff record at all, which is what a first dispatch
        looks like. A lease owned by another generation proves nothing about this
        one and is reported separately rather than being read as "not started".
        """

        runtime = self.runtime_module()
        generation = int(dispatch.get("executionGeneration", 1))
        records: list[str] = []
        launch_observed = self.launch_observation(state, dispatch)
        if launch_observed is not None:
            if launch_observed.get("unreadable"):
                records.append("the launch gate recorded an unreadable launch observation")
            else:
                records.append(
                    "the launch gate observed an Agent call before this generation claimed its lease"
                )
        identity = self.commit_identity(state, dispatch)
        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "dispatch.bound":
                continue
            payload = entry.get("payload")
            if (
                isinstance(payload, dict)
                and payload.get("identity") == identity
                and int(payload.get("generation", 0)) == generation
            ):
                records.append(
                    f"state recorded dispatch.bound for agent_id={payload.get('agentId')}"
                )
                break
        stale_lease = isinstance(lease, dict) and int(lease.get("generation", 1)) != generation
        if isinstance(lease, dict) and not stale_lease and not runtime.is_unstarted_dispatch(lease):
            records.append(f"the launch lease already records status={lease.get('status')}")
        return {
            "generation": generation,
            "records": records,
            "launchObserved": launch_observed is not None,
            "leaseMissing": lease is None,
            "staleLease": stale_lease,
        }

    def execution_is_open(self, dispatch: dict[str, Any], lease: dict[str, Any] | None) -> bool:
        """Whether this generation's launch is still open on the host.

        A bound lease that was never returned is the only observation of a live
        execution this project ever gets: the state records the authorization and
        the confirmed exit, and nothing else. A closed lease (``stopped``,
        ``result_ready``, ``awaiting_resume``, ``consumed``), an unstarted one and
        one belonging to another generation all answer no - those scenes have
        their own recovery actions and must never be read as a running execution.
        """

        if not isinstance(lease, dict):
            return False
        if int(lease.get("generation", 1)) != int(dispatch.get("executionGeneration", 1)):
            return False
        return lease.get("status") == "running"

    def takeover_refused(self, dispatch: dict[str, Any], inspection: dict[str, Any]) -> bool:
        """A takeover the host's own recorded report forbids outright.

        Only one scene is absolutely refused: the host recorded this execution as
        still running. That is a positive report, so no confirmation from the main
        agent can override it - the execution has to be stopped first (c15).
        """

        return inspection["expert"] == "alive" and dispatch.get("executionState") == "alive"

    def takeover_force_required(self, dispatch: dict[str, Any], inspection: dict[str, Any]) -> bool:
        """Whether a takeover here needs the main agent's own exit evidence.

        Two scenes cannot prove an exit from the recorded facts at all: no host
        state was ever recorded, and this generation's launch record is still open
        - which is also exactly what a host that never delivers a return callback
        leaves behind after a real exit. ``--force`` records the main agent's own
        confirmation there; it never replaces it.
        """

        return not self.takeover_refused(dispatch, inspection) and inspection["expert"] in {
            "alive",
            "unknown",
        }

    def takeover_command(
        self, dispatch: dict[str, Any], inspection: dict[str, Any]
    ) -> str | None:
        """The takeover command, or None where no takeover is possible.

        Every argument the CLI requires is included, with the exit evidence left as
        a placeholder because only the main agent can supply it. ``--force`` is
        added only in the scenes that need it, so copying the printed command runs
        instead of being refused for a missing flag.
        """

        if self.takeover_refused(dispatch, inspection):
            return None
        return (
            "python workflow/core/workflow-recovery.py --takeover "
            f"--expect-generation {int(dispatch.get('executionGeneration', 1))} --session-id 'session' "
            '--execution-state exited --execution-note "<host evidence that this execution stopped>"'
            + (" --force" if self.takeover_force_required(dispatch, inspection) else "")
            + " --json"
        )

    def wait_action(
        self,
        dispatch: dict[str, Any],
        inspection: dict[str, Any],
        base: dict[str, Any],
        evidence: str,
    ) -> dict[str, Any]:
        """The one scene for an execution the host has never recorded as stopping.

        Both routers that can meet a live execution build this scene here, so it
        can never drift between them. Waiting is the normal case and never an
        exception; what stays out of reach is a second executor for this attempt.
        The confirmed-exit takeover is offered whenever the recorded facts cannot
        prove the stop themselves, and omitted - not merely discouraged - when the
        host recorded the execution as running.
        """

        command = self.takeover_command(dispatch, inspection)
        return {
            "action": "wait",
            **base,
            "executor": "expert",
            "evidence": evidence,
            "execution": {
                "expert": inspection["expert"],
                "runner": inspection["runner"],
                "checkProcess": inspection["checkProcess"],
                "startRecords": inspection.get("startRecords", []),
            },
            "diagnostics": list(inspection["diagnostics"]),
            "nextStep": (
                "Wait for this execution, or stop it explicitly. If you have confirmed it already "
                "stopped, take this same attempt over with the command below; never launch a second "
                "expert for this attempt while its launch record is open."
                if command is not None
                else "Wait for this execution or stop it explicitly. The host records it as still "
                "running, so no takeover is available; never launch a second expert for this attempt."
            ),
            "inspectCommand": (
                "python workflow/core/workflow-recovery.py --inspect --json"
            ),
            **({"takeoverCommand": command} if command is not None else {}),
        }

    def execution_inspection(self, state: dict[str, Any], dispatch: dict[str, Any]) -> dict[str, Any]:
        """Report only what can actually be observed about the recorded execution.

        ``expert`` answers one question: what does the host say about this
        execution now. The recorded state answers it when it was advanced past the
        authorization; while it still says ``pending``, the launch record answers
        it, because an open launch is the host's own statement that this
        generation started and has not stopped.
        """

        expert = dispatch.get("executionState")
        diagnostics: list[str] = []
        if dispatch.get("agent") == "main-agent":
            expert = "self"
        elif expert in {"pending", "exited", "alive"}:
            pass
        else:
            expert = "unknown"
            diagnostics.append(
                "No host execution state was recorded; lease heartbeat or a missing result file does not prove the executor exited."
            )
        runtime_available, lease = read_current_dispatch_lease(self.project_root, state)
        if not runtime_available:
            lease = None
        evidence = self.dispatch_start_evidence(state, dispatch, lease)
        if expert == "pending" and evidence["records"]:
            # The recorded host state was never advanced past the authorization.
            # This generation's own start record outranks it: it is not unstarted.
            diagnostics.append(
                "The recorded host state is still pending, but this generation already started: "
                + "; ".join(evidence["records"])
                + "."
            )
            if self.execution_is_open(dispatch, lease):
                # Nothing ever records "alive" - the state holds the authorization
                # and the confirmed exit - so an open launch record is what a live
                # execution looks like from here. Reporting it keeps a normal run
                # from being routed into the exception path, and keeps a takeover
                # from being offered on an execution that never stopped.
                expert = "alive"
                diagnostics.append(
                    "The launch record for this generation is still open: the host has never "
                    "recorded this execution stopping."
                )
        if evidence["staleLease"]:
            diagnostics.append(
                "The launch lease belongs to another execution generation; it is not a record of this one."
            )
        runner = "absent"
        check_process = "absent"
        if dispatch.get("stage") == "QualityGate":
            runner, check_process, runner_diagnostics = self.inspect_quality_processes(state, dispatch)
            diagnostics.extend(runner_diagnostics)
        return {
            "expert": expert,
            "runner": runner,
            "checkProcess": check_process,
            "startRecords": evidence["records"],
            "diagnostics": diagnostics,
        }

    def execution_may_be_alive(self, state: dict[str, Any], dispatch: dict[str, Any]) -> bool:
        """Whether any recorded fact still permits this generation to be running.

        A generation with no record of its own - no launch, no bind - is not
        running. Anything else says yes until the host state or the lease records
        that it stopped: a stale heartbeat is never a death judgement, and a
        deleted or superseded lease never erases the bind that state recorded.
        """

        inspection = self.execution_inspection(state, dispatch)
        if inspection["expert"] == "alive":
            return True
        runtime_available, lease = read_current_dispatch_lease(self.project_root, state)
        if not runtime_available:
            lease = None
        generation = int(dispatch.get("executionGeneration", 1))
        if not isinstance(lease, dict) or int(lease.get("generation", 1)) != generation:
            # The lease says nothing about this generation, so only the state's own
            # start record can. That record is exactly what a deleted lease leaves
            # behind, and it is not proof of an exit either.
            return bool(self.dispatch_start_evidence(state, dispatch, None)["records"])
        if self.runtime_module().is_unstarted_dispatch(lease):
            return False
        return lease.get("status") not in {"stopped", "result_ready", "awaiting_resume", "consumed"}

    def dispatch_launch_eligibility(
        self, state: dict[str, Any], dispatch: dict[str, Any], lease: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Whether a new executor may really be launched for this generation now.

        This is the single dispatch-qualification rule: it mirrors what
        ``runtime.claim_dispatch_launch`` accepts on disk, so an action that tells
        the main agent to start an expert is only produced when that launch can
        actually claim write authority. Every entry point that can suggest a
        launch asks this question instead of testing lease fields of its own.

        It is read-only: it never increments a generation, consumes a handoff or
        repairs a lease. ``awaiting_resume`` is a pending recovery, not a ready
        launch, so it is deliberately not eligible: a new executor for the same
        attempt is authorized by an explicit takeover, which prepares the
        ``launching``/``resuming`` record this rule accepts.
        """

        generation = int(dispatch.get("executionGeneration", 1))
        if dispatch.get("agent") == "main-agent":
            # Main-agent self execution claims no expert lease; the dispatch
            # itself authorizes it and the executor is the main agent.
            return {
                "allowed": True,
                "reason": "main_agent_execution",
                "detail": "This dispatch authorizes main-agent self execution; no expert launch lease is claimed.",
            }
        if lease is None:
            evidence = self.dispatch_start_evidence(state, dispatch, lease)
            if generation != 1 or evidence["records"]:
                return {
                    "allowed": False,
                    "reason": (
                        "launch_attempt_unknown"
                        if evidence.get("launchObserved")
                        else "lease_missing_after_start"
                    ),
                    "detail": (
                        (
                            "The launch gate observed an Agent call, but no lease or host lifecycle "
                            "fact proves whether that execution started or exited; confirm the host "
                            "state and recover explicitly."
                        )
                        if evidence.get("launchObserved")
                        else (
                            "This generation already has a start record but its launch lease is gone; "
                            "a fresh launch would not be claimable and needs an explicit takeover."
                        )
                    ),
                }
            return {
                "allowed": True,
                "reason": "first_dispatch",
                "detail": "This generation has no launch, bind or handoff record of its own yet.",
            }
        lease_generation = int(lease.get("generation", 1))
        if lease_generation != generation:
            return {
                "allowed": False,
                "reason": "generation_mismatch",
                "detail": (
                    f"The launch lease records generation {lease_generation}, not the active generation "
                    f"{generation}; reconcile the interrupted takeover before launching."
                ),
            }
        if lease.get("agentId"):
            return {
                "allowed": False,
                "reason": "already_bound",
                "detail": (
                    f"agent_id={lease['agentId']} already owns generation {generation}; "
                    "a second executor needs an explicit takeover."
                ),
            }
        status = lease.get("status")
        if status in {"launching", "resuming"}:
            if lease.get("launchClaimedAt"):
                return {
                    "allowed": False,
                    "reason": "launch_attempt_unknown",
                    "detail": "A launch attempt is already recorded. Bind the host-returned agent id; if startup was interrupted, confirm exit and recover before launching again.",
                }
            return {
                "allowed": True,
                "reason": "prepared_launch",
                "detail": f"The current generation holds an unclaimed {status} launch record.",
            }
        return {
            "allowed": False,
            "reason": "lease_not_launchable",
            "detail": (
                f"Lease status {status or 'invalid'} is a pending recovery, not a launchable "
                "authorization; a new executor for this attempt requires an explicit takeover."
            ),
        }

    def validate_clarify_handoff(self, request: Any, round_no: int) -> list[dict[str, str]]:
        """Validate one clarify handoff against the round it must answer."""

        if not isinstance(request, dict):
            return [{"code": "CLARIFY_INVALID", "message": "clarify-request.json must be an object."}]
        errors: list[dict[str, str]] = []
        if request.get("round") != round_no:
            errors.append({
                "code": "CLARIFY_HANDOFF_STALE",
                "message": (
                    f"clarify-request.json answers round {request.get('round')}, not the "
                    f"dispatched round {round_no}."
                ),
            })
        if not isinstance(request.get("summary"), str) or not request["summary"].strip():
            errors.append({
                "code": "CLARIFY_HANDOFF_INVALID",
                "message": "clarify-request.json requires a non-empty summary.",
            })
        questions = request.get("questions")
        status = request.get("status")
        if status not in {"needs_clarification", "ready"}:
            errors.append({
                "code": "CLARIFY_HANDOFF_INVALID",
                "message": "clarify-request.json has an invalid status.",
            })
        elif status == "ready" and questions:
            errors.append({
                "code": "CLARIFY_HANDOFF_INVALID",
                "message": "A ready handoff must not contain unresolved questions.",
            })
        elif status == "needs_clarification" and (
            not isinstance(questions, list)
            or not questions
            or any(not isinstance(item, str) or not item.strip() for item in questions)
        ):
            errors.append({
                "code": "CLARIFY_HANDOFF_INVALID",
                "message": "needs_clarification requires at least one non-empty question.",
            })
        if not isinstance(request.get("assumptions"), list):
            errors.append({
                "code": "CLARIFY_HANDOFF_INVALID",
                "message": "clarify-request.json assumptions must be an array.",
            })
        return errors

    def read_clarify_handoff(
        self, state: dict[str, Any], round_no: int
    ) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
        """Read the handoff of exactly this round; another round's file is not one.

        A leftover handoff from an earlier round is reported rather than reused:
        the next round must never inherit the previous round's questions.
        """

        try:
            request = self.read_clarify_request(state)
        except WorkflowError as exc:
            return None, (exc.details or [{"code": exc.code, "message": str(exc)}])
        return request, self.validate_clarify_handoff(request, round_no)

    def clarify_redispatch_authorized(
        self, state: dict[str, Any], dispatch: dict[str, Any], lease: dict[str, Any] | None
    ) -> bool:
        """Whether this round's dispatch is still a first dispatch.

        Clarification reuses the one dispatch-qualification rule rather than a
        second policy of its own: a round whose generation already started is
        never started again from here.
        """

        return self.dispatch_launch_eligibility(state, dispatch, lease)["allowed"]

    def clarify_scene_is_closed(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        inspection: dict[str, Any],
        lease: dict[str, Any] | None,
    ) -> bool:
        """Whether the recorded scene may close this round from its handoff.

        The stage path answers this the same way: a recorded exit, a sealed or
        consumed lease, or an authorization whose execution never started. An
        unrecorded execution is none of those, so a file on disk cannot close the
        round by itself.
        """

        if inspection["expert"] in {"exited", "self"}:
            return True
        status = lease.get("status") if isinstance(lease, dict) else None
        if status in {"stopped", "result_ready", "awaiting_resume", "consumed"}:
            return True
        if inspection["expert"] != "pending":
            return False
        return not self.execution_may_be_alive(state, dispatch)

    def clarify_handoff_action(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        request: dict[str, Any],
        lease: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Describe what the main agent does with one valid round handoff."""

        round_no = int(dispatch.get("attempt", 1))
        common = {
            "stage": CLARIFY_STAGE,
            "round": round_no,
            "planDir": state["planDir"],
            "clarifyRounds": state["requirement"].get("clarifyRounds", 0),
            "summary": request.get("summary"),
            "assumptions": request.get("assumptions", []),
            "foreground": False,
        }
        if request.get("status") == "ready":
            try:
                validation = self.clarify_completion_preflight(
                    state, dispatch, require_exit=False
                )
            except WorkflowError as exc:
                if exc.code in {"REQUIREMENT_INVALID", "REQUIREMENT_CLARIFY_ROUNDS_MISMATCH"}:
                    return self.requirement_package_repair_action(state, dispatch, common, exc)
                return self.clarify_recovery_action(state, dispatch, lease=lease, base=common, error=exc)
            return {
                "action": "complete_clarify",
                **common,
                "completeCommand": (
                    "python workflow/core/"
                    "workflow-coordinator.py --complete-clarify --json"
                ),
                "requirementPackage": {
                    "valid": True,
                    "requirementVersion": validation.get("requirementVersion"),
                    "clarifyRounds": validation.get("clarifyRounds"),
                },
            }
        return {
            "action": "clarify_questions",
            **common,
            "agent": REQUIREMENT_AGENT,
            "questions": request.get("questions", []),
            "recordCommand": (
                "python workflow/core/workflow-coordinator.py "
                "--record-clarify 'question-file' 'answer-file' --json"
            ),
        }

    def requirement_package_repair_action(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        base: dict[str, Any],
        error: WorkflowError,
    ) -> dict[str, Any]:
        """Expose package defects without returning a command that will fail."""

        details = error.details or [{"code": error.code, "message": str(error)}]
        return {
            "action": "repair_required",
            **base,
            "reason": "requirement_package",
            "repairable": True,
            "requirementPackage": {
                "valid": False,
                "errors": [item.get("message") or item.get("code", "") for item in details],
                "details": details,
            },
            "nextStep": (
                "Repair the requirement package using the fields above, then run --next again; "
                "do not dispatch or resume the requirement expert for this ready handoff."
            ),
            "foreground": False,
        }

    def clarify_recovery_action(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        lease: dict[str, Any] | None,
        base: dict[str, Any],
        error: WorkflowError,
    ) -> dict[str, Any]:
        """Route clarification state/lifecycle failures through existing recovery."""

        inspection = self.execution_inspection(state, dispatch)
        action = self.recovery_required(dispatch, inspection, lease, state)
        action["handoffErrors"] = error.details or [{"code": error.code, "message": str(error)}]
        action["nextStep"] = (
            "Resolve the recorded clarification state or lifecycle inconsistency, then run --next again; "
            "do not dispatch another expert for this attempt."
        )
        return action

    def is_clarify_dispatch(self, dispatch: Any) -> bool:
        """Whether a dispatch record belongs to the clarification interaction."""

        return isinstance(dispatch, dict) and dispatch.get("stage") == CLARIFY_STAGE

    def clarify_round_drift(self, state: dict[str, Any], dispatch: dict[str, Any]) -> str | None:
        """Report a clarify dispatch that is not the round the state is actually on.

        Every legitimate path keeps the dispatch at ``clarifyRounds + 1``: init
        records round one, and record_clarify advances it in the same save that
        counts the answered round. A dispatch that disagrees with the recorded
        rounds was not produced by the workflow, so guessing which of the two is
        right would either re-ask an answered round or skip an unanswered one.
        """

        expected = int(state["requirement"].get("clarifyRounds", 0)) + 1
        attempt = dispatch.get("attempt")
        if attempt == expected:
            return None
        return (
            f"The clarify dispatch is round {attempt}, but the recorded clarification rounds "
            f"require round {expected}. Repair the dispatch to the round the state is on before "
            "dispatching, recording or completing clarification."
        )

    def clarify_dispatch_action(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        lease: dict[str, Any] | None,
        base: dict[str, Any],
    ) -> dict[str, Any]:
        """Route the current clarification round over the shared dispatch facts.

        The round reuses the same execution observation as a development stage:
        only a verified exit consumes its handoff, and only a generation with no
        start record of its own is a first dispatch.
        """

        try:
            self.validate_clarify_state_consistency(state, dispatch)
        except WorkflowError as exc:
            return self.clarify_recovery_action(state, dispatch, lease, base, exc)

        round_no = int(dispatch.get("attempt", 1))
        inspection = self.execution_inspection(state, dispatch)
        request, handoff_errors = self.read_clarify_handoff(state, round_no)

        if inspection["expert"] == "alive":
            return self.wait_action(
                dispatch,
                inspection,
                base,
                "The host reports this clarification execution as still running; "
                "never write the same round concurrently.",
            )

        if not self.execution_may_be_alive(state, dispatch):
            if request is not None and not handoff_errors and self.clarify_scene_is_closed(
                state, dispatch, inspection, lease
            ):
                # The round's handoff is complete and the recorded scene says the
                # execution that wrote it is gone, so it is consumed as it is:
                # no new expert has to repeat the file.
                return self.clarify_handoff_action(state, dispatch, request, lease)
            if inspection["expert"] == "pending" and self.clarify_redispatch_authorized(
                state, dispatch, lease
            ):
                # Nothing usable is on disk for this round: dispatch the requirement
                # expert for the same attempt, or let the main agent repair a file it
                # can determine exactly.
                return self.redispatch_action(state, dispatch, inspection)

        result = self.recovery_required(dispatch, inspection, lease, state)
        if request is not None and not handoff_errors:
            result["handoffReady"] = True
            result["nextStep"] = (
                "The round handoff is complete and valid, but a recorded fact still permits the "
                "execution that wrote it to be running. Verify the host state; once exit is "
                "confirmed, take over and complete the round without a second expert."
            )
        result["handoffErrors"] = handoff_errors
        return result

    def dispatch_summary(
        self, *, state: dict[str, Any] | None, dispatch: dict[str, Any], lease: dict[str, Any] | None
    ) -> dict[str, Any]:
        status = (lease or {}).get("status", "missing") if isinstance(lease, dict) else "missing"
        # These facts answer different questions and are reported side by side so
        # none of them is read as the conclusion on its own: the workflow status
        # says where the round overall stands, the stage status says whether this
        # stage may still be worked on, the recorded execution state says what the
        # host was last told, the lease says who holds the launch, and the attempt
        # plus generation say which round and which execution is being discussed.
        stage_name = dispatch.get("stage") or (state or {}).get("currentStage")
        stage_state = ((state or {}).get("stages") or {}).get(stage_name) or {}
        base: dict[str, Any] = {
            "stage": dispatch.get("stage"),
            "sliceId": dispatch.get("sliceId"),
            "agent": dispatch.get("agent"),
            "attempt": dispatch.get("attempt"),
            "resultFile": dispatch.get("resultFile"),
            "generation": int(dispatch.get("executionGeneration", 1)),
            "leaseStatus": status,
            "leaseAgentId": (lease or {}).get("agentId") if isinstance(lease, dict) else None,
            "workflowStatus": (state or {}).get("status"),
            "stageStatus": stage_state.get("status"),
            "dispatchExecutionState": dispatch.get("executionState"),
            "foreground": True,
        }
        for field in ("evidenceFile", "verificationProfileFile", "reportFile", "reviewScope", "reworkInputs"):
            if field in dispatch:
                base[field] = dispatch[field]
        if dispatch.get("stage") == "SlicePlanning":
            base.update({key: value for key, value in dispatch.items() if key not in base})
            # Never dump whole hash tables into the compact CLI output.
            for noisy in ("verificationPlan", "sourceBaseline"):
                base.pop(noisy, None)
        if dispatch.get("stage") == "QualityGate":
            # The full plan carries a source hash table; only its summary is useful here.
            selection = dispatch.get("verificationPlan") or {}
            base["verificationPlan"] = {"checks": [c.get("name") for c in selection.get("checks", [])],
                                        "scope": selection.get("scope")}
        if lease and lease.get("supersededResultFile"):
            base["previousResultFile"] = lease["supersededResultFile"]
        return base

    def quality_handoff_continuation(
        self, state: dict[str, Any], dispatch: dict[str, Any], inspection: dict[str, Any]
    ) -> dict[str, Any]:
        """Describe remaining work; a terminal bundle never proves review passed."""
        if dispatch.get("stage") != "QualityGate" or inspection.get("runner") == "running" or inspection.get("checkProcess") == "running":
            return {}
        try:
            bundle = json.loads(self.resolve_project_path(dispatch["evidenceFile"], must_exist=True).read_text(encoding="utf-8"))
        except (KeyError, WorkflowError, OSError, ValueError):
            return {}
        if not isinstance(bundle, dict) or any(bundle.get(k) != v for k, v in {
            "workflowId": state["workflowId"], "requirementHash": state["requirement"]["hash"],
            "stage": "QualityGate", "attempt": dispatch["attempt"],
        }.items()) or bundle.get("executionState") not in {"completed", "error"}:
            return {}
        return {"handoffOnly": True, "describeCommand": "node workflow/runner/run-system-verification.mjs --describe-result",
                "runnerHint": "Reuse this attempt's terminal machine bundle; do not start verification again. Read any existing review report, complete only the missing review, then write reportFile and resultFile. Machine failure/skipped checks remain failures; missing review is never passed. If unable to finish, hand back the exact remaining review and error instead of returning without a handoff."}

    def recovery_required(
        self,
        dispatch: dict[str, Any],
        inspection: dict[str, Any],
        lease: dict[str, Any] | None,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base = self.dispatch_summary(state=state, dispatch=dispatch, lease=lease)
        diagnostics = list(inspection["diagnostics"])
        bound_agent_id = (lease or {}).get("agentId") if isinstance(lease, dict) else None
        if bound_agent_id:
            diagnostics.append(
                f"agent_id={bound_agent_id} is still bound to this dispatch; a new executor for the same "
                "attempt requires an explicit takeover."
            )
        if base["leaseStatus"] == "awaiting_resume":
            diagnostics.append(
                "The lease is awaiting_resume: the recorded handoff is unusable and this generation holds no "
                "claimable launch. Stop dispatching this task and recover the same attempt explicitly."
            )
        eligibility = (
            self.dispatch_launch_eligibility(state, dispatch, lease) if state is not None else None
        )
        if eligibility is not None and not eligibility["allowed"]:
            diagnostics.append(
                f"A new expert cannot be launched here because {eligibility['detail']}"
            )
        return {
            "action": "recovery_required",
            **base,
            **(self.quality_handoff_continuation(state, dispatch, inspection) if state else {}),
            "boundAgentId": bound_agent_id,
            "launchBlockedBy": None if eligibility is None or eligibility["allowed"] else eligibility["reason"],
            "dispatchEligibility": eligibility,
            "execution": {
                "expert": inspection["expert"],
                "runner": inspection["runner"],
                "checkProcess": inspection["checkProcess"],
                "startRecords": inspection.get("startRecords", []),
            },
            "diagnostics": diagnostics,
            "nextStep": (
                "Verify the real host state of this execution; when exit is confirmed run takeover, "
                "otherwise keep the scene and report exactly which fact is missing. Dispatch no further "
                "expert for this task until an action says a launch is available."
            ),
            "inspectCommand": "python workflow/core/workflow-recovery.py --inspect --json",
            **(
                {"takeoverCommand": command}
                if (command := self.takeover_command(dispatch, inspection)) is not None
                else {}
            ),
            "foreground": True,
        }

    def lease_matches_commit(self, lease: dict[str, Any] | None, receipt: dict[str, Any]) -> bool:
        if not isinstance(lease, dict):
            return False
        return (
            lease.get("status") == "consumed"
            and lease.get("workflowId") == receipt.get("workflowId")
            and lease.get("resultFile") == receipt.get("resultFile")
        )

    def active_dispatch_action(self, state: dict[str, Any]) -> dict[str, Any]:
        """Translate the active lease into the main agent's single next action."""

        # Load the hook-owned runtime through runtime_module so the hooks directory is
        # on sys.path no matter which entry point reached this method first.
        runtime = self.runtime_module()

        dispatch = state["activeDispatch"]
        runtime_available, lease = read_current_dispatch_lease(self.project_root, state)
        if not runtime_available:
            lease = None
        base = self.dispatch_summary(state=state, dispatch=dispatch, lease=lease)

        if dispatch.get("stage") == CLARIFY_STAGE:
            # Clarification owns a real dispatch, but its handoff is not a stage
            # result: it is routed here so it can never reach the stage commit path.
            return self.clarify_dispatch_action(state, dispatch, lease, base)

        receipt = self.find_commit_receipt(state, dispatch)
        if receipt is not None:
            if self.lease_matches_commit(lease, receipt):
                return {"action": "already_committed", **base, "receipt": receipt}
            return {
                "action": "reconcile_lease",
                **base,
                "receipt": receipt,
                "reason": "state already committed this result but the lease is not reconciled; only the lease is rewritten.",
                "reconcileCommand": (
                    "python workflow/core/"
                    "workflow-coordinator.py --reconcile-lease --json"
                ),
            }

        planning_proposal = None
        if dispatch.get("stage") == "SlicePlanning":
            # SlicePlanning writes an incremental plan candidate, not the stage
            # result.  Resolve that candidate before the generic result-file
            # check; otherwise a valid ready draft looks like a missing handoff
            # until --finalize-planning has already run.
            planning_proposal = self.planning_candidate(state, lease)
            finalize = self.planning_finalize_action(
                state, dispatch, lease, proposal=planning_proposal
            )
            if finalize is not None:
                return finalize

        # A complete valid handoff wins over every execution-state guess. The
        # validity check is read-only identity validation, and each commit path
        # re-validates the same file before it mutates state, so consulting it
        # first is safe even while a lease still looks running: consuming a
        # commit reconciles its lease afterwards. This is what makes hosts
        # without Stop/Return callbacks converge - the completion command is
        # always reachable, whatever the host recorded about the execution.
        valid, errors = self.handoff_validity(state, dispatch)
        if planning_proposal is not None:
            # resultFile is coordinator-produced and normally does not exist
            # during planning.  Keep the real candidate diagnostics instead of
            # reporting that implementation detail as the expert's error.
            errors = planning_proposal.get("errors", [])
        if valid:
            if dispatch.get("sliceId"):
                return {"action": "commit_slice", **base,
                        "validateCommand": (
                            "python workflow/core/workflow-coordinator.py "
                            f"--validate-slice-result {dispatch['sliceId']} {dispatch['resultFile']} --json"),
                        "commitCommand": (
                            "python workflow/core/workflow-coordinator.py "
                            f"--commit-slice {dispatch['sliceId']} {dispatch['resultFile']} --json")}
            return {"action": "commit_result", **base,
                    "validateCommand": (
                        "python workflow/core/workflow-coordinator.py "
                        f"--validate-result {dispatch['stage']} {dispatch['resultFile']} --json"),
                    "commitCommand": (
                        "python workflow/core/workflow-coordinator.py "
                        f"--commit-result {dispatch['stage']} {dispatch['resultFile']} --json")}

        inspection = self.execution_inspection(state, dispatch)
        status = base["leaseStatus"]

        if inspection["expert"] == "alive":
            return self.wait_action(
                dispatch,
                inspection,
                base,
                "The host reports this execution as still running; never write the same task concurrently.",
            )

        if status != "awaiting_resume" and isinstance(lease, dict) and runtime.retry_is_exhausted(
            self.project_root, state, lease
        ):
            return self.main_recovery_required_action(state, dispatch, lease)

        if inspection["expert"] == "pending":
            # A recorded host state of "pending" is the snapshot taken when the
            # execution was authorized. It may only authorize the launch the
            # current generation can really claim: once this generation has a start
            # record, a bound executor, or a lease belonging to another generation,
            # that snapshot no longer authorizes a second launch.
            eligibility = self.dispatch_launch_eligibility(state, dispatch, lease)
            if eligibility["allowed"]:
                return self.redispatch_action(state, dispatch, inspection)

        finalize = self.planning_finalize_action(state, dispatch, lease)
        if finalize is not None:
            return finalize

        if inspection["expert"] == "self" and dispatch.get("stage") == "SliceExecution":
            return {
                "action": "execute_slice",
                **base,
                "executor": "main-agent",
                "handoffErrors": errors,
                "contextFile": dispatch.get("contextFile"),
                "coreFlowIds": dispatch.get("coreFlowIds", []),
                "rebeginCommand": (
                    "python workflow/core/workflow-coordinator.py "
                    f"--begin-slice {dispatch.get('sliceId')} --executor main-agent --json"
                ),
                "foreground": True,
            }

        if status == "awaiting_resume":
            # Assembling the planning candidate is normal delivery, not an exception
            # repair: it is offered as the ``finalize_planning`` action above. Only its
            # diagnostics survive here so a not-ready draft still explains itself.
            planning = planning_proposal or self.planning_candidate(state, lease)
            environment = self.environment_repair_plan(state, lease)
            # Only a planning dispatch can produce planning diagnostics; for any
            # other stage the candidate builder correctly reports "no planning
            # dispatch", which is not a repair item here.
            planning_errors = planning.get("errors", []) if dispatch.get("stage") == "SlicePlanning" else []
            if environment.get("repairable"):
                return {"action": "repair_required", **base, **environment}
            repair = self.result_repair_plan(state, lease)
            if repair.get("repairable"):
                return {"action": "repair_required", **base, **{key: value for key, value in repair.items() if not key.startswith("_")}}
            if runtime.retry_is_exhausted(self.project_root, state, lease):
                return self.main_recovery_required_action(state, dispatch, lease, base=base)
            if dispatch.get("stage") == "QualityGate" and inspection.get("runner") == "running" and (
                self.dispatch_launch_eligibility(state, dispatch, lease)["allowed"]
            ):
                # The recorded runner outlives its expert. This attempt owns that
                # verification, so a new expert continues the review and waits for
                # it: the runner is never stopped and the plan never changes. This
                # is only offered once the current generation really holds a
                # claimable launch, which a finished takeover prepares.
                return {
                    "action": "resume_quality_gate",
                    **base,
                    "executor": "expert",
                    "runnerHint": (
                        "The recorded runner is still alive. Dispatch a new quality expert for this same "
                        "attempt: continue the static review and query or wait for that runner. Never start "
                        "a second runner and never change verificationPlan."
                    ),
                    "repairDiagnostics": (
                        planning_errors + environment.get("errors", []) + repair.get("errors", [])
                    ),
                    "foreground": True,
                }
            # ``awaiting_resume`` is a pending recovery, never a ready launch. A
            # half-written handoff is repaired in place; a new executor for the
            # same attempt is authorized by an explicit takeover, which prepares
            # the launch record the next action then consumes.
            result = self.recovery_required(dispatch, inspection, lease, state)
            result["handoffErrors"] = errors
            result["repairDiagnostics"] = (
                planning_errors + environment.get("errors", []) + repair.get("errors", [])
            )
            result["dispatchEligibility"] = self.dispatch_launch_eligibility(state, dispatch, lease)
            if dispatch.get("stage") == "QualityGate" and inspection.get("runner") == "running":
                result["runnerAlive"] = True
                result["nextStep"] = (
                    "The recorded runner is still alive and must never be restarted. Confirm the old "
                    "quality expert exited, then take this attempt over: the new expert continues the "
                    "static review and waits for that same runner."
                )
            return result

        # The expert is gone (or this is main-agent self execution) and the handoff
        # is not usable: authorize a new execution explicitly, never wait forever.
        result = self.recovery_required(dispatch, inspection, lease, state)
        result["handoffErrors"] = errors
        return result

    def main_recovery_required_action(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        lease: dict[str, Any],
        *,
        base: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return the single escape hatch once recovery has made no progress."""

        summary = base or self.dispatch_summary(state=state, dispatch=dispatch, lease=lease)
        execution_failures = int(lease.get("executionFailureResumeCount", 0)) >= 3
        return {
            "action": "main_recovery_required",
            **summary,
            "reason": (
                "Repeated execution interruptions or launch failures; no task failure is inferred."
                if execution_failures
                else "Repeated identical handoff failure without progress."
            ),
            "retryCategory": "execution_failure" if execution_failures else "invalid_handoff",
            "recoveryCommand": (
                "python workflow/core/workflow-coordinator.py "
                "--retry-dispatch --reason 'diagnosis and repair' --json"
            ),
            "diagnosticCommand": (
                "python workflow/core/workflow-coordinator.py "
                "--diagnose --json"
            ),
            "foreground": False,
        }

    def planning_finalize_action(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        lease: dict[str, Any] | None,
        *,
        proposal: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Offer the single explicit planning publication when it can really succeed.

        The planning expert only writes the incremental ``planChangesFile`` draft and
        runs ``--check-plan``; publishing the assembled plan belongs to the main
        agent's ``--finalize-planning`` call. The action is offered only once the
        expert exit is confirmed and the candidate is valid and declared ready, so a
        half-written, missing or not-ready draft can never be published.
        """

        check = self.planning_publication_check(state, dispatch, lease, proposal=proposal)
        if not check["eligible"]:
            return None
        # Once publication has already produced the coordinator-owned stage
        # result, the normal result decision must win.  Otherwise the planning
        # candidate would keep returning finalize_planning and hide the commit
        # action on every replay.
        result_file = dispatch.get("resultFile")
        if isinstance(result_file, str):
            try:
                published, _ = self.handoff_validity(state, dispatch)
            except (OSError, ValueError, TypeError, KeyError):
                published = False
            if published:
                return None
        proposal = check["proposal"]
        return {
            "action": "finalize_planning",
            **self.dispatch_summary(state=state, dispatch=dispatch, lease=lease),
            "candidate": {key: value for key, value in proposal.items() if not key.startswith("_")},
            "finalizeCommand": proposal["finalizeCommand"],
            "foreground": True,
        }

    def planning_publication_check(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        lease: dict[str, Any] | None,
        *,
        proposal: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Share the execution and content prerequisites for planning publication.

        An unclaimed ``launching`` lease authorizes a new expert; it does not
        prove that an expert returned. A takeover that consumes a ready draft
        records a stopped lease before this check is used again.
        """

        if dispatch.get("stage") != "SlicePlanning":
            return {"eligible": False, "proposal": proposal or {}}
        receipt = self.find_commit_receipt(state, dispatch)
        if receipt is not None:
            return {
                "eligible": False,
                "proposal": proposal or {},
                "receipt": receipt,
                "code": "ALREADY_COMMITTED",
                "message": "This planning result is already committed; reconcile the lease and continue.",
            }
        if lease is None:
            return {
                "eligible": False,
                "proposal": proposal or {},
                "code": "DISPATCH_ACTIVE",
                "message": "Planning publication requires an active dispatch lease.",
            }
        expected_generation = int(dispatch.get("executionGeneration", 1))
        if int(lease.get("generation", 0)) != expected_generation:
            return {
                "eligible": False,
                "proposal": proposal or {},
                "code": "DISPATCH_ACTIVE",
                "message": (
                    f"Planning publication requires active generation {expected_generation}; "
                    f"the lease records generation {lease.get('generation')}."
                ),
            }
        status = lease.get("status")
        if status not in {"awaiting_resume", "stopped", "result_ready"}:
            return {
                "eligible": False,
                "proposal": proposal or {},
                "code": "DISPATCH_ACTIVE",
                "message": (
                    "Planning publication requires the expert to return first; "
                    f"the launch lease is still {status}."
                ),
            }
        if status != "result_ready" and self.execution_may_be_alive(state, dispatch):
            return {
                "eligible": False,
                "proposal": proposal or {},
                "code": "DISPATCH_ACTIVE",
                "message": "Planning publication requires confirmed expert exit.",
            }
        candidate = proposal if proposal is not None else self.planning_candidate(state, lease)
        if not candidate.get("valid") or not candidate.get("repairable"):
            return {
                "eligible": False,
                "proposal": candidate,
                "code": "FINALIZE_INVALID",
                "message": "Plan changes are not ready to publish; run --check-plan and fix the draft.",
            }
        return {"eligible": True, "proposal": candidate}

    def redispatch_action(
        self, state: dict[str, Any], dispatch: dict[str, Any], inspection: dict[str, Any]
    ) -> dict[str, Any]:
        """Describe how the main agent launches an already authorized execution.

        No new attempt and no new dispatch is created here: the active dispatch
        already carries the authority, and the runtime lease was prepared by the
        explicit takeover CLI or by the launch observer.
        """

        # The launch record is read from disk rather than assumed: this action is
        # offered both before any launch and right after a takeover prepared one,
        # and reporting a fixed "missing" would tell the main agent to bind or take
        # over an execution it already holds.
        runtime_available, lease = read_current_dispatch_lease(self.project_root, state)
        if not runtime_available:
            lease = None
        base = self.dispatch_summary(state=state, dispatch=dispatch, lease=lease)
        if dispatch.get("stage") == CLARIFY_STAGE:
            # The round is already authorized: launching it means dispatching the
            # requirement expert for this attempt, with no new round and no new
            # dispatch identity.
            return {
                "action": "clarify",
                **base,
                "agent": REQUIREMENT_AGENT,
                "round": int(dispatch.get("attempt", 1)),
                "clarifyRounds": state["requirement"].get("clarifyRounds", 0),
                "planDir": state["planDir"],
                "executor": "expert",
                "foreground": True,
            }
        if dispatch.get("agent") == "main-agent" and dispatch.get("stage") == "SliceExecution":
            return {
                "action": "execute_slice",
                **base,
                "executor": "main-agent",
                "contextFile": dispatch.get("contextFile"),
                "coreFlowIds": dispatch.get("coreFlowIds", []),
                "requirement": "The active dispatch already authorizes this self-execution; do not re-begin the Slice.",
                "foreground": True,
            }
        continuation = self.quality_handoff_continuation(state, dispatch, inspection)
        if continuation:
            return {"action": "resume_quality_gate", **base, **continuation,
                    "executor": "expert", "foreground": True}
        if dispatch.get("stage") == "QualityGate" and inspection.get("runner") == "running":
            return {
                "action": "resume_quality_gate",
                **base,
                "executor": "expert",
                "runnerHint": (
                    "The recorded runner is still alive. Dispatch a new quality expert for this same "
                    "attempt: continue the static review and query or wait for that runner. Never start "
                    "a second runner and never change verificationPlan."
                ),
                "foreground": True,
            }
        return {"action": "redispatch_agent", **base, "executor": "expert", "foreground": True}

    def takeover_event_for(
        self, state: dict[str, Any], dispatch: dict[str, Any], generation: Any
    ) -> dict[str, Any] | None:
        """Return the persisted takeover record for this dispatch, if any."""

        identity = self.commit_identity(state, dispatch)
        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "dispatch.taken_over":
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict) or payload.get("identity") != identity:
                continue
            if generation is None or int(payload.get("generation", 0)) == int(generation):
                return payload
        return None

    def settle_applied_takeover(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        event: dict[str, Any],
        *,
        replay: bool,
    ) -> dict[str, Any] | None:
        """Finish a takeover whose atomic state save already happened.

        State is the authority and its save is the single commit point of a
        takeover, so a retry that arrives after that save must never increment
        the generation again: it only completes a lease write that was
        interrupted, at the generation the state already recorded. The old
        generation keeps no authority either way, because ownership is fenced by
        the generation recorded in state.

        ``replay`` reports the request as already applied even when the lease was
        written too; without it a matching lease means the caller is making a
        genuinely new takeover and the caller gets ``None`` to continue.
        """

        runtime = self.runtime_module()
        lease_path = runtime.lease_path_for(self.project_root, state, dispatch)
        if lease_path is None:
            raise WorkflowError("The active dispatch has no resolvable lease identity.", "LEASE_IDENTITY_INVALID")
        generation = int(event["generation"])
        reconciled = False
        with runtime.dispatch_operation_lock(lease_path):
            lease = runtime.read_lease_at(self.project_root, runtime.identity_of(state, dispatch)) or {}
            if int(lease.get("generation", 1)) != generation:
                self.reconcile_takeover_lease(state, dispatch, event, lease_path=lease_path, lease=lease)
                reconciled = True
            elif not replay:
                return None
        return {
            "action": "already_taken_over",
            "takenOver": True,
            "workflowId": state["workflowId"],
            "generation": generation,
            "leaseReconciled": reconciled,
            "event": event,
            "nextAction": self.active_dispatch_action(state),
        }

    def archive_partial_result(
        self, dispatch: dict[str, Any], generation: int
    ) -> str | None:
        """Copy a partial, not-yet-valid handoff aside before a new execution writes it.

        The original stays at its path until the takeover is durably saved, so a
        crash in between cannot lose the expert's work.
        """

        result_file = dispatch.get("resultFile")
        if not isinstance(result_file, str) or not result_file:
            return None
        try:
            path = self.resolve_project_path(result_file)
        except WorkflowError:
            return None
        if not path.is_file():
            return None
        archive = (
            path.parent
            / "superseded"
            / f"{path.stem}-generation-{generation}-partial{path.suffix}"
        )
        try:
            archive.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, archive)
        except OSError as exc:
            raise WorkflowError(
                f"Cannot preserve the previous partial result before takeover: {exc}",
                "TAKEOVER_ARCHIVE_FAILED",
            ) from exc
        return archive.relative_to(self.project_root).as_posix()

    def takeover_dispatch(
        self,
        *,
        expect_generation: int | None,
        session_id: str | None,
        execution_state: str | None,
        execution_note: str | None,
        executor: str | None,
        force: bool,
    ) -> dict[str, Any]:
        """Atomically transfer an active dispatch to a new execution authority.

        State is the authority: the new generation and, when the executor
        changes, the new executor are saved in one atomic write together with the
        ``dispatch.taken_over`` event. The runtime lease is reconciled afterwards
        from that event, so an interruption between the two writes can be healed
        by rerunning the same command.
        """

        if execution_state != "exited":
            raise WorkflowError(
                "Takeover requires --execution-state exited. An unverified or still running "
                "execution keeps its authority; confirm the real execution state first.",
                "TAKEOVER_STATE_UNVERIFIED",
            )
        if not isinstance(execution_note, str) or not execution_note.strip():
            raise WorkflowError(
                "Takeover requires --execution-note with the host query or termination evidence "
                "and the execution id it refers to.",
                "TAKEOVER_NOTE_REQUIRED",
            )
        if executor is not None and executor not in SLICE_EXECUTION_AGENTS:
            raise WorkflowError(f"Unsupported executor: {executor}", "TAKEOVER_EXECUTOR_INVALID")

        state = self.require_state()
        dispatch = state.get("activeDispatch")
        if (
            executor is not None
            and isinstance(dispatch, dict)
            and self.is_clarify_dispatch(dispatch)
            and executor != REQUIREMENT_AGENT
        ):
            # Only Slice dispatches may switch executor: the clarify invariant in
            # validate_state requires its dispatch to stay on the requirement
            # expert, so a switched clarify dispatch would make every later save
            # fail with STATE_INVALID and strand the round mid-recovery.
            raise WorkflowError(
                f"A clarification round is always executed by {REQUIREMENT_AGENT}; "
                f"--executor {executor} cannot take it over. The round's handoff is "
                "clarify-request.json: consume it with --complete-clarify (ready handoff) or "
                "--record-clarify (needs_clarification), or take the round over without "
                "--executor to launch the requirement expert again.",
                "TAKEOVER_EXECUTOR_INVALID",
            )
        if not isinstance(dispatch, dict):
            return {
                "action": "no_active_dispatch",
                "takenOver": False,
                "workflowId": state["workflowId"],
                "nextAction": self.next_action(),
            }
        generation = int(dispatch.get("executionGeneration", 1))
        applied = self.takeover_event_for(state, dispatch, generation)
        if expect_generation is not None and int(expect_generation) != generation:
            replay = self.takeover_event_for(state, dispatch, expect_generation)
            if replay is not None:
                return {
                    "action": "already_taken_over",
                    "takenOver": True,
                    "workflowId": state["workflowId"],
                    "generation": generation,
                    "event": replay,
                    "nextAction": self.active_dispatch_action(state),
                }
            if applied is not None and int(applied.get("previousGeneration", 0)) == int(expect_generation):
                # This very request already reached its commit point: the caller
                # retried the same command after an interruption, so the takeover
                # is replayed instead of conflicting or taking over twice.
                return self.settle_applied_takeover(state, dispatch, applied, replay=True)
            raise WorkflowError(
                f"--expect-generation {expect_generation} does not match the active generation {generation}; "
                "diagnose again instead of taking over another execution.",
                "TAKEOVER_GENERATION_CONFLICT",
            )

        # A committed result is never taken over: only the lease is reconciled.
        receipt = self.find_commit_receipt(state, dispatch)
        if receipt is not None:
            return {
                "action": "already_committed",
                "takenOver": False,
                "workflowId": state["workflowId"],
                "receipt": receipt,
                "nextAction": self.active_dispatch_action(state),
            }

        if applied is not None:
            # The state already carries a takeover for this generation. With a
            # lease that never caught up, the only work left is that lease write.
            settled = self.settle_applied_takeover(state, dispatch, applied, replay=False)
            if settled is not None:
                return settled

        inspection = self.execution_inspection(state, dispatch)
        if self.takeover_refused(dispatch, inspection):
            raise WorkflowError(
                "The host reports this execution as still running, and that report is recorded in "
                "state. Stop the execution that owns it and confirm the exit before taking this "
                "attempt over: no confirmation overrides the host's own report.",
                "TAKEOVER_EXECUTION_ALIVE",
            )
        if self.takeover_force_required(dispatch, inspection) and not force:
            raise WorkflowError(
                "This dispatch carries no exit proof to take it over on: "
                + (
                    "the host recorded this execution as still running and this generation's launch "
                    "record was never closed"
                    if inspection["expert"] == "alive"
                    else "no host execution state was recorded for it"
                )
                + ". Confirm the execution that owns it stopped, then retry with --force and that "
                "exit evidence; --force does not replace exit verification.",
                "TAKEOVER_EXECUTION_ALIVE"
                if inspection["expert"] == "alive"
                else "TAKEOVER_EXECUTION_UNKNOWN",
            )

        runtime_available, lease = read_current_dispatch_lease(self.project_root, state)
        if not runtime_available:
            lease = None
        planning_proposal = None
        if dispatch.get("stage") == "SlicePlanning":
            # A planning takeover must use the same candidate decision as
            # --next.  The stage result is coordinator-produced only after
            # publication, so checking resultFile here would turn a ready draft
            # into a false missing-handoff recovery.
            planning_proposal = self.planning_candidate(state, lease)
            finalize = self.planning_finalize_action(
                state, dispatch, lease, proposal=planning_proposal
            )
            if finalize is not None:
                return {
                    "action": "handoff_valid",
                    "takenOver": False,
                    "workflowId": state["workflowId"],
                    "generation": generation,
                    "nextAction": finalize,
                    "reason": (
                        "A valid ready SlicePlanning draft exists; publish it with the original "
                        "attempt instead of taking over and redispatching the planner."
                    ),
                }

        planning_handoff_consumed = bool(
            dispatch.get("stage") == "SlicePlanning"
            and isinstance(planning_proposal, dict)
            and planning_proposal.get("valid")
            and planning_proposal.get("repairable")
        )
        valid, errors = self.handoff_validity(state, dispatch)
        if planning_proposal is not None:
            errors = planning_proposal.get("errors", [])
        if valid and not self.is_clarify_dispatch(dispatch):
            return {
                "action": "handoff_valid",
                "takenOver": False,
                "workflowId": state["workflowId"],
                "generation": generation,
                "nextAction": self.active_dispatch_action(state),
                "reason": "A complete valid handoff exists; commit it with its original identity instead of taking over.",
            }

        runtime = self.runtime_module()
        lease_path = runtime.lease_path_for(self.project_root, state, dispatch)
        if lease_path is None:
            raise WorkflowError("The active dispatch has no resolvable lease identity.", "LEASE_IDENTITY_INVALID")
        with runtime.dispatch_operation_lock(lease_path):
            lease = runtime.read_lease_at(self.project_root, runtime.identity_of(state, dispatch)) or {}
            if runtime.retry_is_exhausted(self.project_root, state, lease):
                blocked = self.main_recovery_required_action(state, dispatch, lease)
                blocked.update(
                    {
                        "takenOver": False,
                        "workflowId": state["workflowId"],
                        "stage": dispatch.get("stage"),
                        "sliceId": dispatch.get("sliceId"),
                        "attempt": dispatch.get("attempt"),
                        "generation": generation,
                        "handoffErrors": errors,
                    }
                )
                return blocked
            previous_ids = list(dispatch.get("previousAgentIds") or [])
            old_agent_id = lease.get("agentId")
            if isinstance(old_agent_id, str) and old_agent_id and old_agent_id not in previous_ids:
                previous_ids.append(old_agent_id)
            new_executor = executor or dispatch.get("agent")
            previous_executor = dispatch.get("agent")
            new_generation = generation + 1
            retry_fingerprint = runtime.retry_fingerprint(self.project_root, state)
            # A valid clarification handoff is the round's real answer, so it stays
            # in place: only an unusable file is copied aside. Taking over a round
            # never changes its attempt or its file.
            archived = (
                None
                if self.is_clarify_dispatch(dispatch) and valid
                else self.archive_partial_result(dispatch, generation)
            )
            dispatch["previousAgentIds"] = previous_ids
            dispatch["executionGeneration"] = new_generation
            # A ready planning draft is the existing expert's handoff. This
            # takeover records the confirmed exit and prepares no new expert;
            # invalid or non-ready drafts still prepare a fresh launch.
            dispatch["executionState"] = "exited" if planning_handoff_consumed else "pending"
            if new_executor != previous_executor:
                dispatch["agent"] = new_executor
            event = {
                "identity": self.commit_identity(state, dispatch),
                "generation": new_generation,
                "previousGeneration": generation,
                "executor": new_executor,
                "previousExecutor": previous_executor,
                "previousAgentId": old_agent_id,
                "previousLeaseStatus": lease.get("status"),
                "previousResultFile": archived,
                "sessionId": session_id,
                "executionState": "exited",
                "planningHandoffConsumed": planning_handoff_consumed,
                "executionNote": redact_sensitive(execution_note),
                "handoffErrors": errors,
                "retryFingerprint": retry_fingerprint,
                "takenOverAt": now_iso(),
            }
            self.event(state, "dispatch.taken_over", event)
            # The atomic state save is the single point where the takeover takes effect.
            self.save_state(state)
            self.reconcile_takeover_lease(state, dispatch, event, lease_path=lease_path, lease=lease)

        action = (
            self.clarify_dispatch_action(
                state,
                dispatch,
                None,
                self.dispatch_summary(state=state, dispatch=dispatch, lease=None),
            )
            if self.is_clarify_dispatch(dispatch)
            # A confirmed exit is the whole point of taking a round over: the next
            # action either consumes the existing handoff or dispatches the same
            # round again, and it is never a second policy written here.
            # Re-run the shared stage decision after the takeover has prepared
            # the new generation.  In particular, SlicePlanning may now expose
            # finalize_planning for the existing ready draft; it must not be
            # routed through a planning-specific redispatch branch.
            else self.active_dispatch_action(state)
        )
        return {
            "action": action["action"],
            "takenOver": True,
            "workflowId": state["workflowId"],
            "stage": dispatch.get("stage"),
            "sliceId": dispatch.get("sliceId"),
            "attempt": dispatch.get("attempt"),
            "generation": new_generation,
            "executor": new_executor,
            "previousAgentId": old_agent_id,
            "leaseStatus": (
                "stopped"
                if new_executor == "main-agent" or planning_handoff_consumed
                else "launching"
            ),
            "handoffErrors": errors,
            "nextAction": action,
            "foreground": True,
        }

    def reconcile_takeover_lease(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        event: dict[str, Any],
        *,
        lease_path: Path,
        lease: dict[str, Any],
    ) -> None:
        """Rewrite the runtime lease at the generation the state already recorded.

        Idempotent: rerunning a takeover whose state save succeeded replays the
        same generation instead of incrementing again.
        """

        runtime = self.runtime_module()
        previous_ids = list(lease.get("previousAgentIds") or [])
        old_agent_id = event.get("previousAgentId")
        if isinstance(old_agent_id, str) and old_agent_id and old_agent_id not in previous_ids:
            previous_ids.append(old_agent_id)
        timestamp = now_iso()
        executor = event.get("executor")
        # Repeated takeovers of an unchanged, still-invalid handoff are counted
        # here, on the one step that actually resumes execution. --retry-dispatch
        # clears the counters when the main agent has changed the diagnosis.
        failed = bool(event.get("handoffErrors"))
        fingerprint = event.get("retryFingerprint") or runtime.retry_fingerprint(self.project_root, state)
        if failed:
            lease["executionFailureResumeCount"] = int(lease.get("executionFailureResumeCount", 0)) + 1
            lease["noProgressResumeCount"] = (
                int(lease.get("noProgressResumeCount", 0)) + 1
                if lease.get("retryFingerprint") == fingerprint
                else 1
            )
        else:
            lease["executionFailureResumeCount"] = 0
            lease["noProgressResumeCount"] = 0
        lease["retryFingerprint"] = fingerprint
        lease["resumeCount"] = int(lease.get("resumeCount", 0)) + 1
        lease.update(
            {
                **runtime.identity_of(state, dispatch),
                "generation": int(event["generation"]),
                "previousAgentIds": previous_ids,
                "agentId": None,
                "toolUseId": None,
                "sessionId": event.get("sessionId") or lease.get("sessionId"),
                "status": (
                    "stopped"
                    if executor == "main-agent" or event.get("planningHandoffConsumed")
                    else "launching"
                ),
                "returnOutcome": "taken_over",
                "startedAt": None,
                "firstToolAt": None,
                "takenOverAt": timestamp,
                "lastHeartbeatAt": timestamp,
                "takeoverNote": event.get("executionNote"),
                # The next launcher must claim this prepared generation before
                # any Start callback can bind it.  A normal claim writes a
                # non-null launchClaimedAt and cannot be replaced by a rival.
                "launchClaimedAt": None,
            }
        )
        if event.get("previousResultFile"):
            lease["supersededResultFile"] = event["previousResultFile"]
        runtime.write_dispatch_lease(lease_path, lease)

    def bind_execution(
        self, agent_id: str, *, expect_generation: int | None, session_id: str | None
    ) -> dict[str, Any]:
        """Record the host-returned execution identity without touching generation.

        Binding only reports which real instance this generation's launch
        produced. It never grants an old execution new authority: a closed or
        pending lease, an identity a takeover already fenced, a second identity
        for an occupied generation, and a lease whose generation disagrees with
        the state are all refused. A main agent that really needs a different
        executor takes the dispatch over instead.
        """

        if not isinstance(agent_id, str) or not agent_id.strip():
            raise WorkflowError("--bind-agent requires an agent id.", "BIND_AGENT_INVALID")
        state = self.require_state()
        dispatch = state.get("activeDispatch")
        if not isinstance(dispatch, dict):
            raise WorkflowError("There is no active dispatch to bind.", "DISPATCH_MISSING")
        generation = int(dispatch.get("executionGeneration", 1))
        if expect_generation is not None and int(expect_generation) != generation:
            raise WorkflowError(
                f"--expect-generation {expect_generation} does not match the active generation {generation}.",
                "BIND_GENERATION_CONFLICT",
            )
        if dispatch.get("agent") == "main-agent":
            raise WorkflowError("A main-agent dispatch has no expert identity to bind.", "BIND_AGENT_INVALID")
        runtime = self.runtime_module()
        lease_path = runtime.lease_path_for(self.project_root, state, dispatch)
        if lease_path is None:
            raise WorkflowError("The active dispatch has no resolvable lease identity.", "LEASE_IDENTITY_INVALID")
        identity = runtime.identity_of(state, dispatch)
        with runtime.dispatch_operation_lock(lease_path):
            lease = runtime.read_lease_at(self.project_root, identity)
            self.refuse_fenced_bind(state, dispatch, lease, agent_id)
            if lease is None:
                # No observer lease at all: the state's own dispatch records are
                # the only authority, and they still decide whether this identity
                # may own the generation.
                if self.find_commit_receipt(state, dispatch) is not None:
                    raise WorkflowError(
                        "State already committed this dispatch; a missing lease is not a licence to bind "
                        "a new execution onto it. Run --next and reconcile the lease instead.",
                        "BIND_LEASE_CLOSED",
                    )
                recorded = self.state_bind_for(state, dispatch, generation)
                if recorded is not None:
                    if recorded.get("agentId") != agent_id:
                        raise WorkflowError(
                            f"State already records generation {generation} bound to "
                            f"agent_id={recorded.get('agentId')}; a missing lease is not a licence to "
                            "replace that execution. Verify it and take the dispatch over instead.",
                            "BIND_AGENT_OCCUPIED",
                        )
                    return self.settled_bind(state, dispatch, agent_id, generation, session_id)
            else:
                existing = lease.get("agentId")
                if existing == agent_id and lease.get("status") == "running":
                    # Binding the instance that already owns this generation is a
                    # no-op, not a second business event. It is checked before the
                    # general refusal because "running" is exactly the status a
                    # repeated bind leaves behind.
                    return self.settled_bind(state, dispatch, agent_id, generation, session_id)
                self.refuse_unbindable_lease(lease, generation, agent_id)
                timestamp = now_iso()
                lease.update(
                    {
                        **identity,
                        "generation": generation,
                        "agentId": agent_id,
                        "status": "running",
                        "sessionId": session_id or lease.get("sessionId"),
                        "startedAt": lease.get("startedAt") or timestamp,
                        "firstToolAt": lease.get("firstToolAt"),
                        "boundAt": timestamp,
                        "lastHeartbeatAt": timestamp,
                    }
                )
                runtime.write_dispatch_lease(lease_path, lease)
        if lease is None:
            timestamp = now_iso()
            runtime.write_dispatch_lease(
                lease_path,
                {
                    **identity,
                    "generation": generation,
                    "agentId": agent_id,
                    "toolUseId": None,
                    "sessionId": session_id,
                    "status": "running",
                    "startedAt": timestamp,
                    "firstToolAt": None,
                    "boundAt": timestamp,
                    "lastHeartbeatAt": timestamp,
                    "claimedAt": timestamp,
                    "note": "bound explicitly without an observer lease",
                },
            )
        self.event(
            state,
            "dispatch.bound",
            {
                "identity": self.commit_identity(state, dispatch),
                "stage": dispatch.get("stage"),
                "sliceId": dispatch.get("sliceId"),
                "attempt": dispatch.get("attempt"),
                "generation": generation,
                "agentId": agent_id,
                "sessionId": session_id,
            },
        )
        self.save_state(state)
        return {
            "action": "bound",
            "workflowId": state["workflowId"],
            "stage": dispatch.get("stage"),
            "sliceId": dispatch.get("sliceId"),
            "attempt": dispatch.get("attempt"),
            "generation": generation,
            "agentId": agent_id,
            "leaseStatus": "running",
        }

    def state_bind_for(
        self, state: dict[str, Any], dispatch: dict[str, Any], generation: int
    ) -> dict[str, Any] | None:
        """Return the state-recorded bind of exactly this generation, if any."""

        identity = self.commit_identity(state, dispatch)
        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "dispatch.bound":
                continue
            payload = entry.get("payload")
            if (
                isinstance(payload, dict)
                and payload.get("identity") == identity
                and int(payload.get("generation", 0)) == generation
            ):
                return payload
        return None

    def refuse_fenced_bind(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        lease: dict[str, Any] | None,
        agent_id: str,
    ) -> None:
        """Reject an identity any record already fenced for this dispatch.

        Both sides are checked because an interrupted takeover can leave the
        fence in only one of them.
        """

        fenced = {item for item in (dispatch.get("previousAgentIds") or []) if isinstance(item, str)}
        if isinstance(lease, dict):
            fenced.update(item for item in (lease.get("previousAgentIds") or []) if isinstance(item, str))
        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "dispatch.taken_over":
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict) or payload.get("identity") != self.commit_identity(state, dispatch):
                continue
            if isinstance(payload.get("previousAgentId"), str):
                fenced.add(payload["previousAgentId"])
            break
        if agent_id in fenced:
            raise WorkflowError(
                "That agent id was already fenced for this dispatch; it cannot own the current generation. "
                "Take the dispatch over instead of re-binding the old instance.",
                "BIND_AGENT_FENCED",
            )

    def refuse_unbindable_lease(self, lease: dict[str, Any], generation: int, agent_id: str) -> None:
        """Refuse a bind that would revive a closed execution or overwrite a live one."""

        lease_generation = int(lease.get("generation", 1))
        if lease_generation != generation:
            raise WorkflowError(
                f"The launch lease records generation {lease_generation} while the state records "
                f"{generation}. An interrupted takeover is reconciled by replaying it, never by binding "
                "across generations.",
                "BIND_GENERATION_CONFLICT",
            )
        existing = lease.get("agentId")
        if existing and existing != agent_id:
            raise WorkflowError(
                f"An active executor is already bound ({existing}); never overwrite it. Verify that "
                "execution and take this dispatch over instead.",
                "BIND_AGENT_OCCUPIED",
            )
        status = lease.get("status")
        if status in {"stopped", "result_ready", "awaiting_resume", "consumed"}:
            raise WorkflowError(
                f"Lease status {status} is a closed or pending recovery, not a launchable authorization; "
                "binding never revives it, even for the same agent id. Inspect the scene and take this "
                "attempt over instead.",
                "BIND_LEASE_CLOSED",
            )
        if status not in {"launching", "resuming"}:
            raise WorkflowError(
                f"Lease status {status or 'invalid'} cannot accept a bind; inspect the scene before binding.",
                "BIND_LEASE_CLOSED",
            )

    def settled_bind(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        agent_id: str,
        generation: int,
        session_id: str | None,
    ) -> dict[str, Any]:
        """Report an identity this generation already records, without rewriting it."""

        return {
            "action": "bound",
            "alreadyBound": True,
            "workflowId": state["workflowId"],
            "stage": dispatch.get("stage"),
            "sliceId": dispatch.get("sliceId"),
            "attempt": dispatch.get("attempt"),
            "generation": generation,
            "agentId": agent_id,
            "sessionId": session_id,
            "leaseStatus": "running",
            "reason": "This generation already records this execution identity; nothing was rewritten.",
        }

    def runtime_module(self):
        hooks_dir = Path(__file__).resolve().parent
        if str(hooks_dir) not in sys.path:
            sys.path.insert(0, str(hooks_dir))
        import workflow_runtime

        return workflow_runtime

    def next_action_stages(self, state: dict[str, Any]) -> dict[str, Any]:
        """Route the main agent when the requirement is ready and nothing is dispatched.

        Nothing is launchable from here. An expert may only be started for an
        execution the state has already authorized, and that authorization is
        written by the ``begin`` command this action returns: before it runs there
        is no dispatch to launch, bind, inspect or take over, and every workflow
        expert is fenced. Returning a launch here would tell the main agent to
        start an expert whose tools would then all be refused.
        """

        stage = state.get("currentStage")
        if stage == "SliceExecution":
            ready = []
            for index, (slice_id, slice_state) in enumerate(state["slices"].items()):
                if slice_state.get("status") != "ready":
                    continue
                blockers = slice_state.get("blockedBy") or []
                if all(state["slices"].get(blocker, {}).get("status") == "passed" for blocker in blockers):
                    ready.append((PRIORITY_ORDER.get(slice_state.get("priority"), 99), index, slice_id))
            if ready:
                _, _, slice_id = min(ready)
                slice_state = state["slices"][slice_id]
                return self.prepare_dispatch_action(
                    state,
                    stage="SliceExecution",
                    agent=AGENTS["SliceExecution"],
                    attempt=int(slice_state.get("attempts", 0)) + 1,
                    slice_id=slice_id,
                    begin_command=(
                        "python workflow/core/workflow-coordinator.py "
                        f"--begin-slice {slice_id} --json"
                    ),
                )
            incomplete = [key for key, value in state["slices"].items() if value.get("status") != "passed"]
            if incomplete:
                raise WorkflowError(
                    "No vertical slice is ready; unresolved blockers: " + ", ".join(incomplete),
                    "SLICE_DEPENDENCY_BLOCKED",
                )
            # Known write point removed: `--next` is read-only routing. The
            # SliceExecution -> QualityGate promotion lives in begin_stage now;
            # all slices passed only reaches here, never any other state.
            precheck = self.external_condition_recheck_action(state)
            if precheck is not None:
                precheck["stage"] = "QualityGate"
                return precheck
            return self.prepare_dispatch_action(
                state,
                stage="QualityGate",
                agent=AGENTS["QualityGate"],
                attempt=int(state["stages"]["QualityGate"]["attempts"]) + 1,
                slice_id=None,
                begin_command=(
                    "python workflow/core/workflow-coordinator.py "
                    "--begin-stage QualityGate --json"
                ),
            )
        if not stage:
            if all(state["stages"][name]["status"] == "passed" for name in STAGES):
                self.finalize_workflow(state)
                self.save_state(state)
                return {"action": "completed", "stage": "QualityGate"}
            raise WorkflowError("Ready v4 workflow has no current stage.", "STATE_INVALID")
        stage_state = state["stages"][stage]
        if stage_state["status"] != "ready":
            raise WorkflowError(f"Current stage {stage} is not ready.", "STAGE_NOT_READY")
        if stage == "QualityGate":
            precheck = self.external_condition_recheck_action(state)
            if precheck is not None:
                # Final verification must not be dispatched on top of an external
                # condition nobody rechecked: the gate would be asked to certify a
                # workspace whose outside dependency may still be missing.
                return precheck
        return self.prepare_dispatch_action(
            state,
            stage=stage,
            agent=AGENTS[stage],
            attempt=int(stage_state["attempts"]) + 1,
            slice_id=None,
            begin_command=(
                "python workflow/core/workflow-coordinator.py "
                f"--begin-stage {stage} --json"
            ),
        )

    def prepare_dispatch_action(
        self,
        state: dict[str, Any],
        *,
        stage: str,
        agent: str,
        attempt: int,
        slice_id: str | None,
        begin_command: str,
    ) -> dict[str, Any]:
        """Describe the one command that authorizes an execution, not the launch.

        ``attempt`` is the value ``begin`` will really establish; it is reported so
        the main agent can read the round ahead, never so it can be passed to an
        expert. This action is read-only and establishes nothing.
        """

        return {
            "action": "prepare_dispatch",
            "stage": stage,
            "sliceId": slice_id,
            "agent": agent,
            "attempt": attempt,
            "planDir": state["planDir"],
            "requirementHash": state["requirement"]["hash"],
            "beginCommand": begin_command,
            "nextStep": (
                "Run beginCommand. It atomically establishes the active dispatch; only the "
                "following --next can return a launch action, and only that action authorizes an expert."
            ),
            "foreground": False,
        }

    def expected_result_file(self, state: dict[str, Any], stage: str, attempt: int) -> str:
        return str(Path(state["planDir"]) / "stage-results" / f"{stage}-attempt-{attempt}.json")

    def expected_slice_result_file(self, state: dict[str, Any], slice_id: str, attempt: int) -> str:
        return str(Path(state["planDir"]) / "slice-results" / f"{slice_id}-attempt-{attempt}.json")

    def verification_profile(self) -> dict[str, Any]:
        path = self.project_root / "verification-profile.json"
        if not path.is_file():
            return {"version": 1, "checks": copy.deepcopy(DEFAULT_VERIFICATION_CHECKS)}
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Verification profile is unreadable: {exc}", "VERIFICATION_PROFILE_INVALID") from exc
        checks = profile.get("checks") if isinstance(profile, dict) else None
        if profile.get("version") != 1 or not isinstance(checks, list):
            raise WorkflowError("Verification profile requires version=1 and checks.", "VERIFICATION_PROFILE_INVALID")
        names: set[str] = set()
        ids: set[str] = set()
        for check in checks:
            if (
                not isinstance(check, dict)
                or not isinstance(check.get("id"), str)
                or not check["id"].strip()
                or check["id"] in ids
                or not isinstance(check.get("name"), str)
                or not check["name"].strip()
                or not isinstance(check.get("program"), str)
                or not check["program"].strip()
                or not isinstance(check.get("args"), list)
                or any(not isinstance(arg, str) for arg in check["args"])
                or not isinstance(check.get("required", False), bool)
                or check["name"] in names
            ):
                raise WorkflowError("Verification profile checks require unique id/name, program, and string args.", "VERIFICATION_PROFILE_INVALID")
            if check.get("timeoutMs") is not None and (
                not isinstance(check["timeoutMs"], int) or check["timeoutMs"] < 1
            ):
                raise WorkflowError(f"Verification timeout must be a positive integer: {check['id']}.", "VERIFICATION_PROFILE_INVALID")
            if check.get("requiredFiles") is not None and (
                not isinstance(check["requiredFiles"], list)
                or any(not isinstance(item, str) or not item for item in check["requiredFiles"])
            ):
                raise WorkflowError(f"Verification requiredFiles must be a string array: {check['id']}.", "VERIFICATION_PROFILE_INVALID")
            check["command"] = json.dumps([check["program"], *check["args"]], ensure_ascii=False, separators=(",", ":"))
            ids.add(check["id"])
            names.add(check["name"])
        return profile

    def worktree_files(self) -> list[str]:
        try:
            completed = subprocess.run(
                ["git", "-c", "core.quotepath=false", "status", "--porcelain=v1", "--untracked-files=all"],
                cwd=self.project_root,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        except OSError:
            return []
        if completed.returncode != 0:
            return []
        files: set[str] = set()
        for line in completed.stdout.splitlines():
            if len(line) < 4:
                continue
            value = line[3:].strip()
            if " -> " in value:
                value = value.rsplit(" -> ", 1)[1]
            files.add(value.strip('"').replace("\\", "/"))
        return sorted(files)

    def capture_review_baseline(self, plan_path: Path) -> None:
        baseline = {
            "version": 1,
            "capturedAt": now_iso(),
            "files": self.worktree_files(),
            "sourceSnapshot": source_snapshot(self.project_root),
        }
        target = plan_path / "review-baseline.json"
        descriptor, temporary = tempfile.mkstemp(prefix=".review-baseline.", suffix=".json", dir=plan_path)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(json_dumps(baseline) + "\n")
            os.replace(temporary, target)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def review_scope(self, state: dict[str, Any]) -> dict[str, list[str]]:
        baseline_path = self.resolve_project_path(str(Path(state["planDir"]) / "review-baseline.json"))
        try:
            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            baseline_files = set(baseline.get("files") or [])
        except (OSError, json.JSONDecodeError):
            baseline_files = set()
        current_files = set(self.worktree_files())
        owned: set[str] = set()
        for slice_state in state.get("slices", {}).values():
            if isinstance(slice_state, dict):
                owned.update(
                    value.replace("\\", "/")
                    for value in (slice_state.get("reworkFiles") or [])
                    if isinstance(value, str)
                )
            result_file = slice_state.get("resultFile") if isinstance(slice_state, dict) else None
            if not isinstance(result_file, str):
                continue
            try:
                result = json.loads(self.resolve_project_path(result_file, must_exist=True).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, WorkflowError):
                continue
            for artifact in result.get("artifacts") or []:
                artifact_path = artifact.get("path") if isinstance(artifact, dict) else None
                if isinstance(artifact_path, str) and not artifact_path.startswith(".auto-development/"):
                    owned.add(artifact_path.replace("\\", "/"))
        return {
            "reviewFiles": sorted((current_files - baseline_files) | owned),
            "preexistingFiles": sorted((current_files & baseline_files) - owned),
            "unownedFiles": sorted((current_files - baseline_files) - owned),
        }

    def stage_dispatch_context(self, state: dict[str, Any], stage: str, attempt: int) -> dict[str, Any]:
        if stage == "SlicePlanning":
            return {"planChangesFile": (Path(state["planDir"]) / "planning" / f"attempt-{attempt}-changes.json").as_posix(),
                    "planSchemaVersion": "1.2", "planSchemaFile": "workflow/schemas/slice-plan.schema.json",
                    "planChangesSchemaFile": "workflow/schemas/plan-changes.schema.json",
                    "planningBaselineFile": state.get("replanSnapshotFile"),
                    "planningCheckCommand": "python workflow/core/workflow-coordinator.py --check-plan --json"}
        if stage == "QualityGate":
            plan = self.validate_slice_plan(state)
            scope = self.review_scope(state)
            selection = select_checks(
                self.project_root, state, plan, self.verification_profile(), scope["reviewFiles"]
            )
            return {
                "verificationPlan": selection,
                "evidenceFile": (Path(state["planDir"]) / "system-verification" / f"attempt-{attempt}.json").as_posix(),
                "verificationProfileFile": "verification-profile.json",
                "resultSchemaFile": "workflow/schemas/stage-result.schema.json",
                "resultExampleFile": "workflow/assets/stage-result-template.json",
                "resultHandoffCommand": "node workflow/runner/run-system-verification.mjs --describe-result",
                "reportFile": (Path(state["planDir"]) / "reviews" / f"QualityGate-attempt-{attempt}.md").as_posix(),
                "reviewScope": {
                    **scope,
                    "securitySensitive": any(SECURITY.search(f) for f in scope["reviewFiles"]),
                },
            }
        return {}

    def external_condition_recheck_action(
        self, state: dict[str, Any], *, finding_ids: list[str] | None = None
    ) -> dict[str, Any] | None:
        """The single external-condition escalation ladder behind every entry.

        The read-only routing (`--next`) and the mutating `begin_stage` ask this
        one question about the pending conditions, so escalating advice cannot
        drift between them. Called with explicit ``finding_ids`` (the blocked
        route counting the ids its blocker persisted), it answers None below the
        first escalation tier: there the plain blocker wording is already right.
        """

        if finding_ids is None:
            conditions = self.pending_external_conditions(state)
            if not conditions:
                return None
            counts = {
                str(item.get("findingId")): self.external_finding_recurrence(
                    state, str(item.get("findingId"))
                )
                for item in conditions
            }
        else:
            counts = {
                str(finding_id): self.external_finding_recurrence(state, str(finding_id))
                for finding_id in finding_ids
                if isinstance(finding_id, str) and finding_id.strip()
            }
            if not counts or max(counts.values()) < 2:
                return None
        max_recurrence = max(counts.values())
        resolution_command = (
            "python workflow/core/workflow-coordinator.py "
            "--resolve-blocker --reason 'verified resolution' --json"
        )
        inspect_command = (
            "python workflow/core/workflow-recovery.py --inspect --json"
        )
        action: dict[str, Any] = {
            "action": "external_condition_recheck_required",
            "stage": state.get("currentStage"),
            "planDir": state["planDir"],
            "recurrence": max_recurrence,
            "repairBudget": EXTERNAL_CONDITION_REPAIR_BUDGET,
            "resolutionCommand": resolution_command,
            "foreground": False,
        }
        if finding_ids is None:
            action["externalConditions"] = self.external_condition_view(state)
        if max_recurrence >= EXTERNAL_CONDITION_REPAIR_BUDGET:
            action.update(
                {
                    "action": "external_condition_stalled",
                    "history": [
                        {
                            "findingId": finding_id,
                            "recurrence": recurrence,
                            "attempts": sorted(
                                {
                                    entry.get("attempt")
                                    for entry in self.external_finding_entries(state, finding_id)
                                    if entry.get("attempt") is not None
                                }
                            ),
                            "resultFiles": [
                                entry.get("resultFile")
                                for entry in self.external_finding_entries(state, finding_id)
                                if entry.get("resultFile")
                            ],
                        }
                        for finding_id, recurrence in counts.items()
                    ],
                    "nextStep": (
                        "The same external finding has come back this many times: re-declaring it and "
                        "redispatching is no longer a way out, because the final verification keeps "
                        "rejecting it (EXTERNAL_CONDITION_UNRESOLVED) and completion stays blocked. "
                        "The real way out is to repair the environment cause yourself now (network, "
                        "credentials, external service) or to run --reset and plan around the "
                        "dependency. Declaring a verified resolution stays available and is the only "
                        "way to clear the condition."
                    ),
                    "inspectCommand": inspect_command,
                }
            )
        elif max_recurrence == 2:
            action.update(
                {
                    "nextStep": (
                        "This external finding has recurred: you must actually repair the failure cause "
                        "before re-recording a resolution. Merely re-declaring it will be rejected by "
                        "the final verification again and counts against the repair budget."
                    ),
                }
            )
        else:
            action.update(
                {
                    "nextStep": (
                        "Recheck every open external condition in the real environment, then record what "
                        "you verified with the resolution command. Only then dispatch QualityGate."
                    ),
                }
            )
        return action

    def begin_stage(self, stage: str) -> dict[str, Any]:
        state = self.require_state()
        if stage == "SliceExecution":
            raise WorkflowError("Use --begin-slice for SliceExecution.", "SLICE_COMMAND_REQUIRED")
        if self.same_dispatch_is_active(state, stage, None):
            # Retrying the begin of a stage that is already dispatched returns that
            # dispatch and never opens a second attempt.
            return state
        if stage == "QualityGate":
            unresolved = self.pending_external_conditions(state)
            if unresolved:
                finding_ids = [str(item.get("findingId")) for item in unresolved]
                details = [
                    {
                        "code": "EXTERNAL_CONDITION_UNRESOLVED",
                        "field": f"blockers[{index}].findingId",
                        "message": (
                            f"QualityGate cannot begin while external finding {finding_id} remains unresolved; "
                            "recheck it and run --resolve-blocker --reason 'verified resolution'."
                        ),
                    }
                    for index, finding_id in enumerate(finding_ids)
                ]
                raise WorkflowError(
                    "QualityGate cannot begin with unresolved external conditions: "
                    + ", ".join(finding_ids),
                    details=details,
                )
        # All slices passed: `--next` no longer promotes the stage (it is read
        # only), so begin owns the SliceExecution -> QualityGate promotion. It runs
        # after the active-dispatch check (a refused begin must not mutate state)
        # and before ensure_stage_can_begin (which requires currentStage to already
        # be QualityGate and would otherwise always fail).
        if stage == "QualityGate" and state.get("currentStage") == "SliceExecution":
            incomplete = [key for key, value in state["slices"].items() if value.get("status") != "passed"]
            if incomplete:
                raise WorkflowError(
                    "No vertical slice is ready; unresolved blockers: " + ", ".join(incomplete),
                    "SLICE_DEPENDENCY_BLOCKED",
                )
            state["stages"]["SliceExecution"]["status"] = "passed"
            state["stages"]["SliceExecution"]["completedAt"] = now_iso()
            self.mark_next_ready(state, "SliceExecution")
        self.ensure_stage_can_begin(state, stage)
        stage_state = state["stages"][stage]
        attempt = int(stage_state["attempts"]) + 1
        result_file = self.expected_result_file(state, stage, attempt)
        self.resolve_project_path(result_file).parent.mkdir(parents=True, exist_ok=True)
        stage_state.update(
            {
                "status": "running",
                "attempts": attempt,
                "cycleAttempts": int(stage_state.get("cycleAttempts", 0)) + 1,
                "startedAt": now_iso(),
                "completedAt": None,
                "resultFile": None,
                "expectedResultFile": result_file,
                "error": None,
            }
        )
        state["status"] = "running"
        state["activeDispatch"] = {
            "stage": stage,
            "agent": AGENTS[stage],
            "attempt": attempt,
            "resultFile": result_file,
            "startedAt": now_iso(),
            "executionGeneration": 1,
            "previousAgentIds": [],
            "executionState": "pending",
        }
        state["activeDispatch"].update(self.stage_dispatch_context(state, stage, attempt))
        self.event(state, "stage.started", dict(state["activeDispatch"]))
        self.save_state(state)
        return state

    def begin_slice(self, slice_id: str, executor: str = DEFAULT_SLICE_EXECUTOR) -> dict[str, Any]:
        state = self.require_state()
        if executor not in SLICE_EXECUTION_AGENTS:
            raise WorkflowError(f"Unsupported Slice executor: {executor}", "SLICE_EXECUTOR_INVALID")
        if self.same_dispatch_is_active(state, "SliceExecution", slice_id):
            existing = state["activeDispatch"]
            if existing.get("agent") == executor:
                # Retrying the begin of a Slice that is already dispatched returns
                # that dispatch and never opens a second attempt.
                return state
            raise WorkflowError(
                f"Slice {slice_id} is already dispatched to {existing.get('agent')}; "
                "use the active dispatch or take this attempt over explicitly.",
                "DISPATCH_ACTIVE",
            )
        if state.get("status") == "blocked":
            raise WorkflowError("Workflow is blocked.", "WORKFLOW_BLOCKED")
        if state.get("currentStage") != "SliceExecution":
            raise WorkflowError("No v4 slice execution is ready.", "SLICE_NOT_READY")
        if state.get("activeDispatch"):
            raise WorkflowError("Another expert stage is already running.", "DISPATCH_ACTIVE")
        slice_state = state.get("slices", {}).get(slice_id)
        if not isinstance(slice_state, dict) or slice_state.get("status") != "ready":
            raise WorkflowError(f"Slice {slice_id} is not ready.", "SLICE_NOT_READY")
        blockers = slice_state.get("blockedBy") or []
        incomplete = [item for item in blockers if state["slices"].get(item, {}).get("status") != "passed"]
        if incomplete:
            raise WorkflowError("Incomplete slice dependencies: " + ", ".join(incomplete), "DEPENDENCY_INCOMPLETE")
        plan = self.validate_slice_plan(state)
        planned_slice = next(item for item in plan["slices"] if item["id"] == slice_id)
        attempt = int(slice_state.get("attempts", 0)) + 1
        result_file = self.expected_slice_result_file(state, slice_id, attempt)
        self.resolve_project_path(result_file).parent.mkdir(parents=True, exist_ok=True)
        # An unfinished attempt keeps its original baseline so unverified edits stay covered.
        baseline = slice_state.get("sourceBaseline")
        if not isinstance(baseline, dict) or not baseline:
            baseline = source_snapshot(self.project_root)
            slice_state["sourceBaseline"] = baseline
        stage_state = state["stages"]["SliceExecution"]
        slice_state.update(
            {
                "status": "running",
                "attempts": attempt,
                "cycleAttempts": int(slice_state.get("cycleAttempts", 0)) + 1,
                "startedAt": now_iso(),
                "completedAt": None,
                "resultFile": None,
                "expectedResultFile": result_file,
                "error": None,
            }
        )
        stage_state.update(
            {
                "status": "running",
                "attempts": int(stage_state.get("attempts", 0)) + 1,
                "cycleAttempts": int(stage_state.get("cycleAttempts", 0)) + 1,
                "startedAt": now_iso(),
                "completedAt": None,
                "resultFile": None,
                "expectedResultFile": result_file,
                "error": None,
            }
        )
        state["status"] = "running"
        state["activeSliceId"] = slice_id
        if slice_id not in state["pendingRegressionSliceIds"]:
            state["pendingRegressionSliceIds"].append(slice_id)
        state["activeDispatch"] = {
            "stage": "SliceExecution",
            "sliceId": slice_id,
            "agent": executor,
            "attempt": attempt,
            "resultFile": result_file,
            "startedAt": now_iso(),
            "executionGeneration": 1,
            "previousAgentIds": [],
            "executionState": "pending",
        }
        state["activeDispatch"].update(
            {
                "contextFile": planned_slice["contextFile"],
                "coreFlowIds": [flow["id"] for flow in planned_slice["coreFlows"]],
                "resultSchemaFile": "workflow/schemas/slice-result.schema.json",
                "resultExampleFile": "workflow/assets/slice-result-template.json",
                "sourceBaseline": baseline,
                "reworkInputs": self.rework_inputs(state, slice_id),
            }
        )
        self.event(state, "slice.started", dict(state["activeDispatch"]))
        self.save_state(state)
        return state

    def rework_inputs(self, state: dict[str, Any], slice_id: str) -> list[dict[str, Any]]:
        """Project prior routed failures into the next dispatch without new state.

        The event log and the original result files are the durable sources.  A
        rework expert gets only the bounded, slice-relevant failure chain rather
        than a second progress/history file or an instruction to rediscover it.
        """

        collected: list[dict[str, Any]] = []
        blocked_input = None
        for event in state.get("events", []):
            if not isinstance(event, dict):
                continue
            receipt = event.get("payload") or {}
            if event.get("kind") == "result.committed" and receipt.get("sliceId") == slice_id:
                # Only the latest committed Slice result can supply blocking facts.
                blocked_input = None
                if receipt.get("status") == "blocked":
                    try:
                        path = self.resolve_project_path(receipt["resultFile"], must_exist=True)
                        if sha256_file(path) != receipt.get("resultSha256"):
                            continue
                        prior = json.loads(path.read_text(encoding="utf-8"))
                        if (prior.get("workflowId") != state["workflowId"] or prior.get("sliceId") != slice_id
                                or prior.get("requirementHash") != state["requirement"]["hash"]):
                            continue
                        failures = prior.get("blockingFailures", [])
                        entries = [*failures, *prior.get("localChecks", []), *prior.get("verificationEvidence", [])]
                        blocked_input = {
                            "failedStage": "SliceExecution", "sourceResultFile": receipt["resultFile"],
                            "sourceStatus": "blocked", "blockingFailures": failures,
                            "findings": prior.get("findings", []),
                            "findingIds": [f["id"] for f in prior.get("findings", []) if "id" in f],
                            "commands": sorted({e["command"] for e in entries if isinstance(e.get("command"), str)}),
                            "evidence": sorted({receipt["resultFile"], *[e["evidence"] for e in entries if isinstance(e.get("evidence"), str)]}),
                        }
                    except (WorkflowError, OSError, ValueError, KeyError, TypeError):
                        continue
            if event.get("kind") != "rework.routed":
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            target = payload.get("target")
            target_ids = target if isinstance(target, list) else []
            findings = payload.get("findings") if isinstance(payload.get("findings"), list) else []
            relevant = target == "SlicePlanning" or slice_id in target_ids
            selected: list[dict[str, Any]] = []
            for finding in findings:
                if not isinstance(finding, dict):
                    continue
                owner = finding.get("ownerSliceId")
                affected = finding.get("affectedSliceIds") or []
                if relevant and (
                    target == "SlicePlanning"
                    or owner == slice_id
                    or slice_id in affected
                ):
                    selected.append({
                        key: finding[key]
                        for key in (
                            "id", "summary", "title", "severity", "changeType",
                            "disposition", "ownerSliceId", "affectedSliceIds",
                            "failedCheck", "evidence", "files",
                        )
                        if key in finding
                    })
            if not selected:
                continue
            source_file = payload.get("sourceResultFile")
            references: set[str] = set()
            commands: set[str] = set()
            if isinstance(source_file, str):
                references.add(source_file)
                try:
                    source = self.resolve_project_path(source_file, must_exist=True)
                    source_result = json.loads(source.read_text(encoding="utf-8"))
                except (WorkflowError, OSError, json.JSONDecodeError):
                    source_result = None
                if isinstance(source_result, dict):
                    machine_entries: list[Any] = []
                    for field in ("verificationEvidence", "localChecks", "checks"):
                        value = source_result.get(field)
                        if isinstance(value, list):
                            machine_entries.extend(value)
                    for entry in machine_entries:
                        if not isinstance(entry, dict):
                            continue
                        command = entry.get("command")
                        if isinstance(command, str) and command.strip():
                            commands.add(command)
                        for field in ("evidence", "redEvidence", "beforeEvidence", "afterEvidence", "logFile"):
                            value = entry.get(field)
                            if isinstance(value, str) and value.strip():
                                references.add(value)
                    for artifact in source_result.get("artifacts", []):
                        if isinstance(artifact, dict) and isinstance(artifact.get("path"), str):
                            references.add(artifact["path"])
            for finding in selected:
                for field in ("evidence",):
                    value = finding.get(field)
                    if isinstance(value, str) and value.strip():
                        references.add(value)
            collected.append({
                "failedStage": payload.get("failedStage"),
                "sourceResultFile": source_file,
                "findingIds": [item.get("id") for item in selected if isinstance(item.get("id"), str)],
                "findings": selected,
                "evidence": sorted(references),
                "commands": sorted(commands),
            })
        if blocked_input is not None:
            collected.append(blocked_input)
        return collected[-3:]

    def same_dispatch_is_active(
        self, state: dict[str, Any], stage: str, slice_id: str | None
    ) -> bool:
        """Whether the active dispatch already is the execution ``begin`` was asked for.

        A repeated ``begin`` for the same stage and Slice is a retry of one
        authorization, not a request for a second one, so it must never consume
        another attempt.
        """

        dispatch = state.get("activeDispatch")
        return (
            isinstance(dispatch, dict)
            and dispatch.get("stage") == stage
            and dispatch.get("sliceId") == slice_id
        )

    def ensure_stage_can_begin(self, state: dict[str, Any], stage: str) -> None:
        if state["requirement"]["status"] != "ready":
            raise WorkflowError("Requirements are not ready.", "REQUIREMENT_NOT_READY")
        if state["status"] == "blocked":
            raise WorkflowError("Workflow is blocked.", "WORKFLOW_BLOCKED")
        if state.get("activeDispatch"):
            raise WorkflowError("Another expert stage is already running.", "DISPATCH_ACTIVE")
        stages = STAGES
        if stage not in stages:
            raise WorkflowError(f"Stage cannot be dispatched: {stage}", "STAGE_INVALID")
        if state.get("currentStage") != stage:
            raise WorkflowError(
                f"Requested stage {stage} does not match currentStage {state.get('currentStage')}.",
                "STAGE_OUT_OF_ORDER",
            )
        index = stages.index(stage)
        incomplete = [name for name in stages[:index] if state["stages"][name]["status"] != "passed"]
        if incomplete:
            raise WorkflowError("Incomplete dependencies: " + ", ".join(incomplete), "DEPENDENCY_INCOMPLETE")
        stage_state = state["stages"][stage]
        if stage_state["status"] != "ready":
            raise WorkflowError(f"Stage {stage} is not ready.", "STAGE_NOT_READY")

    def validate_result(self, stage: str, result_file: str) -> dict[str, Any]:
        state = self.require_state()
        result_path = self.resolve_project_path(result_file, must_exist=True)
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise WorkflowError(f"Invalid stage-result JSON: {exc}", "RESULT_INVALID_JSON") from exc
        self.validate_stage_result(state, stage, result, result_path)
        # A passing SlicePlanning handoff is not committable unless the plan it
        # points at is valid. Keep validation/recovery/stop-hook decisions on the
        # exact same chain as commit_result so an invalid plan can be corrected
        # by another Agent instance in the same attempt.
        if stage == "SlicePlanning" and result.get("status") == "passed":
            self.validate_slice_plan(state)
        return {
            "valid": True,
            "stage": stage,
            "attempt": result["attempt"],
            "agent": result["agent"],
            "resultFile": str(result_path.relative_to(self.project_root)),
            "status": result["status"],
            "nextAction": result["nextAction"],
        }

    def validate_stage_result(
        self, state: dict[str, Any], stage: str, result: Any, result_path: Path
    ) -> None:
        if not isinstance(result, dict):
            raise WorkflowError("Stage result must be an object.", "RESULT_INVALID")
        required = {
            "workflowId",
            "requirementHash",
            "stage",
            "agent",
            "attempt",
            "status",
            "summary",
            "artifacts",
            "checks",
            "findings",
            "nextAction",
        }
        self.validate_result_fields(state, result, required, required)
        missing = required - set(result)
        if missing:
            raise WorkflowError("Stage result missing fields: " + ", ".join(sorted(missing)), "RESULT_INVALID")
        allowed = required
        extra = set(result) - allowed
        if extra:
            raise WorkflowError("Stage result contains unknown fields: " + ", ".join(sorted(extra)), "RESULT_INVALID")
        if not isinstance(result["attempt"], int) or isinstance(result["attempt"], bool) or result["attempt"] < 1:
            raise WorkflowError("Stage result attempt must be a positive integer.", "RESULT_INVALID")
        for field in ("workflowId", "requirementHash", "stage", "agent"):
            if not isinstance(result[field], str) or not result[field].strip():
                raise WorkflowError(f"Stage result {field} must be a non-empty string.", "RESULT_INVALID")
        dispatch = state.get("activeDispatch") or {}
        expected_path = dispatch.get("resultFile") or state["stages"].get(stage, {}).get("expectedResultFile")
        actual_rel = str(result_path.relative_to(self.project_root))
        identity_checks = {
            "workflowId": result["workflowId"] == state["workflowId"],
            "requirementHash": result["requirementHash"] == state["requirement"].get("hash"),
            "stage": result["stage"] == stage == dispatch.get("stage"),
            "agent": result["agent"] == AGENTS.get(stage) == dispatch.get("agent"),
            "attempt": result["attempt"] == dispatch.get("attempt"),
            "resultFile": actual_rel == expected_path,
        }
        failed_identity = [name for name, passed in identity_checks.items() if not passed]
        if failed_identity:
            raise WorkflowError(
                "Stage result does not match active dispatch: " + ", ".join(failed_identity),
                "RESULT_STALE_OR_MISMATCHED",
            )
        if result["status"] not in {"passed", "failed", "blocked"}:
            raise WorkflowError("Invalid stage result status.", "RESULT_INVALID")
        if result["nextAction"] not in {"continue", "rework", "block", "retry"}:
            raise WorkflowError("Invalid stage result nextAction.", "RESULT_INVALID")
        if not isinstance(result["summary"], str) or not result["summary"].strip():
            raise WorkflowError("Stage result summary is required.", "RESULT_INVALID")
        for field in ("artifacts", "checks", "findings"):
            if not isinstance(result[field], list):
                raise WorkflowError(f"Stage result {field} must be an array.", "RESULT_INVALID")
        if result["status"] == "passed" and result["nextAction"] != "continue":
            raise WorkflowError("Passed results must continue.", "RESULT_INVALID")
        if result["status"] == "passed" and not result["checks"]:
            raise WorkflowError("Passed results require at least one executed check.", "RESULT_INVALID")
        if result["status"] != "passed" and result["nextAction"] == "continue":
            raise WorkflowError("Only passed results may continue.", "RESULT_INVALID")
        if result["status"] == "blocked" and result["nextAction"] != "block":
            raise WorkflowError("Blocked results must use nextAction=block.", "RESULT_INVALID")
        if result["nextAction"] == "block" and result["status"] != "blocked":
            raise WorkflowError("nextAction=block requires status=blocked.", "RESULT_INVALID")
        if result["nextAction"] == "rework" and result["status"] != "failed":
            raise WorkflowError("nextAction=rework requires status=failed.", "RESULT_INVALID")
        for check in result["checks"]:
            if not isinstance(check, dict) or not isinstance(check.get("passed"), bool):
                raise WorkflowError("Each check must include name and boolean passed.", "RESULT_INVALID")
            if not isinstance(check.get("name"), str) or not check["name"].strip():
                raise WorkflowError("Each check must include name and boolean passed.", "RESULT_INVALID")
            if "exitCode" in check and (
                not isinstance(check["exitCode"], int) or isinstance(check["exitCode"], bool)
            ):
                raise WorkflowError("Check exitCode must be an integer.", "RESULT_INVALID")
            if result["status"] == "passed" and not check["passed"]:
                raise WorkflowError("Passed result contains a failed check.", "RESULT_INVALID")
            if result["status"] == "passed" and "exitCode" in check and check["exitCode"] != 0:
                raise WorkflowError("Passed result contains a non-zero check exitCode.", "RESULT_INVALID")
        for index, artifact in enumerate(result["artifacts"]):
            path = artifact.get("path") if isinstance(artifact, dict) else None
            if not path:
                raise WorkflowError(
                    "Each artifact must include path.",
                    details=[{
                        "code": "RESULT_INVALID",
                        "field": f"artifacts[{index}].path",
                        "expected": "non-empty repository-relative path",
                        "actual": path,
                        "correction": "add the real artifact path from the Slice handoff",
                        "message": "Each artifact must include path.",
                    }],
                )
            artifact_path = self.resolve_project_path(path, must_exist=True)
            expected_hash = artifact.get("sha256")
            if expected_hash and sha256_file(artifact_path) != expected_hash:
                raise WorkflowError(f"Artifact sha256 mismatch: {path}", "ARTIFACT_HASH_MISMATCH")

        runner_failure = stage == "QualityGate" and any(
            check.get("runnerFailure") is True for check in result["checks"]
        )
        runner_bundle = self.validate_runner_failure(state, result, dispatch) if runner_failure else None
        if stage != "SlicePlanning" and state.get("slicePlanFile") and not runner_failure:
            self.validate_slice_plan(state)
        self.validate_finding_route(result)

        if stage == "QualityGate":
            if runner_failure:
                # A terminated runner still permits a failed result. The review
                # the expert did finish stays validated; areas it could not check
                # are reported as unfinished instead of being demanded here. The
                # findings keep the same source contract as a normal round.
                for check in result["checks"]:
                    if check.get("name") == "standards-review":
                        self.validate_review_check(state, dispatch, check, result["artifacts"])
                self.validate_quality_findings(state, dispatch, result["findings"], runner_bundle)
                return
            names = [check.get("name") for check in result["checks"]]
            if len(result["checks"]) != 2 or set(names) != QUALITY_GATE_CHECKS:
                raise WorkflowError(
                    "QualityGate requires exactly two terminal checks: system-verification and standards-review. "
                    "Obtain the machine check with node workflow/runner/run-system-verification.mjs --describe-result.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            system_check = next(item for item in result["checks"] if item.get("name") == "system-verification")
            review_check = next(item for item in result["checks"] if item.get("name") == "standards-review")
            bundle, bundle_passed = self.validate_system_verification_check(state, dispatch, system_check)
            self.validate_review_check(state, dispatch, review_check, result["artifacts"])
            if result["status"] == "passed" and (
                system_check.get("passed") is not True
                or system_check.get("exitCode") != 0
                or not bundle_passed
                or review_check.get("passed") is not True
            ):
                raise WorkflowError(
                    "Passed QualityGate requires a fully passing bundle and a passing review.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            self.validate_quality_findings(state, dispatch, result["findings"], bundle)

    def validate_system_verification_check(
        self, state: dict[str, Any], dispatch: dict[str, Any], check: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Validate the aggregated machine check and return its bundle.

        The bundle is graded in three separated steps. Its identity, this
        attempt, the hashes, the log, the source snapshot, the declared check
        commands and its internal conclusion are always validated first. A real
        terminal failure is then accepted as the fact it is, whatever the
        machine recorded as the reason. Only a bundle that claims success must
        also prove it - every planned acceptance file exists and the browser
        report re-verifies against this selection - because a planned file that
        no Slice has delivered yet must be reportable as this round's failure
        instead of making an honest handoff unreadable.
        """

        evidence = check.get("evidence")
        expected_evidence = dispatch.get("evidenceFile")
        if (
            check.get("scope") != "system"
            or check.get("command") != "node workflow/runner/run-system-verification.mjs"
            or not isinstance(evidence, str)
            or evidence != expected_evidence
            or not isinstance(check.get("evidenceSha256"), str)
        ):
            expected = {"scope": "system", "command": "node workflow/runner/run-system-verification.mjs", "evidence": expected_evidence}
            mismatches = [f"{key}: expected {value!r}, got {check.get(key)!r}"
                          for key, value in expected.items() if check.get(key) != value]
            if not isinstance(check.get("evidenceSha256"), str):
                mismatches.append("evidenceSha256: required string")
            raise WorkflowError(
                "; ".join(mismatches) + ". Use node workflow/runner/run-system-verification.mjs --describe-result, not the bundle's individual checks.",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        evidence_path = self.resolve_project_path(evidence, must_exist=True)
        if sha256_file(evidence_path) != check["evidenceSha256"]:
            raise WorkflowError("System verification evidence hash does not match.", "ARTIFACT_HASH_MISMATCH")
        try:
            machine_bundle = json.loads(evidence_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("System verification evidence must be readable JSON.", "RESULT_EVIDENCE_INCOMPLETE") from exc
        plan = self.validate_slice_plan(state)
        profile = self.verification_profile()
        selection = dispatch.get("verificationPlan")
        selected_checks = selection["checks"] if selection else profile["checks"]
        expected_commands = {item["name"]: item["command"] for item in selected_checks}
        if selection:
            current_snapshot = source_snapshot(self.project_root)
            drifted = sorted(
                name
                for name in set(selection["sourceSnapshot"]) | set(current_snapshot)
                if selection["sourceSnapshot"].get(name) != current_snapshot.get(name)
            )
            if machine_bundle.get("sourceSnapshot") != selection["sourceSnapshot"] or drifted:
                if drifted:
                    files = ", ".join(drifted)
                    message = (
                        f"Source changed after verification dispatch: {files}. The attempt's frozen "
                        "verification plan cannot be reused; run --fail-stage QualityGate --reason "
                        '"verified source drift" then --begin-stage QualityGate to start a new attempt '
                        "with a fresh selection."
                    )
                else:
                    message = (
                        "Verification evidence source snapshot does not match the dispatch snapshot; "
                        "obtain evidence for the same attempt and selection."
                    )
                raise WorkflowError(message, "RESULT_EVIDENCE_INCOMPLETE")
        bundle_checks = machine_bundle.get("checks") if isinstance(machine_bundle, dict) else None
        actual_commands = {
            item.get("name"): item.get("command")
            for item in bundle_checks or []
            if isinstance(item, dict)
        }
        # The same fields the machine owns are compared as exact values, and a
        # failure names the field, its expected value and its actual one: "the
        # evidence does not match" is not something anyone can act on.
        machine = machine_bundle if isinstance(machine_bundle, dict) else {}
        identity_fields = {
            "version": 2,
            "scope": "system",
            "workflowId": state["workflowId"],
            "requirementHash": state["requirement"].get("hash"),
            "stage": "QualityGate",
            "attempt": dispatch.get("attempt"),
            "profileFile": "verification-profile.json",
            "slicePlanFile": state.get("slicePlanFile"),
        }
        identity_mismatches = [
            f"{name}: expected {expected!r}, got {machine.get(name)!r}"
            for name, expected in identity_fields.items()
            if machine.get(name) != expected
        ]
        if "executionState" in machine and machine.get("executionState") != "completed":
            identity_mismatches.append(
                f"executionState: expected 'completed', got {machine.get('executionState')!r}"
            )
        if not isinstance(machine.get("logFile"), str) or not machine.get("logFile"):
            identity_mismatches.append(
                f"logFile: expected a project-relative path, got {machine.get('logFile')!r}"
            )
        if not isinstance(bundle_checks, list):
            identity_mismatches.append(f"checks: expected a list, got {type(bundle_checks).__name__}")
        else:
            non_records = [index for index, item in enumerate(bundle_checks) if not isinstance(item, dict)]
            if non_records:
                identity_mismatches.append(f"checks: entries at {non_records} are not objects")
            listed = [item.get("name") for item in bundle_checks if isinstance(item, dict)]
            repeated = sorted({name for name in listed if listed.count(name) > 1})
            if repeated:
                identity_mismatches.append(f"checks: repeated {repeated}")
            missing_checks = sorted(set(expected_commands) - set(actual_commands))
            unexpected_checks = sorted(set(actual_commands) - set(expected_commands))
            if missing_checks:
                identity_mismatches.append(f"checks: missing {missing_checks}")
            if unexpected_checks:
                identity_mismatches.append(f"checks: unexpected {unexpected_checks}")
            for name, command in sorted(expected_commands.items()):
                actual = actual_commands.get(name)
                if name in actual_commands and actual != command:
                    identity_mismatches.append(f"checks[{name}].command: expected {command!r}, got {actual!r}")
        if identity_mismatches:
            raise WorkflowError(
                "System verification JSON identity, profile, or checks do not match this dispatch: "
                + "; ".join(identity_mismatches),
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        self.resolve_project_path(machine_bundle["logFile"], must_exist=True)
        bundle_passed = all(
            item.get("passed") is True and item.get("exitCode") == 0 and item.get("skipped") is not True
            for item in bundle_checks
        )
        # A claimed success must include every planned system-flow file. A
        # failure is graded by its machine record instead, so missing planned
        # files remain an ordinary verification failure.
        if bundle_passed:
            for flow in plan["systemFlows"]:
                self.resolve_project_path(flow["testFile"], must_exist=True)
        expected_status = "passed" if bundle_passed else "failed"
        if machine_bundle.get("status") != expected_status:
            raise WorkflowError("System verification status conflicts with its checks.", "RESULT_EVIDENCE_INCOMPLETE")
        # The check's own verdict is a machine field: it is copied from
        # --describe-result, so it may never disagree with the bundle it points
        # at - least of all in a failed handoff, where the disagreement would be
        # read as an unexplained failure instead of the failure the run recorded.
        if (check.get("passed") is True) != bundle_passed:
            raise WorkflowError(
                "System verification check passed must match its machine bundle verdict; "
                "copy it from node workflow/runner/run-system-verification.mjs --describe-result.",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        return machine_bundle, bundle_passed

    def validate_review_check(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        check: dict[str, Any],
        artifacts: list[Any],
    ) -> None:
        """Validate the static review check and the dispatched quality report.

        Completeness follows the check's own verdict instead of a parallel rule:
        a passing review must attest exactly all required areas, while a failing
        one may attest any subset - even none, when the expert could not finish
        the review. Unfinished areas are derived by set subtraction elsewhere;
        both the normal and the interrupted path reach this same contract.
        """

        report_file = dispatch.get("reportFile")
        actual_artifacts = [
            artifact.get("path") if isinstance(artifact, dict) else None
            for artifact in artifacts
        ]
        if len(artifacts) != 1 or actual_artifacts != [report_file]:
            raise WorkflowError(
                "QualityGate artifacts must contain exactly the dispatched report file; "
                f"expected {[report_file]!r}, got {actual_artifacts!r}. Keep only the report artifact "
                "with its actual sha256; reference the machine bundle from the system-verification "
                "check instead. This changes only result references and does not delete evidence files "
                "or alter machine conclusions.",
                "RESULT_EVIDENCE_INCOMPLETE",
                details=[{
                    "code": "RESULT_EVIDENCE_INCOMPLETE",
                    "field": "artifacts",
                    "expected": [report_file],
                    "actual": actual_artifacts,
                    "correction": (
                        "retain only the dispatched report object with its actual sha256; "
                        "reference the machine bundle through checks[system-verification]"
                    ),
                    "message": "QualityGate artifacts must contain exactly the dispatched report file.",
                }],
            )
        if not isinstance(artifacts[0].get("sha256"), str):
            raise WorkflowError("Quality report requires sha256.", "RESULT_EVIDENCE_INCOMPLETE")
        areas = check.get("reviewedAreas")
        if check.get("scope") != "review" or not isinstance(areas, list) or any(
            not isinstance(area, str) or area not in STANDARDS_REVIEW_AREAS for area in areas
        ):
            raise WorkflowError("QualityGate review must attest known review areas.", "RESULT_EVIDENCE_INCOMPLETE")
        if len(set(areas)) != len(areas):
            raise WorkflowError(
                "QualityGate review must attest each review area at most once.", "RESULT_EVIDENCE_INCOMPLETE"
            )
        if check.get("passed") is True and set(areas) != STANDARDS_REVIEW_AREAS:
            raise WorkflowError("QualityGate review must attest every required review area.", "RESULT_EVIDENCE_INCOMPLETE")

    def validate_quality_findings(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        findings: list[Any],
        bundle: dict[str, Any],
    ) -> None:
        """Route QualityGate findings by their recorded source.

        Both the normal and the interrupted path reach this same contract: a
        review finding needs its locations and rule, a system finding needs a
        real failure in this machine evidence, and neither source may borrow the
        other's proof.
        """

        bundle_checks = bundle.get("checks") or []
        evidence = dispatch.get("evidenceFile")
        errors: list[dict[str, str]] = []

        def add(index: int, field: str, message: str) -> None:
            finding_id = "unknown"
            if isinstance(findings[index], dict):
                raw_id = findings[index].get("id")
                if isinstance(raw_id, str) and raw_id.strip():
                    finding_id = raw_id
            errors.append(
                {
                    "code": "REWORK_FINDING_INVALID",
                    "field": f"findings[{index}].{field}" if field else f"findings[{index}]",
                    "message": f"Finding {finding_id}: {message}",
                }
            )

        for index, finding in enumerate(findings):
            if not isinstance(finding, dict):
                add(index, "", "must be an object.")
                continue
            if finding.get("disposition") not in {"actionable", "external_blocker"}:
                continue
            source = finding.get("source")
            if source not in FINDING_SOURCES:
                add(index, "source", "actionable and external findings require source=system|review.")
                continue
            if source == "system":
                failed_check = finding.get("failedCheck")
                finding_evidence = finding.get("evidence")
                if failed_check == "verification-runner":
                    # The one machine "check" that is not a bundle check name: a
                    # repository-fixable defect in the runner itself. A plain
                    # interruption is a technical retry and cannot be reported
                    # here as business rework.
                    runner_error = bundle.get("runnerError")
                    if not isinstance(runner_error, dict) or runner_error.get("code") != "runner_error":
                        add(index, "failedCheck", "verification-runner requires runnerError.code=runner_error in the bundle.")
                    if not isinstance(finding_evidence, str) or finding_evidence != evidence:
                        add(index, "evidence", "must equal the current QualityGate dispatch evidence file.")
                    continue
                matching = next(
                    (item for item in bundle_checks if isinstance(item, dict) and item.get("name") == failed_check),
                    None,
                )
                if (
                    not isinstance(failed_check, str)
                    or not failed_check.strip()
                    or not isinstance(matching, dict)
                    or matching.get("passed") is not False
                    # A check that never ran cannot stand in for a business failure.
                    or matching.get("skipped")
                    or matching.get("reason") == "interrupted"
                ):
                    add(index, "failedCheck", "must name a real failed, non-skipped check in this bundle.")
                if not isinstance(finding_evidence, str) or finding_evidence != evidence:
                    add(index, "evidence", "must equal the current QualityGate dispatch evidence file.")
            else:
                locations = finding.get("locations")
                if (
                    not isinstance(locations, list)
                    or not locations
                    or any(not isinstance(item, str) or not item.strip() for item in locations)
                ):
                    add(index, "locations", "actionable review findings require at least one non-empty location.")
                if not isinstance(finding.get("rule"), str) or not finding["rule"].strip():
                    add(index, "rule", "actionable review findings require a non-empty rule.")
        if errors:
            raise WorkflowError(
                "; ".join(item["message"] for item in errors), details=errors
            )

    def slice_plan_path(self, state: dict[str, Any]) -> Path:
        return self.resolve_project_path(str(Path(state["planDir"]) / "slice-plan.json"), must_exist=True)

    def validate_slice_plan(self, state: dict[str, Any], *, candidate=None, generated_contexts=None) -> dict[str, Any]:
        if candidate is None:
            path = self.slice_plan_path(state)
            try:
                plan = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise WorkflowError(f"Slice plan is unreadable: {exc}", "SLICE_PLAN_INVALID") from exc
        else:
            plan = candidate
        if not isinstance(plan, dict) or set(plan) != {
            "version", "workflowId", "requirementHash", "slices", "systemFlows"
        }:
            raise WorkflowError("Slice plan has invalid top-level fields.", "SLICE_PLAN_INVALID")
        plan_version = plan.get("version")
        if plan_version not in SLICE_PLAN_VERSIONS:
            raise WorkflowError("Slice plan must use version 1.2.", "SLICE_PLAN_VERSION_UNSUPPORTED")
        if plan.get("workflowId") != state["workflowId"]:
            raise WorkflowError("Slice plan identity is invalid.", "SLICE_PLAN_INVALID")
        if plan.get("requirementHash") != state["requirement"].get("hash"):
            raise WorkflowError("Slice plan requirement hash is stale.", "SLICE_PLAN_INVALID")
        slices = plan.get("slices")
        if not isinstance(slices, list) or not slices:
            raise WorkflowError("Slice plan requires at least one slice.", "SLICE_PLAN_INVALID")
        spec_path = self.resolve_project_path(str(Path(state["planDir"]) / "requirement-spec.json"), must_exist=True)
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Requirement spec is unreadable: {exc}", "SLICE_PLAN_INVALID") from exc
        criteria = {
            item.get("id"): item
            for item in spec.get("acceptanceCriteria", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        if not criteria:
            raise WorkflowError("Requirement spec has no acceptance criteria.", "SLICE_PLAN_INVALID")
        system_flows = plan.get("systemFlows")
        if not isinstance(system_flows, list):
            raise WorkflowError("Slice plan requires a systemFlows array.", "SLICE_PLAN_INVALID")
        ids: list[str] = []
        ownership: dict[str, str] = {}
        tdd_test_file_owners: dict[str, str] = {}
        for item in slices:
            required = {
                "id", "title", "priority", "acIds", "userOutcome", "blockedBy",
                "tddRequired", "implementationScope", "testSeams",
            }
            if plan_version == "1.2":
                required.update({"contextFile", "coreFlows"})
            if not isinstance(item, dict):
                raise WorkflowError("Each slice must be an object.", "SLICE_PLAN_INVALID")
            missing_fields = required - set(item)
            unknown_fields = set(item) - required - SLICE_PLAN_OPTIONAL_FIELDS
            if missing_fields or unknown_fields:
                details = []
                if missing_fields:
                    details.append("missing: " + ", ".join(sorted(missing_fields)))
                if unknown_fields:
                    details.append("unknown: " + ", ".join(sorted(unknown_fields)))
                raise WorkflowError("Each slice has invalid fields (" + "; ".join(details) + ").", "SLICE_PLAN_INVALID")
            slice_id = item.get("id")
            if not isinstance(slice_id, str) or re.fullmatch(r"SLICE-[0-9]{3}", slice_id) is None:
                raise WorkflowError("Slice id must match SLICE-NNN.", "SLICE_PLAN_INVALID")
            if slice_id in ids:
                raise WorkflowError(f"Duplicate slice id: {slice_id}", "SLICE_PLAN_INVALID")
            ids.append(slice_id)
            if item.get("priority") not in PRIORITY_ORDER:
                raise WorkflowError(f"Invalid priority for {slice_id}.", "SLICE_PLAN_INVALID")
            if item.get("changeIntent", "behavior_change") not in {
                "behavior_change", "behavior_preserving"
            }:
                raise WorkflowError(
                    f"Slice {slice_id} has invalid changeIntent.", "SLICE_PLAN_INVALID"
                )
            if not isinstance(item.get("userOutcome"), str) or not item["userOutcome"].strip():
                raise WorkflowError(f"Slice {slice_id} requires a user-observable outcome.", "SLICE_PLAN_INVALID")
            if not isinstance(item.get("implementationScope"), dict) or not item["implementationScope"]:
                raise WorkflowError(f"Slice {slice_id} requires implementationScope.", "SLICE_PLAN_INVALID")
            ac_ids = item.get("acIds")
            if (
                not isinstance(ac_ids, list)
                or not ac_ids
                or any(not isinstance(ac_id, str) or not ac_id.strip() for ac_id in ac_ids)
                or len(ac_ids) != len(set(ac_ids))
            ):
                raise WorkflowError(f"Slice {slice_id} requires unique string acIds.", "SLICE_PLAN_INVALID")
            for field in SLICE_PLAN_OPTIONAL_FIELDS:
                if field not in item:
                    continue
                value = item[field]
                if field == "coreFlows":
                    continue
                if field == "riskFlags":
                    if not isinstance(value, list) or any(
                        not isinstance(entry, str) or not entry.strip() for entry in value
                    ):
                        raise WorkflowError(
                            f"Slice {slice_id} field riskFlags must be an array of non-empty strings.",
                            "SLICE_PLAN_INVALID",
                        )
                    continue
                if field in {"scopeNotes", "deferredItems", "uncertaintyNotes"}:
                    if not isinstance(value, list) or any(
                        not isinstance(entry, str) or not entry.strip() for entry in value
                    ):
                        raise WorkflowError(
                            f"Slice {slice_id} field {field} must be an array of non-empty strings.",
                            "SLICE_PLAN_INVALID",
                        )
                elif not isinstance(value, str) or not value.strip():
                    raise WorkflowError(
                        f"Slice {slice_id} field {field} must be a non-empty string.",
                        "SLICE_PLAN_INVALID",
                    )
            if plan_version == "1.2":
                context_file = item.get("contextFile")
                if not isinstance(context_file, str) or not context_file.strip():
                    raise WorkflowError(f"Slice {slice_id} requires contextFile.", "SLICE_PLAN_INVALID")
                self.resolve_project_path(context_file, must_exist=context_file not in (generated_contexts or {}))
                core_flows = item.get("coreFlows")
                if not isinstance(core_flows, list) or not core_flows:
                    raise WorkflowError(f"Slice {slice_id} requires coreFlows.", "SLICE_PLAN_INVALID")
                flow_ids: set[str] = set()
                covered_ac_ids: set[str] = set()
                for flow in core_flows:
                    if not isinstance(flow, dict):
                        raise WorkflowError(f"Slice {slice_id} contains an invalid core flow.", "SLICE_PLAN_INVALID")
                    flow_required = {
                        "id", "acIds", "seamId", "entryPoint", "verificationCommand", "observableAssertions",
                    }
                    if not flow_required.issubset(flow) or set(flow) - (flow_required | {"input", "mode"}):
                        raise WorkflowError(
                            f"Slice {slice_id} core flow has invalid fields.", "SLICE_PLAN_INVALID"
                        )
                    flow_id = flow.get("id")
                    if not isinstance(flow_id, str) or re.fullmatch(r"CORE-[A-Z0-9-]+", flow_id) is None:
                        raise WorkflowError(f"Slice {slice_id} core flow id is invalid.", "SLICE_PLAN_INVALID")
                    if flow_id in flow_ids:
                        raise WorkflowError(f"Slice {slice_id} contains duplicate core flow ids.", "SLICE_PLAN_INVALID")
                    flow_ids.add(flow_id)
                    seam_id = flow.get("seamId")
                    if not isinstance(seam_id, str) or re.fullmatch(r"SEAM-[A-Z0-9-]+", seam_id) is None:
                        raise WorkflowError(f"Slice {slice_id} core flow seamId is invalid.", "SLICE_PLAN_INVALID")
                    flow_ac_ids = flow.get("acIds")
                    if not isinstance(flow_ac_ids, list) or not flow_ac_ids or any(
                        not isinstance(ac_id, str) or not ac_id.strip() for ac_id in flow_ac_ids
                    ) or len(flow_ac_ids) != len(set(flow_ac_ids)) or any(
                        ac_id not in ac_ids for ac_id in flow_ac_ids
                    ):
                        raise WorkflowError(
                            f"Slice {slice_id} core flow acIds must be a unique subset of the slice ACs.",
                            "SLICE_PLAN_INVALID",
                        )
                    if any(
                        not isinstance(flow.get(field), str) or not flow[field].strip()
                        for field in ("entryPoint", "verificationCommand")
                    ):
                        raise WorkflowError(
                            f"Slice {slice_id} core flow requires entryPoint and verificationCommand.",
                            "SLICE_PLAN_INVALID",
                        )
                    if not is_behavioral_core_command(
                        flow["verificationCommand"]
                    ):
                        raise WorkflowError(
                            f"Slice {slice_id} core flow must execute a behavioral command, not a static probe.",
                            "SLICE_PLAN_INVALID",
                        )
                    assertions = flow.get("observableAssertions")
                    if (
                        not isinstance(assertions, list)
                        or not assertions
                        or any(not isinstance(assertion, str) or not assertion.strip() for assertion in assertions)
                    ):
                        raise WorkflowError(
                            f"Slice {slice_id} core flow requires observableAssertions.",
                            "SLICE_PLAN_INVALID",
                        )
                    if "input" in flow and (
                        not isinstance(flow["input"], str) or not flow["input"].strip()
                    ):
                        raise WorkflowError(f"Slice {slice_id} core flow input is invalid.", "SLICE_PLAN_INVALID")
                    if flow.get("mode") not in {None, "real"}:
                        raise WorkflowError(f"Slice {slice_id} acceptance core flow must use real mode; mocks are auxiliary tests only.", "SLICE_PLAN_INVALID")
                    covered_ac_ids.update(flow_ac_ids)
                if covered_ac_ids != set(ac_ids):
                    raise WorkflowError(
                        f"Slice {slice_id} coreFlows must cover every owned acceptance criterion.",
                        "SLICE_PLAN_INCOMPLETE",
                    )
            seams = item.get("testSeams")
            if not isinstance(seams, list) or not seams:
                raise WorkflowError(f"Slice {slice_id} requires at least one test seam.", "SLICE_PLAN_INVALID")
            seam_ids = set()
            for seam in seams:
                if not isinstance(seam, dict) or not all(
                    isinstance(seam.get(key), str) and seam[key].strip()
                    for key in ("id", "kind", "entryPoint", "observableBehavior")
                ):
                    raise WorkflowError(f"Slice {slice_id} contains an invalid test seam.", "SLICE_PLAN_INVALID")
                if (
                    not isinstance(seam.get("testFiles"), list)
                    or not seam["testFiles"]
                    or any(not isinstance(path, str) or not path.strip() for path in seam["testFiles"])
                    or len(seam["testFiles"]) != len(set(seam["testFiles"]))
                ):
                    raise WorkflowError(
                        f"Slice {slice_id} test seam {seam.get('id')} requires unique testFiles.",
                        "SLICE_PLAN_INVALID",
                    )
                if seam["id"] in seam_ids:
                    raise WorkflowError(f"Slice {slice_id} contains duplicate seam ids.", "SLICE_PLAN_INVALID")
                seam_ids.add(seam["id"])
                if item.get("tddRequired") is True:
                    for test_file in seam["testFiles"]:
                        normalized_test_file = test_file.replace("\\", "/")
                        previous_owner = tdd_test_file_owners.get(normalized_test_file)
                        if previous_owner is not None and previous_owner != slice_id:
                            raise WorkflowError(
                                f"TDD test file {test_file} is shared by {previous_owner} and {slice_id}. "
                                "Each red-green test file must belong to one Slice; put cross-Slice checks "
                                "in QualityGate or use separate Slice-specific test files.",
                                "SLICE_PLAN_SHARED_TDD_FILE",
                            )
                        tdd_test_file_owners[normalized_test_file] = slice_id
            if plan_version == "1.2" and any(
                flow.get("seamId") not in seam_ids for flow in item.get("coreFlows", [])
            ):
                raise WorkflowError(
                    f"Slice {slice_id} core flows must reference planned seams.",
                    "SLICE_PLAN_INVALID",
                )
            for ac_id in ac_ids:
                if ac_id not in criteria:
                    raise WorkflowError(f"Slice {slice_id} references unknown AC: {ac_id}", "SLICE_PLAN_INVALID")
                if ac_id in ownership:
                    raise WorkflowError(
                        f"Acceptance criterion {ac_id} has multiple owner slices "
                        f"({ownership[ac_id]} and {slice_id}). Each AC must have exactly one owner; "
                        "during rework fold the fix into the existing owner or replace that owner "
                        "instead of appending a duplicate repair slice.",
                        "SLICE_PLAN_INVALID",
                    )
                ownership[ac_id] = slice_id
        system_ids: set[str] = set()
        profile_check_ids = {check["id"] for check in self.verification_profile()["checks"]}
        for flow in system_flows:
            required_flow = {
                "id", "ownerSliceId", "acIds", "testFile", "checkId", "observableAssertions"
            }
            if not isinstance(flow, dict) or set(flow) != required_flow:
                raise WorkflowError("Each systemFlow has invalid fields.", "SLICE_PLAN_INVALID")
            flow_id = flow.get("id")
            if not isinstance(flow_id, str) or re.fullmatch(r"SYSTEM-[A-Z0-9-]+", flow_id) is None:
                raise WorkflowError("systemFlow id must match SYSTEM-*.", "SLICE_PLAN_INVALID")
            if flow_id in system_ids:
                raise WorkflowError("systemFlow ids must be unique.", "SLICE_PLAN_INVALID")
            system_ids.add(flow_id)
            if flow.get("ownerSliceId") not in ids:
                raise WorkflowError("systemFlow ownerSliceId must reference a Slice.", "SLICE_PLAN_INVALID")
            ac_ids = flow.get("acIds")
            if (
                not isinstance(ac_ids, list)
                or not ac_ids
                or len(ac_ids) != len(set(ac_ids))
                or any(ac_id not in criteria for ac_id in ac_ids)
            ):
                raise WorkflowError("systemFlow acIds must reference unique frozen ACs.", "SLICE_PLAN_INVALID")
            test_file = flow.get("testFile")
            if (not isinstance(test_file, str) or not test_file.strip() or Path(test_file).is_absolute()
                    or re.match(r"^[A-Za-z]:", test_file) or ".." in test_file.replace("\\", "/").split("/")):
                raise WorkflowError("systemFlow testFile must be a project-relative path.", "SLICE_PLAN_INVALID")
            self.resolve_project_path(test_file)
            if flow.get("checkId") not in profile_check_ids:
                raise WorkflowError("systemFlow checkId must reference a verification profile check.", "SLICE_PLAN_INVALID")
            assertions = flow.get("observableAssertions")
            if not isinstance(assertions, list) or not assertions or any(
                not isinstance(value, str) or not value.strip() for value in assertions
            ):
                raise WorkflowError("systemFlow requires observableAssertions.", "SLICE_PLAN_INVALID")
        missing = sorted(set(criteria) - set(ownership))
        if missing:
            raise WorkflowError("Acceptance criteria without an owner slice: " + ", ".join(missing), "SLICE_PLAN_INCOMPLETE")
        known = set(ids)
        graph: dict[str, list[str]] = {}
        for item in slices:
            blockers = item.get("blockedBy")
            if not isinstance(blockers, list) or len(blockers) != len(set(blockers)):
                raise WorkflowError(f"Slice {item['id']} has invalid blockers.", "SLICE_PLAN_INVALID")
            if item["id"] in blockers or any(blocker not in known for blocker in blockers):
                raise WorkflowError(f"Slice {item['id']} has invalid blockers.", "SLICE_PLAN_INVALID")
            graph[item["id"]] = blockers
        visiting: set[str] = set()
        visited: set[str] = set()
        def visit(node: str) -> None:
            if node in visiting:
                raise WorkflowError("Slice dependency graph contains a cycle.", "SLICE_PLAN_CYCLE")
            if node in visited:
                return
            visiting.add(node)
            for blocker in graph[node]:
                visit(blocker)
            visiting.remove(node)
            visited.add(node)
        for node in graph:
            visit(node)
        if not any(item["priority"] == "P0" and not item["blockedBy"] for item in slices):
            raise WorkflowError(
                "Slice plan requires an unblocked P0 tracer slice: the workflow needs at least one "
                "slice with priority P0 and empty blockedBy that delivers a core flow end to end. "
                "Set priority P0 on the slice owning the first core flow (keep its blockedBy empty), "
                "then re-run --check-plan.",
                "SLICE_PLAN_NO_CORE_SLICE",
            )
        return plan

    def initialize_slices(self, state: dict[str, Any]) -> None:
        plan = self.validate_slice_plan(state)
        state["slicePlanFile"] = str(self.slice_plan_path(state).relative_to(self.project_root))
        state["slicePlanVersion"] = plan["version"]
        initialized = {
            item["id"]: {
                "status": "ready" if not item["blockedBy"] else "pending",
                "priority": item["priority"],
                "acIds": item["acIds"],
                "tddRequired": item["tddRequired"],
                "blockedBy": item["blockedBy"],
                "planVersion": plan["version"],
                "contextFile": item.get("contextFile"),
                "coreFlowIds": [flow["id"] for flow in item.get("coreFlows", [])],
                "riskFlags": item.get("riskFlags", []),
                "attempts": 0,
                "cycleAttempts": 0,
                "startedAt": None,
                "completedAt": None,
                "resultFile": None,
                "expectedResultFile": None,
                "durationMinutes": None,
                "error": None,
            }
            for item in plan["slices"]
        }
        previous_ids = set(state.get("slices") or {})
        snapshot_file = state.get("replanSnapshotFile")
        preserved: set[str] = set()
        preservation_skip_reason: str | None = None
        if isinstance(snapshot_file, str):
            try:
                snapshot = json.loads(
                    self.resolve_project_path(snapshot_file, must_exist=True).read_text(encoding="utf-8")
                )
                old_items = {
                    item["id"]: item
                    for item in snapshot.get("plan", {}).get("slices", [])
                    if isinstance(item, dict) and isinstance(item.get("id"), str)
                }
                old_states = snapshot.get("slices") if isinstance(snapshot.get("slices"), dict) else {}
                affected = set(snapshot.get("affectedSliceIds") or [])
                old_hash = snapshot.get("plan", {}).get("requirementHash")
                for item in plan["slices"]:
                    slice_id = item["id"]
                    old_state = old_states.get(slice_id)
                    old_item = old_items.get(slice_id)
                    if (
                        slice_id not in affected
                        and old_hash == plan.get("requirementHash")
                        and self.slice_system_flows(snapshot.get("plan", {}), slice_id)
                        == self.slice_system_flows(plan, slice_id)
                        and isinstance(old_state, dict)
                        and old_state.get("status") == "passed"
                        and isinstance(old_state.get("resultFile"), str)
                        and isinstance(old_item, dict)
                        and slice_definition_hash(old_item) == slice_definition_hash(item)
                    ):
                        preserved.add(slice_id)

                # A preserved Slice stays passed even when an upstream Slice is
                # only ready; the new attempt still requires passed blockers.
                for item in plan["slices"]:
                    slice_id = item["id"]
                    old_state = old_states.get(slice_id)
                    if isinstance(old_state, dict):
                        initialized[slice_id]["attempts"] = int(old_state.get("attempts", 0))
                        # A Slice whose attempt was never accepted keeps its
                        # staging baseline so unverified edits stay in scope for
                        # the next attempt's lint and regression. A passed Slice
                        # cleared it at commit time and must stay preservable.
                        if isinstance(old_state.get("sourceBaseline"), dict):
                            initialized[slice_id]["sourceBaseline"] = old_state["sourceBaseline"]
                    if slice_id in preserved:
                        initialized[slice_id].update(old_state)
                        initialized[slice_id].update(
                            {
                                "status": "passed",
                                "priority": item["priority"],
                                "acIds": item["acIds"],
                                "tddRequired": item["tddRequired"],
                                "blockedBy": item["blockedBy"],
                                "planVersion": plan["version"],
                                "contextFile": item.get("contextFile"),
                                "coreFlowIds": [flow["id"] for flow in item.get("coreFlows", [])],
                                "riskFlags": item.get("riskFlags", []),
                                "expectedResultFile": None,
                                "error": None,
                            }
                        )
            except (OSError, json.JSONDecodeError, WorkflowError, TypeError, ValueError) as exc:
                preserved = set()
                preservation_skip_reason = str(exc)

        for item in plan["slices"]:
            slice_id = item["id"]
            if slice_id in preserved:
                continue
            initialized[slice_id]["status"] = (
                "ready" if all(blocker in preserved for blocker in item.get("blockedBy", [])) else "pending"
            )
        state["slices"] = initialized
        pending = set(state.get("pendingRegressionSliceIds") or [])
        pending -= previous_ids - set(initialized)
        pending |= set(initialized) - preserved
        state["pendingRegressionSliceIds"] = sorted(pending)
        state["replanSnapshotFile"] = None
        if snapshot_file:
            if preservation_skip_reason:
                self.event(
                    state,
                    "replan.preservation_skipped",
                    {"snapshotFile": snapshot_file, "reason": preservation_skip_reason},
                )
            self.event(
                state,
                "replan.slices_reconciled",
                {
                    "preservedSliceIds": sorted(preserved),
                    "rerunSliceIds": sorted(set(initialized) - preserved),
                    "pendingRegressionSliceIds": sorted(pending),
                },
            )

    @staticmethod
    def slice_system_flows(plan: dict[str, Any], slice_id: str) -> list[Any]:
        """Execution-relevant system flows owned by a slice, order-independent."""

        flows = [
            flow
            for flow in plan.get("systemFlows", [])
            if isinstance(flow, dict) and flow.get("ownerSliceId") == slice_id
        ]
        return sorted(flows, key=lambda flow: str(flow.get("id")))

    def read_test_evidence(
        self,
        state: dict[str, Any],
        slice_id: str,
        ac_id: str,
        seam_id: str,
        path_value: str,
        phase: str,
    ) -> dict[str, Any]:
        path = self.resolve_project_path(path_value, must_exist=True)
        try:
            evidence = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Test evidence is unreadable: {path_value}: {exc}", "TDD_EVIDENCE_INVALID") from exc
        if not isinstance(evidence, dict) or "seamId" not in evidence:
            raise WorkflowError(
                f"Test evidence uses the old AC-level format; recapture it for seam {seam_id}: {path_value}",
                "TDD_EVIDENCE_FORMAT_INVALID",
            )
        expected = {
            "workflowId": state["workflowId"],
            "requirementHash": state["requirement"].get("hash"),
            "sliceId": slice_id,
            "acceptanceCriterion": ac_id,
            "seamId": seam_id,
            "phase": phase,
        }
        if not isinstance(evidence, dict) or any(evidence.get(key) != value for key, value in expected.items()):
            raise WorkflowError(f"Test evidence identity mismatch: {path_value}", "TDD_EVIDENCE_INVALID")
        plan = self.validate_slice_plan(state)
        planned_slice = next((item for item in plan["slices"] if item.get("id") == slice_id), None)
        planned_seam = next(
            (
                seam
                for seam in (planned_slice or {}).get("testSeams", [])
                if isinstance(seam, dict) and seam.get("id") == seam_id
            ),
            None,
        )
        if not isinstance(planned_seam, dict):
            raise WorkflowError(f"Test evidence references an unplanned seam: {seam_id}", "TDD_EVIDENCE_INVALID")
        evidence_dir = (self.resolve_project_path(str(Path(state["planDir"]) / "evidence" / slice_id))).resolve()
        expected_stem = f"{safe_filename_part(ac_id)}-{safe_filename_part(seam_id)}-{safe_filename_part(phase)}"
        stem_pattern = rf"{re.escape(expected_stem)}(?:-run-[A-Za-z0-9_.-]+)?"
        if path.parent != evidence_dir or re.fullmatch(rf"{stem_pattern}\.json", path.name) is None:
            raise WorkflowError(
                f"Test evidence filename does not match its identity: {path_value}",
                "TDD_EVIDENCE_INVALID",
            )
        output = evidence.get("outputFile")
        test_file = evidence.get("testFile")
        if not isinstance(output, str) or not isinstance(test_file, str):
            raise WorkflowError(f"Test evidence paths are invalid: {path_value}", "TDD_EVIDENCE_INVALID")
        output_path = self.resolve_project_path(output, must_exist=True)
        test_path = self.resolve_project_path(test_file, must_exist=True)
        declared_test_files = {
            str(self.resolve_project_path(value)).replace("\\", "/")
            for value in planned_seam.get("testFiles", [])
            if isinstance(value, str)
        }
        if str(test_path).replace("\\", "/") not in declared_test_files:
            raise WorkflowError(
                f"Test evidence file is not declared by seam {seam_id}: {test_file}",
                "TDD_EVIDENCE_INVALID",
            )
        if output_path.parent != evidence_dir or re.fullmatch(rf"{stem_pattern}\.log", output_path.name) is None:
            raise WorkflowError(
                f"Test evidence outputFile does not match its identity: {path_value}",
                "TDD_EVIDENCE_INVALID",
            )
        raw_hash_matches = sha256_file(test_path) == evidence.get("testFileSha256")
        semantic_hash = evidence.get("testFileSemanticSha256")
        semantic_hash_matches = (
            isinstance(semantic_hash, str)
            and semantic_hash == semantic_sha256_file(test_path)
        )
        if not raw_hash_matches and not semantic_hash_matches:
            if phase == "red":
                repair_message = (
                    f"Historical red evidence no longer matches its recorded test file: {test_file}. "
                    "Recapture red only when that planned test or its expected behavior changed; "
                    "do not rewrite its hash or request a global replan."
                )
            else:
                repair_message = (
                    f"Current {phase} evidence no longer matches its recorded test file: {test_file}. "
                    f"Recapture {phase} with capture-check.py for the current Slice attempt."
                )
            raise WorkflowError(
                repair_message,
                "TDD_EVIDENCE_REPAIR_REQUIRED",
            )
        if not isinstance(evidence.get("command"), list) or not evidence["command"]:
            raise WorkflowError(f"Test evidence command is missing: {path_value}", "TDD_EVIDENCE_INVALID")
        if not isinstance(evidence.get("testName"), str) or not evidence["testName"].strip():
            raise WorkflowError(f"Test evidence testName is missing: {path_value}", "TDD_EVIDENCE_INVALID")
        if phase == "red":
            if evidence.get("exitCode") == 0 or not evidence.get("expectedFailure"):
                raise WorkflowError("Red evidence must contain the expected non-zero behavior failure.", "TDD_RED_INVALID")
            output_text = output_path.read_text(encoding="utf-8", errors="replace").lower()
            infrastructure_markers = (
                "cannot find module", "module not found", "syntaxerror", "failed to load config",
                "eaddrinuse", "connection refused", "command not found", "is not recognized",
            )
            if any(marker in output_text for marker in infrastructure_markers):
                raise WorkflowError("Red evidence is an environment/import failure, not a behavior failure.", "TDD_RED_INVALID")
        elif evidence.get("exitCode") != 0:
            raise WorkflowError(f"{phase} evidence must have exitCode=0.", "TDD_GREEN_INVALID")
        return evidence

    def validate_result_fields(self, state, result, required, allowed):
        """Collect independent structural and finding defects before dependent validation."""
        if not isinstance(result, dict):
            raise WorkflowError("Result must be an object.", "RESULT_INVALID")
        errors = []
        def add(field, message, *, expected=None, actual=None, correction=None):
            detail = {"code": "RESULT_INVALID", "field": field, "message": message}
            if expected is not None:
                detail["expected"] = expected
            if actual is not None:
                detail["actual"] = actual
            if correction is not None:
                detail["correction"] = correction
            errors.append(detail)
        for field in sorted(required - result.keys()):
            add(field, f"Result missing field: {field}.", expected="field present", actual="<missing>",
                correction=f"add {field} using the dispatched result schema")
        for field in sorted(result.keys() - allowed):
            add(field, f"Result contains unknown field: {field}.", expected="declared result field",
                actual=field, correction=f"remove {field} or use the dispatched result schema")
        for field in ("workflowId", "requirementHash", "stage", "sliceId", "agent", "summary"):
            if field in result and (not isinstance(result[field], str) or not result[field].strip()):
                add(field, f"Result {field} must be a non-empty string.", expected="non-empty string",
                    actual=result[field], correction=f"provide a non-empty {field}")
        if "attempt" in result and (type(result["attempt"]) is not int or result["attempt"] < 1):
            add("attempt", "Result attempt must be a positive integer.", expected="integer >= 1",
                actual=result["attempt"], correction="copy attempt from activeDispatch")
        for field in ("artifacts", "checks", "findings", "acIds", "verificationEvidence", "unrelatedFailures", "blockingFailures"):
            if field in result and not isinstance(result[field], list):
                add(field, f"Result {field} must be an array.", expected="array", actual=result[field],
                    correction=f"write {field} as an array")
        if "status" in result and result["status"] not in ("passed", "failed", "blocked"):
            add("status", "Result status must be passed, failed, or blocked.",
                expected=["passed", "failed", "blocked"], actual=result["status"],
                correction="use a status from the dispatched result schema")
        actions = ("continue", "rework", "block", "replan") if "sliceId" in required else ("continue", "rework", "block", "retry")
        if "nextAction" in result and result["nextAction"] not in actions:
            add("nextAction", "Result nextAction must be one of: " + ", ".join(actions),
                expected=list(actions), actual=result["nextAction"],
                correction="use the route allowed for this result type")
        if isinstance(result.get("findings"), list):
            for index, finding in enumerate(result["findings"]):
                try:
                    self.validate_finding(state, finding)
                except WorkflowError as exc:
                    for detail in exc.details:
                        field = detail.get("field", "")
                        finding_id = (
                            finding.get("id")
                            if isinstance(finding, dict) and isinstance(finding.get("id"), str)
                            and finding.get("id", "").strip()
                            else "unknown"
                        )
                        message = detail.get("message", "Finding is invalid.")
                        if not message.startswith(f"Finding {finding_id}:"):
                            message = f"Finding {finding_id}: {message}"
                        errors.append({
                            **detail,
                            "field": f"findings[{index}]" + (f".{field}" if field else ""),
                            "message": message,
                        })
        if errors:
            raise WorkflowError("; ".join(item["message"] for item in errors), details=errors)

    def validate_finding(self, state: dict[str, Any], finding: Any) -> None:
        """Validate the routing contract before a finding can affect state."""
        if not isinstance(finding, dict):
            raise WorkflowError(
                'Finding unknown: must be an object.',
                'REWORK_FINDING_INVALID',
                details=[{
                    'code': 'REWORK_FINDING_INVALID',
                    'field': '',
                    'message': 'Finding unknown: must be an object.',
                }],
            )
        errors: list[dict[str, Any]] = []
        raw_id = finding.get('id')
        finding_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else 'unknown'

        def add(field: str, message: str) -> None:
            errors.append({
                'code': 'REWORK_FINDING_INVALID',
                'field': field,
                'message': f'Finding {finding_id}: {message}',
            })

        required = {'id', 'severity', 'changeType', 'preexisting', 'disposition', 'ownerSliceId', 'affectedSliceIds'}
        if finding.get('disposition') == 'informational':
            required = {'id', 'disposition'}
            finding = {'severity': 'info', 'changeType': 'documentation', 'preexisting': False,
                       'ownerSliceId': None, 'affectedSliceIds': [], **finding}
        missing = sorted(required - finding.keys())
        for field in missing:
            add(field, f"missing field {field}. ownerSliceId must be explicit (null for non-actionable); affectedSliceIds must be an array. Valid Slice IDs: {', '.join(state['slices'])}.")
        if 'route_rework' in finding:
            add('route_rework', 'routing is coordinator-owned; findings must be declarative.')
        declared_files = finding.get('files')
        if 'files' in finding and finding.get('disposition') != 'actionable':
            add('files', 'only actionable findings may declare files; omit files for informational and external_blocker findings.')
        elif 'files' in finding:
            if not isinstance(declared_files, list):
                add('files', 'must be an array of existing repository-relative paths.')
            else:
                seen_files: set[str] = set()
                for file_value in declared_files:
                    if not isinstance(file_value, str) or not file_value.strip():
                        add('files', 'must contain non-empty repository-relative paths.')
                        continue
                    normalized = file_value.replace('\\', '/')
                    if Path(normalized).is_absolute():
                        add('files', f'must be a relative repository path: {file_value}.')
                        continue
                    try:
                        resolved = self.resolve_project_path(normalized, must_exist=True)
                    except WorkflowError:
                        add('files', f'must be an existing repository path: {file_value}.')
                        continue
                    if not resolved.is_file():
                        add('files', f'must reference a file: {file_value}.')
                        continue
                    if normalized in seen_files:
                        add('files', f'must be unique: {file_value}.')
                    seen_files.add(normalized)
        if not isinstance(finding.get('id'), str) or not finding['id'].strip():
            add('id', 'requires a non-empty id.')
        if finding.get('severity') not in tuple(FINDING_SEVERITIES):
            add('severity', 'has invalid severity. Allowed: ' + ', '.join(sorted(FINDING_SEVERITIES)) + '.')
        if finding.get('changeType') not in tuple(FINDING_CHANGE_TYPES):
            add('changeType', 'has invalid changeType. Allowed: ' + ', '.join(sorted(FINDING_CHANGE_TYPES)) + '.')
        summary = finding.get('summary') or finding.get('title')
        if not isinstance(summary, str) or not summary.strip():
            add('summary', 'requires summary or title.')
        if not isinstance(finding.get('preexisting'), bool):
            add('preexisting', 'requires boolean preexisting.')
        disposition = finding.get('disposition')
        if disposition not in tuple(FINDING_DISPOSITIONS):
            add('disposition', 'has invalid disposition.')
        if disposition == 'actionable' and finding.get('severity') not in ('P0', 'P1'):
            add('severity', 'only P0/P1 findings may be actionable.')
        if finding.get('severity') in ('P2', 'P3', 'info') and disposition != 'informational':
            add('disposition', 'P2/P3/info findings must be informational.')
        if finding.get('changeType') == 'documentation' and disposition != 'informational':
            add('disposition', 'documentation findings must be informational.')
        affected = finding.get('affectedSliceIds')
        if not isinstance(affected, list):
            add('affectedSliceIds', 'requires an array of unique Slice IDs.')
        else:
            seen_affected: set[str] = set()
            for item in affected:
                if not isinstance(item, str):
                    add('affectedSliceIds', 'must contain only string Slice IDs.')
                    continue
                if item in seen_affected:
                    add('affectedSliceIds', f'must be unique: {item}.')
                seen_affected.add(item)
            if any(isinstance(item, str) and item not in state['slices'] for item in affected):
                add('affectedSliceIds', 'contains an invalid Slice ID.')
        owner = finding.get('ownerSliceId')
        if owner is not None and (not isinstance(owner, str) or owner not in state['slices']):
            add('ownerSliceId', 'has an invalid ownerSliceId.')
        if disposition in ('external_blocker', 'informational') and (owner is not None or affected):
            add('disposition', f'{disposition} findings cannot claim a slice or request rework.')
        if disposition == 'actionable' and finding.get('changeType') not in ('scope', 'contract') and (not isinstance(owner, str)):
            add('ownerSliceId', 'actionable finding requires ownerSliceId.')
        if errors:
            raise WorkflowError('; '.join((item['message'] for item in errors)), details=errors)

    def validate_runner_failure(
        self, state: dict[str, Any], result: dict[str, Any], dispatch: dict[str, Any]
    ) -> dict[str, Any]:
        """Verify the terminal machine bundle and return it.

        This validates the machine record only: identity, hash, log, runnerError
        and the failure summary it actually carries. Findings keep their own
        source contract and are routed by ``validate_quality_findings`` on both
        the normal and the interrupted path, so a terminated runner never turns a
        review finding into a machine failure or the other way round.
        """

        if result["status"] not in {"failed", "blocked"}:
            raise WorkflowError("Runner failure cannot pass verification.", "RESULT_EVIDENCE_INCOMPLETE")
        if (len(result["checks"]) != 2
                or {item.get("name") for item in result["checks"]} != QUALITY_GATE_CHECKS):
            raise WorkflowError(
                "A terminated runner still requires both QualityGate checks.", "RESULT_EVIDENCE_INCOMPLETE"
            )
        check = next(item for item in result["checks"] if item.get("name") == "system-verification")
        if check.get("runnerFailure") is not True:
            raise WorkflowError("Runner failure requires runnerFailure on the machine check.", "RESULT_EVIDENCE_INCOMPLETE")
        if (check.get("name") != "system-verification" or check.get("scope") != "system"
                or check.get("command") != "node workflow/runner/run-system-verification.mjs" or check.get("passed") is not False
                or check.get("exitCode") not in {1, 2, 130, 143}
                or check.get("evidence") != dispatch.get("evidenceFile")):
            raise WorkflowError("Invalid runner failure check.", "RESULT_EVIDENCE_INCOMPLETE")
        evidence = self.resolve_project_path(check["evidence"], must_exist=True)
        if sha256_file(evidence) != check.get("evidenceSha256"):
            raise WorkflowError("Runner failure evidence hash mismatch.", "ARTIFACT_HASH_MISMATCH")
        bundle = json.loads(evidence.read_text(encoding="utf-8"))
        if not isinstance(bundle, dict) or not (
            bundle.get("version") == 2 and bundle.get("scope") == "system"
            and bundle.get("workflowId") == state["workflowId"]
            and bundle.get("requirementHash") == state["requirement"]["hash"]
            and bundle.get("stage") == "QualityGate" and bundle.get("attempt") == dispatch["attempt"]
            and bundle.get("profileFile") == "verification-profile.json"
            and bundle.get("slicePlanFile") == state.get("slicePlanFile")
            and bundle.get("status") == "failed" and bundle.get("executionState") == "error"
            and isinstance(bundle.get("runnerError"), dict)
            and bundle["runnerError"].get("code") in {"runner_error", "interrupted"}
            and isinstance(bundle.get("checks"), list) and bundle.get("endedAt")
            and bundle.get("logFile") == str(Path(check["evidence"]).with_suffix(".log")).replace("\\", "/")
        ):
            raise WorkflowError("Runner failure evidence is not a terminal record for this dispatch.", "RESULT_EVIDENCE_INCOMPLETE")
        self.resolve_project_path(bundle["logFile"], must_exist=True)
        if bundle["runnerError"]["code"] == "runner_error" and result["status"] != "failed":
            raise WorkflowError("Repository runner errors must be reported as failed, not external blockers.", "RESULT_FINDING_ROUTE_INVALID")
        return bundle

    def validate_finding_route(self, result: dict[str, Any]) -> None:
        """Keep result status/nextAction aligned with declarative finding disposition."""

        findings = result.get("findings")
        if not isinstance(findings, list):
            return
        errors: list[dict[str, Any]] = []

        def finding_id(item: Any) -> str:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
                return item["id"].strip()
            return "unknown"

        def add(
            field: str,
            message: str,
            *,
            code: str = "RESULT_FINDING_ROUTE_INVALID",
            expected: Any = None,
            actual: Any = None,
            correction: str | None = None,
        ) -> None:
            detail = {"code": code, "field": field, "message": message}
            if expected is not None:
                detail["expected"] = expected
            if actual is not None:
                detail["actual"] = actual
            if correction is not None:
                detail["correction"] = correction
            errors.append(detail)

        actionable = [
            (index, item) for index, item in enumerate(findings)
            if isinstance(item, dict) and item.get("disposition") == "actionable"
        ]
        external = [
            (index, item) for index, item in enumerate(findings)
            if isinstance(item, dict) and item.get("disposition") == "external_blocker"
        ]
        if result["nextAction"] == "retry":
            # Any QualityGate check may fail technically: the runner, the
            # profile, or the review itself. Retry needs no machine failure.
            if (result.get("stage") != "QualityGate" or result.get("status") != "failed"
                    or actionable or external
                    or not any(check.get("passed") is False for check in result.get("checks", []))):
                add(
                    "nextAction",
                    "Retry requires a failed QualityGate check without business rework or external blockers.",
                    expected="failed QualityGate with a failed check and no actionable/external findings",
                    actual={"stage": result.get("stage"), "status": result.get("status"),
                            "actionableFindingIds": [finding_id(item) for _, item in actionable],
                            "externalFindingIds": [finding_id(item) for _, item in external]},
                    correction="use failed/retry only for a technical QualityGate check failure",
                )
        if result["nextAction"] == "rework" and not actionable:
            add(
                "nextAction", "Rework requires at least one actionable finding.",
                code="REWORK_NO_ACTIONABLE_FINDINGS",
                expected="at least one actionable finding",
                actual=[],
                correction="record the real P0/P1 repository finding, or use replan/block as applicable",
            )
        if result["nextAction"] == "block" and not external:
            add(
                "nextAction", "Block requires at least one external_blocker finding.",
                code="BLOCK_NO_EXTERNAL_FINDING",
                expected="at least one external_blocker finding",
                actual=[],
                correction="record the verified external condition before using block",
            )
        if result["nextAction"] == "block" and actionable:
            for index, item in actionable:
                add(
                    f"findings[{index}].disposition",
                    f"Finding {finding_id(item)}: repo-actionable findings must use rework, not block.",
                    code="BLOCK_HAS_ACTIONABLE_FINDING",
                    expected="no actionable findings",
                    actual={"id": finding_id(item), "disposition": "actionable"},
                    correction="use failed/rework for a repository finding; reserve block for external_blocker",
                )
        if result["nextAction"] == "continue":
            for index, item in actionable + external:
                add(
                    f"findings[{index}].disposition",
                    f"Finding {finding_id(item)}: continue results may contain informational findings only.",
                    expected="informational",
                    actual={"id": finding_id(item), "disposition": item.get("disposition")},
                    correction="use failed/rework or blocked/block when the finding requires action",
                )
        if errors:
            raise WorkflowError('; '.join(item['message'] for item in errors), details=errors)

    def validate_verification_evidence(
        self, state: dict[str, Any], result: dict[str, Any], planned_slice: dict[str, Any]
    ) -> None:
        evidence_entries = result.get("verificationEvidence")
        if not isinstance(evidence_entries, list) or not evidence_entries:
            raise WorkflowError(
                "A passed slice requires one canonical verification record per planned core flow.",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        planned = {flow["id"]: flow for flow in planned_slice["coreFlows"]}
        seen: set[str] = set()
        covered_ac_ids: set[str] = set()
        has_red_green = False
        has_characterization = False
        for entry in evidence_entries:
            if not isinstance(entry, dict):
                raise WorkflowError("verificationEvidence entries must be objects.", "RESULT_EVIDENCE_INCOMPLETE")
            flow_id = entry.get("id")
            if flow_id in seen or flow_id not in planned:
                raise WorkflowError("verificationEvidence does not match the slice plan.", "RESULT_EVIDENCE_INCOMPLETE")
            seen.add(flow_id)
            if entry.get("status") not in CORE_FLOW_STATUSES:
                raise WorkflowError("verificationEvidence has an invalid status.", "RESULT_EVIDENCE_INCOMPLETE")
            if entry.get("status") != "passed" or entry.get("exitCode") != 0:
                raise WorkflowError(
                    f"Core flow {flow_id} did not pass with exitCode=0.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            planned_flow = planned[flow_id]
            if entry.get("acIds") != planned_flow.get("acIds"):
                raise WorkflowError(
                    f"Core flow {flow_id} AC coverage does not match the slice plan.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            if entry.get("seamId") != planned_flow.get("seamId"):
                raise WorkflowError(
                    f"Core flow {flow_id} seam does not match the slice plan.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            covered_ac_ids.update(entry["acIds"])
            command = entry.get("command")
            expected_command = planned_flow.get("verificationCommand")
            if (
                not isinstance(command, str)
                or not command.strip()
                or normalize_command(command) != normalize_command(str(expected_command))
            ):
                raise WorkflowError(
                    f"Core flow {flow_id} evidence command does not match its planned verificationCommand.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            evidence = entry.get("evidence")
            if not isinstance(evidence, str) or not evidence.strip():
                raise WorkflowError(
                    f"Core flow {flow_id} requires an evidence file.", "RESULT_EVIDENCE_INCOMPLETE"
                )
            evidence_path = self.resolve_project_path(evidence, must_exist=True)
            try:
                machine_evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkflowError(
                    f"Core flow {flow_id} evidence must be a readable machine record: {evidence}",
                    "RESULT_EVIDENCE_INCOMPLETE",
                ) from exc
            if not isinstance(machine_evidence, dict):
                raise WorkflowError(
                    f"Core flow {flow_id} evidence must be a JSON object.", "RESULT_EVIDENCE_INCOMPLETE"
                )
            if 'flows' in machine_evidence:
                covered = machine_evidence['flows']
                if not isinstance(covered, list) or sum(isinstance(f, dict) and f.get('coreFlowId') == flow_id for f in covered) != 1:
                    raise WorkflowError('Batch evidence does not uniquely cover this flow.', 'RESULT_EVIDENCE_INCOMPLETE')
                matched = next(f for f in covered if isinstance(f, dict) and f.get('coreFlowId') == flow_id)
                machine_evidence = {**machine_evidence, 'coreFlowId': matched['coreFlowId'],
                                    'entryPoint': matched.get('entryPoint'), 'observableAssertions': matched.get('observableAssertions')}
            identity = {
                "workflowId": state["workflowId"],
                "requirementHash": state["requirement"]["hash"],
                "sliceId": result["sliceId"],
                "coreFlowId": flow_id,
                "entryPoint": planned_flow.get("entryPoint"),
                "observableAssertions": planned_flow.get("observableAssertions"),
                "command": command,
                "exitCode": 0,
                "status": "passed",
            }
            mismatched = [key for key, value in identity.items() if machine_evidence.get(key) != value]
            if mismatched:
                capture = shlex.join([
                    "python", "workflow/core/capture-core-flow.py",
                    "--workflow-id", state["workflowId"], "--slice", result["sliceId"],
                    "--core-flow", flow_id, "--run-id", "repair-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f"),
                ])
                raise WorkflowError(
                    f"Core flow {flow_id} evidence identity does not match the executed command.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                    details=[{"code": "RESULT_EVIDENCE_INCOMPLETE", "field": "verificationEvidence",
                              "message": f"Core flow {flow_id} has mismatched machine identity: {', '.join(mismatched)}.",
                              "expected": {key: identity[key] for key in mismatched},
                              "actual": {key: machine_evidence.get(key) for key in mismatched},
                              "captureCommand": capture,
                              "correction": "After confirming the old executor exited, run captureCommand on current source. Preserve the old result and use only the successful capture's real path and fields; then validate the result again. A regression record cannot substitute for core-flow evidence."}],
                )
            output_file = machine_evidence.get("outputFile")
            if not isinstance(output_file, str):
                raise WorkflowError(
                    f"Core flow {flow_id} evidence is missing outputFile.", "RESULT_EVIDENCE_INCOMPLETE"
                )
            output_path = self.resolve_project_path(output_file, must_exist=True)
            self.validate_core_flow_inputs(state, flow_id, machine_evidence, output_path)
            mode = entry.get("mode")
            if mode == "red-green":
                has_red_green = True
                red_path = entry.get("redEvidence")
                if not isinstance(red_path, str) or not red_path.strip():
                    raise WorkflowError("Red-green verification requires redEvidence.", "TDD_EVIDENCE_INVALID")
                primary_ac = entry["acIds"][0]
                red = self.read_test_evidence(
                    state, result["sliceId"], primary_ac, entry["seamId"], red_path, "red"
                )
                if red.get("testName") != entry.get("testName") or red.get("testFile") != entry.get("testFile"):
                    raise WorkflowError(
                        "Red evidence must match the canonical verification test.",
                        "TDD_EVIDENCE_INVALID",
                    )
            elif mode == "characterization":
                has_characterization = True
                before_path = entry.get("beforeEvidence")
                after_path = entry.get("afterEvidence")
                if not all(isinstance(path, str) and path.strip() for path in (before_path, after_path)):
                    raise WorkflowError(
                        "Characterization verification requires beforeEvidence and afterEvidence.",
                        "TDD_EVIDENCE_INVALID",
                    )
                primary_ac = entry["acIds"][0]
                before = self.read_test_evidence(
                    state, result["sliceId"], primary_ac, entry["seamId"], before_path, "characterization-before"
                )
                after = self.read_test_evidence(
                    state, result["sliceId"], primary_ac, entry["seamId"], after_path, "characterization-after"
                )
                identity_fields = ("testName", "testFile", "command")
                if any(before.get(field) != after.get(field) for field in identity_fields):
                    raise WorkflowError(
                        "Characterization before/after evidence must execute the same test.",
                        "TDD_EVIDENCE_INVALID",
                    )
                if before.get("testName") != entry.get("testName") or before.get("testFile") != entry.get("testFile"):
                    raise WorkflowError(
                        "Characterization evidence must match the canonical verification test.",
                        "TDD_EVIDENCE_INVALID",
                    )
            elif mode != "verification":
                raise WorkflowError("Verification evidence mode is invalid.", "TDD_EVIDENCE_INVALID")
        if seen != set(planned):
            missing = ", ".join(sorted(set(planned) - seen))
            raise WorkflowError(
                f"verificationEvidence is missing planned flows: {missing}.",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        if covered_ac_ids != set(planned_slice["acIds"]):
            raise WorkflowError(
                "Canonical verification evidence does not cover every Slice AC.",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        change_intent = planned_slice.get("changeIntent", "behavior_change")
        required_evidence_present = (
            has_characterization if change_intent == "behavior_preserving" else has_red_green
        )
        # TDD is a Slice strategy, not a requirement to manufacture a new red
        # record on every attempt.  The first implementation attempt must prove
        # the selected strategy; later technical redispatches and rework attempts
        # still validate their current-source green evidence, but may reuse the
        # applicable red/characterization record already attached to the Slice.
        dispatch_attempt = (state.get("activeDispatch") or {}).get("attempt", result.get("attempt"))
        requires_strategy_evidence = (
            planned_slice.get("tddRequired") is True
            and int(dispatch_attempt or result.get("attempt", 1)) == 1
        )
        if requires_strategy_evidence and not required_evidence_present:
            raise WorkflowError(
                "A TDD-required behavior change needs one red-green tracer test; a behavior-preserving "
                "Slice needs one characterization before/after pair on the first implementation attempt.",
                "TDD_EVIDENCE_INCOMPLETE",
            )

    def validate_core_flow_inputs(
        self,
        state: dict[str, Any],
        flow_id: str,
        machine_evidence: dict[str, Any],
        output_path: Path,
    ) -> None:
        """Bind a green record to this attempt and to the input it actually ran on.

        Without this, a Slice could reuse a previous attempt's green record: the
        command and identity would still match while the source had changed.
        """

        dispatch = state.get("activeDispatch") or {}
        if machine_evidence.get("attempt") != dispatch.get("attempt"):
            raise WorkflowError(
                f"Core flow {flow_id} evidence belongs to another attempt; capture it again.",
                "RESULT_EVIDENCE_STALE",
            )
        before = machine_evidence.get("beforeSnapshot")
        after = machine_evidence.get("afterSnapshot")
        if not isinstance(before, dict) or not isinstance(after, dict):
            raise WorkflowError(
                f"Core flow {flow_id} evidence has no execution snapshot; capture it again.",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        drifted = sorted(
            name for name in set(before) | set(after) if before.get(name) != after.get(name)
        )
        if drifted:
            raise WorkflowError(
                f"Core flow {flow_id} changed tracked source while it ran: " + ", ".join(drifted),
                "RESULT_EVIDENCE_STALE",
            )
        current = source_snapshot(self.project_root)
        changed_since = sorted(
            name for name in set(after) | set(current) if after.get(name) != current.get(name)
        )
        if changed_since:
            raise WorkflowError(
                f"Source changed after core flow {flow_id} ran: " + ", ".join(changed_since)
                + "; rerun capture-core-flow.py for this core flow.",
                "RESULT_EVIDENCE_STALE",
            )
        recorded_hash = machine_evidence.get("outputSha256")
        if not isinstance(recorded_hash, str) or sha256_file(output_path) != recorded_hash:
            raise WorkflowError(
                f"Core flow {flow_id} log no longer matches its record.", "RESULT_EVIDENCE_STALE"
            )

    def validate_slice_result(self, slice_id: str, result_file: str, *, candidate: Any = None) -> dict[str, Any]:
        state = self.require_state()
        if state.get("version") != VERSION:
            raise WorkflowError("Slice results require a v4 workflow.", "WORKFLOW_VERSION_MISMATCH")
        result_path = self.resolve_project_path(result_file, must_exist=candidate is None)
        try:
            result = candidate if candidate is not None else json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Invalid slice-result JSON: {exc}", "RESULT_INVALID_JSON") from exc
        required = {
            "workflowId", "requirementHash", "sliceId", "agent", "attempt", "status", "summary",
            "acIds", "artifacts", "verificationEvidence", "localChecks", "findings", "nextAction",
        }
        optional = {
            "unrelatedFailures",
            "blockingFailures",
        }
        allowed = required | optional
        self.validate_result_fields(state, result, required, allowed)
        dispatch = state.get("activeDispatch") or {}
        slice_state = state.get("slices", {}).get(slice_id) or {}
        actual_rel = str(result_path.relative_to(self.project_root))
        # The executor identity must stay distinguishable; never drop the check to
        # let the main agent submit without an identity.
        identity = (
            result.get("workflowId") == state["workflowId"]
            and result.get("requirementHash") == state["requirement"].get("hash")
            and result.get("sliceId") == slice_id == dispatch.get("sliceId")
            and result.get("agent") in SLICE_EXECUTION_AGENTS
            and result.get("agent") == dispatch.get("agent")
            and result.get("attempt") == dispatch.get("attempt")
            and actual_rel == dispatch.get("resultFile")
        )
        if not identity:
            raise WorkflowError("Slice result does not match active dispatch.", "RESULT_STALE_OR_MISMATCHED")
        if result.get("status") not in {"passed", "failed", "blocked"}:
            raise WorkflowError("Invalid slice result status.", "RESULT_INVALID")
        if result.get("nextAction") not in {"continue", "rework", "block", "replan"}:
            raise WorkflowError("Invalid slice nextAction.", "RESULT_INVALID")
        if result["status"] == "passed" and result["nextAction"] != "continue":
            raise WorkflowError("Passed slice results must continue.", "RESULT_INVALID")
        if result["status"] != "passed" and result["nextAction"] == "continue":
            raise WorkflowError("Only passed slice results may continue.", "RESULT_INVALID")
        if result["status"] == "blocked" and result["nextAction"] != "block":
            raise WorkflowError("Blocked slice results must use nextAction=block.", "RESULT_INVALID")
        if result["nextAction"] == "block" and result["status"] != "blocked":
            raise WorkflowError("Slice nextAction=block requires status=blocked.", "RESULT_INVALID")
        if result["nextAction"] in {"rework", "replan"} and result["status"] != "failed":
            raise WorkflowError("Slice rework/replan requires status=failed.", "RESULT_INVALID")
        if result.get("acIds") != slice_state.get("acIds"):
            raise WorkflowError("Slice result acIds do not match the slice plan.", "RESULT_INVALID")
        plan = self.validate_slice_plan(state)
        planned_slice = next(item for item in plan["slices"] if item["id"] == slice_id)
        if result["nextAction"] != "replan":
            self.validate_finding_route(result)
        for index, artifact in enumerate(result.get("artifacts", [])):
            path_value = artifact.get("path") if isinstance(artifact, dict) else None
            if not isinstance(path_value, str):
                raise WorkflowError(
                    "Each slice artifact requires path.",
                    details=[{
                        "code": "RESULT_INVALID",
                        "field": f"artifacts[{index}].path",
                        "expected": "non-empty repository-relative path",
                        "actual": path_value,
                        "correction": "add the real artifact path from the Slice handoff",
                        "message": "Each slice artifact requires path.",
                    }],
                )
            artifact_path = self.resolve_project_path(path_value, must_exist=True)
            if artifact.get("sha256") and sha256_file(artifact_path) != artifact["sha256"]:
                raise WorkflowError(f"Artifact sha256 mismatch: {path_value}", "ARTIFACT_HASH_MISMATCH")

        for field in ("verificationEvidence", "unrelatedFailures", "blockingFailures"):
            if field in result and not isinstance(result[field], list):
                raise WorkflowError(f"Slice result {field} must be an array.", "RESULT_INVALID")
        for field in ("unrelatedFailures", "blockingFailures"):
            if any(not isinstance(finding, dict) for finding in result.get(field, [])):
                raise WorkflowError(f"Slice result {field} entries must be objects.", "RESULT_INVALID")
        if result["status"] == "passed" and result.get("blockingFailures"):
            raise WorkflowError("Passed slice contains blocking failures.", "RESULT_BLOCKED")
        self.validate_local_checks(state, result, dispatch, planned_slice)
        if result["status"] == "passed":
            self.validate_verification_evidence(state, result, planned_slice)
            # A Slice that claims success owns the test file for each planned
            # system flow. Failed/replan handoffs may describe the failure
            # before that test is delivered.
            owned_system_flows = [
                flow for flow in plan.get("systemFlows", [])
                if flow.get("ownerSliceId") == slice_id
            ]
            artifact_paths = {
                artifact.get("path")
                for artifact in result.get("artifacts", [])
                if isinstance(artifact, dict) and isinstance(artifact.get("path"), str)
            }
            for flow in owned_system_flows:
                test_file = flow.get("testFile")
                if not isinstance(test_file, str) or not self.resolve_project_path(test_file).is_file():
                    raise WorkflowError(
                        f"Owned system flow test file is missing: {test_file}",
                        "SLICE_OWNER_TEST_MISSING",
                    )
                if test_file not in artifact_paths:
                    raise WorkflowError(
                        f"Owned system flow test file must be listed in artifacts: {test_file}",
                        "SLICE_OWNER_TEST_NOT_DELIVERED",
                    )
        return {
            "valid": True,
            "sliceId": slice_id,
            "attempt": result["attempt"],
            "agent": result["agent"],
            "resultFile": actual_rel,
            "status": result["status"],
            "nextAction": result["nextAction"],
            "durationMinutes": elapsed_minutes(slice_state.get("startedAt")),
        }

    def validate_local_checks(
        self,
        state: dict[str, Any],
        result: dict[str, Any],
        dispatch: dict[str, Any],
        planned_slice: dict[str, Any],
    ) -> None:
        """Bind localChecks to a real captured record and to the current source."""

        checks = result.get("localChecks")
        if not isinstance(checks, list) or not checks:
            raise WorkflowError("Slice result requires localChecks.", "RESULT_INVALID")
        baseline = dispatch.get("sourceBaseline")
        if not isinstance(baseline, dict):
            baseline = {}
        snapshot = source_snapshot(self.project_root)
        changed = sorted(
            key for key in set(snapshot) | set(baseline) if snapshot.get(key) != baseline.get(key)
        )
        applicable = sorted(
            name for name in changed
            if re.search(r"\.[cm]?[jt]sx?$", name) and (self.project_root / name).is_file()
        )
        lint_configured = any(
            check.get("id") == "lint" for check in self.verification_profile().get("checks", [])
        )
        if not lint_configured:
            applicable = []
        seen: set[str] = set()
        for check in checks:
            if not isinstance(check, dict):
                raise WorkflowError("Each local check must be an object.", "RESULT_INVALID")
            name = check.get("name")
            if name not in LOCAL_CHECK_NAMES:
                raise WorkflowError(f"Unsupported local check: {name!r}", "RESULT_INVALID")
            if name in seen:
                raise WorkflowError(f"Duplicate local check: {name}", "RESULT_INVALID")
            seen.add(name)
            status = check.get("status")
            if status not in {"passed", "failed", "not_applicable"}:
                raise WorkflowError("Local check status is invalid.", "RESULT_INVALID")
            files = check.get("files")
            if not isinstance(files, list) or any(not isinstance(item, str) for item in files):
                raise WorkflowError("Local check files must be an array of paths.", "RESULT_INVALID")
            if name != "lint" and status == "not_applicable":
                raise WorkflowError(
                    f"{name} local checks must execute; only lint may be not_applicable.",
                    "RESULT_INVALID",
                )
            if status == "not_applicable":
                if check.get("command") is not None or check.get("exitCode") is not None or files:
                    raise WorkflowError(
                        "not_applicable local checks must use command=null, exitCode=null and files=[].",
                        "RESULT_INVALID",
                    )
            else:
                if not isinstance(check.get("command"), str) or not check["command"].strip():
                    raise WorkflowError("Executed local checks require a real command.", "RESULT_INVALID")
                if not isinstance(check.get("exitCode"), int) or isinstance(check.get("exitCode"), bool):
                    raise WorkflowError("Executed local checks require an integer exitCode.", "RESULT_INVALID")
                if not files:
                    raise WorkflowError("Executed local checks must record the checked files.", "RESULT_INVALID")
                if status == "passed" and check["exitCode"] != 0:
                    raise WorkflowError("Passed local check requires exitCode=0.", "RESULT_INVALID")
            if result.get("status") == "passed" and status == "failed":
                raise WorkflowError("Passed slice contains a failed local check.", "RESULT_BLOCKED")
            self.validate_local_check_evidence(state, check, dispatch, planned_slice, applicable)
        if "lint" not in seen:
            raise WorkflowError(
                "Slice result requires the coordinator-recognized lint local check.",
                "RESULT_INVALID",
                details=[{
                    "code": "RESULT_INVALID",
                    "field": "localChecks",
                    "expected": "at least one check with name=lint",
                    "actual": sorted(seen),
                    "correction": "capture lint with capture-slice-checks.py and copy its machine fields",
                    "message": "Slice result requires the coordinator-recognized lint local check.",
                }],
            )

    def validate_local_check_evidence(
        self,
        state: dict[str, Any],
        check: dict[str, Any],
        dispatch: dict[str, Any],
        planned_slice: dict[str, Any],
        applicable: list[str],
    ) -> None:
        evidence = check.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise WorkflowError("Local check requires a machine evidence file.", "RESULT_INVALID")
        evidence_path = self.resolve_project_path(evidence, must_exist=True)
        try:
            record = json.loads(evidence_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Local check evidence is unreadable: {exc}", "RESULT_INVALID") from exc
        if not isinstance(record, dict):
            raise WorkflowError("Local check evidence must be an object.", "RESULT_INVALID")
        expected = {
            "workflowId": state["workflowId"],
            "requirementHash": state["requirement"].get("hash"),
            "sliceId": dispatch.get("sliceId"),
            "attempt": dispatch.get("attempt"),
            "name": check.get("name"),
            "status": check.get("status"),
            "command": check.get("command"),
            "exitCode": check.get("exitCode"),
            "files": check.get("files"),
        }
        mismatched = [key for key, value in expected.items() if record.get(key) != value]
        if mismatched:
            raise WorkflowError(
                "Local check does not match its machine record: " + ", ".join(sorted(mismatched)),
                "RESULT_EVIDENCE_INCOMPLETE",
                details=[{
                    "code": "RESULT_EVIDENCE_INCOMPLETE", "field": f"localChecks.{check.get('name')}",
                    "message": "Copy fields from the JSON machine record, including files order.",
                    "evidence": evidence,
                    "expected": {key: record.get(key) for key in mismatched},
                    "actual": {key: expected[key] for key in mismatched},
                    "correction": "If the machine record belongs to this attempt and current source, repair only the result reference/fields. Otherwise recapture with capture-slice-checks.py; do not edit evidence or substitute a text log.",
                }],
            )
        recorded_files = set(check.get("files") or [])
        if any(
            not isinstance(file_name, str)
            or not file_name.strip()
            or Path(file_name).is_absolute()
            or ".." in Path(file_name).parts
            or not self.resolve_project_path(file_name).is_file()
            for file_name in recorded_files
        ):
            raise WorkflowError(
                f"{check.get('name')} local check files must be existing project-relative files.",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        if check.get("status") == "not_applicable":
            if applicable:
                raise WorkflowError(
                    "This attempt changed applicable files, so lint cannot be not_applicable.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            return
        name = check.get("name")
        if name == "lint":
            expected_files = set(applicable)
            missing = sorted(expected_files - recorded_files)
            extra = sorted(recorded_files - expected_files)
            if missing or extra:
                detail = []
                if missing:
                    detail.append("missing=" + ", ".join(missing))
                if extra:
                    detail.append("unexpected=" + ", ".join(extra))
                raise WorkflowError(
                    "Local lint files do not match this attempt: " + "; ".join(detail),
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
        else:
            planned_files = {
                file_name
                for seam in planned_slice.get("testSeams", [])
                for file_name in seam.get("testFiles", [])
                if isinstance(file_name, str)
            }
            planned_files.update(
                flow.get("testFile")
                for flow in self.validate_slice_plan(state).get("systemFlows", [])
                if flow.get("ownerSliceId") == dispatch.get("sliceId")
                and isinstance(flow.get("testFile"), str)
            )
            if name == "regression" and not recorded_files.issubset(planned_files):
                raise WorkflowError(
                    "Regression check files must be planned test files: "
                    + ", ".join(sorted(recorded_files - planned_files)),
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            if not recorded_files:
                raise WorkflowError(
                    f"{name} checks must record their actual target files.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
        # Editing a file after a local check must invalidate the old record.
        hashes = record.get("fileHashes")
        if not isinstance(hashes, dict):
            raise WorkflowError("Local check evidence requires fileHashes.", "RESULT_EVIDENCE_INCOMPLETE")
        for name in sorted(recorded_files):
            current = self.resolve_project_path(name)
            if not current.is_file():
                raise WorkflowError(f"Local check evidence references a missing file: {name}", "RESULT_EVIDENCE_INCOMPLETE")
            if hashes.get(name) != hashlib.sha256(current.read_bytes()).hexdigest():
                raise WorkflowError(
                    f"Source changed after the local lint record: {name}; rerun "
                    f"capture-slice-checks.py --slice {dispatch.get('sliceId')} --json.",
                    "RESULT_EVIDENCE_STALE",
                )
        log_file = record.get("logFile")
        if not isinstance(log_file, str) or not log_file.strip():
            raise WorkflowError("Local check evidence requires a real log file.", "RESULT_EVIDENCE_INCOMPLETE")
        self.resolve_project_path(log_file, must_exist=True)

    def replay_commit(self, state: dict[str, Any], result_file: str) -> dict[str, Any] | None:
        """Return the durable receipt when this exact result was already committed.

        The receipt is checked before the "must have an active dispatch" rules so
        that a lost CLI response can be retried without a stale-state error.
        """

        try:
            path = self.resolve_project_path(result_file, must_exist=True)
        except WorkflowError:
            return None
        relative = str(path.relative_to(self.project_root))
        digest = sha256_file(path)
        for entry in reversed(state.get("events", [])):
            if not isinstance(entry, dict) or entry.get("kind") != "result.committed":
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict) or payload.get("resultFile") != relative:
                continue
            if payload.get("resultSha256") != digest:
                raise WorkflowError(
                    "A committed result exists at this path with different content; refusing to reapply business transitions.",
                    "RESULT_COMMIT_CONFLICT",
                )
            return payload
        return None

    def commit_receipt(
        self,
        state: dict[str, Any],
        dispatch: dict[str, Any],
        *,
        result_file: str,
        status: str,
        next_action: str,
    ) -> dict[str, Any]:
        """Build the receipt persisted in the same save_state as the transitions."""

        return {
            "identity": self.commit_identity(state, dispatch),
            "workflowId": state["workflowId"],
            "requirementHash": state["requirement"].get("hash"),
            "stage": dispatch.get("stage"),
            "sliceId": dispatch.get("sliceId"),
            "attempt": dispatch.get("attempt"),
            "executor": dispatch.get("agent"),
            "generation": int(dispatch.get("executionGeneration", 1)),
            "dispatchToken": (
                f"{dispatch.get('stage')}-{dispatch.get('sliceId')}-attempt-{dispatch.get('attempt')}"
                if dispatch.get("sliceId")
                else f"{dispatch.get('stage')}-attempt-{dispatch.get('attempt')}"
            ),
            "resultFile": result_file,
            "resultSha256": sha256_file(self.resolve_project_path(result_file, must_exist=True)),
            "status": status,
            "nextAction": next_action,
            "committedAt": now_iso(),
        }

    @staticmethod
    def already_committed(state: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            "alreadyCommitted": True,
            "workflowId": state["workflowId"],
            "status": state["status"],
            "currentStage": state.get("currentStage"),
            "receipt": receipt,
        }

    def commit_slice(self, slice_id: str, result_file: str) -> dict[str, Any]:
        state = self.require_state()
        receipt = self.replay_commit(state, result_file)
        if receipt is not None:
            return self.already_committed(state, receipt)
        validation = self.validate_slice_result(slice_id, result_file)
        result = json.loads(self.resolve_project_path(result_file, must_exist=True).read_text(encoding="utf-8"))
        dispatch = copy.deepcopy(state.get("activeDispatch") or {})
        slice_state = state["slices"][slice_id]
        slice_state.update(
            {
                "resultFile": validation["resultFile"],
                "completedAt": now_iso(),
                "expectedResultFile": None,
                "error": None,
                "durationMinutes": validation.get("durationMinutes"),
            }
        )
        state["activeDispatch"] = None
        state["activeSliceId"] = None
        receipt = self.commit_receipt(
            state, dispatch,
            result_file=validation["resultFile"],
            status=result["status"],
            next_action=result["nextAction"],
        )
        if result["status"] == "passed":
            slice_state["status"] = "passed"
            slice_state.pop("sourceBaseline", None)
            self.event(state, "slice.passed", validation)
            for candidate in state["slices"].values():
                if candidate.get("status") == "pending" and all(
                    state["slices"].get(blocker, {}).get("status") == "passed"
                    for blocker in candidate.get("blockedBy", [])
                ):
                    candidate["status"] = "ready"
        elif result["nextAction"] == "replan":
            slice_state["status"] = "failed"
            next_cycle = int(state.get("reworkCycles", 0)) + 1
            affected = {slice_id}
            for finding in result.get("findings", []):
                owner = finding.get("ownerSliceId")
                if isinstance(owner, str) and owner in state["slices"]:
                    affected.add(owner)
                affected.update(
                    candidate
                    for candidate in finding.get("affectedSliceIds", [])
                    if candidate in state["slices"]
                )
            self.apply_rework_route(
                state,
                "SliceExecution",
                result["summary"],
                result.get("findings", []),
                True,
                affected,
                next_cycle,
                source_result_file=validation["resultFile"],
            )
            state["reworkCycles"] = next_cycle
            self.event(state, "slice.replan_requested", {"sliceId": slice_id, "findings": result["findings"]})
        elif result["nextAction"] == "rework":
            # Slice rework uses the same finding engine as stage rework so the
            # rework counter is shared with quality-driven rework. The failed
            # submitter also needs a fresh verification after an upstream fix,
            # but it is not thereby made the owner of that finding.
            slice_state["status"] = "failed"
            self.route_rework(
                state,
                "SliceExecution",
                result,
                source_result_file=validation["resultFile"],
                revalidate_slice_ids={slice_id},
            )
            self.event(state, "slice.rework", {"sliceId": slice_id, "findings": result["findings"]})
        else:
            slice_state["status"] = "blocked"
            state["status"] = "blocked"
            blocker = self.make_recoverable_blocker(
                state,
                stage="SliceExecution",
                slice_id=slice_id,
                attempt=result["attempt"],
                result_file=validation["resultFile"],
                message=result["summary"],
                # Persisted so external-condition escalation can count this
                # finding across attempts even on the blocked path.
                finding_ids=self.external_finding_ids(result.get("findings") or []),
            )
            state["blockers"].append(blocker)
            self.event(state, "slice.blocked", blocker)
        # A Slice-requested replan already routed the workflow back to
        # SlicePlanning; committing the result must not undo that routing.
        if state["status"] != "blocked" and state["currentStage"] != STAGES[0]:
            state["stages"]["SliceExecution"]["status"] = "ready"
            state["currentStage"] = "SliceExecution"
            state["status"] = "ready"
        if result["nextAction"] != "block":
            self.record_external_conditions(
                state, dispatch, validation["resultFile"], result.get("findings") or []
            )
        self.event(state, "result.committed", receipt)
        self.save_state(state)
        return self.finish_commit(state, dispatch)

    def commit_result(self, stage: str, result_file: str) -> dict[str, Any]:
        state = self.require_state()
        receipt = self.replay_commit(state, result_file)
        if receipt is not None:
            return self.already_committed(state, receipt)
        validation = self.validate_result(stage, result_file)
        result_path = self.resolve_project_path(result_file, must_exist=True)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        dispatch = copy.deepcopy(state.get("activeDispatch") or {})
        stage_state = state["stages"][stage]
        stage_state.update(
            {
                "resultFile": validation["resultFile"],
                "completedAt": now_iso(),
                "expectedResultFile": None,
                "error": None,
            }
        )
        state["activeDispatch"] = None
        receipt = self.commit_receipt(
            state, dispatch,
            result_file=validation["resultFile"],
            status=result["status"],
            next_action=result["nextAction"],
        )

        if result["status"] == "passed":
            stage_state["status"] = "passed"
            self.event(state, "stage.passed", validation)
            stages = STAGES
            if stage == "SlicePlanning":
                self.initialize_slices(state)
            if stage == stages[-1]:
                self.finalize_workflow(state, commit=receipt)
            else:
                self.mark_next_ready(state, stage)
        elif result["nextAction"] == "rework":
            stage_state["status"] = "failed"
            self.route_rework(state, stage, result, source_result_file=validation["resultFile"])
        elif result["nextAction"] == "retry":
            stage_state["status"] = "ready"
            state["status"] = "ready"
            self.event(state, "stage.execution_retry", {"stage": stage, "attempt": result["attempt"],
                                                       "reason": result["summary"], "resultFile": validation["resultFile"]})
        else:
            stage_state["status"] = "blocked"
            state["status"] = "blocked"
            blocker = self.make_recoverable_blocker(
                state,
                stage=stage,
                attempt=result["attempt"],
                result_file=validation["resultFile"],
                message=result["summary"],
                # Persisted so external-condition escalation can count this
                # finding across attempts even on the blocked path.
                finding_ids=self.external_finding_ids(result.get("findings") or []),
            )
            state["blockers"].append(blocker)
            self.event(state, "stage.blocked", blocker)
        # The external half of a mixed result stays visible as an open condition.
        # A blocked result already registers the same fact as its recoverable
        # blocker, so only the routes that keep working register one here.
        if result["nextAction"] != "block":
            self.record_external_conditions(
                state, dispatch, validation["resultFile"], result.get("findings") or []
            )
        self.event(
            state,
            "result.committed",
            self.commit_receipt(
                state, dispatch,
                result_file=validation["resultFile"],
                status=result["status"],
                next_action=result["nextAction"],
            ),
        )
        self.save_state(state)
        return self.finish_commit(state, dispatch)

    def finish_commit(self, state: dict[str, Any], dispatch: dict[str, Any]) -> dict[str, Any]:
        """Reconcile the observer lease after the authoritative state is durable.

        A lease failure is reported as a diagnostic; it never rolls back a
        commit that already succeeded.
        """

        consumed, reason, _lease = consume_lease_of_dispatch(
            self.project_root, state, dispatch, result_committed=True
        )
        if consumed:
            return state
        result = dict(state)
        result["stateCommitted"] = True
        result["leaseReconcileError"] = reason
        result["leaseReconcileCommand"] = (
            "python workflow/core/workflow-coordinator.py --reconcile-lease --json"
        )
        return result

    def reconcile_lease(self) -> dict[str, Any]:
        """Rewrite a lease that a committed result left un-reconciled."""

        state = self.require_state()
        reconciliations = 0
        pending: list[str] = []
        for entry in state.get("events", []):
            if not isinstance(entry, dict) or entry.get("kind") != "result.committed":
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                continue
            dispatch = {
                "stage": payload.get("stage"),
                "sliceId": payload.get("sliceId"),
                "agent": payload.get("executor"),
                "attempt": payload.get("attempt"),
                "resultFile": payload.get("resultFile"),
            }
            consumed, reason, _lease = consume_lease_of_dispatch(
                self.project_root, state, dispatch, result_committed=True
            )
            if consumed:
                reconciliations += 1
            else:
                pending.append(reason)
        return {
            "reconciled": reconciliations,
            "pending": pending,
            "workflowId": state["workflowId"],
        }

    def fail_stage(self, stage: str, reason: str) -> dict[str, Any]:
        state = self.require_state()
        if stage not in STAGES:
            raise WorkflowError(f"Unknown stage: {stage}", "STAGE_INVALID")
        dispatch = state.get("activeDispatch") or {}
        if dispatch.get("stage") != stage:
            raise WorkflowError(f"No active dispatch for {stage}.", "DISPATCH_MISMATCH")
        stage_state = state["stages"][stage]
        stage_state.update(
            {
                "status": "ready",
                "completedAt": now_iso(),
                "expectedResultFile": None,
                "error": reason,
            }
        )
        state["activeDispatch"] = None
        state["status"] = "ready"
        state["currentStage"] = stage
        self.event(state, "stage.retry_ready", {"stage": stage, "reason": reason})
        self.save_state(state)
        return state

    def retry_slice(self, slice_id: str, reason: str) -> dict[str, Any]:
        """Return an exited, uncommitted Slice attempt to ready for a fresh dispatch."""
        state = self.require_state()
        if not reason or not reason.strip():
            raise WorkflowError("--retry-slice requires a concrete diagnosis.", "RETRY_DECISION_INVALID")
        if state.get("activeDispatch") is not None:
            raise WorkflowError("Cannot retry a Slice while a dispatch is active.", "DISPATCH_ACTIVE")
        stage_state = state.get("stages", {}).get("SliceExecution", {})
        slice_state = state.get("slices", {}).get(slice_id)
        if state.get("currentStage") != "SliceExecution" or stage_state.get("status") != "ready":
            raise WorkflowError("SliceExecution must be ready for retry.", "SLICE_NOT_READY")
        if not isinstance(slice_state, dict) or slice_state.get("status") != "running":
            raise WorkflowError(f"Slice {slice_id} is not an interrupted running attempt.", "SLICE_NOT_READY")
        slice_state.update({"status": "ready", "expectedResultFile": None, "error": reason.strip()})
        slice_state["sourceBaseline"] = source_snapshot(self.project_root)
        state["status"] = "ready"
        state["currentStage"] = "SliceExecution"
        self.event(state, "slice.retry_ready", {"sliceId": slice_id, "reason": redact_sensitive(reason.strip())})
        self.save_state(state)
        return state

    def recover_stage(self, stage: str) -> dict[str, Any]:
        state = self.require_state()
        if stage not in STAGES:
            raise WorkflowError(f"Unknown stage: {stage}", "STAGE_INVALID")
        dispatch = state.get("activeDispatch") or {}
        if dispatch.get("stage") != stage:
            raise WorkflowError(f"No active dispatch for {stage}.", "DISPATCH_MISMATCH")
        result_file = dispatch.get("resultFile")
        if isinstance(result_file, str) and self.resolve_project_path(result_file).is_file():
            try:
                validation = self.validate_result(stage, result_file)
            except WorkflowError:
                validation = None
            if validation is not None:
                raise WorkflowError(
                    f"A valid result already exists for {stage} attempt {dispatch.get('attempt')}; "
                    f"commit {result_file} instead of recovering the stage.",
                    "RESULT_READY_TO_COMMIT",
                )
        return self.fail_stage(stage, "Recovered stale foreground dispatch after interruption.")

    def mark_next_ready(self, state: dict[str, Any], stage: str) -> None:
        stages = STAGES
        index = stages.index(stage)
        next_stage = stages[index + 1]
        state["stages"][next_stage]["status"] = "ready"
        state["currentStage"] = next_stage
        state["status"] = "ready"

    def acceptance_matrix(self, state: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
        path = self.resolve_project_path(
            str(Path(state["planDir"]) / "acceptance-matrix.json"), must_exist=True
        )
        try:
            matrix = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Acceptance matrix is unreadable: {exc}", "ACCEPTANCE_MATRIX_INVALID") from exc
        items = matrix.get("items") if isinstance(matrix, dict) else None
        if not isinstance(items, list) or not items:
            raise WorkflowError("Acceptance matrix must contain items.", "ACCEPTANCE_MATRIX_INVALID")
        criteria = [item.get("acceptanceCriterion") for item in items if isinstance(item, dict)]
        if len(criteria) != len(items) or any(not isinstance(ac, str) or not ac.strip() for ac in criteria):
            raise WorkflowError(
                "Acceptance matrix contains an invalid acceptance criterion.", "ACCEPTANCE_MATRIX_INVALID"
            )
        if len(criteria) != len(set(criteria)):
            raise WorkflowError(
                "Acceptance matrix contains duplicate acceptance criteria.", "ACCEPTANCE_MATRIX_INVALID"
            )
        return path, matrix

    def trusted_evidence(self, state: dict[str, Any], current_result: dict[str, Any] | None = None) -> set[str]:
        results: list[dict[str, Any]] = []
        stages = STAGES
        for stage in stages:
            result_file = state["stages"][stage].get("resultFile")
            if not isinstance(result_file, str):
                continue
            try:
                value = json.loads(
                    self.resolve_project_path(result_file, must_exist=True).read_text(encoding="utf-8")
                )
            except (WorkflowError, OSError, json.JSONDecodeError) as exc:
                raise WorkflowError(
                    f"Committed result is unreadable: {result_file}: {exc}", "RESULT_INVALID"
                ) from exc
            if isinstance(value, dict):
                results.append(value)
        for slice_state in state.get("slices", {}).values():
            result_file = slice_state.get("resultFile") if isinstance(slice_state, dict) else None
            if not isinstance(result_file, str):
                continue
            try:
                value = json.loads(
                    self.resolve_project_path(result_file, must_exist=True).read_text(encoding="utf-8")
                )
            except (WorkflowError, OSError, json.JSONDecodeError) as exc:
                raise WorkflowError(
                    f"Committed slice result is unreadable: {result_file}: {exc}", "RESULT_INVALID"
                ) from exc
            if isinstance(value, dict):
                results.append(value)
        if current_result is not None:
            results.append(current_result)

        trusted: set[str] = set()
        for result in results:
            for artifact in result.get("artifacts", []):
                if isinstance(artifact, dict) and isinstance(artifact.get("path"), str):
                    trusted.add(artifact["path"])
            for check in result.get("checks", []):
                if isinstance(check, dict) and isinstance(check.get("evidence"), str):
                    trusted.add(check["evidence"])
            for entry in result.get("verificationEvidence", []):
                if not isinstance(entry, dict):
                    continue
                for field in ("evidence", "redEvidence", "beforeEvidence", "afterEvidence"):
                    if isinstance(entry.get(field), str):
                        trusted.add(entry[field])
        return trusted

    def collect_rework_findings(
        self, state: dict[str, Any], findings: list[Any]
    ) -> tuple[bool, set[str]]:
        """Resolve actionable findings into a replan flag and the fix-owner set.

        ``fixIds`` is the union of actionable implementation/test owners and
        every declared ``affectedSliceIds``. An owner is never implied by an
        affected id, and an affected id never replaces an owner.
        """

        replan = False
        fix_ids: set[str] = set()
        for finding in findings:
            if not isinstance(finding, dict):
                raise WorkflowError("Rework finding must be an object.", "REWORK_FINDING_INVALID")
            if finding.get("disposition") != "actionable":
                # Attribution and routing are independent. Informational and
                # external findings stay visible but never reopen code slices.
                continue
            change_type = finding.get("changeType")
            if change_type not in FINDING_CHANGE_TYPES:
                raise WorkflowError("Rework finding has invalid changeType.", "REWORK_FINDING_INVALID")
            if change_type == "documentation":
                # Documentation drift is reportable, but it is not a code-slice
                # route. A review with only this finding must be marked passed;
                # treating it as rework would spend a cycle on zero runtime work.
                continue
            if change_type in {"contract", "scope"}:
                # Requirement and seam changes cannot be absorbed by reopening
                # the same Slice definitions; they always replan.
                replan = True

            owner = finding.get("ownerSliceId")
            candidate_ids = finding.get("affectedSliceIds") or []
            if owner is not None and (not isinstance(owner, str) or owner not in state["slices"]):
                raise WorkflowError("Rework finding has an invalid ownerSliceId.", "REWORK_FINDING_INVALID")
            if not isinstance(candidate_ids, list) or any(
                not isinstance(item, str) or item not in state["slices"] for item in candidate_ids
            ):
                raise WorkflowError("Rework finding has invalid affectedSliceIds.", "REWORK_FINDING_INVALID")
            if change_type not in {"scope", "contract"} and (
                not isinstance(owner, str) or owner not in state["slices"]
            ):
                raise WorkflowError("Rework finding requires a valid ownerSliceId.", "REWORK_FINDING_INVALID")
            if change_type == "scope" and not owner and not candidate_ids:
                # The impact is unknown until the requirement is adopted again;
                # force a fresh plan instead of guessing which slice to reopen.
                replan = True
            if isinstance(owner, str):
                fix_ids.add(owner)
            fix_ids.update(candidate_ids)
        return replan, fix_ids

    def apply_rework_route(
        self,
        state: dict[str, Any],
        failed_stage: str,
        summary: str,
        findings: list[Any],
        replan: bool,
        fix_ids: set[str],
        rework_cycle: int,
        source_result_file: str | None = None,
        revalidate_slice_ids: set[str] | None = None,
    ) -> None:
        if replan:
            self.write_replan_snapshot(
                state,
                self.build_replan_snapshot(state, reason=failed_stage, affected=fix_ids),
                f"cycle-{rework_cycle}",
            )
            state["stages"]["SlicePlanning"].update(
                {
                    "status": "ready",
                    "cycleAttempts": 0,
                    "startedAt": None,
                    "completedAt": None,
                    "resultFile": None,
                    "expectedResultFile": None,
                    "error": None,
                }
            )
            state["currentStage"] = "SlicePlanning"
            state["slicePlanFile"] = None
            state["slices"] = {}
            # The regression scope is rebuilt by initialize_slices from the new
            # plan; keeping ids of Slices that no longer exist would leave the
            # accumulated set pointing at unknown Slices.
            state["pendingRegressionSliceIds"] = []
        else:
            # Fix owners lose their current result reference. A Slice that
            # submitted failed/rework also loses only its current result so it
            # can be verified again after the owner is repaired; it is not
            # attributed as the owner of someone else's finding.
            reopen_ids = set(fix_ids) | set(revalidate_slice_ids or set())
            rework_files_by_owner: dict[str, set[str]] = {}
            for finding in findings:
                if not isinstance(finding, dict) or finding.get("disposition") != "actionable":
                    continue
                owner = finding.get("ownerSliceId")
                if not isinstance(owner, str) or owner not in fix_ids:
                    continue
                rework_files_by_owner.setdefault(owner, set()).update(
                    value.replace("\\", "/")
                    for value in (finding.get("files") or [])
                    if isinstance(value, str)
                )
            for slice_id in reopen_ids:
                slice_state = state["slices"][slice_id]
                accumulated = set(slice_state.get("reworkFiles") or [])
                accumulated.update(rework_files_by_owner.get(slice_id, set()))
                slice_state["reworkFiles"] = sorted(accumulated)
                slice_state.update(
                    {
                        "status": "pending",
                        "cycleAttempts": 0,
                        "startedAt": None,
                        "completedAt": None,
                        "resultFile": None,
                        "expectedResultFile": None,
                        "error": None,
                    }
                )
            # Resolve the existing dependency graph after all reopened Slices
            # have been reset. A downstream failed submitter waits for its
            # repaired blocker instead of being advertised as launchable.
            for slice_id in reopen_ids:
                slice_state = state["slices"][slice_id]
                if all(
                    state["slices"].get(blocker, {}).get("status") == "passed"
                    for blocker in slice_state.get("blockedBy", [])
                ):
                    slice_state["status"] = "ready"
            pending = set(state.get("pendingRegressionSliceIds") or [])
            pending |= reopen_ids
            state["pendingRegressionSliceIds"] = sorted(pending)
            state["stages"]["SliceExecution"].update(
                {"status": "ready", "completedAt": None, "resultFile": None, "expectedResultFile": None}
            )
            state["currentStage"] = "SliceExecution"
        for stage in STAGES[STAGES.index("QualityGate"):]:
            state["stages"][stage].update(
                {
                    "status": "pending",
                    "cycleAttempts": 0,
                    "startedAt": None,
                    "completedAt": None,
                    "resultFile": None,
                    "expectedResultFile": None,
                    "error": None,
                }
            )
        state["activeDispatch"] = None
        state["activeSliceId"] = None
        state["status"] = "ready"
        state["interactionMode"] = "none"
        self.event(
            state,
            "rework.routed",
            {
                "failedStage": failed_stage,
                "target": "SlicePlanning" if replan else sorted(reopen_ids),
                "summary": summary,
                "findings": findings,
                "sourceResultFile": source_result_file,
            },
        )

    def build_replan_snapshot(
        self, state: dict[str, Any], *, reason: str, affected: set[str]
    ) -> dict[str, Any] | None:
        """Build the pre-replan baseline without touching the filesystem.

        ``adopt_requirements`` must capture the old baseline BEFORE it validates
        the new requirement, so the snapshot is built in memory and written only
        once the new hash proves different.
        """

        if not state.get("slices") or not state.get("slicePlanFile"):
            return None
        try:
            return {
                "version": "1",
                "reworkCycle": int(state.get("reworkCycles", 0)),
                "reason": reason,
                "affectedSliceIds": sorted(affected),
                "plan": self.validate_slice_plan(state),
                "slices": copy.deepcopy(state["slices"]),
            }
        except (WorkflowError, OSError, TypeError, ValueError):
            # Replanning must remain possible; initialize_slices records that
            # preservation was skipped when no readable baseline is available.
            return None

    def write_replan_snapshot(
        self, state: dict[str, Any], snapshot: dict[str, Any] | None, label: str
    ) -> str | None:
        """Persist a baseline built by build_replan_snapshot, if it is usable."""

        state["replanSnapshotFile"] = None
        if not snapshot:
            return None
        try:
            snapshot_path = self.resolve_project_path(
                str(Path(state["planDir"]) / "rework-baselines" / f"{label}-slice-plan.json")
            )
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            snapshot_path.write_text(json_dumps(snapshot) + "\n", encoding="utf-8")
            state["replanSnapshotFile"] = str(snapshot_path.relative_to(self.project_root))
        except (OSError, TypeError, ValueError):
            state["replanSnapshotFile"] = None
        return state["replanSnapshotFile"]

    def route_rework(
        self,
        state: dict[str, Any],
        failed_stage: str,
        result: dict[str, Any],
        *,
        source_result_file: str | None = None,
        revalidate_slice_ids: set[str] | None = None,
    ) -> None:
        next_cycle = int(state.get("reworkCycles", 0)) + 1
        findings = result.get("findings") or []
        if not findings:
            raise WorkflowError("Rework requires actionable findings.", "REWORK_FINDINGS_MISSING")
        replan, fix_ids = self.collect_rework_findings(state, findings)
        if not replan and not fix_ids:
            raise WorkflowError(
                "Rework requires at least one finding with disposition=actionable.",
                "REWORK_NO_ACTIONABLE_FINDINGS",
            )
        self.apply_rework_route(
            state, failed_stage, result["summary"], findings, replan, fix_ids, next_cycle,
            source_result_file=source_result_file,
            revalidate_slice_ids=revalidate_slice_ids,
        )
        state["reworkCycles"] = next_cycle

    def acceptance_evidence(self, state: dict[str, Any]) -> tuple[Path, dict[str, Any], list[str]]:
        """Recompute acceptance evidence from committed results, without writing."""

        matrix_path, matrix = self.acceptance_matrix(state)
        trusted = self.trusted_evidence(state)
        evidence_by_ac: dict[str, list[str]] = {}
        committed_result_files: list[str] = []
        for stage in STAGES:
            result_file = state["stages"][stage].get("resultFile")
            if isinstance(result_file, str):
                committed_result_files.append(result_file)
        for slice_state in state.get("slices", {}).values():
            result_file = slice_state.get("resultFile") if isinstance(slice_state, dict) else None
            if isinstance(result_file, str):
                committed_result_files.append(result_file)
        for result_file in committed_result_files:
            result = json.loads(
                self.resolve_project_path(result_file, must_exist=True).read_text(encoding="utf-8")
            )
            # Only the Slice's own canonical verification record supplies
            # core-flow, TDD green, and acceptance evidence.
            if not result.get("sliceId"):
                continue
            for flow_evidence in result.get("verificationEvidence", []):
                if not isinstance(flow_evidence, dict) or flow_evidence.get("status") != "passed":
                    continue
                evidence = flow_evidence.get("evidence")
                if not isinstance(evidence, str) or evidence not in trusted:
                    raise WorkflowError(
                        f"Committed Slice verification evidence is no longer trusted: {evidence}",
                        "ACCEPTANCE_EVIDENCE_UNTRUSTED",
                    )
                self.resolve_project_path(evidence, must_exist=True)
                for criterion in flow_evidence.get("acIds", []):
                    evidence_by_ac.setdefault(criterion, [])
                    if evidence not in evidence_by_ac[criterion]:
                        evidence_by_ac[criterion].append(evidence)
        missing = []
        for item in matrix["items"]:
            actual = evidence_by_ac.get(item["acceptanceCriterion"], [])
            item["actualEvidence"] = actual
            item["status"] = "passed" if actual else "blocked"
            if not actual:
                missing.append(item["acceptanceCriterion"])
        return matrix_path, matrix, missing

    def verify_quality_gate_snapshot(self, state: dict[str, Any]) -> None:
        """Assert the committed QualityGate evidence still describes this source."""

        result_file = (state.get("stages", {}).get("QualityGate") or {}).get("resultFile")
        if not isinstance(result_file, str):
            raise WorkflowError("QualityGate has no committed result.", "QUALITY_GATE_INVALID")
        result = json.loads(
            self.resolve_project_path(result_file, must_exist=True).read_text(encoding="utf-8")
        )
        checks = result.get("checks") or []
        if {check.get("name") for check in checks} != QUALITY_GATE_CHECKS:
            raise WorkflowError("QualityGate must commit both terminal checks.", "QUALITY_GATE_INVALID")
        if any(check.get("passed") is not True for check in checks):
            raise WorkflowError("Both QualityGate checks must have passed.", "QUALITY_GATE_INVALID")
        evidence = next(
            (check.get("evidence") for check in checks if check.get("name") == "system-verification"), None
        )
        if not isinstance(evidence, str):
            raise WorkflowError("QualityGate machine evidence is missing.", "QUALITY_GATE_INVALID")
        bundle = json.loads(
            self.resolve_project_path(evidence, must_exist=True).read_text(encoding="utf-8")
        )
        if bundle.get("sourceSnapshot") != source_snapshot(self.project_root):
            raise WorkflowError(
                "Source changed after the final QualityGate verification; rerun QualityGate.",
                "SOURCE_DRIFT",
            )

    def verify_completed_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Read-only final consistency check, shared by finalize and reporting.

        Setting ``state.status`` to completed by hand must not make this pass.
        """

        errors: list[dict[str, str]] = []

        def fail(code: str, message: str) -> None:
            errors.append({"code": code, "message": message})

        matrix_file = str(Path(state["planDir"]) / "acceptance-matrix.json").replace("\\", "/")
        for stage in STAGES:
            status = (state.get("stages", {}).get(stage) or {}).get("status")
            if status != "passed":
                fail("DEPENDENCY_INCOMPLETE", f"Stage {stage} is {status!r}.")
        slices = state.get("slices") or {}
        unfinished = sorted(
            slice_id for slice_id, item in slices.items() if (item or {}).get("status") != "passed"
        )
        if not slices or unfinished:
            fail(
                "SLICE_INCOMPLETE",
                "Unfinished slices: " + (", ".join(unfinished) if unfinished else "no slices planned"),
            )
        try:
            plan = self.validate_slice_plan(state)
            if plan.get("requirementHash") != state["requirement"].get("hash"):
                fail("REQUIREMENT_DRIFT", "The slice plan belongs to a different requirement hash.")
        except WorkflowError as exc:
            fail(getattr(exc, "code", "SLICE_PLAN_INVALID"), str(exc))
        try:
            self.verify_quality_gate_snapshot(state)
        except (WorkflowError, OSError, ValueError, TypeError) as exc:
            fail(getattr(exc, "code", "QUALITY_GATE_INVALID"), str(exc))
        try:
            _matrix_path, _matrix, missing = self.acceptance_evidence(state)
            if missing:
                fail("ACCEPTANCE_EVIDENCE_INCOMPLETE", "Acceptance evidence is incomplete: " + ", ".join(missing))
        except (WorkflowError, OSError, ValueError, TypeError) as exc:
            fail(getattr(exc, "code", "ACCEPTANCE_EVIDENCE_INCOMPLETE"), str(exc))
        unresolved = self.pending_external_conditions(state)
        if unresolved:
            fail(
                "EXTERNAL_CONDITION_UNRESOLVED",
                "Unresolved external conditions: "
                + ", ".join(str(item.get("findingId")) for item in unresolved),
            )
        return {"consistent": not errors, "errors": errors, "matrixFile": matrix_file}

    def finalize_workflow(self, state: dict[str, Any], *, commit: dict[str, Any] | None = None) -> None:
        if state.get("activeDispatch"):
            raise WorkflowError("An expert stage is still active.", "DISPATCH_ACTIVE")
        report = self.verify_completed_state(state)
        if not report["consistent"]:
            errors = report["errors"]
            code = errors[0]["code"] if errors else "WORKFLOW_INCONSISTENT"
            raise WorkflowError(
                "Final consistency check failed: " + "; ".join(
                    f"[{item['code']}] {item['message']}" for item in errors
                ),
                code,
            )
        _matrix_path, matrix, _missing = self.acceptance_evidence(state)
        matrix_path = self.resolve_project_path(report["matrixFile"])
        # Mark finalization as in-progress so a crash between the matrix write and the
        # completed-state save can be healed on the next coordinator invocation. The
        # marker names the commit finalization came from, so recovery can tell a lost
        # commit apart from one that was already durable.
        marker = self.finalize_pending_path(state["workflowId"])
        commit = commit if isinstance(commit, dict) else self.latest_commit_receipt(state)
        try:
            marker.write_text(json_dumps(self.finalize_marker_payload(state, commit)) + "\n", encoding="utf-8")
        except OSError:
            marker = None
        fd, tmp_name = tempfile.mkstemp(
            prefix=".acceptance-matrix.", suffix=".json", dir=str(matrix_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                tmp.write(json_dumps(matrix) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, matrix_path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
        state["status"] = "completed"
        state["currentStage"] = None
        state["endTime"] = now_iso()
        self.event(state, "workflow.completed", {"workflowId": state["workflowId"]})

    def planning_candidate(self, state, lease):
        """Assemble and validate the planning draft; write no final artifact.

        This is the one candidate builder behind both ``--check-plan`` and
        publication: it merges the expert's incremental ``planChanges`` over the
        baseline, generates the self-contained slice contexts in memory and
        validates the merged plan. It never writes ``slice-plan.json``, never
        generates context files and never produces a stage result.

        Content and execution are separate questions. Checking the draft only
        needs the planning dispatch and the files it names, so ``--check-plan``
        proves the same content with or without a readable launch lease; the lease
        only enters the publication token, which ``--finalize-planning`` cannot use
        to invent a run history it never had.
        """

        dispatch = state.get("activeDispatch") or {}
        if dispatch.get("stage") != "SlicePlanning":
            return {
                "repairable": False,
                "valid": False,
                "errors": [{
                    "code": "DISPATCH_MISSING",
                    "message": (
                        "No SlicePlanning dispatch is active, so there is no planning draft to check. "
                        "Run --next and execute the beginCommand it returns first."
                    ),
                }],
            }
        try:
            changes_file = self.stage_dispatch_context(state, "SlicePlanning", dispatch["attempt"])["planChangesFile"]
            source = self.resolve_project_path(changes_file)
            if not source.exists():
                return {
                    "repairable": False,
                    "valid": False,
                    "errors": [{
                        "code": "PLAN_CHANGES_MISSING",
                        "message": f"Write the dispatched planChangesFile before checking: {changes_file}",
                    }],
                }
            try:
                changes = json.loads(source.read_bytes())
            except (ValueError, UnicodeDecodeError) as exc:
                raise WorkflowError(
                    f"Plan changes file is not valid JSON: {changes_file} ({exc}).",
                    "PLAN_CHANGES_INVALID",
                ) from exc
            allowed = {"ready", "upsertSlices", "removeSliceIds", "upsertSystemFlows", "removeSystemFlowIds"}
            if not isinstance(changes, dict) or set(changes) - allowed or not isinstance(changes.get("ready"), bool):
                raise WorkflowError("Plan changes require boolean ready and only upsertSlices/removeSliceIds/upsertSystemFlows/removeSystemFlowIds. Schema version and identity are coordinator-owned.", "PLAN_CHANGES_INVALID")
            baseline_file = state.get("replanSnapshotFile")
            baseline_bytes = None
            baseline = {"slices": [], "systemFlows": []}
            if baseline_file:
                baseline_bytes = self.resolve_project_path(baseline_file, must_exist=True).read_bytes()
                baseline = json.loads(baseline_bytes)["plan"]
                if baseline.get("workflowId") != state["workflowId"] or baseline.get("requirementHash") != state["requirement"]["hash"]:
                    raise WorkflowError("Planning baseline identity is stale.", "PLAN_CHANGES_INVALID")
            elif state.get("reworkCycles", 0) or state.get("slices"):
                raise WorkflowError("Replanning requires its captured baseline; do not rebuild a partial plan from missing definitions.", "PLAN_BASELINE_MISSING")
            plan = {"version": "1.2", "workflowId": state["workflowId"], "requirementHash": state["requirement"]["hash"]}
            for collection, upsert, remove in (("slices", "upsertSlices", "removeSliceIds"), ("systemFlows", "upsertSystemFlows", "removeSystemFlowIds")):
                items = copy.deepcopy(baseline[collection])
                additions, removals = changes.get(upsert, []), changes.get(remove, [])
                if (not isinstance(additions, list) or not isinstance(removals, list)
                        or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in additions)
                        or any(not isinstance(item, str) for item in removals)):
                    raise WorkflowError(f"Invalid {upsert}/{remove} arrays.", "PLAN_CHANGES_INVALID")
                ids = [item["id"] for item in additions]
                if len(ids) != len(set(ids)) or len(removals) != len(set(removals)) or set(ids) & set(removals):
                    raise WorkflowError(f"Duplicate or conflicting IDs in {upsert}/{remove}.", "PLAN_CHANGES_INVALID")
                by_id = {item["id"]: item for item in items}
                if any(item not in by_id for item in removals):
                    raise WorkflowError(f"Unknown removal in {remove}.", "PLAN_CHANGES_INVALID")
                for item in removals:
                    del by_id[item]
                by_id.update({item["id"]: item for item in additions})
                plan[collection] = list(by_id.values())
            spec_file = self.resolve_project_path(str(Path(state["planDir"]) / "requirement-spec.json"), must_exist=True)
            spec_bytes = spec_file.read_bytes()
            spec = json.loads(spec_bytes)
            revision = canonical_hash({"changes": changes, "baseline": baseline, "specHash": hashlib.sha256(spec_bytes).hexdigest()})
            contexts = {}
            for item in plan["slices"]:
                if re.fullmatch(r"SLICE-[0-9]{3}", item["id"]) is None:
                    raise WorkflowError("Invalid slice ID in changes.", "PLAN_CHANGES_INVALID")
                context = (Path(state["planDir"]) / "slice-context" / "generated" / revision / f"{item['id']}.md").as_posix()
                item["contextFile"] = context
                criteria = [criterion for criterion in spec.get("acceptanceCriteria", []) if criterion.get("id") in item.get("acIds", [])]
                flows = [flow for flow in plan["systemFlows"] if flow.get("ownerSliceId") == item["id"]]
                contexts[context] = (f"# {item['id']} execution context\n\n"
                    + "Inlined acceptance criteria (verbatim JSON):\n```json\n" + json_dumps(criteria) + "\n```\n\n"
                    + "Slice contract and source/test anchors:\n```json\n" + json_dumps(item) + "\n```\n\n"
                    + "Owned system flows:\n```json\n" + json_dumps(flows) + "\n```\n")
            self.validate_slice_plan(state, candidate=plan, generated_contexts=contexts)
            target = self.resolve_project_path(str(Path(state["planDir"]) / "slice-plan.json"))
            result = self.resolve_project_path(dispatch["resultFile"])
            if result.exists():
                prior = json.loads(result.read_bytes())
                if prior.get("status") in {"failed", "blocked"}:
                    raise WorkflowError("Plan changes cannot override the expert's failed/blocked result.", "PLAN_CHANGES_INVALID")
            token = canonical_hash({"dispatch": dispatch, "generation": (lease or {}).get("generation", 0), "resume": (lease or {}).get("resumeCount", 0),
                "revision": revision, "before": sha256_file(target) if target.exists() else None,
                "resultBefore": sha256_file(result) if result.exists() else None})
            return {"repairable": changes["ready"], "valid": True, "ready": changes["ready"],
                "repairCategory": "slice_plan_assembly",
                "repairToken": token, "revision": revision, "errors": [], "planChangesFile": changes_file,
                "finalizeCommand": "python workflow/core/workflow-coordinator.py --finalize-planning --json",
                "sliceIds": [item["id"] for item in plan["slices"]],
                "changedExecutionSlices": [item["id"] for item in plan["slices"] if next((slice_definition_hash(old) for old in baseline["slices"] if old["id"] == item["id"]), None) != slice_definition_hash(item)],
                "_plan": plan, "_contexts": contexts, "_revision": revision}
        except (OSError, ValueError, KeyError, TypeError, WorkflowError) as exc:
            return {"repairable": False, "valid": False, "errors": [{"code": getattr(exc, "code", "PLAN_CHANGES_INVALID"), "message": str(exc)}]}

    def dispatch_refusal_details(
        self,
        *,
        dispatch: dict[str, Any] | None,
        inspection: dict[str, Any] | None,
        wait_message: str | None = None,
        include_takeover: bool = True,
    ) -> list[dict[str, str]]:
        """Machine-readable recovery commands attached to a DISPATCH_ACTIVE raise.

        The error text stays one line; the commands travel in ``WorkflowError.details``
        so a caller that lost its way after a missing Return callback can copy a
        concrete command instead of guessing. ``details[0]["code"]`` always equals
        the raised code (the WorkflowError contract), so the command entries follow it.
        """

        details: list[dict[str, str]] = [{"code": "DISPATCH_ACTIVE", "field": "", "message": ""}]
        details.append({
            "code": "INSPECT_COMMAND",
            "field": "command",
            "message": "python workflow/core/workflow-recovery.py --inspect --json",
        })
        if include_takeover and dispatch is not None and inspection is not None:
            command = self.takeover_command(dispatch, inspection)
            if command is not None:
                details.append({"code": "TAKEOVER_COMMAND", "field": "command", "message": command})
            elif wait_message:
                details.append({"code": "WAIT_ADVICE", "field": "advice", "message": wait_message})
        elif wait_message:
            details.append({"code": "WAIT_ADVICE", "field": "advice", "message": wait_message})
        return details

    def finalize_planning(self, *, token: str | None = None) -> dict[str, Any]:
        """Publish the assembled SlicePlanning candidate as the stage result.

        This is the only publication entry point for normal planning: the expert
        runs ``--check-plan`` and has no publish right. The call is idempotent for
        one candidate revision, so replaying it after a failure only re-validates.
        ``token`` is optional and only pins the revision a caller already checked.
        """

        expected_token = token
        state = self.require_state()
        if not read_current_dispatch_lease(self.project_root, state)[0]:
            raise WorkflowError("Runtime lease support is required.", "FINALIZE_UNAVAILABLE")
        if state.get("activeDispatch") is None:
            # Without an active dispatch, dispatch_identity returns None and the
            # lease path below would fail with a bare TypeError; report the
            # recoverable scene instead.
            raise WorkflowError(
                "Planning publication requires an active dispatch. "
                "Run --next and execute the beginCommand it returns first.",
                "DISPATCH_MISSING",
                details=[
                    {"code": "DISPATCH_MISSING", "field": "", "message": ""},
                    {
                        "code": "INSPECT_COMMAND",
                        "field": "command",
                        "message": "python workflow/core/workflow-recovery.py --inspect --json",
                    },
                ],
            )
        from workflow_runtime import dispatch_identity, dispatch_lease_path, dispatch_operation_lock, read_dispatch_lease, write_dispatch_lease
        lease_file = dispatch_lease_path(self.project_root, dispatch_identity(state))
        with dispatch_operation_lock(lease_file):
            lease = read_dispatch_lease(self.project_root, state)
            dispatch = state.get("activeDispatch") or {}
            check = self.planning_publication_check(state, dispatch, lease)
            if not check["eligible"]:
                if check.get("receipt") is not None:
                    return self.already_committed(state, check["receipt"])
                if check.get("code") == "FINALIZE_INVALID":
                    raise WorkflowError(check["message"], "FINALIZE_INVALID")
                inspection = self.execution_inspection(state, dispatch)
                raise WorkflowError(
                    check.get("message", "Planning publication prerequisites are not satisfied."),
                    check.get("code", "DISPATCH_ACTIVE"),
                    details=self.dispatch_refusal_details(
                        dispatch=dispatch,
                        inspection=inspection,
                        wait_message=(
                            "No launch lease exists for this dispatch. Inspect the scene; when the "
                            "expert exit is confirmed, take the attempt over before publishing."
                            if lease is None
                            else (
                                "The execution may still be running. Inspect and wait for it instead of "
                                "taking it over before the expert returned."
                                if self.execution_may_be_alive(state, dispatch)
                                else None
                            )
                        ),
                    ),
                )
            status = lease.get("status")
            proposal = check["proposal"]
            token = proposal["repairToken"]
            if expected_token is not None and expected_token != token:
                raise WorkflowError(
                    "Plan changed since it was checked; run --check-plan again.",
                    "FINALIZE_INVALID",
                    # Concurrent recheck: takeover is meaningless here, only point
                    # back at the inspect/check cycle.
                    details=[
                        {"code": "FINALIZE_INVALID", "field": "", "message": ""},
                        {
                            "code": "INSPECT_COMMAND",
                            "field": "command",
                            "message": "python workflow/core/workflow-recovery.py --inspect --json",
                        },
                    ],
                )
            if status == "result_ready":
                # Replaying a publication whose plan target now exists would
                # recompute a different token, so the published revision is what
                # identifies it: only re-validate, never publish a second time.
                if lease.get("lastPlanningChangesHash") != proposal.get("revision"):
                    raise WorkflowError(
                        "This dispatch already published a different plan revision; inspect the lease before republishing.",
                        "DISPATCH_ACTIVE",
                    )
                if sha256_file(self.resolve_project_path(state["activeDispatch"]["resultFile"], must_exist=True)) != lease.get("lastPlanningResultSha256"):
                    raise WorkflowError("Assembled result changed; check the plan again.", "FINALIZE_INVALID")
                self.validate_result("SlicePlanning", state["activeDispatch"]["resultFile"])
                return self.active_dispatch_action(state)
            audit_dir = self.resolve_project_path(str(Path(state["planDir"]) / "repairs" / token))
            audit_dir.mkdir(parents=True, exist_ok=True)
            target = self.resolve_project_path(str(Path(state["planDir"]) / "slice-plan.json"))
            result_path = self.resolve_project_path(state["activeDispatch"]["resultFile"])
            before = target.read_bytes() if target.exists() else None
            result_before = result_path.read_bytes() if result_path.exists() else None
            if before is not None:
                (audit_dir / "original-plan.json").write_bytes(before)
            if result_before is not None:
                (audit_dir / "original-result.json").write_bytes(result_before)
            for relative, content in proposal["_contexts"].items():
                context = self.resolve_project_path(relative)
                context.parent.mkdir(parents=True, exist_ok=True)
                if context.exists() and context.read_bytes() != content.encode("utf-8"):
                    raise WorkflowError("Generated context was modified; refusing overwrite.", "FINALIZE_INVALID")
                context.write_bytes(content.encode("utf-8"))
            plan_bytes = (json_dumps(proposal["_plan"]) + "\n").encode("utf-8")
            candidate = audit_dir / "candidate-plan.json"
            candidate.write_bytes(plan_bytes)
            os.replace(candidate, target)
            try:
                self.validate_slice_plan(state)
                result = {"workflowId": state["workflowId"], "requirementHash": state["requirement"]["hash"],
                    "stage": "SlicePlanning", "agent": state["activeDispatch"]["agent"], "attempt": state["activeDispatch"]["attempt"],
                    "status": "passed", "summary": "Expert-declared ready plan changes assembled and validated.",
                    "artifacts": [{"path": str(target.relative_to(self.project_root)), "sha256": hashlib.sha256(plan_bytes).hexdigest()}]
                        + [{"path": relative, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}
                           for relative, content in proposal["_contexts"].items()],
                    "checks": [{"name": "slice-plan-contract", "passed": True, "command": "coordinator --check-plan"}],
                    "findings": [], "nextAction": "continue"}
                self.validate_stage_result(state, "SlicePlanning", result, result_path)
                staged_result = audit_dir / "candidate-result.json"
                staged_result.write_bytes((json_dumps(result) + "\n").encode("utf-8"))
                result_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged_result, result_path)
            except Exception:
                if before is None:
                    target.unlink(missing_ok=True)
                else:
                    rollback = audit_dir / "rollback-plan.json"
                    rollback.write_bytes(before)
                    os.replace(rollback, target)
                raise
            (audit_dir / "audit.json").write_text(json_dumps({"workflowId": state["workflowId"], "dispatch": state["activeDispatch"],
                "generation": lease.get("generation"), "beforeSha256": hashlib.sha256(before).hexdigest() if before is not None else None,
                "afterSha256": sha256_file(target), "changesFile": proposal["planChangesFile"], "validated": True, "createdAt": now_iso()}), encoding="utf-8")
            lease.update({"status": "result_ready", "returnOutcome": "assembled_valid_plan", "lastPlanningChangesHash": proposal["_revision"],
                          "lastPlanningToken": token, "lastPlanningResultSha256": sha256_file(result_path)})
            write_dispatch_lease(lease_file, lease)
        return self.active_dispatch_action(state)

    def no_safe_repair(
        self, errors: list[Any] | None = None, *, next_step: str | None = None
    ) -> dict[str, Any]:
        """The one shape every refused automatic repair reports.

        The refusal is about the safe automatic path, not about the main agent's
        authority: the errors it saw and a concrete next step always travel with
        it, so a refusal is never a dead end.
        """

        return {
            "repairable": False,
            "reason": NO_SAFE_REPAIR_REASON,
            "errors": list(errors or []),
            "nextStep": next_step or NO_SAFE_REPAIR_NEXT_STEP,
        }

    def _read_slice_machine_record(
        self, state: dict[str, Any], dispatch: dict[str, Any], path: Path
    ) -> dict[str, Any]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(
                f"Slice machine record is unreadable: {path.relative_to(self.project_root)}: {exc}",
                "RESULT_EVIDENCE_INCOMPLETE",
            ) from exc
        if not isinstance(record, dict):
            raise WorkflowError("Slice machine record must be an object.", "RESULT_EVIDENCE_INCOMPLETE")
        expected = {
            "workflowId": state["workflowId"],
            "requirementHash": state["requirement"].get("hash"),
            "sliceId": dispatch.get("sliceId"),
            "attempt": dispatch.get("attempt"),
        }
        mismatched = [key for key, value in expected.items() if record.get(key) != value]
        if mismatched:
            raise WorkflowError(
                "Slice machine record identity mismatch: " + ", ".join(mismatched),
                "RESULT_STALE_OR_MISMATCHED",
            )
        if record.get("name") not in LOCAL_CHECK_NAMES:
            raise WorkflowError(
                f"Unsupported Slice machine check: {record.get('name')!r}",
                "RESULT_EVIDENCE_INCOMPLETE",
            )
        for field in ("status", "command", "exitCode", "files", "logFile"):
            if field not in record:
                raise WorkflowError(
                    f"Slice machine record is missing {field}: {path.relative_to(self.project_root)}",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
        return record

    def assemble_slice_machine_fields(
        self, state: dict[str, Any], dispatch: dict[str, Any], candidate: dict[str, Any]
    ) -> None:
        """Rehydrate only machine-owned Slice fields from exact attempt records."""

        check_records: dict[str, tuple[Path, dict[str, Any]]] = {}
        check_dir = self.resolve_project_path(str(Path(state["planDir"]) / "slice-checks"))
        discovered = sorted(
            path for path in check_dir.glob(
                f"{dispatch.get('sliceId')}-attempt-{dispatch.get('attempt')}-*.json"
            ) if path.is_file()
        ) if check_dir.is_dir() else []
        for path in discovered:
            record = self._read_slice_machine_record(state, dispatch, path)
            name = record["name"]
            if name in check_records:
                raise WorkflowError(
                    f"Multiple machine records for localChecks[{name}] in the same attempt; choose neither automatically.",
                    "RESULT_EVIDENCE_CONFLICT",
                )
            check_records[name] = (path, record)

        supplied = candidate.get("localChecks")
        if not isinstance(supplied, list):
            raise WorkflowError("Slice result localChecks must be an array.", "RESULT_INVALID")
        assembled: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, check in enumerate(supplied):
            if not isinstance(check, dict):
                raise WorkflowError(f"localChecks[{index}] must be an object.", "RESULT_INVALID")
            name = check.get("name")
            if name in seen:
                raise WorkflowError(f"Duplicate local check {name}.", "RESULT_EVIDENCE_CONFLICT")
            seen.add(name)
            evidence = check.get("evidence")
            selected: tuple[Path, dict[str, Any]] | None = None
            if isinstance(evidence, str) and evidence.strip():
                evidence_path = self.resolve_project_path(evidence, must_exist=True)
                selected = (evidence_path, self._read_slice_machine_record(state, dispatch, evidence_path))
                if selected[1].get("name") != name:
                    raise WorkflowError(
                        f"localChecks[{index}].evidence names {selected[1].get('name')}, expected {name}.",
                        "RESULT_EVIDENCE_CONFLICT",
                    )
                discovered_item = check_records.get(name)
                if discovered_item and discovered_item[0] != evidence_path:
                    raise WorkflowError(
                        f"Multiple conflicting machine records for localChecks[{name}].",
                        "RESULT_EVIDENCE_CONFLICT",
                    )
            elif name in check_records:
                selected = check_records[name]
            else:
                raise WorkflowError(
                    f"localChecks[{index}] has no exact machine record for {name}.",
                    "RESULT_EVIDENCE_INCOMPLETE",
                )
            path, record = selected
            assembled.append({
                "name": record["name"],
                "status": record["status"],
                "command": record["command"],
                "exitCode": record["exitCode"],
                "files": record["files"],
                "evidence": str(path.relative_to(self.project_root)),
                **({"summary": check["summary"]} if isinstance(check.get("summary"), str) else {}),
            })

        # A capture command can hand back a complete localChecks fragment.  If
        # the draft omitted it, include all unambiguous records from this exact
        # attempt; never select a latest file among duplicates.
        for name, (path, record) in check_records.items():
            if name in seen:
                continue
            assembled.append({
                "name": name,
                "status": record["status"],
                "command": record["command"],
                "exitCode": record["exitCode"],
                "files": record["files"],
                "evidence": str(path.relative_to(self.project_root)),
            })
        candidate["localChecks"] = assembled

        # Core capture output is likewise machine-owned.  Rebuild only when a
        # successful handoff has no entries; failed/blocked results can preserve
        # their deliberately empty evidence while routing the failure.
        if candidate.get("status") == "passed" and not candidate.get("verificationEvidence"):
            plan = self.validate_slice_plan(state)
            planned = {
                flow["id"]: flow
                for item in plan.get("slices", []) if item.get("id") == dispatch.get("sliceId")
                for flow in item.get("coreFlows", [])
            }
            evidence_dir = self.resolve_project_path(str(Path(state["planDir"]) / "evidence" / dispatch["sliceId"]))
            entries: dict[str, dict[str, Any]] = {}
            if evidence_dir.is_dir():
                for path in sorted(evidence_dir.glob("*.json")):
                    try:
                        payload = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if not isinstance(payload, dict) or payload.get("attempt") != dispatch.get("attempt"):
                        continue
                    ids = [payload.get("coreFlowId")]
                    ids.extend(item.get("coreFlowId") for item in payload.get("flows", []) if isinstance(item, dict))
                    for flow_id in ids:
                        if flow_id not in planned:
                            continue
                        if flow_id in entries:
                            raise WorkflowError(
                                f"Multiple core-flow records for {flow_id}; capture output is ambiguous.",
                                "RESULT_EVIDENCE_CONFLICT",
                            )
                        flow = planned[flow_id]
                        entries[flow_id] = {
                            "id": flow_id,
                            "acIds": flow["acIds"],
                            "seamId": flow["seamId"],
                            "mode": "verification",
                            "status": payload.get("status"),
                            "command": payload.get("command"),
                            "exitCode": payload.get("exitCode"),
                            "evidence": str(path.relative_to(self.project_root)),
                        }
            if entries:
                candidate["verificationEvidence"] = [entries[key] for key in planned if key in entries]

    def result_repair_plan(self, state: dict[str, Any], lease: dict[str, Any] | None) -> dict[str, Any]:
        """Build a deterministic candidate in memory; never infer expert judgments."""
        dispatch = state.get("activeDispatch") or {}
        if not lease or dispatch.get("stage") not in STAGES:
            return self.no_safe_repair(
                next_step=(
                    "No dispatch is repairable right now. Run --next and follow the action it returns; "
                    "if the state itself is wrong, repair it directly."
                )
            )
        errors = []
        def error(code, message):
            errors.append({"code": code, "message": message})
        try:
            target = self.resolve_project_path(dispatch["resultFile"])
            source = target
            if not target.exists() and lease.get("supersededResultFile"):
                source = self.resolve_project_path(lease["supersededResultFile"], must_exist=True)
                if source.parent != target.parent / "superseded":
                    raise WorkflowError("Archived result is outside the dispatch archive.", "REPAIR_INVALID")
            original = source.read_bytes()
            candidate = json.loads(original)
            if not isinstance(candidate, dict):
                raise WorkflowError("Expert result draft must be an object.", "RESULT_INVALID")
            candidate = copy.deepcopy(candidate)
            identity = {"workflowId": state["workflowId"], "requirementHash": state["requirement"]["hash"],
                        "stage": dispatch["stage"], "agent": dispatch["agent"], "attempt": dispatch["attempt"]}
            if dispatch.get("sliceId"):
                identity.pop("stage")
                identity.update(sliceId=dispatch["sliceId"], acIds=state["slices"][dispatch["sliceId"]]["acIds"])
            for key, value in identity.items():
                if key in candidate and candidate[key] != value:
                    raise WorkflowError(f"Refusing to relabel a stale result: {key}.", "RESULT_STALE_OR_MISMATCHED")
                candidate[key] = value
            evidence_hash = None
            if dispatch.get("sliceId"):
                allowed = {"workflowId", "requirementHash", "sliceId", "agent", "attempt", "status",
                           "summary", "acIds", "artifacts", "verificationEvidence", "localChecks",
                           "findings", "nextAction", "unrelatedFailures", "blockingFailures"}
                candidate = {key: value for key, value in candidate.items() if key in allowed}
                self.assemble_slice_machine_fields(state, dispatch, candidate)
                for artifact in candidate.get("artifacts", []):
                    if not isinstance(artifact, dict) or not isinstance(artifact.get("path"), str):
                        raise WorkflowError("Each slice artifact requires path.", "RESULT_INVALID")
                    artifact["sha256"] = sha256_file(self.resolve_project_path(artifact["path"], must_exist=True))
            elif dispatch["stage"] == "QualityGate":
                evidence_path = self.resolve_project_path(dispatch["evidenceFile"], must_exist=True)
                evidence_bytes = evidence_path.read_bytes()
                bundle = json.loads(evidence_bytes)
                for key in ("workflowId", "requirementHash", "stage", "attempt"):
                    if bundle.get(key) != identity[key]:
                        raise WorkflowError(f"Evidence identity mismatch: {key}.", "RESULT_STALE_OR_MISMATCHED")
                terminal = bundle.get("executionState", "completed")
                if terminal not in {"completed", "error"}:
                    raise WorkflowError("Running evidence cannot be repaired into a terminal result.", "RESULT_EVIDENCE_INCOMPLETE")
                evidence_hash = hashlib.sha256(evidence_bytes).hexdigest()
                passed = terminal == "completed" and bundle.get("status") == "passed"
                # The machine check is rebuilt from the bundle; the expert's own
                # review check and report artifact are preserved, never replaced.
                references = [item for item in candidate.get("checks", [])
                              if isinstance(item, dict) and item.get("name") != "system-verification"]
                candidate["checks"] = [{"name": "system-verification", "scope": "system",
                    "command": "node workflow/runner/run-system-verification.mjs", "passed": passed, "exitCode": 0 if passed else 1,
                    "evidence": dispatch["evidenceFile"], "evidenceSha256": evidence_hash,
                    **({"runnerFailure": True} if terminal == "error" else {})}] + references
                report_path = dispatch.get("reportFile")
                if isinstance(report_path, str) and self.resolve_project_path(report_path).is_file():
                    candidate["artifacts"] = [{"path": report_path, "sha256": sha256_file(self.resolve_project_path(report_path))}]
                failed_names = {item.get("name") for item in bundle.get("checks", [])
                                if isinstance(item, dict) and item.get("passed") is False and not item.get("skipped")}
                if terminal == "error":
                    failed_names.add("verification-runner")
                for finding in candidate.get("findings", []) if isinstance(candidate.get("findings"), list) else []:
                    if not isinstance(finding, dict):
                        continue
                    if (finding.get("source") == "system" and finding.get("disposition") == "actionable"
                            and finding.get("failedCheck") in failed_names
                            and finding.get("evidence") in {None, bundle.get("logFile"), dispatch["evidenceFile"]}):
                        finding["evidence"] = dispatch["evidenceFile"]
                    affected = finding.get("affectedSliceIds")
                    if isinstance(affected, list) and all(isinstance(item, str) and item in state["slices"] for item in affected):
                        finding["affectedSliceIds"] = list(dict.fromkeys(affected))
            try:
                if dispatch.get("sliceId"):
                    self.validate_slice_result(dispatch["sliceId"], dispatch["resultFile"], candidate=candidate)
                else:
                    self.validate_stage_result(state, dispatch["stage"], candidate, target)
                if dispatch["stage"] == "SlicePlanning" and candidate.get("status") == "passed":
                    self.validate_slice_plan(state)
            except WorkflowError as exc:
                errors.extend(exc.details)
            original_hash = hashlib.sha256(original).hexdigest()
            candidate_hash = canonical_hash(candidate)
            token = canonical_hash({"dispatch": dispatch, "workflowId": state["workflowId"],
                "requirementHash": state["requirement"]["hash"], "generation": lease.get("generation", 0),
                "resumeCount": lease.get("resumeCount", 0), "original": original_hash,
                "candidate": candidate_hash, "evidence": evidence_hash, "sourceFile": str(source), "targetExists": target.exists()})
            return {"repairable": not errors, "repairToken": token, "errors": errors,
                "repairCategory": "result_envelope", "resultFile": dispatch["resultFile"],
                "changedFields": sorted(key for key in set(candidate) | set(json.loads(original)) if candidate.get(key) != json.loads(original).get(key) or (key in candidate) != (key in json.loads(original))),
                "repairCommand": f"python workflow/core/workflow-coordinator.py --repair-result {token} --json",
                "diagnosticCommand": "python workflow/core/workflow-coordinator.py --diagnose --json",
                "sourceResultFile": str(source.relative_to(self.project_root)),
                "_candidate": candidate, "_originalHash": original_hash}
        except (WorkflowError, OSError, ValueError, TypeError, KeyError) as exc:
            error(getattr(exc, "code", "RESULT_REPAIR_UNAVAILABLE"), str(exc))
            return self.no_safe_repair(
                errors,
                next_step=(
                    "The expert result cannot be repaired deterministically. Read the errors and the "
                    "result file, fix the cause yourself, then rerun the matching coordinator command."
                ),
            )

    def process_manager(self):
        path = self.project_root / "workflow/runner/workflow-process.py"
        spec = importlib.util.spec_from_file_location("workflow_process", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def environment_repair_plan(self, state, lease):
        dispatch = state.get("activeDispatch") or {}
        if not lease or dispatch.get("stage") != "QualityGate":
            return self.no_safe_repair(
                next_step=(
                    "No interrupted QualityGate verification is repairable right now. Run --next and "
                    "follow the action it returns."
                )
            )
        try:
            target = self.resolve_project_path(dispatch["evidenceFile"], must_exist=True)
            raw = target.read_bytes()
            bundle = json.loads(raw)
            expected = {"workflowId": state["workflowId"], "requirementHash": state["requirement"]["hash"],
                        "stage": dispatch["stage"], "attempt": dispatch["attempt"]}
            if any(bundle.get(key) != value for key, value in expected.items()) or bundle.get("executionState") != "running":
                return {"repairable": False}
            manager = self.process_manager()
            child = bundle.get("currentCheck") or {}
            records = [{"role": "child", "pid": child.get("pid"), "identity": child.get("processIdentity")},
                       {"role": "runner", "pid": bundle.get("runnerPid"), "identity": bundle.get("runnerIdentity")}]
            for item in records:
                item["status"] = manager.inspect(item["identity"], item["pid"])
            safe = all(item["status"] in {"exited", "owned"} for item in records)
            live_runner = any(
                item["role"] == "runner" and item["status"] == "owned" for item in records
            )
            errors: list[dict[str, str]] = []
            if live_runner:
                # An identity-matched runner that still runs is this attempt's
                # verification, not a leftover: the same attempt keeps waiting for
                # it. Only the naive PID check would stop an unrelated process here.
                safe = False
                errors.append({
                    "code": "RUNNER_STILL_RUNNING",
                    "message": ("The recorded runner is still alive; keep this attempt and wait for it "
                                "instead of stopping it."),
                })
            elif not safe:
                errors.append({
                    "code": "PROCESS_OWNERSHIP_UNVERIFIED",
                    "message": "Unknown/reused process identity; no process will be stopped.",
                })
            token = canonical_hash({"dispatch": dispatch, "generation": lease.get("generation", 0),
                                    "resumeCount": lease.get("resumeCount", 0), "evidenceHash": hashlib.sha256(raw).hexdigest(), "processes": records})
            return {"repairable": safe, "repairCategory": "verification_environment", "repairToken": token,
                    "processes": records, "runnerAlive": live_runner,
                    "reason": "Stop verified owned processes and finalize interrupted evidence; no verification rerun.",
                    "repairCommand": f"python workflow/core/workflow-coordinator.py --repair-environment {token} --json",
                    "errors": errors}
        except (OSError, ValueError, TypeError, KeyError, WorkflowError) as exc:
            return self.no_safe_repair(
                [{"code": "ENVIRONMENT_REPAIR_UNAVAILABLE", "message": str(exc)}],
                next_step=(
                    "The interrupted verification environment cannot be finalized automatically. Inspect "
                    "the evidence bundle and the recorded processes directly, then rerun --diagnose."
                ),
            )

    def repair_environment(self, token):
        state = self.require_state()
        if not read_current_dispatch_lease(self.project_root, state)[0]:
            raise WorkflowError("Runtime lease support is required for repair.", "REPAIR_UNAVAILABLE")
        from workflow_runtime import dispatch_lease_path, dispatch_identity, dispatch_operation_lock, read_dispatch_lease, write_dispatch_lease
        identity = dispatch_identity(state)
        if not identity:
            raise WorkflowError("No active dispatch.", "REPAIR_UNAVAILABLE")
        lease_path = dispatch_lease_path(self.project_root, identity)
        with dispatch_operation_lock(lease_path):
            lease = read_dispatch_lease(self.project_root, state)
            if not lease or lease.get("status") not in {"awaiting_resume", "stopped", "result_ready"}:
                raise WorkflowError("Environment repair requires a returned expert.", "DISPATCH_ACTIVE")
            plan = self.environment_repair_plan(state, lease)
            if not plan.get("repairable") or plan.get("repairToken") != token:
                raise WorkflowError("Environment changed or ownership is unknown; diagnose again.", "REPAIR_INVALID")
            audit_dir = self.resolve_project_path(str(Path(state["planDir"]) / "repairs" / token))
            audit_dir.mkdir(parents=True, exist_ok=True)
            target = self.resolve_project_path(state["activeDispatch"]["evidenceFile"], must_exist=True)
            original = target.read_bytes()
            backup = audit_dir / "original-evidence.json"
            if not backup.exists():
                backup.write_bytes(original)
            audit = {"workflowId": state["workflowId"], "dispatch": state["activeDispatch"],
                     "generation": lease.get("generation", 0), "beforeSha256": hashlib.sha256(original).hexdigest(),
                     "processes": plan["processes"], "reason": plan["reason"], "startedAt": now_iso(), "completed": False}
            audit_path = audit_dir / "audit.json"
            audit_path.write_text(json_dumps(audit) + "\n", encoding="utf-8")
            manager = self.process_manager()
            try:
                for record in plan["processes"]:
                    if record["status"] == "owned" and manager.inspect(record["identity"], record["pid"]) != "exited":
                        manager.stop(record["identity"])
                # Only the existing runner finalizer may change machine evidence.
                runner = self.project_root / "workflow/runner/run-system-verification.mjs"
                finalized = subprocess.run(["node", str(runner), "--finalize-interrupted"], cwd=self.project_root,
                                           capture_output=True, text=True, timeout=30)
                after = json.loads(target.read_bytes())
                if finalized.returncode not in {0, 1} or after.get("executionState") not in {"completed", "error"}:
                    raise WorkflowError("Owned processes were inspected/stopped but finalization is incomplete; diagnose again.", "ENVIRONMENT_FINALIZE_FAILED")
                audit.update({"completed": True, "afterSha256": sha256_file(target), "completedAt": now_iso()})
                # A verified running -> terminal transition is new evidence, not a fresh stage attempt.
                lease.update({"executionFailureResumeCount": 0, "noProgressResumeCount": 0, "environmentRepairToken": token})
                write_dispatch_lease(lease_path, lease)
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                audit["error"] = type(exc).__name__
                raise WorkflowError("Environment repair stopped safely; diagnose again: " + str(exc), "ENVIRONMENT_REPAIR_FAILED") from exc
            finally:
                audit_path.write_text(json_dumps(audit) + "\n", encoding="utf-8")
        return self.active_dispatch_action(state)

    def repair_result(self, token: str) -> dict[str, Any]:
        state = self.require_state()
        if not read_current_dispatch_lease(self.project_root, state)[0]:
            raise WorkflowError("Runtime lease support is required for repair.", "REPAIR_UNAVAILABLE")
        from workflow_runtime import dispatch_lease_path, dispatch_identity, dispatch_operation_lock, read_dispatch_lease, write_dispatch_lease
        identity = dispatch_identity(state)
        if not identity:
            raise WorkflowError("No active dispatch to repair.", "REPAIR_UNAVAILABLE")
        lease_path = dispatch_lease_path(self.project_root, identity)
        with dispatch_operation_lock(lease_path):
            lease = read_dispatch_lease(self.project_root, state)
            if not lease or lease.get("status") not in {"awaiting_resume", "stopped", "result_ready"}:
                raise WorkflowError("Confirm the foreground expert has stopped before repair.", "DISPATCH_ACTIVE")
            if lease.get("status") == "result_ready" and lease.get("lastRepairToken") == token:
                dispatch = state["activeDispatch"]
                if sha256_file(self.resolve_project_path(dispatch["resultFile"], must_exist=True)) != lease.get("lastRepairResultSha256"):
                    raise WorkflowError("Repaired result changed; diagnose again.", "REPAIR_INVALID")
                if dispatch.get("sliceId"):
                    self.validate_slice_result(dispatch["sliceId"], dispatch["resultFile"])
                else:
                    self.validate_result(dispatch["stage"], dispatch["resultFile"])
                return self.active_dispatch_action(state)
            plan = self.result_repair_plan(state, lease)
            if not plan.get("repairable") or plan.get("repairToken") != token:
                raise WorkflowError("Repair token is stale or candidate is invalid; diagnose again. " + json_dumps(plan.get("errors", [])), "REPAIR_INVALID")
            target = self.resolve_project_path(plan["resultFile"])
            audit_dir = self.resolve_project_path(str(Path(state["planDir"]) / "repairs" / token))
            audit_dir.mkdir(parents=True, exist_ok=True)
            original = self.resolve_project_path(plan["sourceResultFile"], must_exist=True).read_bytes()
            if hashlib.sha256(original).hexdigest() != plan["_originalHash"]:
                raise WorkflowError("Result changed during repair.", "REPAIR_INVALID")
            backup = audit_dir / "original.json"
            if not backup.exists():
                backup.write_bytes(original)
            candidate = json_dumps(plan["_candidate"]) + "\n"
            temporary = audit_dir / "candidate.json"
            temporary.write_bytes(candidate.encode("utf-8"))
            audit = {"workflowId": state["workflowId"], "dispatch": state["activeDispatch"],
                "generation": lease.get("generation", 0), "beforeSha256": plan["_originalHash"],
                "afterSha256": hashlib.sha256(candidate.encode("utf-8")).hexdigest(),
                "changedFields": plan["changedFields"], "reason": "validated deterministic result envelope repair",
                "validated": True, "createdAt": now_iso()}
            (audit_dir / "audit.json").write_text(json_dumps(audit) + "\n", encoding="utf-8")
            os.replace(temporary, target)
            lease.update({"status": "result_ready", "returnOutcome": "repaired_valid_handoff", "returnedAt": now_iso(),
                          "lastRepairToken": token, "lastRepairResultSha256": audit["afterSha256"]})
            write_dispatch_lease(lease_path, lease)
        return self.active_dispatch_action(state)

    def diagnose(self) -> dict[str, Any]:
        """Read-only diagnostics remain usable even while the lease is running."""
        state = self.require_state()
        available, lease = read_current_dispatch_lease(self.project_root, state)
        dispatch = state.get("activeDispatch") or {}
        validation = None
        if dispatch.get("resultFile"):
            try:
                validation = (self.validate_slice_result(dispatch["sliceId"], dispatch["resultFile"])
                              if dispatch.get("sliceId") else self.validate_result(dispatch["stage"], dispatch["resultFile"]))
            except (WorkflowError, OSError, ValueError) as exc:
                validation = {"valid": False, "code": getattr(exc, "code", "IO_OR_JSON_ERROR"), "message": str(exc), "errors": getattr(exc, "details", [])}
        repair = self.result_repair_plan(state, lease)
        repair = {key: value for key, value in repair.items() if not key.startswith("_")}
        planning = self.planning_candidate(state, lease)
        planning = {key: value for key, value in planning.items() if not key.startswith("_")}
        inspection = self.execution_inspection(state, dispatch)
        # Read-only diagnostics stay usable in every scene, including the one where
        # a takeover is refused: report the refusal as the condition instead of
        # printing a command that would not run.
        command = self.takeover_command(dispatch, inspection)
        return redact_sensitive({"workflowId": state["workflowId"], "dispatch": dispatch, "resultRepair": repair,
            "planningFinalize": planning,
            "environmentRepair": self.environment_repair_plan(state, lease),
            "lease": lease if available else None, "validation": validation,
            "recoveryCommand": command,
            "recoveryCondition": (
                "A takeover is refused outright while the host records this execution as still "
                "running; stop it and confirm the exit first."
                if command is None
                else "Only after the old foreground expert is confirmed stopped"
                + (
                    ". --force is included because the recorded host state cannot prove that exit; "
                    "it records your own confirmation and never replaces it."
                    if self.takeover_force_required(dispatch, inspection)
                    else "."
                )
            )})

    def _committed_result_integrity(self, result_file: str, artifact_owners: dict[str, str] | None = None) -> None:
        """Check only the durable parts of a committed result, without routing it."""

        result_path = self.resolve_project_path(result_file, must_exist=True)
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError(
                f"Committed result is not valid JSON: {result_file}",
                "COMMITTED_RESULT_INVALID_JSON",
            ) from exc
        if not isinstance(result, dict):
            raise WorkflowError(
                f"Committed result must be a JSON object: {result_file}",
                "COMMITTED_RESULT_INVALID_JSON",
            )

        status = result.get("status")
        next_action = result.get("nextAction")
        checks = result.get("checks")
        if checks is None:
            checks = result.get("localChecks")
        status_mismatch = (
            status not in {"passed", "failed", "blocked"}
            or next_action not in {"continue", "rework", "replan", "block", "retry"}
            or (status == "passed" and next_action != "continue")
            or (status == "passed" and isinstance(checks, list) and any(
                isinstance(check, dict)
                and (check.get("passed") is False or check.get("status") in {"failed", "error"})
                for check in checks
            ))
            or (status != "passed" and next_action == "continue")
            or (status == "blocked" and next_action != "block")
            or (next_action == "block" and status != "blocked")
            or (next_action in {"rework", "replan", "retry"} and status != "failed")
        )
        if not isinstance(checks, list) or status_mismatch:
            raise WorkflowError(
                f"Committed result status/nextAction is inconsistent: {result_file}",
                "COMMITTED_RESULT_STATUS_MISMATCH",
            )

        artifacts = result.get("artifacts")
        if not isinstance(artifacts, list):
            raise WorkflowError(
                f"Committed result artifacts are invalid: {result_file}",
                "ARTIFACT_HASH_MISMATCH",
            )
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                raise WorkflowError(
                    f"Committed result artifact is invalid: {result_file}",
                    "ARTIFACT_HASH_MISMATCH",
                )
            expected_hash = artifact.get("sha256")
            if expected_hash is None:
                continue
            artifact_path = artifact.get("path")
            if not isinstance(artifact_path, str) or not isinstance(expected_hash, str):
                raise WorkflowError(
                    f"Committed result artifact hash is invalid: {artifact_path!r}",
                    "ARTIFACT_HASH_MISMATCH",
                )
            # A later hash-verified successful commit may legitimately replace
            # this file. Historical result bytes remain immutable.
            if artifact_owners and artifact_owners.get(artifact_path, result_file) != result_file:
                continue
            try:
                resolved = self.resolve_project_path(artifact_path, must_exist=True)
                actual_hash = sha256_file(resolved)
            except (WorkflowError, OSError) as exc:
                raise WorkflowError(
                    f"Committed result artifact cannot be verified: {artifact_path}",
                    "ARTIFACT_HASH_MISMATCH",
                ) from exc
            if actual_hash != expected_hash:
                raise WorkflowError(
                    f"Committed result artifact sha256 mismatch: {artifact_path}",
                    "ARTIFACT_HASH_MISMATCH",
                )

    def check_state(self, deep: bool = False) -> dict[str, Any]:
        """Read-only health report for a directly repaired workflow state.

        This never repairs anything, never kills a process and is never a
        prerequisite for the main agent's own edits: a state too broken to run
        this command is still repairable by hand.
        """

        report: dict[str, Any] = {
            "valid": True,
            "deep": bool(deep),
            "errors": [],
            "diagnostics": [],
        }
        try:
            raw = self.load_state(validate=False)
        except WorkflowError as exc:
            report["valid"] = False
            report["errors"].extend(exc.details or [{"code": exc.code, "message": str(exc)}])
            return report
        if raw is None:
            report["valid"] = False
            report["errors"].append(
                {"code": "STATE_MISSING", "message": "No workflow state exists."}
            )
            return report
        report["workflowId"] = raw.get("workflowId")
        report["status"] = raw.get("status")
        report["currentStage"] = raw.get("currentStage")
        try:
            self.validate_state(raw)
        except WorkflowError as exc:
            report["valid"] = False
            report["errors"].extend(
                exc.details or [{"code": exc.code, "message": str(exc)}]
            )
        if not deep:
            return report

        def fail(code: str, message: str) -> None:
            report["valid"] = False
            report["errors"].append({"code": code, "message": message})

        def warn(message: str) -> None:
            report["diagnostics"].append(message)

        if (raw.get("requirement") or {}).get("historyFile"):
            try:
                self.read_clarify_history(raw)
            except WorkflowError as exc:
                fail(exc.code, str(exc))

        conditions = self.external_condition_view(raw)
        if conditions:
            report["externalConditions"] = conditions
            for condition in conditions:
                warn(
                    "Unresolved external condition "
                    f"{condition.get('findingId')} from {condition.get('stage')} "
                    f"{condition.get('sliceId') or ''} (result {condition.get('resultFile')}); "
                    "recheck it and record the verified resolution before the next final verification."
                )
        dispatch = raw.get("activeDispatch") or {}
        if dispatch:
            slice_id = dispatch.get("sliceId")
            if dispatch.get("stage") == "SliceExecution" and slice_id in (raw.get("slices") or {}):
                expected = self.expected_slice_result_file(
                    raw, str(slice_id), int(dispatch.get("attempt", 0))
                )
                if dispatch.get("resultFile") != expected:
                    fail(
                        "DISPATCH_RESULT_PATH_MISMATCH",
                        f"activeDispatch.resultFile {dispatch.get('resultFile')!r} is not the "
                        f"attempt-scoped path {expected!r}.",
                    )
                slice_state = raw["slices"][str(slice_id)]
                if slice_state.get("status") not in {
                    "ready",
                    "running",
                    "rework",
                    "blocked",
                }:
                    fail(
                        "DISPATCH_SLICE_STATE_MISMATCH",
                        f"Slice {slice_id} is {slice_state.get('status')!r} while it is dispatched.",
                    )
            executor = dispatch.get("agent")
            if dispatch.get("stage") == "SliceExecution" and executor not in SLICE_EXECUTION_AGENTS:
                fail(
                    "DISPATCH_EXECUTOR_INVALID",
                    f"Slice executor {executor!r} is not one of {sorted(SLICE_EXECUTION_AGENTS)}.",
                )
            if executor == "main-agent" and (dispatch.get("stage") != "SliceExecution"):
                fail(
                    "DISPATCH_EXECUTOR_INVALID",
                    "Only SliceExecution may run with the main-agent executor.",
                )

        if raw.get("slices") and raw.get("slicePlanFile"):
            try:
                plan = self.validate_slice_plan(raw)
                if plan.get("requirementHash") != (raw.get("requirement") or {}).get("hash"):
                    fail(
                        "REQUIREMENT_DRIFT",
                        "The slice plan belongs to a different requirement hash.",
                    )
            except WorkflowError as exc:
                fail(getattr(exc, "code", "SLICE_PLAN_INVALID"), str(exc))

        committed: list[str] = []
        for stage in STAGES:
            value = ((raw.get("stages") or {}).get(stage) or {}).get("resultFile")
            if isinstance(value, str):
                committed.append(value)
        for slice_state in (raw.get("slices") or {}).values():
            value = (slice_state or {}).get("resultFile")
            if isinstance(value, str):
                committed.append(value)
        # Derive current artifact claims from durable receipts in commit order,
        # never from mutable result timestamps or an uncommitted declaration.
        artifact_owners: dict[str, str] = {}
        for entry in raw.get("events", []):
            if entry.get("kind") != "result.committed":
                continue
            receipt = entry.get("payload", {})
            result_file = receipt.get("resultFile")
            try:
                path = self.resolve_project_path(result_file, must_exist=True)
                if sha256_file(path) != receipt.get("resultSha256"):
                    fail("COMMITTED_RESULT_HASH_MISMATCH", f"Committed result was changed: {result_file}")
                    continue
                result = json.loads(path.read_text(encoding="utf-8"))
                if (receipt.get("status"), receipt.get("nextAction")) != ("passed", "continue"):
                    continue
                for artifact in result.get("artifacts", []):
                    if isinstance(artifact, dict) and artifact.get("sha256") and isinstance(artifact.get("path"), str):
                        artifact_owners[artifact["path"]] = result_file
            except (WorkflowError, OSError, ValueError, TypeError) as exc:
                fail("COMMITTED_RESULT_INVALID", f"Cannot verify committed receipt {result_file}: {exc}")
        existing = []
        for result_file in dict.fromkeys([*committed, *artifact_owners.values()]):
            try:
                self.resolve_project_path(result_file, must_exist=True)
            except WorkflowError:
                fail(
                    "COMMITTED_RESULT_MISSING",
                    f"Committed result file is missing: {result_file}",
                )
                continue
            try:
                self._committed_result_integrity(result_file, artifact_owners)
            except WorkflowError as exc:
                fail(getattr(exc, "code", "COMMITTED_RESULT_STATUS_MISMATCH"), str(exc))
            existing.append(result_file)
        report["committedResults"] = existing

        if raw.get("status") == "completed":
            report["completion"] = self.verify_completed_state(raw)
            for item in report["completion"]["errors"]:
                fail(item["code"], item["message"])
        elif raw.get("status") in {"running", "ready"}:
            try:
                _matrix_path, _matrix, missing = self.acceptance_evidence(raw)
                if missing:
                    report["pendingAcceptance"] = missing
            except (WorkflowError, OSError, ValueError, TypeError) as exc:
                warn(f"Acceptance evidence is not computable yet: {exc}")

        try:
            available, lease_observation, lease = read_current_dispatch_lease_diagnostic(
                self.project_root, raw
            )
        except (OSError, ValueError, TypeError) as exc:
            available, lease_observation, lease = False, "unreadable", None
            warn(f"Dispatch lease is unreadable: {exc}")
        if dispatch:
            if not available:
                warn("The dispatch lease runtime is unavailable; execution ownership is unobservable.")
            elif lease_observation == "missing":
                report["lease"] = {"observation": "missing"}
                warn("The active dispatch has no launch lease file; this does not prove that its execution exited.")
            elif lease_observation == "unreadable":
                report["lease"] = {"observation": "unreadable"}
                warn("The active dispatch lease is missing, corrupt, or belongs to another identity; diagnose it before recovery.")
            elif lease is not None:
                state_generation = int(dispatch.get("executionGeneration", 1))
                lease_generation = int(lease.get("generation", 1))
                report["lease"] = {
                    "observation": "ok",
                    "status": lease.get("status"),
                    "generation": lease_generation,
                    "executor": dispatch.get("agent"),
                    "agentId": lease.get("agentId"),
                    "sessionId": lease.get("sessionId"),
                    "toolUseId": lease.get("toolUseId"),
                }
                if lease_generation != state_generation:
                    warn(
                        "The lease generation differs from activeDispatch.executionGeneration "
                        f"({lease_generation} != {state_generation}); state is authoritative. "
                        "Run --reconcile-lease only after confirming the execution stopped."
                    )
                if lease.get("status") in {"launching", "resuming", "running"}:
                    warn(
                        "The lease still looks active. This is an observation record, not proof "
                        "that the executor is alive; verify the real host execution state."
                    )
                if raw.get("status") == "completed":
                    warn("A completed workflow still holds an active dispatch.")
        if dispatch.get("stage") == "QualityGate":
            try:
                runner, check_process, notes = self.inspect_quality_processes(raw, dispatch)
            except (OSError, ValueError, TypeError) as exc:
                runner, check_process, notes = "unknown", "unknown", [str(exc)]
            report["processes"] = {"runner": runner, "checkProcess": check_process}
            for note in notes:
                warn(note)
            if runner in {"running", "unknown"}:
                warn(
                    "A QualityGate runner may still be alive. Do not create a new attempt or "
                    "hand-write interrupted evidence; resolve it with the runner commands."
                )
        return report

    def retry_dispatch(self, reason: str) -> dict[str, Any]:
        """Main-agent recovery after diagnosis; no user decision artifact required."""
        state = self.require_state()
        if not state.get("activeDispatch") or not reason or not reason.strip() or reason == "EXPERT_EXECUTION_FAILED":
            raise WorkflowError("Recovery requires an active dispatch and a concrete diagnosis/repair reason.", "RETRY_DECISION_INVALID")
        runtime = self.runtime_module()
        dispatch_lease_path = runtime.dispatch_lease_path
        dispatch_identity = runtime.dispatch_identity
        dispatch_operation_lock = runtime.dispatch_operation_lock
        read_dispatch_lease = runtime.read_dispatch_lease
        write_dispatch_lease = runtime.write_dispatch_lease
        identity = dispatch_identity(state)
        if identity is None:
            raise WorkflowError("Recovery requires a resolvable active dispatch.", "RETRY_DECISION_INVALID")
        lease_path = dispatch_lease_path(self.project_root, identity)
        with dispatch_operation_lock(lease_path):
            lease = read_dispatch_lease(self.project_root, state)
            if not lease:
                raise WorkflowError("No launch lease to recover; diagnose again.", "RETRY_DECISION_INVALID")
            if lease.get("status") not in {"awaiting_resume", "stopped", "result_ready", "launching", "resuming"}:
                raise WorkflowError(
                    f"Lease is {lease.get('status', 'invalid')}; diagnose again before resetting the retry budget.",
                    "RETRY_DECISION_INVALID",
                )
            lease["noProgressResumeCount"] = 0
            lease["executionFailureResumeCount"] = 0
            lease["retryDecisionAt"] = now_iso()
            write_dispatch_lease(lease_path, lease)
        self.event(state, "dispatch.recovered", {"dispatch": state["activeDispatch"], "reason": redact_sensitive(reason)})
        self.save_state(state)
        return self.active_dispatch_action(state)

    def status(self) -> dict[str, Any]:
        """The full recorded state, read-only.

        ``--next`` owns the one write this read cannot avoid - healing a
        finalization that was interrupted between its artifacts and its state save
        - because ``--next`` is the main agent's single entry point into the loop.
        Reading the state must not repair it behind the caller's back.
        """

        return self.require_state()


def print_result(value: Any, as_json: bool) -> None:
    if as_json:
        print(json_dumps(value))
        return
    if isinstance(value, dict) and "action" in value:
        print(f"action={value.get('action')} stage={value.get('stage')} agent={value.get('agent')}")
        return
    if isinstance(value, dict) and {"valid", "deep", "errors"}.issubset(value):
        print(f"state valid={value['valid']} workflow={value.get('workflowId')}")
        for item in value["errors"]:
            print(f"  error [{item['code']}] {item['message']}")
        for text in value.get("diagnostics", []):
            print(f"  diagnostic {text}")
        return
    if isinstance(value, dict) and "workflowId" in value:
        print(
            f"workflow={value.get('workflowId')} status={value.get('status')} "
            f"currentStage={value.get('currentStage')}"
        )
        return
    print(json_dumps(value))


def main() -> int:
    parser = argparse.ArgumentParser(description="auto-development v4 deterministic workflow coordinator")
    parser.add_argument("--init", metavar="WORKFLOW_ID")
    parser.add_argument("--plan-dir", help="Plan directory used by --init; --reset always uses state.planDir")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Reset the current workflow only; do not combine with --plan-dir",
    )
    parser.add_argument("--record-clarify", nargs=2, metavar=("QUESTION_FILE", "ANSWER_FILE"))
    parser.add_argument("--complete-clarify", action="store_true")
    parser.add_argument("--adopt-requirements", action="store_true")
    parser.add_argument("--record-decision", metavar="DECISION_FILE")
    parser.add_argument("--record-blocker-resolution", metavar="DECISION_FILE")
    parser.add_argument("--resolve-blocker", action="store_true")
    parser.add_argument("--block-requirements", metavar="REASON")
    parser.add_argument("--next", action="store_true")
    parser.add_argument("--begin-stage", choices=sorted(STAGES))
    parser.add_argument("--begin-slice", metavar="SLICE_ID")
    parser.add_argument("--retry-slice", metavar="SLICE_ID")
    parser.add_argument("--executor", default=DEFAULT_SLICE_EXECUTOR, choices=sorted(SLICE_EXECUTION_AGENTS))
    parser.add_argument("--reconcile-lease", action="store_true")
    parser.add_argument("--validate-result", nargs=2, metavar=("STAGE", "RESULT_FILE"))
    parser.add_argument("--validate-slice-result", nargs=2, metavar=("SLICE_ID", "RESULT_FILE"))
    parser.add_argument("--commit-result", nargs=2, metavar=("STAGE", "RESULT_FILE"))
    parser.add_argument("--commit-slice", nargs=2, metavar=("SLICE_ID", "RESULT_FILE"))
    parser.add_argument("--fail-stage", choices=sorted(STAGES))
    parser.add_argument("--reason")
    parser.add_argument("--recover-stage", choices=sorted(STAGES))
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--check-state", action="store_true")
    parser.add_argument("--deep", action="store_true")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--repair-result", metavar="REPAIR_TOKEN")
    parser.add_argument("--repair-environment", metavar="REPAIR_TOKEN")
    parser.add_argument("--finalize-planning", action="store_true")
    parser.add_argument("--check-plan", action="store_true")
    parser.add_argument("--retry-dispatch", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    coordinator = Coordinator()
    try:
        with coordinator.lock():
            if args.check_state:
                result = coordinator.check_state(args.deep)
                print_result(result, args.json)
                return 0 if result["valid"] else 3
            if args.diagnose:
                result = coordinator.diagnose()
            elif args.check_plan:
                state = coordinator.require_state()
                _, lease = read_current_dispatch_lease(coordinator.project_root, state)
                result = coordinator.planning_candidate(state, lease)
                result = {key: value for key, value in result.items() if not key.startswith("_")}
                if not result.get("valid"):
                    # The candidate builder already names the real cause: a missing
                    # dispatch, a missing draft and a corrupt draft are three
                    # different facts and must never collapse into one message.
                    if not result.get("errors"):
                        result["errors"] = [{"code": "PLAN_CHANGES_INVALID", "message": "The planning candidate cannot be built."}]
                    print_result(result, args.json)
                    return 2
            elif args.finalize_planning:
                result = coordinator.finalize_planning()
            elif args.repair_result:
                result = coordinator.repair_result(args.repair_result)
            elif args.repair_environment:
                result = coordinator.repair_environment(args.repair_environment)
            elif args.retry_dispatch:
                result = coordinator.retry_dispatch(args.reason)
            elif args.reset:
                if args.plan_dir is not None:
                    raise WorkflowError(
                        "--reset 使用当前状态中的 planDir，不接受 --plan-dir；本次未删除任何文件。",
                        "ARGUMENT_ERROR",
                        details=[{
                            "code": "ARGUMENT_ERROR",
                            "field": "--plan-dir",
                            "expected": "omitted when --reset is used",
                            "actual": args.plan_dir,
                            "correction": "run --reset without --plan-dir",
                            "message": "--reset 使用当前状态中的 planDir，不接受 --plan-dir；本次未删除任何文件。",
                        }],
                    )
                result = coordinator.reset()
            elif args.init is not None:
                if not args.plan_dir:
                    raise WorkflowError("--init requires --plan-dir", "ARGUMENT_ERROR")
                result = coordinator.init(args.init, args.plan_dir)
            elif args.record_clarify:
                result = coordinator.record_clarify(*args.record_clarify)
            elif args.complete_clarify:
                result = coordinator.complete_clarify()
            elif args.adopt_requirements:
                result = coordinator.adopt_requirements(args.reason)
            elif args.record_decision:
                result = coordinator.record_decision_file(args.record_decision)
            elif args.record_blocker_resolution:
                result = coordinator.record_blocker_resolution(args.record_blocker_resolution)
            elif args.resolve_blocker:
                result = coordinator.record_blocker_resolution(reason=args.reason)
            elif args.block_requirements:
                result = coordinator.block_requirements(args.block_requirements)
            elif args.reconcile_lease:
                result = coordinator.reconcile_lease()
            elif args.next:
                result = coordinator.next_action()
            elif args.begin_stage:
                result = coordinator.begin_stage(args.begin_stage)
            elif args.begin_slice:
                result = coordinator.begin_slice(args.begin_slice, args.executor)
            elif args.retry_slice:
                result = coordinator.retry_slice(args.retry_slice, args.reason)
            elif args.validate_result:
                result = coordinator.validate_result(*args.validate_result)
            elif args.validate_slice_result:
                result = coordinator.validate_slice_result(*args.validate_slice_result)
            elif args.commit_result:
                result = coordinator.commit_result(*args.commit_result)
            elif args.commit_slice:
                result = coordinator.commit_slice(*args.commit_slice)
            elif args.fail_stage:
                result = coordinator.fail_stage(args.fail_stage, args.reason)
            elif args.recover_stage:
                result = coordinator.recover_stage(args.recover_stage)
            elif args.status:
                result = coordinator.status()
            else:
                parser.print_help()
                return 2
    except WorkflowError as exc:
        error = {"ok": False, "code": exc.code, "message": str(exc), "errors": exc.details}
        print(json_dumps(error), file=sys.stderr)
        return 2
    except (OSError, json.JSONDecodeError) as exc:
        error = {"ok": False, "code": "IO_OR_JSON_ERROR", "message": str(exc)}
        print(json_dumps(error), file=sys.stderr)
        return 2

    advisory = result.get("advisory") if isinstance(result, dict) else None
    if isinstance(result, dict) and "stages" in result and "workflowId" in result and not args.status:
        result = {"ok": True, "workflowId": result["workflowId"], "status": result["status"],
                  "currentStage": result.get("currentStage"), "activeDispatch": result.get("activeDispatch"),
                  "stateFile": ".auto-development/workflow-state.json", "nextCommand": "python workflow/core/workflow-coordinator.py --next --json"}
        if advisory is not None:
            # The begin-time escalation advisory survives the compact envelope.
            result["advisory"] = advisory
    if isinstance(result, dict) and not args.status:
        result = copy.deepcopy(result)
        for payload in (result, result.get('activeDispatch') or {}):
            if isinstance(payload.get('verificationPlan'), dict):
                payload['verificationPlan'].pop('sourceSnapshot', None)
    print_result(result, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
