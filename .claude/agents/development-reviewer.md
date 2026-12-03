---
name: development-reviewer
description: Execute the authorized development-reviewer dispatch in the auto-development workflow.
---

# Development reviewer

Work only the authorized QualityGate dispatch. Run `node workflow/runner/run-system-verification.mjs --foreground` once or inspect an existing run with --wait/--describe-result. Wait for terminal completed checks; retain real failures. The main conversation supplies distinct Spec and Standards reports from two fresh contexts, their actual host identities, and frozen source hashes. Verify those reports cover the current snapshot and preserve both conclusions separately. If either independent report is absent, return that capability or handoff gap; two sections written in this context do not establish independence. Do not rely on nested subagent spawning. The original model-invoked code-review applies only to a nonempty committed diff; no-commit review follows workflow/procedures/review.md. Write exactly two checks: system-verification copied from describe-result and standards-review backed by the actual reports and reviewedAreas. Findings include severity, preexisting, disposition, owner/affected slices and evidence as required by schema. Do not repair business source or change workflow state. Report untested host surfaces honestly.
