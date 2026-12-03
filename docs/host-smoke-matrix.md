# Native host verification

Automated fixtures and native client sessions are distinct evidence. Generated bundles preserve 40 original skills plus auto-development; complete resource hashes, invocation policies, scoped hooks, real coordinator CLI completion/rework/takeover and deep state checks are tested locally. This does not establish native event transport or every original skill's semantic end-to-end behavior.

## Verified CLI runs on 2026-12-03

Windows 11 Pro (10.0.26200), Node.js 24.15.0, Python 3.11.4 and Git 2.55.0.windows.3. Both clients used the existing local sign-in/model configuration. No global permission bypass was enabled. GitHub CI separately passes Windows/Linux with Node 20/22 and Python 3.10/3.12; those CI fixtures do not substitute for native runs.

Each full run used an isolated copy of the [quickstart exercise](quickstart.md), the standard 28-skill preset, a real Git init without commits/remotes, and the example's actual validation profile. The request added JSON output in either flag order while preserving text and usage errors. The original test files remained byte-for-byte unchanged. Both final projects passed their five authoritative behavior tests, reached coordinator `completed`, and passed a separately rerun `--check-state --deep --json`.

| Client | Full native workflow | Failure and recovery observed | Final-adapter native callback probe |
|---|---|---|---|
| Claude Code CLI 2.1.138 | Passed: clarification, planning, implementation, terminal verification and independent Spec/Standards review | Real red/green tests. Premature planning-result handoff rejected and repaired. First QualityGate truthfully failed because nested independent reviewers were unavailable; main launched two fresh reviewers and attempt 2 passed. Main process was terminated during implementation, its process tree was confirmed exited, and the same persisted task resumed using the valid handoff. | Passed: actual Start → Stop → Return; one real identity, exited and returned. |
| Codex CLI 0.162.1 | Passed: clarification, planning, implementation, terminal verification and independent Spec/Standards review | Real red/green tests. Incomplete artifact inventory rejected; generation 2 repaired the handoff without changing the accepted implementation. Main process was terminated during read-only QualityGate review, its process tree was confirmed exited, and the same persisted task resumed with fresh reviewers. | Passed: actual Start → Running → Return → Stop; one real identity, exited and returned. |
| Desktop / IDE clients; other OS/client versions | Not established by these native runs | Not verified | Not verified |

Each full run initialized its workflow once and started its implementation slice once. Restarting the main session did not initialize a duplicate workflow or repeat a committed implementation. Final review artifacts preserve separate Spec and Standards conclusions, real host identities and a frozen file inventory. Codex's recorded reviewer launches used `fork_turns: "none"`. Where close/release was unavailable, that limitation was recorded rather than replaced with a fabricated call.

Claude used normal project command allowances for the disposable exercise. Codex used `workspace-write`, the normal folder-trust prompt and native `/hooks` review/trust. Installing `.codex/hooks.json` alone does not trust its commands. No skip-security flags or automatic global permission changes were used.

The full runs exposed documentation and foreground-ID observation gaps. The release clarifies planner publication ownership, planned test-file inventories and main-mediated independent reviews. Separate native callback probes exercised the corrected final adapter: the real host launched one read-only requirements analyst and delivered its own lifecycle payloads. These probes used actual coordinator init/launch context, not hand-posted fixture events. They verify transport and identity observation; they are not counted as additional completed business workflows.

### Evidence and reproduction

The runnable [English](quickstart.md) and [Chinese](quickstart.zh-CN.md) guides reproduce the task and show final checks. Distribution smoke testing checks installation plus the exercise's genuine initial red state. Automated tests additionally cover rejected/stale/duplicate callbacks, unbound foreground IDs, ownership-safe uninstall, runner failures and coordinator consistency.

Private transcripts, interruption process inventories, runner evidence, full snapshots and post-run checks are retained under the local ignored `.auto-development/p0-native/` directory and isolated OS-temp projects. They are excluded from the release archive along with credentials and personal paths. This document records the observed outcomes; a user's own native run requires their signed-in client and normal project permissions.

To test interruption, use a disposable project, retain runtime records, establish that the previous invocation and task-owned execution have exited, and then continue the same main task. Never infer expert exit solely from a stale lock or session file; never resume an old specialist identity or edit coordinator state to manufacture completion.

## Earlier blocked observations on 2026-12-03

Windows 11 Pro; observed installs Claude Code CLI 2.1.138 and Codex CLI 0.162.1. Isolated Python CLI projects were installed with the corresponding host's full skill preset, real Git init and a unittest profile. The native task requested JSON output with no commits/remotes.

| Host | Actual observation | Full workflow | Native hook delivery |
|---|---|---|---|
| Claude Code CLI | Read installed workflow and recognized all four generated custom Agent types. Noninteractive session required approval for doctor/coordinator/Python execution and stopped before init. | Blocked by execution permissions; not passed | Not verified |
| Codex CLI | Session started, but its execution policy rejected the skill-read command; reported read-only/no escalation and stopped. | Blocked by execution policy; not passed | Not verified |
| Desktop / IDE surfaces | No separate native run | Unverified | Unverified |

The CLI processes returned exit 0 while reporting blockers. They created no workflow-state.json, so neither is counted as successful automatic development. These observations must not be promoted into full-support claims. Private redacted logs and machine summary are in the local ignored runtime archive; no credentials are shipped with this record.

For a new native verification run, use a trusted test project with the normal host permissions needed for Read/Edit and the project Node/Python/Git commands. Record client/OS/version, real agent identities, stage transitions, failed check/rework, interrupted execution recovery, final machine evidence and deep consistency. Do not bypass host security or fabricate callback delivery. No general close/release API is exposed by these adapters.

## Automated protocol coverage

The Claude and Codex full-flow fixtures each run adapter subprocesses and an actual temporary coordinator repository through clarify, planning, a failed slice, idempotent duplicate commit, a confirmed-exit takeover with new generation, successful slice commit, terminal system checks and independent-review handoff, and completed/deep-valid state. A nested Node runner is asserted to execute a nonzero test count. These are real subprocess/state-machine tests driven by fixture host events, not native host lifecycle runs.

`auto-development` serializes its implementers; standalone original `implement-spec` retains upstream worktree/concurrency behavior. Host-specific originals such as claude-handoff still require their original runtime/host prerequisites.
