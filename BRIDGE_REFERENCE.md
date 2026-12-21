# OpenClaw ChatGPT Bridge — Complete Code and File Reference

This document describes the current tab-profile implementation on the `main` branch. It documents source behavior; it does not claim the project has been integration-tested on the user's Windows PC.

## 1. Architecture

A new assistant message containing `<OpenClaw>...</OpenClaw>` is detected by the ChatGPT content script. The extension service worker identifies the sender's Chrome tab ID, resolves that tab's Bridge profile, submits the task and profile metadata to FastAPI, and polls the returned task ID. The report is saved under that profile and sent to the same originating tab.

```text
ChatGPT assistant turn
  -> content.js extracts complete <OpenClaw> task
  -> background.js receives sender.tab.id
  -> tabProfiles[tabId] resolves profile ID and display name
  -> POST /v1/tasks { task, profile_id, profile_name, tab_id }
  -> FastAPI persists profile metadata with task in SQLite
  -> OpenClaw CLI executes task using configured OPENCLAW_PROFILE
  -> background.js polls GET /v1/tasks/{task_id}
  -> report saved in bridgeProfileResults[profile_id]
  -> chrome.tabs.sendMessage(originatingTabId, report)
  -> content.js inserts and submits report in that tab's ChatGPT conversation
```

The Bridge profile is a **per-browser-tab task and output namespace**. It is separate from the OpenClaw CLI profile selected by `OPENCLAW_PROFILE`. Multiple ChatGPT tabs can therefore have separate Bridge histories while still using the same configured OpenClaw agent profile and workspace.

The extension is an explicitly armed relay, not a native ChatGPT tool. It watches new assistant turns for complete tags only while armed. The context-window-full watcher clicks the New chat button in ChatGPT's specific warning panel while the Bridge is armed.

The configured working directory is not an OS-level sandbox. The bridge forwards task text unchanged and does not add repository-generated task instructions. OpenClaw's actual Windows permissions remain the security boundary.

## 2. Tab profile behavior

- Each ChatGPT tab gets a profile record stored in Chrome extension local storage under `tabProfiles[String(tabId)]`.
- A profile contains `id` (UUID), `name`, `tabId`, and `createdAt`. The popup creates a default name such as `Tab 123` the first time it sees a tab.
- The extension popup lists all tab profiles known to this Chrome extension profile. The user can switch the viewed profile, inspect that profile's queued task or latest report, copy/delete its latest finished report, and edit its display name.
- Switching the viewed profile does not change which browser tab is armed: Open/Close Bridge always targets the currently active ChatGPT tab. The selected profile's name is saved against its own original tab ID.
- Task submission reads the latest profile mapping for the sender's tab ID. It does not rely on whichever tab happens to be active when the task finishes.
- The API stores `profile_id`, `profile_name`, and `tab_id` on every task row.
- Completed reports and queued-task previews are stored by profile ID in `bridgeProfileResults` and `bridgeProfileQueuedTasks`. The popup displays the active tab's profile data rather than another tab's latest result.
- The background worker delivers a result using the originating `tabId` captured when the task was submitted.
- The API provides `GET /v1/profiles/{profile_id}/tasks` and `GET /v1/tasks?profile_id=...` for profile-scoped history.

**Tab identity limitation:** Chrome tab IDs identify tabs within the browser runtime; they are not a permanent identity for a person or ChatGPT account. Closing and reopening a tab may create a new profile. A profile is not inferred from ChatGPT login cookies and is not shared across separate Chrome browser profiles or devices. If a tab navigates to another conversation or switches ChatGPT accounts before its task returns, tab-ID routing alone cannot guarantee the report lands in the original conversation. Keep the originating tab on the originating conversation until delivery completes.

## 3. Implemented features

