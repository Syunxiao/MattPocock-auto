#!/usr/bin/env node

import { copyFileSync, existsSync, lstatSync, mkdirSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { generatedEntries } from '../adapters/generate.mjs';

const ROOT_FILES = new Set([
  '.editorconfig', '.gitattributes', '.gitignore', 'AGENTS.md', 'CLAUDE.md',
  'README.md', 'README.zh-CN.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
  'CONTRIBUTING.md', 'package.json', 'package-lock.json', 'verification-profile.json',
]);
const ROOT_DIRS = new Set([
  '.agents', '.claude', '.codex', '.github', 'adapters', 'docs', 'examples',
  'scripts', 'skills', 'tests', 'workflow', 'config', 'vendor', '.claude-plugin',
]);
const HOST_FILES = new Set([
  '.agents/skills/auto-development/SKILL.md',
  '.claude/skills/auto-development/SKILL.md',
  '.claude/agents/development-implementer.md',
  '.codex/agents/development-implementer.toml',
  '.github/workflows/ci.yml',
  '.github/workflows/release.yml',
]);
const OMIT_DIRS = new Set(['.git', '.auto-development', 'node_modules', '__pycache__', 'coverage', 'test-results']);
const FORBIDDEN_DEPENDENCIES = /^(?:next|react|react-dom|@prisma|prisma|mongodb|playwright|@playwright|vitest|@vitest|tailwindcss|@tailwindcss|axios|skill-mcp|swagger-ui|next-swagger)/i;
const SECRET_PATTERNS = [
  /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g,
  /\bgithub_pat_[A-Za-z0-9_]{20,}\b/g,
  /\bAKIA[A-Z0-9]{16}\b/g,
  /-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----/g,
  /\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)\s*[:=]\s*["']?[A-Za-z0-9/+_=-]{20,}/gi,
];
const PRIVATE_NAMES = /(^|\/)(?:\.env(?:\.(?!example$)[^/]*)?|\.npmrc|mcp\.json|settings(?:\.local)?\.json|config\.toml|credentials(?:\.json)?|secrets?\.(?:json|ya?ml|toml))$/i;
const ORGANIZATION_CONFIG = /(^|\/)(?:company|tenant|organization)(?:[-_.](?:config|settings|profile))?\.(?:json|ya?ml|toml)$/i;
const ORGANIZATION_BINDING = /\b(?:company|tenant|organization)[_-]?(?:id|name|domain|slug)\b\s*[:=]\s*["'][^"']{3,}["']/i;
const DEFAULT_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function walk(root, dir = root, result = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
    if (OMIT_DIRS.has(entry.name)) continue;
    const full = path.join(dir, entry.name);
    const relative = path.relative(root, full).replaceAll('\\', '/');
    const info = lstatSync(full);
    if (info.isSymbolicLink()) result.push({ path: relative, kind: 'symlink' });
    else if (info.isDirectory()) walk(root, full, result);
    else if (info.isFile()) result.push({ path: relative, kind: 'file' });
  }
  return result;
}

function hasSecret(text) {
  return SECRET_PATTERNS.some((pattern) => {
    pattern.lastIndex = 0;
    return pattern.test(text);
  });
}

