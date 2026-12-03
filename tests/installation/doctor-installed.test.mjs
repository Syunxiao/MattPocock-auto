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
const run = (script, args) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8' });

test('doctor recognizes a clean project installed by the shipped installer', () => {
  const parent = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-doctor-installed-'));
  const target = path.join(parent, 'project');
  fs.mkdirSync(target);
  try {
    const install = run(installer, ['--target', target, '--host', 'both', '--json']);
    assert.equal(install.status, 0, install.stderr);
    const manifest = JSON.parse(fs.readFileSync(path.join(target, '.auto-development/install.json'), 'utf8'));
    assert.ok(manifest.files && typeof manifest.files === 'object');

    const result = run(doctor, ['--target', target, '--json']);
    const report = JSON.parse(result.stdout);
    assert.equal(result.status, 0, JSON.stringify(report.errors));
    assert.equal(report.ok, true);
    assert.equal(report.checks.sourceLayout, false);
    assert.equal(report.checks.installedLayout, true);
  } finally {
    fs.rmSync(parent, { recursive: true, force: true });
  }
});
