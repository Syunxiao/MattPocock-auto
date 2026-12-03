# Five-minute start: add JSON output to a CLI

Prepare Node.js 20+, Python 3.10+, Git, and a signed-in Claude Code or Codex client. No npm runtime dependencies, database or browser are required. Five minutes describes preparation and starting the exercise; model execution and review time vary with the client and network.

## 1. Download and extract

Download the versioned `auto-development.zip` from [Releases](https://github.com/Syunxiao/MattPocock-auto/releases). Extract the entire archive and open a terminal beside `package.json`. A source ZIP also works; a standalone installer script does not contain the required resources.

## 2. Create a practice project

```sh
node scripts/cli.mjs setup --demo --lang en
```

Enter the absolute path to an empty practice directory, choose `claude` or `codex`, and keep the recommended `standard` preset. Review the plan and enter `y`. Setup creates no remote, commit or push and changes no global client permissions.

To preview without writing:

```sh
node scripts/cli.mjs setup --target ../my-first-auto-development --host codex --demo --preview --yes
```

Follow the printed `cd` command into the practice directory. Run all subsequent commands there:

```sh
git init
node app.mjs World
node --test test/text.test.mjs
node --test acceptance/json.check.mjs
```

Expect `Hello, World!`, two passing text tests, and two failing JSON acceptance tests. JSON output has deliberately not been implemented yet. Preserve the acceptance tests.

## 3. Start the task in your client

Start a new client session in the practice directory so it discovers installed skills. Explicitly invoke `/auto-development` in Claude Code or select `$auto-development` in Codex, then paste:

> Add --json to node app.mjs NAME, supporting both NAME --json and --json NAME. Output {"message":"Hello, NAME!","name":"NAME"} as JSON. Preserve existing text output and usage errors for a missing name. Make test/ and acceptance/ tests pass without weakening them. Use local task files; do not create commits, issues, PRs, remotes or pushes. Verify with the existing verification-profile.json, independent reviews and the coordinator deep consistency check.

Review normal project trust, command permission and hook prompts in your client. In Codex, use `/hooks` to review and trust `.codex/hooks.json`; installing the file does not trust it. Do not disable security checks to work around denials. The agent clarifies, plans, implements, verifies and reviews the task, asking only for necessary missing information.

## 4. Check the result yourself

```sh
node app.mjs World
node app.mjs World --json
node --test test/text.test.mjs acceptance/json.check.mjs
node .auto-development/toolkit/workflow/runner/verify.mjs --profile verification-profile.json --out .auto-development/verification/my-check.json
python .auto-development/toolkit/workflow/core/workflow-coordinator.py --status --json
python .auto-development/toolkit/workflow/core/workflow-coordinator.py --check-state --deep --json
```

Expect unchanged text output, JSON `{"message":"Hello, World!","name":"World"}`, five passing behavior tests, verifier exit 0, coordinator status `completed`, and a passing deep consistency check. A client saying “done” or returning exit 0 is insufficient by itself.

## If interrupted or blocked

- Reopen the same project, select auto-development and say “continue the current task.” Keep `.auto-development/`; do not initialize a duplicate or edit state manually.
- Resolve access denials through the client's normal project permission controls, then continue.
- Installation conflicts preserve your files. Merge the named conflict or choose an empty directory.
- Return failing JSON test output to the agent and retain the tests and failed evidence.
- If discovery fails, open a new session in the correct directory and run `node scripts/doctor.mjs --target .`.

See the [host evidence](host-smoke-matrix.md) for actual tested clients. This exercise does not establish support for every OS, client or version.
