#!/usr/bin/env node

const command = process.argv[2];
if (command === 'check') {
  process.stdout.write('node-cli check passed\n');
} else if (command === 'fail') {
  process.stderr.write('node-cli intentional failure\n');
  process.exitCode = 9;
} else {
  process.stderr.write('Usage: node index.mjs <check|fail>\n');
  process.exitCode = 2;
}
