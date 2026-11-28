# Cooperative AI Agents

A desktop window and API for a team of AI agents that **talk to each other
through their own API keys**, argue the user's actual request into a single plan,
and only **build/implement it when every agent agrees**.

```
user task
   │
   ├─ planner  ── proposal ──▶ shared room (HTTP, planner's key)
   ├─ researcher ─┐
   ├─ builder     ├─ read the room, vote approve/reject (each with its own key)
   └─ critic     ─┘
   │
   ├─ any reject ──▶ another round with objections, no build
   └─ all approve ──▶ implementation by the builders, checks by the critic
                    └─▶ result stored, optionally delivered to a game server / cloud
```

Everything below runs on the Python standard library; the only third-party
package is `pywebview`, and only for the desktop window (without it the window
uses Chrome/Edge/Chromium in `--app` mode, then a normal browser tab).

## Quick start

```bash
python -m coopagents init         # create data/registry.json, print every API key
python -m coopagents serve        # API on http://127.0.0.1:8765
python -m coopagents gui          # desktop window (starts the API if none is running)

# no window: submit a task and watch the room live
python -m coopagents run "Add a double jump with a landing sound" --rounds 2

# start from a real folder: it is copied into the task workspace first
python -m coopagents run "Fix the jump cooldown in src/player.py" \
  --project ./my-game --rounds 2

# every builder attempts the whole agreed plan; the critic keeps the best one
python -m coopagents run "Audit the jump physics" --strategy focus

# past sessions on this server, newest first (id, status, consensus, prompt)
python -m coopagents tasks --server https://agents.example.com --key sk-cl-...

# from another machine: attach to a session on a remote server
python -m coopagents attach <task-id> --server https://agents.example.com --key sk-cl-...
```

The bundled `local` provider is an offline deterministic stand-in, so the whole
loop works before any model key exists. Point an agent at a real model to get
actual work:

```bash
python -m coopagents agents                       # list agents and models
# register an agent whose provider is any OpenAI-compatible endpoint
curl -X POST http://127.0.0.1:8765/v1/agents \
  -H "X-API-Key: <operator client key>" -H "Content-Type: application/json" \
  -d '{"name":"Claude","role":"builder","provider":"openai",
       "model":"claude-sonnet","base_url":"https://your-gateway/v1",
       "provider_key":"<upstream key>"}'
```

Each agent then calls the gateway with **its own** `provider_key`, and talks to
the team with **its own** `access_key`.

The desktop window does the same without curl: **Add** and **Edit** in the
**Agents** panel open a form for role, provider, base URL, model and key, and
**Test** round-trips the provider (latency and reply, or the exact error) before
you save it.

### OpenCode Zen (one key, many models)

`opencode` is a named provider for the [OpenCode Zen](https://opencode.ai/zen)
gateway: it defaults to `https://opencode.ai/zen/v1` and `glm-5.3`, and speaks
the same chat-completions API as `openai`. Copy a key from the Zen console, then
add the agent with `provider` `opencode` and no base URL:

```bash
curl -X POST http://127.0.0.1:8765/v1/agents \
  -H "X-API-Key: <operator client key>" -H "Content-Type: application/json" \
  -d '{"name":"Zen Coder","role":"builder","provider":"opencode",
       "model":"glm-5.3","provider_key":"<zen key>"}'
```

Any model id from `https://opencode.ai/zen/v1/models` works as `model` — GPT,
Claude, Gemini, GLM, Kimi, Qwen, DeepSeek and MiniMax are served behind the same
key. In the desktop window the **Provider** list carries the same choice and
fills in the endpoint and model for you.

A connected provider also reports its model catalogue: `GET {base_url}/models`
with the agent's key fills the model picker, so you pick an id the provider
actually serves instead of guessing. The list loads by itself when you open a
saved cloud agent, and again after a successful **Test**.
The same call is available to scripts as `POST /v1/providers/models` (pass
`agent_id` to reuse a saved agent's key, or `base_url` and `provider_key` for a
configuration that is not saved yet).

## Install on Windows

`dist\CoopAgents-Setup.exe` is a normal windowed installer: double-click it,
press **Install**, and it copies the app to
`%LOCALAPPDATA%\Programs\CoopAgents` and adds Desktop and Start Menu
shortcuts. Both the app and the setup are GUI executables, so no console
window opens. Settings, the agent registry and task workspaces live in
`%LOCALAPPDATA%\CoopAgents`, so reinstalling or deleting the program folder
never touches your data.

Running setup over an existing copy is an update, not an overwrite. The wizard
shows the version change (`0.1.0 → 0.2.0`), setup refuses to start while the
app is running instead of failing halfway, the new version is copied beside the
old folder and swapped in (the old one is put back if the swap fails), and a
`.env` beside the installed exe is carried over. A setup older than the
installed app is refused unless it is run with `--allow-downgrade`. The install
folder keeps a `build-info.json` naming its version and the source it was built
from, so the wizard reports the build's own version rather than a hard-coded
number.

Before anything is copied, setup checks the app it carries against the hashes
in its `build-info.json` and, when the release was signed, against its
Authenticode signature and recorded publisher: a package altered on the way
here is refused instead of installed. `--require-signature` also refuses an
unsigned build, and `--skip-verification` installs without either check, for a
build you made yourself. Every install keeps the folder it replaced beside it
as `CoopAgents.previous`, and

```bat
CoopAgents-Setup.exe --rollback
```

puts that version back (with its shortcuts and version entry) without needing
the old setup; only the last one is kept.

Both the app and setup write logs, because a windowed exe has no console to
show a traceback in:

* `%LOCALAPPDATA%\CoopAgents\logs\coopagents.log` — the app's log (five 1 MB
  files, oldest dropped). A fatal error also opens a dialog naming this file;
  the dialog carries the error type and the path, never a key.
