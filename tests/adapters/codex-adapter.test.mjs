import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

test('Codex adapter maps stop return separately, fences generation, and deduplicates callbacks', () => {
  const fixture = JSON.parse(fs.readFileSync(path.join(root, 'tests/adapters/fixtures/codex-events.json'), 'utf8'));
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'codex-adapter-'));
  const stateFile = path.join(temp, 'state.json');
  const run = spawnSync(process.execPath, ['adapters/codex/adapter.mjs', '--state', stateFile], {
    cwd: root,
    input: JSON.stringify(fixture),
    encoding: 'utf8',
    env: { ...process.env, AUTO_DEVELOPMENT_WORKFLOW_ID: 'fixture-workflow', AUTO_DEVELOPMENT_STAGE: 'SliceExecution', AUTO_DEVELOPMENT_ATTEMPT: '2', AUTO_DEVELOPMENT_GENERATION: '4' },
  });
  assert.equal(run.status, 0, run.stderr);
  const output = JSON.parse(run.stdout);
  assert.equal(output.host, 'codex');
  assert.deepEqual(output.records.map((item) => [item.executionId, item.phase]), [
    ['codex-agent-9', 'launch'], ['codex-agent-9', 'running'], ['codex-agent-9', 'return'], ['codex-agent-9', 'stop'],
  ]);
  assert.equal(output.records[2].submissionEligible, true);
  assert.equal(output.records[3].submissionEligible, false);
  assert.equal(output.results[2][1].records[0].phase, 'stop');
  assert.equal(output.results[3][0].reason, 'duplicate');
  assert.equal(output.results[4][0].reason, 'stale_generation');
  fs.rmSync(temp, { recursive: true, force: true });
});

test('Codex stop without assistant result confirms exit but does not submit', () => {
  const fixture = [
    { hook_event_name: 'SubagentStart', event_id: 's1', agent_id: 'id-1', agent_type: 'development-implementer' },
    { hook_event_name: 'SubagentStop', event_id: 's2', agent_id: 'id-1', agent_type: 'development-implementer', last_assistant_message: null },
  ];
  const run = spawnSync(process.execPath, ['adapters/codex/adapter.mjs'], {
    cwd: root,
    input: JSON.stringify(fixture),
    encoding: 'utf8',
    env: { ...process.env, AUTO_DEVELOPMENT_WORKFLOW_ID: 'fixture-workflow', AUTO_DEVELOPMENT_STAGE: 'SliceExecution', AUTO_DEVELOPMENT_ATTEMPT: '1', AUTO_DEVELOPMENT_GENERATION: '1' },
  });
  assert.equal(run.status, 0, run.stderr);
  assert.deepEqual(JSON.parse(run.stdout).records.map((item) => item.phase), ['launch', 'stop']);
});

test('Codex adapter starts a fresh state for the next dispatch generation', () => {
  const fixture = JSON.parse(fs.readFileSync(path.join(root, 'tests/adapters/fixtures/codex-events.json'), 'utf8'));
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'codex-next-dispatch-'));
  const stateFile = path.join(temp, 'state.json');
  const invoke = (generation, input) => spawnSync(process.execPath, ['adapters/codex/adapter.mjs', '--state', stateFile], {
    cwd: root,
    input: JSON.stringify(input),
    encoding: 'utf8',
    env: { ...process.env, AUTO_DEVELOPMENT_WORKFLOW_ID: 'fixture-workflow', AUTO_DEVELOPMENT_STAGE: 'SliceExecution', AUTO_DEVELOPMENT_ATTEMPT: '1', AUTO_DEVELOPMENT_GENERATION: String(generation) },
  });
  const first = invoke(3, [fixture[0]]);
  assert.equal(first.status, 0, first.stderr);
  assert.equal(JSON.parse(first.stdout).records[0].generation, 3);

  const second = invoke(4, [{ ...fixture[0], event_id: 'x-start-generation-4', agent_id: 'codex-agent-10' }]);
  assert.equal(second.status, 0, second.stderr);
  const output = JSON.parse(second.stdout);
  assert.deepEqual(output.records.map((record) => [record.generation, record.executionId, record.phase]), [
    [4, 'codex-agent-10', 'launch'],
  ]);
  assert.equal(JSON.parse(fs.readFileSync(stateFile, 'utf8')).dispatch.generation, 4);
  fs.rmSync(temp, { recursive: true, force: true });
});
