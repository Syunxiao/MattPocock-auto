from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class CoordinatorCliLifecycleTests(unittest.TestCase):
    """Exercise the shipped coordinator subprocess in an isolated repository."""

    def run_command(self, target: Path, program: str, *args: str, expect: int = 0) -> dict:
        env = os.environ.copy()
        env.pop("NODE_TEST_CONTEXT", None)
        result = subprocess.run([program, *args], cwd=target, env=env, text=True, encoding="utf-8", errors="replace", capture_output=True, check=False)
        self.assertEqual(result.returncode, expect, f"command={program} {args}\nstdout={result.stdout}\nstderr={result.stderr}")
        if not result.stdout.strip():
            return {}
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            for line in reversed(result.stdout.splitlines()):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
            self.fail(f"Expected a JSON record from {program} {args}: {error}\n{result.stdout}")

    def cli(self, target: Path, *args: str, expect: int = 0) -> dict:
        return self.run_command(target, sys.executable, "workflow/core/workflow-coordinator.py", *args, "--json", expect=expect)

    def recover(self, target: Path, *args: str, expect: int = 0) -> dict:
        return self.run_command(target, sys.executable, "workflow/core/workflow-recovery.py", *args, "--json", expect=expect)

    def capture_core(self, target: Path, flow: str, run_id: str) -> dict:
        argv = [sys.executable, "workflow/core/capture-core-flow.py", "--workflow-id", "fixture-workflow",
                "--slice", "SLICE-001", "--core-flow", flow, "--run-id", run_id]
        env = os.environ.copy()
        env.pop("NODE_TEST_CONTEXT", None)
        result = subprocess.run(argv, cwd=target, env=env, text=True, encoding="utf-8", errors="replace", capture_output=True, check=False)
        self.assertIn(result.returncode, (0, 1), f"stdout={result.stdout}\nstderr={result.stderr}")
        report = json.loads(result.stdout)
        machine = json.loads((target / report["evidence"]).read_text(encoding="utf-8"))
        output_file = target / machine["outputFile"]
        output = output_file.read_text(encoding="utf-8", errors="replace")
        self.assertIn("tests 1", output, f"The planned core test did not execute: argv={argv}; cwd={target}; output={output}")
        return report

    @staticmethod
    def read_state(target: Path) -> dict:
        return json.loads((target / ".auto-development/workflow-state.json").read_text(encoding="utf-8"))

    def test_clarify_plan_slice_and_quality_gate_use_real_cli_state_transitions(self):
        with tempfile.TemporaryDirectory(prefix="coordinator-full-flow-") as temp:
            target = Path(temp)
            self.run_command(target, "git", "init", "--quiet")
            shutil.copytree(ROOT / "workflow", target / "workflow")
            (target / ".auto-development/plan-fixture").mkdir(parents=True)
            (target / "docs").mkdir()
            (target / "docs/context.md").write_text("# Fixture context\n\nA tiny CLI behavior.\n", encoding="utf-8")
            (target / "src").mkdir()
            (target / "src/task.mjs").write_text(
                "import fs from 'node:fs'; if (!fs.existsSync('.auto-development/implemented')) process.exit(9); "
                "console.log('task complete');\n", encoding="utf-8")
            (target / "tests").mkdir()
            (target / "tests/task.test.mjs").write_text(
                "import test from 'node:test'; import assert from 'node:assert/strict'; "
                "test('task prints completion', async () => { const {spawnSync}=await import('node:child_process'); "
                "const r=spawnSync(process.execPath,['src/task.mjs'],{encoding:'utf8'}); "
                "assert.equal(r.status,0); assert.match(r.stdout,/task complete/); });\n",
                encoding="utf-8",
            )
            (target / "verification-profile.json").write_text(json.dumps({
                "version": 1,
                "checks": [{"id": "node-tests", "name": "Node CLI test", "program": "node", "args": ["--test", "tests/task.test.mjs"]}],
            }), encoding="utf-8")
            requirement = {
                "version": "fixture-v1", "status": "ready", "clarifyRounds": 0,
                "goal": "Prove one CLI task through the coordinator.", "scope": ["src/task.mjs"],
                "nonGoals": [], "unresolvedQuestions": [], "assumptions": [],
                "acceptanceCriteria": [{"id": "AC-001", "priority": "P0", "requirement": "Run the CLI task.",
                    "observableResult": "The CLI prints task complete.", "verification": ["integration"]}],
            }
            (target / ".auto-development/plan-fixture/requirement-spec.json").write_text(json.dumps(requirement), encoding="utf-8")
            (target / ".auto-development/plan-fixture/plan.md").write_text("# Fixture plan\n\nRun one CLI acceptance.\n", encoding="utf-8")
            (target / ".auto-development/plan-fixture/acceptance-matrix.json").write_text(json.dumps({
                "requirementVersion": "fixture-v1",
                "items": [{"acceptanceCriterion": "AC-001", "plannedEvidence": ["CLI output"], "status": "planned"}],
            }), encoding="utf-8")
            (target / ".auto-development/plan-fixture/clarify-request.json").write_text(json.dumps({
                "status": "ready", "round": 1, "summary": "The isolated CLI acceptance is clear.",
                "questions": [], "assumptions": [],
            }), encoding="utf-8")
            init = self.cli(target, "--init", "fixture-workflow", "--plan-dir", ".auto-development/plan-fixture")
            self.assertEqual(init["status"], "clarifying")
            self.recover(target, "--record-launch", "--expect-generation", "1", "--session-id", "fixture-clarify-session")
            self.recover(target, "--bind-agent", "fixture-clarifier", "--expect-generation", "1", "--session-id", "fixture-clarify-session")
            self.recover(target, "--record-return", "fixture-clarifier", "--expect-generation", "1", "--session-id", "fixture-clarify-session",
                         "--execution-state", "exited", "--execution-note", "The fixture clarifier process returned.")
            clarified = self.cli(target, "--complete-clarify")
            self.assertEqual(clarified["status"], "ready")
            state = json.loads((target / ".auto-development/workflow-state.json").read_text(encoding="utf-8"))
            requirement_hash = state["requirement"]["hash"]
            plan = {
                "version": "1.2", "workflowId": "fixture-workflow", "requirementHash": requirement_hash,
                "systemFlows": [],
                "slices": [{
                    "id": "SLICE-001", "title": "Run CLI task", "priority": "P0", "acIds": ["AC-001"],
                    "userOutcome": "A user runs the CLI and sees success.", "blockedBy": [], "tddRequired": False,
                    "changeIntent": "behavior_preserving", "implementationScope": {"src": ["src/task.mjs"]},
                    "contextFile": "docs/context.md",
                    "testSeams": [{"id": "SEAM-CLI", "kind": "cli", "entryPoint": "node src/task.mjs",
                        "observableBehavior": "The CLI prints task complete.", "realDependencies": ["Node.js"],
                        "replaceableDependencies": [], "testFiles": ["tests/task.test.mjs"]}],
                    "coreFlows": [{"id": "CORE-CLI", "acIds": ["AC-001"], "seamId": "SEAM-CLI",
                        "entryPoint": "node src/task.mjs", "verificationCommand": "node --test tests/task.test.mjs",
                        "observableAssertions": ["The CLI prints task complete."], "mode": "real"}],
                }],
            }
            plan_file = target / ".auto-development/plan-fixture/slice-plan.json"
            self.assertEqual(self.cli(target, "--next")["action"], "prepare_dispatch")
            self.cli(target, "--begin-stage", "SlicePlanning")
            self.recover(target, "--record-launch", "--expect-generation", "1", "--session-id", "fixture-planning-session")
            self.recover(target, "--bind-agent", "fixture-planner", "--expect-generation", "1", "--session-id", "fixture-planning-session")
            changes_path = target / ".auto-development/plan-fixture/planning/attempt-1-changes.json"
            changes_path.parent.mkdir(parents=True, exist_ok=True)
            changes_path.write_text(json.dumps({"ready": True, "upsertSlices": plan["slices"], "upsertSystemFlows": []}), encoding="utf-8")
            checked = self.cli(target, "--check-plan")
            self.assertTrue(checked["ready"], checked)
            self.recover(target, "--record-return", "fixture-planner", "--expect-generation", "1", "--session-id", "fixture-planning-session",
                         "--execution-state", "exited", "--execution-note", "The fixture planner returned its plan.")
            finalized = self.cli(target, "--finalize-planning")
            self.assertTrue(finalized.get("ok", True), finalized)
            state = json.loads((target / ".auto-development/workflow-state.json").read_text(encoding="utf-8"))
            dispatch = state["activeDispatch"]
            result_path = target / dispatch["resultFile"]
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps({
                "workflowId": state["workflowId"], "requirementHash": requirement_hash,
                "stage": "SlicePlanning", "agent": dispatch["agent"], "attempt": dispatch["attempt"],
                "status": "passed", "summary": "The one-slice fixture plan passed coordinator validation.",
                "artifacts": [{"path": ".auto-development/plan-fixture/slice-plan.json", "sha256": hashlib.sha256(plan_file.read_bytes()).hexdigest()}],
                "checks": [{"name": "plan-check", "passed": True, "exitCode": 0}], "findings": [], "nextAction": "continue",
            }), encoding="utf-8")
            self.cli(target, "--commit-result", "SlicePlanning", dispatch["resultFile"])
            self.assertEqual(self.cli(target, "--next")["action"], "prepare_dispatch")
            self.cli(target, "--begin-slice", "SLICE-001")
            slice_state = self.read_state(target)
            active = slice_state["activeDispatch"]
            generation = active["executionGeneration"]
            self.recover(target, "--record-launch", "--expect-generation", str(generation), "--session-id", "fixture-slice-session")
            self.recover(target, "--bind-agent", "fixture-slice-expert-1", "--expect-generation", str(generation), "--session-id", "fixture-slice-session")
            self.assertFalse((target / ".auto-development/implemented").exists())
            failed_capture = self.capture_core(target, "CORE-CLI", "failed-attempt")
            self.assertFalse(failed_capture["ok"], failed_capture)
            failed_flow_evidence = failed_capture["evidence"]
            failed_local = self.run_command(target, sys.executable, "workflow/core/capture-slice-checks.py", "--slice", "SLICE-001", "--name", "lint", "--json")
            failed_result = target / active["resultFile"]
            failed_result.parent.mkdir(parents=True, exist_ok=True)
            failed_result.write_text(json.dumps({
                "workflowId": slice_state["workflowId"], "requirementHash": requirement_hash, "sliceId": "SLICE-001",
                "agent": active["agent"], "attempt": active["attempt"], "status": "failed",
                "summary": "The planned CLI core flow fails before implementation.", "acIds": ["AC-001"], "artifacts": [],
                "verificationEvidence": [{"id": "CORE-CLI", "acIds": ["AC-001"], "seamId": "SEAM-CLI", "mode": "verification",
                    "status": "failed", "command": "node --test tests/task.test.mjs", "exitCode": 1, "evidence": failed_flow_evidence}],
                "localChecks": failed_local["localChecks"],
                "findings": [{"id": "CLI-NOT-IMPLEMENTED", "severity": "P1", "changeType": "implementation",
                    "summary": "The CLI implementation is not ready.", "preexisting": False, "disposition": "actionable",
                    "ownerSliceId": "SLICE-001", "affectedSliceIds": ["SLICE-001"], "source": "system"}],
                "nextAction": "rework",
            }), encoding="utf-8")
            self.recover(target, "--record-return", "fixture-slice-expert-1", "--expect-generation", str(generation),
                         "--session-id", "fixture-slice-session", "--execution-state", "exited",
                         "--execution-note", "The failed fixture slice process exited.")
            self.cli(target, "--commit-slice", "SLICE-001", active["resultFile"])
            duplicate_commit = self.cli(target, "--commit-slice", "SLICE-001", active["resultFile"])
            self.assertTrue(duplicate_commit["alreadyCommitted"], duplicate_commit)
            retry = self.cli(target, "--next")
            self.assertIn("--begin-slice SLICE-001", retry.get("beginCommand", ""), retry)
            self.run_command(target, *shlex.split(retry["beginCommand"]))
            slice_state = self.read_state(target)
            active = slice_state["activeDispatch"]
            generation = active["executionGeneration"]
            self.recover(target, "--record-launch", "--expect-generation", str(generation), "--session-id", "fixture-interrupted-session")
            self.recover(target, "--bind-agent", "fixture-slice-expert-2", "--expect-generation", str(generation), "--session-id", "fixture-interrupted-session")
            takeover = self.recover(target, "--takeover", "--expect-generation", str(generation), "--session-id", "fixture-takeover-session",
                                    "--execution-state", "exited", "--execution-note", "The interrupted fixture expert process exited.", "--force")
            self.assertTrue(takeover.get("ok", True), takeover)
            slice_state = self.read_state(target)
            active = slice_state["activeDispatch"]
            generation = active["executionGeneration"]
            self.recover(target, "--bind-agent", "fixture-slice-expert-3", "--expect-generation", str(generation), "--session-id", "fixture-takeover-session")
            (target / ".auto-development/implemented").write_text("yes\n", encoding="utf-8")
            passed_capture = self.capture_core(target, "CORE-CLI", "passed-attempt")
            self.assertTrue(passed_capture["ok"], passed_capture)
            passed_local = self.run_command(target, sys.executable, "workflow/core/capture-slice-checks.py", "--slice", "SLICE-001", "--name", "lint", "--json")
            result_path = target / active["resultFile"]
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps({
                "workflowId": slice_state["workflowId"], "requirementHash": requirement_hash, "sliceId": "SLICE-001",
                "agent": active["agent"], "attempt": active["attempt"], "status": "passed",
                "summary": "The CLI implementation passes the planned core flow after recovery.", "acIds": ["AC-001"],
                "artifacts": [{"path": ".auto-development/implemented", "sha256": hashlib.sha256((target / ".auto-development/implemented").read_bytes()).hexdigest()}],
                "verificationEvidence": [{"id": "CORE-CLI", "acIds": ["AC-001"], "seamId": "SEAM-CLI", "mode": "verification",
                    "status": "passed", "command": "node --test tests/task.test.mjs", "exitCode": 0, "evidence": passed_capture["evidence"]}],
                "localChecks": passed_local["localChecks"], "findings": [], "nextAction": "continue",
            }), encoding="utf-8")
            self.recover(target, "--record-return", "fixture-slice-expert-3", "--expect-generation", str(generation),
                         "--session-id", "fixture-takeover-session", "--execution-state", "exited",
                         "--execution-note", "The recovered fixture slice process returned.")
            self.cli(target, "--commit-slice", "SLICE-001", active["resultFile"])
            self.assertEqual(self.read_state(target)["slices"]["SLICE-001"]["status"], "passed")
            self.assertEqual(self.cli(target, "--next")["action"], "prepare_dispatch")
            self.cli(target, "--begin-stage", "QualityGate")
            quality_state = self.read_state(target)
            quality_dispatch = quality_state["activeDispatch"]
            quality_generation = quality_dispatch["executionGeneration"]
            self.recover(target, "--record-launch", "--expect-generation", str(quality_generation), "--session-id", "fixture-quality-session")
            self.recover(target, "--bind-agent", "fixture-quality-reviewer", "--expect-generation", str(quality_generation), "--session-id", "fixture-quality-session")
            machine = self.run_command(target, "node", "workflow/runner/run-system-verification.mjs", "--foreground")
            self.assertEqual(machine["action"], "passed", machine)
            described = self.run_command(target, "node", "workflow/runner/run-system-verification.mjs", "--describe-result")
            report_path = target / quality_dispatch["reportFile"]
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text("# Fixture quality review\n\nRequirement coverage and standards review passed.\n", encoding="utf-8")
            quality_result = target / quality_dispatch["resultFile"]
            quality_result.parent.mkdir(parents=True, exist_ok=True)
            quality_result.write_text(json.dumps({
                **described["identity"], "status": "passed", "summary": "The system checks and independent review passed.",
                "artifacts": [{"path": quality_dispatch["reportFile"], "sha256": hashlib.sha256(report_path.read_bytes()).hexdigest()}],
                "checks": [described["check"], {"name": "standards-review", "scope": "review", "passed": True,
                    "reviewedAreas": ["requirement-coverage", "slice-scope", "contracts", "error-handling", "project-standards", "generated-artifacts", "unowned-changes", "security"]}],
                "findings": [], "nextAction": "continue",
            }), encoding="utf-8")
            self.recover(target, "--record-return", "fixture-quality-reviewer", "--expect-generation", str(quality_generation),
                         "--session-id", "fixture-quality-session", "--execution-state", "exited",
                         "--execution-note", "The fixture quality reviewer returned its report.")
            self.cli(target, "--commit-result", "QualityGate", quality_dispatch["resultFile"])
            completed = self.cli(target, "--next")
            self.assertEqual(completed["action"], "completed", completed)
            self.assertEqual(self.read_state(target)["status"], "completed")
            self.assertTrue(self.cli(target, "--check-state", "--deep")["valid"])
            print(json.dumps({
                "workflowId": "fixture-workflow", "status": self.read_state(target)["status"],
                "stages": {name: self.read_state(target)["stages"][name]["status"] for name in ("SlicePlanning", "SliceExecution", "QualityGate")},
                "sliceStatus": self.read_state(target)["slices"]["SLICE-001"]["status"],
                "failedAttempt": "rework", "duplicateCommit": "alreadyCommitted",
                "takeoverGeneration": generation, "qualityGate": machine["action"],
                "qualityEvidence": machine["evidence"], "qualityChecks": machine["completedChecks"],
                "finalAction": completed["action"],
            }, sort_keys=True))
