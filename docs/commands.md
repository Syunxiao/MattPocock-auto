# Command catalog

Pinned source: `mattpocock/skills` commit `fe3b143d813e0d9f0b22531e4e4c5f239745d643`. Full installation discovers 41 skills; standard discovers 28. Names and original invocation flags are preserved. Experimental and unmaintained describe upstream status, not a guarantee of native host support.

| Skill | Category | Status | Invocation | Requirements |
|---|---|---|---|---|
| `ask-matt` | engineering | stable | user |  |
| `code-review` | engineering | stable | model |  |
| `codebase-design` | engineering | stable | model |  |
| `diagnosing-bugs` | engineering | stable | model |  |
| `domain-modeling` | engineering | stable | model |  |
| `grill-with-docs` | engineering | stable | user |  |
| `implement` | engineering | stable | user |  |
| `implement-spec` | engineering | stable | user |  |
| `improve-codebase-architecture` | engineering | stable | user |  |
| `pr` | engineering | stable | model |  |
| `prototype` | engineering | stable | model |  |
| `research` | engineering | stable | model |  |
| `retro` | engineering | stable | user |  |
| `setup-matt-pocock-skills` | engineering | stable | user |  |
| `tdd` | engineering | stable | model |  |
| `to-spec` | engineering | stable | user |  |
| `to-tickets` | engineering | stable | user |  |
| `triage` | engineering | stable | user |  |
| `wayfinder` | engineering | stable | user |  |
| `wizard` | engineering | stable | model | bash |
| `chief-of-staff` | in-progress | experimental | user |  |
| `claude-handoff` | in-progress | experimental | user | claude-cli, bash |
| `loop-me` | in-progress | experimental | user |  |
| `perfect-docs` | in-progress | experimental | model |  |
| `setup-ts-deep-modules` | in-progress | experimental | user | typescript-project |
| `software-factory` | in-progress | experimental | user |  |
| `writing-beats` | in-progress | experimental | user |  |
| `writing-fragments` | in-progress | experimental | user |  |
| `writing-shape` | in-progress | experimental | user |  |
| `git-guardrails-claude-code` | misc | unmaintained | model | claude-code, bash |
| `migrate-to-shoehorn` | misc | unmaintained | model |  |
| `scaffold-exercises` | misc | unmaintained | model |  |
| `setup-pre-commit` | misc | unmaintained | model | node-project, git |
| `grill-me` | productivity | stable | user |  |
| `grilling` | productivity | stable | model |  |
| `handoff` | productivity | stable | user |  |
| `teach` | productivity | stable | user |  |
| `to-questionnaire` | productivity | stable | user |  |
| `wait-what` | productivity | stable | user |  |
| `writing-for-agents` | productivity | stable | model |  |
| `auto-development` | automation | preview | user | node, python, git |

`user` means explicit invocation only; `model` means both the user and model may invoke it. Follow the host skill picker/trigger syntax. Model-invoked skills are not extra automatic top-level workflows.

Original skills retain their own behavior: `implement-spec` can schedule a task frontier with worktrees, `code-review` keeps Standards and Spec separate, `setup-matt-pocock-skills` configures trackers/domain docs, and `to-spec`/`to-tickets` follow that configuration. Auto-development does not change these independent paths.

Host discovery and host functionality are different. `claude-handoff` launches the Claude CLI, `git-guardrails-claude-code` configures Claude hooks, and Bash/TypeScript-specific helpers require their own tools. Installing full retains these files in either host without implying they are host-neutral.

Do not install both this bundled plugin and a second copy of the original Matt plugin in the same host. For editable per-project copies use this installer and resolve any existing same-name skill before installing.
