#!/usr/bin/env node
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { catalog, experts, expertContent, hostMetadata, walkFiles } from '../adapters/catalog.mjs';

const SOURCE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const VERSION = '0.2.0-preview.3';
const MANIFEST = '.auto-development/install.json';
const TOOLKIT = '.auto-development/toolkit';
const HOSTS = ['claude', 'codex'];
const DOCS = {
  claude: { path: 'CLAUDE.md', source: 'CLAUDE.md' },
  codex: { path: 'AGENTS.md', source: 'AGENTS.md' },
};

function parseArgs(argv) {
  const args = { target: '.', host: 'both', preset: 'full', preview: false, uninstall: false, json: false };
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === '--target') args.target = argv[++i];
    else if (token === '--host') args.host = argv[++i];
    else if (token === '--preset') args.preset = argv[++i];
    else if (token === '--preview') args.preview = true;
    else if (token === '--uninstall') args.uninstall = true;
    else if (token === '--update') args.update = true;
    else if (token === '--json') args.json = true;
    else if (token === '--help' || token === '-h') args.help = true;
    else throw new Error(`Unknown argument: ${token}`);
  }
  if (!['full', 'standard'].includes(args.preset)) throw new Error('--preset must be full or standard.');
  if (args.host !== 'both' && !HOSTS.includes(args.host)) throw new Error('--host must be claude, codex, or both.');
  if (args.update && args.uninstall) throw new Error('--update and --uninstall cannot be combined.');
  if (typeof args.target !== 'string' || !args.target.trim()) throw new Error('--target requires a directory.');
  return args;
}

function selectedHosts(host) {
  return host === 'both' ? [...HOSTS] : [host];
}

function sha256(content) {
  return crypto.createHash('sha256').update(content).digest('hex');
}

function sourceFiles(relativePath) {
  const source = path.join(SOURCE_ROOT, relativePath);
  const stat = fs.lstatSync(source);
  if (stat.isSymbolicLink()) throw new Error(`Source symlinks are not supported: ${relativePath}`);
  if (stat.isFile()) return [relativePath];
  if (!stat.isDirectory()) throw new Error(`Unsupported source entry: ${relativePath}`);
  return fs.readdirSync(source, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name)).flatMap(entry => {
    if (entry.name === '__pycache__' || entry.name === 'node_modules' || entry.name === '.DS_Store' || entry.name.endsWith('.pyc')) return [];
    const child = `${relativePath}/${entry.name}`;
    if (entry.isSymbolicLink()) throw new Error(`Source symlinks are not supported: ${child}`);
    return entry.isDirectory() ? sourceFiles(child) : entry.isFile() ? [child] : [];
  });
}

function installedPath(relativePath) {
  return `${TOOLKIT}/${relativePath}`;
}

