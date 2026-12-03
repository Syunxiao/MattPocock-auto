#!/usr/bin/env python3
"""Validate the ready requirement package before autonomous execution."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


AC_PATTERN = re.compile(r"^(?:AC-[0-9]{3}|AC-[A-Z0-9]+(?:-[A-Z0-9]+)*-[0-9]{3})$")
EXECUTABLE_EVIDENCE = {"unit", "contract", "integration", "e2e"}
PLACEHOLDERS = ("Replace with", "YYYY-MM-DD", "sha256-of-")
SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"(?i)\b(?:sk|rk)-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}\b"),
    re.compile(
        r"(?i)[\"']?\b(?:api[_-]?key|app[_-]?secret|client[_-]?secret|access[_-]?token|"
        r"refresh[_-]?token|password|secret|authorization)\b[\"']?\s*[:=]\s*[\"']?"
        r"[A-Za-z0-9_./+=:-]{8,}"
    ),
)


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_json(path: Path, errors: list[str]) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        errors.append(f"missing file: {path}")
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"invalid JSON {path}: {exc}")
    return None


def require_text_file(path: Path, errors: list[str]) -> None:
    try:
        content = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        errors.append(f"missing file: {path}")
        return
    except OSError as exc:
        errors.append(f"cannot read {path}: {exc}")
        return
    if not content:
        errors.append(f"empty file: {path}")


def contains_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return any(marker in value for marker in PLACEHOLDERS)
    if isinstance(value, list):
        return any(contains_placeholder(item) for item in value)
    if isinstance(value, dict):
        return any(contains_placeholder(item) for item in value.values())
    return False


def contains_sensitive_value(value: Any) -> bool:
    if isinstance(value, str):
        return any(pattern.search(value) for pattern in SENSITIVE_VALUE_PATTERNS)
    if isinstance(value, list):
        return any(contains_sensitive_value(item) for item in value)
    if isinstance(value, dict):
        return any(contains_sensitive_value(item) for item in value.values())
    return False


def validate_no_credentials(plan_dir: Path, errors: list[str]) -> None:
    """Requirement artifacts must reference .env names, never credential values."""

    candidate_names = (
        "plan.md",
        "user-journeys.md",
        "clarify-request.json",
        "clarify-history.json",
        "requirement-spec.json",
        "acceptance-matrix.json",
    )
    for name in candidate_names:
        path = plan_dir / name
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if contains_sensitive_value(content):
            errors.append(f"{name} contains a credential-like value; reference a tracked .env variable instead")


def validate_spec(spec: Any, errors: list[str]) -> tuple[set[str], str | None]:
    if spec is None:
        # load_json already reported the missing or unparsable file.
        return set(), None
    if not isinstance(spec, dict):
        errors.append("requirement-spec.json must contain an object")
        return set(), None

    if spec.get("status") != "ready":
        errors.append("requirement status must be ready")
    rounds = spec.get("clarifyRounds")
    if not isinstance(rounds, int) or rounds < 0:
        errors.append("clarifyRounds must be a non-negative integer")
    if spec.get("unresolvedQuestions") != []:
        errors.append("unresolvedQuestions must be an empty array")
    if not isinstance(spec.get("goal"), str) or not spec["goal"].strip():
        errors.append("goal is required")
    if not isinstance(spec.get("scope"), list) or not spec["scope"]:
        errors.append("scope must contain at least one item")
    if contains_placeholder(spec):
        errors.append("requirement-spec.json still contains template placeholders")

    criteria = spec.get("acceptanceCriteria")
    if not isinstance(criteria, list) or not criteria:
        errors.append("acceptanceCriteria must contain at least one item")
        return set(), spec.get("version")

    ids: set[str] = set()
    for index, criterion in enumerate(criteria, 1):
        prefix = f"acceptanceCriteria[{index}]"
        if not isinstance(criterion, dict):
            errors.append(f"{prefix} must be an object")
            continue
        ac_id = criterion.get("id")
        if not isinstance(ac_id, str) or not AC_PATTERN.fullmatch(ac_id):
            errors.append(f"{prefix}.id is invalid: {ac_id!r}")
            continue
        if ac_id in ids:
            errors.append(f"duplicate acceptance criterion: {ac_id}")
        ids.add(ac_id)
        for field in ("requirement", "observableResult"):
            if not isinstance(criterion.get(field), str) or not criterion[field].strip():
                errors.append(f"{ac_id}.{field} is required")
        verification = criterion.get("verification")
        if not isinstance(verification, list) or not verification:
            errors.append(f"{ac_id}.verification must not be empty")
            continue
        if criterion.get("priority") in {"P0", "P1"}:
            if not EXECUTABLE_EVIDENCE.intersection(verification):
                errors.append(f"{ac_id} must include executable test evidence")

    version = spec.get("version")
    if not isinstance(version, str) or not version.strip():
        errors.append("requirement version is required")
        version = None
    return ids, version


def validate_matrix(matrix: Any, ac_ids: set[str], version: str | None, errors: list[str]) -> None:
    if matrix is None:
        # load_json already reported the missing or unparsable file.
        return
    if not isinstance(matrix, dict):
        errors.append("acceptance-matrix.json must contain an object")
        return
    if version and matrix.get("requirementVersion") != version:
        errors.append("acceptance matrix requirementVersion does not match requirement spec")
    items = matrix.get("items")
    if not isinstance(items, list):
        errors.append("acceptance matrix items must be an array")
        return
    matrix_ids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            errors.append("acceptance matrix item must be an object")
            continue
        ac_id = item.get("acceptanceCriterion")
        matrix_ids.append(ac_id)
        if not isinstance(item.get("plannedEvidence"), list) or not item["plannedEvidence"]:
            errors.append(f"{ac_id}: plannedEvidence must not be empty")
    if len(matrix_ids) != len(set(matrix_ids)):
        errors.append("acceptance matrix contains duplicate AC entries")
    missing = ac_ids - set(matrix_ids)
    extra = set(matrix_ids) - ac_ids
    if missing:
        errors.append(f"acceptance matrix is missing: {', '.join(sorted(missing))}")
    if extra:
        errors.append(f"acceptance matrix contains unknown ACs: {', '.join(sorted(extra))}")


def validate_non_functional_and_external_contracts(spec: Any, errors: list[str]) -> None:
    """Keep operational constraints and provider assumptions in the frozen package."""
    if not isinstance(spec, dict):
        return

    non_functional = spec.get("nonFunctionalCriteria", [])
    if not isinstance(non_functional, list):
        errors.append("nonFunctionalCriteria must be an array")
    else:
        ids: set[str] = set()
        for index, item in enumerate(non_functional, 1):
            prefix = f"nonFunctionalCriteria[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{prefix} must be an object")
                continue
            for field in ("id", "statement", "verification"):
                if not isinstance(item.get(field), str) or not item[field].strip():
                    errors.append(f"{prefix}.{field} is required")
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id in ids:
                errors.append(f"duplicate non-functional criterion: {item_id}")
            if isinstance(item_id, str):
                ids.add(item_id)
            if item.get("priority") is not None and item.get("priority") not in {"P0", "P1", "P2", "P3"}:
                errors.append(f"{prefix}.priority is invalid")

    contracts = spec.get("externalContracts", [])
    if not isinstance(contracts, list):
        errors.append("externalContracts must be an array")
    else:
        ids = set()
        for index, item in enumerate(contracts, 1):
            prefix = f"externalContracts[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{prefix} must be an object")
                continue
            for field in ("id", "provider", "requestShape", "responseShape", "errorShape", "mode"):
                if not isinstance(item.get(field), str) or not item[field].strip():
                    errors.append(f"{prefix}.{field} is required")
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id in ids:
                errors.append(f"duplicate external contract: {item_id}")
            if isinstance(item_id, str):
                ids.add(item_id)
            if item.get("mode") != "real":
                errors.append(f"{prefix}.mode must be real; mocked external contracts cannot satisfy acceptance")


def validate(plan_dir: Path, project_root: Path) -> dict[str, Any]:
    errors: list[str] = []
    # The requirement package has one planning narrative.  User journeys are
    # optional background; acceptance preconditions/flows and systemFlows are
    # the machine-checked sources for executable coverage.
    require_text_file(plan_dir / "plan.md", errors)

    spec = load_json(plan_dir / "requirement-spec.json", errors)
    matrix = load_json(plan_dir / "acceptance-matrix.json", errors)

    ac_ids, version = validate_spec(spec, errors)
    validate_non_functional_and_external_contracts(spec, errors)
    validate_matrix(matrix, ac_ids, version, errors)
    requirement_hash = canonical_hash(spec) if isinstance(spec, dict) else None
    validate_no_credentials(plan_dir, errors)

    return {
        "valid": not errors,
        "requirementVersion": version,
        "requirementHash": requirement_hash,
        "acceptanceCriteria": sorted(ac_ids),
        "clarifyRounds": spec.get("clarifyRounds") if isinstance(spec, dict) else None,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate ready auto-development requirements")
    parser.add_argument("--plan-dir", required=True)
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args()

    project_root = Path.cwd().resolve()
    plan_dir = (project_root / args.plan_dir).resolve()
    result = validate(plan_dir, project_root)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["valid"]:
        print(
            f"Requirement package is ready and valid: {result['requirementVersion']} "
            f"({len(result['acceptanceCriteria'])} ACs)"
        )
    else:
        for error in result["errors"]:
            print(f"ERROR: {error}", file=sys.stderr)
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
