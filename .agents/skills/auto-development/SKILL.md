---
name: auto-development
description: Take a software request through clarification, specification, implementation, verification, independent review, and recoverable completion.
disable-model-invocation: true
---

# Auto-development

Use this explicit entry point for a complete development task or to continue its persisted run. The original Matt Pocock skills remain independent: their interviews, user-only invocation rules, parallel worktrees, commit behavior, and tracker setup are not overridden by this workflow.

Read `workflow/procedures/orchestration.md` to start or resume. Read `workflow/agents/responsibilities.md` before dispatching. The coordinator owns workflow state; runners own machine evidence. This skill coordinates a coding agent; it is not a headless model service and cannot invent host agents or callbacks.

## Scope and setup

Inspect the current project, its existing changes, `docs/agents/issue-tracker.md`, domain-doc configuration, and `verification-profile.json`. Preserve existing tracker choices. If configuration is missing, agree the necessary tracker, validation commands and commit/PR policy once; local files are available without an external service. Use the setup procedure in `workflow/procedures/setup.md` within this entry point. Users can independently run `setup-matt-pocock-skills` for the original setup experience.

Clarify missing requirements with the model-invoked `grilling` and, when useful, `domain-modeling` skills. Create an acceptance specification and vertical task graph using `workflow/procedures/planning.md`. Do not call user-only skills such as `to-spec`, `to-tickets`, or `implement-spec` from another skill, bypass their invocation flags, or silently publish tracker records. These internal procedures are this project's local adaptation of the pinned upstream methods.

## Execute and verify

Use actual host launch/identity/exit capabilities. Run implementers one at a time with fresh context; serial execution applies only to this automatic entry point. Bind the returned execution ID before accepting work. If the host cannot run subagents, record the capability gap and use the coordinator's explicit `main-agent` slice executor only where it authorizes that fallback. Never claim native lifecycle support from fixture tests.

For behavior changes, use the model-invoked `tdd` and `codebase-design` skills at planned public seams. Capture an actual assertion failure before implementing and a passing planned flow afterward. Pure documentation does not require a red test; record justified characterization exceptions. Infrastructure/import checks verify real hashes, complete bundles, invocation policy and installation behavior rather than manufacturing a red test.

Run the target project's configured program/argument checks. Submit results only through coordinator validate/commit commands. A launch, zero tests, a missing command, a skipped check or an evidence file existing is not a pass. Route actionable findings back to their owners and retain failed evidence.

Have independent contexts review Spec compliance and engineering Standards; record both conclusions. When the task policy includes commits and there is a nonempty committed diff, the model-invoked `code-review` can supply that discipline unchanged. For a no-commit task or uncommitted changes, use `workflow/procedures/review.md` to review the frozen working-tree diff and untracked task-owned files in two independent contexts; do not misrepresent them as a committed HEAD diff. Confirm all AC evidence, run the coordinator's deep consistency check and resolve any failures before reporting completion. Commits, PRs, pushes and publication follow the user's agreed policy.

## Continue, inspect, recover

For "continue", inspect the existing state and follow the coordinator's next action. Read `workflow/procedures/recovery.md` for an interrupted execution. Confirm the old execution exited before takeover; use a new generation and identity. Duplicate/stale callbacks never submit another result. Do not rewrite historical evidence or reopen completed work by editing state. Runtime data lives under `.auto-development/` and must remain outside release content.
