#!/usr/bin/env node

import { spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  appendFileSync,
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  realpathSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  describeError,
  diagnosticLine,
  redact,
} from './runner-diagnostics.mjs';

const root = process.cwd();
function processIdentity(pid, operation = 'identity') {
  if (!Number.isInteger(pid)) return null;
  const result = spawnSync(
    process.env.PYTHON ?? 'python',
    [
      fileURLToPath(new URL('./workflow-process.py', import.meta.url)),
      operation,
      String(pid),
    ],
    { encoding: 'utf8', windowsHide: true, timeout: 12000 }
  );
  try {
    return result.status === 0 ? JSON.parse(result.stdout) : null;
  } catch {
    return null;
  }
}
const toProjectPath = (value) => path.resolve(root, value);
const toRelativePath = (value) =>
  path.relative(root, value).replaceAll('\\', '/');

// A diagnostic is written to the log, the bundle and the terminal, so it must
// never carry a credential. The redaction and the error shape live in their own
// module so both can be tested without starting a verifier.
function recordDiagnostic(logPath, diagnostic) {
  const line = diagnosticLine(diagnostic);
  process.stderr.write(line);
  try {
    appendFileSync(logPath, line, 'utf8');
  } catch {
    // The log is one channel, not the only one: the diagnostic still reaches
    // the terminal and the bundle below.
  }
  return line;
}

function readJson(relativePath, label) {
  try {
    return JSON.parse(readFileSync(toProjectPath(relativePath), 'utf8'));
  } catch (error) {
    throw new Error(`${label} is unreadable: ${error.message}`);
  }
}

function loadDispatch() {
  const state = readJson('.auto-development/workflow-state.json', 'workflow state');
  const dispatch = state.activeDispatch;
  if (
    !dispatch ||
    dispatch.stage !== 'QualityGate' ||
    state.currentStage !== 'QualityGate' ||
    state.status !== 'running'
  ) {
    throw new Error('verify:system requires an active QualityGate dispatch.');
  }
  return { state, dispatch };
}

function loadProfile() {
  const profile = readJson('verification-profile.json', 'verification profile');
  if (
    profile.version !== 1 ||
    !Array.isArray(profile.checks)
  ) {
    throw new Error(
      'verification-profile.json must contain version=1 and checks.'
    );
  }
  const names = new Set();
  const ids = new Set();
  for (const check of profile.checks) {
    if (!check || typeof check.name !== 'string' || !check.name ||
        typeof check.program !== 'string' || !check.program ||
        !Array.isArray(check.args) || !check.args.every((arg) => typeof arg === 'string') ||
        typeof check.id !== 'string' || !check.id || names.has(check.name) || ids.has(check.id)) {
      throw new Error('Every verification check requires unique id/name, program, and string args.');
    }
    names.add(check.name);
    ids.add(check.id);
  }
  return profile;
}

function normalizeStep(step) {
  if (
    !step ||
    typeof step.name !== 'string' ||
    !step.name ||
    typeof step.program !== 'string' ||
    !step.program ||
    !Array.isArray(step.args) ||
    !step.args.every((arg) => typeof arg === 'string')
  ) {
    throw new Error('Every verification check requires name, program, and string args.');
  }
  return {
    ...step,
    command: JSON.stringify([step.program, ...step.args]),
    dependsOn: Array.isArray(step.dependsOn) ? step.dependsOn : [],
    trackedOutputs: Array.isArray(step.trackedOutputs)
      ? step.trackedOutputs
      : [],
  };
}

/** The real location of the project root, so a symlinked ancestor is not a lie. */
function projectRealRoot() {
  try {
    return realpathSync(root);
  } catch {
    return null;
  }
}

/**
 * Preflight the acceptance files a check declares.
 *
 * A file the plan still owes is a real machine fact: record it as this check's
 * failure and start nothing, instead of letting a check fail for a reason
 * that would then read as a failing test. Paths are normalized here, where they
 * are produced, and anything that leaves the project is refused rather than
 * resolved.
 */
