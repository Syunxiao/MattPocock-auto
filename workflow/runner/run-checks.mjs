#!/usr/bin/env node

import { createHash } from 'node:crypto';
import { mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';

function redact(value) {
  let output = String(value ?? '');
  for (const secret of Object.values(process.env)) {
    if (secret && secret.length >= 8) output = output.split(secret).join('[REDACTED]');
  }
  return output
    .replace(/\b(?:sk|rk)-[A-Za-z0-9_-]{12,}\b/gi, '[REDACTED]')
    .replace(/\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{16,}/gi, '[REDACTED]')
    .replace(/((?:password|secret|token|api[_-]?key)\s*[:=]\s*)[^\s,;]+/gi, '$1[REDACTED]');
}

function parseArgs(args) {
  const values = {};
  for (let i = 0; i < args.length; i++) {
    if (!['--profile', '--out'].includes(args[i]) || !args[i + 1]) throw new Error(`Unexpected or incomplete argument: ${args[i]}`);
    values[args[i].slice(2)] = args[++i];
  }
  if (!values.profile || !values.out) throw new Error('Usage: node workflow/runner/run-checks.mjs --profile <json> --out <json>');
  return values;
}

function safeProjectPath(root, relative) {
  if (typeof relative !== 'string' || !relative || path.isAbsolute(relative) || relative.split(/[\\/]/).includes('..')) {
    throw new Error(`Expected a project-relative path: ${relative}`);
  }
  const target = path.resolve(root, relative);
  if (!target.startsWith(root + path.sep)) throw new Error(`Path escapes project root: ${relative}`);
  return target;
}

function main() {
  const root = realpathSync(process.cwd());
  const args = parseArgs(process.argv.slice(2));
  const profilePath = safeProjectPath(root, args.profile);
  const outputPath = safeProjectPath(root, args.out);
  const profile = JSON.parse(readFileSync(profilePath, 'utf8'));
  if (profile.version !== 1 || !Array.isArray(profile.checks)) throw new Error('Profile must contain version: 1 and a checks array.');

  const checks = profile.checks.map((check) => {
    if (!check || typeof check.name !== 'string' || !check.name || typeof check.program !== 'string' || !check.program || !Array.isArray(check.args) || !check.args.every((item) => typeof item === 'string')) {
      throw new Error('Each check requires name, program, and a string args array.');
    }
    const startedAt = new Date().toISOString();
    const result = spawnSync(check.program, check.args, {
      cwd: root,
      encoding: 'utf8',
      timeout: Number.isInteger(check.timeoutMs) ? check.timeoutMs : 120000,
      maxBuffer: 8 * 1024 * 1024,
      windowsHide: true,
      env: process.env,
    });
    const exitCode = Number.isInteger(result.status) ? result.status : 1;
    return {
      name: check.name,
      program: check.program,
      args: check.args.map(redact),
      startedAt,
      finishedAt: new Date().toISOString(),
      exitCode,
      status: result.error ? 'error' : exitCode === 0 ? 'passed' : 'failed',
      error: result.error ? redact(result.error.message) : undefined,
      stdout: redact(result.stdout),
      stderr: redact(result.stderr),
    };
  });

  const report = { version: 1, executionState: 'completed', startedAt: checks[0]?.startedAt ?? new Date().toISOString(), finishedAt: new Date().toISOString(), checks };
  const bytes = Buffer.from(`${JSON.stringify(report, null, 2)}\n`, 'utf8');
  mkdirSync(path.dirname(outputPath), { recursive: true });
  writeFileSync(outputPath, bytes, { flag: 'wx' });
  process.stdout.write(`${JSON.stringify({ ok: checks.every((check) => check.status === 'passed'), evidence: path.relative(root, outputPath).replaceAll('\\', '/'), sha256: createHash('sha256').update(bytes).digest('hex'), checks: checks.map(({ name, status, exitCode }) => ({ name, status, exitCode })) })}\n`);
  return checks.every((check) => check.status === 'passed') ? 0 : 1;
}

try {
  process.exitCode = main();
} catch (error) {
  process.stderr.write(`${redact(error?.stack ?? error)}\n`);
  process.exitCode = 2;
}
