# Development Skills + Auto Development

This repository distributes the complete pinned Matt Pocock skill library plus one local auto-development entry point. Read README.md for installation and docs/commands.md for the full catalog.

## Contributor rules

- Canonical upstream content is under vendor/mattpocock-skills and is hash-locked. Preserve upstream names, full resource folders, invocation policy, licenses, and credits.
- Local automated behavior lives in skills/auto-development and workflow/. It applies only when auto-development is invoked. Independently invoked upstream skills keep their own interaction, parallelism, worktree, tracker and commit behavior.
- Generate host entries from config/skills-registry.json with node adapters/generate.mjs. Do not edit generated copies.
- Run npm test, npm run test:python, npm run check:skills, npm run check:generated and npm run audit:source for relevant changes.
- Keep credentials and runtime state outside the distributable source.

<!-- auto-development:start -->
Installed skills are discovered under .agents/skills/. Use the user's chosen skill and preserve its invocation policy. For a complete automatic development task, explicitly invoke auto-development. Its coordinator owns .auto-development/workflow-state.json and its runners own machine evidence. Read workflow/procedures/orchestration.md only when starting/resuming that workflow; its serial execution policy does not apply to other skills.
<!-- auto-development:end -->
