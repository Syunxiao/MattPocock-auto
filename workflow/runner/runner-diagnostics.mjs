// A runner diagnostic is written to the terminal, the shared log and the machine
// bundle. Keeping the redaction and the error shape here, as pure decisions,
// means both can be tested without starting a verifier - and that the top-level
// catch and the per-check catch cannot drift apart.

/**
 * Remove credentials from any text that will be persisted.
 *
 * Connection strings keep their scheme, host and database and lose their
 * userinfo; secret-looking assignments lose their value; an environment value
 * whose own name says it is a secret is removed wherever it appears. The point
 * is to keep everything that locates a fault - error type, code, position,
 * message - while never writing a credential to the log or the bundle. A `.env`
 * file is never reproduced anywhere.
 */
const SECRET_ASSIGNMENT =
  /\b([A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|APIKEY|API_KEY|CREDENTIAL|PRIVATE_KEY|ACCESS_KEY)[A-Za-z0-9_]*)["']?\s*[:=]\s*("[^"]*"|'[^']*'|[^\s,;)]+)/gi;
const SECRET_ENV_NAME =
  /(PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|APIKEY|CREDENTIAL|PRIVATE_KEY)/i;

/** @param {unknown} value @param {NodeJS.ProcessEnv} [environment] */
export function redact(value, environment = process.env) {
  let text = String(value ?? '');
  text = text.replace(
    /([a-z][a-z0-9+.-]*:\/\/)[^/\s:@]+:[^/\s@]+@/gi,
    '$1***@'
  );
  text = text.replace(SECRET_ASSIGNMENT, '$1=***');
  for (const [name, secret] of Object.entries(environment ?? {})) {
    if (!secret || secret.length < 6 || !SECRET_ENV_NAME.test(name)) continue;
    text = text.split(secret).join('***');
  }
  return text;
}

/**
 * One shape for every runner-side exception.
 *
 * `phase` names where the runner really was - profile, selection,
 * input-preflight, step-prepare or step-spawn - so zero completed checks are
 * never read as "the runtime-stop command ran". It is deliberately not derived
 * from the current check's name: a check being current does not say whether its
 * child was ever spawned.
 *
 * @param {unknown} error
 * @param {{ phase: string, checkName?: string | null, environment?: NodeJS.ProcessEnv }} options
 */
export function describeError(
  error,
  { phase, checkName = null, environment } = {}
) {
  const record = {
    code: 'runner_error',
    phase,
    errorName: error?.name ?? 'Error',
    message: redact(error?.message ?? error, environment),
  };
  if (checkName) record.checkName = checkName;
  if (typeof error?.stack === 'string')
    record.stack = redact(
      error.stack.split('\n').slice(0, 8).join('\n'),
      environment
    );
  if (error?.cause)
    record.cause = {
      errorName: error.cause?.name ?? 'Error',
      message: redact(error.cause?.message ?? error.cause, environment),
    };
  return record;
}

/**
 * The one line every channel receives, so the terminal, the log and the bundle
 * can never disagree about what failed.
 *
 * @param {Record<string, unknown>} diagnostic
 */
export function diagnosticLine(diagnostic) {
  return `${diagnostic.code} [${diagnostic.phase}]${
    diagnostic.checkName ? ` ${diagnostic.checkName}:` : ''
  } ${diagnostic.errorName}: ${diagnostic.message}\n`;
}
