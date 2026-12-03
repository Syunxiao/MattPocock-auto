import fs from 'node:fs';
import path from 'node:path';
import { applyObservations, createLifecycleState } from './lifecycle.mjs';
import {dispatchContext, belongsToDispatch} from './context.mjs';

export async function runAdapter({ host, normalize }) {
  const args = process.argv.slice(2);
  const stateAt = args.indexOf('--state');
  let statePath = stateAt >= 0 ? args[stateAt + 1] : null;
  const hostHookOutput = args.includes('--host-hook-output');
  const projectAt = args.indexOf('--project');
  const project = path.resolve(projectAt >= 0 ? args[projectAt + 1] : process.env.CLAUDE_PROJECT_DIR ?? process.env.CODEX_PROJECT_DIR ?? process.cwd());
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const payload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  let inputs = Array.isArray(payload) ? payload : [payload];
  const env = process.env;
  const nativeContext = hostHookOutput ? dispatchContext(project, host) : null;
  if (hostHookOutput) {
    statePath ??= path.join(project, '.auto-development/adapter-state', `${host}.json`);
    const observed = nativeContext && fs.existsSync(statePath) ? JSON.parse(fs.readFileSync(statePath, 'utf8')) : null;
    inputs = nativeContext ? inputs.filter(input => belongsToDispatch(input, nativeContext, observed)) : [];
    if (!inputs.length) { process.stdout.write(`${JSON.stringify(host === 'codex' ? {} : {continue:true})}\n`); return; }
  }
  if (!hostHookOutput && (!env.AUTO_DEVELOPMENT_WORKFLOW_ID || !env.AUTO_DEVELOPMENT_STAGE || !Number.isInteger(Number(env.AUTO_DEVELOPMENT_ATTEMPT)) || !Number.isInteger(Number(env.AUTO_DEVELOPMENT_GENERATION)))) {
    throw new Error('AUTO_DEVELOPMENT_WORKFLOW_ID, AUTO_DEVELOPMENT_STAGE, AUTO_DEVELOPMENT_ATTEMPT, and AUTO_DEVELOPMENT_GENERATION must identify the active dispatch');
  }
  const dispatch = nativeContext ? {host, workflowId:nativeContext.workflowId,stage:nativeContext.stage,attempt:nativeContext.attempt,generation:nativeContext.generation,...(nativeContext.sliceId ? {sliceId:nativeContext.sliceId} : {})} : {
    host,
    workflowId: env.AUTO_DEVELOPMENT_WORKFLOW_ID,
    stage: env.AUTO_DEVELOPMENT_STAGE,
    attempt: Number(env.AUTO_DEVELOPMENT_ATTEMPT),
    generation: Number(env.AUTO_DEVELOPMENT_GENERATION),
  };
  const persistedState = statePath && fs.existsSync(statePath)
    ? JSON.parse(fs.readFileSync(statePath, 'utf8'))
    : null;
  const matchesDispatch = persistedState?.host === host
    && persistedState.dispatch?.workflowId === dispatch.workflowId
    && persistedState.dispatch?.stage === dispatch.stage
    && persistedState.dispatch?.attempt === dispatch.attempt
    && persistedState.dispatch?.generation === dispatch.generation;
  const sameSlice = persistedState?.dispatch?.sliceId === dispatch.sliceId;
  const state = matchesDispatch && sameSlice ? persistedState : createLifecycleState(dispatch);
  const results = inputs.map((input) => {
    const observations = normalize(input, dispatch);
    if (observations.length === 0) return { accepted: false, reason: 'unmapped_host_event', records: [] };
    return observations.map((observation) => applyObservations(state, [observation])[0]);
  });
  if (statePath) {
    fs.mkdirSync(path.dirname(path.resolve(statePath)), { recursive: true });
    const temp = `${statePath}.${process.pid}.tmp`;
    fs.writeFileSync(temp, `${JSON.stringify(state, null, 2)}\n`, { flag: 'wx' });
    fs.renameSync(temp, statePath);
  }
  const output = hostHookOutput ? (host === 'codex' ? {} : { continue: true }) : { host, capability: 'no_close_release_api', records: state.lifecycleRecords, results };
  process.stdout.write(`${JSON.stringify(output)}\n`);
}
