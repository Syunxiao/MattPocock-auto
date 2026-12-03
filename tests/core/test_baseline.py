"""Portable inventory checks for the retained workflow baseline.

These checks intentionally use only files shipped in the clean release tree.
The historical migration capture stays in the ignored local ``.auto-development`` directory.
"""

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


class WorkflowBaselineTests(unittest.TestCase):
    def test_retained_workflow_entry_points_exist(self):
        retained_paths = (
            "workflow/core/workflow-coordinator.py",
            "workflow/core/workflow_recovery.py",
            "workflow/core/workflow_runtime.py",
            "workflow/runner/",
            "workflow/schemas/",
            "adapters/claude/",
            "adapters/codex/",
            "scripts/install.mjs",
            "tests/core/",
            "tests/adapters/",
            "tests/installation/",
        )

        for relative_path in retained_paths:
            with self.subTest(path=relative_path):
                path = ROOT / relative_path
                self.assertTrue(path.exists(), f"missing retained path: {relative_path}")
if __name__ == "__main__":
    unittest.main()
