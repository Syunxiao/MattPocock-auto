#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import {walkFiles} from '../adapters/catalog.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
function parse(argv) {
  const args = {lang: 'en', preset: 'standard'};
  for (let i = 0; i < argv.length; i++) {
    const key = argv[i];
    if (['--target', '--host', '--preset', '--lang'].includes(key)) {
      const value = argv[++i];
      if (!value || value.startsWith('--')) throw new Error(`${key} requires a value.`);
      args[key.slice(2)] = value;
    } else if (['--yes', '--preview', '--demo'].includes(key)) args[key.slice(2)] = true;
    else if (key === '--help' || key === '-h') args.help = true;
    else throw new Error(`Unknown argument: ${key}`);
  }
  if (!['en', 'zh'].includes(args.lang)) throw new Error('--lang must be en or zh.');
  if (!['standard', 'full'].includes(args.preset)) throw new Error('--preset must be standard or full.');
  if (args.host && !['claude', 'codex', 'both'].includes(args.host)) throw new Error('--host must be claude, codex, or both.');
  return args;
}
function probe(commands) {
  for (const command of commands) {
    const r = process.platform === 'win32' && ['claude', 'codex'].includes(command)
      ? spawnSync('cmd.exe', ['/d', '/c', `${command} --version`], {encoding: 'utf8', timeout: 5000, windowsHide: true})
      : spawnSync(command, ['--version'], {encoding: 'utf8', timeout: 5000, windowsHide: true});
    if (r.status === 0) return {command, version: `${r.stdout}${r.stderr}`.trim().split(/\r?\n/)[0]};
  }
  return null;
}
function tool(script, args) {
  const r = spawnSync(process.execPath, [path.join(root, script), ...args, '--json'], {encoding: 'utf8', windowsHide: true, maxBuffer: 16 * 1024 * 1024});
  if (r.status !== 0) throw new Error(r.stderr.trim() || r.error?.message || r.stdout.trim());
  return JSON.parse(r.stdout);
}
function demoFiles() {
  return walkFiles(root, 'examples/quickstart').map(file => file.slice('examples/quickstart/'.length));
}
async function main() {
  const args = parse(process.argv.slice(2));
  if (args.help) {
    console.log('Usage: node scripts/setup.mjs [--target DIR] [--host claude|codex|both] [--preset standard|full] [--demo] [--lang en|zh] [--preview] [--yes]\nInteractive by default. --demo creates a practice project in an empty directory. --yes requires --target and --host. --preview never writes files.');
    return;
  }
  const zh = args.lang === 'zh', t = (en, cn) => zh ? cn : en;
  if (args.yes && (!args.target || !args.host)) throw new Error('--yes requires explicit --target and --host.');
  const input = readline.createInterface({input: process.stdin, terminal: false});
  const lines = input[Symbol.asyncIterator]();
  const ask = async prompt => {
    process.stdout.write(prompt);
    const answer = await lines.next();
    if (answer.done) throw new Error(t('Input ended; installation cancelled. Use --yes with --target and --host for automation.', '输入已结束，安装已取消。自动执行请明确指定 --yes、--target 和 --host。'));
    return answer.value.trim();
  };
  try {
    console.log(t('Auto Development setup — Preview', 'Auto Development 安装引导 — 预览版'));
    const python = probe(process.platform === 'win32' ? ['python', 'py', 'python3'] : ['python3', 'python']);
    const git = probe(['git']);
    const match = python?.version.match(/Python\s+(\d+)\.(\d+)/);
    if (Number(process.versions.node.split('.')[0]) < 20 || !match || Number(match[1]) < 3 || Number(match[1]) === 3 && Number(match[2]) < 10 || !git)
      throw new Error(t('Install Node.js 20+, Python 3.10+ and Git, then rerun setup. No files were changed.', '请先安装 Node.js 20+、Python 3.10+ 和 Git，再运行引导。未修改文件。'));
    console.log(`✓ Node ${process.versions.node}; ${python.version}; ${git.version}`);
    const native = {claude: probe(['claude']), codex: probe(['codex'])};
    console.log(t('Detected clients: ', '检测到客户端：') + Object.entries(native).filter(([, v]) => v).map(([k, v]) => `${k} (${v.version})`).join(', '));
    args.target ??= await ask(t('Target project directory (required): ', '目标项目目录（必填）：'));
    if (!args.target.trim()) throw new Error(t('Target directory is required.', '目标项目目录不能为空。'));
    const suggested = native.claude && !native.codex ? 'claude' : 'codex';
    args.host ??= (await ask(t(`Client [claude/codex/both] (${suggested}): `, `使用的客户端 [claude/codex/both]（默认 ${suggested}）：`))) || suggested;
    if (!['claude', 'codex', 'both'].includes(args.host)) throw new Error('Choose claude, codex, or both.');
    if (!args.yes) args.preset = (await ask(t(`Skill preset [standard/full] (${args.preset}): `, `技能集合 [standard/full]（默认 ${args.preset}）：`))) || args.preset;
    if (!['standard', 'full'].includes(args.preset)) throw new Error('Choose standard or full.');
    const target = path.resolve(args.target);
    if (args.demo && fs.existsSync(target) && (fs.lstatSync(target).isSymbolicLink() || !fs.statSync(target).isDirectory() || fs.readdirSync(target).length))
      throw new Error(t('--demo requires an empty directory; your files were not changed.', '--demo 只能使用空目录；未修改已有文件。'));
    if (args.demo && !fs.existsSync(path.join(root, 'examples/quickstart/package.json'))) throw new Error('This distribution is missing examples/quickstart. Download the complete release ZIP.');
    const practiceFiles = args.demo ? demoFiles() : [];
    const base = ['--target', target, '--host', args.host, '--preset', args.preset];
    const plan = tool('scripts/install.mjs', [...base, '--preview']);
    const changes = plan.actions.filter(a => a.action !== 'unchanged');
    console.log(t(`\nTarget: ${target}\nClient: ${args.host}; preset: ${args.preset}; skills: ${plan.skillCount}\nPlanned changes: ${changes.length} files/configuration entries`, `\n目标：${target}\n客户端：${args.host}；集合：${args.preset}；技能：${plan.skillCount}\n计划修改：${changes.length} 项文件或配置`));
    console.log(t('Runtime files go under .auto-development/toolkit/; only client discovery entries and settings are added at the project root. Existing unmanaged conflicts stop installation.', '运行文件统一放在 .auto-development/toolkit/；项目根目录只增加客户端发现入口和必要设置。遇到未受管文件冲突时会停止安装。'));
    for (const change of changes.filter(change => change.action.startsWith('merge-')))
      console.log(`  ${change.path} [${change.action}]`);
    if (args.demo) console.log(t('Also creates the JSON CLI practice project. No Git commit or remote is created.', '同时创建 JSON CLI 练习项目，不创建 Git 提交或远程仓库。'));
    for (const name of args.host === 'both' ? ['claude', 'codex'] : [args.host]) if (!native[name]) console.log(t(`Client ${name} is not on PATH. Install/sign in to it before using the skill.`, `未在 PATH 中找到 ${name}。使用技能前请安装并登录该客户端。`));
    if (args.preview) { console.log(t('Preview finished; no files changed.', '预览完成，未修改文件。')); return; }
    if (!args.yes && !/^(?:y|yes|是)$/i.test(await ask(t('Apply these changes? [y/N]: ', '执行以上修改？[y/N]：')))) {
      console.log(t('Cancelled; no files changed.', '已取消，未修改文件。')); return;
    }
    if (args.demo) {
      fs.mkdirSync(target, {recursive: true});
      for (const file of practiceFiles) {
        const destination = path.join(target, file);
        fs.mkdirSync(path.dirname(destination), {recursive: true});
        fs.copyFileSync(path.join(root, 'examples/quickstart', file), destination, fs.constants.COPYFILE_EXCL);
      }
    }
    tool('scripts/install.mjs', base);
    const doctor = tool('scripts/doctor.mjs', ['--target', target]);
    console.log(t('\n✓ Installed. File and environment checks passed.', '\n✓ 安装完成，文件和环境检查通过。'));
    for (const warning of doctor.warnings) console.log(`• ${warning}`);
    const quotedTarget = process.platform === 'win32' ? `'${target.replaceAll("'", "''")}'` : `'${target.replaceAll("'", "'\"'\"'")}'`;
    console.log(`\ncd ${quotedTarget}`);
    console.log(t('Reopen your coding client in this directory. Explicitly select auto-development and paste:', '在该目录重新打开编码客户端，明确选择 auto-development 技能，然后粘贴：'));
    console.log(args.demo ? t('Add --json to node app.mjs NAME. Preserve the existing text output. Make test/ and acceptance/ tests pass. Use local task files; do not create commits, issues, PRs or pushes. Configure any required project permissions through the client normally.', '为 node app.mjs NAME 增加 --json 输出，保留现有文本输出，让 test/ 和 acceptance/ 的测试全部通过。使用本地任务文件，不创建提交、issue、PR 或推送。通过客户端正常配置所需项目权限。') : t('Describe your task and acceptance criteria. First configure verification-profile.json with this project’s actual checks.', '描述你的需求和验收标准。开始前请在 verification-profile.json 配置该项目真实的检查命令。'));
    console.log(t('Installation checks do not prove a completed native workflow. Tested clients: ', '安装检查不代表原生工作流验收通过。客户端实测记录：') + 'https://github.com/Syunxiao/MattPocock-auto/blob/main/docs/host-smoke-matrix.md');
  } finally { input.close(); }
}
main().catch(error => { console.error(error.message); process.exitCode = 1; });
