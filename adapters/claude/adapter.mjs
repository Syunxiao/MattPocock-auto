import { runAdapter } from '../shared/cli.mjs';
import { pathToFileURL } from 'node:url';
import path from 'node:path';

export function normalizeClaudeEvent(input, dispatch) {
  const eventName = input.hook_event_name;
  const generation = Number(input.auto_development_generation ?? dispatch.generation);
  const base = { event: { id: input.event_id, timestamp: input.timestamp }, identity: input.agent_id, generation };
  switch (eventName) {
    case 'SubagentStart':
      return [{ ...base, phase: 'launch', details: { agentType: input.agent_type ?? null } }];
    case 'PostToolUse':
      {
        const resultIdentity = input.tool_response?.agent_id ?? input.tool_response?.agentId ?? input.agent_id;
        if (!['Task', 'Agent'].includes(input.tool_name) || !resultIdentity) return [];
        return [{ ...base, identity: resultIdentity, phase: 'return', details: { toolName: input.tool_name, result: input.tool_response } }];
      }
    case 'SubagentStop':
      return [{ ...base, phase: 'stop', details: { agentType: input.agent_type ?? null, transcript: input.agent_transcript_path ?? null } }];
    case 'PreToolUse':
      if (!input.agent_id) return [];
      return [{ ...base, phase: 'running', details: { toolName: input.tool_name ?? 'unknown' } }];
    default:
      return [];
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  runAdapter({ host: 'claude', normalize: normalizeClaudeEvent });
}
