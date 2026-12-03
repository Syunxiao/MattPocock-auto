import { createHash } from 'node:crypto';
import { promises as fs } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

export const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
export const vendorRoot = path.join(root, 'vendor/mattpocock-skills');
export const repository = 'mattpocock/skills';
export const sha256 = data => createHash('sha256').update(data).digest('hex');
export function contained(base, relative) {
  if (typeof relative !== 'string' || !relative || relative.includes('\\') || relative.split('/').some(x => !x || x === '.' || x === '..')) throw new Error(`Unsafe relative path: ${relative}`);
  const result = path.resolve(base, relative);
  if (!result.startsWith(path.resolve(base) + path.sep)) throw new Error(`Path escapes root: ${relative}`);
  return result;
}
export async function walk(base, prefix = '') {
  const found = [];
  for (const item of await fs.readdir(base, { withFileTypes: true })) {
    const relative = prefix + item.name;
    if (item.isSymbolicLink()) throw new Error(`Symlink is not allowed: ${relative}`);
    if (item.isDirectory()) found.push(...await walk(path.join(base, item.name), relative + '/'));
    else if (item.isFile()) found.push(relative);
    else throw new Error(`Unsupported file: ${relative}`);
  }
  return found.sort();
}
export async function checkUpstream() {
  const lock = JSON.parse(await fs.readFile(path.join(root, 'config/upstream-lock.json'), 'utf8'));
  if (lock.version !== 1 || lock.repository !== repository || !/^[a-f0-9]{40}$/.test(lock.commit)) throw new Error('Invalid upstream lock');
  if (await fs.realpath(vendorRoot) !== vendorRoot) throw new Error('Vendor root must not resolve through a symlink');
  const actual = await walk(vendorRoot);
  if (JSON.stringify(actual) !== JSON.stringify(Object.keys(lock.files).sort())) throw new Error('Vendor file inventory differs from lock');
  for (const [relative, hash] of Object.entries(lock.files)) {
    if (!/^[a-f0-9]{64}$/.test(hash) || sha256(await fs.readFile(contained(vendorRoot, relative))) !== hash) throw new Error(`Vendor hash mismatch: ${relative}`);
  }
  return lock;
}
let usePythonNetworking = false;
async function request(url) {
  let response;
  try {
    if (usePythonNetworking) throw new Error('Using system proxy fallback');
    response = await fetch(url, { headers: { 'User-Agent': 'auto-template-upstream-sync' }, signal: AbortSignal.timeout(15000) });
  }
  catch (nativeError) {
    // Python urllib honors system proxy configuration on Windows where Node fetch
    // may not. Arguments are passed directly, never interpolated into a shell.
    const program = process.env.PYTHON || 'python';
    try {
      const { stdout } = await promisify(execFile)(program, ['-c', 'import sys,urllib.request; r=urllib.request.Request(sys.argv[1],headers={"User-Agent":"auto-template-upstream-sync"}); sys.stdout.buffer.write(urllib.request.urlopen(r,timeout=60).read())', url], { encoding: 'buffer', timeout: 65000, maxBuffer: 20 * 1024 * 1024 });
      usePythonNetworking = true;
      return { arrayBuffer: async () => stdout, json: async () => JSON.parse(stdout.toString('utf8')) };
    } catch (error) { throw new Error(`Network request failed for ${url}: ${nativeError.message}; Python fallback: ${error.message}`); }
  }
  if (!response.ok) throw new Error(`${response.status} fetching ${url}`);
  return response;
}
async function update(commit) {
  if (!/^[a-f0-9]{40}$/.test(commit ?? '')) throw new Error('--update requires --commit with a full 40-character commit SHA');
  let exists = true;
  try { await fs.access(vendorRoot); } catch (error) { if (error.code !== 'ENOENT') throw error; exists = false; }
  if (exists) await checkUpstream();
  const tree = await (await request(`https://api.github.com/repos/${repository}/git/trees/${commit}?recursive=1`)).json();
  if (tree.truncated || tree.sha !== commit) throw new Error('Incomplete or unexpected upstream tree');
  const entries = tree.tree.filter(x => x.type === 'blob' && (x.path === 'LICENSE' || x.path.startsWith('skills/'))).sort((a,b) => a.path.localeCompare(b.path));
  if (entries.filter(x => x.path.endsWith('/SKILL.md')).length !== 40) throw new Error('Expected exactly 40 upstream skills; review new inventory before updating');
  const buffers = new Map();
  for (let i = 0; i < entries.length; i += 8) {
    await Promise.all(entries.slice(i, i + 8).map(async entry => {
      contained(vendorRoot, entry.path);
      if (!['100644', '100755'].includes(entry.mode)) throw new Error(`Unsupported upstream mode: ${entry.path}`);
      const data = Buffer.from(await (await request(`https://raw.githubusercontent.com/${repository}/${commit}/${entry.path}`)).arrayBuffer());
      const blob = createHash('sha1').update(`blob ${data.length}\0`).update(data).digest('hex');
      if (blob !== entry.sha) throw new Error(`Upstream blob mismatch: ${entry.path}`);
      buffers.set(entry.path, data);
    }));
  }
  // Download and authenticate every file before changing the pinned local copy.
  await fs.mkdir(vendorRoot, { recursive: true });
  const newPaths = new Set(entries.map(x => x.path));
  for (const old of await walk(vendorRoot)) if (!newPaths.has(old)) await fs.unlink(contained(vendorRoot, old));
  const files = {};
  for (const entry of entries) {
    const destination = contained(vendorRoot, entry.path);
    await fs.mkdir(path.dirname(destination), { recursive: true });
    await fs.writeFile(destination, buffers.get(entry.path), { mode: Number.parseInt(entry.mode.slice(-3), 8) });
    files[entry.path] = sha256(buffers.get(entry.path));
  }
  await fs.mkdir(path.join(root, 'config'), { recursive: true });
  await fs.writeFile(path.join(root, 'config/upstream-lock.json'), JSON.stringify({ version: 1, repository, commit, files }, null, 2) + '\n');
  console.log(`Imported ${entries.length} files from ${repository}@${commit}. Review registry metadata before generating adapters.`);
}
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const args = process.argv.slice(2);
    if (args.length === 1 && args[0] === '--check') { const lock = await checkUpstream(); console.log(`Upstream hashes verified: ${Object.keys(lock.files).length} files at ${lock.commit}`); }
    else if (args.length === 3 && args[0] === '--update' && args[1] === '--commit') await update(args[2]);
    else throw new Error('Usage: node scripts/sync-upstream.mjs --check | --update --commit <full-sha>');
  } catch (error) { console.error(error.message); process.exitCode = 1; }
}
