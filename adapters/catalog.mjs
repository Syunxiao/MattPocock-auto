import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
export function catalog(sourceRoot = root, preset = 'full') {
  if (!['full', 'standard'].includes(preset)) throw new Error('preset must be full or standard');
  const registry = JSON.parse(fs.readFileSync(path.join(sourceRoot, 'config/skills-registry.json'), 'utf8'));
  if (registry.version !== 1 || !Array.isArray(registry.skills)) throw new Error('Invalid skill registry');
  const names = new Set();
  for (const skill of registry.skills) {
    if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(skill.name) || names.has(skill.name)) throw new Error(`Duplicate or invalid skill name: ${skill.name}`);
    names.add(skill.name);
    const source = path.resolve(sourceRoot, skill.source);
    if (!source.startsWith(`${path.resolve(sourceRoot)}${path.sep}`) || !fs.existsSync(path.join(source, 'SKILL.md'))) throw new Error(`Invalid skill source: ${skill.source}`);
  }
  return registry.skills.filter(skill => preset === 'full' || ['engineering', 'productivity', 'automation'].includes(skill.category));
}

export const experts = {
  'requirements-analyst': 'requirements.md',
  'development-planner': 'planning.md',
  'development-implementer': 'implementation.md',
  'development-reviewer': 'review.md',
};

export function hostMetadata(sourceRoot, skill) {
  if (fs.existsSync(path.join(sourceRoot, skill.source, 'agents/openai.yaml'))) return null;
  // Preserve the pinned source unchanged; supply missing native policy only in
  // generated host bundles (the experimental upstream entry has no UI file).
  return Buffer.from(`interface:\n  display_name: ${JSON.stringify(skill.name)}\n  short_description: "Experimental upstream skill with explicit invocation"\n${skill.invocation === 'user' ? 'policy:\n  allow_implicit_invocation: false\n' : ''}`);
}

export function expertContent(sourceRoot, name, host) {
  const instructions = fs.readFileSync(path.join(sourceRoot, 'workflow/agents', experts[name]), 'utf8').replaceAll('\r\n', '\n').trim();
  const description = `Execute the authorized ${name} dispatch in the auto-development workflow.`;
  if (host === 'claude') return `---\nname: ${name}\ndescription: ${description}\n---\n\n${instructions}\n`;
  return `name = ${JSON.stringify(name)}\ndescription = ${JSON.stringify(description)}\ndeveloper_instructions = ${JSON.stringify(instructions)}\n`;
}

export function walkFiles(sourceRoot, relative) {
  const absolute = path.join(sourceRoot, relative);
  const stat = fs.lstatSync(absolute);
  if (stat.isSymbolicLink()) throw new Error(`Source symlink is not allowed: ${relative}`);
  if (stat.isFile()) return [relative.replaceAll('\\', '/')];
  return fs.readdirSync(absolute).sort().flatMap(name => {
    if (['__pycache__', 'node_modules', '.DS_Store'].includes(name) || name.endsWith('.pyc')) return [];
    return walkFiles(sourceRoot, `${relative}/${name}`);
  });
}
