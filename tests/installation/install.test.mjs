import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const installer = path.join(repo, 'scripts/install.mjs');
const doctor = path.join(repo, 'scripts/doctor.mjs');

function tempRepo() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-install-'));
  fs.writeFileSync(path.join(root, 'README.md'), '# User project\n');
  return root;
}

function run(script, args) {
  return spawnSync(process.execPath, [script, ...args], { encoding: 'utf8' });
}

test('preview is read-only and install is repeatable without duplicate hook entries', () => {
  const target = tempRepo();
  const agents = '# Existing instructions\n\nKeep this paragraph.\n';
  const claude = '# Existing Claude instructions\n';
  const settings = { hooks: { UserPromptSubmit: [{ hooks: [{ type: 'command', command: 'echo user-hook' }] }] } };
  fs.writeFileSync(path.join(target, 'AGENTS.md'), agents);
  fs.writeFileSync(path.join(target, 'CLAUDE.md'), claude);
  fs.mkdirSync(path.join(target, '.claude'), { recursive: true });
  fs.writeFileSync(path.join(target, '.claude/settings.json'), `${JSON.stringify(settings, null, 2)}\n`);
  try {
    const preview = run(installer, ['--target', target, '--host', 'both', '--preview', '--json']);
    assert.equal(preview.status, 0, preview.stderr);
    assert.equal(fs.readFileSync(path.join(target, 'AGENTS.md'), 'utf8'), agents);
    assert.equal(fs.readFileSync(path.join(target, 'CLAUDE.md'), 'utf8'), claude);
    assert.equal(fs.existsSync(path.join(target, '.auto-development/install.json')), false);

    const first = run(installer, ['--target', target, '--host', 'both', '--json']);
    assert.equal(first.status, 0, first.stderr);
    const installedAgents = fs.readFileSync(path.join(target, 'AGENTS.md'), 'utf8');
    const installedClaude = fs.readFileSync(path.join(target, 'CLAUDE.md'), 'utf8');
    assert.match(installedAgents, /Keep this paragraph\./);
    assert.match(installedAgents, /auto-development:start/);
    assert.match(installedClaude, /Existing Claude instructions/);
    const installedSettings = JSON.parse(fs.readFileSync(path.join(target, '.claude/settings.json'), 'utf8'));
    assert.equal(installedSettings.hooks.UserPromptSubmit[0].hooks[0].command, 'echo user-hook');
    assert.equal(installedSettings.hooks.SubagentStart.length, 1);
    assert.ok(fs.existsSync(path.join(target, '.agents/skills/auto-development/SKILL.md')));
    assert.ok(fs.existsSync(path.join(target, '.claude/skills/auto-development/SKILL.md')));
    assert.ok(fs.existsSync(path.join(target, '.codex/agents/development-implementer.toml')));

    const second = run(installer, ['--target', target, '--host', 'both', '--json']);
    assert.equal(second.status, 0, second.stderr);
    assert.equal(fs.readFileSync(path.join(target, 'AGENTS.md'), 'utf8'), installedAgents);
    assert.equal(fs.readFileSync(path.join(target, 'CLAUDE.md'), 'utf8'), installedClaude);
    const repeatedSettings = JSON.parse(fs.readFileSync(path.join(target, '.claude/settings.json'), 'utf8'));
    assert.equal(repeatedSettings.hooks.SubagentStart.length, 1);
    assert.ok(fs.existsSync(path.join(target, '.claude/auto-development-hooks.fragment.json')));
    assert.ok(fs.existsSync(path.join(target, '.codex/auto-development-hooks.json')));

    const protectedFile = path.join(target, '.auto-development/toolkit/skills/auto-development/SKILL.md');
    const installedSkill = fs.readFileSync(protectedFile, 'utf8');
    fs.appendFileSync(protectedFile, '\nuser edit\n');
    const rejectedUpdate = run(installer, ['--target', target, '--host', 'both', '--update', '--json']);
    assert.notEqual(rejectedUpdate.status, 0);
    assert.match(fs.readFileSync(protectedFile, 'utf8'), /user edit/);
    fs.writeFileSync(protectedFile, installedSkill);

    const updateSource = path.join(repo, 'workflow/agents/responsibilities.md');
    const originalSource = fs.readFileSync(updateSource, 'utf8');
    try {
      fs.writeFileSync(updateSource, `${originalSource}\n<!-- temporary update fixture -->\n`);
      const update = run(installer, ['--target', target, '--host', 'both', '--update', '--json']);
      assert.equal(update.status, 0, update.stderr);
      assert.match(JSON.parse(update.stdout).operation, /update/);
      assert.match(fs.readFileSync(path.join(target, '.auto-development/toolkit/workflow/agents/responsibilities.md'), 'utf8'), /temporary update fixture/);
    } finally {
      fs.writeFileSync(updateSource, originalSource);
    }

    const managed = path.join(target, '.auto-development/toolkit/skills/auto-development/SKILL.md');
    fs.appendFileSync(managed, '\nuser edit\n');
    const uninstall = run(installer, ['--target', target, '--uninstall', '--json']);
    assert.equal(uninstall.status, 0, uninstall.stderr);
    assert.match(fs.readFileSync(managed, 'utf8'), /user edit/);
    assert.equal(fs.readFileSync(path.join(target, 'AGENTS.md'), 'utf8'), agents);
    assert.equal(fs.readFileSync(path.join(target, 'CLAUDE.md'), 'utf8'), claude);
    assert.equal(fs.existsSync(path.join(target, '.auto-development/install.json')), false);
    assert.equal(JSON.parse(fs.readFileSync(path.join(target, '.claude/settings.json'), 'utf8')).hooks.UserPromptSubmit[0].hooks[0].command, 'echo user-hook');
  } finally {
    fs.rmSync(target, { recursive: true, force: true });
  }
});

