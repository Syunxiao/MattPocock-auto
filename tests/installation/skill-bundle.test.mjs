import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {root,catalog,walkFiles} from '../../adapters/catalog.mjs';
const run = (...args) => spawnSync(process.execPath,[path.join(root,'scripts/install.mjs'),...args],{encoding:'utf8'});
test('full install preserves all 40 upstream bundles, resources and invocation policies in both hosts',t=>{
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'skills-full-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  const result=run('--target',target,'--host','both');assert.equal(result.status,0,result.stderr);
  const skills=catalog();assert.equal(skills.length,41);
  for(const host of ['.claude','.agents'])for(const skill of skills)for(const file of walkFiles(root,skill.source)){
    const installed=path.join(target,host,'skills',skill.name,file.slice(skill.source.length+1));
    if(skill.name==='auto-development' && file.endsWith('/SKILL.md')) assert.match(fs.readFileSync(installed,'utf8'),/\.auto-development\/toolkit\/workflow\/procedures\/orchestration\.md/);
    else if(skill.name!=='auto-development') assert.ok(fs.readFileSync(installed).equals(fs.readFileSync(path.join(root,file))),`${host}/${skill.name} resource differs`);
  }
  assert.equal(fs.readdirSync(path.join(target,'.claude/skills')).length,41);
  assert.equal(fs.readdirSync(path.join(target,'.agents/skills')).length,41);
  assert.ok(fs.existsSync(path.join(target,'.claude/skills/tdd/mocking.md')));
  assert.match(fs.readFileSync(path.join(target,'.agents/skills/software-factory/agents/openai.yaml'),'utf8'), /allow_implicit_invocation: false/);
  assert.ok(fs.existsSync(path.join(target,'.auto-development/toolkit/workflow/core/workflow-coordinator.py')));
  for (const directory of ['workflow','scripts','adapters','config','vendor','skills']) assert.equal(fs.existsSync(path.join(target,directory)),false,`unexpected root directory ${directory}`);
  assert.match(fs.readFileSync(path.join(target,'.agents/skills/auto-development/SKILL.md'),'utf8'),/\.auto-development\/toolkit\/workflow\/procedures\/orchestration\.md/);
  assert.match(fs.readFileSync(path.join(target,'.codex/hooks.json'),'utf8'),/\.auto-development\/toolkit\/adapters\/codex\/adapter\.mjs/);
  assert.match(fs.readFileSync(path.join(target,'.claude/settings.json'),'utf8'),/\$\{CLAUDE_PROJECT_DIR\}\/\.auto-development\/toolkit\/adapters\/claude\/adapter\.mjs/);
  assert.match(fs.readFileSync(path.join(target,'.gitignore'),'utf8'),/\.auto-development\//);
  const uninstall=run('--target',target,'--uninstall');assert.equal(uninstall.status,0,uninstall.stderr);
  assert.equal(fs.existsSync(path.join(target,'.auto-development/install.json')),false);
  assert.equal(fs.existsSync(path.join(target,'.auto-development')),false);
});
test('standard installs 28 entries; conflicting user skills remain unchanged',t=>{
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'skills-standard-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  const custom=path.join(target,'.claude/skills/tdd/SKILL.md');fs.mkdirSync(path.dirname(custom),{recursive:true});fs.writeFileSync(custom,'User customized TDD\n');
  const rejected=run('--target',target,'--host','claude','--preset','standard');assert.notEqual(rejected.status,0);
  assert.equal(fs.readFileSync(custom,'utf8'),'User customized TDD\n');
  assert.equal(fs.existsSync(path.join(target,'.auto-development/install.json')),false);
  fs.unlinkSync(custom);
  const result=run('--target',target,'--host','claude','--preset','standard');assert.equal(result.status,0,result.stderr);
  assert.equal(fs.readdirSync(path.join(target,'.claude/skills')).length,28);
  assert.equal(fs.existsSync(path.join(target,'.claude/skills/software-factory')),false);
});
test('upgrade migrates owned legacy root files and hook paths while preserving modified files and custom hooks',t=>{
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'skills-legacy-layout-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  const oldOwned=path.join(target,'workflow/core/legacy-owned.py'),oldModified=path.join(target,'scripts/legacy-local.mjs');
  fs.mkdirSync(path.dirname(oldOwned),{recursive:true});fs.mkdirSync(path.dirname(oldModified),{recursive:true});
  fs.writeFileSync(oldOwned,'owned legacy bytes\n');fs.writeFileSync(oldModified,'user-edited legacy bytes\n');
  const sha=value=>createHash('sha256').update(value).digest('hex');
  const oldCommand='node adapters/codex/adapter.mjs --state .auto-development/adapter-state/codex.json --host-hook-output';
  const hooksFile=path.join(target,'.codex/hooks.json');fs.mkdirSync(path.dirname(hooksFile),{recursive:true});
  fs.writeFileSync(hooksFile,JSON.stringify({hooks:{SubagentStart:[{hooks:[{type:'command',command:oldCommand,timeout:10},{type:'command',command:'node user-hook.mjs'}]}]}}));
  fs.mkdirSync(path.join(target,'.auto-development'),{recursive:true});
  fs.writeFileSync(path.join(target,'.auto-development/install.json'),JSON.stringify({formatVersion:1,version:'0.2.0-preview.2',hosts:{codex:true},preset:'standard',presets:{codex:'standard'},files:{
    'workflow/core/legacy-owned.py':{sha256:sha('owned legacy bytes\n'),created:true},
    'scripts/legacy-local.mjs':{sha256:sha('original managed bytes\n'),created:true},
  },ownedHooks:[{event:'SubagentStart',matcher:null,command:oldCommand,path:'.codex/hooks.json'}]}));
  const upgraded=run('--target',target,'--host','codex','--update');assert.equal(upgraded.status,0,upgraded.stderr);
  assert.equal(fs.existsSync(oldOwned),false);
  assert.equal(fs.existsSync(path.join(target,'workflow')),false);
  assert.equal(fs.readFileSync(oldModified,'utf8'),'user-edited legacy bytes\n');
  const settings=JSON.parse(fs.readFileSync(hooksFile,'utf8'));
  const commands=settings.hooks.SubagentStart.flatMap(group=>group.hooks.map(hook=>hook.command));
  assert.ok(commands.includes('node user-hook.mjs'));
  assert.ok(commands.includes('node .auto-development/toolkit/adapters/codex/adapter.mjs --state .auto-development/adapter-state/codex.json --host-hook-output'));
  assert.ok(!commands.includes(oldCommand));
  const manifest=JSON.parse(fs.readFileSync(path.join(target,'.auto-development/install.json'),'utf8'));
  assert.ok(!Object.keys(manifest.files).includes('workflow/core/legacy-owned.py'));
});
test('runtime archive preserves exact historical bytes and refuses a live execution',t=>{
  const temporary=fs.mkdtempSync(path.join(os.tmpdir(),'runtime-migrate-'));t.after(()=>fs.rmSync(temporary,{recursive:true,force:true}));
  const source=path.join(temporary,'historical'),target=path.join(temporary,'project');fs.mkdirSync(source);
  const evidence=Buffer.from('{"historicalPath":"unchanged","exitCode":1}\r\n');fs.writeFileSync(path.join(source,'evidence.json'),evidence);
  fs.writeFileSync(path.join(source,'workflow-state.json'),JSON.stringify({status:'running',activeDispatch:{stage:'SliceExecution'}}));
  const invoke=(...extra)=>spawnSync(process.execPath,[path.join(root,'scripts/migrate-runtime.mjs'),'--from',source,'--target',target,...extra],{encoding:'utf8'});
  assert.notEqual(invoke('--preview').status,0);
  fs.writeFileSync(path.join(source,'workflow-state.json'),JSON.stringify({status:'completed',activeDispatch:null}));
  const preview=invoke('--preview');assert.equal(preview.status,0,preview.stderr);assert.equal(fs.existsSync(target),false);
  const applied=invoke();assert.equal(applied.status,0,applied.stderr);
  const report=JSON.parse(applied.stdout),archived=fs.readFileSync(path.join(report.destination,'evidence.json'));
  assert.ok(archived.equals(evidence));
  const manifest=JSON.parse(fs.readFileSync(path.join(report.destination,'preservation-manifest.json'),'utf8'));
  assert.equal(manifest.files['evidence.json'],createHash('sha256').update(evidence).digest('hex'));
  assert.ok(fs.readFileSync(path.join(source,'evidence.json')).equals(evidence));
  assert.equal(fs.existsSync(path.join(target,'.auto-development/workflow-state.json')),false);
});

test('different per-host presets and selective uninstall retain valid remaining installation',t=>{
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'skills-host-presets-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  for(const args of [['--host','codex','--preset','standard'],['--host','claude','--preset','full']]){
    const result=run('--target',target,...args);assert.equal(result.status,0,result.stderr);
  }
  const doctor=()=>spawnSync(process.execPath,[path.join(root,'scripts/doctor.mjs'),'--target',target],{encoding:'utf8'});
  let checked=doctor();assert.equal(checked.status,0,checked.stdout+checked.stderr);
  assert.equal(fs.readdirSync(path.join(target,'.agents/skills')).length,28);
  assert.equal(fs.readdirSync(path.join(target,'.claude/skills')).length,41);
  const removed=run('--target',target,'--host','claude','--uninstall');assert.equal(removed.status,0,removed.stderr);
  checked=doctor();assert.equal(checked.status,0,checked.stdout+checked.stderr);
  const manifest=JSON.parse(fs.readFileSync(path.join(target,'.auto-development/install.json'),'utf8'));
  assert.deepEqual(manifest.hosts,{codex:true});
  assert.ok(!Object.keys(manifest.files).some(file=>file.startsWith('.claude/')));
});

test('uninstall preserves a preexisting hook even when another event used the same command',t=>{
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'skills-owned-hooks-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  const fragment=JSON.parse(fs.readFileSync(path.join(root,'adapters/claude/hooks.fragment.json'),'utf8'));
  const userHook=fragment.hooks.SubagentStart[0];
  fs.mkdirSync(path.join(target,'.claude'));
  fs.writeFileSync(path.join(target,'.claude/settings.json'),JSON.stringify({hooks:{SubagentStart:[userHook]}}));
  const installed=run('--target',target,'--host','claude');assert.equal(installed.status,0,installed.stderr);
  const removed=run('--target',target,'--host','claude','--uninstall');assert.equal(removed.status,0,removed.stderr);
  const settings=JSON.parse(fs.readFileSync(path.join(target,'.claude/settings.json'),'utf8'));
  assert.deepEqual(settings.hooks.SubagentStart,[userHook]);
  assert.equal(settings.hooks.PostToolUse,undefined);
});
