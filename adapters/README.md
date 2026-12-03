# Host adapter formats

The shared source is `skills/auto-development/SKILL.md` plus `workflow/agents/responsibilities.md`. `node adapters/generate.mjs` copies the skill into the native discovery paths and renders host-native expert entries.

Claude Code uses `.claude/skills/auto-development/SKILL.md`, `.claude/agents/development-implementer.md`, and the Claude settings hook shape in `adapters/claude/hooks.fragment.json`. Codex uses `.agents/skills/auto-development/SKILL.md`, `.codex/agents/development-implementer.toml`, and the Codex hook event schema in `adapters/codex/hooks.json`. Keep hook definitions separate: their fields and control behavior are host-specific.

To opt in to lifecycle hooks, merge the corresponding fragment into that host's project configuration. Hook commands require `AUTO_DEVELOPMENT_WORKFLOW_ID`, `AUTO_DEVELOPMENT_STAGE`, `AUTO_DEVELOPMENT_ATTEMPT`, and `AUTO_DEVELOPMENT_GENERATION` to be supplied by the dispatch environment. The adapter writes only `.auto-development/adapter-state/<host>.json`; it never writes workflow state. It intentionally does not close or release executions. Claude Code's subagent callbacks and Codex's hooks expose observed lifecycle payloads, but neither config creates a general-purpose close/release API.

The Codex `SubagentStop` event can carry `last_assistant_message`; when present, the adapter emits a return observation followed by a stop observation. This is Codex-specific and does not make the stop hook a Claude-style result control point. Claude return is observed separately from its stop callback only when the tool result includes the real `agent_id`.

Verified here: host configuration shape, adapter parsing, and fixture-level lifecycle behavior. Native client execution and close/release behavior are not asserted by fixture tests. Record client version, OS, and direct smoke observations before claiming native end-to-end support.