1. User-armed automatic task handoff from new assistant turns.
2. Complete `<OpenClaw>...</OpenClaw>` block extraction.
3. Automatic tab-profile creation and profile-name editing in the popup.
4. Profile metadata attached to task submissions and SQLite records.
5. Per-profile queued-task and completed-report storage in extension local storage.
6. Delivery to the originating Chrome tab ID.
7. Bearer-token authentication for protected API endpoints.
8. Pydantic request validation; task field length 1–12,000 characters.
9. UUID task IDs and UUID Bridge profile IDs.
10. SQLite task ledger with status, timestamps, stdout, stderr, exit code, error and profile metadata.
11. Background asyncio execution; POST returns HTTP 202 quickly.
12. OpenClaw CLI invocation using configured agent ID, profile and timeout.
13. JSON result parsing with plain-text fallback.
14. Subprocess timeout handling.
15. Profile-filtered task history endpoints.
16. Protection against overwriting an existing ChatGPT draft before result submission.
17. Popup profile selector for viewing any known tab profile's latest report or queued task.
18. Popup copy and delete controls for the selected profile's latest report.
19. Editable display names for the selected profile, including profiles belonging to other tabs.
18. Unauthenticated liveness endpoint.
19. Optional n8n Compose service scaffold; n8n is not part of the current task lifecycle.

## 4. Repository layout

```text
.gitignore
.env.example
compose.yaml
README.md
BRIDGE_REFERENCE.md
api/main.py
api/profile_system.py
api/requirements.txt
api/.env.example
api/test_main.py
extension/manifest.json
extension/popup.html
extension/popup.js
extension/content.js
extension/background.js
```

## 5. File reference

### `.gitignore`
Excludes local environment files, tokens, keys, SQLite/database files, Python cache/bytecode, virtual environments, coverage output, node_modules and OS junk.

### `compose.yaml`
Defines the optional local n8n Docker service. It binds the UI to loopback port 5678, persists n8n state in a named volume and includes a health check. FastAPI does not call n8n.

### `api/requirements.txt`
Lists FastAPI, Uvicorn, Pydantic and python-dotenv. These are API dependencies and do not pin the interpreter OpenClaw may use for user tasks.

### `api/.env.example`
Template for the local API and OpenClaw CLI settings. Important values:
- `BRIDGE_API_TOKEN`: required bearer token for protected API endpoints.
- `OPENCLAW_COMMAND` / `OPENCLAW_ENTRYPOINT`: CLI executable and optional entrypoint.
- `OPENCLAW_PROFILE`: OpenClaw runtime profile (default template value: `magnus`). This is not a ChatGPT-tab Bridge profile.
- `OPENCLAW_AGENT_ID`: agent passed to the CLI.
- `OPENCLAW_WORKSPACE`: subprocess working directory; not an OS sandbox.
- `OPENCLAW_TIMEOUT_SECONDS`: task timeout.

### `api/main.py`
Owns core task validation, authentication, task persistence and OpenClaw execution. It imports `ProfileTaskFields`, `ensure_profile_schema` and `create_profile_router` from `profile_system.py`, then registers the profile router. The task table's profile columns and profile-scoped task-list endpoints are delegated to that module.

Configuration constants: `BASE_DIR`, `TOKEN`, `OPENCLAW_COMMAND`, `OPENCLAW_ENTRYPOINT`, `OPENCLAW_PROFILE`, `OPENCLAW_AGENT_ID`, `WORKSPACE`, `TIMEOUT`, and `DB_PATH`.

