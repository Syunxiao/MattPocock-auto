# Specification and task graph

Use the pinned upstream engineering methods for clear acceptance outcomes and tracer-bullet tasks; these are internal stages, not calls to user-only commands.

The requirements analyst uses the dispatched clarification schema. Write `requirement-spec.json`, `plan.md`, `acceptance-matrix.json` under the dispatched plan directory and the exact `clarify-request.json` requested by the coordinator. Consult `workflow/schemas/requirement-spec.schema.json`, `clarify-request.schema.json` and `acceptance-matrix.schema.json`; do not guess field names. Each acceptance criterion needs an ID, observable result and real verification boundary. Record goals, non-goals, assumptions and unresolved questions truthfully.

Keep the originating spec/ticket path or URL in the local specification. If the configured tracker is external, fetching existing records and publishing changes are separate actions. Publication follows the task's authorization; local coordinator files remain the validated execution contract.

The planner reads `workflow/schemas/slice-plan.schema.json` and `plan-changes.schema.json`. Return the attempt-scoped changes file with ready/upsertSlices/upsertSystemFlows. Each slice provides a complete observable outcome, scope, AC ownership, blockedBy edges, public test seams, actual testFiles and executable coreFlows. Behavior changes default to tddRequired; document exceptions. A CLI project does not imply UI, database, npm or browser checks.

Planning has a separate publication boundary: the expert writes the changes candidate and notes, runs `--check-plan`, and returns. The expert must not create the dispatched stage resultFile or publish slice-plan.json. After the host confirms exit, the main agent records the return and invokes `--finalize-planning`; the coordinator creates the published plan, contexts and stage result. A pre-written stage result can mark the lease result_ready before any plan has been published and block finalization.

System flows reference configured profile check IDs; do not smuggle shell commands or fake test files into the plan. Plan validation and generated context publication belong to the coordinator. A ticket is not resolved until its required evidence and review pass. External tracker closure follows its configured workflow, not a claim in a transcript.
