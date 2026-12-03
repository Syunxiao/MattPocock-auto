import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

test('Claude adapter binds actual identities and ignores duplicate, stale, and out-of-order stop events', () => {
  const fixture = JSON.parse(fs.readFileSync(path.join(root, 'tests/adapters/fixtures/claude-events.json'), 'utf8'));
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'claude-adapter-'));
  const stateFile = path.join(temp, 'state.json');
  const run = spawnSync(process.execPath, ['adapters/claude/adapter.mjs', '--state', stateFile], {
    cwd: root,
    input: JSON.stringify(fixture),
    encoding: 'utf8',
    env: { ...process.env, AUTO_DEVELOPMENT_WORKFLOW_ID: 'fixture-workflow', AUTO_DEVELOPMENT_STAGE: 'SliceExecution', AUTO_DEVELOPMENT_ATTEMPT: '1', AUTO_DEVELOPMENT_GENERATION: '3' },
  });
  assert.equal(run.status, 0, run.stderr);
  const output = JSON.parse(run.stdout);
  assert.equal(output.host, 'claude');
  assert.deepEqual(output.records.map((item) => [item.executionId, item.phase]), [
    ['claude-agent-17', 'launch'], ['claude-agent-17', 'running'], ['claude-agent-17', 'return'], ['claude-agent-17', 'stop'],
  ]);
  assert.equal(output.records.filter((item) => item.submissionEligible).length, 1);
  assert.equal(output.results[4][0].reason, 'duplicate');
  assert.equal(output.results[5][0].reason, 'unknown_or_stale_execution');
  assert.equal(output.results[6][0].reason, 'stale_execution_already_stopped');
  assert.deepEqual(JSON.parse(fs.readFileSync(stateFile, 'utf8')).dispatch, { workflowId: 'fixture-workflow', stage: 'SliceExecution', attempt: 1, generation: 3 });
  fs.rmSync(temp, { recursive: true, force: true });
});

test('Claude hook without an execution identity fails closed', () => {
  const fixture = [{ hook_event_name: 'SubagentStart', event_id: 'missing-id' }];
  const run = spawnSync(process.execPath, ['adapters/claude/adapter.mjs'], {
    cwd: root,
    input: JSON.stringify(fixture),
    encoding: 'utf8',
    env: { ...process.env, AUTO_DEVELOPMENT_WORKFLOW_ID: 'fixture-workflow', AUTO_DEVELOPMENT_STAGE: 'SliceExecution', AUTO_DEVELOPMENT_ATTEMPT: '1', AUTO_DEVELOPMENT_GENERATION: '3' },
  });
  assert.equal(run.status, 0, run.stderr);
  assert.equal(JSON.parse(run.stdout).results[0][0].reason, 'missing_identity');
});
