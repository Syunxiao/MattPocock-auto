# Development Skills + Auto Development

The complete pinned [Matt Pocock skill library](https://github.com/mattpocock/skills/tree/fe3b143d813e0d9f0b22531e4e4c5f239745d643), plus one explicit `auto-development` skill for recoverable requirements-to-code execution. The 40 original skills keep their names, full resources, invocation policy and independent behavior. This project adds persistent coordination, machine verification and recovery; it is independently maintained, not an official or endorsed Matt Pocock distribution.

[中文说明](README.zh-CN.md) · [All 41 skills](docs/commands.md) · [Host evidence](docs/host-smoke-matrix.md)

## First run

[Download Preview ZIP](https://github.com/Syunxiao/MattPocock-auto/releases/download/v0.2.0-preview.3/auto-development.zip) · [SHA-256 checksums](https://github.com/Syunxiao/MattPocock-auto/releases/download/v0.2.0-preview.3/SHA256SUMS) · [Five-minute start](docs/quickstart.md)

Download the versioned `auto-development.zip` from [Releases](https://github.com/Syunxiao/MattPocock-auto/releases), extract everything, and run beside `package.json`:

```sh
node scripts/cli.mjs setup --lang en
```

Setup checks tools, asks for the target directory and client, previews changes, and prints the next steps. It recommends standard; full still includes all 41 skills. To try an isolated coding task first:

```sh
node scripts/cli.mjs setup --demo --lang en
```

Follow the [five-minute start](docs/quickstart.md) through failing JSON acceptance, implementation, passing tests and independent review. Prepare Node.js 20+, Python 3.10+, Git and a signed-in Claude Code or Codex client. Setup changes no global permissions; review normal project trust, command permissions and hook trust in your client.

## Install in an existing or new project

Requirements for automatic development: Node.js **20+**, Python **3.10+**, Git and a trusted coding-agent session that permits the project Node/Python/Git commands and expert execution. The template has no npm runtime dependencies. Individual upstream skills may additionally require Bash, a tracker CLI, Claude CLI or project-specific tooling; see the catalog.

Download and extract a release ZIP (keep its complete directory), then run from the extracted root:

The source is also available at [Syunxiao/MattPocock-auto](https://github.com/Syunxiao/MattPocock-auto) through **Code → Download ZIP** or Git clone. For a fixed version and checksum, use the ZIP and SHA256SUMS attached to a Preview Release.

```sh
node scripts/install.mjs --target ../my-project --host both --preset full --preview
node scripts/install.mjs --target ../my-project --host both --preset full
node scripts/doctor.mjs --target ../my-project
```

Full is the default: 40 upstream skills plus auto-development. Standard installs the upstream plugin's 27 stable entries plus auto-development:

```sh
node scripts/install.mjs --target ../my-project --host claude --preset standard
```

Use `--host claude`, `codex`, or `both`. The installer protects unowned/customized skill files, preserves existing steering files with a managed block, merges Claude hooks without duplicates, and ignores runtime data in the target. Review conflicts instead of overwriting user edits. The project installer is the supported way to deploy the complete automatic workflow. Plugin-only installation is a skill-collection preview: it does not copy workflow/scripts into the target project, so auto-development still requires project installation. Avoid simultaneously enabling plugin and same-name copied skills; an existing original Matt plugin can also cause duplicates.

Installed support files live under `.auto-development/toolkit/`; workflow, adapter, script, config, and vendor source folders are not added at the project root. Only the selected client's discovery files and required hook/steering configuration appear beside your project files.

For a local CLI entry, `node scripts/cli.mjs install ...`, `doctor ...`, and `list` use the same tools. The package declares an `auto-development` executable; no npm registry publication is claimed by this repository.

## Use the original skills or the automatic entry

The [catalog](docs/commands.md) includes all engineering, productivity, experimental and misc skills. In Claude Code use the skill command/picker; in Codex explicitly select a skill, for example `$implement-spec` or `$auto-development`. Plugin installations may namespace skill names; use the names actually exposed by that host. Reopen the agent session after installation to refresh discovery.

Original commands stay independent: `grill-with-docs` interviews, `to-spec` synthesizes the current conversation, `to-tickets` creates a task graph, and `implement-spec` retains upstream worktree/concurrency behavior. `code-review` performs independent Standards and Spec reviews. `setup-matt-pocock-skills` remains available with its original setup interaction. Experimental skills remain experimental; misc skills retain the upstream unmaintained status.

Invoke **auto-development** for one complete task:

> Add a `--json` output option to this CLI. Preserve text output and add behavior tests.

It inspects existing changes/configuration, clarifies necessary requirements, writes a local spec and vertical task graph, implements at public seams with TDD, runs real checks, reviews requirements and standards independently, and routes failures back for repair. Its implementers run serially; that restriction does not apply to other skills. Tracker choice and commit/PR policy are agreed once and reused. External issue creation, pushes and publication still require the user's authorization.

User-only skills are not callable from another skill. Auto-development uses model-invoked disciplines such as grilling, domain-modeling, tdd and codebase-design, plus its own [internal procedures](workflow/procedures/orchestration.md). It never removes upstream invocation flags to chain user commands.

## Configure target verification

The installer does not overwrite your project's checks. Before automatic development, configure `verification-profile.json` with commands that really exist in that target:

```json
{
  "version": 1,
  "checks": [
    {"id": "unit-tests", "name": "Unit tests", "program": "python", "args": ["-m", "unittest", "discover", "-s", "tests"]}
  ]
}
```

```sh
node workflow/runner/verify.mjs --profile verification-profile.json --out .auto-development/verification/run-001.json
```

No implicit database, browser, npm, build or framework requirement exists. Required missing tools/inputs/checks are not passes. A zero-check profile cannot stand in for acceptance coverage. The [Node](examples/node-cli/) and [Python](examples/python-cli/) examples contain working profiles. This repository's root profile validates the template itself; do not copy it unchanged into an unrelated project.

## Resume and diagnose

Say "continue the current task" to auto-development. It reads persisted state rather than creating another task. For read-only inspection:

```sh
python workflow/core/workflow-coordinator.py --status --json
python workflow/core/workflow-recovery.py --inspect --json
```

The coordinator is the only workflow-state writer; runners generate evidence. Follow only its authorized begin/validate/commit/recovery commands. Confirm an old execution exited before takeover and retain failed attempts. Completion requires all acceptance evidence and a passing `--check-state --deep --json`, not merely process exit 0.

Runtime state, leases, logs, install ownership and evidence live in ignored `.auto-development/`. Historical completed runtime can be archived byte-for-byte:

```sh
node scripts/migrate-runtime.mjs --from ../historical-runtime --target ../my-project --preview
node scripts/migrate-runtime.mjs --from ../historical-runtime --target ../my-project
```

This preserves old bytes and hashes, does not rewrite evidence/state, and refuses an active run. Archive remains private runtime data, not release content.

## Update and uninstall

```sh
node scripts/install.mjs --target ../my-project --host both --preset full --preview
node scripts/install.mjs --target ../my-project --host both --preset full --update
node scripts/install.mjs --target ../my-project --host both --uninstall --preview
node scripts/install.mjs --target ../my-project --host both --uninstall
```

Modified owned files are protected; unowned same-name files cause a conflict. Uninstall removes only unmodified files the installer created, its hooks and managed blocks. Unrelated settings and customized skills are preserved.

## Host support and boundaries

Generated entries, invocation metadata, full resource copying, adapter fixtures and real coordinator subprocess recovery are automated checks. They are **not** evidence that a native client delivered lifecycle events. The [host smoke matrix](docs/host-smoke-matrix.md) records native observations separately; untested clients/versions remain unverified. Desktop and IDE compatibility is not inferred from CLI tests. No general close/release API is fabricated.

Native hooks read the active coordinator lease and scoped execution identity. Without an authorized auto-development dispatch, or for another skill's agent, they do nothing. Project installation merges Claude hooks into `.claude/settings.json` and Codex hooks into `.codex/hooks.json`, preserving unrelated entries. Review and trust project hooks through the client's normal controls; installation does not grant trust or change global permissions. Explicit recovery CLI observation remains available. Plugin manifests expose the skill collection; hook auto-enablement through a plugin is not claimed.

## Source, license and release

Canonical upstream files are in `vendor/mattpocock-skills/`; local behavior is in `skills/auto-development/` and `workflow/`; `config/skills-registry.json` drives generated host entries and installation. Upstream source is locked to a full commit with per-file hashes. Do not edit vendor or generated copies by hand.

```sh
node scripts/sync-upstream.mjs --check
node scripts/check-skills.mjs
node adapters/generate.mjs --check
```

Updating upstream requires an explicit reviewed commit. This repository includes a plugin definition and marketplace under `.claude-plugin/`, with its own identity, the complete skill list and Claude Markdown expert entries. Codex project installation generates its separate TOML experts. The plugin is a skill-collection preview, while complete automatic development uses the project installer. Plugin marketplace publication has not been performed.

[CONTRIBUTING.md](CONTRIBUTING.md), [LICENSE](LICENSE), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) record contribution and redistribution requirements, including the upstream license and nested credits. Original skill source and substantial resources are redistributed here under their notices.

The public repository uses a fresh Git history. Release checks audit both current source and that history; local runtime records and backups are excluded. Releases remain previews until native host full-flow and recovery records justify stronger claims. See the host evidence for the actual support boundary.
