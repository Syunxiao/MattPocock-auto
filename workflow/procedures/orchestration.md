# Starting and dispatching a task

Run commands from the target repository root. Node >=20, Python >=3.10 and Git are the template tools; target checks may have additional requirements.

First run `node scripts/doctor.mjs --target .`. If `.auto-development/workflow-state.json` exists, inspect `python workflow/core/workflow-coordinator.py --status --json` and `python workflow/core/workflow-coordinator.py --next --json`. Resume active work rather than initializing a duplicate. For a completed run, preserve its runtime records outside the active runtime directory before initializing a distinct new task; do not overwrite old evidence.

For a new task choose a filesystem-safe ID, then run:

```sh
python workflow/core/workflow-coordinator.py --init TASK-ID --plan-dir .auto-development/plan-TASK-ID --json
```

The initial clarification dispatch is already authorized by init. The clarification action supplies resultFile and planDir, not a generated context/schema envelope. For this initial stage use workflow/procedures/planning.md and the named clarify-request, requirement-spec and acceptance-matrix schemas under workflow/schemas/, and assign the requirements analyst those explicit paths. The analyst writes a ready clarification request and requirement package or returns questions for the main agent to ask the user. Record answers with `--record-clarify QUESTION_FILE ANSWER_FILE`; conclude ready clarification with `--complete-clarify`.

For each subsequent action:

1. Query `--next --json`. On `prepare_dispatch`, execute exactly the returned `beginCommand`, then query next again. Never launch an expert on prepare alone.
2. Before calling the actual host agent tool, run `python workflow/core/workflow-recovery.py --record-launch --expect-generation N --json`.
3. Start the named expert in a fresh context with the dispatched context/result/schema files (for clarification use the explicit schema paths described above). Bind the real host ID with `--bind-agent ID --expect-generation N --json` before accepting its work, then wait for the foreground return. Include all relevant paths in its prompt; no hidden assumptions about project framework or tracker.
4. After the host confirms exit, record `--record-return ID --expect-generation N --execution-state exited --execution-note "observed host result" --json`. Query next and execute its validate and commit commands. No supported close/release API means record that limitation, not a synthetic event.
5. On `main_recovery_required` diagnose and change the cause before `--retry-dispatch --reason`. On failed business checks commit the truthful failure and follow rework routing.

Planning returns `planning/attempt-N-changes.json`; main checks the candidate using `--check-plan`, records planner exit, runs `--finalize-planning`, and commits the schema-valid planning result. Preserve `requirementHash` and all dispatched identities.

During QualityGate run `node workflow/runner/run-system-verification.mjs --foreground` once. If a run already exists, use `--wait` and `--describe-result`; wait for completed terminal checks. Construct exactly system-verification and standards-review checks; attach the runner's exact evidence/hash and the actual independent review. Do not infer pass from an async launch exit.

A supported automatic run finishes only after coordinator commit reports completed and `--check-state --deep --json` passes. If either fails, continue recovery or report the remaining concrete blocker.
