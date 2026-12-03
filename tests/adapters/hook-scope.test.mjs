import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.startsWith('AUTO_DEVELOPMENT_')));
function hook(target, payload, host = 'claude') {
  return spawnSync(process.execPath,[path.join(root,`adapters/${host}/adapter.mjs`),'--project',target,'--host-hook-output'],{cwd:target,input:JSON.stringify(payload),env,encoding:'utf8'});
}
test('ordinary upstream skill events are no-ops without an active automatic dispatch', t => {
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'hook-scope-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  const result=hook(target,{hook_event_name:'SubagentStart',agent_id:'ordinary',agent_type:'research'});
  assert.equal(result.status,0,result.stderr);
  assert.equal(JSON.parse(result.stdout).continue,true);
  assert.deepEqual(fs.readdirSync(target),[]);
});
test('native hooks read the authorized coordinator context without manual environment exports', t => {
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'hook-context-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  fs.cpSync(path.join(root,'workflow'),path.join(target,'workflow'),{recursive:true});
  for(const args of [
    ['workflow/core/workflow-coordinator.py','--init','native-context','--plan-dir','.auto-development/plan-context','--json'],
    ['workflow/core/workflow-recovery.py','--record-launch','--expect-generation','1','--json'],
    ['workflow/core/workflow-recovery.py','--bind-agent','real-agent-1','--expect-generation','1','--json'],
  ]) { const run=spawnSync('python',args,{cwd:target,encoding:'utf8'});assert.equal(run.status,0,run.stderr+run.stdout); }
  const workflow=path.join(target,'.auto-development/workflow-state.json'),before=fs.readFileSync(workflow);
  const unrelated=hook(target,{hook_event_name:'SubagentStart',agent_id:'unrelated',agent_type:'research'});
  assert.equal(unrelated.status,0,unrelated.stderr);
  assert.equal(fs.existsSync(path.join(target,'.auto-development/adapter-state/claude.json')),false);
  const result=hook(target,{hook_event_name:'SubagentStart',agent_id:'real-agent-1',agent_type:'requirements-analyst'});
  assert.equal(result.status,0,result.stderr);
  const state=JSON.parse(fs.readFileSync(path.join(target,'.auto-development/adapter-state/claude.json'),'utf8'));
  assert.equal(state.dispatch.workflowId,'native-context');
  assert.equal(state.lifecycleRecords[0].executionId,'real-agent-1');
  assert.ok(fs.readFileSync(workflow).equals(before));
});

for (const host of ['claude', 'codex']) test(`${host} foreground lifecycle keeps the scoped Start identity before coordinator binding is possible`, t => {
  const target=fs.mkdtempSync(path.join(os.tmpdir(),'hook-foreground-'));t.after(()=>fs.rmSync(target,{recursive:true,force:true}));
  fs.cpSync(path.join(root,'workflow'),path.join(target,'workflow'),{recursive:true});
  for(const args of [
    ['workflow/core/workflow-coordinator.py','--init','foreground-context','--plan-dir','.auto-development/plan-context','--json'],
    ['workflow/core/workflow-recovery.py','--record-launch','--expect-generation','1','--json'],
  ]) { const run=spawnSync('python',args,{cwd:target,encoding:'utf8'});assert.equal(run.status,0,run.stderr+run.stdout); }
  const workflow=path.join(target,'.auto-development/workflow-state.json'),before=fs.readFileSync(workflow);
  const payloads = [
    {hook_event_name:'SubagentStart',agent_id:'foreground-real-id',agent_type:'requirements-analyst'},
    {hook_event_name:'SubagentStop',agent_id:'unrelated-id'},
    {hook_event_name:'SubagentStop',agent_id:'foreground-real-id',last_assistant_message:'actual foreground return'},
    {hook_event_name:'PostToolUse',tool_name:'Agent',tool_response:{agentId:'foreground-real-id',result:'actual foreground return'}},
  ];
  for(const payload of payloads) { const result=hook(target,payload,host);assert.equal(result.status,0,result.stderr); }
  const state=JSON.parse(fs.readFileSync(path.join(target,`.auto-development/adapter-state/${host}.json`),'utf8'));
  assert.deepEqual(state.lifecycleRecords.map(record=>record.phase),host === 'claude' ? ['launch','stop','return'] : ['launch','return','stop']);
  assert.ok(state.lifecycleRecords.every(record=>record.executionId==='foreground-real-id'));
  assert.equal(state.active.exited,true);
  assert.ok(fs.readFileSync(workflow).equals(before));
});
