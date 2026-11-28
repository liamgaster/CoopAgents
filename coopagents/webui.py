"""The browser UI: one HTML page served by the API itself.

It talks to the same `/v1` routes as every other client, so there is no build
step and no dependency beyond the standard library. The point of this page is
accessibility: real form labels, landmarks, live regions and native controls,
which screen readers such as NVDA handle well.
"""

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CoopAgents</title>
<link rel="icon" id="app-icon">
<style>
  :root {
    color-scheme: light dark;
    --bg: #fbfbfd;
    --panel: #ffffff;
    --ink: #18181b;
    --muted: #52525b;
    --line: #d4d4d8;
    --accent: #1d4ed8;
    --ok: #15803d;
    --bad: #b91c1c;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #111113;
      --panel: #1b1b1f;
      --ink: #f4f4f5;
      --muted: #a1a1aa;
      --line: #3f3f46;
      --accent: #93c5fd;
      --ok: #4ade80;
      --bad: #fca5a5;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  .skip {
    position: absolute;
    left: -9999px;
    top: 0;
    background: var(--panel);
    padding: 8px 12px;
    z-index: 10;
  }
  .skip:focus { left: 8px; top: 8px; }
  header {
    padding: 16px 20px;
    border-bottom: 1px solid var(--line);
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: baseline;
  }
  header h1 { font-size: 1.35rem; margin: 0; }
  header p { margin: 0; color: var(--muted); }
  main { max-width: 1040px; margin: 0 auto; padding: 20px; }
  section, form { margin: 0 0 24px; }
  h2 { font-size: 1.1rem; margin: 0 0 10px; }
  h3 { font-size: 1rem; margin: 16px 0 8px; }
  label { display: block; font-weight: 600; margin: 12px 0 4px; }
  .hint { color: var(--muted); font-size: .9rem; margin: 2px 0 8px; }
  input, textarea, select {
    font: inherit;
    color: inherit;
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 9px 10px;
    min-height: 44px;
    width: 100%;
    max-width: 520px;
  }
  textarea { min-height: 84px; resize: vertical; }
  button {
    font: inherit;
    min-height: 44px;
    padding: 9px 14px;
    border-radius: 6px;
    border: 1px solid var(--line);
    background: var(--panel);
    color: var(--ink);
    cursor: pointer;
  }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  @media (prefers-color-scheme: dark) { button.primary { color: #111; } }
  button:disabled { opacity: .55; cursor: default; }
  a.button {
    display: inline-flex;
    align-items: center;
    min-height: 44px;
    padding: 9px 14px;
    border-radius: 6px;
    border: 1px solid var(--line);
    background: var(--panel);
    color: var(--ink);
  }
  :focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
  .row { display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end; }
  .row > div { flex: 0 1 auto; }
  .row input, .row select { max-width: 180px; }
  .card {
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 14px 16px;
    box-shadow: 0 1px 2px rgb(0 0 0 / 4%);
  }
  main { padding-top: 16px; }
  .notice {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: baseline;
    margin: 0 0 20px;
    padding: 10px 14px;
    border: 1px solid var(--line);
    border-left: 4px solid var(--accent);
    border-radius: 8px;
    background: var(--panel);
  }
  .tasks { list-style: none; margin: 0; padding: 0; }
  .tasks li { border-top: 1px solid var(--line); padding: 10px 0; }
  .tasks li:first-child { border-top: 0; }
  .tasks > li > button { width: 100%; text-align: left; }
  .tasks h3 { margin: 0 0 2px; font-size: 1rem; }
  .agents { list-style: none; margin: 0; padding: 0; }
  .agents li { border-top: 1px solid var(--line); padding: 12px 0; }
  .agents li:first-child { border-top: 0; }
  .agents h3 { margin: 0 0 2px; }
  .agents .actions { margin-top: 8px; }
  .check { min-height: 24px; width: 24px; max-width: 24px; }
  .pill {
    display: inline-block;
    font-size: .8rem;
    color: var(--muted);
    border: 1px solid var(--line);
    border-radius: 999px;
    padding: 1px 8px;
    margin-left: 8px;
    vertical-align: 1px;
  }
  ol.log, ol.room { margin: 0; padding-left: 22px; }
  ol.log li, ol.room li { margin: 0 0 8px; }
  .meta { color: var(--muted); font-size: .85rem; }
  .entry { white-space: pre-wrap; overflow-wrap: anywhere; }
  .diff {
    background: var(--panel); border: 1px solid var(--line); border-radius: 6px;
    padding: 8px; margin: 6px 0 0; overflow: auto; max-height: 340px;
    font-size: .8rem; line-height: 1.35; white-space: pre;
  }
  .live { display: grid; gap: 8px; }
  .live h4 { margin: 0 0 2px; font-size: .85rem; color: var(--muted); font-weight: 600; }
  .live pre { margin: 0; max-height: 140px; overflow: auto; white-space: pre-wrap; }
  .inline-check { font-weight: 400; display: flex; align-items: center; gap: 6px; }
  dl.facts { display: grid; grid-template-columns: max-content 1fr; gap: 4px 16px; }
  dl.facts dt { font-weight: 600; }
  dl.facts dd { margin: 0; overflow-wrap: anywhere; }
  .ok { color: var(--ok); }
  .bad { color: var(--bad); }
  .actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 12px; }
  .error { color: var(--bad); font-weight: 600; }
  [hidden] { display: none !important; }
  /* top-level web-app navigation */
  nav.app-nav {
    display: flex; flex-wrap: nowrap; gap: 6px; overflow-x: auto; scrollbar-width: thin;
    padding: 10px 20px; border-bottom: 1px solid var(--line);
    background: var(--bg); position: sticky; top: 0; z-index: 5;
    max-width: 1040px; margin: 0 auto; width: 100%;
  }
  nav.app-nav button {
    flex: 0 0 auto; white-space: nowrap;
    background: transparent; border: 1px solid transparent; border-radius: 999px;
    padding: 8px 14px; min-height: 40px; font-weight: 600;
    color: var(--muted); cursor: pointer;
  }
  nav.app-nav button:hover { color: var(--ink); background: var(--panel); }
  nav.app-nav button[aria-selected="true"] {
    color: var(--bg); background: var(--accent); border-color: var(--accent);
  }
  nav.app-nav button:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
  .view { display: none; }
  .view.active { display: block; }
  /* improved logs / thinking */
  .pane {
    border: 1px solid var(--line); border-radius: 8px; background: var(--panel);
    max-height: 340px; overflow: auto; padding: 10px 12px;
  }
  ol.log.pane { padding-left: 12px; }
  ol.log li {
    display: flex; gap: 8px; align-items: baseline; margin: 0 0 6px;
    font: .85rem/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  ol.log .log-time { color: var(--muted); flex: 0 0 auto; font-variant-numeric: tabular-nums; }
  ol.log .log-kind {
    flex: 0 0 auto; font-size: .72rem; font-weight: 700; letter-spacing: .02em;
    color: var(--muted); background: var(--bg); border: 1px solid var(--line);
    border-radius: 4px; padding: 0 5px;
  }
  ol.log .log-text { flex: 1 1 auto; overflow-wrap: anywhere; white-space: pre-wrap; }
  ol.log li[data-kind="error"] .log-kind { color: var(--bad); border-color: var(--bad); }
  ol.log li[data-kind="agent.start"] .log-kind,
  ol.log li[data-kind="approval"] .log-kind { color: var(--accent); border-color: var(--accent); }
  .live { display: grid; gap: 10px; }
  .thinking {
    border: 1px solid var(--line); border-left: 3px solid var(--accent);
    border-radius: 8px; background: var(--bg); padding: 8px 10px;
  }
  .thinking h4 {
    margin: 0 0 6px; font-size: .8rem; font-weight: 600; color: var(--accent);
    display: flex; gap: 8px; align-items: baseline;
  }
  .thinking .call {
    font: .7rem/1.4 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    color: var(--muted); border: 1px solid var(--line); border-radius: 4px; padding: 0 5px;
  }
  .thinking pre {
    margin: 0; max-height: 220px; overflow: auto; white-space: pre-wrap;
    overflow-wrap: anywhere; font: .85rem/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
</style>
</head>
<body>
<a class="skip" href="#main">Skip to main content</a>
<header>
  <h1>CoopAgents</h1>
  <p id="connection-status" role="status" aria-live="polite">Not connected</p>
</header>

<main id="main">
  <section id="auth-panel" aria-labelledby="auth-heading">
    <h2 id="auth-heading">Connect to the local server</h2>
    <p class="hint">Paste the operator (client) key printed by the server, or open
      this page with <code>#key=…</code> to fill it in.</p>
    <form id="auth-form" novalidate>
      <label for="api-key">Operator key</label>
      <input id="api-key" type="password" autocomplete="off" spellcheck="false" required>
      <div class="actions">
        <button class="primary" type="submit">Connect</button>
      </div>
      <p id="auth-error" class="error" role="alert" hidden></p>
    </form>
  </section>

  <div id="app" hidden>
    <nav class="app-nav" aria-label="Primary">
      <button type="button" data-view="home" aria-selected="true">Home</button>
      <button type="button" data-view="connections" aria-selected="false">Connections</button>
      <button type="button" data-view="settings" aria-selected="false">Settings</button>
      <button type="button" data-view="task" id="nav-task" aria-selected="false" hidden>Task</button>
    </nav>
    <p id="update-notice" class="notice" role="status" aria-live="polite" hidden></p>
    <div id="view-settings" class="view">
    <section class="card" aria-labelledby="agents-heading">
      <h2 id="agents-heading">Agents</h2>
      <p class="hint">Point an agent at a real model here; only enabled agents take
        part in a new task. A test is one real model call and may cost tokens.</p>
      <p id="agents-status" role="status" aria-live="polite"></p>
      <p id="agents-empty" class="hint" hidden>No agents are configured yet.</p>
      <ul id="agent-list" class="agents" aria-label="Agents"></ul>

      <h3 id="agent-form-heading">Add an agent</h3>
      <form id="agent-form" novalidate>
        <input id="agent-edit-id" type="hidden" value="">
        <label for="agent-name">Name</label>
        <input id="agent-name" type="text" autocomplete="off" required>
        <div class="row">
          <div>
            <label for="agent-role">Role</label>
            <select id="agent-role">
              <option value="planner">Planner</option>
              <option value="researcher">Researcher</option>
              <option value="builder">Builder</option>
              <option value="critic">Critic</option>
            </select>
          </div>
          <div>
            <label for="agent-provider">Provider</label>
            <select id="agent-provider">
              <option value="local">Local (offline)</option>
              <option value="openai">OpenAI-compatible</option>
              <option value="opencode">OpenCode Zen</option>
            </select>
          </div>
          <div>
            <label for="agent-enabled">Enabled</label>
            <input id="agent-enabled" class="check" type="checkbox" checked>
          </div>
        </div>
        <label for="agent-model">Model</label>
        <input id="agent-model" type="text" list="agent-model-options"
          autocomplete="off" spellcheck="false"
          placeholder="local-v1, gpt-6-luna or an OpenCode Zen model id">
        <datalist id="agent-model-options"></datalist>
        <label for="agent-base-url">Base URL</label>
        <input id="agent-base-url" type="url" autocomplete="off" spellcheck="false"
          placeholder="https://api.openai.com/v1">
        <p class="hint">Leave blank for the provider default:
          https://api.openai.com/v1 for an OpenAI-compatible endpoint,
          https://opencode.ai/zen/v1 for OpenCode Zen.</p>
        <label for="agent-provider-key">Model API key</label>
        <input id="agent-provider-key" type="password" autocomplete="off" spellcheck="false">
        <p id="agent-key-row" class="hint" hidden><a id="agent-key-link"
          href="https://platform.openai.com/api-keys" target="_blank"
          rel="noopener noreferrer">Sign in and copy this provider's API key</a></p>
        <p id="agent-key-hint" class="hint">Stored on this machine only and never shown
          again after saving.</p>
        <div class="actions">
          <button class="primary" type="submit" id="agent-save">Add agent</button>
          <button type="button" id="agent-test">Test these settings</button>
          <button type="button" id="agent-cancel" hidden>Stop editing</button>
        </div>
        <p id="agent-form-error" class="error" role="alert" hidden></p>
      </form>
      <p id="agent-test-result" role="status" aria-live="polite"></p>
    </section>

    <section class="card" aria-labelledby="providers-heading">
      <h2 id="providers-heading">Connect a model provider</h2>
      <p class="hint">Sign in on the provider's own page, copy an API key, paste it
        here and every agent uses that provider from its next call. Each row's
        button opens the page that issues the key.</p>
      <p id="providers-status" role="status" aria-live="polite"></p>
      <ul id="provider-list" class="agents" aria-label="Providers"></ul>
    </section>

    </div>
    <div id="view-home" class="view active">
    <section class="card" aria-labelledby="new-task-heading">
      <h2 id="new-task-heading">Start a task</h2>
      <form id="task-form">
        <label for="task-prompt">What do you want done?</label>
        <textarea id="task-prompt" rows="3" required></textarea>
        <label for="task-project">Project folder <span class="hint">(optional, copied into the task workspace)</span></label>
        <input id="task-project" type="text" autocomplete="off" spellcheck="false">
        <div class="row">
          <div>
            <label for="task-rounds">Rounds</label>
            <input id="task-rounds" type="number" min="1" max="5" value="2">
          </div>
          <div>
            <label for="task-strategy">How agents work</label>
            <select id="task-strategy">
              <option value="split" selected>Split the plan's steps between agents</option>
              <option value="focus">Every agent takes the whole task</option>
            </select>
          </div>
          <div>
            <label for="task-approval">Sandbox actions</label>
            <select id="task-approval">
              <option value="policy" selected>Ask for writes; auto-approve reads and tests</option>
              <option value="ask">Ask me first for everything</option>
              <option value="auto">Approve everything (unattended)</option>
            </select>
          </div>
          <div>
            <label for="task-git">Git</label>
            <label class="inline-check" for="task-git">
              <input id="task-git" type="checkbox"> Commit a branch
            </label>
          </div>
          <div>
            <button class="primary" type="submit">Start task</button>
          </div>
        </div>
        <p id="task-error" class="error" role="alert" hidden></p>
      </form>
    </section>

    <section class="card" aria-labelledby="tasks-heading">
      <h2 id="tasks-heading">Recent tasks</h2>
      <button id="refresh-tasks" type="button">Refresh lists</button>
      <p id="tasks-empty" class="hint">No tasks yet.</p>
      <ul id="task-list" class="tasks" aria-label="Tasks"></ul>
    </section>

    <section class="card" aria-labelledby="builds-heading">
      <h2 id="builds-heading">Builds</h2>
      <p class="hint">A build is a task whose agreed result is delivered to the game
        server as a manifest. Only an agreed build can be delivered.</p>
      <p id="builds-status" role="status" aria-live="polite"></p>
      <p id="builds-empty" class="hint">No builds yet.</p>
      <ul id="build-list" class="tasks" aria-label="Builds"></ul>

      <h3 id="build-form-heading">New build</h3>
      <form id="build-form" novalidate>
        <div class="row">
          <div>
            <label for="build-name">Name</label>
            <input id="build-name" type="text" autocomplete="off" required>
          </div>
          <div>
            <label for="build-target">Target</label>
            <input id="build-target" type="text" autocomplete="off" value="game-server">
          </div>
          <div>
            <label for="build-rounds">Rounds</label>
            <input id="build-rounds" type="number" min="1" max="5" value="2">
          </div>
          <div>
            <label class="inline-check" for="build-deliver">
              <input id="build-deliver" class="check" type="checkbox"> Deliver
            </label>
          </div>
        </div>
        <label for="build-payload">Payload (JSON)</label>
        <textarea id="build-payload" rows="4" spellcheck="false">{}</textarea>
        <p class="hint">Sent with the build request; it is included in the agents'
          prompt and in the delivered manifest.</p>
        <div class="actions">
          <button class="primary" type="submit">Start build</button>
        </div>
        <p id="build-error" class="error" role="alert" hidden></p>
      </form>
    </section>

    </div>
    <div id="view-connections" class="view">
    <section class="card" aria-labelledby="connections-heading">
      <h2 id="connections-heading">Connections</h2>
      <p class="hint">GitHub, GitLab, Notion, Slack, Google Drive or another site, with
        the token that reaches it. Tokens stay in this data folder, are never sent
        to the API, and are shown masked.</p>
      <p id="connections-status" role="status" aria-live="polite"></p>
      <p id="connections-empty" class="hint">No connections yet.</p>
      <ul id="connection-list" class="agents" aria-label="Connections"></ul>

      <h3 id="connection-form-heading">Add a connection</h3>
      <form id="connection-form" novalidate>
        <input id="connection-id" type="hidden" value="">
        <div class="row">
          <div>
            <label for="connection-service">Site</label>
            <select id="connection-service"></select>
          </div>
          <div>
            <label for="connection-label">Label</label>
            <input id="connection-label" type="text" autocomplete="off"
              placeholder="work">
          </div>
          <div>
            <label for="connection-account">Account</label>
            <input id="connection-account" type="text" autocomplete="off"
              placeholder="filled in by Test">
          </div>
        </div>
        <label for="connection-base-url">Base URL</label>
        <input id="connection-base-url" type="url" autocomplete="off"
          spellcheck="false" placeholder="https://api.github.com">
        <p class="hint">Leave blank for the site's default; required for “Other site”.</p>
        <label for="connection-token">Token</label>
        <input id="connection-token" type="password" autocomplete="off"
          spellcheck="false">
        <p id="connection-token-hint" class="hint">Stored on this machine and never
          shown again after saving.</p>
        <div class="actions">
          <button class="primary" type="submit" id="connection-save">Add connection</button>
          <button type="button" id="connection-test">Test these settings</button>
          <button type="button" id="connection-cancel" hidden>Stop editing</button>
        </div>
        <p id="connection-form-error" class="error" role="alert" hidden></p>
      </form>
      <p id="connection-test-result" role="status" aria-live="polite"></p>
    </section>
    </div>

    <div id="view-task" class="view">
    <section id="task-view" class="card" aria-labelledby="task-heading" hidden>
      <h2 id="task-heading">Task</h2>
      <p id="task-status" role="status" aria-live="polite"></p>
      <dl class="facts">
        <dt>Phase</dt><dd id="task-phase"></dd>
        <dt>Strategy</dt><dd id="task-strategy-fact"></dd>
        <dt>Project</dt><dd id="task-project"></dd>
        <dt>Workspace</dt><dd id="task-workspace"></dd>
      </dl>
      <h3>Request</h3>
      <p id="task-prompt-text" class="entry"></p>
      <div class="actions">
        <button id="cancel-task" type="button">Cancel task</button>
      </div>

      <section id="approval-panel" hidden aria-labelledby="approval-heading">
        <h3 id="approval-heading">Sandbox actions waiting for approval</h3>
        <p class="hint">Writes and commands outside the auto-approve policy wait here; they will run inside <span id="approval-workspace"></span>.</p>
        <ul id="approval-actions" aria-label="Actions"></ul>
        <div class="actions">
          <button id="approve" class="primary" type="button">Approve these actions</button>
          <button id="reject" type="button">Reject</button>
        </div>
      </section>

      <h3>Room transcript</h3>
      <ol id="room" class="room" aria-label="Messages from the team"></ol>
      <p id="room-empty" class="hint">Nothing said yet.</p>

      <h3>Event log</h3>
      <ol id="log" class="log pane" aria-label="Server events"></ol>

      <h3>Thinking</h3>
      <p id="live-empty" class="hint">Nothing streaming yet.</p>
      <div id="live" class="live" aria-label="Live model output"></div>
      <section id="result-section" hidden aria-labelledby="result-heading">
        <h3 id="result-heading">Result</h3>
        <p id="result-summary" class="entry"></p>
        <h4>Plan checks</h4>
        <ul id="result-checks" aria-label="Plan checks"></ul>
        <p id="checks-empty" class="hint">No checks ran.</p>
        <h4>Sandbox actions</h4>
        <ul id="result-sandbox" aria-label="Sandbox actions"></ul>
        <p id="sandbox-empty" class="hint">Nothing ran in the sandbox.</p>
      </section>
    </section>
    </div>
    </div>
</main>

<script>
"use strict";
const $ = (id) => document.getElementById(id);
const KEY_STORE = "coopagents.key";
let apiKey = "";
let currentTask = null;
let eventSince = 0;
let roomSince = 0;
let poller = null;
let terminal = new Set(["done", "failed", "cancelled", "no_consensus", "rejected"]);
const APP_TITLE = "CoopAgents";
let waiting = 0;
let waitingTimer = null;

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (name === "class") node.className = value;
    else if (name === "text") node.textContent = value;
    else node.setAttribute(name, value);
  }
  for (const child of children) {
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      "X-API-Key": apiKey,
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
  });
  let data = {};
  try { data = await response.json(); } catch (error) { data = {}; }
  if (!response.ok) {
    const message = (data.error && data.error.message) || `HTTP ${response.status}`;
    throw new Error(message);
  }
  return data;
}

