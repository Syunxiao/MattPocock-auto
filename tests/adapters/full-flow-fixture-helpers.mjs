import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

function replaceTokens(value, variables) {
  if (typeof value === 'string') return value.replace(/\{\{(\w+)\}\}/g, (_, key) => String(variables[key] ?? ''));
  if (Array.isArray(value)) return value.map((item) => replaceTokens(item, variables));
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, replaceTokens(item, variables)]));
  return value;
}

function invokeAdapter(host, target, statePath, dispatch, events) {
  const run = spawnSync(process.execPath, [path.join(root, `adapters/${host}/adapter.mjs`), '--state', statePath], {
    cwd: target,
    input: JSON.stringify(events),
    encoding: 'utf8',
    env: { ...process.env, AUTO_DEVELOPMENT_WORKFLOW_ID: 'fixture-workflow', AUTO_DEVELOPMENT_STAGE: dispatch.stage, AUTO_DEVELOPMENT_ATTEMPT: String(dispatch.attempt), AUTO_DEVELOPMENT_GENERATION: String(dispatch.generation) },
  });
  assert.equal(run.status, 0, run.stderr);
  return JSON.parse(run.stdout);
}

function hostEvents(host, variables) {
  const fixture = JSON.parse(fs.readFileSync(path.join(root, `tests/adapters/fixtures/${host}-full-flow.json`), 'utf8'));
  assert.equal(fixture.version, 1);
  return replaceTokens(fixture.events, variables);
}

function runChecks(target, outName) {
  const profilePath = path.join(target, 'verification-profile.json');
  fs.writeFileSync(profilePath, JSON.stringify({ version: 1, checks: [{ name: 'cli acceptance', program: process.execPath, args: ['src/cli.mjs'] }] }, null, 2));
  const run = spawnSync(process.execPath, [path.join(root, 'workflow/runner/run-checks.mjs'), '--profile', 'verification-profile.json', '--out', outName], {
    cwd: target,
    encoding: 'utf8',
  });
  const report = JSON.parse(fs.readFileSync(path.join(target, outName), 'utf8'));
  assert.equal(report.checks.length, 1);
  return { exitCode: run.status, report };
}

