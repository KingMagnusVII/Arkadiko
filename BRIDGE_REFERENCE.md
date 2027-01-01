# OpenClaw ChatGPT Bridge — Complete Code and File Reference

This document describes the current tab-profile implementation on the `main` branch. It documents source behavior; it does not claim the project has been integration-tested on the user's Windows PC.

## 1. Architecture

A new assistant message containing `$OpenClaw$...$/OpenClaw$` is detected by the ChatGPT content script. The extension service worker identifies the sender's Chrome tab ID, resolves that tab's Bridge profile, submits the task and profile metadata to FastAPI, and polls the returned task ID. The report is saved under that profile and sent to the same originating tab.

```text
ChatGPT assistant turn
  -> content.js extracts complete $OpenClaw$ task
  -> background.js receives sender.tab.id
  -> tabProfiles[tabId] resolves profile ID and display name
  -> POST /v1/tasks { task, profile_id, profile_name, tab_id }
  -> FastAPI persists profile metadata with task in SQLite
  -> OpenClaw CLI executes task using configured OPENCLAW_PROFILE
  -> background.js polls GET /v1/tasks/{task_id}
  -> report saved in bridgeProfileResults[profile_id]
  -> chrome.tabs.sendMessage(originatingTabId, report)
  -> content.js inserts and submits report in that tab's ChatGPT conversation

Cross-chat ping path:
  -> content.js detects $ping Target$Message$/ping$ in a new assistant turn
  -> background.js resolves the unique recipient profile and checks both Bridge states
  -> POST /v1/cross-convo/messages stores the ping and its idempotency key
  -> recipient content.js polls its inbox through background.js
  -> GET /v1/context/{profile_name} loads optional root-level recipient context
  -> recipient content.js inserts context, To/From headers, and message
  -> ack -> start -> Send -> complete consumes the queue and dedup records
```

The Bridge profile is a **per-browser-tab task and output namespace**. It is separate from the OpenClaw CLI profile selected by `OPENCLAW_PROFILE`. Multiple ChatGPT tabs can therefore have separate Bridge histories while still using the same configured OpenClaw agent profile and workspace.

The extension is an explicitly armed relay, not a native ChatGPT tool. It watches new assistant turns for complete task and ping tags only while armed. Incoming pings are read from the recipient tab's inbox; the extension resolves the target profile name and requests the matching root-level `context_injection/{profile_name}.txt` file through the authenticated local API before inserting the routing headers and message. The context-window-full watcher clicks the New chat button in ChatGPT's specific warning panel while the Bridge is armed.

The configured working directory is not an OS-level sandbox. The bridge forwards task text unchanged and does not add repository-generated task instructions. OpenClaw's actual Windows permissions remain the security boundary.

## 2. Tab profile behavior

- Each ChatGPT tab gets a profile record stored in Chrome extension local storage under `tabProfiles[String(tabId)]`.
- A profile contains `id` (UUID), `name`, `tabId`, and `createdAt`. The popup creates a default name of `ChatGPT` the first time it sees a tab. Legacy generated names in the form `Tab 123` are normalized to `ChatGPT`.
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
2. Complete `$OpenClaw$...$/OpenClaw$` block extraction.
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
20. Unauthenticated liveness endpoint.
21. Cross-chat ping queue with recipient-scoped inbox polling, serialized Bridge-close cleanup, and idempotency protection.
22. Recipient-specific context injection from root-level `context_injection/{profile_name}.txt` files through an authenticated API endpoint.

## 4. Repository layout

```text
.gitignore
.github/workflows/ci.yml
README.md
BRIDGE_REFERENCE.md
context_injection/
  ├── Ordis.txt
  ├── Magnus.txt
  ├── Orchestrator.txt
  └── README.md
api/main.py
api/profile_system.py
api/cross_convo.py
api/requirements.txt
api/.env.example
api/test_main.py
api/test_cross_convo.py
extension/manifest.json
extension/popup.html
extension/popup.js
extension/content.js
extension/background.js
images/Extension_Pop-up.png
images/logo.png
```

## 5. File reference

