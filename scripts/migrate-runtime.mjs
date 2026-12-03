#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
const args = process.argv.slice(2);
function option(name, fallback) { const i=args.indexOf(name); if(i<0)return fallback; if(!args[i+1] || args[i+1].startsWith('--'))throw new Error(`${name} requires a value`); return args[i+1]; }
function walk(root, directory=root, files=[]) {
  for(const entry of fs.readdirSync(directory,{withFileTypes:true})) {
    const file=path.join(directory,entry.name); if(fs.lstatSync(file).isSymbolicLink())throw new Error('Runtime archive cannot contain symlinks');
    if(entry.isDirectory())walk(root,file,files); else if(entry.isFile())files.push(path.relative(root,file).replaceAll('\\','/'));
  } return files.sort();
}
function main(){
  if(args.includes('--help')){console.log('Usage: node scripts/migrate-runtime.mjs --from DIR --target PROJECT [--preview]\nArchive completed historical runtime bytes without rewriting state or evidence.');return;}
  const source=option('--from'),target=path.resolve(option('--target','.')); if(!source)throw new Error('--from is required');
  const from=fs.realpathSync(path.resolve(source));if(!fs.statSync(from).isDirectory())throw new Error('Source must be a runtime directory');
  const stateFile=path.join(from,'workflow-state.json');
  if(fs.existsSync(stateFile)){const state=JSON.parse(fs.readFileSync(stateFile,'utf8'));if(state.activeDispatch || ['running','clarifying'].includes(state.status))throw new Error('Confirm the old execution exited and reconcile its active dispatch before archiving');}
  const files=walk(from), hashes=Object.fromEntries(files.map(file=>[file,crypto.createHash('sha256').update(fs.readFileSync(path.join(from,file))).digest('hex')]));
  const id=crypto.createHash('sha256').update(JSON.stringify(hashes)).digest('hex').slice(0,20);
  const destination=path.join(target,'.auto-development','archives',id);
  if(destination===from || destination.startsWith(`${from}${path.sep}`))throw new Error('Archive destination overlaps source');
  let cursor=target;
  for(const part of ['.auto-development','archives',id]){cursor=path.join(cursor,part);if(fs.existsSync(cursor)&&fs.lstatSync(cursor).isSymbolicLink())throw new Error('Archive destination cannot follow symlinks');}
  if(fs.existsSync(target)&&fs.lstatSync(target).isSymbolicLink())throw new Error('Target cannot be a symlink');
  if(!args.includes('--preview')){
    if(fs.existsSync(destination))throw new Error('Archive already exists; source has not been changed');
    fs.mkdirSync(destination,{recursive:true});
    try{for(const file of files){const to=path.join(destination,file);fs.mkdirSync(path.dirname(to),{recursive:true});fs.copyFileSync(path.join(from,file),to);if(crypto.createHash('sha256').update(fs.readFileSync(to)).digest('hex')!==hashes[file])throw new Error('Archive hash mismatch');}
      fs.writeFileSync(path.join(destination,'preservation-manifest.json'),`${JSON.stringify({version:1,source:from,files:hashes},null,2)}\n`,{flag:'wx'});
    }catch(error){throw new Error(`Archive incomplete at ${destination}: ${error.message}; original bytes remain at source`);}
  }
  console.log(JSON.stringify({ok:true,preview:args.includes('--preview'),source:from,destination,files:files.length,bytePreserving:true,activeStateRewritten:false},null,2));
}
try{main();}catch(error){console.error(error.message);process.exitCode=1;}
