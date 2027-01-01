// Extension service worker: authenticated local API handoff and result polling.
const DEFAULT_ENDPOINT = "http://127.0.0.1:8765";
const POLL_INTERVAL_MS = 250;
const MAX_POLL_ATTEMPTS = 1320;

function normalizeLocalEndpoint(value) {
  let url;
  try {
    url = new URL(String(value || DEFAULT_ENDPOINT).trim());
  } catch {
    throw new Error("The API URL must be a valid local HTTP URL.");
  }
  if (url.protocol !== "http:" ||
      !["127.0.0.1", "localhost"].includes(url.hostname) ||
      url.username || url.password || url.search || url.hash ||
      (url.pathname !== "/" && url.pathname !== "")) {
    throw new Error("The API URL must use HTTP on 127.0.0.1 or localhost.");
  }
  return url.origin;
}

async function getConnection() {
  const saved = await chrome.storage.local.get(["endpoint", "token"]);
  const endpoint = normalizeLocalEndpoint(saved.endpoint || DEFAULT_ENDPOINT);
  const token = (saved.token || "").trim();
  if (!token) throw new Error("Add your local Bridge token in the extension popup first.");
  return { endpoint, token };
}

async function apiRequest(path, options = {}) {
  const { endpoint, token } = await getConnection();
  const response = await fetch(endpoint + path, {
    ...options,
    headers: {
      "Authorization": "Bearer " + token,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(options.headers || {})
    }
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = payload.detail || response.statusText || "Local API request failed.";
    const message = typeof detail === "string" ? detail : JSON.stringify(detail);
    // Include the route and status so server-side failures can be isolated
    // without requiring the user to inspect the API terminal.
    throw new Error("Bridge API " + response.status + " at " + path + ": " + message);
  }
  return payload;
}

function delay(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function formatReport(task, result) {
  const lines = [
    "OpenClaw execution report",
    "Profile: " + (result.profile_name || "Default") + " (" + (result.profile_id || "default") + ")",
    "Source tab: " + (result.tab_id ?? "unknown"),
    "Status: " + (result.status || "unknown").toUpperCase(),
    "Task: " + task,
    "Exit code: " + (result.exit_code ?? "not available"),
    "",
    "STDOUT:",
    result.stdout || "(empty)",
    "",
    "STDERR:",
    result.stderr || "(empty)"
  ];
  if (result.error) lines.push("", "Error:", result.error);
  lines.push("", "Files changed: not independently measured by the bridge. Ask OpenClaw for its reported file list.");
  return lines.join("\n");
}

async function isBridgeEnabledForTab(tabId) {
  if (!Number.isInteger(tabId)) return false;
  const { bridgeTabStates = {} } = await chrome.storage.local.get("bridgeTabStates");
  return bridgeTabStates[String(tabId)] === true;
}

const terminalResultDeliveryTails = new Map();
// Serialize read-modify-write updates to each shared storage record. Chrome
// storage has no compare-and-swap, so concurrent tab writes otherwise lose data.
const storageMutationTails = new Map();
function withStorageMutation(key, mutate) {
  const previous = storageMutationTails.get(key) || Promise.resolve();
  const current = previous.catch(() => {}).then(async () => {
    const saved = await chrome.storage.local.get(key);
    const next = await mutate(saved[key]);
    await chrome.storage.local.set({ [key]: next });
    return next;
  });
  storageMutationTails.set(key, current);
  return current.finally(() => {
    if (storageMutationTails.get(key) === current) storageMutationTails.delete(key);
  });
}

// Persist a tab-scoped timeline so the popup can show each handoff stage.
async function updateTerminalProgress(tabId, stage, message, kind = "working") {
  const key = String(tabId);
  await withStorageMutation("bridgeTerminalProgress", all => {
    all = all || {};
    const current = all[key] || { steps: [] };
    const steps = [...(current.steps || []), { stage, message, kind, at: new Date().toISOString() }].slice(-8);
    return { ...all, [key]: {
      command: current.command || "", steps, stage, updatedAt: new Date().toISOString()
    }};
  });
  await chrome.storage.local.set({ bridgeLastStatus: { message, kind, tabId, stage } });
}
async function beginTerminalProgress(tabId, command) {
  await withStorageMutation("bridgeTerminalProgress", all => ({
    ...(all || {}),
    [String(tabId)]: {
      command, stage: "processing", updatedAt: new Date().toISOString(),
      steps: [{ stage: "processing", message: "Processing terminal request", kind: "working", at: new Date().toISOString() }]
    }
  }));
  await chrome.storage.local.set({
    bridgeLastStatus: { message: "Processing terminal request…", kind: "working", tabId, stage: "processing" }
  });
}

// Recover when an already-open ChatGPT tab has no active content-script receiver.
// This commonly happens after reloading the extension without reloading the page.
async function sendTerminalResultToTab(tabId, payload) {
  try {
    return await chrome.tabs.sendMessage(tabId, payload);
  } catch (error) {
    const message = String(error?.message || error || "");
    if (!/receiving end does not exist|could not establish connection|no receiver/i.test(message)) {
      throw error;
    }
    const tab = await chrome.tabs.get(tabId);
    if (!tab?.url?.startsWith("https://chatgpt.com/")) {
      throw new Error("The original ChatGPT tab is no longer available for terminal output delivery.");
    }
    await chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] });
    // Let the injected script register its message listener and restore tab state.
    await delay(150);
    return chrome.tabs.sendMessage(tabId, payload);
  }
}