function showError(node, message) {
  node.textContent = message || "";
  node.hidden = !message;
}

function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

function setConnection(text) { $("connection-status").textContent = text; }

// ------------------------------------------------------------ update notice
// The server caches the last check, so this costs no request to GitHub: it
// only says a newer release exists and links to its page. Installing it stays
// a deliberate act.
async function loadUpdate() {
  const node = $("update-notice");
  if (!node) return;
  try {
    const data = await api("/v1/update");
    const info = data.update || {};
    if (info.status !== "update") {
      node.hidden = true;
      return;
    }
    node.replaceChildren(document.createTextNode(`CoopAgents ${info.latest} is available. `));
    if (info.url) {
      const link = document.createElement("a");
      link.href = info.url;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = "Open the release page";
      node.append(link);
    }
    if (info.asset && info.asset.url) {
      const install = document.createElement("button");
      install.type = "button";
      install.className = "primary";
      install.textContent = "Install now";
      install.addEventListener("click", async () => {
        install.disabled = true;
        install.textContent = "Downloading…";
        try {
          const done = await api("/v1/update/install", { method: "POST" });
          node.replaceChildren(document.createTextNode(
            done.message || "The setup is open. Close CoopAgents to finish the update.",
          ));
        } catch (error) {
          install.disabled = false;
          install.textContent = "Install now";
          node.append(document.createTextNode(" " + error.message));
        }
      });
      node.append(install);
    }
    node.hidden = false;
  } catch (error) {
    node.hidden = true;
  }
}

