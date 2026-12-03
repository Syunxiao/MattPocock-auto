import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import test from 'node:test';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const env = {...process.env};
delete env.NODE_TEST_CONTEXT;
function temporary(t) {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'setup-practice-'));
  t.after(() => fs.rmSync(folder, {recursive: true, force: true}));
  return path.join(folder, 'my project');
}
const setup = (target, args = [], input = '') => spawnSync(process.execPath, [path.join(root, 'scripts/cli.mjs'), 'setup', '--target', target, '--host', 'codex', ...args], {input, encoding: 'utf8', env});

test('setup previews without creating its target, and cancelled/closed input never installs', t => {
  const target = temporary(t);
  const preview = setup(target, ['--demo', '--preview', '--yes']);
  assert.equal(preview.status, 0, preview.stderr);
  assert.match(preview.stdout, /skills: 28/);
  assert.equal(fs.existsSync(target), false);
  const cancelled = setup(target, [], '\nn\n');
  assert.equal(cancelled.status, 0, cancelled.stderr);
  assert.match(cancelled.stdout, /Cancelled/);
  assert.equal(fs.existsSync(target), false);
  const closed = setup(target);
  assert.notEqual(closed.status, 0);
  assert.match(closed.stderr, /Input ended/);
  assert.equal(fs.existsSync(target), false);
});

test('interactive setup installs a usable practice project with honest red acceptance', t => {
  const target = temporary(t);
  const install = setup(target, ['--demo', '--lang', 'zh'], '\ny\n');
  assert.equal(install.status, 0, install.stderr);
  assert.match(install.stdout, /安装完成/);
  assert.ok(fs.existsSync(path.join(target, '.agents/skills/auto-development/SKILL.md')));
  assert.ok(fs.existsSync(path.join(target, '.codex/hooks.json')));
  const invoke = args => spawnSync(process.execPath, args, {cwd: target, encoding: 'utf8', env});
  const text = invoke(['--test', 'test/text.test.mjs']);
  assert.equal(text.status, 0, text.stdout + text.stderr);
  assert.match(text.stdout, /tests 2/);
  const json = invoke(['--test', 'acceptance/json.check.mjs']);
  assert.equal(json.status, 1, json.stdout + json.stderr);
  assert.match(json.stdout, /fail 2/);
  const checked = invoke(['.auto-development/toolkit/workflow/runner/verify.mjs', '--profile', 'verification-profile.json', '--out', '.auto-development/verification/before.json']);
  assert.equal(checked.status, 1, checked.stdout + checked.stderr);
  const evidence = JSON.parse(fs.readFileSync(path.join(target, '.auto-development/verification/before.json'), 'utf8'));
  assert.deepEqual(evidence.checks.map(check => check.status), ['passed', 'failed']);
  assert.equal(fs.existsSync(path.join(target, '.git')), false, 'setup must not create commits or remotes');
});

test('setup rejects missing automation choices and preserves a nonempty demo target', t => {
  const target = temporary(t);
  const incomplete = spawnSync(process.execPath, [path.join(root, 'scripts/setup.mjs'), '--yes'], {encoding: 'utf8'});
  assert.notEqual(incomplete.status, 0);
  assert.match(incomplete.stderr, /requires explicit/);
  fs.mkdirSync(target);
  fs.writeFileSync(path.join(target, 'my-file.txt'), 'keep');
  const refused = setup(target, ['--demo', '--yes']);
  assert.notEqual(refused.status, 0);
  assert.equal(fs.readFileSync(path.join(target, 'my-file.txt'), 'utf8'), 'keep');
  assert.deepEqual(fs.readdirSync(target), ['my-file.txt']);
});

test('Codex native hook merge is repeatable and selective uninstall preserves user hooks', t => {
  const target = temporary(t);
  fs.mkdirSync(path.join(target, '.codex'), {recursive: true});
  const user = {hooks: {Stop: [{hooks: [{type: 'command', command: 'echo user-owned'}]}]}};
  const file = path.join(target, '.codex/hooks.json');
  fs.writeFileSync(file, JSON.stringify(user));
  const invoke = (...args) => spawnSync(process.execPath, [path.join(root, 'scripts/install.mjs'), '--target', target, ...args], {encoding: 'utf8'});
  for (let i = 0; i < 2; i++) assert.equal(invoke('--host', 'both').status, 0);
  let hooks = JSON.parse(fs.readFileSync(file, 'utf8')).hooks;
  assert.equal(hooks.SubagentStart.length, 1);
  assert.deepEqual(hooks.Stop, user.hooks.Stop);
  assert.equal(invoke('--host', 'claude', '--uninstall').status, 0);
  hooks = JSON.parse(fs.readFileSync(file, 'utf8')).hooks;
  assert.equal(hooks.SubagentStart.length, 1);
  assert.equal(invoke('--host', 'codex', '--uninstall').status, 0);
  assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), user);
});