Classes and functions:
- `TaskRequest`: validates task text, Bridge profile ID/name and optional originating tab ID.
- `utc_now()`: returns an ISO-8601 UTC timestamp.
- `connect_db()`: opens the SQLite ledger.
- `db_connection()`: connection context manager with commit/rollback/close behavior.
- `ensure_task_schema(db)`: creates the tasks table and migrates existing databases by adding `profile_id`, `profile_name`, and `tab_id` columns. Existing task rows receive the `default` profile.
- `require_token(authorization)`: validates the Bearer token using constant-time comparison.
- `task_record(row)`: converts a SQLite row to a JSON-compatible dictionary.
- `extract_agent_output(raw_stdout)`: extracts final/payload text and structured errors from CLI JSON; preserves plain text.
- `run_openclaw(task_id, task)`: updates task lifecycle fields, launches the configured OpenClaw CLI, captures output and records success/failure.
- `startup()`: creates or migrates the task table before requests are accepted.
- `health()`: unauthenticated liveness response; does not test OpenClaw connectivity.
- `submit_task(body)`: inserts a queued task with profile metadata, starts its background run and returns HTTP 202.
- `list_tasks(profile_id, limit)`: lists recent tasks, optionally filtered by Bridge profile ID.
- `list_profile_tasks(profile_id, limit)`: lists tasks belonging to exactly one profile.
- `get_task(task_id)`: returns one task record or HTTP 404.
- `delete_task(task_id)`: deletes a finished task only; queued/running tasks return HTTP 409.

SQLite task columns:
- `task_id`: UUID primary key.
- `task`, `status`, `created_at`, `started_at`, `completed_at`.
- `stdout`, `stderr`, `exit_code`, `error`.
- `profile_id`: stable Bridge profile UUID.
- `profile_name`: profile display name captured at submission time.
- `tab_id`: originating Chrome tab ID.

HTTP API:
- `GET /health`: unauthenticated liveness check.
- `POST /v1/tasks`: authenticated JSON body `{"task":"...", "profile_id":"...", "profile_name":"...", "tab_id":123}`; returns HTTP 202 with task ID and profile ID. The profile fields are optional for older clients; defaults are `default`, `Default`, and null.
- `GET /v1/tasks`: authenticated recent task list; optional `profile_id` and `limit` query parameters.
- `GET /v1/profiles/{profile_id}/tasks`: authenticated profile-specific task list.
- `GET /v1/tasks/{task_id}`: authenticated status and execution result.
- `DELETE /v1/tasks/{task_id}`: authenticated deletion of a finished task/report.

### `api/profile_system.py`
Owns the backend profile feature in one module:
- `ProfileTaskFields`: validates optional profile ID, display name and originating tab ID for task submissions.
- `ensure_profile_schema(db)`: adds profile metadata columns to existing task tables, preserving backward-compatible defaults for old rows.
- `create_profile_router(...)`: creates authenticated `GET /v1/tasks` (optionally filtered by profile ID) and `GET /v1/profiles/{profile_id}/tasks` routes.

The browser extension still owns browser-tab profile creation, profile-name editing, queued-task/report storage and delivery to the originating tab. Those browser APIs cannot be moved into a Python backend module.

### `api/test_main.py`
Unit tests for JSON output parsing, profile request metadata, backward-compatible request defaults, migration of an existing SQLite table and idempotent schema setup. Tests do not launch OpenClaw or run a live FastAPI integration flow.

### `extension/manifest.json`
Chrome Manifest V3 manifest. Grants storage and tabs permissions, registers `background.js` as the service worker and `content.js` on ChatGPT pages, and grants local API host access.

### `extension/background.js`
Owns the authenticated API handoff and polling lifecycle.

- `getConnection()`: reads the current API URL and bearer token from extension storage.
- `apiRequest(path, options)`: performs authenticated JSON requests and normalizes API errors.
- `formatReport(task, result)`: formats execution output and includes profile/tab metadata.
- `getTabProfile(tabId)`: resolves or creates the Bridge profile associated with a sender tab.
- `runTask(taskId, task, tabId, profile)`: polls the task, saves its report under the profile ID, and sends the report to the original tab ID.
- Runtime message handler: accepts task messages from the content script, resolves the sender tab profile, submits the task with profile metadata, stores a profile-specific queued preview and starts polling.