### `.gitignore`
Excludes local environment files, tokens, keys, SQLite/database files, Python cache/bytecode, virtual environments, coverage output, node_modules and OS junk.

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
- `startup()`: creates or migrates the task table, resumes tasks that were still queued (they had not started), and marks tasks that were running at restart as failed with an explicit unknown-outcome warning. Running tasks are not replayed automatically because they may already have caused external side effects.
- `health()`: unauthenticated liveness response; does not test OpenClaw connectivity.
- `get_profile_context(profile_name)`: returns the matching UTF-8 context file from the repository-root `context_injection/` directory; validates the profile name and confines resolved paths to that directory.
- `insert_task_record(...)` / `update_task_record(...)`: keep SQLite writes in worker threads when called from async task execution.
- `start_background_task(coroutine)`: retains a strong reference to each in-flight task until completion.
- `mark_task_failed(task_id, message)`: records execution failures without masking the original error.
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
- `GET /v1/context/{profile_name}`: authenticated read of one recipient's root-level context file.

### `api/cross_convo.py`
Owns the SQLite-backed cross-chat ping lifecycle:
- Creates and migrates the message and idempotency tables.
- Queues pings with sender/recipient tab IDs, saved profile names, and stable profile IDs. Cleanup uses stable IDs for new records; display-name matching is limited to legacy rows.
- Formats canonical `To:` and `From:` headers in inbox responses.
- Atomically claims and starts deliveries; completed sends consume both queue and dedup records.
- Keeps stale or interrupted submissions internally marked `uncertain` instead of blindly retrying them, preventing accidental duplicate delivery.
- Deletes all queued messages and dedup records associated with a tab when its Bridge closes.

### `api/test_cross_convo.py`
Regression tests for concurrent claims, stale reservation handling, queue cleanup, sender/recipient headers, and idempotency.

### `api/profile_system.py`
Owns the backend profile feature in one module:
- `ProfileTaskFields`: validates optional profile ID, display name and originating tab ID for task submissions.
- `ensure_profile_schema(db)`: adds profile metadata columns to existing task tables, preserving backward-compatible defaults for old rows.
- `create_profile_router(...)`: creates authenticated `GET /v1/tasks` (optionally filtered by profile ID) and `GET /v1/profiles/{profile_id}/tasks` routes.

The browser extension still owns browser-tab profile creation, profile-name editing, queued-task/report storage and delivery to the originating tab. Those browser APIs cannot be moved into a Python backend module.

### `api/test_main.py`
Unit tests for JSON output parsing, profile request metadata, backward-compatible request defaults, task-table migration, root-level recipient context loading, missing files and path traversal rejection. Tests do not launch OpenClaw or run a live FastAPI integration flow.

### `extension/manifest.json`
Chrome Manifest V3 manifest. Grants storage and tabs permissions, registers `background.js` as the service worker and `content.js` on ChatGPT pages, and grants local API host access.

### `extension/background.js`
Owns the authenticated API handoff and polling lifecycle.

- `getConnection()`: reads the current API URL and bearer token from extension storage.
- `apiRequest(path, options)`: performs authenticated JSON requests and normalizes API errors.
- `formatReport(task, result)`: formats execution output and includes profile/tab metadata.
- `getTabProfile(tabId)`: resolves the saved Bridge profile for a sender tab and fails explicitly if identity is missing or ambiguous.
- `runTask(taskId, task, tabId, profile)`: polls the task, saves its report under the profile ID, and sends the report to the original tab ID.
- Runtime message handler: accepts task messages from the content script, serializes task creation against Bridge open/close transitions, rejects submissions after the tab is disarmed, resolves the sender tab profile, submits the task with profile metadata, stores a profile-specific queued preview and starts polling.

### `extension/content.js`
Runs on ChatGPT pages. It watches new assistant turns for complete task and ping tags while armed, waits for generation/text stability, and forwards them to the extension service worker. Incoming pings are formatted with optional recipient context loaded through the background worker before the API-generated To/From headers. Task results are inserted only when the composer is empty; existing drafts are not overwritten. It also watches for ChatGPT's visible context-window-full panel and can click that panel's New chat button when the Bridge is armed.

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
- Extension storage is local to the browser's extension profile; users with access to that browser profile may be able to use the saved token.
- Task text is untrusted input. Prompt boundaries and the configured workspace are not hardened OS isolation.
- OpenClaw executes under the Windows account and permissions of the process hosting it.
- Bridge profiles separate task metadata and displayed reports; they do not create separate Windows users, workspaces, OpenClaw agents, Gateway sessions or security permissions.
- The API currently starts task execution with an in-process asyncio task. A FastAPI process restart can interrupt a task and leave a queued/running row without a completed result.
- Tab-ID routing does not capture a durable ChatGPT conversation ID. Keep the originating tab on the same conversation until delivery finishes.

