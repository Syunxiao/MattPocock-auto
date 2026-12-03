#!/usr/bin/env node
const args = process.argv.slice(2);
if (args.length !== 1 || args[0].startsWith('-')) {
  console.error('Usage: node app.mjs NAME');
  process.exitCode = 2;
} else {
  console.log(`Hello, ${args[0]}!`);
}
