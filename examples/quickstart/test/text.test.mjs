import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
const app = fileURLToPath(new URL('../app.mjs', import.meta.url));
test('keeps the greeting text and newline', () => {
  const result = spawnSync(process.execPath, [app, 'World'], {encoding: 'utf8'});
  assert.equal(result.status, 0);
  assert.equal(result.stdout, 'Hello, World!\n');
});
test('missing name returns a usage error', () => {
  const result = spawnSync(process.execPath, [app], {encoding: 'utf8'});
  assert.equal(result.status, 2);
  assert.match(result.stderr, /Usage:/);
});