function preflightRequiredFiles(requiredFiles, owners) {
  const missingFiles = [];
  const invalidFiles = [];
  const missingFileOwners = {};
  for (const raw of requiredFiles) {
    const value =
      typeof raw === 'string' ? raw.trim().replaceAll('\\', '/') : '';
    const resolved =
      value && !path.isAbsolute(value) && !/^[a-zA-Z]:/.test(value)
        ? path.resolve(root, value)
        : null;
    const relative = resolved ? toRelativePath(resolved) : null;
    if (!relative || relative.startsWith('..') || path.isAbsolute(relative)) {
      // An absolute path, a drive-qualified path or a traversal is not a file
      // this project can promise: it is refused, never resolved.
      invalidFiles.push(typeof raw === 'string' ? raw : String(raw));
      continue;
    }
    if (existsSync(resolved) && !statSync(resolved).isDirectory()) continue;
    // A symlinked directory may still point outside the project. Walk to the
    // nearest existing ancestor and check where it really is.
    let real = null;
    try {
      let probe = resolved;
      while (!existsSync(probe) && path.dirname(probe) !== probe)
        probe = path.dirname(probe);
      real = realpathSync(probe);
    } catch {
      real = null;
    }
    const realRoot = projectRealRoot();
    if (!real || !realRoot || path.relative(realRoot, real).startsWith('..')) {
      invalidFiles.push(relative);
      continue;
    }
    missingFiles.push(relative);
    if (owners[relative]) missingFileOwners[relative] = owners[relative];
  }
  return { missingFiles, invalidFiles, missingFileOwners };
}

function snapshotOutputs(outputs) {
  return new Map(
    outputs.map((relativePath) => {
      const absolutePath = toProjectPath(relativePath);
      return [
        relativePath,
        existsSync(absolutePath) ? readFileSync(absolutePath) : null,
      ];
    })
  );
}

function restoreAndFindDrift(snapshot) {
  const drifted = [];
  for (const [relativePath, before] of snapshot) {
    const absolutePath = toProjectPath(relativePath);
    const after = existsSync(absolutePath) ? readFileSync(absolutePath) : null;
    const changed =
      before === null
        ? after !== null
        : after === null || !before.equals(after);
    if (!changed) continue;
    drifted.push(relativePath);
    if (before === null) unlinkSync(absolutePath);
    else writeFileSync(absolutePath, before);
  }
  return drifted;
}

let state;
let dispatch;
let profile;
try {
  ({ state, dispatch } = loadDispatch());
} catch (error) {
  process.stderr.write(`${error.message}\n`);
  process.exit(2);
}

const attempt = dispatch.attempt;
const planDir = state.planDir;
const evidencePath = toProjectPath(
  `${planDir}/system-verification/attempt-${attempt}.json`
);
const logPath = evidencePath.replace(/\.json$/i, '.log');
const dispatchKey = JSON.stringify([
  state.workflowId,
  state.requirement.hash,
  attempt,
]);
const workerIndex = process.argv.indexOf('--worker');
const foreground = process.argv.includes('--foreground');
if (workerIndex !== -1 && process.argv[workerIndex + 1] !== dispatchKey) {
  process.stderr.write(
    'Dispatch changed before verification worker started.\n'
  );
  process.exit(2);
}

// Reuse the existing finalizer for dead workers; never overwrite live evidence.
function finalizeIfDead(evidence) {
  if (
    evidence.executionState !== 'running' ||
    alive(evidence.runnerPid) ||
    (evidence.currentCheck?.pid && alive(evidence.currentCheck.pid))
  )
    return;
  const finalized = spawnSync(
    process.execPath,
    [fileURLToPath(import.meta.url), '--finalize-interrupted'],
    { cwd: root, env: process.env, windowsHide: true, encoding: 'utf8' }
  );
  if (![0, 1].includes(finalized.status))
    throw new Error(
      finalized.stderr || 'Cannot finalize interrupted verifier.'
    );
}

function readEvidence() {
  return readJson(toRelativePath(evidencePath), 'verification evidence');
}