// Persisted reports survive a missing content script, occupied composer, or
// lost message response. Per-tab serialization makes retries duplicate-safe.
async function deliverPendingTerminalResults(tabId) {
  if (!Number.isInteger(tabId) || !(await isBridgeEnabledForTab(tabId))) return;
  const previous = terminalResultDeliveryTails.get(tabId) || Promise.resolve();
  const current = previous.catch(() => {}).then(async () => {
    const saved = await chrome.storage.local.get("bridgePendingTerminalResults");
    for (const [resultId, entry] of Object.entries(saved.bridgePendingTerminalResults || {})) {
      if (Number(entry.tabId) !== tabId) continue;
      try {
        const delivery = await sendTerminalResultToTab(tabId, {
          type: "openclaw-bridge-insert-result", report: entry.report, resultId
        });
        if (!delivery?.ok || !delivery?.submitted || !delivery?.confirmed) {
          throw new Error(delivery?.error || "ChatGPT did not confirm terminal output submission.");
        }
        await withStorageMutation("bridgePendingTerminalResults", pending => {
          const next = { ...(pending || {}) };
          if (next[resultId]?.report === entry.report) delete next[resultId];
          return next;
        });
        await updateTerminalProgress(tabId, "submitted", "ChatGPT confirmed the execution report was sent.", "completed");
      } catch (error) {
        // Keep the report queued for safe reconciliation, but do not surface
        // repeated delivery warnings in the popup. The queue remains internal.
        console.warn("Terminal result remains queued for tab " + tabId + ":", error);
      }
    }
  });
  terminalResultDeliveryTails.set(tabId, current);
  try { await current; }
  finally {
    if (terminalResultDeliveryTails.get(tabId) === current) terminalResultDeliveryTails.delete(tabId);
  }
}

const tabOperationTails = new Map();
const activePingSubmissions = new Map();
const activeTerminalExecutions = new Map();
// Serialize state changes per tab by chaining each operation after the prior
// promise. A failed operation is swallowed only for queue progression; its own
// caller still receives the original rejection from `current`.
function withTabOperation(tabId, operation) {
  const previous = tabOperationTails.get(tabId) || Promise.resolve();
  const current = previous.catch(() => {}).then(operation);
  tabOperationTails.set(tabId, current);
  return current.finally(() => { if (tabOperationTails.get(tabId) === current) tabOperationTails.delete(tabId); });
}
// Closing a Bridge must wait for submissions that already passed their
// final open-state check. Otherwise queue cleanup could run first and a ping
// POST could recreate the row immediately after it was deleted.
async function waitForActiveBridgeOperations(tabId, timeoutMs = 5000) {
  const active = [
    ...(activePingSubmissions.get(tabId)?.values() || []),
    ...(activeTerminalExecutions.get(tabId)?.values() || [])
  ];
  if (!active.length) return true;
  // A closed or suspended tab may never send its end notification. Bound the
  // wait and persist cleanup intent instead of blocking Bridge shutdown forever.
  return Promise.race([
    Promise.all(active.map(item => item.promise)).then(() => true),
    new Promise(resolve => setTimeout(() => resolve(false), timeoutMs))
  ]);
}

