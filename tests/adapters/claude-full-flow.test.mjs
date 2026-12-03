import test from 'node:test';
import { runFullAdapterFlow } from './full-flow-fixture-helpers.mjs';

test('Claude fixture drives CLI checks, rework, reviews and takeover exactly once', async () => {
  await runFullAdapterFlow('claude');
});