// ------------------------------------------------- approval notifications
// The approval card itself is untouched: these only change the window title
// and the icon/badge, so a task waiting for an operator is noticed while the
// window is behind another one.
function waitingIcon(count) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 64;
  const ctx = canvas.getContext("2d");
  if (!ctx) return "";
  ctx.fillStyle = "#1f4e79";
  ctx.beginPath();
  ctx.arc(32, 32, 30, 0, Math.PI * 2);
  ctx.fill();
  if (count > 0) {
    ctx.fillStyle = "#c0392b";
    ctx.beginPath();
    ctx.arc(46, 18, 17, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = "#ffffff";
    ctx.font = "bold 24px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(count > 9 ? "9+" : String(count), 46, 19);
  }
  return canvas.toDataURL("image/png");
}

function paintWaiting(count) {
  const changed = count !== waiting;
  waiting = count;
  document.title = count
    ? `(${count}) CoopAgents — ${count === 1 ? "1 task needs" : count + " tasks need"} approval`
    : APP_TITLE;
  if (changed) {
    const icon = $("app-icon");
    if (icon) icon.href = waitingIcon(count);
  }
  const badge = navigator.setAppBadge || navigator.setClientBadge;
  const clear = navigator.clearAppBadge || navigator.clearClientBadge;
  try {
    if (count > 0 && badge) badge.call(navigator, count);
    else if (!count && clear) clear.call(navigator);
  } catch (error) {
    // Badging needs an installed or supporting browser; the title still shows it.
  }
}