// Acquire both tab locks in numeric order so simultaneous cross-pings cannot deadlock.
function withTabOperations(tabIds, operation) {
  const orderedIds = [...new Set(tabIds)].sort((a, b) => a - b);
  const acquire = index => index >= orderedIds.length
    ? operation()
    : withTabOperation(orderedIds[index], () => acquire(index + 1));
  return acquire(0);
}
async function clearTabPingQueue(tabId) {
  // Queue rows may outlive a browser tab if an earlier tab-close event was
  // missed. Prefer the stable profile ID; the API uses the name only for legacy rows.
  return withTabOperation(-1, async () => {
    const key = String(tabId);
    const [{ bridgePendingQueueCleanup = {} }, { tabProfiles = {} }] =
      await Promise.all([
        chrome.storage.local.get("bridgePendingQueueCleanup"),
        chrome.storage.local.get("tabProfiles")
      ]);
    const profileName = String(tabProfiles[key]?.name || "").trim();
    const profileId = String(tabProfiles[key]?.id || "").trim();
    await chrome.storage.local.set({
      bridgePendingQueueCleanup: { ...bridgePendingQueueCleanup, [key]: true }
    });

    const params = new URLSearchParams({ tab_id: key, both_directions: "true" });
    if (profileName) params.set("profile_name", profileName);
    if (profileId) params.set("profile_id", profileId);
    const [pings, tasks, terminal] = await Promise.all([
      apiRequest("/v1/cross-convo/queue?" + params.toString(), { method: "DELETE" }),
      apiRequest("/v1/profiles/" + encodeURIComponent(profileId || "default") +
        "/tasks/queue?tab_id=" + encodeURIComponent(key), { method: "DELETE" }),
      apiRequest("/v1/terminal/queue?tab_id=" + encodeURIComponent(key), { method: "DELETE" })
    ]);

    // Remove every extension-side queue/output for this tab/profile. Keep
    // bridgeTaskDispatches and server idempotency tombstones as replay guards.
    const saved = await chrome.storage.local.get([
      "bridgePendingQueueCleanup", "bridgePendingTerminalResults",
      "bridgeTerminalReports", "bridgeTerminalProgress",
      "bridgeProfileResults", "bridgeProfileQueuedTasks",
      "bridgeQueuedTask", "bridgeLastResult", "bridgeTaskDispatches"
    ]);
    const pendingResults = { ...(saved.bridgePendingTerminalResults || {}) };
    for (const [id, entry] of Object.entries(pendingResults)) {
      if (Number(entry.tabId) === tabId) delete pendingResults[id];
    }
    const reports = { ...(saved.bridgeTerminalReports || {}) };
    delete reports[key];
    const progress = { ...(saved.bridgeTerminalProgress || {}) };
    delete progress[key];
    const profileResults = { ...(saved.bridgeProfileResults || {}) };
    const profileQueued = { ...(saved.bridgeProfileQueuedTasks || {}) };
    if (profileId) {
      delete profileResults[profileId];
      delete profileQueued[profileId];
    }
    const latest = { ...(saved.bridgePendingQueueCleanup || {}) };
    delete latest[key];
    const dispatches = Object.fromEntries(
      Object.keys(saved.bridgeTaskDispatches || {}).map(requestId => [requestId, { state: "cleared" }])
    );
    const updates = {
      bridgeTaskDispatches: dispatches,
      bridgePendingQueueCleanup: latest,
      bridgePendingTerminalResults: pendingResults,
      bridgeTerminalReports: reports,
      bridgeTerminalProgress: progress,
      bridgeProfileResults: profileResults,
      bridgeProfileQueuedTasks: profileQueued,
      bridgeLastStatus: {
        message: "Bridge closed. All queued pings, tasks, and saved outputs were cleared.",
        kind: "neutral", tabId
      }
    };
    updates.bridgeQueuedTask = null;
    updates.bridgeLastResult = null;
    updates.bridgeLastTaskId = null;
    await chrome.storage.local.set(updates);
    return {
      pings: Number(pings.deleted_count) || 0,
      tasks: Number(tasks.deleted_count) || 0,
      terminal: Number(terminal.cleared_count) || 0
    };
  });
}
// Cleanup intent is persisted before the API call. If the worker or network
// stops mid-request, startup/alarm retries can finish the same cleanup later.
async function retryPendingQueueCleanups(tabId = null) {
  const saved = await chrome.storage.local.get("bridgePendingQueueCleanup");
  const pending = saved.bridgePendingQueueCleanup || {};
  const keys = tabId === null ? Object.keys(pending) : (pending[String(tabId)] ? [String(tabId)] : []);
  for (const key of keys) {
    const pendingTabId = Number(key);
    if (!Number.isInteger(pendingTabId) || pendingTabId < 0) continue;

    // A persisted close intent must survive a quick reopen. setBridgeState()
    // completes this purge before it allows the tab to become enabled again.

    // Do not remove the retry marker while a registered request can still
    // create or finish work after this cleanup pass.
    if (activePingSubmissions.get(pendingTabId)?.size ||
        activeTerminalExecutions.get(pendingTabId)?.size) continue;

    await withTabOperation(pendingTabId, async () => {
      const latest = await chrome.storage.local.get("bridgePendingQueueCleanup");
      if (!latest.bridgePendingQueueCleanup?.[key]) return;
      await clearTabPingQueue(pendingTabId);
    });
  }
}
// Open/close transitions serialize with task and ping creation. Explicit
// Bridge close purges both inbound/outbound pings and task/output queues.
async function setBridgeState(tabId, enabled, tabClosing = false) {
  return withTabOperation(tabId, async () => {
    const key = String(tabId);
    let clearedPingCount = 0;
    let queueClearError = null;
    if (enabled) {
      const pending = await chrome.storage.local.get("bridgePendingQueueCleanup");
      if (pending.bridgePendingQueueCleanup?.[key]) {
        // Do not let a quick reopen cancel a timed-out close. Wait for any
        // request that could still recreate work, purge it, then enable Bridge.
        const operationsFinished = await waitForActiveBridgeOperations(tabId);
        if (!operationsFinished) {
          throw new Error("Previous Bridge cleanup is still waiting for an active request. The Bridge remains closed.");
        }
        await clearTabPingQueue(tabId);
      }
    }
    const saved = await chrome.storage.local.get("bridgeTabStates");
    await chrome.storage.local.set({ bridgeTabStates: { ...(saved.bridgeTabStates || {}), [key]: enabled } });
    if (!enabled) {
      const submissionsFinished = await waitForActiveBridgeOperations(tabId);
      if (!submissionsFinished) {
        const pending = await chrome.storage.local.get("bridgePendingQueueCleanup");
        await chrome.storage.local.set({
          bridgePendingQueueCleanup: {
            ...(pending.bridgePendingQueueCleanup || {}),
            [String(tabId)]: true
          }
        });
        queueClearError = "An active ping submission did not settle; full queue cleanup is saved for retry.";
      } else {
        try {
          const cleared = await clearTabPingQueue(tabId);
          clearedPingCount = cleared.pings;
        } catch (error) {
          queueClearError = error.message;
        }
      }
    }
    return { enabled, clearedPingCount, queueClearError };
  });
}