export function scanHistory(root) {
  const listing = spawnSync('git', ['rev-list', '--objects', '--all'], {
    cwd: root, encoding: 'utf8', windowsHide: true, maxBuffer: 32 * 1024 * 1024,
  });
  if (listing.error || listing.status !== 0) return { available: false, scannedObjects: 0, findings: [] };
  const objects = [];
  for (const line of listing.stdout.split(/\r?\n/)) {
    if (!line) continue;
    const match = /^([a-f0-9]{40,64})(?: (.*))?$/.exec(line);
    if (match) objects.push({ oid: match[1], file: match[2] || '(unmapped history object)' });
  }
  if (!objects.length) return { available: true, scannedObjects: 0, findings: [] };
  const batch = spawnSync('git', ['cat-file', '--batch'], {
    cwd: root, input: `${objects.map((item) => item.oid).join('\n')}\n`,
    windowsHide: true, maxBuffer: 512 * 1024 * 1024,
  });
  if (batch.error || batch.status !== 0) return { available: false, scannedObjects: 0, findings: [] };
  const findings = [];
  let offset = 0;
  let index = 0;
  while (offset < batch.stdout.length && index < objects.length) {
    const lineEnd = batch.stdout.indexOf(10, offset);
    if (lineEnd < 0) break;
    const header = batch.stdout.toString('ascii', offset, lineEnd).split(' ');
    offset = lineEnd + 1;
    const size = Number(header[2]);
    if (!Number.isFinite(size) || size < 0 || offset + size >= batch.stdout.length) return {available:false,scannedObjects:index,findings};
    if (header[1] === 'blob') {
      const content = batch.stdout.subarray(offset, offset + size);
      const file = objects[index].file;
      const text = content.includes(0) ? '' : content.toString('utf8');
      const classification = PRIVATE_NAMES.test(file) ? 'private configuration path'
        : ORGANIZATION_CONFIG.test(file) || ORGANIZATION_BINDING.test(text) ? 'organization-specific configuration'
          : text && hasSecret(text) ? 'secret-like content' : null;
      if (classification) {
        const history = spawnSync('git', ['log', '--all', '--find-object', objects[index].oid, '--format=%H', '-n', '1'], {
          cwd: root, encoding: 'utf8', windowsHide: true, maxBuffer: 1024 * 1024,
        });
        const commit = history.status === 0 ? history.stdout.trim().split(/\r?\n/)[0] : '';
        findings.push({ path: file, classification, ...(commit ? { commit } : {}) });
      }
    }
    // Commit and tree objects also have a payload; skipping their bytes is
    // necessary before the next header, even though only blobs are scanned.
    offset += size + 1;
    index += 1;
  }
  if (index !== objects.length) return {available:false,scannedObjects:index,findings};
  const unique = [...new Map(findings.map((item) => [`${item.path}\0${item.classification}\0${item.commit ?? ''}`, item])).values()];
  return { available: true, scannedObjects: objects.length, findings: unique };
}

export function auditSource(root = DEFAULT_ROOT) {
  const problems = [];
  const findings = [];
  const files = walk(root);
  let generated = new Set();
  if (existsSync(path.join(root, 'config/skills-registry.json'))) {
    try { generated = new Set(generatedEntries(root).keys()); } catch (error) { problems.push(`Skill catalog invalid: ${error.message}`); }
  }
  for (const entry of files) {
    const [first, ...rest] = entry.path.split('/');
    if (entry.kind === 'symlink') problems.push(`symlink is not distributable: ${entry.path}`);
    if (PRIVATE_NAMES.test(entry.path)) {
      findings.push({ path: entry.path, classification: 'private configuration path' });
      problems.push(`local or private configuration is not distributable: ${entry.path}`);
    }
    if (entry.kind === 'file') {
      const content = readFileSync(path.join(root, ...entry.path.split('/')));
      const text = content.includes(0) ? '' : content.toString('utf8');
      if (/(?:\b(?:az|qa)[-_]|\.(?:a[z])(?:\/|\b))/i.test(text))
        problems.push(`retired project prefix in distributable text: ${entry.path}`);
      if (ORGANIZATION_CONFIG.test(entry.path) || ORGANIZATION_BINDING.test(text)) {
        findings.push({ path: entry.path, classification: 'organization-specific configuration' });
        problems.push(`organization-specific configuration is not distributable: ${entry.path}`);
      }
      if (text && hasSecret(text)) {
        findings.push({ path: entry.path, classification: 'secret-like content' });
        problems.push(`secret-like content is not distributable: ${entry.path}`);
      }
    }
    if (/(?:^|\/)(?:az|qa)[-_]/i.test(entry.path)) problems.push(`Retired command prefix: ${entry.path}`);
    if (rest.length === 0) {
      if (!ROOT_FILES.has(first) && !ROOT_DIRS.has(first)) problems.push(`undeclared root entry: ${entry.path}`);
    } else if (first.startsWith('.')) {
      if (!generated.has(entry.path) && !HOST_FILES.has(entry.path)) problems.push(`undeclared host file: ${entry.path}`);
    } else if (!ROOT_DIRS.has(first)) problems.push(`undeclared path: ${entry.path}`);
    if (entry.path === '.claude/hooks' || entry.path.startsWith('.claude/hooks/'))
      problems.push(`legacy host hooks must be generated from adapters: ${entry.path}`);

  }

  const required = ['LICENSE', 'THIRD_PARTY_NOTICES.md', 'package.json', 'package-lock.json'];
  for (const file of required) if (!files.some((entry) => entry.path === file)) problems.push(`required release file is missing: ${file}`);
  const license = files.some((entry) => entry.path === 'LICENSE') ? readFileSync(path.join(root, 'LICENSE'), 'utf8') : '';
  if (!/^MIT License\r?\n/.test(license) || !license.includes('Permission is hereby granted'))
    problems.push('root license must contain the complete MIT grant');
  const notices = files.some((entry) => entry.path === 'THIRD_PARTY_NOTICES.md') ? readFileSync(path.join(root, 'THIRD_PARTY_NOTICES.md'), 'utf8') : '';
  if (!notices.includes('fe3b143d813e0d9f0b22531e4e4c5f239745d643') || !notices.includes('MIT') || !notices.includes('Matt Pocock'))
    problems.push('third-party notice must record the pinned upstream, license, and copyright attribution');

  const manifestPath = path.join(root, 'package.json');
  try {
    const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
    const dependencies = { ...(manifest.dependencies ?? {}), ...(manifest.devDependencies ?? {}) };
    for (const name of Object.keys(dependencies)) {
      if (FORBIDDEN_DEPENDENCIES.test(name)) problems.push(`application dependency remains: ${name}`);
    }
  } catch {
    problems.push('package.json is unreadable');
  }
  return {
    ok: problems.length === 0,
    files: files.filter((item) => item.kind === 'file').map((item) => item.path),
    findings,
    problems,
  };
}

