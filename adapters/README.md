# Host adapter formats

The shared source is `skills/auto-development/SKILL.md` plus `workflow/agents/responsibilities.md`. `node adapters/generate.mjs` copies the skill into the native discovery paths and renders host-native expert entries.

Claude Code uses `.claude/skills/auto-development/SKILL.md`, `.claude/agents/development-implementer.md`, and the Claude settings hook shape in `adapters/claude/hooks.fragment.json`. Codex uses `.agents/skills/auto-development/SKILL.md`, `.codex/agents/development-implementer.toml`, and the Codex hook event schema in `adapters/codex/hooks.json`. Keep hook definitions separate: their fields and control behavior are host-specific.

The project installer merges native hooks into `.claude/settings.json` or `.codex/hooks.json`, preserving unrelated hooks and tracking its own additions for uninstall. Review project trust and hook trust through the normal client controls. Native `--host-hook-output` commands read the active coordinator lease and the actual scoped Start/bound identity; they need no manually exported dispatch variables. Without an authorized automatic dispatch, unrelated skill events are no-ops. The adapter writes only `.auto-development/adapter-state/<host>.json`; it never writes workflow state or its lease. If a foreground host exposes its ID only on return, observations from its matching Start identity are retained until the main agent binds that actual ID.

The explicit event-replay CLI used by protocol fixtures requires `AUTO_DEVELOPMENT_WORKFLOW_ID`, `AUTO_DEVELOPMENT_STAGE`, `AUTO_DEVELOPMENT_ATTEMPT`, and `AUTO_DEVELOPMENT_GENERATION`. That fixture mode is separate from native hooks. The adapter does not close or release executions; the orchestrator must inspect the actual host's tools and close completed task-owned agents when supported. Hook configuration does not create a close/release API.

The Codex `SubagentStop` event can carry `last_assistant_message`; when present, the adapter emits a return observation followed by a stop observation. This is Codex-specific and does not make the stop hook a Claude-style result control point. Claude return is observed separately from its stop callback only when the tool result includes the real `agent_id`.

Verified here: host configuration shape, adapter parsing, and fixture-level lifecycle behavior. Native client execution and close/release behavior are not asserted by fixture tests. Record client version, OS, and direct smoke observations before claiming native end-to-end support.