function installedText(source, content, destination = '') {
  const sourceLabel = typeof source === 'string' ? source : '';
  const bytes = Buffer.isBuffer(content) ? content : fs.readFileSync(path.join(SOURCE_ROOT, source));
  if (/\.(?:png|jpe?g|gif|woff2?|pdf|zip)$/i.test(sourceLabel) || bytes.includes(0)) return bytes;
  let text = bytes.toString('utf8');
  if (sourceLabel === 'skills/auto-development/SKILL.md' || sourceLabel.startsWith('workflow/') || ['AGENTS.md','CLAUDE.md','adapters/README.md'].includes(sourceLabel) || /\.agents\/agents\/.*\.md$|\.claude\/agents\/.*\.md$|\.codex\/agents\/.*\.toml$/.test(destination)) {
    text = text.replace(/(?<![./\w-])(?:workflow|scripts|adapters|config|vendor|skills)\//g, `${TOOLKIT}/$&`);
  }
  if (sourceLabel === 'adapters/claude/hooks.fragment.json' || sourceLabel === 'adapters/codex/hooks.json') {
    text = text.replaceAll('adapters/', `${TOOLKIT}/adapters/`);
  }
  return Buffer.from(text);
}

function managedSourceFiles(hosts, preset) {
  const selected = catalog(SOURCE_ROOT, preset);
  const files = new Map();
  for (const directory of ['workflow', 'skills', 'adapters', 'config', 'vendor'])
    for (const file of sourceFiles(directory)) files.set(installedPath(file), file);
  for (const file of ['setup.mjs', 'install.mjs', 'doctor.mjs', 'cli.mjs', 'check-skills.mjs', 'sync-upstream.mjs', 'migrate-runtime.mjs'])
    files.set(installedPath(`scripts/${file}`), `scripts/${file}`);
  for (const file of sourceFiles('examples/quickstart')) files.set(installedPath(file), file);
  for (const skill of selected) for (const host of hosts) {
    const hostDirectory = host === 'claude' ? '.claude/skills' : '.agents/skills';
    for (const source of walkFiles(SOURCE_ROOT, skill.source))
      files.set(`${hostDirectory}/${skill.name}/${source.slice(skill.source.length + 1)}`, source);
    const metadata = hostMetadata(SOURCE_ROOT, skill);
    if (metadata) files.set(`${hostDirectory}/${skill.name}/agents/openai.yaml`, metadata);
  }
  for (const host of hosts) {
    for (const name of Object.keys(experts)) {
      const relative = host === 'claude' ? `.claude/agents/${name}.md` : `.codex/agents/${name}.toml`;
      files.set(relative, Buffer.from(expertContent(SOURCE_ROOT, name, host)));
    }
    files.set(host === 'claude' ? '.claude/auto-development-hooks.fragment.json' : '.codex/auto-development-hooks.json',
      host === 'claude' ? 'adapters/claude/hooks.fragment.json' : 'adapters/codex/hooks.json');
  }
  return [...files].sort(([left], [right]) => left.localeCompare(right));
}

function targetPath(root, relativePath) {
  const destination = path.resolve(root, relativePath);
  const relative = path.relative(root, destination);
  if (!relative || relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) {
    throw new Error(`Managed path escapes the target: ${relativePath}`);
  }
  return destination;
}

function assertNoSymlinkComponents(root, destination) {
  const relative = path.relative(root, destination);
  let cursor = root;
  for (const segment of relative.split(path.sep)) {
    cursor = path.join(cursor, segment);
    try {
      if (fs.lstatSync(cursor).isSymbolicLink()) throw new Error(`Refusing to follow symlink inside target: ${path.relative(root, cursor)}`);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
}

function verifyTargetRoot(target) {
  if (fs.existsSync(target) && fs.lstatSync(target).isSymbolicLink()) throw new Error('Target directory cannot be a symlink.');
  if (fs.existsSync(target) && !fs.statSync(target).isDirectory()) throw new Error('Target must be a directory.');
}

function readManifest(root) {
  const manifestPath = targetPath(root, MANIFEST);
  assertNoSymlinkComponents(root, manifestPath);
  if (!fs.existsSync(manifestPath)) return null;
  let manifest;
  try { manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8')); }
  catch { throw new Error('Installation manifest is invalid JSON.'); }
  if (manifest.formatVersion !== 1 || typeof manifest.files !== 'object' || !manifest.files) {
    throw new Error('Installation manifest has an unsupported format or invalid ownership map.');
  }
  return manifest;
}

function readFileIfPresent(file) {
  return fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : null;
}

function templateBlock(host) {
  const source = fs.readFileSync(path.join(SOURCE_ROOT, DOCS[host].source), 'utf8');
  const start = '<!-- auto-development:start -->';
  const end = '<!-- auto-development:end -->';
  const startAt = source.indexOf(start);
  const endAt = source.indexOf(end);
  if (startAt < 0 || endAt < startAt || source.indexOf(start, startAt + start.length) !== -1) {
    throw new Error(`Shared ${DOCS[host].source} template has invalid managed markers.`);
  }
  return installedText(DOCS[host].source, Buffer.from(source.slice(startAt, endAt + end.length))).toString('utf8');
}

function mergeDoc(existing, block, relativePath) {
  const start = '<!-- auto-development:start -->';
  const end = '<!-- auto-development:end -->';
  const starts = existing.split(start).length - 1;
  const ends = existing.split(end).length - 1;
  if (starts !== ends || starts > 1) throw new Error(`${relativePath} has conflicting or unbalanced auto-development managed markers.`);
  if (starts === 1) {
    const startAt = existing.indexOf(start);
    const endAt = existing.indexOf(end, startAt + start.length);
    if (endAt < 0) throw new Error(`${relativePath} has an unclosed auto-development managed block.`);
    return { content: existing.slice(0, startAt) + block + existing.slice(endAt + end.length), separator: null };
  }
  const separator = existing.length === 0 ? '' : existing.endsWith('\n\n') ? '' : existing.endsWith('\n') ? '\n' : '\n\n';
  return { content: `${existing}${separator}${block}\n`, separator };
}

function mergeClaudeSettings(existing, fragment, relativePath) {
  let settings;
  try { settings = existing ? JSON.parse(existing) : {}; }
  catch { throw new Error(`${relativePath} is invalid JSON; no files were changed.`); }
  if (!settings || typeof settings !== 'object' || Array.isArray(settings)) throw new Error(`${relativePath} must contain a JSON object.`);
  const hooks = settings.hooks ?? {};
  if (!hooks || typeof hooks !== 'object' || Array.isArray(hooks)) throw new Error(`${relativePath} has an invalid hooks object.`);
  const addedHooks = [];
  for (const [event, groups] of Object.entries(fragment.hooks ?? {})) {
    if (hooks[event] !== undefined && !Array.isArray(hooks[event])) throw new Error(`${relativePath} hooks.${event} must be an array.`);
    const current = hooks[event] ?? [];
    for (const group of groups) {
      const existingCommands = new Set(current.filter(item => (item.matcher ?? null) === (group.matcher ?? null)).flatMap(item => (item.hooks ?? []).map(hook => hook.command)));
      const additions = group.hooks.filter(hook => !existingCommands.has(hook.command));
      if (additions.length) {
        current.push({ ...group, hooks: additions });
        for (const hook of additions) {
          existingCommands.add(hook.command);
          addedHooks.push({event,matcher:group.matcher ?? null,command:hook.command});
        }
      }
    }
    if (current.length) hooks[event] = current;
  }
  settings.hooks = hooks;
  return { content: `${JSON.stringify(settings, null, 2)}\n`, addedHooks };
}

function removeClaudeHooks(existing, relativePath, ownedHooks) {
  if (existing === null) return null;
  let settings;
  try { settings = JSON.parse(existing); }
  catch { throw new Error(`${relativePath} is invalid JSON; refusing to remove hooks.`); }
  for (const [event, groups] of Object.entries(settings.hooks ?? {})) {
    settings.hooks[event] = groups.flatMap(group => {
      const hookList = Array.isArray(group.hooks) ? group.hooks : [];
      const remainder = hookList.filter(hook => !ownedHooks.some(owned => owned.event === event && owned.matcher === (group.matcher ?? null) && owned.command === hook.command));
      if (remainder.length === hookList.length) return [group];
      if (remainder.length === 0 && Object.keys(group).every(key => key === 'hooks' || key === 'matcher')) return [];
      return [{ ...group, hooks: remainder }];
    });
    if (settings.hooks[event].length === 0) delete settings.hooks[event];
  }
  if (Object.keys(settings.hooks ?? {}).length === 0) delete settings.hooks;
  return `${JSON.stringify(settings, null, 2)}\n`;
}

function atomicWrite(file, content) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const temp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`);
  try {
    fs.writeFileSync(temp, content, { encoding: 'utf8', flag: 'wx' });
    fs.renameSync(temp, file);
  } finally {
    try { fs.unlinkSync(temp); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
}

function pruneEmptyParents(root, directory) {
  let cursor = directory;
  while (cursor !== root && cursor.startsWith(root + path.sep)) {
    try {
      if (fs.readdirSync(cursor).length) break;
      fs.rmdirSync(cursor);
      cursor = path.dirname(cursor);
    } catch (error) {
      if (error.code === 'ENOENT') { cursor = path.dirname(cursor); continue; }
      if (error.code === 'ENOTEMPTY' || error.code === 'EEXIST') break;
      throw error;
    }
  }
}

function planInstall(root, hosts, manifest, preset) {
  const actions = [];
  const ownership = { ...(manifest?.files ?? {}) };
  const managed = managedSourceFiles(hosts, preset);
  const newPaths = new Set(managed.map(([relative]) => relative));
  for (const [relativePath, sourcePath] of managed) {
    const content = installedText(sourcePath, sourcePath, relativePath);
    const destination = targetPath(root, relativePath);
    assertNoSymlinkComponents(root, destination);
    const expectedHash = sha256(content);
    const previous = ownership[relativePath];
    let created = Boolean(previous?.created);
    if (fs.existsSync(destination)) {
      const actualHash = sha256(fs.readFileSync(destination));
      if (!previous && actualHash !== expectedHash) throw new Error(`Refusing to overwrite unowned file ${relativePath}; move it or merge its changes first.`);
      if (previous && actualHash !== previous.sha256) throw new Error(`Managed file ${relativePath} was modified after install; preserving it and refusing update.`);
      if (!previous) created = false;
    } else {
      created = true;
    }
    ownership[relativePath] = { sha256: expectedHash, created };
    actions.push({ path: relativePath, action: fs.existsSync(destination) && sha256(fs.readFileSync(destination)) === expectedHash ? 'unchanged' : 'write', content, destination });
  }

  // Migrate the previous layout only when the old installer still owns the exact bytes.
  const legacyRoots = ['workflow/', 'skills/', 'adapters/', 'config/', 'vendor/', 'scripts/', 'examples/quickstart/'];
  for (const [relativePath, record] of Object.entries(manifest?.files ?? {})) {
    if (newPaths.has(relativePath) || !legacyRoots.some(prefix => relativePath.startsWith(prefix))) continue;
    const destination = targetPath(root, relativePath);
    assertNoSymlinkComponents(root, destination);
    if (record.created && fs.existsSync(destination) && sha256(fs.readFileSync(destination)) === record.sha256)
      actions.push({ path: relativePath, action: 'remove-legacy-layout', destination });
    delete ownership[relativePath];
  }

  for (const host of hosts) {
    const doc = DOCS[host];
    const file = targetPath(root, doc.path);
    assertNoSymlinkComponents(root, file);
    const current = readFileIfPresent(file) ?? '';
    const merged = mergeDoc(current, templateBlock(host), doc.path);
    actions.push({ path: doc.path, action: merged.content === current ? 'unchanged' : 'merge-managed-block', content: Buffer.from(merged.content), destination: file, kind: 'doc', created: manifest?.docs?.[doc.path]?.created ?? (current === '' && !fs.existsSync(file)), separator: manifest?.docs?.[doc.path]?.separator ?? merged.separator });
  }

  {
    const file = targetPath(root, '.gitignore');
    assertNoSymlinkComponents(root, file);
    const current = readFileIfPresent(file) ?? '';
    const start = '# auto-development:start';
    const end = '# auto-development:end';
    const markerContent = `${start}\n.auto-development/\n${end}`;
    const first = current.indexOf(start);
    const last = current.indexOf(end);
    if ((first < 0) !== (last < 0) || (first >= 0 && (last < first || current.indexOf(start, first + start.length) >= 0)))
      throw new Error('Conflicting runtime ignore markers');
    const separator = current.length && !current.endsWith('\n') ? '\n' : '';
    const content = first < 0 ? `${current}${separator}${markerContent}\n` : `${current.slice(0, first)}${markerContent}${current.slice(last + end.length)}`;
    actions.push({path: '.gitignore', action: content === current ? 'unchanged' : 'merge-runtime-ignore', destination: file,
      content: Buffer.from(content), kind: 'ignore', created: manifest?.docs?.['.gitignore']?.created ?? !fs.existsSync(file),
      separator: manifest?.docs?.['.gitignore']?.separator ?? separator});
  }

  for (const host of hosts) {
    const relativePath = host === 'claude' ? '.claude/settings.json' : '.codex/hooks.json';
    const destination = targetPath(root, relativePath);
    assertNoSymlinkComponents(root, destination);
    const original = readFileIfPresent(destination);
    const source = host === 'claude' ? 'adapters/claude/hooks.fragment.json' : 'adapters/codex/hooks.json';
    const fragment = JSON.parse(installedText(source, source).toString('utf8'));
    const expected = new Set(Object.entries(fragment.hooks ?? {}).flatMap(([event, groups]) => groups.flatMap(group => (group.hooks ?? []).map(hook => JSON.stringify({event, matcher:group.matcher ?? null, command:hook.command, path:relativePath})))));
    const oldOwned = (manifest?.ownedHooks ?? []).filter(hook => (hook.path ?? '.claude/settings.json') === relativePath);
    const staleOwned = oldOwned.filter(hook => !expected.has(JSON.stringify({event:hook.event,matcher:hook.matcher ?? null,command:hook.command,path:relativePath})));
    const current = staleOwned.length && original !== null ? removeClaudeHooks(original, relativePath, staleOwned) : original;
    const merged = mergeClaudeSettings(current, fragment, relativePath);
    actions.push({ path: relativePath, action: merged.content === original ? 'unchanged' : 'merge-hooks', content: Buffer.from(merged.content), destination, kind: 'settings', created: manifest?.createdSettings?.[relativePath] ?? (original === null), addedHooks: merged.addedHooks, removedHooks: staleOwned });
  }

  const nextManifest = {
    formatVersion: 1,
    version: VERSION,
    hosts: { ...(manifest?.hosts ?? {}), ...Object.fromEntries(hosts.map(host => [host, true])) },
    files: ownership,
    preset,
    presets: {...(manifest?.presets ?? {}), ...Object.fromEntries(hosts.map(host => [host, preset]))},
    skills: [...new Set([...(manifest?.skills ?? []), ...catalog(SOURCE_ROOT, preset).map(skill => skill.name)])],
    docs: { ...(manifest?.docs ?? {}) },
    createdSettings: { ...(manifest?.createdSettings ?? {}) },
    ownedHooks: [...(manifest?.ownedHooks ?? [])],
    installedAt: manifest?.installedAt ?? new Date().toISOString(),
    updatedAt: new Date().toISOString(),
  };
  for (const action of actions.filter(action => ['doc', 'ignore'].includes(action.kind))) nextManifest.docs[action.path] = { created: action.created, separator: action.separator };
  for (const action of actions.filter(action => action.kind === 'settings')) {
    nextManifest.createdSettings[action.path] = action.created;
    const removed = new Set(action.removedHooks.map(hook => JSON.stringify({...hook, path:hook.path ?? '.claude/settings.json'})));
    nextManifest.ownedHooks = [...new Map([...nextManifest.ownedHooks.filter(hook => !removed.has(JSON.stringify({...hook, path:hook.path ?? '.claude/settings.json'}))), ...action.addedHooks.map(hook => ({...hook, path: action.path}))].map(owned => [JSON.stringify(owned),owned])).values()];
  }
  const manifestFile = targetPath(root, MANIFEST);
  assertNoSymlinkComponents(root, manifestFile);
  actions.push({ path: MANIFEST, action: 'write-manifest', content: Buffer.from(`${JSON.stringify(nextManifest, null, 2)}\n`), destination: manifestFile, kind: 'manifest' });
  return { actions, manifest: nextManifest };
}

function applyInstallPlan(root, plan) {
  if (!fs.existsSync(root)) fs.mkdirSync(root, { recursive: true });
  for (const action of plan.actions) {
    if (action.action === 'unchanged') continue;
    assertNoSymlinkComponents(root, action.destination);
    if (action.action === 'remove-legacy-layout') {
      try { fs.unlinkSync(action.destination); } catch (error) { if (error.code !== 'ENOENT') throw error; }
      pruneEmptyParents(root, path.dirname(action.destination));
    } else atomicWrite(action.destination, action.content);
  }
}

function planUninstall(root, manifest, hosts) {
  const actions = [];
  const keepHosts = { ...(manifest.hosts ?? {}) };
  for (const host of hosts) delete keepHosts[host];
  const removingAll = Object.keys(keepHosts).length === 0;
  if (removingAll) {
    for (const [relativePath, record] of Object.entries(manifest.files ?? {})) {
      if (!record.created) continue;
      const destination = targetPath(root, relativePath);
      assertNoSymlinkComponents(root, destination);
      if (!fs.existsSync(destination)) continue;
      const actual = sha256(fs.readFileSync(destination));
      if (actual === record.sha256) actions.push({ path: relativePath, action: 'remove', destination });
      else actions.push({ path: relativePath, action: 'preserve-modified', destination });
    }
  } else {
    const remainingHosts = new Set(Object.keys(keepHosts));
    for (const [relativePath, record] of Object.entries(manifest.files ?? {})) {
      const isClaude = relativePath.startsWith('.claude/') || relativePath.startsWith('.claude\\');
      const isCodex = relativePath.startsWith('.agents/') || relativePath.startsWith('.codex/') || relativePath.startsWith('.agents\\') || relativePath.startsWith('.codex\\');
      if ((isClaude && !remainingHosts.has('claude')) || (isCodex && !remainingHosts.has('codex'))) {
        if (!record.created) continue;
        const destination = targetPath(root, relativePath);
        assertNoSymlinkComponents(root, destination);
        if (fs.existsSync(destination) && sha256(fs.readFileSync(destination)) === record.sha256) actions.push({ path: relativePath, action: 'remove', destination });
        else if (fs.existsSync(destination)) actions.push({ path: relativePath, action: 'preserve-modified', destination });
      }
    }
  }

  for (const host of hosts) {
    const doc = DOCS[host];
    const destination = targetPath(root, doc.path);
    assertNoSymlinkComponents(root, destination);
    const existing = readFileIfPresent(destination);
    if (existing === null) continue;
    const start = '<!-- auto-development:start -->';
    const end = '<!-- auto-development:end -->';
    const startAt = existing.indexOf(start);
    const endAt = existing.indexOf(end, startAt + start.length);
    if (startAt < 0 && endAt < 0) continue;
    if (startAt < 0 || endAt < 0 || existing.indexOf(start, startAt + start.length) >= 0 || existing.indexOf(end, endAt + end.length) >= 0) {
      throw new Error(`${doc.path} contains conflicting auto-development markers; refusing uninstall.`);
    }
    let prefix = existing.slice(0, startAt);
    const separator = manifest.docs?.[doc.path]?.separator;
    if (typeof separator === 'string' && separator && prefix.endsWith(separator)) prefix = prefix.slice(0, -separator.length);
    let suffix = existing.slice(endAt + end.length);
    if (suffix === '\n' || suffix === '\r\n') suffix = '';
    const cleaned = `${prefix}${suffix}`;
    if (!cleaned.trim() && manifest.docs?.[doc.path]?.created) actions.push({ path: doc.path, action: 'remove', destination });
    else actions.push({ path: doc.path, action: 'remove-managed-block', destination, content: Buffer.from(cleaned) });
  }

  for (const host of hosts) {
    const relativePath = host === 'claude' ? '.claude/settings.json' : '.codex/hooks.json';
    const destination = targetPath(root, relativePath);
    assertNoSymlinkComponents(root, destination);
    const existing = readFileIfPresent(destination);
    if (existing !== null) {
      const cleaned = removeClaudeHooks(existing, relativePath, (manifest.ownedHooks ?? []).filter(hook => (hook.path ?? '.claude/settings.json') === relativePath));
      if (cleaned !== existing) {
        const created = manifest.createdSettings?.[relativePath] ?? false;
        if (created && JSON.stringify(JSON.parse(cleaned)) === '{}') actions.push({ path: relativePath, action: 'remove', destination });
        else actions.push({ path: relativePath, action: 'remove-managed-hooks', destination, content: Buffer.from(cleaned) });
      }
    }
  }

  if (removingAll) {
    const destination = targetPath(root, '.gitignore');
    assertNoSymlinkComponents(root, destination);
    const current = readFileIfPresent(destination);
    if (current !== null) {
      const start = '# auto-development:start';
      const end = '# auto-development:end';
      const first = current.indexOf(start), last = current.indexOf(end);
      if (first >= 0 && last > first) {
        let prefix = current.slice(0, first);
        const separator = manifest.docs?.['.gitignore']?.separator;
        if (separator && prefix.endsWith(separator)) prefix = prefix.slice(0, -separator.length);
        let suffix = current.slice(last + end.length);
        if (suffix.startsWith('\r\n')) suffix = suffix.slice(2); else if (suffix.startsWith('\n')) suffix = suffix.slice(1);
        const cleaned = prefix + suffix;
        actions.push({path: '.gitignore', action: !cleaned && manifest.docs?.['.gitignore']?.created ? 'remove' : 'remove-managed-block', destination, content: Buffer.from(cleaned)});
      }
    }
  }

  if (removingAll) actions.push({ path: MANIFEST, action: 'remove-manifest', destination: targetPath(root, MANIFEST) });
  else {
    const files = Object.fromEntries(Object.entries(manifest.files).filter(([relative]) => {
      if (!keepHosts.claude && relative.startsWith('.claude/')) return false;
      if (!keepHosts.codex && (relative.startsWith('.agents/') || relative.startsWith('.codex/'))) return false;
      return true;
    }));
    const presets = Object.fromEntries(Object.entries(manifest.presets ?? {}).filter(([host]) => keepHosts[host]));
    const ownedHooks = (manifest.ownedHooks ?? []).filter(hook => keepHosts[(hook.path ?? '.claude/settings.json').startsWith('.claude/') ? 'claude' : 'codex']);
    actions.push({path:MANIFEST,action:'write-manifest',destination:targetPath(root,MANIFEST),content:Buffer.from(`${JSON.stringify({...manifest,hosts:keepHosts,presets,files,ownedHooks,updatedAt:new Date().toISOString()},null,2)}\n`)});
  }
  return actions;
}

function applyUninstallPlan(root, actions) {
  for (const action of actions) {
    assertNoSymlinkComponents(root, action.destination);
    if (action.action === 'remove' || action.action === 'remove-manifest') {
      try { fs.unlinkSync(action.destination); } catch (error) { if (error.code !== 'ENOENT') throw error; }
      pruneEmptyParents(root, path.dirname(action.destination));
    } else if (action.action === 'remove-managed-block' || action.action === 'remove-managed-hooks' || action.action === 'write-manifest') {
      atomicWrite(action.destination, action.content);
    }
  }
}

function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) {
    process.stdout.write('Usage: node scripts/install.mjs --target DIR [--host claude|codex|both] [--preset full|standard] [--preview] [--update|--uninstall] [--json]\n');
    return 0;
  }
  const target = path.resolve(args.target);
  verifyTargetRoot(target);
  const hosts = selectedHosts(args.host);
  const manifest = fs.existsSync(target) ? readManifest(target) : null;
  let actions;
  let operation;
  if (args.uninstall) {
    if (!manifest) throw new Error('No auto-development install manifest found; nothing is owned by this installer.');
    const installedHosts = hosts.filter(host => manifest.hosts?.[host]);
    if (installedHosts.length === 0) throw new Error(`No selected host is installed. Installed hosts: ${Object.keys(manifest.hosts ?? {}).join(', ') || 'none'}.`);
    actions = planUninstall(target, manifest, installedHosts);
    operation = 'uninstall';
  } else {
    const plan = planInstall(target, hosts, manifest, args.preset);
    actions = plan.actions;
    operation = args.preview ? 'preview' : args.update ? 'update' : 'install';
    if (!args.preview) applyInstallPlan(target, plan);
  }
  if (args.uninstall && !args.preview) applyUninstallPlan(target, actions);
  const report = { ok: true, operation, preview: args.preview, target, hosts, preset: args.preset, skillCount: catalog(SOURCE_ROOT, args.preset).length, actions: actions.map(({ path: file, action }) => ({ path: file, action })) };
  process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
  return 0;
}

try {
  process.exitCode = main();
} catch (error) {
  process.stderr.write(`${error.message}\n`);
  process.exitCode = 1;
}
