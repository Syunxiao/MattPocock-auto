# Recovery

Inspect `python workflow/core/workflow-recovery.py --inspect --json` and coordinator `--next --json`. Wait while a known execution is alive. If it is stuck, observe or stop it using real host tools, confirm exit, and only then execute the returned takeover command with the actual evidence and expected generation. Bind a fresh execution ID; never resume the old ID.

Repair technical causes before retrying. Preserve prior results/logs and machine-generated failures. Do not edit workflow-state.json, lease files, evidence hashes or a committed result. A stale source snapshot requires a new verification attempt; it cannot be repaired by relabeling old evidence.

`node scripts/migrate-runtime.mjs --from PATH --target PROJECT --preview` inventories an older completed runtime for byte-preserving archival. Apply without preview only after the inventory is correct. The tool does not rewrite evidence or advertise an old run as a current passing run; initialize new work with the new runtime path. Reconcile an active older execution and confirm exit before migrating it.
