#!/usr/bin/env node
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { catalog } from '../adapters/catalog.mjs';
const [action, ...args] = process.argv.slice(2);
if (action === 'list') console.log(JSON.stringify(catalog(undefined, args.includes('--standard') ? 'standard' : 'full'), null, 2));
else if (['setup', 'install', 'doctor'].includes(action)) {
  const result = spawnSync(process.execPath, [fileURLToPath(new URL(`./${action}.mjs`, import.meta.url)), ...args], {stdio:'inherit',windowsHide:true});
  if (result.error) console.error(result.error.message);
  process.exitCode = result.status ?? 1;
} else {
  console.log('Usage: auto-development setup [--demo] [--lang en|zh]\n       auto-development install --target DIR --host both [--preset full|standard] [--preview|--update|--uninstall]\n       auto-development doctor --target DIR\n       auto-development list [--standard]\nInvoke the auto-development skill inside your coding agent for development tasks.');
  if (action && !['--help','-h'].includes(action)) process.exitCode = 2;
}