// The launcher is a start/query command, never a verdict: it reports where the
// verifier really is. ``passed`` is only ever read from a terminal record, and
// ``--wait`` is what turns a terminal record into an exit code.
function reportProgress(
  evidence,
  { startedHere = false, waited = false } = {}
) {
  if (
    JSON.stringify([
      evidence.workflowId,
      evidence.requirementHash,
      evidence.attempt,
    ]) !== dispatchKey
  )
    throw new Error('Evidence dispatch mismatch.');
  const running = evidence.executionState === 'running';
  const runnerAlive = running ? alive(evidence.runnerPid) : false;
  const completed = !running;
  const passed = completed && evidence.status === 'passed';
  process.stdout.write(
    `${JSON.stringify({
      action: completed
        ? passed
          ? 'passed'
          : 'failed'
        : startedHere
          ? 'started'
          : 'running',
      completed,
      passed,
      executionState: evidence.executionState,
      status: evidence.status,
      completedChecks: evidence.checks.length,
      currentCheck: evidence.currentCheck?.name ?? null,
      evidence: toRelativePath(evidencePath),
      logFile: toRelativePath(logPath),
      ...(running && !runnerAlive ? { runnerExited: true } : {}),
      ...(evidence.runnerError ? { runnerError: evidence.runnerError } : {}),
      instruction: completed
        ? 'This is a terminal record. Read it and call --describe-result for the handoff fields; a launcher exit code is not a verification verdict.'
        : runnerAlive
          ? 'The verifier is still running. Call this command again with --wait, or read the evidence file; never start a second verifier.'
          : 'The verifier process is gone while the record still says running. Inspect the current check, then finalize an interrupted run once the owned process is confirmed stopped.',
    })}\n`
  );
  // A terminal verdict is only claimed by --wait; a plain query of an existing
  // terminal record still succeeded as a query.
  if (evidence.executionState === 'error') return 1;
  if (running) return runnerAlive ? 0 : 1;
  if (waited) return passed ? 0 : 1;
  return 0;
}

