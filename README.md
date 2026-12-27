# OpenClaw ChatGPT Bridge

A local-first bridge that lets a user arm automatic, explicitly marked task handoffs from ChatGPT to OpenClaw running on Windows, then returns execution reports to the same conversation.

> Status: early implementation (v0.4). The extension popup contains the Run/Stop controls; no controls are injected into the ChatGPT page. Automation is stopped by default. When the user opens the bridge, only complete assistant messages containing `<OpenClaw> ... </OpenClaw>` blocks are handed to the local agent.

## Intended workflow

1. ChatGPT helps prepare a task.
2. You explicitly send that task using the browser extension.
3. The local FastAPI service creates a task ID and invokes the Gateway-backed OpenClaw agent CLI.
4. OpenClaw runs the task in the configured project workspace.
5. The extension retrieves the task result using its task ID.
6. You review the result and bring it back to ChatGPT. ChatGPT decides the next step; nothing runs automatically without another handoff.

The extension is an explicitly armed relay, **not a native ChatGPT tool**. While open, it watches new assistant turns for complete `<OpenClaw> ... </OpenClaw>` blocks, sends only the text inside those tags to the local API, and returns the execution report to the same ChatGPT conversation. Ordinary assistant messages and messages that existed before the bridge was opened are ignored. Independently of whether the Bridge is armed, the content script also detects ChatGPT's visible **Context window full** panel and clicks the **New chat** button inside that panel to start a summarized conversation.

## Showcase

The browser extension popup is the control panel for the local execution bridge. It lets you configure the local API URL and Bridge token, explicitly open or close the bridge, and see whether new tagged tasks will be handed off.

![OpenClaw Bridge extension popup](Extension_Pop-up.png)

## Components

- **OpenClaw**: existing Windows agent and execution environment.
- **FastAPI**: authenticated loopback API and SQLite task ledger.
- **n8n**: local workflow orchestration UI (Docker Compose deployment).
- **Browser extension**: task handoff from a ChatGPT tab, plus automatic summarized-chat restart when ChatGPT reports that the context window is full.

## Repository layout

```text
.
├── api/
│   ├── main.py
│   ├── profile_system.py
│   ├── cross_convo.py
│   ├── requirements.txt
│   └── .env.example
├── extension/
│   ├── manifest.json
│   ├── popup.html
│   ├── popup.js
│   └── content.js
├── compose.yaml
├── .env.example
└── README.md
```

## Prerequisites

- Windows 10/11
- Docker Desktop with the WSL 2 backend
- Python 3.10+
- OpenClaw CLI installed and working for the Windows user running the API
- Chrome or a Chromium-based browser

## Local setup

### 1. Configure n8n

Copy `.env.example` to `.env`. Generate a unique encryption key and keep it private. In PowerShell:

```powershell
Copy-Item .env.example .env
$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
$key = [Convert]::ToBase64String($bytes)
(Get-Content .env -Raw).Replace('replace-with-a-random-32-byte-or-longer-secret', $key) | Set-Content .env
```

Start n8n:

```powershell
docker compose up -d
```

