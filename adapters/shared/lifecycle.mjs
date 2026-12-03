import { createHash } from 'node:crypto';

const phases = new Set(['launch', 'running', 'return', 'stop']);

export function createLifecycleState({ host, workflowId, stage, attempt, generation, sliceId }) {
  if (!host || !workflowId || !stage || !Number.isInteger(attempt) || !Number.isInteger(generation)) {
    throw new Error('workflowId, stage, integer attempt/generation and host are required');
  }
  return { version: 1, host, dispatch: { workflowId, stage, attempt, generation, ...(sliceId ? {sliceId} : {}) }, active: null, events: {}, terminalIdentities: {}, lifecycleRecords: [], returnSubmitted: false };
}

export function applyObservation(state, observation) {
  const { event, phase, identity, generation = state.dispatch.generation, details = {} } = observation;
  if (!phases.has(phase)) throw new Error(`unsupported lifecycle phase: ${phase}`);
  if (!identity) return { accepted: false, reason: 'missing_identity', records: [] };
  if (generation !== state.dispatch.generation) return { accepted: false, reason: 'stale_generation', records: [] };

  const id = String(identity);
  const dedupeKey = event?.id || createHash('sha256').update(JSON.stringify([state.host, generation, id, phase, details])).digest('hex');
  if (state.events[dedupeKey]) return { accepted: false, reason: 'duplicate', records: [] };

  if (phase === 'launch') {
    if (state.terminalIdentities[id]) return { accepted: false, reason: 'stale_execution_already_stopped', records: [] };
    if (state.active && state.active.identity !== id && !state.active.exited) {
      return { accepted: false, reason: 'previous_execution_not_exited', records: [] };
    }
    if (state.active?.identity === id) return { accepted: false, reason: 'duplicate_identity', records: [] };
    state.active = { identity: id, exited: false, returned: false };
  } else if (!state.active || state.active.identity !== id || (state.active.exited && phase !== 'return')) {
    if (phase === 'stop') {
      state.terminalIdentities[id] = true;
      state.events[dedupeKey] = true;
    }
    return { accepted: false, reason: 'unknown_or_stale_execution', records: [] };
  }

  if (phase === 'return') {
    if (state.active.returned || state.returnSubmitted) return { accepted: false, reason: 'return_already_submitted', records: [] };
    state.active.returned = true;
    state.returnSubmitted = true;
  }
  if (phase === 'stop') {
    state.active.exited = true;
    state.terminalIdentities[id] = true;
  }
  state.events[dedupeKey] = true;

  const record = {
      protocolVersion: 1,
      host: state.host,
      workflowId: state.dispatch.workflowId,
      stage: state.dispatch.stage,
      attempt: state.dispatch.attempt,
      generation,
      executionId: id,
      eventId: event?.id ?? dedupeKey,
      phase,
      observedAt: event?.timestamp ?? null,
      details,
      submissionEligible: phase === 'return',
    };
  state.lifecycleRecords.push(record);
  return {
    accepted: true,
    reason: null,
    records: [record],
  };
}

export function applyObservations(state, observations) {
  return observations.map((observation) => applyObservation(state, observation));
}