// The expert stays foreground; only its long-running verifier is detached.
// IPC acknowledges durable evidence before the short launcher returns.
if (
  workerIndex === -1 &&
  !process.argv.includes('--foreground') &&
  !process.argv.includes('--describe-result') &&
  !process.argv.includes('--finalize-interrupted')
) {
  const wantsWait = process.argv.includes('--wait');
  let startedHere = false;
  try {
    mkdirSync(path.dirname(evidencePath), { recursive: true });
    if (!existsSync(evidencePath)) {
      // A detached worker must not depend on this short-lived launcher's pipes,
      // but its own stderr must survive it: both streams go to a file of their
      // own, so a start that dies after the acknowledgement is still readable.
      const startLog = `${evidencePath.replace(/\.json$/i, '')}.worker.log`;
      const startLogFd = openSync(startLog, 'a');
      const worker = spawn(
        process.execPath,
        [fileURLToPath(import.meta.url), '--worker', dispatchKey],
        {
          cwd: root,
          env: process.env,
          detached: true,
          windowsHide: true,
          stdio: ['ignore', startLogFd, startLogFd, 'ipc'],
        }
      );
      closeSync(startLogFd);
      startedHere = true;
      await new Promise((resolve, reject) => {
        let settled = false;
        const timer = setTimeout(() => {
          finish(
            new Error(
              'Verification startup acknowledgement timed out; inspect evidence before retrying.'
            )
          );
        }, 30000);
        const finish = (error) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          if (worker.connected) worker.disconnect();
          worker.unref();
          if (error) reject(error);
          else resolve();
        };
        // Only the agreed durable-start message is an acknowledgement. Any other
        // message is a protocol surprise, not a successful start.
        worker.once('message', (message) =>
          finish(
            message && message.ready === true
              ? undefined
              : new Error(
                  'Verifier startup message did not confirm a durable start.'
                )
          )
        );
        worker.once('error', (error) => finish(error));
        // An early exit is only forgiven when a record really exists to read: the
        // report below decides what that record says instead of assuming that a
        // created evidence file means the start succeeded.
        worker.once('exit', (code) =>
          finish(
            existsSync(evidencePath)
              ? undefined
              : new Error(`Verifier failed to start (${code}).`)
          )
        );
      });
    }
    if (wantsWait) {
      const deadline = Date.now() + 30000;
      while (
        Date.now() < deadline &&
        readEvidence().executionState === 'running'
      ) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
    }
    const previous = readEvidence();
    finalizeIfDead(previous);
    process.exit(
      reportProgress(readEvidence(), { startedHere, waited: wantsWait })
    );
  } catch (error) {
    process.stderr.write(`${redact(error?.message ?? error)}\n`);
    process.exit(1);
  }
}
// Read-only handoff: works after redispatch without executing any checks.
if (process.argv.includes('--describe-result')) {
  let evidence;
  let bytes;
  try {
    bytes = readFileSync(evidencePath);
    evidence = JSON.parse(bytes.toString('utf8'));
  } catch (error) {
    process.stderr.write(
      `Cannot read verification evidence: ${redact(error?.message ?? error)}\n`
    );
    process.exit(2);
  }
  if (
    evidence.workflowId !== state.workflowId ||
    evidence.requirementHash !== state.requirement.hash ||
    evidence.attempt !== attempt ||
    evidence.stage !== 'QualityGate' ||
    !['completed', 'error'].includes(evidence.executionState)
  ) {
    process.stderr.write(
      'Handoff requires terminal evidence for the active dispatch.\n'
    );
    process.exit(2);
  }
  const passed =
    evidence.executionState === 'completed' &&
    evidence.status === 'passed' &&
    evidence.checks.length > 0 &&
    evidence.checks.every((check) => check.passed === true);
  process.stdout.write(
    `${JSON.stringify(
      {
        resultSchemaFile:
          'workflow/schemas/stage-result.schema.json',
        resultFile: dispatch.resultFile,
        identity: {
          workflowId: state.workflowId,
          requirementHash: state.requirement.hash,
          stage: 'QualityGate',
          agent: 'development-reviewer',
          attempt,
        },
        check: {
          name: 'system-verification',
          scope: 'system',
          command: 'node workflow/runner/run-system-verification.mjs',
          passed,
          exitCode: passed ? 0 : 1,
          evidence: toRelativePath(evidencePath),
          evidenceSha256: createHash('sha256').update(bytes).digest('hex'),
          ...(evidence.executionState === 'error'
            ? { runnerFailure: true }
            : {}),
        },
        failedChecks: evidence.checks.filter((check) => check.passed !== true),
        resultContract: {
          checks:
            'Exactly [check] from this output; do not copy failedChecks or evidence.checks into result.checks.',
          requiredFindingFields: ['id', 'summary', 'disposition'],
          actionableFindingFields: [
            'severity',
            'changeType',
            'preexisting',
            'ownerSliceId',
            'affectedSliceIds',
          ],
          actionableEvidenceFields: ['failedCheck', 'evidence'],
          validSliceIds: Object.keys(state.slices ?? {}),
          ownership:
            'Actionable implementation/test findings require a Slice owner. Informational findings need no ownership fields. Runner-only failures use failed + retry for main-agent recovery.',
          failureRouting:
            'failure.phase and failure.code are carried by E2E check failures only, and come from the E2E runner bundle. input-preflight/PLANNED_TEST_FILE_MISSING means planned acceptance files do not exist, so no test ran: it is a repository fact owned by failure.missingFileOwners, not an external blocker. server-startup (the run never started) and setup (a report exists but no test executed) without an actionable repository cause are failed/retry; a code error that broke startup, seeding or a test is failed/rework by fact. execution/TEST_FAILURE means tests really ran and failed. unknown means the report could not say whether any test executed: inspect the evidence before choosing a route. A check that failed outside E2E carries only exitCode, plus reason when the runner timed out or was interrupted: read that command and exit code instead of looking for a failure field that is not there. A check may also carry error.{phase,code,message} for an exception the runner caught; phase names the runner position (profile, selection, input-preflight, step-prepare, step-spawn), never a guess at the underlying cause. Never report a required E2E as passed when it did not execute successfully.',
        },
        runnerError: evidence.runnerError,
        instruction:
          'Write resultFile using the schema. Classify findings and assign Slice owners; repository fixes take rework priority over external blockers. This output is not a stage result.',
      },
      null,
      2
    )}\n`
  );
  process.exit(0);
}
mkdirSync(path.dirname(evidencePath), { recursive: true });
const startedAt = new Date().toISOString();
const runnerIdentity = processIdentity(process.pid);
const checks = [];
let currentCheck = null;
let child;
let interrupted = false;
let runnerError = null;
// Where the runner really is. It starts before any check can be called current
// and advances only when the next step is actually reached, so zero completed
// checks always name a position instead of blaming the current check's name.
let runnerPhase = 'profile';
function persist(executionState = 'running') {
  const passed =
    executionState === 'completed' &&
    checks.length > 0 &&
    checks.every((check) => check.passed === true);
  const evidence = {
    version: 2,
    scope: 'system',
    workflowId: state.workflowId,
    requirementHash: state.requirement.hash,
    stage: 'QualityGate',
    attempt,
    status: passed ? 'passed' : 'failed',
    executionState,
    runnerPid: process.pid,
    runnerIdentity,
    profileFile: 'verification-profile.json',
    slicePlanFile: state.slicePlanFile,
    startedAt,
    endedAt: executionState === 'running' ? null : new Date().toISOString(),
    checks,
    currentCheck,
    runnerError,
    sourceSnapshot: dispatch.verificationPlan?.sourceSnapshot,
    verificationScope: dispatch.verificationPlan?.scope,
    logFile: toRelativePath(logPath),
  };
  writeFileSync(
    `${evidencePath}.tmp`,
    `${JSON.stringify(evidence, null, 2)}\n`,
    'utf8'
  );
  renameSync(`${evidencePath}.tmp`, evidencePath);
}
function alive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  const known = processIdentity(pid, 'exists');
  if (typeof known === 'boolean') return known;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code !== 'ESRCH';
  }
}
// Finalization never starts a second verifier or changes completed evidence.
if (process.argv.includes('--finalize-interrupted')) {
  const previous = readJson(
    toRelativePath(evidencePath),
    'verification evidence'
  );
  if (
    previous.workflowId !== state.workflowId ||
    previous.attempt !== attempt ||
    previous.requirementHash !== state.requirement.hash
  )
    throw new Error('Evidence dispatch mismatch.');
  if (previous.executionState === 'running') {
    if (alive(previous.runnerPid))
      throw new Error(
        'Verification runner is still alive; wait for it to return.'
      );
    if (previous.currentCheck?.pid && alive(previous.currentCheck.pid))
      throw new Error(
        'Verification child is still alive; stop the owned process before finalizing.'
      );
    previous.executionState = 'error';
    previous.status = 'failed';
    previous.runnerError = { code: 'interrupted' };
    previous.endedAt = new Date().toISOString();
    writeFileSync(
      `${evidencePath}.tmp`,
      `${JSON.stringify(previous, null, 2)}\n`,
      'utf8'
    );
    renameSync(`${evidencePath}.tmp`, evidencePath);
  }
  process.exit(previous.status === 'passed' ? 0 : 1);
}
try {
  // Exclusive creation arbitrates concurrent launchers, without a second lock/state file.
  writeFileSync(
    evidencePath,
    JSON.stringify({
      version: 2,
      scope: 'system',
      workflowId: state.workflowId,
      requirementHash: state.requirement.hash,
      stage: 'QualityGate',
      attempt,
      executionState: 'running',
      status: 'failed',
      runnerPid: process.pid,
      runnerIdentity,
      profileFile: 'verification-profile.json',
      slicePlanFile: state.slicePlanFile,
      startedAt,
      endedAt: null,
      checks: [],
      currentCheck: null,
      runnerError: null,
      logFile: toRelativePath(logPath),
    }),
    { flag: 'wx' }
  );
} catch (error) {
  if (error.code !== 'EEXIST') throw error;
  process.stderr.write(
    'Evidence already exists for this attempt; inspect it or finalize an interrupted run.\n'
  );
  process.exit(2);
}
writeFileSync(logPath, '', 'utf8');
persist();
if (process.send && process.connected) {
  // A killed launcher must not kill the acknowledged or still-starting worker.
  process.send({ ready: true }, () => {
    if (process.connected) process.disconnect();
  });
}
function stopChild() {
  if (!child?.pid) return;
  if (process.platform === 'win32')
    spawn('taskkill', ['/pid', String(child.pid), '/T', '/F'], {
      windowsHide: true,
      stdio: 'ignore',
    });
  else {
    try {
      process.kill(-child.pid, 'SIGKILL');
    } catch (error) {
      if (error.code !== 'ESRCH') throw error;
    }
  }
}
for (const signal of ['SIGINT', 'SIGTERM'])
  process.on(signal, () => {
    interrupted = true;
    stopChild();
  });
