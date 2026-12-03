from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "workflow" / "runner" / "verify.mjs"


class VerificationRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "workflow/runner").mkdir(parents=True)
        shutil.copy2(RUNNER, self.root / "workflow/runner/verify.mjs")
        shutil.copytree(ROOT / "examples", self.root / "examples")

    def tearDown(self):
        self.temp.cleanup()

    def write_profile(self, profile, name="profile.json"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(profile), encoding="utf-8")
        return path.relative_to(self.root).as_posix()

    def run_profile(self, profile, *extra, env=None):
        profile_path = self.write_profile(profile)
        result = subprocess.run(
            ["node", str(self.root / "workflow/runner/verify.mjs"), "--profile", profile_path,
             "--out", "artifacts/result.json", *extra],
            cwd=self.root, env=env, text=True, capture_output=True, check=False,
        )
        report_path = self.root / "artifacts/result.json"
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
        return result, report

    def test_real_node_and_python_profiles_record_argv_exit_logs_hashes_and_snapshot(self):
        for example in ("node-cli", "python-cli"):
            with self.subTest(example=example):
                profile_path = f"examples/{example}/verification-profile.json"
                completed = subprocess.run(
                    ["node", str(self.root / "workflow/runner/verify.mjs"), "--profile", profile_path,
                     "--out", f"artifacts/{example}.json"],
                    cwd=self.root, text=True, capture_output=True, check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
                report = json.loads((self.root / f"artifacts/{example}.json").read_text(encoding="utf-8"))
                self.assertEqual(report["checks"][0]["status"], "passed")
                self.assertEqual(report["checks"][0]["exitCode"], 0)
                self.assertEqual(report["checks"][0]["args"][-1], "check")
                self.assertIn("stdoutSha256", report["checks"][0])
                self.assertIn("stderrSha256", report["checks"][0])
                self.assertTrue(report["checks"][0]["stdout"].strip())
                self.assertTrue(report["checks"][0]["inputHashes"])
                self.assertEqual(report["requiredCoverage"][0]["status"], "passed")
                self.assertTrue(report["sourceSnapshot"]["unchanged"])
                self.assertEqual(report["sourceSnapshot"]["beforeSha256"], report["sourceSnapshot"]["afterSha256"])
                self.assertEqual(completed.returncode, json.loads(completed.stdout)["ok"] is False and 1 or 0)

    def test_optional_missing_input_is_not_applicable_and_required_missing_input_is_unavailable(self):
        profile = {"version": 1, "checks": [
            {"id": "optional", "name": "optional", "program": "node", "args": ["-e", "process.exit(0)"], "required": False, "inputs": ["missing/optional.txt"]},
            {"id": "required", "name": "required", "program": "node", "args": ["-e", "process.exit(0)"], "inputs": ["missing/required.txt"]},
        ]}
        result, report = self.run_profile(profile)
        self.assertEqual(result.returncode, 1)
        self.assertEqual([c["status"] for c in report["checks"]], ["not_applicable", "unavailable"])
        self.assertEqual(report["checks"][0]["exitCode"], None)
        self.assertEqual(report["checks"][1]["reason"], "missing_input")

    def test_required_coverage_missing_from_selected_checks_prevents_completion(self):
        profile = {"version": 1, "requiredCoverage": ["acceptance-behavior"], "checks": [
            {"id": "behavior", "name": "behavior", "program": sys.executable, "args": ["-c", "print('ok')"], "covers": ["acceptance-behavior"]},
            {"id": "other", "name": "other", "program": sys.executable, "args": ["-c", "print('other')"]},
        ]}
        result, report = self.run_profile(profile, "--only", "other")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["requiredCoverage"], [{"id": "acceptance-behavior", "status": "missing"}])
        self.assertEqual(report["checks"][0]["status"], "passed")

    def test_unconfigured_promised_behavior_is_reported_as_missing_coverage(self):
        result, report = self.run_profile({"version": 1, "requiredCoverage": ["promised-test"], "checks": []})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["checks"], [])
        self.assertEqual(report["requiredCoverage"], [{"id": "promised-test", "status": "missing"}])

    def test_empty_profile_without_coverage_cannot_complete(self):
        result, report = self.run_profile({"version": 1, "checks": []})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIsNone(report)

    def test_assertion_failure_preserves_real_exit_and_secret_is_redacted(self):
        profile = {"version": 1, "checks": [{
            "id": "failure", "name": "failure", "program": sys.executable,
            "args": ["-c", "import os,sys; print(os.environ['VERIFY_TEST_SECRET']); sys.exit(7)"],
        }]}
        env = os.environ.copy()
        env["VERIFY_TEST_SECRET"] = "verify-secret-value-123"
        result, report = self.run_profile(profile, env=env)
        self.assertEqual(result.returncode, 1)
        check = report["checks"][0]
        self.assertEqual((check["status"], check["exitCode"]), ("failed", 7))
        self.assertIn("[REDACTED]", check["stdout"])
        self.assertNotIn(env["VERIFY_TEST_SECRET"], json.dumps(report))
        self.assertEqual(check["args"][0], "-c")

    def test_missing_program_is_unavailable_and_invalid_profile_fails_closed(self):
        result, report = self.run_profile({"version": 1, "checks": [{
            "id": "absent", "name": "absent executable", "program": "no-such-verifier-binary-xyz", "args": [],
        }]})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["checks"][0]["status"], "unavailable")
        self.assertEqual(report["checks"][0]["reason"], "program_unavailable")
        invalid = self.write_profile({"version": 1, "checks": [{"id": "bad", "name": "bad", "program": "node", "args": "not-an-array"}]}, "bad.json")
        rejected = subprocess.run(["node", str(self.root / "workflow/runner/verify.mjs"), "--profile", invalid, "--out", "bad-result.json"], cwd=self.root, text=True, capture_output=True, check=False)
        self.assertEqual(rejected.returncode, 2)
        self.assertFalse((self.root / "bad-result.json").exists())

    def test_evidence_is_immutable_and_paths_cannot_escape_project(self):
        profile = {"version": 1, "checks": [{"id": "ok", "name": "ok", "program": sys.executable, "args": ["-c", "pass"]}]}
        first, _ = self.run_profile(profile)
        self.assertEqual(first.returncode, 0)
        second = subprocess.run(["node", str(self.root / "workflow/runner/verify.mjs"), "--profile", "profile.json", "--out", "artifacts/result.json"], cwd=self.root, text=True, capture_output=True, check=False)
        self.assertEqual(second.returncode, 2)
        bad = self.write_profile({"version": 1, "checks": []}, "bad-path.json")
        escaped = subprocess.run(["node", str(self.root / "workflow/runner/verify.mjs"), "--profile", bad, "--out", "../outside.json"], cwd=self.root, text=True, capture_output=True, check=False)
        self.assertEqual(escaped.returncode, 2)


if __name__ == "__main__":
    unittest.main()