* `%LOCALAPPDATA%\CoopAgents\logs\setup.log` — every install, update and silent
  failure.

Rebuild both from source (PyInstaller and pywebview are the build dependencies,
`python -m pip install pyinstaller pywebview`):

```bat
packaging\build-windows.bat
```

That writes `dist\CoopAgents\` (the app and its `Uninstall.exe`),
`dist\CoopAgents-Setup.exe` (the installer that bundles them) and
`dist\build-info.json` (version, tool versions, the sha256 of every source file
and the hash of each exe). `CoopAgents-Setup.exe --silent --no-shortcuts --dir
<folder>` installs without a window, for tests or unattended setup;
`--allow-downgrade` permits an older build over a newer install.

The build finishes by checking its own provenance against the source on disk.
Ask the same question later with:

```bat
python packaging\build_stamp.py check
```

It names any file that changed since the build and exits 1, so a packaging job
can refuse to ship an exe that does not match the source.

To sign the exes, point the build at a certificate; without one it still builds
and records itself as unsigned:

```bat
set COOPAGENTS_SIGN_PFX=C:\keys\coopagents.pfx
set COOPAGENTS_SIGN_PASSWORD=...
packaging\build-windows.bat
```

`COOPAGENTS_SIGN_THUMBPRINT=<sha1>` uses a certificate already in the store,
and `COOPAGENTS_SIGN_TIMESTAMP` overrides the timestamp server. Signing runs
after each exe is built, verifies it with `signtool verify /pa`, records the
publisher in `dist\build-info.json`, and fails the build if it cannot sign.
`python packaging\sign_artifacts.py verify dist\CoopAgents-Setup.exe` checks a
finished exe.

Uninstalling is the normal Windows path: **Settings → Apps → CoopAgents →
Uninstall** (the installer adds a per-user entry under
`HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\CoopAgents`), or run
`Uninstall.exe` in the install folder. Both remove the program folder, the
Desktop and Start Menu shortcuts and that entry; `%LOCALAPPDATA%\CoopAgents`
with your registry, API keys and task workspaces is never touched.
`Uninstall.exe --silent` does the same without a window.

## Updates

The app knows its own release page, so a fresh install checks without any
setting. `COOPAGENTS_UPDATE_REPO=owner/name` (a github.com URL works too)
points the checker somewhere else, and can live in the `.env` beside the
installed exe, which an update carries over; `COOPAGENTS_UPDATE_REPO=none`
turns the check off. Once a day the app asks GitHub Releases, caches the answer
in `%LOCALAPPDATA%\CoopAgents\update-check.json`, and the window shows one line
— `CoopAgents 0.2.0 is available.` with a link to that release page and an
**Install now** button. `GET /v1/update` returns the same record to any client
and never fetches anything itself.

Installing stays deliberate. **Install now** downloads `CoopAgents-Setup.exe`
to `%TEMP%\CoopAgents-update`, checks its size and the sha256 GitHub publishes
for that asset, and opens the setup; close CoopAgents and the setup swaps the
folder, keeping the previous version so `--rollback` works, and putting it back
if the swap fails. A download that does not match the published checksum is
deleted instead of run.

```bat
python -m coopagents update                      :: the cached answer, or a fresh one
python -m coopagents update --force              :: ask GitHub now
python -m coopagents update --install            :: download, verify and open the setup
python -m coopagents update --repo me/CoopAgents
```

### Publishing a release

Releases are GitHub Releases, so one page is the changelog and the download.
The repository is already initialised locally on `main`, with a `.gitignore`
that keeps `dist\`, `build\`, `data\`, logs and `.env` out of it. Point it at
your GitHub repository and push:

```bat
git remote add origin https://github.com/<you>/CoopAgents.git
git push -u origin main
```

The first push opens Git Credential Manager in a browser; nothing about your
GitHub account is stored in the project.

#### Signing `gh` in when it cannot open a browser

`gh auth login --web` prints a one-time code and then tries to open
github.com/login/device itself. Started from a script, a service or a
windowless session, that browser step can hang: the prompt stops at *Press
Enter to open … in your browser*, the code is never entered, and
`gh auth status` still says *not logged into any GitHub hosts* - nothing was
stored and no `hosts.yml` exists.

Do the browser part yourself instead:

1. Run `gh auth login --hostname github.com --git-protocol https --web`.
2. Take the `one-time code` it prints (it is also put on the clipboard) and
   open <https://github.com/login/device> in any browser.
3. Paste the code, **Continue**, **Authorize GitHub CLI**.

The waiting `gh` polls in the background and stores the token as soon as you
authorize; `gh auth status` then names the account. To skip the browser launch
entirely - a script, or a session with no desktop - feed it a newline and point
`GH_BROWSER` at something that exits at once:

```bash
printf '\n' | GH_BROWSER=echo gh auth login --hostname github.com --git-protocol https --web
```

That prints the code and the URL and goes straight to polling. A code expires
after about 15 minutes; the next run issues a fresh one.

If the device page cannot be used at all, sign in from a token file, which
keeps the value out of the terminal and out of this README:

```bat
gh auth login --with-token < gh-token.txt
del gh-token.txt
```

A fine-grained token needs *Contents: read and write* for the push and
*Administration: read and write* for `gh repo create`; a classic token needs the
`repo` scope. Keep the file outside this folder (`.gitignore` does not cover
it) and delete it once `gh auth status` shows the account.

`dist\`, `build\`, `data\` and any `.env` are build output and settings, not
source, so they are not committed (`dist\build-info.json` records which source
an exe came from).

Version, tag and asset are checked together, so a release cannot point at a
build that no longer matches its source:

```bat
git tag v0.1.0
git push origin v0.1.0
python packaging\build_stamp.py check           :: is dist built from this source?
python packaging\release.py check               :: every gate, without uploading
python packaging\release.py publish --tag v0.1.0
```

Create the release from that tag first (`gh release create v0.1.0 --title …`);
`publish` uploads the setup and then refuses to report success unless the
sha256 GitHub computed matches the local file and `/releases/latest` names that
tag. Before uploading it refuses unless the stamp is current, the setup still
matches the sha256 the build recorded, the tag names the build's version, points
at `HEAD` and is pushed, the release is published rather than a draft, and the
build is signed. `--allow-unsigned` is the explicit way past that last gate
until a certificate exists.

The checker reads `/releases/latest`, so the newest published, non-draft release
is the one offered, and the version comes from the tag (`v0.2.0`).
`.github/workflows/tests.yml` runs the suite on Windows for every push and pull
request, and refuses a tag whose name is not `VERSION`.

### Signing the build

A certificate turns "Windows does not recognise this app" into a publisher name
in SmartScreen and UAC, and lets an install prove an update came from the same
publisher. Buy a code-signing certificate (OV removes the warning; EV builds
SmartScreen reputation faster), then either set `COOPAGENTS_SIGN_PFX` (+ 
`COOPAGENTS_SIGN_PASSWORD`) to a `.pfx` file, or install the certificate and set
`COOPAGENTS_SIGN_THUMBPRINT`, and run `packaging\build-windows.bat`. Every exe
is signed before hashes are recorded; a signing or verification failure fails
the build, and the publisher lands in `build-info.json`.

Once a release records a publisher, the setup refuses an unsigned or
differently-signed copy by itself — no flag needed — so a swapped download
cannot pass as that release. `--require-signature` still forces the check for
builds that do not record one. Keep the certificate and its password outside
this folder; `.gitignore` does not cover a key file.

### Diagnostics

`python -m coopagents doctor` prints what a bug report needs and nothing that
should not travel: version, the build record and whether the exes still hash to
it, install and data folder, whether a server answers, the agents by name (a
provider key is reported as present or not), whether the `.env` exists and which
settings it names, the last update check, and the last 60 log lines. Every line
goes through a redaction filter first, so `sk-...` keys, `TOKEN=value` pairs,
`Authorization:` values and credentials inside URLs are replaced.

```bat
python -m coopagents doctor
python -m coopagents doctor --bundle      :: a zip to attach to an issue
python -m coopagents doctor --log-lines 200
```

`--bundle` writes `%LOCALAPPDATA%\CoopAgents\diagnostics-<timestamp>.zip` with
the report and a redacted copy of the log.

### Secrets at rest

Provider keys, agent and operator API keys, and connection tokens are written
to `registry.json` and `connections.json` as `dpapi:v1:` envelopes, encrypted
with Windows DPAPI under the current user, so another account or a copy of the
file taken elsewhere cannot read them. Plain-text values from older versions
are still read, and are sealed on the next load. Only Windows has DPAPI;
elsewhere the values stay as they are.

## Past tasks

**Recent tasks** in the window lists past tasks on the connected server, newest
first, with status, consensus and the start of the request; select one to replay
its room and event log, and it follows the task live while it is still running.
From a terminal the same is `python -m coopagents tasks` to list and
`python -m coopagents attach <id>` to replay and follow one.

### Browser UI

The API server serves the UI at `/ui`, so the whole loop works in any browser,
without a desktop window:

```bash
python -m coopagents serve        # prints: web ui: http://127.0.0.1:8765/ui
```

Open that address and paste the operator key printed by the server (or open
`/ui#key=<operator key>` once). The page starts tasks with a project folder and
approval mode, lists recent tasks, streams the room transcript and event log
live, asks for sandbox approval when the team gets there (with the diff of every
write), cancels a run, and shows the result with plan checks and sandbox
records. A **Model output** pane follows each agent's answer as it is written:
the server turns streamed provider deltas into `agent.token` events over the
same SSE stream, so long proposals no longer look hung.

