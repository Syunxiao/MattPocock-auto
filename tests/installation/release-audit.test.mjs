import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

test('history audit scans blobs after commit and tree payloads', async t => {
  const temporary=fs.mkdtempSync(path.join(os.tmpdir(),'history-parser-'));
  t.after(()=>fs.rmSync(temporary,{recursive:true,force:true}));
  const git=(...args)=>{const result=spawnSync('git',args,{cwd:temporary,encoding:'utf8'});assert.equal(result.status,0,result.stderr);};
  git('init','--quiet');git('config','user.name','Fixture');git('config','user.email','fixture@example.invalid');
  fs.writeFileSync(path.join(temporary,'.env'),'SYNTHETIC_FIXTURE_ONLY=private\n');
  git('add','.env');git('commit','--quiet','-m','fixture private path');
  const {scanHistory}=await import('../../scripts/release-audit.mjs');
  const report=scanHistory(temporary);
  assert.equal(report.available,true);
  assert.ok(report.scannedObjects>=3);
  assert.ok(report.findings.some(item=>item.path==='.env' && item.classification==='private configuration path'));
  assert.ok(!JSON.stringify(report).includes('SYNTHETIC_FIXTURE_ONLY'));
});

test('release audit blocks local credentials and redacts secret-like content', async (t) => {
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-release-redaction-'));
  t.after(() => fs.rmSync(temporary, { recursive: true, force: true }));
  const fakeSecret = ['ghp', '0123456789abcdefghijklmnopqrstuvwx'].join('_');
  fs.writeFileSync(path.join(temporary, 'README.md'), `token = ${fakeSecret}\n`);
  fs.writeFileSync(path.join(temporary, '.env'), 'SAFE_TEST_ONLY=present\n');

  const { auditSource } = await import('../../scripts/release-audit.mjs');
  const report = auditSource(temporary);
  const serialized = JSON.stringify(report);
  assert.equal(report.ok, false);
  assert.match(serialized, /secret-like content/);
  assert.match(serialized, /\.env/);
  assert.ok(!serialized.includes(fakeSecret));
});

test('release audit classifies organization binding files as private configuration', async (t) => {
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-release-binding-'));
  t.after(() => fs.rmSync(temporary, { recursive: true, force: true }));
  const binding = `{"${['ten', 'ant'].join('')}":"synthetic-private-binding"}`;
  fs.writeFileSync(path.join(temporary, 'company-config.json'), `${binding}\n`);
  const { auditSource } = await import('../../scripts/release-audit.mjs');
  const report = auditSource(temporary);
  assert.equal(report.ok, false);
  assert.ok(report.findings.some((item) => item.path === 'company-config.json'
    && item.classification === 'organization-specific configuration'));
  assert.ok(!JSON.stringify(report).includes('synthetic-private-binding'));
});

test('history scan records only path, classification, and commit metadata', (t) => {
  const result = spawnSync(process.execPath, ['scripts/release-audit.mjs', '--check-history'], {
    cwd: root, encoding: 'utf8', windowsHide: true,
  });
  assert.ok(result.status === 0 || result.status === 1, result.stderr);
  const report = JSON.parse(result.stdout);
  assert.equal(result.status, report.ok ? 0 : 1);
  assert.equal(report.history.available, true);
  assert.ok(Number.isInteger(report.history.scannedObjects));
  for (const finding of report.history.findings) {
    assert.equal(typeof finding.path, 'string');
    assert.equal(typeof finding.classification, 'string');
    assert.ok(!Object.keys(finding).some((key) => /value|match|content|secretValue/i.test(key)));
  }
});

test('clean export includes only audited allowlisted files, without Git or runtime state', (t) => {
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-release-export-'));
  t.after(() => fs.rmSync(temporary, { recursive: true, force: true }));
  const output = path.join(temporary, 'distribution');
  const result = spawnSync(process.execPath, ['scripts/release-audit.mjs', '--export', output], {
    cwd: root, encoding: 'utf8', windowsHide: true,
  });
  assert.ok(result.status === 0 || result.status === 1, result.stdout + result.stderr);
  const report = JSON.parse(result.stdout);
  assert.equal(result.status, report.ok ? 0 : 1);
  assert.equal(report.source.ok, true);
  assert.equal(report.exportAudit.ok, true);
  assert.equal(report.exported, true);
  assert.equal(fs.existsSync(path.join(output, '.git')), false);
  assert.equal(fs.existsSync(path.join(output, '.auto-development')), false);
  assert.equal(fs.existsSync(path.join(output, 'LICENSE')), true);
  assert.equal(fs.existsSync(path.join(output, 'THIRD_PARTY_NOTICES.md')), true);
  assert.equal(fs.existsSync(path.join(output, 'package-lock.json')), true);
  assert.ok(report.history && Number.isInteger(report.history.scannedObjects));
  assert.equal(report.ok, report.history.available && report.history.findings.length === 0);
  assert.ok(!JSON.stringify(report).includes('synthetic-private-binding'));

  const installTarget = path.join(temporary, 'installed-target');
  const installed = spawnSync(process.execPath, [
    'scripts/install.mjs', '--target', installTarget, '--host', 'both', '--json',
  ], { cwd: output, encoding: 'utf8', windowsHide: true });
  assert.equal(installed.status, 0, installed.stdout + installed.stderr);
  const doctor = spawnSync(process.execPath, ['scripts/doctor.mjs', '--target', installTarget, '--json'], {
    cwd: output, encoding: 'utf8', windowsHide: true,
  });
  assert.equal(doctor.status, 0, doctor.stdout + doctor.stderr);
  assert.equal(JSON.parse(doctor.stdout).ok, true);
});

test('ignored but tracked environment files block the current source release audit', (t) => {
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'auto-development-release-tracked-'));
  t.after(() => fs.rmSync(temporary, { recursive: true, force: true }));
  fs.cpSync(root, temporary, {
    recursive: true,
    filter: (source) => !source.includes(`${path.sep}.git${path.sep}`)
      && !source.includes(`${path.sep}.auto-development${path.sep}`)
      && !source.includes(`${path.sep}node_modules${path.sep}`),
  });
  const envPath = path.join(temporary, '.env');
  fs.writeFileSync(envPath, 'RELEASE_AUDIT_FIXTURE=private-local-configuration\n');
  spawnSync('git', ['init', '--quiet'], { cwd: temporary, windowsHide: true });
  spawnSync('git', ['add', '-f', '.env'], { cwd: temporary, windowsHide: true });

  const result = spawnSync(process.execPath, ['scripts/release-audit.mjs', '--check-source'], {
    cwd: temporary, encoding: 'utf8', windowsHide: true,
  });
  assert.equal(result.status, 1);
  assert.doesNotMatch(result.stdout + result.stderr, /private-local-configuration/);
  assert.match(result.stdout, /\.env/);
});
