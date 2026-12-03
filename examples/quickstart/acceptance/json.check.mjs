import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
const app = fileURLToPath(new URL('../app.mjs', import.meta.url));
for (const args of [['World', '--json'], ['--json', 'World']]) {
  test(`JSON greeting: ${args.join(' ')}`, () => {
    const result = spawnSync(process.execPath, [app, ...args], {encoding: 'utf8'});
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stderr, '');
    assert.deepEqual(JSON.parse(result.stdout), {message: 'Hello, World!', name: 'World'});
  });
}
test('JSON mode still requires a name', () => {
  const result = spawnSync(process.execPath, [app, '--json'], {encoding: 'utf8'});
  assert.equal(result.status, 2);
  assert.match(result.stderr, /Usage:/);
});