test('installer rejects symlink escapes without writing outside the target', () => {
  const target = tempRepo();
  const outside = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-outside-'));
  try {
    fs.mkdirSync(path.join(target, '.auto-development'), {recursive:true});
    fs.symlinkSync(outside, path.join(target, '.auto-development/toolkit'), 'junction');
    const result = run(installer, ['--target', target, '--host', 'both', '--json']);
    assert.notEqual(result.status, 0);
    assert.equal(fs.readdirSync(outside).length, 0);
    assert.equal(fs.existsSync(path.join(target, '.auto-development/install.json')), false);
  } finally {
    fs.rmSync(target, { recursive: true, force: true });
    fs.rmSync(outside, { recursive: true, force: true });
  }
});

test('doctor reports missing files and malformed host config without changing the repository', () => {
  const target = tempRepo();
  try {
    fs.mkdirSync(path.join(target, '.claude'), { recursive: true });
    fs.writeFileSync(path.join(target, '.claude/settings.json'), '{invalid\n');
    const beforeFiles = fs.readdirSync(target, { recursive: true }).sort();
    const beforeConfig = fs.readFileSync(path.join(target, '.claude/settings.json'), 'utf8');
    const beforeMode = fs.statSync(path.join(target, '.claude/settings.json')).mode;
    const result = run(doctor, ['--target', target, '--json']);
    assert.notEqual(result.status, 0);
    const report = JSON.parse(result.stdout);
    assert.equal(report.ok, false);
    assert.ok(report.errors.some(error => /settings/i.test(error)));
    assert.deepEqual(fs.readdirSync(target, { recursive: true }).sort(), beforeFiles);
    assert.equal(fs.readFileSync(path.join(target, '.claude/settings.json'), 'utf8'), beforeConfig);
    assert.equal(fs.statSync(path.join(target, '.claude/settings.json')).mode, beforeMode);
  } finally {
    fs.rmSync(target, { recursive: true, force: true });
  }
});
