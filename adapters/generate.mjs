import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { catalog, experts, expertContent, hostMetadata, root, walkFiles } from './catalog.mjs';

export function generatedEntries(sourceRoot = root) {
  const entries = new Map();
  for (const skill of catalog(sourceRoot)) {
    for (const hostPath of ['.claude/skills', '.agents/skills']) {
      for (const source of walkFiles(sourceRoot, skill.source)) {
        const suffix = source.slice(skill.source.length + 1);
        entries.set(`${hostPath}/${skill.name}/${suffix}`, fs.readFileSync(path.join(sourceRoot, source)));
      }
      const metadata = hostMetadata(sourceRoot, skill);
      if (metadata) entries.set(`${hostPath}/${skill.name}/agents/openai.yaml`, metadata);
    }
  }
  for (const name of Object.keys(experts)) {
    entries.set(`.claude/agents/${name}.md`, Buffer.from(expertContent(sourceRoot, name, 'claude')));
    entries.set(`.codex/agents/${name}.toml`, Buffer.from(expertContent(sourceRoot, name, 'codex')));
  }
  const definition = {
    name: 'auto-development-skills', version: JSON.parse(fs.readFileSync(path.join(sourceRoot, 'package.json'), 'utf8')).version,
    description: 'The complete pinned Matt Pocock skill library plus auto-development.',
    author: {name:'Auto Development contributors'}, license:'MIT',
    skills: catalog(sourceRoot).map(skill => `./.claude/skills/${skill.name}`),
    agents: Object.keys(experts).map(name => `./.claude/agents/${name}.md`),
  };
  entries.set('.claude-plugin/plugin.json', Buffer.from(`${JSON.stringify(definition,null,2)}\n`));
  entries.set('.claude-plugin/marketplace.json', Buffer.from(`${JSON.stringify({name:'auto-development',description:'Pinned engineering skills and recoverable automatic development.',owner:{name:'Auto Development contributors'},plugins:[{name:definition.name,source:'./',description:definition.description}]},null,2)}\n`));
  return entries;
}

function main() {
  const args = process.argv.slice(2);
  if (args.some(arg => arg !== '--check')) throw new Error('Usage: node adapters/generate.mjs [--check]');
  const check = args.includes('--check');
  const entries = generatedEntries();
  const stale = [];
  for (const [relative, bytes] of entries) {
    const destination = path.join(root, relative);
    if (check) {
      if (!fs.existsSync(destination) || !fs.readFileSync(destination).equals(bytes)) stale.push(relative);
    } else {
      fs.mkdirSync(path.dirname(destination), { recursive: true });
      fs.writeFileSync(destination, bytes);
    }
  }
  for (const directory of ['.claude/skills', '.agents/skills', '.claude/agents', '.codex/agents']) {
    if (!fs.existsSync(path.join(root, directory))) continue;
    for (const relative of walkFiles(root, directory)) if (!entries.has(relative)) stale.push(relative);
  }
  if (stale.length) throw new Error(`Generated entries differ or contain unexpected files: ${stale.join(', ')}`);
  console.log(JSON.stringify({ok: true, check, skills: catalog().length, files: entries.size}));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try { main(); } catch (error) { console.error(error.message); process.exitCode = 1; }
}
