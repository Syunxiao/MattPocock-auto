import { promises as fs } from 'node:fs';
import path from 'node:path';
import { checkUpstream, contained, root, walk } from './sync-upstream.mjs';

try {
  const lock = await checkUpstream();
  const registry = JSON.parse(await fs.readFile(path.join(root, 'config/skills-registry.json'), 'utf8'));
  if (registry.version !== 1 || registry.upstream.repository !== lock.repository || registry.upstream.commit !== lock.commit) throw new Error('Registry provenance differs from upstream lock');
  if (registry.skills.length !== 41) throw new Error('Registry must contain 40 upstream skills and auto-development');
  const names = new Set();
  const sources = new Set();
  const upstreamSources = new Map(Object.keys(lock.files).filter(x => /^skills\/[^/]+\/[^/]+\/SKILL.md$/.test(x)).map(x => [x.split('/')[2], 'vendor/mattpocock-skills/' + x.slice(0, -'/SKILL.md'.length)]));
  for (const skill of registry.skills) {
    if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(skill.name) || /^(az|qa)(-|$)/.test(skill.name) || names.has(skill.name)) throw new Error(`Invalid or duplicate skill name: ${skill.name}`);
    names.add(skill.name);
    const expectedSource = skill.name === 'auto-development' ? 'skills/auto-development' : upstreamSources.get(skill.name);
    if (!expectedSource || skill.source !== expectedSource) throw new Error(`Noncanonical skill source: ${skill.name}`);
    if (sources.has(skill.source)) throw new Error(`Duplicate skill source: ${skill.source}`);
    sources.add(skill.source);
    if (!['user','model'].includes(skill.invocation) || !['stable','preview','experimental','unmaintained'].includes(skill.status) || !Array.isArray(skill.capabilities) || !Array.isArray(skill.hosts) || skill.hosts.some(x => !['claude','codex'].includes(x))) throw new Error(`Invalid registry metadata: ${skill.name}`);
    const directory = contained(root, skill.source);
    const text = await fs.readFile(path.join(directory, 'SKILL.md'), 'utf8');
    const frontmatter = text.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/)?.[1];
    if (!frontmatter || frontmatter.match(/^name:\s*(.+)$/m)?.[1].trim() !== skill.name || !/^description:\s*\S/m.test(frontmatter)) throw new Error(`Invalid SKILL frontmatter: ${skill.name}`);
    const userOnly = /^disable-model-invocation:\s*true\s*$/m.test(frontmatter);
    if (userOnly !== (skill.invocation === 'user')) throw new Error(`Invocation mismatch in SKILL.md: ${skill.name}`);
    let ui;
    try { ui = await fs.readFile(path.join(directory, 'agents/openai.yaml'), 'utf8'); }
    catch (error) { if (error.code !== 'ENOENT' || skill.source !== 'vendor/mattpocock-skills/skills/in-progress/software-factory') throw error; }
    if (ui !== undefined && (!/display_name:\s*\S/.test(ui) || !/short_description:\s*\S/.test(ui) || /allow_implicit_invocation:\s*false/.test(ui) !== userOnly || (userOnly && /allow_implicit_invocation:\s*true/.test(ui)))) throw new Error(`Invocation/UI metadata mismatch: ${skill.name}`);
    // Validate explicit Markdown links outside fenced examples. References to target-project
    // files are not bundled dependencies; record those exceptional cases narrowly.
    const targetProjectLinks = new Set(['setup-ts-deep-modules:./src/packages/README.md']);
    for (const relative of await walk(directory)) {
      if (!relative.endsWith('.md')) continue;
      const markdown = (await fs.readFile(contained(directory, relative), 'utf8')).replace(/```[\s\S]*?```|~~~[\s\S]*?~~~/g, '');
      for (const match of markdown.matchAll(/\[[^\]]*\]\(([^\s)]+)(?:\s+"[^"]*")?\)/g)) {
        const link = match[1];
        if (/^(?:[a-z][a-z0-9+.-]*:|#|\/)/i.test(link) || targetProjectLinks.has(`${skill.name}:${link}`) || /[<>{}]/.test(link)) continue;
        const target = decodeURIComponent(link.split('#')[0]);
        if (!target) continue;
        const resolved = path.resolve(path.dirname(contained(directory, relative)), target);
        if (!resolved.startsWith(directory + path.sep)) continue; // Target-project or cross-skill references.
        try { await fs.access(resolved); } catch { throw new Error(`Missing bundled link: ${skill.name}/${relative} -> ${link}`); }
      }
    }
  }
  const upstreamNames = Object.keys(lock.files).filter(x => /^skills\/[^/]+\/[^/]+\/SKILL.md$/.test(x)).map(x => x.split('/')[2]);
  if (upstreamNames.length !== 40 || upstreamNames.some(name => !names.has(name)) || !names.has('auto-development')) throw new Error('Registry omits upstream or local commands');
  console.log(`Skill registry verified: 41 commands; ${Object.keys(lock.files).length} upstream files; invocation metadata and bundled links valid.`);
} catch (error) { console.error(error.message); process.exitCode = 1; }