async function refreshWaiting() {
  try {
    const data = await api("/v1/tasks?limit=50");
    const count = (data.tasks || []).filter(
      (task) => task.approval
        && task.approval.status === "pending"
        && !terminal.has(task.status),
    ).length;
    if (count !== waiting) paintWaiting(count);
  } catch (error) {
    // Offline: keep the last count rather than pretending nothing waits.
  }
}

function watchWaiting() {
  if (waitingTimer) return;
  refreshWaiting();
  waitingTimer = setInterval(refreshWaiting, 5000);
}

// ----------------------------------------------------------- views
function showView(name) {
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  const target = document.getElementById(`view-${name}`);
  if (target) target.classList.add("active");
  document.querySelectorAll(".app-nav button").forEach((b) => {
    b.setAttribute("aria-selected", b.dataset.view === name ? "true" : "false");
  });
}

// ----------------------------------------------------------- connecting
async function connect(key) {
  apiKey = key.trim();
  if (!apiKey) { showError($("auth-error"), "Enter the operator key."); return; }
  try {
    const who = await api("/v1/whoami");
    sessionStorage.setItem(KEY_STORE, apiKey);
    $("auth-panel").hidden = true;
    $("app").hidden = false;
    showView("home");
    setConnection(`Connected as ${who.principal.name || who.principal.id}`);
    showError($("auth-error"), "");
    await loadProviders();
    await loadAgents();
    await loadTasks();
    await loadBuilds();
    await loadConnections();
    await loadUpdate();
    watchWaiting();
    $("task-prompt").focus();
  } catch (error) {
    setConnection("Not connected");
    showError($("auth-error"), `Could not connect: ${error.message}`);
  }
}

async function loadTasks() {
  try {
    const data = await api("/v1/tasks?limit=50");
    const list = $("task-list");
    list.replaceChildren();
    $("tasks-empty").hidden = data.tasks.length > 0;
    for (const task of data.tasks) {
      const label = task.prompt.length > 90 ? task.prompt.slice(0, 90) + "…" : task.prompt;
      const button = el("button", {
        type: "button", class: "task-button",
        "aria-label": `${label} — status ${task.status}`,
      }, label, " ", el("span", { class: "pill", text: task.status }));
      button.addEventListener("click", () => selectTask(task.id));
      list.append(el("li", {}, button));
    }
  } catch (error) {
    setConnection(`Could not list tasks: ${error.message}`);
  }
}

// ------------------------------------------------------------ one task
function resetTask() {
  eventSince = 0;
  roomSince = 0;
  $("room").replaceChildren();
  $("log").replaceChildren();
  $("room-empty").hidden = false;
  $("result-section").hidden = true;
  $("approval-panel").hidden = true;
  $("task-error").hidden = true;
  $("live").replaceChildren();
  $("live-empty").hidden = false;
}

function liveAppend(event) {
  const agent = event.agent || "agent";
  let block = $("live").querySelector(`[data-agent="${CSS.escape(agent)}"]`);
  if (!block) {
    const head = el("h4", {}, agent);
    block = el("div", { "data-agent": agent, class: "thinking" }, head,
      el("pre", { class: "entry" }));
    $("live").append(block);
  }
  const call = (event.data && event.data.call) || "";
  const head = block.querySelector("h4");
  let badge = head.querySelector(".call");
  if (call && (!badge || badge.textContent !== call)) {
    if (!badge) head.append(badge = el("span", { class: "call" }));
    badge.textContent = call;
  }
  const pre = block.querySelector("pre");
  const before = pre.textContent;
  const text = (before + String(event.text || "")).slice(-20000);
  pre.textContent = text;
  pre.scrollTop = pre.scrollHeight;
  $("live-empty").hidden = true;
}

function liveReset(agent) {
  const block = $("live").querySelector(`[data-agent="${CSS.escape(agent || "")}"]`);
  if (block) block.remove();
}

async function selectTask(id, focus = true) {
  if (poller) { poller.abort(); poller = null; }
  currentTask = id;
  resetTask();
  const navTask = $("nav-task");
  if (navTask) navTask.hidden = false;
  showView("task");
  $("task-view").hidden = false;
  $("task-heading").textContent = `Task ${id.slice(0, 8)}`;
  if (focus) $("task-heading").setAttribute("tabindex", "-1");
  try {
    const data = await api(`/v1/tasks/${id}`);
    renderTask(data.task);
    const room = await api(`/v1/tasks/${id}/room?since=0`);
    appendMessages(room.messages);
    $("room-empty").hidden = room.messages.length > 0;
    roomSince = room.next || 0;
    if (focus) $("task-heading").focus();
    if (!terminal.has(data.task.status)) watch(id);
  } catch (error) {
    setConnection(`Could not open the task: ${error.message}`);
  }
}

