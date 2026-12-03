#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
if (args.length !== 2 || args[0] !== '--export') {
  console.error('Usage: node scripts/package-portable.mjs --export <new-directory-outside-source>');
  process.exit(2);
}
const destination = path.resolve(args[1]);
if (destination === root || destination.startsWith(`${root}${path.sep}`) || fs.existsSync(destination)) {
  console.error('Export destination must be a new directory outside the source tree.');
  process.exit(2);
}

const files = new Set([
  '.gitignore', 'AGENTS.md', 'CLAUDE.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
  'README.md', 'README.zh-CN.md', 'package.json',
  'docs/commands.md', 'docs/host-smoke-matrix.md', 'docs/quickstart.md', 'docs/quickstart.zh-CN.md',
  'scripts/setup.mjs', 'scripts/install.mjs', 'scripts/doctor.mjs', 'scripts/cli.mjs',
  'scripts/check-skills.mjs', 'scripts/sync-upstream.mjs', 'scripts/migrate-runtime.mjs',
]);
const directories = ['adapters', 'config', 'skills', 'vendor', 'workflow', 'examples/quickstart'];
function visit(relative) {
  const full = path.join(root, relative);
  const info = fs.lstatSync(full);
  if (info.isSymbolicLink()) throw new Error(`Portable package does not allow symlinks: ${relative}`);
  if (info.isFile()) { files.add(relative.replaceAll('\\', '/')); return; }
  if (!info.isDirectory()) throw new Error(`Unsupported package entry: ${relative}`);
  for (const entry of fs.readdirSync(full, {withFileTypes:true}).sort((a,b)=>a.name.localeCompare(b.name))) {
    if (['__pycache__','node_modules','.DS_Store'].includes(entry.name) || entry.name.endsWith('.pyc')) continue;
    visit(path.join(relative, entry.name));
  }
}
for (const directory of directories) visit(directory);
for (const relative of files) if (!fs.existsSync(path.join(root, relative))) throw new Error(`Portable package source is missing: ${relative}`);

fs.mkdirSync(destination, {recursive:true});
try {
  for (const relative of [...files].sort()) {
    const source = path.join(root, ...relative.split('/'));
    const target = path.join(destination, ...relative.split('/'));
    fs.mkdirSync(path.dirname(target), {recursive:true});
    fs.copyFileSync(source, target, fs.constants.COPYFILE_EXCL);
  }
  const forbidden = ['.github', '.git', 'tests', 'node_modules', '.auto-development', 'coverage', 'test-results'];
  const problems = forbidden.filter(item => fs.existsSync(path.join(destination,item)));
  for (const required of ['scripts/cli.mjs','scripts/install.mjs','workflow/core/workflow-coordinator.py','config/skills-registry.json','vendor/mattpocock-skills/LICENSE','examples/quickstart/verification-profile.json'])
    if (!fs.existsSync(path.join(destination,required))) problems.push(`missing:${required}`);
  if (problems.length) throw new Error(`Portable package validation failed: ${problems.join(', ')}`);
  console.log(JSON.stringify({ok:true,destination,fileCount:files.size,excludedDeveloperTrees:forbidden},null,2));
} catch (error) {
  fs.rmSync(destination,{recursive:true,force:true});
  throw error;
}