async function execute(program, args, environment, timeoutMs) {
  return await new Promise((resolve) => {
    const runningChild = spawn(program, args, {
      cwd: root,
      env: environment,
      shell: false,
      detached: process.platform !== 'win32',
      windowsHide: true,
    });
    child = runningChild;
    currentCheck.pid = child.pid;
    currentCheck.processIdentity = processIdentity(child.pid);
    persist();
    let timedOut = false;
    let executionError;
    const timer = setTimeout(() => {
      timedOut = true;
      stopChild();
    }, timeoutMs);
    const stream = (data) => {
      // A detached worker's stdout is a file, and the child's output is already
      // appended to the shared log below: echoing it again would duplicate a
      // full verification log. Only the foreground runner streams to a terminal.
      if (foreground) process.stdout.write(data);
      appendFileSync(logPath, data);
    };
    child.stdout.on('data', stream);
    child.stderr.on('data', stream);
    child.on('error', (error) => {
      executionError = error;
    });
    child.on('close', (status, signal) => {
      clearTimeout(timer);
      if (child === runningChild) child = undefined;
      resolve({ status, signal, timedOut, error: executionError });
    });
  });
}
try {
  profile = loadProfile();
  runnerPhase = 'selection';
  const slicePlan = readJson(state.slicePlanFile, 'slice plan');
  // A missing acceptance file is attributed from the current plan, never guessed.
  const flowOwners = Object.fromEntries(
    (slicePlan.systemFlows ?? [])
      .filter((flow) => flow?.testFile)
      .map((flow) => [
        String(flow.testFile).replaceAll('\\', '/'),
        flow.ownerSliceId,
      ])
  );
  const steps = (dispatch.verificationPlan?.checks ?? profile.checks).map(normalizeStep);
  const names = new Set();
  for (const step of steps) {
    if (names.has(step.name)) {
      throw new Error(`Duplicate verification check: ${step.name}`);
    }
    for (const dependency of step.dependsOn) {
      if (!names.has(dependency)) {
        throw new Error(
          `Verification check ${step.name} has an unknown or forward dependency: ${dependency}`
        );
      }
    }
    names.add(step.name);
  }

  for (const step of steps) {
    if (interrupted) break;
    runnerPhase = 'step-prepare';
    const timeoutMs = step.timeoutMs ?? profile.timeoutMs ?? 1800000;
    if (
      !Number.isSafeInteger(timeoutMs) ||
      timeoutMs <= 0 ||
      timeoutMs > 2147483647
    )
      throw new Error('timeoutMs must be an integer between 1 and 2147483647.');
    currentCheck = { name: step.name, command: step.command };
    persist();
    const dependencyFailed = step.dependsOn.some(
      (dependency) =>
        checks.find((check) => check.name === dependency)?.passed !== true
    );
    const stepStartedAt = new Date().toISOString();
    if (dependencyFailed) {
      checks.push({
        name: step.name,
        command: step.command,
        passed: false,
        skipped: true,
        exitCode: null,
        reason: 'dependency_failed',
        startedAt: stepStartedAt,
        endedAt: new Date().toISOString(),
      });
      currentCheck = null;
      persist();
      continue;
    }
    // Input preflight before anything is spawned: a planned acceptance file that
    // is not there yet is a repository fact recorded as this check's failure, not
    // an exception that aborts the whole run and not an application failure that
    // would be read as a broken test.
    runnerPhase = 'input-preflight';
    const preflight = preflightRequiredFiles(
      step.requiredFiles ?? [],
      flowOwners
    );
    if (preflight.missingFiles.length || preflight.invalidFiles.length) {
      const failure = {
        phase: 'input-preflight',
        code: 'PLANNED_TEST_FILE_MISSING',
        message:
          'Planned acceptance files do not exist, so this check never started and no test was executed.',
        missingFiles: preflight.missingFiles,
        executedTests: 0,
        ...(preflight.invalidFiles.length
          ? { invalidFiles: preflight.invalidFiles }
          : {}),
        ...(Object.keys(preflight.missingFileOwners).length
          ? { missingFileOwners: preflight.missingFileOwners }
          : {}),
      };
      appendFileSync(
        logPath,
        `\n===== ${step.name}: ${step.command} =====\n${failure.code} [input-preflight]: ${failure.message} ${[
          ...preflight.missingFiles,
          ...preflight.invalidFiles,
        ].join(', ')}\n`,
        'utf8'
      );
      checks.push({
        name: step.name,
        command: step.command,
        passed: false,
        skipped: false,
        exitCode: 1,
        failure,
        startedAt: stepStartedAt,
        endedAt: new Date().toISOString(),
      });
      currentCheck = null;
      persist();
      continue;
    }

    appendFileSync(
      logPath,
      `\n===== ${step.name}: ${step.command} =====\n`,
      'utf8'
    );
    let outputSnapshot;
    let phase = 'setup';
    try {
      const environment = { ...process.env };
      outputSnapshot = snapshotOutputs(step.trackedOutputs);
      phase = 'execution';
      runnerPhase = 'step-spawn';
      const result = await execute(step.program, step.args, environment, timeoutMs);
      if (result.error) throw result.error;
      const driftedOutputs = restoreAndFindDrift(outputSnapshot);
      outputSnapshot = undefined;
      if (driftedOutputs.length) {
        appendFileSync(
          logPath,
          `Tracked output drift restored: ${driftedOutputs.join(', ')}\n`,
          'utf8'
        );
      }
      const processExitCode =
        typeof result.status === 'number' ? result.status : 1;
      const exitCode =
        driftedOutputs.length || result.timedOut || interrupted
          ? 1
          : processExitCode;
      checks.push({
        name: step.name,
        command: step.command,
        passed: exitCode === 0,
        skipped: false,
        exitCode,
        ...(result.timedOut
          ? { reason: 'timeout' }
          : interrupted
            ? { reason: 'interrupted' }
            : {}),
        ...(driftedOutputs.length ? { driftedOutputs } : {}),
        startedAt: stepStartedAt,
        endedAt: new Date().toISOString(),
      });
    } catch (error) {
      const reason = `${phase}_error`;
      // The underlying exception keeps its own redacted diagnosis: the reason
      // string alone never says which error reached the runner.
      const diagnostic = describeError(error, {
        phase: runnerPhase,
        checkName: step.name,
      });
      recordDiagnostic(logPath, diagnostic);
      checks.push({
        name: step.name,
        command: step.command,
        passed: false,
        skipped: false,
        exitCode: 1,
        reason,
        error: diagnostic,
        startedAt: stepStartedAt,
        endedAt: new Date().toISOString(),
      });
    } finally {
      // Also restore generated files if execution throws before normal cleanup.
      if (outputSnapshot) {
        try {
          restoreAndFindDrift(outputSnapshot);
        } catch {
          const check = checks.at(-1);
          check.passed = false;
          check.exitCode = 1;
          check.reason = 'output_restore_error';
          appendFileSync(
            logPath,
            `${step.name}: output_restore_error\n`,
            'utf8'
          );
        }
      }
    }
    currentCheck = null;
    persist();
  }
  if (interrupted) runnerError = { code: 'interrupted' };
} catch (error) {
  // A runner error is a record, not a sentence: the same redacted diagnosis goes
  // to the terminal, the log and the bundle, with the phase the runner actually
  // reached. "The runner failed" alone cannot tell whether the runtime-stop
  // child was ever spawned.
  runnerError = describeError(error, {
    phase: runnerPhase,
    checkName: currentCheck?.name ?? null,
  });
  recordDiagnostic(logPath, runnerError);
}
try {
  persist(runnerError ? 'error' : 'completed');
} catch (error) {
  // The bundle is the handoff. If it cannot be written, the main agent must be
  // told so plainly: this exit never claims a terminal record was saved.
  process.stderr.write(
    `Verification evidence could not be persisted: ${redact(error?.message ?? error)}\n`
  );
  process.exit(2);
}
const passed =
  !runnerError &&
  checks.length > 0 &&
  checks.every((check) => check.passed === true);
process.stdout.write(
  `${JSON.stringify({
    action: runnerError ? 'failed' : passed ? 'passed' : 'failed',
    completed: true,
    passed,
    executionState: runnerError ? 'error' : 'completed',
    status: passed ? 'passed' : 'failed',
    completedChecks: checks.length,
    evidence: toRelativePath(evidencePath),
    logFile: toRelativePath(logPath),
  })}\n`
);
process.exit(passed ? 0 : 1);