Open [http://localhost:5678](http://localhost:5678) and complete the initial owner setup. n8n data is stored in the named Docker volume `openclaw-chatgpt-bridge-n8n-data`.

### 2. Configure the local API

Copy `api/.env.example` to `api/.env`. Before starting the API, generate and configure the three connection values below. **Do not use the same token for the bridge and the OpenClaw Gateway.**

1. **Generate the Bridge API token.** In PowerShell, run this to generate a cryptographically random 32-byte token:
   ```powershell
   $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
   $bytes = New-Object byte[] 32
   $rng.GetBytes($bytes)
   $bridgeToken = [Convert]::ToBase64String($bytes)
   $rng.Dispose()
   $bridgeToken
   ```
   Copy the printed value. This is your private `BRIDGE_API_TOKEN`; the extension will use this same value as its Bridge token.

2. **Generate/retrieve the OpenClaw Gateway token.** In a PowerShell terminal on the computer running OpenClaw, run:
   ```powershell
   openclaw doctor --generate-gateway-token
   openclaw gateway restart
   openclaw gateway auth-token --show
   ```
   Copy the token printed by the final command. If a persistent Gateway token was already configured, `auth-token --show` displays that configured token. If PowerShell blocks the `openclaw.ps1` shim, use the installed `openclaw.cmd` command instead. Treat the printed token as a password. OpenClaw documents this generation/retrieval flow in its [Gateway authentication guide](https://docs.openclaw.ai/help/faq/config-basics) and [Gateway CLI reference](https://docs.openclaw.ai/cli/gateway/running).

3. **Find the Gateway port.** Run:
   ```powershell
   openclaw gateway status
   ```
   Use the port shown in the Gateway's listening address. The default is `18789`; if you have not customized it, keep `OPENCLAW_GATEWAY_PORT=18789`. The Gateway port can also be configured through `gateway.port` / `OPENCLAW_GATEWAY_PORT`; see the [official port reference](https://docs.openclaw.ai/help/faq/gateway-ports-and-remote-mode).

4. **Store all three values in `api/.env`.** Open the copied file in VS Code or Notepad and replace the placeholders. For example:
   ```dotenv
   BRIDGE_API_TOKEN="paste-the-random-bridge-token-here"
   OPENCLAW_GATEWAY_TOKEN="paste-the-openclaw-gateway-token-here"
   OPENCLAW_GATEWAY_PORT=18789
   ```
   Keep the rest of the settings in that file, including `OPENCLAW_WORKSPACE`, `OPENCLAW_COMMAND`, and `OPENCLAW_ENTRYPOINT`. The API loads `api/.env` when it starts, and the OpenClaw CLI process inherits these Gateway environment variables. The extension's Bridge token field must match `BRIDGE_API_TOKEN`, **not** `OPENCLAW_GATEWAY_TOKEN`.

Set `OPENCLAW_WORKSPACE` to the project folder you intend to operate on. The template uses Node plus the OpenClaw `.mjs` entrypoint path from the current Windows installation; update `OPENCLAW_ENTRYPOINT` if your installed package path differs. The bridge forwards submitted task text unchanged to OpenClaw without adding repository-generated task instructions. Put any interpreter path, working-directory instruction, or execution constraint you want OpenClaw to follow directly in your task.

To change the API's environment settings later, edit the existing values in `api/.env` (not `api/.env.example`) using a text editor. Keep the variable names unchanged, save the file, and restart the FastAPI/Uvicorn process for the new values to load. For example, update `OPENCLAW_WORKSPACE` to change the working folder or `OPENCLAW_ENTRYPOINT` if the installed OpenClaw entrypoint path changes. Do not commit `api/.env` or share its token; the extension's Bridge token must match `BRIDGE_API_TOKEN` in that file.

Install and run:

```powershell
py -m venv api/.venv
api/.venv/Scripts/python.exe -m pip install -r api/requirements.txt
api/.venv/Scripts/python.exe -m uvicorn main:app --app-dir api --host 127.0.0.1 --port 8765
```

Check [http://127.0.0.1:8765/health](http://127.0.0.1:8765/health).

The API intentionally binds to loopback. Do not change it to `0.0.0.0` or expose it publicly without a separately reviewed network security design.

### 3. Run the bridge from VS Code

Open the repository in VS Code and start the local FastAPI bridge from the integrated PowerShell terminal:

```powershell
cd C:\Magnus\Code\OpenClaw-ChatGPT-Bridge
.venv\Scripts\python.exe -m uvicorn main:app --app-dir api --host 127.0.0.1 --port 8765
```

Keep this terminal running while using the browser extension. The bridge should be available at `http://127.0.0.1:8765`.

To verify that the bridge is running, open another VS Code terminal and run:

```powershell
curl http://127.0.0.1:8765/health
```

Expected response:

```json
{"status":"ok","service":"openclaw-chatgpt-bridge-api"}
```

This starts the local FastAPI bridge; it does not start the OpenClaw Gateway itself.

### 4. Load the extension

1. Open `chrome://extensions` (or your Chromium browser's equivalent).
2. Enable Developer mode.
3. Choose **Load unpacked** and select this repository's `extension` folder.
4. Open ChatGPT and click the extension icon.
5. Enter the local API token, then choose **Open Bridge**.
6. Ask ChatGPT for an explicitly tagged task. The complete contents of each `<OpenClaw> ... </OpenClaw>` block are queued and sent to OpenClaw. Choose **Close Bridge** to stop new handoffs.

When open, the content script waits for assistant generation to finish and the message text to stabilize before extracting complete tags. The latest received task remains visible in the popup; completed execution reports are also shown there and returned to ChatGPT.

### Per-tab profiles

Each ChatGPT browser tab is assigned its own Bridge profile. Backend profile models, SQLite migrations and profile-scoped task-history routes are implemented in `api/profile_system.py`; `api/main.py` imports and registers this module. The browser-side tab identity and popup UI remain in the extension's `background.js`, `content.js` and `popup.js`. Open the extension popup while viewing a ChatGPT tab, edit **Profile for this ChatGPT tab**, and save it. Tasks submitted from that tab carry its profile ID, display name, and tab ID. The popup shows that tab's own latest task/report, and the API stores profile metadata so task history can be queried independently at `GET /v1/profiles/{profile_id}/tasks`.

These Bridge profiles separate task history and outputs; they do not create separate OpenClaw CLI profiles, agents, workspaces, or Windows security contexts. All tabs still use the `OPENCLAW_PROFILE` configured in `api/.env`. Chrome tab IDs are session-level identifiers, not permanent ChatGPT account identities.

### Cross-conversation pings

Any open ChatGPT tab can send a message to another open ChatGPT tab, and the recipient can ping back to the sender. Pings are explicit: include a complete `$ping Target$...$/ping$` tag in a new assistant response.

For example, from a tab whose saved profile is `Main`, send a message to the tab named `Research`:

```text
$ping Research$Can you review the API changes and report any issues?$/ping$
```

The name after `ping` must match exactly one recipient tab's saved profile name (matching is case-insensitive), and profile names must be unique.

Every delivered ping is automatically prefixed with its routing information, using the saved profile names of both tabs. The recipient sees the message in this format:

```text
To: Research
From: Main

Can you review the API changes and report any issues?
```

The **To** line identifies the receiving tab, the **From** line identifies the sending tab, and the text after the blank line is the original message. You only write the message body inside the `$ping Target$...$/ping# OpenClaw ChatGPT Bridge

A local-first bridge that lets a user arm automatic, explicitly marked task handoffs from ChatGPT to OpenClaw running on Windows, then returns execution reports to the same conversation.

> Status: early implementation (v0.4). The extension popup contains the Run/Stop controls; no controls are injected into the ChatGPT page. Automation is stopped by default. When the user opens the bridge, only complete assistant messages containing `<OpenClaw> ... </OpenClaw>` blocks are handed to the local agent.

## Intended workflow

1. ChatGPT helps prepare a task.
2. You explicitly send that task using the browser extension.
3. The local FastAPI service creates a task ID and invokes the Gateway-backed OpenClaw agent CLI.
4. OpenClaw runs the task in the configured project workspace.
5. The extension retrieves the task result using its task ID.
6. You review the result and bring it back to ChatGPT. ChatGPT decides the next step; nothing runs automatically without another handoff.

The extension is an explicitly armed relay, **not a native ChatGPT tool**. While open, it watches new assistant turns for complete `<OpenClaw> ... </OpenClaw>` blocks, sends only the text inside those tags to the local API, and returns the execution report to the same ChatGPT conversation. Ordinary assistant messages and messages that existed before the bridge was opened are ignored. Independently of whether the Bridge is armed, the content script also detects ChatGPT's visible **Context window full** panel and clicks the **New chat** button inside that panel to start a summarized conversation.

## Showcase

The browser extension popup is the control panel for the local execution bridge. It lets you configure the local API URL and Bridge token, explicitly open or close the bridge, and see whether new tagged tasks will be handed off.

![OpenClaw Bridge extension popup](Extension_Pop-up.png)

## Components

- **OpenClaw**: existing Windows agent and execution environment.
- **FastAPI**: authenticated loopback API and SQLite task ledger.
- **n8n**: local workflow orchestration UI (Docker Compose deployment).
- **Browser extension**: task handoff from a ChatGPT tab, plus automatic summarized-chat restart when ChatGPT reports that the context window is full.

## Repository layout

```text
.
├── api/
│   ├── main.py
│   ├── profile_system.py
│   ├── cross_convo.py
│   ├── requirements.txt
│   └── .env.example
├── extension/
│   ├── manifest.json
│   ├── popup.html
│   ├── popup.js
│   └── content.js
├── compose.yaml
├── .env.example
└── README.md
```

## Prerequisites

- Windows 10/11
- Docker Desktop with the WSL 2 backend
- Python 3.10+
- OpenClaw CLI installed and working for the Windows user running the API
- Chrome or a Chromium-based browser

## Local setup

### 1. Configure n8n

Copy `.env.example` to `.env`. Generate a unique encryption key and keep it private. In PowerShell:

```powershell
Copy-Item .env.example .env
$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
$key = [Convert]::ToBase64String($bytes)
(Get-Content .env -Raw).Replace('replace-with-a-random-32-byte-or-longer-secret', $key) | Set-Content .env
```

Start n8n:

```powershell
docker compose up -d
```

Open [http://localhost:5678](http://localhost:5678) and complete the initial owner setup. n8n data is stored in the named Docker volume `openclaw-chatgpt-bridge-n8n-data`.

### 2. Configure the local API

Copy `api/.env.example` to `api/.env`. Before starting the API, generate and configure the three connection values below. **Do not use the same token for the bridge and the OpenClaw Gateway.**

1. **Generate the Bridge API token.** In PowerShell, run this to generate a cryptographically random 32-byte token:
   ```powershell
   $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
   $bytes = New-Object byte[] 32
   $rng.GetBytes($bytes)
   $bridgeToken = [Convert]::ToBase64String($bytes)
   $rng.Dispose()
   $bridgeToken
   ```
   Copy the printed value. This is your private `BRIDGE_API_TOKEN`; the extension will use this same value as its Bridge token.

2. **Generate/retrieve the OpenClaw Gateway token.** In a PowerShell terminal on the computer running OpenClaw, run:
   ```powershell
   openclaw doctor --generate-gateway-token
   openclaw gateway restart
   openclaw gateway auth-token --show
   ```
   Copy the token printed by the final command. If a persistent Gateway token was already configured, `auth-token --show` displays that configured token. If PowerShell blocks the `openclaw.ps1` shim, use the installed `openclaw.cmd` command instead. Treat the printed token as a password. OpenClaw documents this generation/retrieval flow in its [Gateway authentication guide](https://docs.openclaw.ai/help/faq/config-basics) and [Gateway CLI reference](https://docs.openclaw.ai/cli/gateway/running).

3. **Find the Gateway port.** Run:
   ```powershell
   openclaw gateway status
   ```
   Use the port shown in the Gateway's listening address. The default is `18789`; if you have not customized it, keep `OPENCLAW_GATEWAY_PORT=18789`. The Gateway port can also be configured through `gateway.port` / `OPENCLAW_GATEWAY_PORT`; see the [official port reference](https://docs.openclaw.ai/help/faq/gateway-ports-and-remote-mode).

4. **Store all three values in `api/.env`.** Open the copied file in VS Code or Notepad and replace the placeholders. For example:
   ```dotenv
   BRIDGE_API_TOKEN="paste-the-random-bridge-token-here"
   OPENCLAW_GATEWAY_TOKEN="paste-the-openclaw-gateway-token-here"
   OPENCLAW_GATEWAY_PORT=18789
   ```
   Keep the rest of the settings in that file, including `OPENCLAW_WORKSPACE`, `OPENCLAW_COMMAND`, and `OPENCLAW_ENTRYPOINT`. The API loads `api/.env` when it starts, and the OpenClaw CLI process inherits these Gateway environment variables. The extension's Bridge token field must match `BRIDGE_API_TOKEN`, **not** `OPENCLAW_GATEWAY_TOKEN`.

Set `OPENCLAW_WORKSPACE` to the project folder you intend to operate on. The template uses Node plus the OpenClaw `.mjs` entrypoint path from the current Windows installation; update `OPENCLAW_ENTRYPOINT` if your installed package path differs. The bridge forwards submitted task text unchanged to OpenClaw without adding repository-generated task instructions. Put any interpreter path, working-directory instruction, or execution constraint you want OpenClaw to follow directly in your task.

To change the API's environment settings later, edit the existing values in `api/.env` (not `api/.env.example`) using a text editor. Keep the variable names unchanged, save the file, and restart the FastAPI/Uvicorn process for the new values to load. For example, update `OPENCLAW_WORKSPACE` to change the working folder or `OPENCLAW_ENTRYPOINT` if the installed OpenClaw entrypoint path changes. Do not commit `api/.env` or share its token; the extension's Bridge token must match `BRIDGE_API_TOKEN` in that file.

Install and run:

```powershell
py -m venv api/.venv
api/.venv/Scripts/python.exe -m pip install -r api/requirements.txt
api/.venv/Scripts/python.exe -m uvicorn main:app --app-dir api --host 127.0.0.1 --port 8765
```

Check [http://127.0.0.1:8765/health](http://127.0.0.1:8765/health).

The API intentionally binds to loopback. Do not change it to `0.0.0.0` or expose it publicly without a separately reviewed network security design.

### 3. Run the bridge from VS Code

Open the repository in VS Code and start the local FastAPI bridge from the integrated PowerShell terminal:

```powershell
cd C:\Magnus\Code\OpenClaw-ChatGPT-Bridge
.venv\Scripts\python.exe -m uvicorn main:app --app-dir api --host 127.0.0.1 --port 8765
```

Keep this terminal running while using the browser extension. The bridge should be available at `http://127.0.0.1:8765`.

To verify that the bridge is running, open another VS Code terminal and run:

```powershell
curl http://127.0.0.1:8765/health
```

Expected response:

```json
{"status":"ok","service":"openclaw-chatgpt-bridge-api"}
```

This starts the local FastAPI bridge; it does not start the OpenClaw Gateway itself.

### 4. Load the extension

1. Open `chrome://extensions` (or your Chromium browser's equivalent).
2. Enable Developer mode.
3. Choose **Load unpacked** and select this repository's `extension` folder.
4. Open ChatGPT and click the extension icon.
5. Enter the local API token, then choose **Open Bridge**.
6. Ask ChatGPT for an explicitly tagged task. The complete contents of each `<OpenClaw> ... </OpenClaw>` block are queued and sent to OpenClaw. Choose **Close Bridge** to stop new handoffs.

When open, the content script waits for assistant generation to finish and the message text to stabilize before extracting complete tags. The latest received task remains visible in the popup; completed execution reports are also shown there and returned to ChatGPT.

### Per-tab profiles

Each ChatGPT browser tab is assigned its own Bridge profile. Backend profile models, SQLite migrations and profile-scoped task-history routes are implemented in `api/profile_system.py`; `api/main.py` imports and registers this module. The browser-side tab identity and popup UI remain in the extension's `background.js`, `content.js` and `popup.js`. Open the extension popup while viewing a ChatGPT tab, edit **Profile for this ChatGPT tab**, and save it. Tasks submitted from that tab carry its profile ID, display name, and tab ID. The popup shows that tab's own latest task/report, and the API stores profile metadata so task history can be queried independently at `GET /v1/profiles/{profile_id}/tasks`.

These Bridge profiles separate task history and outputs; they do not create separate OpenClaw CLI profiles, agents, workspaces, or Windows security contexts. All tabs still use the `OPENCLAW_PROFILE` configured in `api/.env`. Chrome tab IDs are session-level identifiers, not permanent ChatGPT account identities.

### Cross-conversation pings

Any open ChatGPT tab can send a message to another open ChatGPT tab, and the recipient can ping back to the sender. Pings are explicit: include a complete `$ping Target$...$/ping$` tag in a new assistant response.

For example, from a tab whose saved profile is `Main`, send a message to the tab named `Research`:

```text
$ping Research$Can you review the API changes and report any issues?$/ping$
```

The name after `ping` must match exactly one recipient tab's saved profile name (matching is case-insensitive), and profile names must be unique.

Every delivered ping is automatically prefixed with its routing information, using the saved profile names of both tabs. The recipient sees the message in this format:

```text
To: Research
From: Main

Can you review the API changes and report any issues?
```

 delimiters; the extension adds these headers automatically. The headers are formatted by the API from the saved tab profile names. Rename the sender tab's profile in the extension popup (for example, to `Orchestrator`) if you want that exact name in the `From` line. You can edit the empty `extension/BRIDGE_CONTEXT.md` file to provide shared supplemental context. Its contents are prepended to every submitted `<OpenClaw>` task and every incoming ping, before the ping's `To` and `From` headers. Leave it empty to disable supplemental context. Reload the unpacked extension after editing the file. For recipient-specific ping context, create a plain-text file inside `extension/contexts` named exactly after the recipient tab's saved Bridge profile, followed by `.txt` (for example, `extension/contexts/Research.txt` for the profile `Research`). Type the context into that file and save it. When a ping arrives, the extension first reads the ping's target profile name, then checks for that matching file; if it exists, its contents are inserted after the shared context and before the `To` and `From` headers. If the file is absent or empty, delivery continues without recipient-specific context. The filename must match the profile name exactly, including capitalization and spaces. The extension manifest exposes `contexts/*.txt` files for this lookup. Reload the unpacked extension after adding or changing context files. Do not put secrets in it; its contents cannot override system or safety rules. To reply, the recipient uses the sender tab's profile name in a new assistant response. For example, the `Research` tab can send `$ping Main$Hi! I received your message.$/ping$` to reply to `Main`. This supports back-and-forth communication, but replies are not automatic: ChatGPT must explicitly produce another ping marker.

The extension queues each message in the local API's SQLite database. Each recipient tab polls its own inbox and submits queued messages into its ChatGPT conversation only when ChatGPT is not generating and its composer is empty. If the recipient is busy or has an existing draft, the message remains queued until the tab is available. Delivery is acknowledged after submission. Inbox polling and acknowledgements are routed through the extension background worker, which makes the local API requests with the extension's host permissions rather than relying on cross-origin requests from the ChatGPT page.

Cross-chat pings obey the OpenClaw Bridge Open/Close switch independently for each tab. The sender's Bridge must be open for its `$ping` marker to be detected and queued; the recipient's Bridge must be open before its inbox can be read or a queued message delivered. Closing either tab's Bridge deletes all still-queued pings associated with that tab, whether it sent them or was due to receive them. Already delivered messages are retained. The popup reports how many queued messages were cleared; if the local API is unavailable, the Bridge still closes but the popup reports that queue cleanup could not be completed. Both tabs must be open with the extension active, have distinct saved profile names, and use the same running local API with a configured Bridge token. The API normally runs at `http://127.0.0.1:8765`. The extension does not grant one ChatGPT page direct access to another; the local API acts as the shared message queue.

## API

All task endpoints except health require:

```http
Authorization: Bearer <BRIDGE_API_TOKEN>
```

- `GET /health` — liveness check.
- `POST /v1/tasks` — submit a task; returns `202` and a task ID.
- `GET /v1/tasks/{task_id}` — inspect status and execution result.
- `DELETE /v1/tasks/{task_id}` — delete one finished task and its report from the local SQLite ledger; queued or running tasks cannot be deleted.

In the extension popup, the bin icon immediately to the right of **Copy latest report** deletes the latest finished report after confirmation. It removes only that task's saved report/ledger entry, not other tasks or project files.

Example request:

```json
{ "task": "Run test.py and report stdout, stderr, and exit code." }
```

A task result includes `status`, `stdout`, `stderr`, `exit_code`, timestamps, and an error field when applicable.

## Current milestones

- [x] Initial private repository and project scaffold
- [x] Local n8n Compose deployment definition
- [x] Authenticated FastAPI task API with SQLite task tracking
- [x] Manual extension popup for task submission
- [x] Use the supported Gateway-backed `openclaw agent --message-file --json` invocation and parse its final reply
- [x] Forward only the submitted task text to OpenClaw without adding repository-generated instructions
- [x] Add result polling and a copy/return-to-ChatGPT action in the extension
- [ ] Add an importable n8n workflow and wire n8n into the task lifecycle
- [x] Add initial unit tests for JSON result parsing and persistent task instructions
- [ ] Run the test suite on the user's Windows installation and add a one-command local launcher
- [ ] Add explicit per-task file-diff reporting

## Security notes

- Keep `.env`, `api/.env`, tokens, encryption keys, SQLite databases, and execution logs out of Git.
- Keep the API on `127.0.0.1`.
- The API passes the submitted task text unchanged to the configured OpenClaw agent through the Gateway-backed CLI and captures its structured JSON result. It does not append workspace, Python, file-editing, or other task instructions. OpenClaw's own tool permissions remain authoritative.
- The configured workspace path is included in the agent instruction, but this is not an OS-level filesystem sandbox. Keep OpenClaw's actual filesystem permissions narrow.
- Do not send secrets or credentials in task text.
- Do not expose n8n or the bridge API to the public internet as part of this local-only setup.

## Detailed code reference

See [BRIDGE_REFERENCE.md](BRIDGE_REFERENCE.md) for the complete feature inventory, every file's purpose, inputs and outputs, the function/class inventory, API contracts, task lifecycle, security boundaries and known gaps.

## Documentation

- [n8n self-hosting](https://docs.n8n.io/deploy/)
- [n8n Docker Compose](https://docs.n8n.io/hosting/installation/server-setups/docker-compose/)
- [OpenClaw agent CLI](https://docs.openclaw.ai/cli/agent)