**Agents** manages the team from the same page: list every agent with its role,
provider and model, **Add** one, **Edit** an existing one, **Test** it (one real
model call, showing latency and the reply or the exact error), and
**Enable/Disable** it so a disabled agent is skipped by new tasks. A blank model
API key field keeps the saved key; a new one replaces it. The key is never shown
back by the UI.

**Builds** starts one and lists every build with its status and delivery: a
name, target, rounds, an optional JSON payload, and **Deliver** once it is
agreed. Opening a build shows the same room, event log, approval card and result
as a task; a delivery the game server refused keeps its error on the row so it
can be retried.

**Connections** keeps outbound account tokens for GitHub, GitLab, Notion, Slack,
Google Drive or any other site: choose the site, label it, paste a token and
**Test** asks the site who the token belongs to. Saved tokens are shown masked,
and a blank token keeps the saved one.

It is plain HTML/CSS/JavaScript served by `server.py` (`coopagents/webui.py`),
with no build step and no dependencies, and it calls the same `/v1` routes as
every other client. Everything is a native form control with a real `<label>`,
landmarks and `aria-live` status regions, so NVDA and other screen readers get
names, roles and values from the browser.

While any task is waiting for approval, the page polls the task list every five
seconds and puts the count in the window title (`(2) CoopAgents — 2 tasks need
approval`), badges its icon, and asks the browser for an app/tab badge where the
Badging API is available. The approval card itself is unchanged; the count
clears as soon as the waiting tasks are decided or cancelled.