function renderTask(task) {
  $("task-status").textContent = task.status === task.phase
    ? task.status
    : `${task.status} · ${task.phase}`;
  $("task-phase").textContent = task.phase || "—";
  $("task-strategy-fact").textContent = task.strategy === "focus"
    ? "every agent on the whole task" : "steps split between agents";
  $("task-project").textContent = task.project || "—";
  $("task-workspace").textContent = task.workspace || "—";
  $("task-prompt-text").textContent = task.prompt || "";
  $("cancel-task").disabled = terminal.has(task.status);
  renderApproval(task.approval);
}

function renderApproval(approval) {
  const panel = $("approval-panel");
  const pending = approval && approval.status === "pending";
  panel.hidden = !pending;
  if (!pending) return;
  $("approval-workspace").textContent = approval.workspace || "the task workspace";
  const list = $("approval-actions");
  list.replaceChildren();
  for (const action of approval.actions || []) {
    const tool = action.tool || action.kind || "action";
    let text = `${String(tool).replace("_file", "")}: ${action.path || ""}`;
    if (tool === "run") {
      text = `${action.check ? "check" : "run"}: ${(action.argv || []).join(" ")}`;
    }
    const item = el("li", {}, el("code", { text }));
    if (action.diff) {
      item.append(el("pre", { class: "diff", text: String(action.diff) }));
    }
    list.append(item);
  }
}

async function decide(decision) {
  if (!currentTask) return;
  try {
    await api(`/v1/tasks/${currentTask}/approval`, {
      method: "POST",
      body: JSON.stringify({ decision, comment: "from the web UI" }),
    });
    $("approval-panel").hidden = true;
    setConnection(`Approval sent: ${decision}`);
    refreshWaiting();
  } catch (error) {
    setConnection(`Approval failed: ${error.message}`);
  }
}

function appendMessages(messages) {
  const room = $("room");
  for (const message of messages || []) {
    if (!message || roomSince >= message.seq) continue;
    roomSince = message.seq;
    const meta = `${message.author || "unknown"} · ${message.kind || "note"}`;
    room.append(el("li", {},
      el("p", { class: "meta", text: meta }),
      el("p", { class: "entry", text: message.text || "" })));
    $("room-empty").hidden = true;
  }
}

function appendEvents(events) {
  const log = $("log");
  for (const event of events || []) {
    if (!event || eventSince >= event.seq) continue;
    eventSince = event.seq;
    if (event.kind === "agent.token") {
      liveAppend(event);
      continue;
    }
    const kind = event.kind || "event";
    if (kind === "agent.start") liveReset(event.agent);
    const who = event.agent ? `${event.agent}: ` : "";
    const time = event.ts ? new Date(event.ts).toLocaleTimeString() : "";
    const item = el("li", { "data-kind": kind });
    item.append(el("span", { class: "log-time", text: time || "—" }));
    item.append(el("span", { class: "log-kind", text: kind }));
    item.append(el("span", { class: "log-text", text: `${who}${event.text || ""}` }));
    log.append(item);
    log.scrollTop = log.scrollHeight;
  }
}

async function refreshTask(id) {
  const data = await api(`/v1/tasks/${id}`);
  if (currentTask !== id) return;
  renderTask(data.task);
  return data.task;
}

async function loadResult(id) {
  const task = await refreshTask(id);
  const result = (task && task.result) || {};
  $("result-section").hidden = false;
  $("result-summary").textContent = result.summary || task.error || "(no summary)";
  const checks = result.verification || [];
  $("checks-empty").hidden = checks.length > 0;
  $("result-checks").replaceChildren();
  for (const record of checks) {
    const argv = (record.argv || []).join(" ");
    const status = record.ok ? "passed" : "FAILED";
    const detail = record.ok
      ? `exit 0, ${record.duration_ms || 0} ms`
      : (record.timed_out ? "timed out" : `exit ${record.exit_code}`);
    const line = el("li", {},
      el("span", { class: record.ok ? "ok" : "bad", text: status }), " ",
      el("code", { text: argv }), ` (${detail})`);
    $("result-checks").append(line);
  }
  const records = result.execution || [];
  $("sandbox-empty").hidden = records.length > 0;
  $("result-sandbox").replaceChildren();
  for (const record of records) {
    let text = `${record.kind}: ${record.path || ""}`;
    if (record.kind === "run") text = `run: ${(record.argv || []).join(" ")}`;
    const status = record.ok ? "ok" : "failed";
    $("result-sandbox").append(el("li", {},
      el("span", { class: record.ok ? "ok" : "bad", text: status }), " ",
      el("code", { text })));
  }
  await loadTasks();
  // A finished build changes its row (and enables Deliver).
  await loadBuilds();
}

async function watch(id) {
  const controller = new AbortController();
  poller = controller;
  while (currentTask === id && !controller.signal.aborted) {
    try {
      const batch = await api(
        `/v1/tasks/${id}/events?since=${eventSince}&timeout=20`,
        { signal: controller.signal },
      );
      appendEvents(batch.events);
      const room = await api(`/v1/tasks/${id}/room?since=${roomSince}`);
      appendMessages(room.messages);
      await refreshTask(id);
      if (batch.done) { await loadResult(id); break; }
    } catch (error) {
      if (error.name === "AbortError") return;
      await sleep(1500);
    }
  }
}

// -------------------------------------------------------------- agents
let agents = [];

function say(node, text, tone) {
  node.textContent = text || "";
  node.className = tone || "";
}

// A plain-language answer with the provider's own response kept beside it, so a
// vendor JSON body is available without being the whole message.
function withDetail(text, data) {
  const detail = data && data.detail;
  return detail ? `${text} (provider response: ${detail})` : text;
}

function renderAgents() {
  const list = $("agent-list");
  list.replaceChildren();
  $("agents-empty").hidden = agents.length > 0;
  for (const agent of agents) {
    const head = el("h3", {}, agent.name, " ", el("span", { class: "pill", text: agent.role }));
    const facts = [agent.id, agent.provider, agent.model || "(model unset)"];
    if (!agent.enabled) facts.push("disabled");
    if (!agent.has_provider_key) facts.push("no model key");

    const test = el("button", { type: "button", "aria-label": `Test ${agent.name}` }, "Test");
    test.addEventListener("click", () => runAgentTest(agent.id, {}, agent.name));
    const edit = el("button", { type: "button", "aria-label": `Edit ${agent.name}` }, "Edit");
    edit.addEventListener("click", () => startEditAgent(agent.id));
    const label = agent.enabled ? "Disable" : "Enable";
    const toggle = el("button", { type: "button", "aria-label": `${label} ${agent.name}` }, label);
    toggle.addEventListener("click", () => toggleAgent(agent));

    list.append(el("li", {},
      head,
      el("p", { class: "meta", text: facts.join(" · ") }),
      el("div", { class: "actions" }, test, edit, toggle)));
  }
}

async function loadAgents() {
  try {
    const data = await api("/v1/agents");
    agents = data.agents || [];
    renderAgents();
  } catch (error) {
    say($("agents-status"), `Could not list the agents: ${error.message}`);
  }
}

function keyHint(agent) {
  return agent && agent.has_provider_key
    ? "A key is saved for this agent. Leave this blank to keep it, or enter a new one to replace it."
    : "Stored on this machine only and never shown again after saving.";
}

function resetAgentForm() {
  $("agent-form").reset();
  $("agent-model-options").replaceChildren();
  $("agent-edit-id").value = "";
  $("agent-enabled").checked = true;
  $("agent-save").textContent = "Add agent";
  $("agent-form-heading").textContent = "Add an agent";
  $("agent-cancel").hidden = true;
  $("agent-key-hint").textContent = keyHint(null);
  showError($("agent-form-error"), "");
  say($("agent-test-result"), "");
  updateAgentKeyLink();
}