## 8. Known gaps

1. Conversation-level routing: only the originating tab ID is captured; navigation or account switching within that tab can change the destination conversation.
2. Browser tab lifecycle: profile mapping is keyed by Chrome tab ID and is not a permanent account identity.
3. Running-task crash recovery is conservative: a task that was running during an API restart is marked failed with an unknown-outcome warning and must be checked before resubmission. Tasks still queued are resumed automatically.
4. Concurrent report storage uses extension-local profile maps; the task ledger in SQLite remains the durable source of task history.
5. No independently measured workspace file-diff reporting.
6. No OS-level workspace sandbox, task cancellation or rate limiting.
7. No full browser/API integration tests or live Windows runtime verification.

## 9. Suggested verification

1. Install API dependencies from `api/requirements.txt`.
2. Run both API test modules from the `api` directory with `python -m unittest -v test_main.py test_cross_convo.py`.
3. Start Uvicorn on `127.0.0.1:8765`.
4. Reload the unpacked extension from `extension/` and refresh ChatGPT tabs.
5. Open two ChatGPT tabs. Give each a distinct profile name in the extension popup.
6. Open the Bridge in both tabs and submit different harmless tagged tasks and pings.
7. Confirm reports return to their originating tabs and ping headers/context match the recipient and sender profiles.
8. Query `GET /v1/profiles/{profile_id}/tasks` for each profile and confirm task histories do not mix.
9. Close one tab and verify the other tab continues to operate normally.

---
Keep this reference synchronized whenever source files change. This document distinguishes implemented behavior from placeholders and future work.

## Local terminal execution (`$exec$`)

The browser content script detects complete `$exec$command$/exec$` blocks only in newly observed assistant turns while that tab's Bridge is open. It routes each newly detected command through the extension service worker to the authenticated local API without a browser confirmation prompt. The API opens a separate Windows Command Prompt window with `cmd.exe /k`; this path never invokes OpenClaw.

The API implementation is `api/terminal_exec.py`, registered from `api/main.py` at `POST /v1/terminal/execute`. It checks command segments against exactly the `DENIED_COMMANDS` list in `api/terminal_exec.py`: `mkfs`, `format`, `mount`, `umount`, `fdisk`, `dd`, `parted`, `diskpart`, `sudo`, `su`, `passwd`, `adduser`, `useradd`, `usermod`, `groupadd`, `chsh`, `visudo`, `shutdown`, `reboot`, `halt`, `poweroff`, `init`, `iptables`, `firewall`, `netsh`, `sfc`, `bcdedit`, `reg`, `net`, `sc`, `runas`, `cipher`, `takeown`, `Remove-Item`, `Clear-Content`, `Set-Content`, `icacls`, `diskmgmt.msc`, `net1`, `taskkill`, `Stop-Computer`, `Restart-Computer`, and `Set-ExecutionPolicy`. Matching is case-insensitive. Shell operators, command chaining, pipes and redirection are supported by passing the command to Command Prompt.

**Security limitation:** this denylist is a guardrail, not a sandbox. It cannot cover every dangerous program, wrapper, option, alias, or side effect. Commands run automatically without browser confirmation and inherit the Windows permissions of the API process. Use only trusted assistant output and inspect commands before enabling the feature. Regression tests are in `api/test_terminal_exec.py`.



### Cross-chat queue persistence

Closing or reopening a Bridge does not delete queued pings. A reservation safely aborted before submission is released back to the inbox. Once a ping enters the sending state, it is never automatically re-queued after an uncertain outcome. Safely cancellable messages are cleaned up only when their browser tab is actually closed.


Closing the sender's browser tab does not cancel outbound pings already queued for another recipient. Tab-close cleanup is scoped to messages addressed to the closed tab.