### The desktop window

`gui` and `window` open that page in a window of its own — no tab bar, no
address bar, no browser menus:

```bash
python -m coopagents gui             # the app: closing the window stops the server
python -m coopagents window          # or start-window.bat; the server keeps running
python -m coopagents window --port 8766
```

It starts the server on loopback, waits for `/health`, and opens the UI with the
operator key in the URL fragment (the page keeps it in `sessionStorage` and
erases it from the address). With `window` the window is only a view: closing it
leaves the server and any task it is running up, and a Chrome/Edge `--app`
window can simply be opened again — Enter in the terminal does that, Ctrl+C
stops the server. `gui` (and the installed app) stops the server it started when
the window closes. A pywebview window runs its toolkit's event loop once per
process, so it cannot be reopened from the same process; the wrapper says so and
keeps the server up, and running `python -m coopagents window` again reattaches
to it. If a server is already running on that data directory, the window
attaches to it instead and leaves it running.

It uses `pywebview` when that is installed; otherwise it runs Chrome, Edge,
Chromium or Brave in `--app` mode with a throwaway profile, so the window never
joins your normal browser session and its history disappears with it. With no
Chromium-family browser at all it falls back to a normal browser tab, and
`--browser` asks for that on purpose.

### Connections (GitHub and other sites)

`coopagents/connections.py` manages outbound account records — GitHub, GitLab,
Notion, Slack, Google Drive, or any other site with a base URL and a token — in
`data/connections.json` on this machine only. Tokens are never sent to the
CoopAgents API, are encrypted at rest with Windows DPAPI under your user
account (`dpapi:v1:…`), and `probe()` asks the site who a token belongs to
(`GET /user` on GitHub, `/api/v4/user` on GitLab, and so on). The **Connections**
panel in the page manages the same records through `/v1/connections`, so a
browser and the desktop window see one list.

## Keys

`data/registry.json` holds one key per participant:

| participant | key | used for |
|---|---|---|
| operator / window | `sk-cl-…` | creating tasks and builds, cancelling, delivering |
| planner, researcher, builder, critic | `sk-ag-…` | reading the room, posting proposals, votes and work |

Every key in `registry.json` — the `sk-cl-`/`sk-ag-` API keys and each agent's
upstream `provider_key` — is encrypted at rest with Windows DPAPI under your
user account. Plain values from an older registry are still read, and the next
save writes them sealed.

Every `/v1` route needs `X-API-Key` (or `Authorization: Bearer …`). The server
forces the author of a room message or vote to be the agent that owns the key,
so an agent cannot speak as another. Keep the registry private; keys are shown
by `python -m coopagents keys`.

## How the agreement works

1. The **planner** posts a numbered proposal into the task room.
2. Every other participant reads the room over HTTP and posts `approve` or
   `reject` with a reason. The recent messages and votes they read are also put
   into their model prompt, so a vote answers a teammate's actual objection and
   a builder sees the votes, reviews and results already in the room.
3. All approve → `consensus.reached`, the builders plan real tool actions (files
   to write, commands to run) for each agreed step, the operator approves that
   list, the actions run inside the task workspace, and the critic reviews the
   output together with what actually ran there. A REVISE answer produces new
   actions, which the operator approves again and which run in the same
   workspace before the critic rechecks them; the plan's checks run last.
   Any rejection → another proposal round that includes the objections.
