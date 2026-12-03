#!/usr/bin/env python3
"""Shared validation for the lightweight requirement clarification handoff.

This checks the shape of ``clarify-request.json`` only. The complete requirement
package is validated by the coordinator through ``validate_requirements.py``; no
subprocess, prototype or confirmation branch belongs here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


REQUIRED_FIELDS = {"status", "round", "summary", "questions", "assumptions"}


def validate_clarify_handoff(root: Path, state: dict[str, Any]) -> tuple[bool, str]:
    path = root / str(state.get("planDir") or "") / "clarify-request.json"
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, "Write clarify-request.json before stopping."
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"clarify-request.json is invalid: {exc}"

    if (
        not isinstance(request, dict)
        or not REQUIRED_FIELDS.issubset(request)
        or set(request) - REQUIRED_FIELDS
    ):
        return False, "clarify-request.json fields must match the v4 clarify-request schema."

    status = request.get("status")
    if status not in {"needs_clarification", "ready"}:
        return False, "clarify-request.json has an invalid status."

    requirement = state.get("requirement") or {}
    completed_rounds = requirement.get("clarifyRounds", 0)
    if not isinstance(completed_rounds, int) or isinstance(completed_rounds, bool) or completed_rounds < 0:
        return False, "Workflow clarifyRounds is invalid."
    # Clarification rounds are counted from the questions actually answered, so
    # the round is always the next one and there is no fixed round limit.
    expected_round = completed_rounds + 1
    if request.get("round") != expected_round:
        return False, f"clarify-request.json must use round={expected_round}; stale handoffs are rejected."
    if not isinstance(request.get("summary"), str) or not request["summary"].strip():
        return False, "clarify-request.json requires a non-empty summary."
    if not isinstance(request.get("questions"), list) or not isinstance(request.get("assumptions"), list):
        return False, "clarify-request.json questions and assumptions must be arrays."
    if status == "needs_clarification" and not request["questions"]:
        return False, "needs_clarification requires at least one question."
    if status == "ready" and request["questions"]:
        return False, "ready must not contain unresolved questions."
    return True, ""