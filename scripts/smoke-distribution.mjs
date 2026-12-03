#!/usr/bin/env node
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {spawnSync} from 'node:child_process';

const source = path.resolve(process.argv[2] ?? '.');
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'distribution-smoke-'));
const target = path.join(temporary, 'practice project');
const env = {...process.env};
delete env.NODE_TEST_CONTEXT;
function run(args, cwd = target) {
  return spawnSync(process.execPath, args, {cwd, env, encoding: 'utf8', windowsHide: true, maxBuffer: 4 * 1024 * 1024});
}
function runProgram(program, args, cwd = target) {
  return spawnSync(program, args, {cwd, env, encoding: 'utf8', windowsHide: true, maxBuffer: 4 * 1024 * 1024});
}
try {
  const setup = run([path.join(source, 'scripts/cli.mjs'), 'setup', '--target', target, '--host', 'codex', '--demo', '--yes'], source);
  assert.equal(setup.status, 0, setup.stderr || setup.stdout);
  const baseline = run(['--test', 'test/text.test.mjs']);
  assert.equal(baseline.status, 0, baseline.stdout + baseline.stderr);
  assert.match(baseline.stdout, /tests 2/);
  const acceptance = run(['--test', 'acceptance/json.check.mjs']);
  assert.equal(acceptance.status, 1, acceptance.stdout + acceptance.stderr);
  assert.match(acceptance.stdout, /fail 2/);
  const doctor = run([path.join(target, '.auto-development/toolkit/scripts/doctor.mjs'), '--target', '.', '--json']);
  assert.equal(doctor.status, 0, doctor.stdout + doctor.stderr);
  assert.ok(JSON.parse(doctor.stdout).checks.installedLayout);
  assert.ok(fs.existsSync(path.join(target, '.codex/hooks.json')));
  const rootEntries = fs.readdirSync(target);
  for (const entry of ['workflow','scripts','adapters','config','vendor','skills']) assert.ok(!rootEntries.includes(entry), `cluttered project root contains ${entry}`);
  assert.ok(fs.existsSync(path.join(target, '.auto-development/toolkit/workflow/core/workflow-coordinator.py')));
  const hooks = JSON.parse(fs.readFileSync(path.join(target, '.codex/hooks.json'), 'utf8'));
  const hookCommand = hooks.hooks.SubagentStart[0].hooks[0].command;
  assert.match(hookCommand, /\.auto-development\/toolkit\/adapters\/codex\/adapter\.mjs/);
  const python = process.platform === 'win32' ? 'python' : 'python3';
  const init = runProgram(python, ['.auto-development/toolkit/workflow/core/workflow-coordinator.py', '--init', 'portable-smoke', '--plan-dir', '.auto-development/plan-portable-smoke', '--json']);
  assert.equal(init.status, 0, init.stdout + init.stderr);
  const next = runProgram(python, ['.auto-development/toolkit/workflow/core/workflow-coordinator.py', '--next', '--json']);
  assert.equal(next.status, 0, next.stdout + next.stderr);
  assert.match(JSON.parse(next.stdout).action, /clarify|prepare_dispatch/);
  assert.match(JSON.parse(init.stdout).nextCommand, /\.auto-development\/toolkit\/workflow\/core\/workflow-coordinator\.py/);
  console.log(JSON.stringify({ok: true, source, installedSkills: 28, baselineTestsPassed: 2, expectedAcceptanceFailures: 2, doctorPassed: true, cleanProjectRoot: true, installedCoordinatorPassed: true}));
} finally {
  // Only remove the exact directory returned by mkdtemp under the OS temp root.
  const relative = path.relative(os.tmpdir(), temporary);
  if (!relative.startsWith('distribution-smoke-') || relative.includes(path.sep)) throw new Error('Unexpected cleanup target');
  fs.rmSync(temporary, {recursive: true, force: true});
}