async function getTabProfile(tabId) {
  const { tabProfiles = {} } = await chrome.storage.local.get("tabProfiles");
  const tabKey = String(tabId);
  let profile = tabProfiles[tabKey];

  // Resolve legacy records by their saved tabId if an older extension version
  // stored the profile under a different key. Never silently invent "ChatGPT":
  // doing so would overwrite the sender's actual identity in the From header.
  if (!profile?.id || Number(profile.tabId) !== tabId) {
    const matches = Object.values(tabProfiles).filter(item =>
      item?.id && Number(item.tabId) === tabId
    );
    if (matches.length !== 1) {
      throw new Error(
        matches.length > 1
          ? "Multiple Bridge profiles are registered for this sender tab. Re-save its profile name in the extension."
          : "No saved Bridge profile was found for the sending tab. Open the extension popup, save this tab's profile name, and try again."
      );
    }
    profile = matches[0];
    await chrome.storage.local.set({
      tabProfiles: { ...tabProfiles, [tabKey]: { ...profile, tabId } }
    });
  }

  const name = String(profile.name || "").trim();
  if (!name) {
    throw new Error("The sending tab's Bridge profile name is blank. Save a profile name in the extension before sending a ping.");
  }
  return { ...profile, name, tabId };
}

async function runTask(taskId, task, tabId, profile) {
  try {
    await chrome.storage.local.set({
      bridgeLastStatus: {
        message: "OpenClaw is working on the task in profile " + profile.name + ".",
        kind: "working", profileId: profile.id, tabId
      }
    });
    let result = null;
    for (let attempt = 0; attempt < MAX_POLL_ATTEMPTS; attempt += 1) {
      if (attempt > 0) await delay(POLL_INTERVAL_MS);
      result = await apiRequest("/v1/tasks/" + encodeURIComponent(taskId));
      if (result.status === "completed" || result.status === "failed") break;
    }
    if (!result || (result.status !== "completed" && result.status !== "failed")) {
      throw new Error("Timed out while waiting for the OpenClaw task result.");
    }

    const report = formatReport(task, result);
    const profileResult = {
      taskId, task, result, report, profileId: profile.id,
      profileName: profile.name, tabId, receivedAt: new Date().toISOString()
    };
    // Serialize the final result write with Bridge close. Without this lock,
    // a task could pass the open-state check, then recreate its saved output
    // after close had already purged that profile's storage.
    const persisted = await withTabOperation(tabId, async () => {
      if (!(await isBridgeEnabledForTab(tabId))) return false;
      const { tabProfiles = {} } = await chrome.storage.local.get("tabProfiles");
      // Do not attach a result to a deleted or replacement profile.
      if (tabProfiles[String(tabId)]?.id !== profile.id) return false;
      const { bridgeProfileResults = {}, bridgeProfileQueuedTasks = {} } =
        await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks"]);
      const nextQueued = { ...bridgeProfileQueuedTasks };
      delete nextQueued[profile.id];
      await chrome.storage.local.set({
        bridgeProfileResults: { ...bridgeProfileResults, [profile.id]: profileResult },
        bridgeProfileQueuedTasks: nextQueued,
        bridgeLastResult: profileResult,
        bridgeLastStatus: {
          message: "OpenClaw finished the task for profile " + profile.name + ". Submitting to its originating tab.",
          kind: "working", profileId: profile.id, tabId
        }
      });
      return true;
    });
    if (!persisted) {
      // Bridge close or profile deletion won the race; discard the API record.
      await apiRequest("/v1/tasks/" + encodeURIComponent(taskId), { method: "DELETE" }).catch(() => {});
      return;
    }

    try {
      const delivery = await chrome.tabs.sendMessage(tabId, {
        type: "openclaw-bridge-insert-result", report, profileId: profile.id
      });
      if (!delivery?.ok || !delivery?.submitted || !delivery?.confirmed) {
        throw new Error(delivery?.error || "ChatGPT did not confirm report submission.");
      }
      await chrome.storage.local.set({
        bridgeLastStatus: {
          message: "Report submitted to the originating tab (profile " + profile.name + ").",
          kind: "completed", profileId: profile.id, tabId, delivery
        }
      });
    } catch (error) {
      await chrome.storage.local.set({
        bridgeLastStatus: {
          message: "OpenClaw finished, but submission to tab " + tabId + " failed: " + error.message +
            " The report remains saved in profile " + profile.name + ".",
          kind: "error", profileId: profile.id, tabId, deliveryError: error.message
        }
      });
    }
  } catch (error) {
    await chrome.storage.local.set({
      bridgeLastStatus: {
        message: "Bridge error for profile " + profile.name + ": " + error.message,
        kind: "error", profileId: profile.id, tabId
      }
    });
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  // Popup commands always include the selected profile's browser tab ID.
  // This avoids relying on whichever tab happens to own the popup window.
  if (message?.type === "openclaw-bridge-get-tab-state-for-tab" ||
      message?.type === "openclaw-bridge-set-tab-state-for-tab") {
    (async () => {
      try {
        const tabId = message.tabId;
        if (!Number.isInteger(tabId)) throw new Error("Select a valid browser tab profile.");
        if (message.type === "openclaw-bridge-set-tab-state-for-tab") {
          const tab = await chrome.tabs.get(tabId);
          if (!tab?.url?.startsWith("https://chatgpt.com/")) throw new Error("The selected profile's ChatGPT tab is no longer available.");
          const state = await setBridgeState(tabId, message.enabled === true);
          sendResponse({ ok: true, tabId, ...state });
        } else {
          await retryPendingQueueCleanups(tabId).catch(error => console.warn("Pending ping cleanup retry failed", tabId, error));
          sendResponse({ ok: true, enabled: await isBridgeEnabledForTab(tabId), tabId });
        }
      } catch (error) {
        sendResponse({ ok: false, error: error.message });
      }
    })();
    return true;
  }
  if (message?.type === "openclaw-bridge-get-ping-inbox" ||
      message?.type === "openclaw-bridge-get-recipient-context" ||
      message?.type === "openclaw-bridge-ack-ping" ||
      message?.type === "openclaw-bridge-release-ping" ||
      message?.type === "openclaw-bridge-start-ping" ||
      message?.type === "openclaw-bridge-complete-ping") {
    (async () => {
      try {
        // Runtime messages from content scripts normally include sender.tab.
        // Some Chromium/Opera service-worker paths omit it, so fall back to the
        // tab ID supplied by the content script while still requiring that tab's
        // Bridge session to be enabled. Reject an explicit sender mismatch.
        const senderTabId = sender.tab?.id;
        const tabId = Number.isInteger(senderTabId) ? senderTabId : message.tabId;
        if (!Number.isInteger(tabId) || tabId !== message.tabId) {
          throw new Error("The inbox request did not match the requesting ChatGPT tab.");
        }
        // Persisted state is authoritative: a delayed poll from before Close
        // must never silently re-enable the Bridge.
        if (!(await isBridgeEnabledForTab(tabId)) &&
            message.type !== "openclaw-bridge-release-ping" &&
            message.type !== "openclaw-bridge-complete-ping") {
          throw new Error("Open the Bridge in this tab before using cross-chat pings.");
        }
        if (message.type === "openclaw-bridge-get-recipient-context") {
          const profileName = String(message.profileName || "").trim();
          if (!profileName) throw new Error("A recipient profile name is required for context lookup.");
          const result = await apiRequest("/v1/context/" + encodeURIComponent(profileName));
          if (!result || result.profile_name !== profileName ||
              typeof result.context !== "string" || typeof result.found !== "boolean") {
            throw new Error("The context endpoint returned an invalid response. Restart the Bridge API from the updated repository.");
          }
          sendResponse({
            ok: true,
            profileName: result.profile_name,
            context: result.context,
            found: result.found,
            contextLength: Number(result.context_length) || result.context.length
          });
          return;
        }
        if (message.type === "openclaw-bridge-get-ping-inbox") {
          const route = "inbox";
          const messages = await apiRequest(
            "/v1/cross-convo/" + route + "?tab_id=" + encodeURIComponent(String(tabId))
          );
          sendResponse({ ok: true, messages });
          return;
        }
        const messageId = String(message.messageId || "").trim();
        if (!messageId) throw new Error("A ping message ID is required for acknowledgement.");
        const action = message.type === "openclaw-bridge-complete-ping" ? "complete"
          : message.type === "openclaw-bridge-start-ping" ? "start"
          : message.type === "openclaw-bridge-release-ping" ? "release" : "ack";
        const result = await apiRequest(
          "/v1/cross-convo/messages/" + encodeURIComponent(messageId) + "/" + action,
          { method: "POST", body: JSON.stringify({ tab_id: tabId }) }
        );
        sendResponse({ ok: true, ...result });
      } catch (error) {
        // Always send a useful string: Chrome omits undefined response fields,
        // which otherwise leaves the content script with a misleading fallback.
        const detail = error?.message ||
          (typeof error === "string" ? error : JSON.stringify(error)) ||
          "Unknown extension service-worker error.";
        sendResponse({ ok: false, error: detail });
      }
    })();
    return true;
  }
  if (message?.type === "openclaw-bridge-begin-ping-submit" || message?.type === "openclaw-bridge-end-ping-submit") {
    (async () => {
      const tabId = sender.tab?.id;
      const messageId = String(message.messageId || "");
      if (!Number.isInteger(tabId) || !messageId) { sendResponse({ ok: false, error: "Invalid ping submission identity." }); return; }
      if (message.type === "openclaw-bridge-end-ping-submit") {
        const active = activePingSubmissions.get(tabId);
        const entry = active?.get(messageId);
        if (entry) { active.delete(messageId); entry.resolve(); }
        if (active && !active.size) activePingSubmissions.delete(tabId);
        sendResponse({ ok: true });
        // A close operation may have timed out while waiting for this message.
        // Finish its persisted queue cleanup now that no submission is active.
        retryPendingQueueCleanups(tabId).catch(error =>
          console.warn("Deferred ping queue cleanup failed", tabId, error)
        );
        return;
      }
      try {
        // Register the active submission while holding the same per-tab lock
        // used by close. Close then either wins first (and blocks this start),
        // or waits for this submission to finish before deleting queued pings.
        await withTabOperation(tabId, async () => {
          if (!(await isBridgeEnabledForTab(tabId))) throw new Error("Bridge closed before ping submission.");
          let active = activePingSubmissions.get(tabId);
          if (!active) { active = new Map(); activePingSubmissions.set(tabId, active); }
          if (active.has(messageId)) throw new Error("Ping submission is already active.");
          let resolve;
          const promise = new Promise(done => { resolve = done; });
          active.set(messageId, { promise, resolve });
          // The close transition waits for this promise before clearing the queue.
        });
        sendResponse({ ok: true });
      } catch (error) { sendResponse({ ok: false, error: error.message }); }
    })();
    return true;
  }
  if (message?.type === "openclaw-bridge-get-current-tab-id") {
    sendResponse({ ok: Number.isInteger(sender.tab?.id), tabId: sender.tab?.id ?? null });
    return false;
  }
  if (message?.type === "openclaw-bridge-terminal-exec") {
    (async () => {
      let apiRequestStarted = false;
      let registered = false;
      const tabId = sender.tab?.id;
      const command = String(message.command || "").trim();
      const requestId = String(message.requestId || "");
      try {
        if (!Number.isInteger(tabId)) throw new Error("Could not identify the ChatGPT tab requesting terminal execution.");
        if (!command) throw new Error("A terminal command is required.");
        if (!/^[a-f0-9]{32}$/.test(requestId)) throw new Error("A stable terminal execution ID is required.");

        // Register under the same lock used by Bridge close. Close either
        // blocks this execution from starting or sees it and defers cleanup.
        await withTabOperation(tabId, async () => {
          if (!(await isBridgeEnabledForTab(tabId))) {
            throw new Error("Open the Bridge in this tab before using terminal execution.");
          }
          let active = activeTerminalExecutions.get(tabId);
          if (!active) {
            active = new Map();
            activeTerminalExecutions.set(tabId, active);
          }
          if (active.has(requestId)) throw new Error("This terminal execution is already active.");
          let resolve;
          const promise = new Promise(done => { resolve = done; });
          active.set(requestId, { promise, resolve });
          registered = true;
        });

        await beginTerminalProgress(tabId, command);
        await updateTerminalProgress(tabId, "executing", "Executing command in the local terminal…");
        apiRequestStarted = true;
        const result = await apiRequest("/v1/terminal/execute", {
          method: "POST",
          body: JSON.stringify({ command, request_id: requestId, tab_id: tabId })
        });
        if (!(await isBridgeEnabledForTab(tabId))) {
          await apiRequest("/v1/terminal/queue?tab_id=" + encodeURIComponent(tabId), { method: "DELETE" }).catch(() => {});
          sendResponse({ ok: false, error: "Bridge closed; terminal output was discarded." });
          return;
        }
        await updateTerminalProgress(tabId, "output-received", "Terminal output received successfully. Preparing the execution report…", "completed");
        if (!result || typeof result !== "object" ||
            typeof result.status !== "string" ||
            typeof result.stdout !== "string" ||
            (result.stderr !== undefined && typeof result.stderr !== "string")) {
          throw new Error("The terminal API returned an incomplete execution result; no report was submitted.");
        }
        // Generate a stable per-execution marker so retries can identify the
        // exact user turn even if the service worker restarts after Send.
        const resultId = crypto.randomUUID();
        const report = [
          "Command: " + command,
          "Execution ID: " + resultId,
          "",
          "STDOUT:",
          result.stdout || "(no output)",
          "",
          "STDERR:",
          result.stderr || "(empty)",
          result.error ? "\nError: " + result.error : ""
        ].join("\n");
        // Persist reports only after execution returns and while Bridge remains open.
        await withStorageMutation("bridgeTerminalReports", reports => ({
          ...(reports || {}),
          [String(tabId)]: { command, report, resultId, createdAt: new Date().toISOString() }
        }));
        await updateTerminalProgress(tabId, "report-ready", "Execution finished. Report captured and saved in the extension.");
        await withStorageMutation("bridgePendingTerminalResults", pending => ({
          ...(pending || {}),
          [resultId]: { tabId, command, report, createdAt: new Date().toISOString() }
        }));
        await deliverPendingTerminalResults(tabId);
        const latest = await chrome.storage.local.get("bridgePendingTerminalResults");
        const deliveryPending = Boolean(latest.bridgePendingTerminalResults?.[resultId]);
        sendResponse({
          ok: true, ...result, resultId, deliveryPending,
          delivery: deliveryPending ? "saved-for-retry" : "submitted"
        });
      } catch (error) {
        const detail = error?.message || "Terminal execution failed.";
        if (Number.isInteger(tabId)) {
          await updateTerminalProgress(tabId, "error", "Terminal execution failed: " + detail, "error").catch(() => {});
        }
        // Only errors before the API request begins are definitely safe to retry.
        // Once fetch starts, a lost response may mean the command actually ran.
        sendResponse({ ok: false, error: detail, safeToRetry: !apiRequestStarted });
      } finally {
        if (registered) {
          const active = activeTerminalExecutions.get(tabId);
          const entry = active?.get(requestId);
          if (entry) {
            active.delete(requestId);
            entry.resolve();
          }
          if (active && !active.size) activeTerminalExecutions.delete(tabId);
          // A close may have timed out while this request was executing.
          // The retry is a no-op unless this tab has a persisted cleanup marker.
          retryPendingQueueCleanups(tabId).catch(error =>
            console.warn("Deferred terminal queue cleanup failed", tabId, error)
          );
        }
      }
    })();
    return true;
  }
  if (message?.type === "openclaw-bridge-terminal-results-ready") {
    const tabId = sender.tab?.id;
    if (!Number.isInteger(tabId)) {
      sendResponse({ ok: false, error: "Could not identify the ChatGPT tab requesting pending terminal results." });
      return false;
    }
    deliverPendingTerminalResults(tabId)
      .then(() => sendResponse({ ok: true }))
      .catch(error => sendResponse({ ok: false, error: error.message }));
    return true;
  }
  if (message?.type === "openclaw-bridge-send-ping") {
    (async () => {
      try {
        const sourceTabId = sender.tab?.id;
        const targetName = String(message.targetName || "").trim();
        const pingText = String(message.message || "").trim();
        if (!Number.isInteger(sourceTabId)) throw new Error("Could not identify the sending ChatGPT tab.");
        if (!(await isBridgeEnabledForTab(sourceTabId))) {
          throw new Error("Open the Bridge in this tab before sending cross-chat pings.");
        }
        if (!targetName || !pingText) throw new Error("Ping target and message are required.");
        const { tabProfiles = {} } = await chrome.storage.local.get("tabProfiles");
        const matches = Object.values(tabProfiles).filter(profile =>
          profile?.id && String(profile.name || "").trim().toLowerCase() === targetName.toLowerCase()
        );
        if (matches.length !== 1) {
          throw new Error(matches.length
            ? "More than one tab profile is named '" + targetName + "'. Give the recipient a unique profile name."
            : "No open ChatGPT tab profile is named '" + targetName + "'.");
        }
        const target = matches[0];
        // Chrome storage can contain tab IDs serialized as strings by older
        // profile records. Normalize before comparing: strict equality would
        // let "123" and 123 pass the self-ping guard for the same browser tab.
        const targetTabId = Number(target.tabId);
        if (!Number.isInteger(targetTabId) || targetTabId < 0) {
          throw new Error("The selected recipient profile has an invalid browser tab ID. Refresh the profile list.");
        }
        if (targetTabId === sourceTabId) {
          throw new Error("A tab cannot ping itself. Choose a different ChatGPT tab profile.");
        }
        if (!(await isBridgeEnabledForTab(targetTabId))) {
          throw new Error("The recipient Bridge is closed. Open it before sending a ping.");
        }
        const sourceProfile = await getTabProfile(sourceTabId);
        if (Number(sourceProfile.tabId) !== sourceTabId) {
          throw new Error("The sender profile does not match the current browser tab.");
        }
        // Serialize insertion against both Bridge-close cleanup operations.
        // Once this lock is released, a close can safely delete the new queue row.
        const created = await withTabOperations([sourceTabId, targetTabId], async () => {
          if (!(await isBridgeEnabledForTab(sourceTabId)) ||
              !(await isBridgeEnabledForTab(targetTabId))) {
            throw new Error("A sender or recipient Bridge is closed. The ping was not queued.");
          }
          const targetTab = await chrome.tabs.get(targetTabId);
          if (!targetTab?.url?.startsWith("https://chatgpt.com/")) {
            throw new Error("The recipient ChatGPT tab is no longer available.");
          }
          const requestId = String(message.requestId || "").trim();
          if (!requestId) throw new Error("Ping request ID is required for duplicate-safe delivery.");
          return apiRequest("/v1/cross-convo/messages", {
            method: "POST",
            body: JSON.stringify({
              message_id: requestId,
              source_tab_id: sourceTabId,
              target_tab_id: targetTabId,
              source_profile_name: sourceProfile.name,
              target_profile_name: target.name,
              source_profile_id: sourceProfile.id,
              target_profile_id: target.id,
              message: pingText
            })
          });
        });
        sendResponse({ ok: true, ...created, targetTabId, targetName: target.name });
      } catch (error) {
        sendResponse({ ok: false, error: error.message });
      }
    })();
    return true;
  }
  if (message?.type === "openclaw-bridge-get-tab-state" || message?.type === "openclaw-bridge-set-tab-state") {
    (async () => {
      try {
        const tabId = sender.tab?.id;
        if (!Number.isInteger(tabId)) throw new Error("Could not identify the requesting browser tab.");
        if (message.type === "openclaw-bridge-set-tab-state") {
          const state = await setBridgeState(tabId, message.enabled === true);
          sendResponse({ ok: true, ...state });
        } else {
          await retryPendingQueueCleanups(tabId).catch(error => console.warn("Pending ping cleanup retry failed", tabId, error));
          sendResponse({ ok: true, enabled: await isBridgeEnabledForTab(tabId) });
        }
      } catch (error) {
        sendResponse({ ok: false, error: error.message });
      }
    })();
    return true;
  }
  if (message?.type !== "openclaw-bridge-submit-task") return false;
  (async () => {
    try {
      const task = String(message.task || "").trim();
      if (!task) throw new Error("The tagged task was empty.");
      const tabId = sender.tab?.id;
      if (!Number.isInteger(tabId)) throw new Error("Could not identify the ChatGPT tab that sent this task.");
      // Serialize task creation with Bridge open/close transitions. Without
      // this check, a task detected just before Close could still be queued
      // after the user had disarmed the tab.
      const submission = await withTabOperation(tabId, async () => {
        if (!(await isBridgeEnabledForTab(tabId))) {
          throw new Error("Bridge closed before task submission; the task was not queued.");
        }
        const profile = await getTabProfile(tabId);
        const created = await apiRequest("/v1/tasks", {
          method: "POST",
          body: JSON.stringify({
            task, profile_id: profile.id, profile_name: profile.name, tab_id: tabId
          })
        });
        // Persist the local queue entry before releasing the tab lock. Otherwise
        // Bridge close could purge storage after the POST, then this continuation
        // could recreate a stale queued-task card after cleanup had finished.
        const { bridgeProfileQueuedTasks = {} } = await chrome.storage.local.get("bridgeProfileQueuedTasks");
        await chrome.storage.local.set({
          bridgeLastTaskId: created.task_id,
          bridgeProfileQueuedTasks: {
            ...bridgeProfileQueuedTasks,
            [profile.id]: { task, taskId: created.task_id, queuedAt: new Date().toISOString() }
          },
          bridgeLastStatus: {
            message: "Task queued in profile " + profile.name + " (tab " + tabId + ").",
            kind: "queued", profileId: profile.id, tabId
          }
        });
        return { profile, created };
      });
      const { profile, created } = submission;
      runTask(created.task_id, task, tabId, profile);
      sendResponse({
        ok: true, taskId: created.task_id, status: created.status || "queued",
        profileId: profile.id, profileName: profile.name, tabId
      });
    } catch (error) {
      sendResponse({ ok: false, error: error.message });
    }
  })();
  return true;
});

