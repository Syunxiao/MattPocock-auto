import { runAdapter } from '../shared/cli.mjs';
import { pathToFileURL } from 'node:url';
import path from 'node:path';

export function normalizeCodexEvent(input, dispatch) {
  const eventName = input.hook_event_name;
  const generation = Number(input.auto_development_generation ?? dispatch.generation);
  const base = { event: { id: input.event_id, timestamp: input.timestamp }, identity: input.agent_id, generation };
  switch (eventName) {
    case 'SubagentStart':
      return [{ ...base, phase: 'launch', details: { agentType: input.agent_type ?? null, turnId: input.turn_id ?? null } }];
    case 'SubagentStop': {
      const result = [];
      if (typeof input.last_assistant_message === 'string' && input.last_assistant_message.length > 0) {
        result.push({ ...base, phase: 'return', details: { agentType: input.agent_type ?? null, message: input.last_assistant_message } });
      }
      result.push({ ...base, event: { ...base.event, id: input.event_id ? `${input.event_id}:stop` : undefined }, phase: 'stop', details: { agentType: input.agent_type ?? null, stopHookActive: input.stop_hook_active ?? false } });
      return result;
    }
    case 'PreToolUse':
      if (!input.agent_id) return [];
      return [{ ...base, phase: 'running', details: { toolName: input.tool_name ?? 'unknown' } }];
    default:
      return [];
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  runAdapter({ host: 'codex', normalize: normalizeCodexEvent });
}
