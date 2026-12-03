from __future__ import annotations
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

class SharedWorkflowCoreTests(unittest.TestCase):
    def test_copied_core_initializes_and_reads_state_without_claude_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "target"
            target.mkdir()
            shutil.copytree(ROOT / "workflow", target / "workflow")
            coordinator = target / "workflow/core/workflow-coordinator.py"
            init = subprocess.run([sys.executable, str(coordinator), "--init", "portable-smoke", "--plan-dir", ".auto-development/plan-portable-smoke", "--json"], cwd=target, text=True, capture_output=True, check=False)
            self.assertEqual(init.returncode, 0, init.stderr)
            self.assertFalse((target / ".claude").exists())
            status = subprocess.run([sys.executable, str(coordinator), "--status", "--json"], cwd=target, text=True, capture_output=True, check=False)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn("portable-smoke", status.stdout)
            self.assertTrue((target / ".auto-development/workflow-state.json").is_file())
            recovery = target / "workflow/core/workflow-recovery.py"
            inspected = subprocess.run([sys.executable, str(recovery), "--inspect", "--json"], cwd=target, text=True, capture_output=True, check=False)
            self.assertEqual(inspected.returncode, 0, inspected.stderr)
            self.assertIn("portable-smoke", inspected.stdout)

    def test_copied_runner_executes_program_and_argument_arrays_with_real_exit_codes(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "target"
            target.mkdir()
            shutil.copytree(ROOT / "workflow", target / "workflow")
            profile = target / "checks.json"
            profile.write_text(
                __import__("json").dumps(
                    {
                        "version": 1,
                        "checks": [
                            {
                                "name": "pass",
                                "program": sys.executable,
                                "args": ["-c", "print('ok')"],
                            },
                            {
                                "name": "fail",
                                "program": sys.executable,
                                "args": ["-c", "import sys; sys.exit(7)"],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            runner = target / "workflow/runner/run-checks.mjs"
            completed = subprocess.run(
                ["node", str(runner), "--profile", "checks.json", "--out", "artifacts/report.json"],
                cwd=target,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 1)
            report = __import__("json").loads(
                (target / "artifacts/report.json").read_text(encoding="utf-8")
            )
            self.assertEqual([item["exitCode"] for item in report["checks"]], [0, 7])
            self.assertEqual([item["status"] for item in report["checks"]], ["passed", "failed"])
            self.assertIn('"ok":false', completed.stdout)

if __name__ == "__main__":
    unittest.main()
