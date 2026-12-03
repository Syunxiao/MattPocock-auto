import fs from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';

// Read the coordinator's authorized lease. Hooks observe it; they never write it.
export function dispatchContext(project, host) {
  const file = path.join(project, '.auto-development/workflow-state.json');
  if (!fs.existsSync(file)) return null;
  const state = JSON.parse(fs.readFileSync(file, 'utf8'));
  const active = state.activeDispatch;
  if (!active || !['running', 'clarifying'].includes(state.status)) return null;
  const token = active.stage === 'RequirementClarify' ? `clarify-round-${active.attempt}`
    : active.sliceId ? `${active.stage}-${active.sliceId}-attempt-${active.attempt}` : `${active.stage}-attempt-${active.attempt}`;
  const digest = createHash('sha256').update(`${state.workflowId}\0${token}`).digest('hex');
  const leasePath = path.join(project, '.auto-development/workflow-dispatches', `${digest}.json`);
  if (!fs.existsSync(leasePath)) return null;
  const lease = JSON.parse(fs.readFileSync(leasePath, 'utf8'));
  if (lease.workflowId !== state.workflowId || lease.stage !== active.stage || lease.attempt !== active.attempt
      || lease.generation !== active.executionGeneration || lease.agent !== active.agent || lease.dispatchToken !== token
      || !['launching', 'running', 'result_ready', 'awaiting_resume'].includes(lease.status)) return null;
  return {host, workflowId: state.workflowId, stage: active.stage, attempt: active.attempt,
    generation: active.executionGeneration, ...(active.sliceId ? {sliceId: active.sliceId} : {}),
    agentType: active.agent, boundId: lease.agentId ?? null, leaseStatus: lease.status};
}

export function belongsToDispatch(input, context, observed) {
  const identity = input.agent_id ?? input.tool_response?.agent_id ?? input.tool_response?.agentId;
  if (context.boundId) return identity === context.boundId;
  if (context.leaseStatus !== 'launching') return false;
  if (input.hook_event_name === 'SubagentStart')
    return input.agent_type === context.agentType && typeof identity === 'string' && identity.length > 0;
  // Foreground hosts can expose the returned ID only after Stop/PostToolUse.
  // Retain observations for the actual Start identity without binding or
  // otherwise mutating the coordinator's lease from a callback.
  return observed?.host === context.host && observed.active?.identity === identity
    && ['workflowId', 'stage', 'attempt', 'generation', 'sliceId'].every(key => observed.dispatch?.[key] === context[key]);
}