function startEditAgent(id) {
  const agent = agents.find((item) => item.id === id);
  if (!agent) return;
  $("agent-edit-id").value = agent.id;
  $("agent-name").value = agent.name;
  $("agent-role").value = agent.role;
  $("agent-provider").value = agent.provider;
  $("agent-model").value = agent.model || "";
  $("agent-base-url").value = agent.base_url || "";
  $("agent-provider-key").value = "";
  $("agent-enabled").checked = !!agent.enabled;
  $("agent-key-hint").textContent = keyHint(agent);
  $("agent-save").textContent = `Save ${agent.name}`;
  $("agent-form-heading").textContent = `Edit ${agent.name}`;
  $("agent-cancel").hidden = false;
  showError($("agent-form-error"), "");
  say($("agent-test-result"), "");
  updateAgentKeyLink();
  if (agent.provider !== "local" && agent.has_provider_key) loadModels(true);
  $("agent-name").focus();
}

function agentFields() {
  const fields = {
    name: $("agent-name").value.trim(),
    role: $("agent-role").value,
    provider: $("agent-provider").value,
    // Match the server's defaults rather than saving an empty model.
    model: $("agent-model").value.trim()
      || (PROVIDER_DEFAULTS[$("agent-provider").value] || PROVIDER_DEFAULTS.local).model,
    base_url: $("agent-base-url").value.trim(),
  };
  const key = $("agent-provider-key").value.trim();
  // A blank key means "keep the saved one", so it is omitted rather than cleared.
  if (key) fields.provider_key = key;
  return fields;
}

async function runAgentTest(id, fields, label) {
  const target = id
    ? `/v1/agents/${encodeURIComponent(id)}/test`
    : "/v1/agents/test";
  const node = $("agent-test-result");
  say(node, `Testing ${label}…`);
  $("agent-test").disabled = true;
  try {
    const data = await api(target, { method: "POST", body: JSON.stringify(fields) });
    const result = data.result || {};
    if (result.ok) {
      const reply = String(result.reply || "").trim();
      say(node, `Passed: ${label} answered in ${result.latency_ms} ms.`
        + (reply ? ` Reply: ${reply}` : ""), "ok");
      if ($("agent-provider").value !== "local") loadModels(true);
    } else {
      say(node, `Failed: ${label} — ${result.error || "unknown error"}`, "bad");
    }
  } catch (error) {
    say(node, `Failed: ${label} — ${error.message}`, "bad");
  } finally {
    $("agent-test").disabled = false;
  }
}

async function toggleAgent(agent) {
  try {
    await api(`/v1/agents/${encodeURIComponent(agent.id)}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled: !agent.enabled }),
    });
    say($("agents-status"), `${agent.name} ${agent.enabled ? "disabled" : "enabled"}.`);
    await loadAgents();
  } catch (error) {
    say($("agents-status"), `Could not change ${agent.name}: ${error.message}`);
  }
}

async function loadModels(quiet = false) {
  const fields = agentFields();
  const id = $("agent-edit-id").value;
  // A blank key means "keep the saved one", so reuse it through the agent id.
  if (id && !fields.provider_key) fields.agent_id = id;
  try {
    const data = await api("/v1/providers/models", {
      method: "POST", body: JSON.stringify(fields),
    });
    if (!data.ok) {
      if (!quiet) {
        say($("agent-test-result"),
          withDetail(`Models: ${data.error || "unavailable"}`, data), "bad");
      }
      return;
    }
    const models = data.models || [];
    $("agent-model-options").replaceChildren(
      ...models.map((name) => el("option", { value: name }))
    );
    if (!$("agent-model").value.trim() && models.length) {
      $("agent-model").value = models[0];
    }
    if (!quiet) {
      say($("agent-test-result"),
        `${models.length} model(s) available — pick one in Model.`, "ok");
    }
  } catch (error) {
    if (!quiet) say($("agent-test-result"), `Models: ${error.message}`, "bad");
  }
}

const PROVIDER_DEFAULTS = {
  local: { model: "local-v1", base: "" },
  openai: { model: "gpt-6-luna", base: "https://api.openai.com/v1" },
  opencode: { model: "glm-5.3", base: "https://opencode.ai/zen/v1" },
};

$("agent-provider").addEventListener("change", () => {
  const preset = PROVIDER_DEFAULTS[$("agent-provider").value] || PROVIDER_DEFAULTS.local;
  const model = $("agent-model").value.trim();
  const base = $("agent-base-url").value.trim();
  const knownModel = Object.values(PROVIDER_DEFAULTS).some((p) => p.model === model);
  const knownBase = Object.values(PROVIDER_DEFAULTS).some((p) => p.base && p.base === base);
  if (!model || knownModel) $("agent-model").value = preset.model;
  if (!base || knownBase) $("agent-base-url").value = preset.base;
  updateAgentKeyLink();
});

$("agent-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = $("agent-edit-id").value;
  const enabled = $("agent-enabled").checked;
  const fields = agentFields();
  if (!fields.name) {
    showError($("agent-form-error"), "Give the agent a name.");
    return;
  }
  showError($("agent-form-error"), "");
  try {
    if (id) {
      await api(`/v1/agents/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: JSON.stringify({ ...fields, enabled }),
      });
      say($("agents-status"), `Saved ${fields.name}.`);
      await loadAgents();
      const agent = agents.find((item) => item.id === id);
      if (agent) {
        $("agent-save").textContent = `Save ${agent.name}`;
        $("agent-form-heading").textContent = `Edit ${agent.name}`;
        $("agent-provider-key").value = "";
        $("agent-key-hint").textContent = keyHint(agent);
      } else {
        resetAgentForm();
      }
    } else {
      const data = await api("/v1/agents", {
        method: "POST",
        body: JSON.stringify(fields),
      });
      if (!enabled && data.agent) {
        await api(`/v1/agents/${encodeURIComponent(data.agent.id)}`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: false }),
        });
      }
      say($("agents-status"), `Added ${data.agent ? data.agent.name : fields.name}.`);
      await loadAgents();
      resetAgentForm();
    }
  } catch (error) {
    showError($("agent-form-error"), `Could not save the agent: ${error.message}`);
  }
});

$("agent-test").addEventListener("click", () => {
  const id = $("agent-edit-id").value;
  const fields = agentFields();
  const label = fields.name || id || "these settings";
  runAgentTest(id, fields, label);
});
$("agent-cancel").addEventListener("click", resetAgentForm);

// ---------------------------------------------------------- providers
// One row per provider, each carrying the URL of its own key page, so a key
// goes from the browser to every agent without editing four forms by hand.
let providerCatalog = [];
const providerKeyUrls = {};

function updateAgentKeyLink() {
  const url = providerKeyUrls[$("agent-provider").value] || "";
  $("agent-key-row").hidden = !url;
  if (url) $("agent-key-link").href = url;
}

function providerHost(provider) {
  try { return new URL(provider.key_url).host; } catch (error) { return ""; }
}

