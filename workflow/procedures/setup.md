# Project setup for the automatic entry point

1. Inspect the repository and the original skill setup outputs under `docs/agents/`: tracker, triage labels and domain layout. Preserve those choices and any surrounding steering instructions.
2. Ask only for missing decisions needed by this task: tracker (local Markdown is valid without a remote), actual validation commands and commit/PR policy. Authentication or an external mutation requires its real authorization. Do not create labels, tracker issues or Git remotes just to run local development.
3. Reuse the original setup templates from `vendor/mattpocock-skills/skills/engineering/setup-matt-pocock-skills/` for the selected tracker/domain layout. Record the agreed values once. This is an internal procedure, not an invocation of the user-only setup skill.
4. Configure `verification-profile.json` with version 1 and explicit checks containing unique id/name, program, and args. Select commands that actually exist in the target. Do not copy this template's self-tests into an unrelated target. Record missing tooling as unavailable; never create an empty passing profile to claim acceptance.
5. Record the planned commit and external-change policy in the task specification. Resume must respect the previously agreed choices.