4. Out of rounds without unanimity → status `no_consensus`; **nothing is built**
   and no build is ever delivered.

`rounds` (1–5) is the cap on proposal rounds, set per task.

`strategy` decides how the agreed plan is implemented: `split` (the default)
hands its steps round-robin to the builder/researcher agents and runs them in
parallel, while `focus` gives every builder the whole plan and has the critic
review each attempt and keep the best one (`implement.chosen`). Set it per task
with `--strategy` on `run`/`build`, the **How agents work** selector in the
browser UI, or `"strategy": "focus"` on `POST /v1/tasks` and `POST /v1/builds`;
an unknown value is a `400 bad_request`.

## Model calls: retries, timeouts and agents dropping out

Each agent calls its own model endpoint, and a failing endpoint no longer takes
the whole task with it.

- **Retries** — HTTP 429, 5xx and network/timeout errors are retried up to
  `COOPAGENTS_PROVIDER_ATTEMPTS` calls (default 3, max 6), waiting
  `COOPAGENTS_PROVIDER_BACKOFF` seconds (default 1, max 20) and doubling the
  delay each attempt. A `Retry-After` header on any retryable response (429 or
  any 5xx, including 502 and 504 gateways; seconds or an HTTP date) replaces
  that computed delay for the next attempt, still capped at the 20 s maximum
  and still bounded by the attempt count. Every
  backoff is announced as a `provider.retry` event
  with the failed attempt, the next attempt, the delay and where it came from
  (`source`: `retry_after` for the header, `backoff` for the computed wait),
  before the sleep, so the window log and `attach`/`run` output show the task
  waiting and why instead of looking hung. Other HTTP errors (400/401/404…) and malformed answers
  fail immediately: retrying a bad key only wastes time.
- **Timeout** — `COOPAGENTS_PROVIDER_TIMEOUT` (default 120 s) bounds each model
  call.
- **Isolation** — when an agent's provider still fails after those attempts, the
  agent is emitted as `agent.unavailable` and the task continues without it: a
  missing planner's proposal falls back to another available agent, unanimity is
  checked over the agents still working, and an implementation step whose builder
  dropped out is retried on another available agent (`implement.failover`). The
  task fails only when nobody can propose, when provider failures leave fewer
  than two agents to agree (or the only agent of a single-agent team), or when no
  agent is left to implement the plan — with an error that says which. Finished
  tasks keep the record: the stored consensus and result carry `dropped` (the
  agent ids) with `dropout_reasons`, and the consensus `text` names them, e.g.
  `all 3 agents agreed on p1-ab12cd in round 1 (…); provider failures took out
  critic (1 of 4 agents)`. The CLI and the result panel print the same list.

## Checks: the plan has to prove itself

The planner can end its proposal with one fenced JSON block of check commands:

```json
{"checks": [["python", "-m", "pytest"]]}
```

Those checks are part of the agreed plan: voters see them in the proposal text,
the operator's approval prompt lists them beside the file actions, and they run
in the same confined task workspace. Each one must exit 0:

- **All pass** → the task finishes `done`, the stored result keeps
  `verification` (`argv`, `exit_code`, `stdout`, `stderr`, `duration_ms`, `ok`),
  and the event log has one `check.passed` per command. The CLI outcome and the
  result panel print `checks: N/M passed` followed by one line per command,
  passing ones included, just like the `sandbox:` summary above them.
- **One fails or times out** → the task is `failed`, the error names the command
  (``check failed: `python -m pytest` exited 1: 1 failed``), and the result keeps
  the verification record plus the actions and output that ran before the stop.
  A build is never delivered from a task that failed its checks.

Reviewer-requested fixes are not just prose: the builder's corrected actions go
through the operator's approval prompt again, run in the task workspace, and the
critic's recheck is given those tool records. The plan checks run after every
fix, so they validate the fixed files — a fix that never reached the sandbox
cannot make a failing check pass.

Checks go through the same allowlist as every other sandbox command, and the
plan can carry at most three of them. The critic is also shown the sandbox
records for each implementation — exit codes, stdout/stderr, files written and
failed reads — so it judges what actually happened, not just the prose.

## Token and call accounting, and task ceilings

Every task counts its model calls, and adds the tokens each provider response
reports in its OpenAI-style `usage` block (an endpoint that omits `usage` still
counts the call, but its tokens are unknown rather than guessed).

- **Recorded** — the stored result carries `usage`: `calls`, `prompt_tokens`,
  `completion_tokens`, `total_tokens`, `by_agent` (the same four numbers for each
  agent that made a call) and `limits`. The CLI `run`/`build` outcome and the
  result panel print the totals plus one line per agent, and a failed task keeps
  the usage it spent up to the stop.
- **Ceilings** — `POST /v1/tasks` and `POST /v1/builds` accept `max_tokens` and
  `max_calls` per task; `run` and `build` take `--max-tokens` / `--max-calls`.
  Defaults for tasks that set nothing come from `COOPAGENTS_MAX_TASK_TOKENS` and
  `COOPAGENTS_MAX_TASK_CALLS` (both 0, no ceiling). A call that would cross the
  call cap is refused before it is made; the token cap is checked after each
  response, so the call that crossed it is counted. Either way the task ends
  `failed` with a `BudgetExceeded` error naming the ceiling, the amount used and
  the flag to raise, e.g. `token ceiling reached: this task used 18 of 5 allowed
  tokens; raise max_tokens to continue`.