function renderProviders() {
  const list = $("provider-list");
  list.replaceChildren();
  for (const provider of providerCatalog) {
    const inputId = `provider-key-${provider.slug}`;
    const input = el("input", {
      id: inputId, type: "password", autocomplete: "off", spellcheck: "false",
      "aria-describedby": `${inputId}-endpoint`,
    });
    const host = providerHost(provider);
    const get = el("a", {
      class: "button", href: provider.key_url, target: "_blank",
      rel: "noopener noreferrer",
      "aria-label": `Sign in at ${provider.label} and copy an API key`,
    }, host ? `Get a key at ${host}` : `Open ${provider.label}`);
    const connect = el("button", {
      type: "button", class: "primary",
      "aria-label": `Connect every agent to ${provider.label}`,
    }, "Connect agents");
    connect.addEventListener("click", () => connectProvider(provider, input, connect));
    list.append(el("li", {},
      el("h3", {}, provider.label, " ",
        el("span", { class: "pill", text: provider.model })),
      el("p", { class: "meta", id: `${inputId}-endpoint`, text: provider.base_url }),
      el("label", { for: inputId, text: "API key" }),
      input,
      el("div", { class: "actions" }, get, connect)));
  }
}

async function connectProvider(provider, input, button) {
  const node = $("providers-status");
  const key = input.value.trim();
  if (!key) {
    say(node, `Paste the ${provider.label} API key first.`, "bad");
    input.focus();
    return;
  }
  say(node, `Checking the ${provider.label} key…`);
  button.disabled = true;
  try {
    const data = await api("/v1/providers/connect", {
      method: "POST",
      body: JSON.stringify({ provider: provider.slug, provider_key: key }),
    });
    if (!data.ok) {
      say(node, withDetail(
        `${provider.label} did not accept the key: ${data.error || "unknown error"}`,
        data), "bad");
      return;
    }
    input.value = "";
    const count = (data.connected || []).length;
    say(node, `${provider.label} accepted the key: ${count} agent(s) now use `
      + `${data.model} at ${data.base_url}, starting with their next call.`, "ok");
    await loadAgents();
  } catch (error) {
    say(node, `Could not connect ${provider.label}: ${error.message}`, "bad");
  } finally {
    button.disabled = false;
  }
}

async function loadProviders() {
  try {
    const data = await api("/v1/providers");
    providerCatalog = data.providers || [];
    for (const provider of providerCatalog) {
      PROVIDER_DEFAULTS[provider.slug] = { model: provider.model, base: provider.base_url };
      providerKeyUrls[provider.slug] = provider.key_url || "";
      const optionId = `agent-provider-${provider.slug}`;
      if (!$(optionId)) {
        $("agent-provider").append(el("option", {
          value: provider.slug, id: optionId, text: provider.label,
        }));
      }
    }
    renderProviders();
    updateAgentKeyLink();
  } catch (error) {
    say($("providers-status"), `Could not list the providers: ${error.message}`, "bad");
  }
}

// ------------------------------------------------------------- actions
$("auth-form").addEventListener("submit", (event) => {
  event.preventDefault();
  connect($("api-key").value);
});

$("task-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const prompt = $("task-prompt").value.trim();
  if (!prompt) { showError($("task-error"), "Write what you want done."); return; }
  showError($("task-error"), "");
  try {
    const data = await api("/v1/tasks", {
      method: "POST",
      body: JSON.stringify({
        prompt,
        project: $("task-project").value.trim(),
        rounds: Number($("task-rounds").value) || 2,
        strategy: $("task-strategy").value,
        approval: $("task-approval").value,
        git: $("task-git").checked,
      }),
    });
    $("task-prompt").value = "";
    await loadTasks();
    await selectTask(data.task.id);
  } catch (error) {
    showError($("task-error"), `Could not start the task: ${error.message}`);
  }
});

$("refresh-tasks").addEventListener("click", () => { loadTasks(); loadBuilds(); });
$("cancel-task").addEventListener("click", async () => {
  if (!currentTask) return;
  try {
    await api(`/v1/tasks/${currentTask}/cancel`, { method: "POST", body: "{}" });
    await refreshTask(currentTask);
  } catch (error) {
    setConnection(`Cancel failed: ${error.message}`);
  }
});
$("approve").addEventListener("click", () => decide("approve"));
$("reject").addEventListener("click", () => decide("reject"));

// --------------------------------------------------------------- builds
async function loadBuilds() {
  try {
    const data = await api("/v1/builds?limit=50");
    const builds = data.builds || [];
    const list = $("build-list");
    list.replaceChildren();
    $("builds-empty").hidden = builds.length > 0;
    for (const build of builds) {
      const name = build.name || build.id;
      const delivery = build.delivery || {};
      const facts = [build.target || "game-server"];
      if (delivery.ok) {
        facts.push(delivery.url ? `delivered to ${delivery.url}` : "delivered");
      } else if (delivery.error) {
        facts.push(`delivery failed: ${delivery.error}`);
      } else if (build.deliver) {
        facts.push("delivers when agreed");
      }
      const open = el("button", { type: "button", "aria-label": `Open build ${name}` }, "Open");
      open.addEventListener("click", () => selectTask(build.id));
      const deliver = el("button", { type: "button", "aria-label": `Deliver ${name}` }, "Deliver");
      deliver.disabled = build.status !== "done" || !!delivery.ok;
      deliver.addEventListener("click", () => deliverBuild(build));
      list.append(el("li", {},
        el("h3", {}, name, " ", el("span", { class: "pill", text: build.status })),
        el("p", { class: "meta", text: facts.join(" · ") }),
        el("div", { class: "actions" }, open, deliver)));
    }
  } catch (error) {
    say($("builds-status"), `Could not list the builds: ${error.message}`, "bad");
  }
}

async function deliverBuild(build) {
  const name = build.name || build.id;
  say($("builds-status"), `Delivering ${name}…`);
  try {
    const data = await api(`/v1/builds/${encodeURIComponent(build.id)}/deliver`, {
      method: "POST", body: "{}",
    });
    const delivery = data.delivery || {};
    say($("builds-status"), delivery.ok
      ? `Delivered ${name}${delivery.url ? ` to ${delivery.url}` : ""}.`
      : `Delivery of ${name} failed: ${delivery.error || "unknown error"}`,
      delivery.ok ? "ok" : "bad");
    await loadBuilds();
  } catch (error) {
    say($("builds-status"), `Could not deliver ${name}: ${error.message}`, "bad");
  }
}

$("build-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = $("build-name").value.trim();
  if (!name) { showError($("build-error"), "Give the build a name."); return; }
  let payload;
  try {
    payload = JSON.parse($("build-payload").value || "{}");
  } catch (error) {
    showError($("build-error"), `The payload is not valid JSON: ${error.message}`);
    return;
  }
  if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
    showError($("build-error"), "The payload must be a JSON object.");
    return;
  }
  showError($("build-error"), "");
  try {
    const data = await api("/v1/builds", {
      method: "POST",
      body: JSON.stringify({
        name,
        target: $("build-target").value.trim() || "game-server",
        payload,
        rounds: Number($("build-rounds").value) || 2,
        deliver: $("build-deliver").checked,
      }),
    });
    $("build-name").value = "";
    $("build-payload").value = "{}";
    $("build-deliver").checked = false;
    say($("builds-status"), `Started build ${name}.`, "ok");
    await loadBuilds();
    await selectTask(data.build.id);
  } catch (error) {
    showError($("build-error"), `Could not start the build: ${error.message}`);
  }
});

