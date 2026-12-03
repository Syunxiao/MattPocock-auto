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
    assert.ok(fs.readFileSync(installed).equals(fs.readFileSync(path.join(root,file))),`${host}/${skill.name} resource differs`);
  }
  assert.equal(fs.readdirSync(path.join(target,'.claude/skills')).length,41);
  assert.equal(fs.readdirSync(path.join(target,'.agents/skills')).length,41);
  assert.ok(fs.existsSync(path.join(target,'.claude/skills/tdd/mocking.md')));
  assert.match(fs.readFileSync(path.join(target,'.agents/skills/software-factory/agents/openai.yaml'),'utf8'), /allow_implicit_invocation: false/);
  assert.match(fs.readFileSync(path.join(target,'.gitignore'),'utf8'),/\.auto-development\//);
  const uninstall=run('--target',target,'--uninstall');assert.equal(uninstall.status,0,uninstall.stderr);
  assert.equal(fs.existsSync(path.join(target,'.auto-development/install.json')),false);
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