// A browser tab closing also closes its Bridge. Clear safely cancellable
// pings and preserve any in-flight submission as uncertain to prevent retries.
chrome.alarms.create("bridge-ping-cleanup-retry", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === "bridge-ping-cleanup-retry") {
    retryPendingQueueCleanups().catch(error => console.warn("Pending ping cleanup retry failed", error));
  }
});
chrome.runtime.onStartup.addListener(() => {
  retryPendingQueueCleanups().catch(error => console.warn("Pending ping cleanup retry failed", error));
});
chrome.runtime.onInstalled.addListener(() => {
  retryPendingQueueCleanups().catch(error => console.warn("Pending ping cleanup retry failed", error));
});

chrome.tabs.onRemoved.addListener((tabId) => {
  (async () => {
    const tabKey = String(tabId);
    try {
      await setBridgeState(tabId, false, true);
    } catch (error) {
      console.warn("Could not finish Bridge shutdown for closed tab", tabId, error);
      // Preserve cleanup intent. Do not delete the queue while a submission
      // is still active; the worker restart or end notification will retry it.
      try {
        const pending = await chrome.storage.local.get("bridgePendingQueueCleanup");
        await chrome.storage.local.set({
          bridgePendingQueueCleanup: {
            ...(pending.bridgePendingQueueCleanup || {}),
            [tabKey]: true
          }
        });
      } catch (storageError) {
        console.warn("Could not persist closed-tab queue cleanup", tabId, storageError);
      }
    }
    try {
      const { bridgeTabStates = {}, deletedTabProfiles = {} } =
        await chrome.storage.local.get(["bridgeTabStates", "deletedTabProfiles"]);
      const nextStates = { ...bridgeTabStates };
      const nextDeleted = { ...deletedTabProfiles };
      delete nextStates[tabKey];
      delete nextDeleted[tabKey];
      await chrome.storage.local.set({
        bridgeTabStates: nextStates,
        deletedTabProfiles: nextDeleted
      });
    } catch (error) {
      console.warn("Could not clear Bridge state for closed tab", tabId, error);
    }

    // setBridgeState already clears the queue or persists a retry marker.
    // Retry here only when no in-flight submission can still recreate the row.
    if (!activePingSubmissions.get(tabId)?.size && !activeTerminalExecutions.get(tabId)?.size) {
      await retryPendingQueueCleanups(tabId).catch(error =>
        console.warn("Could not retry closed-tab ping cleanup", tabId, error)
      );
    }
  })();
});
