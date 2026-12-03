#!/usr/bin/env node

import { createHash } from 'node:crypto';
import { existsSync, lstatSync, mkdirSync, readFileSync, readlinkSync, readdirSync, realpathSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';

const IGNORED = new Set(['.git', '.auto-development', 'node_modules', 'artifacts', 'verification-evidence']);
const hash = (value) => createHash('sha256').update(value).digest('hex');
function redact(value) {
  let output = String(value ?? '');
  for (const secret of Object.values(process.env)) if (secret && secret.length >= 8) output = output.split(secret).join('[REDACTED]');
  return output.replace(/\b(?:sk|rk)-[A-Za-z0-9_-]{12,}\b/gi, '[REDACTED]')
    .replace(/\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{16,}/gi, '[REDACTED]')
    .replace(/((?:password|secret|token|api[_-]?key)\s*[:=]\s*)[^\s,;]+/gi, '$1[REDACTED]');
}
function parseArgs(argv) {
  const result = { only: [] };
  for (let i = 0; i < argv.length; i++) {
    const key = argv[i];
    if (key === '--only') { if (!argv[i + 1]) throw new Error('--only requires a check id'); result.only.push(argv[++i]); continue; }
    if (!['--profile', '--out'].includes(key) || !argv[i + 1]) throw new Error(`Unexpected or incomplete argument: ${key}`);
    result[key.slice(2)] = argv[++i];
  }
  if (!result.profile || !result.out) throw new Error('Usage: node workflow/runner/verify.mjs --profile <json> --out <json> [--only <check-id>]');
  return result;
}
function projectPath(root, relative, label) {
  if (typeof relative !== 'string' || !relative || path.isAbsolute(relative) || relative.split(/[\\/]/).includes('..')) throw new Error(`${label} must be a project-relative path: ${relative}`);
  const target = path.resolve(root, relative);
  if (!target.startsWith(root + path.sep)) throw new Error(`${label} escapes project root: ${relative}`);
  return target;
}
function validate(profile) {
  if (!profile || profile.version !== 1 || !Array.isArray(profile.checks) || (profile.checks.length === 0 && !(Array.isArray(profile.requiredCoverage) && profile.requiredCoverage.length > 0))) throw new Error('Profile must contain checks or explicit requiredCoverage so missing evidence can be reported.');
  if (profile.requiredCoverage !== undefined && (!Array.isArray(profile.requiredCoverage) || !profile.requiredCoverage.every((x) => typeof x === 'string' && x))) throw new Error('requiredCoverage must be an array of nonempty strings.');
  const ids = new Set();
  for (const c of profile.checks) {
    if (!c || typeof c.id !== 'string' || !c.id || ids.has(c.id) || typeof c.name !== 'string' || !c.name || typeof c.program !== 'string' || !c.program || !Array.isArray(c.args) || !c.args.every((x) => typeof x === 'string')) throw new Error('Each check requires a unique id, name, program and string args array.');
    ids.add(c.id);
    if (c.required !== undefined && typeof c.required !== 'boolean') throw new Error(`${c.id}.required must be boolean.`);
    for (const key of ['inputs', 'covers']) if (c[key] !== undefined && (!Array.isArray(c[key]) || !c[key].every((x) => typeof x === 'string' && x))) throw new Error(`${c.id}.${key} must be an array of nonempty strings.`);
    if (c.timeoutMs !== undefined && (!Number.isInteger(c.timeoutMs) || c.timeoutMs < 1)) throw new Error(`${c.id}.timeoutMs must be a positive integer.`);
  }
}
function snapshot(root, dir = root, result = {}) {
  for (const name of readdirSync(dir).sort()) {
    if (['__pycache__', 'coverage', 'test-results', '.next'].includes(name)) continue;
    if (dir === root && IGNORED.has(name)) continue;
    const full = path.join(dir, name);
    const rel = path.relative(root, full).replaceAll('\\', '/');
    let st;
    try { st = lstatSync(full); } catch { continue; }
    if (st.isSymbolicLink()) { result[rel] = { kind: 'symlink', sha256: hash(readlinkSync(full)) }; continue; }
    if (st.isDirectory()) snapshot(root, full, result);
    else if (st.isFile()) result[rel] = { kind: 'file', sha256: hash(readFileSync(full)) };
  }
  return result;
}
function run(root, check) {
  const startedAt = new Date().toISOString();
  const inputs = (check.inputs ?? []).map((relative) => ({ path: relative, file: projectPath(root, relative, 'input') }));
  const missing = inputs.filter(({ file }) => !existsSync(file));
  if (missing.length) return { id: check.id, name: check.name, program: check.program, args: check.args.map(redact), command: [redact(check.program), ...check.args.map(redact)], startedAt, finishedAt: new Date().toISOString(), status: check.required === false ? 'not_applicable' : 'unavailable', reason: 'missing_input', missingInputs: missing.map((x) => x.path), exitCode: null, stdout: '', stderr: '', covered: [] };
  const inputHashes = inputs.map(({ path: rel, file }) => ({ path: rel, sha256: hash(readFileSync(file)) }));
  const proc = spawnSync(check.program, check.args, { cwd: root, encoding: 'utf8', timeout: check.timeoutMs ?? 120000, maxBuffer: 8 * 1024 * 1024, windowsHide: true, env: process.env });
  const code = Number.isInteger(proc.status) ? proc.status : null;
  const unavailable = proc.error && ['ENOENT', 'EACCES', 'ENOEXEC'].includes(proc.error.code);
  const stdout = redact(proc.stdout);
  const stderr = redact(proc.stderr || proc.error?.message);
  return { id: check.id, name: check.name, program: check.program, args: check.args.map(redact), command: [redact(check.program), ...check.args.map(redact)], startedAt, finishedAt: new Date().toISOString(), status: unavailable ? 'unavailable' : code === 0 ? 'passed' : 'failed', reason: proc.error ? (unavailable ? 'program_unavailable' : proc.error.code ?? 'spawn_error') : code === null ? 'terminated_or_timed_out' : undefined, exitCode: code, signal: proc.signal ?? null, stdout, stderr, stdoutSha256: hash(Buffer.from(stdout)), stderrSha256: hash(Buffer.from(stderr)), inputHashes, covered: code === 0 ? (check.covers ?? []) : [] };
}
function main() {
  const root = realpathSync(process.cwd());
  const args = parseArgs(process.argv.slice(2));
  const profilePath = projectPath(root, args.profile, 'profile');
  const outputPath = projectPath(root, args.out, 'output');
  const profileBytes = readFileSync(profilePath);
  const profile = JSON.parse(profileBytes.toString('utf8'));
  validate(profile);
  const selected = args.only.length ? new Set(args.only) : null;
  if (selected && [...selected].some((id) => !profile.checks.some((check) => check.id === id))) throw new Error(`Unknown check id in --only selection: ${[...selected].find((id) => !profile.checks.some((c) => c.id === id))}`);
  const before = snapshot(root);
  const startedAt = new Date().toISOString();
  const checks = profile.checks.filter((check) => !selected || selected.has(check.id)).map((check) => run(root, check));
  const passedCoverage = new Set(checks.filter((c) => c.status === 'passed').flatMap((c) => c.covered));
  const coverage = (profile.requiredCoverage ?? []).map((id) => ({ id, status: passedCoverage.has(id) ? 'passed' : 'missing' }));
  const after = snapshot(root);
  const report = { version: 1, executionState: 'completed', startedAt, finishedAt: new Date().toISOString(), profile: { path: args.profile, sha256: hash(profileBytes) }, selectedChecks: checks.map((c) => c.id), checks, requiredCoverage: coverage, sourceSnapshot: { before, after, beforeSha256: hash(JSON.stringify(before)), afterSha256: hash(JSON.stringify(after)), unchanged: JSON.stringify(before) === JSON.stringify(after) } };
  const bytes = Buffer.from(`${JSON.stringify(report, null, 2)}\n`, 'utf8');
  mkdirSync(path.dirname(outputPath), { recursive: true });
  writeFileSync(outputPath, bytes, { flag: 'wx' });
  const ok = checks.every((c) => c.status === 'passed' || c.status === 'not_applicable') && coverage.every((c) => c.status === 'passed');
  process.stdout.write(`${JSON.stringify({ ok, evidence: path.relative(root, outputPath).replaceAll('\\', '/'), sha256: hash(bytes), checks: checks.map(({ id, status, exitCode, reason }) => ({ id, status, exitCode, reason })), requiredCoverage: coverage })}\n`);
  return ok ? 0 : 1;
}
try { process.exitCode = main(); } catch (error) { process.stderr.write(`${redact(error?.stack ?? error)}\n`); process.exitCode = 2; }
