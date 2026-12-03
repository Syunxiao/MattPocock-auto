#!/usr/bin/env node
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { catalog, experts } from '../adapters/catalog.mjs';

function parseArgs(argv) {
  const args = { target: '.' };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--target') { args.target = argv[++i]; if (!args.target) throw new Error('--target requires a directory'); }
    else if (argv[i] === '--json') continue;
    else if (argv[i] === '--help' || argv[i] === '-h') args.help = true;
    else throw new Error(`Unknown argument: ${argv[i]}`);
  }
  return args;
}
function executableVersion(candidates) {
  for (const command of candidates) {
    // Resolve the npm cmd shim in normal Windows PATH order, rather than
    // accidentally reporting a later IDE-bundled exe. Only fixed probes use cmd.
    const result = process.platform === 'win32' && ['claude','codex'].includes(command)
      ? spawnSync('cmd.exe', ['/d','/c',`${command} --version`], {encoding:'utf8',timeout:5000,windowsHide:true})
      : spawnSync(command, ['--version'], { encoding: 'utf8', timeout: 5000, windowsHide: true });
    if (result.status === 0) return {command, version: `${result.stdout}${result.stderr}`.trim().split(/\r?\n/, 1)[0]};
  }
  return null;
}
function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) { console.log('Usage: node scripts/doctor.mjs --target DIR [--json]\nRead-only diagnostics. Node >=20, Python >=3.10 and Git required.'); return 0; }
  const target = path.resolve(args.target), errors = [], warnings = [];
  const readJson = (relative, label) => {
    try { return JSON.parse(fs.readFileSync(path.join(target, relative), 'utf8')); }
    catch { errors.push(`${label} is missing or invalid JSON.`); return null; }
  };
  const python = executableVersion(process.platform === 'win32' ? ['python', 'py', 'python3'] : ['python3', 'python']);
  const git = executableVersion(['git']);
  if (Number(process.versions.node.split('.')[0]) < 20) errors.push('Node.js 20 or newer is required.');
  const match = python?.version.match(/Python\s+(\d+)\.(\d+)/i);
  if (!match || Number(match[1]) < 3 || Number(match[1]) === 3 && Number(match[2]) < 10) errors.push('Python 3.10 or newer is required.');
  if (!git) errors.push('Git was not found on PATH.');
  const manifestPath = '.auto-development/install.json';
  const manifest = fs.existsSync(path.join(target, manifestPath)) ? readJson(manifestPath, 'Installation manifest') : null;
  const installedLayout = Boolean(manifest && manifest.formatVersion === 1 && typeof manifest.files === 'object' && !Array.isArray(manifest.files) && manifest.files && typeof manifest.hosts === 'object');
  if (manifest && !installedLayout) errors.push('Installation manifest ownership format is invalid.');
  const toolkitRoot = installedLayout ? path.join(target, '.auto-development/toolkit') : target;
  const required = ['workflow/core/workflow-coordinator.py','workflow/core/workflow-recovery.py','workflow/runner/verify.mjs','workflow/schemas/workflow-state.schema.json','skills/auto-development/SKILL.md','config/skills-registry.json','vendor/mattpocock-skills/LICENSE'];
  const missingFiles = required.filter(file => !fs.existsSync(path.join(toolkitRoot, file)));
  const sourceLayout = !installedLayout && !missingFiles.length;
  if (missingFiles.length) errors.push(`Required files are missing: ${missingFiles.join(', ')}`);
  const modifiedFiles = [];
  if (installedLayout) for (const [relative, record] of Object.entries(manifest.files)) {
    const absolute = path.resolve(target, relative), inside = path.relative(target, absolute);
    if (!inside || inside.startsWith('..') || path.isAbsolute(inside)) { errors.push(`Manifest path is outside target: ${relative}`); continue; }
    if (!fs.existsSync(absolute)) { errors.push(`Managed file is missing: ${relative}`); continue; }
    const real = fs.realpathSync(absolute), realRelative = path.relative(fs.realpathSync(target), real);
    if (realRelative.startsWith('..') || path.isAbsolute(realRelative)) { errors.push(`Managed path escapes target: ${relative}`); continue; }
    if (createHash('sha256').update(fs.readFileSync(absolute)).digest('hex') !== record.sha256) modifiedFiles.push(relative);
  }
  if (modifiedFiles.length) warnings.push('Some managed files have local edits; updates preserve these files.');
  const hosts = manifest?.hosts ?? {claude: fs.existsSync(path.join(target,'.claude/skills/auto-development/SKILL.md')),codex:fs.existsSync(path.join(target,'.agents/skills/auto-development/SKILL.md'))};
  let hostConfigValid = true;
  for (const [settingsPath, label] of [['.claude/settings.json', 'Claude settings'], ['.codex/hooks.json', 'Codex hooks']]) {
    if (!fs.existsSync(path.join(target, settingsPath))) continue;
    const settings = readJson(settingsPath, label);
    if (!settings || typeof settings !== 'object' || Array.isArray(settings) || (settings.hooks !== undefined && (!settings.hooks || typeof settings.hooks !== 'object' || Array.isArray(settings.hooks)))) { errors.push(`${label}/hooks must be JSON objects.`); hostConfigValid = false; }
  }
  let selected = [];
  try { selected = catalog(toolkitRoot, manifest?.preset ?? 'full'); } catch (error) { errors.push(error.message); }
  for (const host of Object.keys(hosts).filter(host => hosts[host])) {
    for (const name of Object.keys(experts)) {
      const file = host === 'claude' ? `.claude/agents/${name}.md` : `.codex/agents/${name}.toml`;
      if (!fs.existsSync(path.join(target,file))) { errors.push(`${host} specialist is missing: ${name}`); hostConfigValid = false; }
      else if (host === 'codex' && !fs.readFileSync(path.join(target,file),'utf8').includes(`name = "${name}"`)) { errors.push(`Codex specialist TOML has an unexpected name: ${name}`); hostConfigValid = false; }
    }
    for (const skill of catalog(toolkitRoot, manifest?.presets?.[host] ?? manifest?.preset ?? 'full')) {
      const file = `${host === 'claude' ? '.claude' : '.agents'}/skills/${skill.name}/SKILL.md`;
      if (!fs.existsSync(path.join(target,file))) { errors.push(`Skill entry is missing: ${file}`); hostConfigValid = false; }
    }
  }
  if (!fs.existsSync(path.join(target,'verification-profile.json'))) warnings.push('Configure verification-profile.json with this target project\'s real commands before starting automatic development.');
  if (hosts.codex) warnings.push('In Codex, review project trust and use /hooks to trust .codex/hooks.json. Installed files do not establish native lifecycle support.');
  const native = {claude: executableVersion(['claude']), codex: executableVersion(['codex'])};
  const report = {ok:!errors.length,target,readOnly:true,runtime:{node:process.version,python,git},hosts,native,skillCount:selected.length,
    checks:{sourceLayout,installedLayout,toolkitRoot:installedLayout ? '.auto-development/toolkit' : '.',requiredFiles:!missingFiles.length,hostConfigValid},missingFiles,modifiedFiles,warnings,errors};
  console.log(JSON.stringify(report,null,2)); return report.ok ? 0 : 1;
}
try { process.exitCode = main(); } catch (error) { console.error(error.message); process.exitCode = 2; }