### `extension/content.js`
Runs on ChatGPT pages. It watches new assistant turns for complete task tags while armed, waits for generation/text stability, and forwards task text to the extension service worker. When a result arrives, it checks that the composer is empty, inserts the report and submits it. It does not overwrite an existing draft. It also watches for ChatGPT's visible context-window-full panel and can click that panel's New chat button when the Bridge is armed.

### `extension/popup.html`
Defines the dark monochrome popup shell, API URL/token fields, open/close controls, status, report surface and copy/delete controls. The profile selector and name editor are created by `popup.js` inside the existing popup layout.

### `extension/popup.js`
Owns popup settings, profile selection/editing and profile-specific report display.

- Resolves the active ChatGPT tab and reads/creates its profile record.
- Adds a selector containing all known tab profiles, a profile-name field and Save tab profile control.
- Persists profile names in `chrome.storage.local.tabProfiles`, keyed by tab ID.
- Opens/closes the content-script Bridge for the active ChatGPT tab.
- Defaults to the active tab profile and lets the user switch the displayed view to another known profile's queued task or latest report. Switching the view does not redirect task submissions or change the tab targeted by Open/Close Bridge.
- Copies or deletes the latest finished report for the selected profile.
- Watches storage changes to refresh profile/status/report UI.

## 6. Task lifecycle

```text
new assistant tag -> queued -> running -> completed
                                  \-> failed (error/timeout)
```

The API considers a task successful when the CLI exit code is zero and the parsed agent response contains no structured error. Tasks remain queryable in SQLite until deleted.

## 7. Security and trust model

- Keep the API bound to `127.0.0.1`; do not expose it publicly without a separate security design.
- Protected routes require the Bridge bearer token.
- Keep real tokens, n8n encryption keys and local databases out of Git.
- Extension storage is local to the browser's extension profile; users with access to that browser profile may be able to use the saved token.
- Task text is untrusted input. Prompt boundaries and the configured workspace are not hardened OS isolation.
- OpenClaw executes under the Windows account and permissions of the process hosting it.
- Bridge profiles separate task metadata and displayed reports; they do not create separate Windows users, workspaces, OpenClaw agents, Gateway sessions or security permissions.
- The API currently starts task execution with an in-process asyncio task. A FastAPI process restart can interrupt a task and leave a queued/running row without a completed result.
- Tab-ID routing does not capture a durable ChatGPT conversation ID. Keep the originating tab on the same conversation until delivery finishes.

## 8. Known gaps

1. Conversation-level routing: only the originating tab ID is captured; navigation or account switching within that tab can change the destination conversation.
2. Browser tab lifecycle: profile mapping is keyed by Chrome tab ID and is not a permanent account identity.
3. Crash recovery: interrupted in-process tasks are not automatically resumed or marked failed at startup.
4. Concurrent report storage uses extension-local profile maps; the task ledger in SQLite remains the durable source of task history.
5. No independently measured workspace file-diff reporting.
6. No OS-level workspace sandbox, task cancellation or rate limiting.
7. No full browser/API integration tests or live Windows runtime verification.
8. n8n remains an optional scaffold and is not connected to task execution.

## 9. Suggested verification

1. Install API dependencies and run `python -m unittest -v test_main.py` from the `api` directory.
2. Start Uvicorn on `127.0.0.1:8765`.
3. Reload the unpacked extension from `extension/` and refresh ChatGPT tabs.
4. Open two ChatGPT tabs. Give each a distinct profile name in the extension popup.
5. Open the Bridge in both tabs and submit different harmless tagged tasks.
6. Confirm each report returns to its originating tab and that the popup shows only the active tab's profile report.
7. Query `GET /v1/profiles/{profile_id}/tasks` for each profile and confirm task histories do not mix.
8. Close one tab and verify the other tab continues to operate normally.

---
Keep this reference synchronized whenever source files change. This document distinguishes implemented behavior from placeholders and future work.