## Sandboxed implementation and approval

A team agreement no longer produces prose only. Builder agents answer with a
concrete action list (workspace reads, file contents, commands) and nothing runs
until the operator approves exactly that list.

- **Workspace** — `<data>/workspaces/<task-id>/`, created on first use: before the
  team deliberates when a project folder was given, otherwise when the first
  approved action runs.
- **Existing project** — pass `"project": "C:/code/my-game"` to `POST /v1/tasks`,
  `run --project <folder>` on the CLI, or type it in the window's **Project
  folder** field. The folder is copied into the task workspace before the team
  deliberates, so builders start from real code instead of an empty directory.
  The copy takes regular files only: every `.git` directory, symlinks and
  anything inside the harness data directory are skipped, and a project larger
  than 2,000 files or 20 MB is refused instead of copied. A missing folder, a
  file, or the data directory itself is rejected with a `400 bad_project` at
  submission, and the copy is announced as a `project.copied` event with the
  file count.
- **Approval** — `POST /v1/tasks` and `POST /v1/builds` take `"approval"`:
  `"ask"` (default) gates every action, `"policy"` applies a per-tool policy, and
  `"auto"` approves the whole batch unattended (what `run/build --wait` needs).
  The browser UI defaults to `policy`, which is also what the window's
  **Sandbox actions** selector offers first.
- **Per-tool policy** — under `policy`, workspace reads and allowlisted test or
  lint commands (`pytest`, `python -m unittest|pytest|ruff|mypy|flake8|pylint|doctest`,
  `npm test`, `npm run test|lint|typecheck|check`, `bun test`, `deno test|lint|check`,
  `cargo test|check|clippy`, `go test|vet`, `dotnet test`, `make test|lint|check`,
  `node --test`) run without asking, while file writes and every other command —
  installs, `git`, `curl`, bare interpreter calls, any argv naming a URL or an
  install/update/push verb — still pause in `awaiting_approval`. A mixed list
  prompts only for the actions that need you; the rest are announced as
  `approval.auto`. Decide with
  `POST /v1/tasks/{id}/approval {"decision": "approve" | "reject"}`. A test or
  lint command can still run project code that reaches the network; the policy
  is about the command, not about what the tested code does.
- **Who asks** — the window shows its approval card; `attach` and `run` prompt
  in a terminal; `run/build --wait` needs `--approve auto` because it cannot
  answer.
- **Rejection** — status `rejected`, nothing is written or run, and no build is
  delivered. Approval times out after `COOPAGENTS_APPROVAL_TIMEOUT` (600 s).
- **The diff is the review** — every `write_file` action in the approval prompt
  carries a unified diff against the file it will replace (`/dev/null` for a new
  file), capped at 20,000 characters per file and 60,000 per task. The window
  shows each diff under its action; `attach` prints them before it asks.
  Approving a list is therefore approving the actual change, not a path.
