# Contributing

Keep the 40 pinned upstream skills intact and the one local auto-development command separate. Source layout and the complete command inventory are in README.md and docs/commands.md.

- Upstream changes: run `node scripts/sync-upstream.mjs --check`. An update requires `--update --commit FULL_SHA`; review file inventory, invocation policy, resources, licenses and credits, then regenerate. The updater refuses local vendor drift. The 40-skill inventory must be explicitly reviewed if upstream changes its count.
- Local skills: follow skill-creator guidance, preserve explicit user invocation, reference substantial procedures progressively, and test realistic behavior.
- Generated host files: edit canonical sources and run `npm run generate:hosts`. `npm run check:generated` is read-only and rejects unexpected extra files.
- Automatic state belongs to coordinator and machine evidence belongs to runners. Do not edit historical result hashes or silence a failed check. Confirm old execution exit before takeover.
- Original skills retain their own tracker, concurrency, worktree, commit and review behavior. Automatic workflow restrictions must not leak into root steering instructions.

Run `npm test`, `npm run test:python`, `npm run check:skills`, `npm run check:generated`, `npm run audit:source` and `npm run sync:upstream` for a release candidate. Use Node 20+ and Python 3.10+; the core is dependency-free. For changed behavior, use meaningful public-boundary red/green tests; original-file import uses byte/hash/invocation/resource checks.

Git history eligibility and clean source/export are separate. `npm run release:check` scans the actual history and may fail for pre-existing private/secret-like candidates; never print matched values or waive this result. Publish an independently audited new repository/export rather than the existing history. Use a tagged preview release until native client observations justify stronger support claims.