// ----------------------------------------------------------- connections
let connections = [];
let services = [];

function selectedService() {
  return services.find((item) => item.slug === $("connection-service").value)
    || { slug: "custom", label: "Other site", base_url: "" };
}

function fillServices() {
  const select = $("connection-service");
  const current = select.value;
  select.replaceChildren(
    ...services.map((item) => el("option", { value: item.slug, text: item.label }))
  );
  if (current && services.some((item) => item.slug === current)) {
    select.value = current;
  } else if (services.length) {
    select.value = services[0].slug;
  }
  updateServiceFields();
}

function updateServiceFields() {
  const service = selectedService();
  const base = $("connection-base-url");
  base.placeholder = service.base_url || "https://api.example.com/v1";
  const known = services.some((item) => item.base_url && item.base_url === base.value.trim());
  if (!base.value.trim() || known) base.value = service.base_url || "";
}

function renderConnections() {
  const list = $("connection-list");
  list.replaceChildren();
  $("connections-empty").hidden = connections.length > 0;
  for (const connection of connections) {
    const service = services.find((item) => item.slug === connection.service);
    const title = connection.label || connection.account || connection.id;
    const facts = [connection.account || "no account name yet"];
    facts.push(connection.has_token ? `token ${connection.token}` : "no token");
    if (connection.base_url) facts.push(connection.base_url);
    const test = el("button", { type: "button", "aria-label": `Test ${title}` }, "Test");
    // Use the saved record, not whatever the (reset) form currently holds.
    test.addEventListener("click", () => testConnection(connection.id, {
      service: connection.service,
      label: connection.label,
      account: connection.account,
      base_url: connection.base_url,
    }, title));
    const edit = el("button", { type: "button", "aria-label": `Edit ${title}` }, "Edit");
    edit.addEventListener("click", () => startEditConnection(connection.id));
    const remove = el("button", { type: "button", "aria-label": `Remove ${title}` }, "Remove");
    remove.addEventListener("click", () => removeConnection(connection));
    list.append(el("li", {},
      el("h3", {}, title, " ",
        el("span", { class: "pill", text: service ? service.label : connection.service })),
      el("p", { class: "meta", text: facts.join(" · ") }),
      el("div", { class: "actions" }, test, edit, remove)));
  }
}

async function loadConnections() {
  try {
    const data = await api("/v1/connections");
    connections = data.connections || [];
    services = data.services || [];
    fillServices();
    renderConnections();
  } catch (error) {
    say($("connections-status"), `Could not list the connections: ${error.message}`, "bad");
  }
}

function resetConnectionForm() {
  $("connection-form").reset();
  $("connection-id").value = "";
  $("connection-label").value = "";
  $("connection-account").value = "";
  $("connection-token").value = "";
  $("connection-token-hint").textContent =
    "Stored on this machine and never shown again after saving.";
  $("connection-save").textContent = "Add connection";
  $("connection-form-heading").textContent = "Add a connection";
  $("connection-cancel").hidden = true;
  showError($("connection-form-error"), "");
  say($("connection-test-result"), "");
  if (services.length) $("connection-service").value = services[0].slug;
  updateServiceFields();
}

function startEditConnection(id) {
  const connection = connections.find((item) => item.id === id);
  if (!connection) return;
  const title = connection.label || connection.account || connection.id;
  $("connection-id").value = connection.id;
  $("connection-service").value = connection.service;
  $("connection-label").value = connection.label || "";
  $("connection-account").value = connection.account || "";
  $("connection-base-url").value = connection.base_url || "";
  $("connection-token").value = "";
  $("connection-token-hint").textContent = connection.has_token
    ? "A token is saved. Leave this blank to keep it, or enter a new one to replace it."
    : "Stored on this machine and never shown again after saving.";
  $("connection-save").textContent = `Save ${title}`;
  $("connection-form-heading").textContent = `Edit ${title}`;
  $("connection-cancel").hidden = false;
  showError($("connection-form-error"), "");
  say($("connection-test-result"), "");
  $("connection-label").focus();
}

function connectionFields() {
  const fields = {
    service: $("connection-service").value,
    label: $("connection-label").value.trim(),
    account: $("connection-account").value.trim(),
    base_url: $("connection-base-url").value.trim(),
  };
  const id = $("connection-id").value;
  if (id) fields.id = id;
  const token = $("connection-token").value.trim();
  // A blank token on an edit means "keep the saved one", so it is omitted.
  if (token) fields.token = token;
  return fields;
}

async function testConnection(id, fields, label) {
  const node = $("connection-test-result");
  say(node, `Testing ${label}…`);
  $("connection-test").disabled = true;
  const body = { ...connectionFields(), ...fields };
  if (id) body.id = id;
  try {
    const data = await api("/v1/connections/test", {
      method: "POST", body: JSON.stringify(body),
    });
    const result = data.result || {};
    if (result.ok) {
      say(node, `${label} answered ${result.detail || "ok"}`
        + (result.account ? ` as ${result.account}.` : "."), "ok");
      if (result.account && !$("connection-account").value.trim()
        && (!id || $("connection-id").value === id)) {
        $("connection-account").value = result.account;
      }
    } else {
      say(node, `${label} failed: ${result.error || "unknown error"}`, "bad");
    }
  } catch (error) {
    say(node, `${label} failed: ${error.message}`, "bad");
  } finally {
    $("connection-test").disabled = false;
  }
}

async function removeConnection(connection) {
  const title = connection.label || connection.account || connection.id;
  if (!confirm(`Remove the ${connection.service} connection "${title}" and its stored token?`)) {
    return;
  }
  try {
    await api(`/v1/connections/${encodeURIComponent(connection.id)}/remove`, {
      method: "POST", body: "{}",
    });
    say($("connections-status"), `Removed ${title}.`, "ok");
    if ($("connection-id").value === connection.id) resetConnectionForm();
    await loadConnections();
  } catch (error) {
    say($("connections-status"), `Could not remove ${title}: ${error.message}`, "bad");
  }
}

$("connection-service").addEventListener("change", updateServiceFields);
$("connection-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const fields = connectionFields();
  showError($("connection-form-error"), "");
  try {
    const data = await api("/v1/connections", {
      method: "POST", body: JSON.stringify(fields),
    });
    const saved = data.connection || {};
    say($("connections-status"),
      `Saved ${saved.label || saved.account || saved.id}.`, "ok");
    resetConnectionForm();
    await loadConnections();
  } catch (error) {
    showError($("connection-form-error"), `Could not save the connection: ${error.message}`);
  }
});
$("connection-test").addEventListener("click", () => {
  const id = $("connection-id").value;
  const label = $("connection-label").value.trim() || id || "these settings";
  testConnection(id, {}, label);
});
$("connection-cancel").addEventListener("click", resetConnectionForm);

// -------------------------------------------------------------- startup
(function start() {
  document.querySelectorAll(".app-nav button").forEach((btn) => {
    btn.addEventListener("click", () => showView(btn.dataset.view));
  });
  const hash = location.hash.match(/^#key=(.+)$/);
  const stored = sessionStorage.getItem(KEY_STORE) || "";
  const key = hash ? decodeURIComponent(hash[1]) : stored;
  if (hash) history.replaceState(null, "", location.pathname);
  if (key) {
    $("api-key").value = key;
    connect(key);
  } else {
    $("api-key").focus();
  }
})();
</script>
</body>
</html>
"""