- **No stale prompts** — a timeout marks the approval `expired` and a cancel marks
  it `cancelled`, so the record never stays `pending`; approving a finished task
  returns `409`. A task that saved a checkpoint is **resumed** after a crash or
  restart from its last saved step (a proposal already posted, agreed
  implementations, reviews or checks already paid for), keeping the usage it had
  spent and asking for approval again only if that is where it stopped; tasks
  with no checkpoint are marked `failed` with "the server restarted" as their
  error, and `COOPAGENTS_RESUME=0` restores that fail-everything recovery.
  Because of that recovery a data directory has exactly one owner: the server
  holds an OS lock on `<data>/runtime.lock`, and a second `serve`/window on the
  same directory refuses to start ("another CoopAgents server is already using
  …") instead of failing the first server's live tasks. The running server
  records its URL in `<data>/endpoint.json`; a second `gui`/`window` on the same
  data directory health-checks that URL and attaches to the running server
  instead of failing to start. The lock is released when the server stops or its
  process dies.
- **Confinement** — reads and writes are confined to the workspace (no absolute
  paths, no `..` escapes), commands are argv lists without a shell, with a
  scrubbed environment, only from an allowlist (`COOPAGENTS_ALLOWED_COMMANDS`),
  60 s default timeout. Caps: reads 128 KiB per file with a 512 KiB budget per
  task, writes 512 KiB per file, 200 files, 40 actions per task.
- **Tools** — `read_file`, `write_file` and `run`; reads are listed in the same
  approval prompt as writes and commands, so inspecting files is gated too.
- **Limits** — this is not an OS sandbox. An allowed interpreter can still reach
  the network and paths outside the workspace; run the server as a low-privilege
  user or in a container if that matters.

## Committing the agreed work (Git and pull requests)

A finished, checked task can become a branch instead of just a workspace. Tick
**Commit a branch after checks** in the window, pass `--git` to `run`, or send
`"git": true` to `POST /v1/tasks`. The environment default is
`COOPAGENTS_GIT=1`.

When the task's project folder is a Git repository, the harness clones it into a
throwaway directory, copies the task workspace's files over the clone, and
commits the difference on `coopagents/<task-id>`. The project itself is never
modified: no branch appears there and its working tree is untouched. The result
carries `git` (`branch`, `base`, `commit`, `stat`, `patch`, `pushed`, `pr_url`,
`error`), and `patch` points at a `format-patch` file under
`<data>/patches/`, so the change can be reviewed without a remote.

Pushing and opening a pull request are opt-in:

```bash
COOPAGENTS_GIT=1 COOPAGENTS_GIT_PUSH=1 GITHUB_TOKEN=ghp_... \
  python -m coopagents run "Fix the jump cooldown" --project ./my-game --git
```

With `COOPAGENTS_GIT_PUSH=1` the branch is pushed to `origin`, and when the
remote is GitHub and a token is present (`GITHUB_TOKEN` or
`COOPAGENTS_GIT_TOKEN`) a pull request is opened against the project's checked
out branch, with the plan, summary and check results in the body. The token is
used only for that push and API call; it is never written to the task, the
result, the patch or the logs, and the push URL is scrubbed from any error.

Git trouble never fails the task: a missing remote, a refused push or an
unusable repository is recorded in `git.error` while the agreed, checked work
stays in the workspace and its patch.

## API

| method | path | who | purpose |
|---|---|---|---|
| GET | `/health` | anyone | liveness |
| GET | `/v1/whoami` | any key | which agent/client this key is |
| GET | `/v1/agents` | any key | the team |
| POST | `/v1/agents` | client | register an agent (returns its access key once) |
| PATCH | `/v1/agents/{id}` | client | enable/disable, role, model, endpoint, provider key |
| POST | `/v1/agents/test` | client | test a provider config (`role`, `provider`, `base_url`, `model`, `provider_key`) before saving |
| POST | `/v1/agents/{id}/test` | client | test a saved agent; its stored key is used unless a new one is sent |
| GET | `/v1/tasks` | any key | past tasks, newest first (`limit`) |
| POST | `/v1/tasks` | client | `{prompt, agents?, rounds?, wait?, approval?, callback_url?}` |
| POST | `/v1/tasks/{id}/approval` | client | `{decision: "approve"|"reject", comment?}` for the pending tool actions |
| GET | `/v1/tasks/{id}` | any key | status, phase, consensus, result |
| GET | `/v1/tasks/{id}/room` | any key | messages, votes, consensus (what agents read) |
| POST | `/v1/tasks/{id}/messages` | agent | `{kind, text, proposal_id?}` |
| POST | `/v1/tasks/{id}/votes` | agent | `{proposal_id, decision, comment?}` |
| GET | `/v1/tasks/{id}/events` | any key | durable event log, long-poll with `since`/`timeout` |
| GET | `/v1/tasks/{id}/stream` | any key | server-sent events: replay from `since`/`Last-Event-ID`, then live, ends with `event: done` |
| OPTIONS | any | none | CORS preflight, answered when `COOPAGENTS_CORS` is set |
| POST | `/v1/tasks/{id}/cancel` | client | stop a run |
| POST | `/v1/builds` | client | `{name, target, payload, deliver?, rounds?, wait?}` |
| GET | `/v1/builds`, `/v1/builds/{id}` | any key | builds and their manifests |
| POST | `/v1/builds/{id}/deliver` | client | push a finished build to the game server |
| GET | `/v1/connections` | client | saved connections (tokens masked) and the known sites |
| POST | `/v1/connections` | client | `{id?, service, label?, account?, base_url?, token?}`; a blank token keeps the saved one |
| POST | `/v1/connections/test` | client | ask the site who a token belongs to, without saving |
| POST | `/v1/connections/{id}/remove` | client | delete the entry and its token |

Errors are always `{"error": {"code": "...", "message": "..."}}` with a proper
HTTP status (401 no key, 403 wrong key kind, 404, 409, 400).

## Run it online (remote harness)

The harness is a server: run it on the box that should do the work and attach
from anywhere. OpenCode-style, the server owns the sessions (tasks), the agent
turns and the event history; clients only send commands and read streams.

```bash
# on the server / game box
COOPAGENTS_HOST=0.0.0.0 python -m coopagents serve --port 8765 \
  --public-url https://agents.example.com

# from a laptop, terminal client attached to a running session
python -m coopagents attach <task-id> --server https://agents.example.com --key sk-cl-...
python -m coopagents run "Fix the jump height" --server https://agents.example.com --key sk-cl-...
```

`attach` prints the room history, then streams new proposals, votes and
implementations over SSE as they happen. The window drives the server on this
machine; for a team on another host, use `attach` or open that server's `/ui`
in a browser.

With Docker:

```bash
docker build -t coopagents .
docker run -d --name coopagents -p 8765:8765 -v coopagents-data:/data coopagents
docker exec coopagents python -m coopagents keys   # operator + agent keys
```

`registry.json` and `state.db` live on the `/data` volume, so keys and session
history survive restarts.

For the public internet, terminate TLS at a reverse proxy and forward to the
server (SSE needs buffering off):

```caddy
agents.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

```nginx
location / {
    proxy_pass http://127.0.0.1:8765;
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

Browser clients need the origin allowed: set `COOPAGENTS_CORS=https://your.app`
(off by default). Every `/v1` route still requires a key, so a proxy does not
replace authentication. `GET /health` is the unauthenticated liveness probe used
by the image healthcheck.

Remote clients can resume a dropped stream by sending `Last-Event-ID` (or
`?since=`); the event log is durable, so nothing is lost while disconnected.

## Connecting a game server or cloud

Set these for the server (environment or `.env` in the project root):

```bash
GAME_SERVER_URL=https://game.example.com/api/agent-builds
GAME_SERVER_KEY=<server-issued key>
COOPAGENTS_HOST=0.0.0.0        # bind for remote agents
COOPAGENTS_PORT=8765
COOPAGENTS_WORKERS=6           # parallel agent calls
COOPAGENTS_HOME=/srv/coopagents  # where registry.json and state.db live
COOPAGENTS_PROVIDER_TIMEOUT=180  # per model call, seconds
COOPAGENTS_PROVIDER_ATTEMPTS=3   # 1-6, retries on 429/5xx/network
COOPAGENTS_PROVIDER_BACKOFF=1    # first retry delay, doubles each attempt
COOPAGENTS_RESUME=1              # resume checkpointed tasks after a restart
COOPAGENTS_GIT=0                 # default for the per-task commit flag
COOPAGENTS_GIT_PUSH=0            # push the branch (needs an origin, maybe a token)
GITHUB_TOKEN=                    # opens a pull request when set with a push
```

A finished build is POSTed as `application/json` with `X-API-Key`:

```json
{
  "kind": "coopagents.build",
  "version": "0.1.0",
  "build": {"id": "...", "name": "jump-tweak", "target": "game-server",
            "status": "done", "consensus": {"reached": true, "approved": ["..."]}},
  "summary": "...", "plan": "...", "implementations": [{"agent": "builder", "text": "..."}],
  "checks": [{"reviewer": "critic", "verdict": "accept", "score": 0.82}],
  "payload": {"jump_height": 1.4},
  "environment": {"agents": ["planner", "researcher", "builder", "critic"],
                  "target": "game-server"}
}
```

Failed deliveries are recorded on the build (`delivery.ok`, `status`, `error`,
`attempts`) and retried up to three times with backoff; `deliver` on the endpoint
retries manually. Per-task `callback_url` receives the result the same way.

The window and `attach` use exactly this API, so a team running on a game server
or in the cloud can be watched from anywhere with `attach` (or that server's
`/ui` in a browser).

## Layout

```
coopagents/config.py     settings, agent registry, per-agent/per-client keys
coopagents/providers.py  local stand-in + OpenAI-compatible provider (own key per agent)
coopagents/harness.py    deliberation: propose → read room → vote → unanimity → implement
coopagents/server.py     stdlib HTTP API, SSE + long-poll events, consensus gate, delivery
coopagents/sandbox.py    per-task workspace: confined writes, allowlisted commands
coopagents/store.py      SQLite: tasks, room messages, votes, events, approvals
coopagents/webui.py      browser UI: one accessible HTML page served by the API
coopagents/window.py     that page in its own window: pywebview, or Chrome/Edge --app
coopagents/applog.py     rotating log file and the dialog a fatal error opens
coopagents/update.py     the GitHub release check: version compare, one look a day
coopagents/doctor.py     a secret-free description of the install, and its bundle
coopagents/gitops.py     agreed result → branch, patch, optional push and pull request
coopagents/cli.py        serve / window / attach / run / build / deliver / doctor / update / keys / gui
packaging/               app entry, installer, uninstaller, build stamp, signing
Dockerfile               remote server image (no desktop window)
tests/                   unanimity gate, API keys, SSE, delivery
```

State lives in `data/` (`registry.json`, `state.db`) and is git-ignored.

## Tests

```bash
python -m unittest discover -s tests -v
```

They cover the offline provider, provider retries/backoff/timeouts with a stub
HTTP endpoint, per-agent failure isolation (voter, planner and builder outages),
the unanimity gate (including that a rejecting agent prevents any implementation),
workspace path/command confinement, the
approval gate (approve runs the actions, reject writes nothing), API-key
enforcement, agent-authored room messages, the SSE stream, CORS opt-in,
delivery to a stub game server, and the browser UI (served without a key, with
its labels and live regions, and without leaking any key), and the window wrapper
(the key travels in the fragment, the app-mode command hides browser chrome, and
closing the window stops or keeps the server according to the command), the
upgrade-safe installer (a running app is reported before anything changes, the
old install comes back if a swap fails, a `.env` survives, an older setup is
refused, a package whose hash or publisher does not match is refused, and the
replaced version can be rolled back to), build provenance (source hashing and
the staleness check), the update check (version comparison, the daily cache, and
that an unnamed repository is never guessed), and doctor (the report and its
bundle carry no key).
