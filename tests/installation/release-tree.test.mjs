import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

test('clean workflow source has no legacy app, legacy-initializer, or private configuration tree', () => {
  const audit = spawnSync(process.execPath, ['scripts/release-audit.mjs', '--check-source'], {
    cwd: root, encoding: 'utf8', windowsHide: true,
  });
  assert.equal(audit.status, 0, audit.stdout + audit.stderr);
  const report = JSON.parse(audit.stdout);
  assert.equal(report.ok, true);
  assert.ok(report.files.includes('workflow/core/workflow-coordinator.py'));
  assert.ok(report.files.includes('scripts/install.mjs'));
  assert.ok(!report.files.some((file) => file === '.env' || file === '.npmrc' || file === 'mcp.json'));
});

test('a clean target can start the coordinator and run the declared Node and Python checks', (t) => {
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-clean-tree-'));
  t.after(() => fs.rmSync(temporary, { recursive: true, force: true }));
  for (const directory of ['workflow', 'adapters', 'skills', 'examples', 'tests', 'scripts', 'config', 'vendor', '.claude', '.agents', '.codex'])
    fs.cpSync(path.join(root, directory), path.join(temporary, directory), { recursive: true });
  for (const file of ['AGENTS.md', 'CLAUDE.md', 'package.json', 'verification-profile.json'])
    fs.copyFileSync(path.join(root, file), path.join(temporary, file));

  const profile = JSON.parse(fs.readFileSync(path.join(temporary,'verification-profile.json'),'utf8'));
  profile.checks[0].args = ['--test','tests/adapters/claude-adapter.test.mjs','tests/adapters/codex-adapter.test.mjs','tests/adapters/hook-scope.test.mjs'];
  fs.writeFileSync(path.join(temporary,'verification-profile.json'),JSON.stringify(profile));
  const childEnv = {...process.env}; delete childEnv.NODE_TEST_CONTEXT;
  const initialized = spawnSync('python', [
    'workflow/core/workflow-coordinator.py', '--init', 'clean-tree',
    '--plan-dir', '.auto-development/plan-clean-tree', '--json',
  ], { cwd: temporary, env: childEnv, encoding: 'utf8', windowsHide: true });
  assert.equal(initialized.status, 0, initialized.stderr);
  const checked = spawnSync(process.execPath, [
    'workflow/runner/verify.mjs', '--profile', 'verification-profile.json',
    '--out', '.auto-development/clean-tree-verification.json',
  ], { cwd: temporary, env: childEnv, encoding: 'utf8', windowsHide: true });
  assert.equal(checked.status, 0, checked.stdout + checked.stderr);
  const report = JSON.parse(fs.readFileSync(path.join(temporary, '.auto-development/clean-tree-verification.json'), 'utf8'));
  assert.ok(report.checks.every((check) => check.status === 'passed'));
  assert.match(report.checks[0].stdout, /tests [1-9][0-9]*/);
  assert.match(report.checks[1].stderr, /Ran [1-9][0-9]* test/);
});
