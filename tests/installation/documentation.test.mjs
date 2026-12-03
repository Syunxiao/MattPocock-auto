import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const read = (relative) => fs.readFileSync(path.join(repo, relative), 'utf8');
const run = (script, args, cwd = repo) => spawnSync(process.execPath, [script, ...args], { cwd, encoding: 'utf8' });

test('English and Chinese quick starts expose the same executable tool commands', () => {
  const commands = text => [...new Set([...text.matchAll(/^((?:node|python) [^\r\n]+)$/gm)].map(match => match[1].replace(/--lang (?:en|zh)\b/g, '--lang LANGUAGE')))].sort();
  const english=commands(read('README.md')),chinese=commands(read('README.zh-CN.md'));
  assert.ok((read('README.zh-CN.md').match(/[\u3400-\u9fff]/g) ?? []).length > 100, 'Chinese documentation must contain real Unicode text');
  assert.ok(english.length > 10);
  assert.deepEqual(english,chinese);
  for(const file of ['docs/commands.md','CONTRIBUTING.md','THIRD_PARTY_NOTICES.md','vendor/mattpocock-skills/LICENSE']) assert.ok(fs.existsSync(path.join(repo,file)));
});

test('documented install, verification-profile and doctor commands run in a clean target', () => {
  const parent = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-docs-'));
  const target = path.join(parent, 'project');
  fs.mkdirSync(target);
  fs.writeFileSync(path.join(target, 'AGENTS.md'), '# Project instructions\n');
  fs.writeFileSync(path.join(target, 'CLAUDE.md'), '# Claude instructions\n');
  try {
    const preview = run('scripts/install.mjs', ['--target', target, '--host', 'both', '--preview', '--json']);
    assert.equal(preview.status, 0, preview.stderr);
    assert.equal(fs.existsSync(path.join(target, '.auto-development/install.json')), false);

    const install = run('scripts/install.mjs', ['--target', target, '--host', 'both', '--json']);
    assert.equal(install.status, 0, install.stderr);
    assert.ok(fs.existsSync(path.join(target, '.agents/skills/auto-development/SKILL.md')));
    assert.ok(fs.existsSync(path.join(target, '.claude/skills/auto-development/SKILL.md')));
    assert.match(fs.readFileSync(path.join(target, 'AGENTS.md'), 'utf8'), /auto-development:start/);

    fs.writeFileSync(path.join(target, 'verification-profile.json'), `${JSON.stringify({
      version: 1,
      checks: [{ id: 'docs-smoke', name: 'Documented smoke check', program: process.execPath, args: ['-e', 'process.exit(0)'] }],
    }, null, 2)}\n`);
    const verification = run('.auto-development/toolkit/workflow/runner/verify.mjs', ['--profile', 'verification-profile.json', '--out', '.auto-development/verification/docs-smoke.json'], target);
    assert.equal(verification.status, 0, verification.stderr || verification.stdout);
    assert.equal(JSON.parse(fs.readFileSync(path.join(target, '.auto-development/verification/docs-smoke.json'), 'utf8')).checks[0].status, 'passed');

    const filesBeforeDoctor = fs.readdirSync(target, { recursive: true }).sort();
    const doctor = run('scripts/doctor.mjs', ['--target', target, '--json']);
    assert.notEqual(doctor.error?.code, 'ENOENT', doctor.error?.message);
    const doctorReport = JSON.parse(doctor.stdout);
    assert.equal(doctorReport.readOnly, true);
    assert.deepEqual(fs.readdirSync(target, { recursive: true }).sort(), filesBeforeDoctor);

    const uninstall = run('scripts/install.mjs', ['--target', target, '--host', 'both', '--uninstall', '--json']);
    assert.equal(uninstall.status, 0, uninstall.stderr);
    assert.equal(fs.existsSync(path.join(target, '.auto-development/install.json')), false);
    assert.equal(fs.existsSync(path.join(target, 'verification-profile.json')), true);
  } finally {
    fs.rmSync(parent, { recursive: true, force: true });
  }
});
