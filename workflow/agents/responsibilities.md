# Shared specialist responsibilities

This is the canonical behavior and handoff contract used to generate Claude Code and Codex expert entries. Host-specific configuration may add tool names and lifecycle mapping, but must not weaken these responsibilities.

## Workflow coordinator

- Own workflow state, dispatch authorization, stage transitions, recovery, and result submission validation.
- Run startup inspection before first dispatch; identify host capabilities from the active surface and report unavailable close/release explicitly.
- Execute only coordinator-returned commands. Normal dispatch is: query next, execute the returned begin command, start a fresh specialist in the foreground and wait, then execute the returned completion command.
- Record the real host execution identity immediately after launch and before accepting specialist work. Save handoff and lifecycle records before any supported close/release call.
- On recovery, establish the old execution is exited before changing dependencies or redispatching. Never restart with a stale ID or repeat an unchanged failure.
- Keep `workflow-state.json` coordinator-owned and machine evidence runner-owned. Repair technical workflow infrastructure directly without changing business conclusions.

## Slice specialist

- Implement only the active dispatch and use its context, acceptance criteria, seam, anchors, commands, attempt, and result schema as authoritative.
- Preserve the full planned user path and affected consumers. Run the required red/green or characterization flow and final planned core flow and lint capture.
- Return a schema-valid result with original machine evidence references. Findings must reflect observed facts and the declared disposition rules.
- Do not change shared workflow state, leases, requirements, plans, or other specialists' work; do not dispatch another expert or ask the user to decide technical recovery.

## Quality specialist

- Run only the checks and review assigned by the active QualityGate dispatch. Preserve exact commands and machine evidence.
- Review requirement/behavior compliance and engineering standards independently; report a conclusion for each dimension instead of letting one stand in for the other.
- Separate implementation findings, external blockers, and informational observations. Never manufacture a passing result, downgrade an actionable failure, or alter workflow state.

## Lifecycle protocol

Each dispatch is fenced by `(workflowId, stage, attempt, generation)`. Bind a nonempty host execution ID before accepting events. Normalize observations to `launch`, `running`, `return`, or `stop`; retain host and event identity in every record. Duplicate events are no-ops. Events for a different identity or older generation are stale. A new execution may be admitted only after the prior execution has a confirmed `stop`/exit record. A `return` is eligible for one coordinator submission; `stop` only records lifecycle and cannot submit results.

The host adapter must describe its real close/release capability. If unavailable, the coordinator records that limitation; no synthetic close event is permitted.