export async function runFullAdapterFlow(host) {
  const target = fs.mkdtempSync(path.join(os.tmpdir(), `${host}-lifecycle-repo-`));
  try {
    const git = spawnSync('git', ['init', '--quiet'], { cwd: target, encoding: 'utf8' });
    assert.equal(git.status, 0, git.stderr);
    fs.mkdirSync(path.join(target, 'src'), { recursive: true });
    fs.mkdirSync(path.join(target, '.auto-development'), { recursive: true });
    fs.writeFileSync(path.join(target, 'src/cli.mjs'), "import fs from 'node:fs'; if (!fs.existsSync('.auto-development/verified')) process.exit(9); console.log('cli verified');\n");

    const statePath = path.join(target, '.auto-development/adapter-state.json');
    const records = [];
    const dispatches = [
      { stage: 'RequirementClarify', attempt: 1, generation: 1, identity: `${host}-clarify` },
      { stage: 'SlicePlanning', attempt: 1, generation: 1, identity: `${host}-plan` },
      { stage: 'SliceExecution', attempt: 1, generation: 1, identity: `${host}-implementation-1` },
    ];
    for (const dispatch of dispatches) {
      const result = dispatch.stage === 'SliceExecution' ? 'verification failed; rework required' : 'completed';
      const output = invokeAdapter(host, target, statePath, dispatch, hostEvents(host, { ...dispatch, event: dispatch.stage, status: 'returned', result }));
      records.push(...output.records);
      assert.equal(output.capability, 'no_close_release_api');
      assert.equal(output.records.filter((record) => record.submissionEligible).length, 1);
    }

    const failed = runChecks(target, '.auto-development/check-failed.json');
    assert.equal(failed.exitCode, 1);
    assert.equal(failed.report.checks[0].status, 'failed');

    // Recovery is gated on the old execution's observed exit.
    const oldIdentity = `${host}-interrupted`;
    const oldLaunch = hostEvents(host, { identity: oldIdentity, event: 'takeover-old', status: 'pending', result: '' })[0];
    let recovery = invokeAdapter(host, target, statePath, { stage: 'SliceExecution', attempt: 2, generation: 2 }, [oldLaunch]);
    assert.equal(recovery.results[0][0].accepted, true);
    const tooEarly = hostEvents(host, { identity: `${host}-takeover-too-early`, event: 'takeover-early', status: 'pending', result: '' })[0];
    recovery = invokeAdapter(host, target, statePath, { stage: 'SliceExecution', attempt: 2, generation: 2 }, [tooEarly]);
    assert.equal(recovery.results[0][0].reason, 'previous_execution_not_exited');
    const stop = host === 'claude'
      ? { hook_event_name: 'SubagentStop', event_id: 'takeover-old-stop', agent_id: oldIdentity }
      : { hook_event_name: 'SubagentStop', event_id: 'takeover-old-stop', agent_id: oldIdentity, last_assistant_message: null };
    recovery = invokeAdapter(host, target, statePath, { stage: 'SliceExecution', attempt: 2, generation: 2 }, [stop]);
    assert.equal(recovery.records.at(-1).phase, 'stop');

    fs.writeFileSync(path.join(target, '.auto-development/verified'), 'ok\n');
    const green = runChecks(target, '.auto-development/check-passed.json');
    assert.equal(green.exitCode, 0);
    assert.equal(green.report.checks[0].status, 'passed');
    const replacement = `${host}-implementation-2`;
    const reworkDispatch = { stage: 'SliceExecution', attempt: 2, generation: 3, identity: replacement };
    const reworkOutput = invokeAdapter(host, target, statePath, reworkDispatch, hostEvents(host, { ...reworkDispatch, event: 'implementation-rework', status: 'passed', result: 'verification passed' }));
    assert.equal(reworkOutput.records.filter((record) => record.submissionEligible).length, 1);
    assert.equal(reworkOutput.records[0].executionId, replacement);
    assert.equal(reworkOutput.records[0].generation, 3);

    const stale = hostEvents(host, { identity: replacement, event: 'late-old-return', status: 'passed', result: 'stale' })[2];
    stale.auto_development_generation = 2;
    const duplicateReturn = hostEvents(host, { identity: replacement, event: 'implementation-rework', status: 'passed', result: 'verification passed' })[2];
    recovery = invokeAdapter(host, target, statePath, { stage: 'SliceExecution', attempt: 2, generation: 3 }, [stale, duplicateReturn]);
    assert.equal(recovery.results[0][0].reason, 'stale_generation');
    assert.equal(recovery.results[1][0].reason, 'duplicate');
    assert.equal(recovery.records.filter((record) => record.submissionEligible).length, 1);

    const reviewDispatch = { stage: 'QualityGate', attempt: 1, generation: 1, identity: `${host}-quality-review` };
    const reviewOutput = invokeAdapter(host, target, statePath, reviewDispatch, hostEvents(host, {
      ...reviewDispatch,
      event: 'quality-review',
      status: 'passed',
      result: 'requirement-review=passed; standards-review=passed',
    }));
    assert.match(JSON.stringify(reviewOutput.records), /requirement-review=passed; standards-review=passed/);
    assert.equal(reviewOutput.records.filter((record) => record.submissionEligible).length, 1);

    // Adapter observations never write coordinator-owned workflow state.
    assert.equal(fs.existsSync(path.join(target, '.auto-development/workflow-state.json')), false);
    assert.equal(fs.existsSync(path.join(target, '.auto-development/.workflow-v4.lock')), false);
    assert.equal(records.filter((record) => record.submissionEligible).length, 3);

    const coordinatorEnv = { ...process.env };
    delete coordinatorEnv.NODE_TEST_CONTEXT;
    const coordinatorFlow = spawnSync(process.env.PYTHON ?? 'python', ['-m', 'unittest', 'tests.core.test_coordinator_cli_lifecycle'], {
      cwd: root,
      encoding: 'utf8',
      env: coordinatorEnv,
    });
    assert.equal(coordinatorFlow.status, 0, coordinatorFlow.stdout + coordinatorFlow.stderr);
  } finally {
    fs.rmSync(target, { recursive: true, force: true });
  }
}