function exportClean(root, output) {
  const source = auditSource(root);
  const history = scanHistory(root);
  if (!source.ok) return {
    ok: false, source, history, exported: false, exportAudit: null,
    problems: ['current source failed the release audit'],
  };
  const destination = path.resolve(output);
  const sourceRoot = path.resolve(root);
  if (destination === sourceRoot || destination.startsWith(`${sourceRoot}${path.sep}`)) {
    return { ok: false, source, history, exported: false, exportAudit: null, problems: ['export destination must be outside the source tree'] };
  }
  if (existsSync(destination)) return { ok: false, source, history, exported: false, exportAudit: null, problems: ['export destination must not already exist'] };
  mkdirSync(destination, { recursive: true });
  try {
    for (const relative of source.files) {
      const from = path.join(sourceRoot, ...relative.split('/'));
      const to = path.join(destination, ...relative.split('/'));
      mkdirSync(path.dirname(to), { recursive: true });
      copyFileSync(from, to);
    }
    const exportAudit = auditSource(destination);
    if (!exportAudit.ok) throw new Error('clean export did not pass its independent audit');
    const historyClean = history.available && history.findings.length === 0;
    return {
      ok: historyClean, source, history, exportAudit, exported: true, output: destination,
      problems: historyClean ? [] : ['history scan findings block release eligibility; the clean export is prepared without Git history'],
    };
  } catch (error) {
    rmSync(destination, { recursive: true, force: true });
    return { ok: false, source, history, exported: false, exportAudit: null, problems: [error.message] };
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [, , action, target] = process.argv;
  let report;
  if (action === '--check-source' && process.argv.length === 3) report = auditSource();
  else if (action === '--check-history' && process.argv.length === 3) {
    const history = scanHistory(DEFAULT_ROOT);
    report = {
      ok: history.available && history.findings.length === 0,
      history,
      problems: history.available ? (history.findings.length ? ['history scan findings block release eligibility'] : [])
        : ['Git history was unavailable for scanning'],
    };
  }
  else if (action === '--check-release' && process.argv.length === 3) {
    const source = auditSource(DEFAULT_ROOT);
    const history = scanHistory(DEFAULT_ROOT);
    const historyClean = history.available && history.findings.length === 0;
    report = {
      ok: source.ok && historyClean,
      source,
      history,
      problems: [...source.problems, ...(historyClean ? [] : ['history scan findings or unavailable history block release eligibility'])],
    };
  }
  else if (action === '--export' && target && process.argv.length === 4) report = exportClean(DEFAULT_ROOT, target);
  else {
    process.stderr.write('Usage: node scripts/release-audit.mjs --check-source | --check-history | --check-release | --export <outside-directory>\n');
    process.exitCode = 2;
  }
  if (report) {
    process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    process.exitCode = report.ok ? 0 : 1;
  }
}
