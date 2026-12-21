const endpointInput = document.querySelector("#endpoint");
const tokenInput = document.querySelector("#token");
const status = document.querySelector("#status");
const taskMeta = document.querySelector("#task-meta");
const resultBox = document.querySelector("#result");
const copyButton = document.querySelector("#copy");
const deleteReportButton = document.querySelector("#delete-report");
const openButton = document.querySelector("#run");
const closeButton = document.querySelector("#stop");

let restoreComplete = false;
let settingsWrite = Promise.resolve();
let latestReport = "";
let activeTabId = null;
let activeProfile = null;

function setStatus(message, kind = "neutral") {
  status.textContent = message || "Ready.";
  status.dataset.kind = kind;
}

function paintBridgeOpen(open) {
  openButton.dataset.active = String(open);
  closeButton.dataset.active = String(!open);
  openButton.disabled = open;
  closeButton.disabled = !open;
  taskMeta.textContent = open
    ? "Bridge open · waiting for a complete <OpenClaw> task."
    : "Bridge closed · new tagged tasks will not be sent.";
}

function renderLatest(saved) {
  const result = saved.bridgeProfileResults?.[activeProfile?.id] || null;
  const queued = saved.bridgeProfileQueuedTasks?.[activeProfile?.id] || null;
  if (result?.report) {
    latestReport = result.report;
    resultBox.textContent = result.report;
    copyButton.hidden = false;
    deleteReportButton.hidden = false;
    taskMeta.textContent = activeProfile.name + " · latest task · " + (result.receivedAt || "result received");
    return;
  }
  if (queued?.task) {
    latestReport = queued.task;
    resultBox.textContent = "QUEUED TASK\n\n" + queued.task;
    copyButton.hidden = false;
    deleteReportButton.hidden = true;
    taskMeta.textContent = activeProfile.name + " · task queued · " + (queued.queuedAt || "just now");
    return;
  }
  latestReport = "";
  resultBox.textContent = "";
  copyButton.hidden = true;
  deleteReportButton.hidden = true;
  taskMeta.textContent = activeProfile
    ? activeProfile.name + " · Tab " + activeTabId + " · no task yet"
    : "Open a ChatGPT tab to assign its profile.";
}

function currentSettings() {
  return {
    endpoint: endpointInput.value.trim().replace(/\/$/, ""),
    token: tokenInput.value.trim()
  };
}

function persistSettings(showConfirmation = false) {
  if (!restoreComplete) return settingsWrite;
  settingsWrite = settingsWrite.catch(() => {})
    .then(() => chrome.storage.local.set(currentSettings()))
    .then(() => { if (showConfirmation) setStatus("Connection settings saved locally."); })
    .catch(error => setStatus("Could not save settings: " + error.message, "error"));
  return settingsWrite;
}

async function getActiveTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs[0] || null;
}

async function ensureActiveProfile() {
  const tab = await getActiveTab();
  if (!tab?.id || !/^https:\/\/chatgpt\.com\//.test(tab.url || "")) {
    activeTabId = null;
    activeProfile = null;
    profileInput.value = "";
    profileInput.disabled = true;
    profileMeta.textContent = "Open a ChatGPT tab to create or edit its profile.";
    return;
  }

  activeTabId = tab.id;
  const { tabProfiles = {} } = await chrome.storage.local.get("tabProfiles");
  let profile = tabProfiles[String(tab.id)];
  if (!profile?.id) {
    profile = {
      id: crypto.randomUUID(),
      name: "Tab " + tab.id,
      tabId: tab.id,
      createdAt: new Date().toISOString()
    };
    await chrome.storage.local.set({
      tabProfiles: { ...tabProfiles, [String(tab.id)]: profile }
    });
  }
  activeProfile = profile;
  profileInput.disabled = false;
  profileInput.value = profile.name;
  profileMeta.textContent = "Profile ID " + profile.id.slice(0, 8) + "… · bound to browser tab " + tab.id;
  const saved = await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks"]);
  renderLatest(saved);
}

async function saveActiveProfile() {
  if (!activeTabId || !activeProfile) throw new Error("Open a ChatGPT tab before saving its profile.");
  const name = profileInput.value.trim();
  if (!name) throw new Error("Profile name cannot be blank.");
  const { tabProfiles = {} } = await chrome.storage.local.get("tabProfiles");
  const updated = { ...activeProfile, name, updatedAt: new Date().toISOString() };
  await chrome.storage.local.set({
    tabProfiles: { ...tabProfiles, [String(activeTabId)]: updated }
  });
  activeProfile = updated;
  profileMeta.textContent = "Profile ID " + updated.id.slice(0, 8) + "… · bound to browser tab " + activeTabId;
  setStatus("Saved profile “" + name + "” for tab " + activeTabId + ".");
}

async function sendBridgeCommand(type) {
  const tab = await getActiveTab();
  if (!tab?.id || !/^https:\/\/chatgpt\.com\//.test(tab.url || "")) {
    throw new Error("Open your ChatGPT conversation first.");
  }
  try {
    const response = await chrome.tabs.sendMessage(tab.id, { type });
    if (response?.ok === false) throw new Error(response.error || "Bridge command failed.");
    return response;
  } catch (error) {
    throw new Error("Could not reach the ChatGPT tab. Reload the extension and refresh ChatGPT. " + error.message);
  }
}

// Add the per-tab profile editor without changing the popup's existing visual structure.
const profileSection = document.createElement("section");
profileSection.className = "section";
const profileLabel = document.createElement("label");
profileLabel.htmlFor = "profile-name";
profileLabel.textContent = "Profile for this ChatGPT tab";
const profileHalo = document.createElement("div");
profileHalo.className = "halo";
const profileInput = document.createElement("input");
profileInput.id = "profile-name";
profileInput.type = "text";
profileInput.maxLength = 80;
profileInput.placeholder = "e.g. Personal account";
profileInput.autocomplete = "off";
profileHalo.append(profileInput);
const profileMeta = document.createElement("div");
profileMeta.id = "profile-meta";
profileMeta.style.cssText = "margin-top:7px;color:#686868;font:10px/1.4 ui-monospace,monospace;overflow-wrap:anywhere";
const saveProfileButton = document.createElement("button");
saveProfileButton.type = "button";
saveProfileButton.className = "secondary";
saveProfileButton.textContent = "Save tab profile";
saveProfileButton.style.cssText = "width:100%;margin-top:8px";
profileSection.append(profileLabel, profileHalo, profileMeta, saveProfileButton);
document.querySelector(".actions").before(profileSection);

async function restore() {
  try {
    const saved = await chrome.storage.local.get([
      "endpoint", "token", "bridgeRunning", "bridgeLastStatus"
    ]);
    endpointInput.value = saved.endpoint || "http://127.0.0.1:8765";
    tokenInput.value = saved.token || "";
    restoreComplete = true;
    paintBridgeOpen(saved.bridgeRunning === true);
    await ensureActiveProfile();
    setStatus(saved.bridgeLastStatus?.message || (saved.bridgeRunning ? "Bridge is open." : "Bridge is closed."), saved.bridgeLastStatus?.kind);
  } catch (error) {
    setStatus("Could not load settings: " + error.message, "error");
  }
}

endpointInput.addEventListener("input", () => persistSettings());
tokenInput.addEventListener("input", () => persistSettings());
endpointInput.addEventListener("change", () => persistSettings(true));
tokenInput.addEventListener("change", () => persistSettings(true));
saveProfileButton.addEventListener("click", () => saveActiveProfile().catch(error => setStatus(error.message, "error")));

openButton.addEventListener("click", async () => {
  try {
    await persistSettings();
    await saveActiveProfile();
    await sendBridgeCommand("openclaw-bridge-open");
    await chrome.storage.local.set({ bridgeRunning: true });
    paintBridgeOpen(true);
    setStatus("Bridge open for current tab profile “" + activeProfile.name + "”.", "working");
  } catch (error) {
    setStatus(error.message, "error");
  }
});

closeButton.addEventListener("click", async () => {
  try {
    await sendBridgeCommand("openclaw-bridge-close");
    await chrome.storage.local.set({
      bridgeRunning: false,
      bridgeLastStatus: { message: "Bridge closed. New tagged tasks will not be handed off.", kind: "neutral" }
    });
    paintBridgeOpen(false);
    setStatus("Bridge closed.");
  } catch (error) {
    setStatus(error.message, "error");
  }
});

copyButton.addEventListener("click", async () => {
  if (!latestReport) return;
  try {
    await navigator.clipboard.writeText(latestReport);
    setStatus("Copied latest report from profile “" + (activeProfile?.name || "Default") + "”.");
  } catch (error) {
    setStatus("Could not copy: " + error.message, "error");
  }
});

deleteReportButton.addEventListener("click", async () => {
  const profileId = activeProfile?.id;
  const { endpoint, token, bridgeProfileResults = {}, bridgeProfileQueuedTasks = {} } =
    await chrome.storage.local.get(["endpoint", "token", "bridgeProfileResults", "bridgeProfileQueuedTasks"]);
  const latest = bridgeProfileResults[profileId];
  if (!latest?.taskId) {
    setStatus("There is no finished report in this tab profile.", "error");
    return;
  }
  if (!window.confirm("Delete the latest report for “" + activeProfile.name + "”? This cannot be undone.")) return;
  try {
    const base = (endpoint || "http://127.0.0.1:8765").trim().replace(/\/$/, "");
    if (!(token || "").trim()) throw new Error("Add your local Bridge token in the extension popup first.");
    const response = await fetch(base + "/v1/tasks/" + encodeURIComponent(latest.taskId), {
      method: "DELETE",
      headers: { "Authorization": "Bearer " + token.trim() }
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = payload.detail || response.statusText || "Could not delete the latest report.";
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    const nextResults = { ...bridgeProfileResults };
    const nextQueued = { ...bridgeProfileQueuedTasks };
    delete nextResults[profileId];
    delete nextQueued[profileId];
    await chrome.storage.local.set({
      bridgeProfileResults: nextResults,
      bridgeProfileQueuedTasks: nextQueued,
      bridgeLastStatus: { message: "Latest report deleted from profile " + activeProfile.name + ".", kind: "neutral" }
    });
    latestReport = "";
    resultBox.textContent = "";
    copyButton.hidden = true;
    deleteReportButton.hidden = true;
    taskMeta.textContent = activeProfile.name + " · latest report deleted";
    setStatus("Latest report deleted from this tab profile.");
  } catch (error) {
    setStatus("Could not delete report: " + error.message, "error");
  }
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  if (changes.bridgeRunning) paintBridgeOpen(changes.bridgeRunning.newValue === true);
  if (changes.bridgeLastStatus?.newValue) {
    setStatus(changes.bridgeLastStatus.newValue.message, changes.bridgeLastStatus.newValue.kind);
  }
  if (changes.bridgeProfileQueuedTasks || changes.bridgeProfileResults) {
    chrome.storage.local.get(["bridgeProfileQueuedTasks", "bridgeProfileResults"]).then(renderLatest);
  }
  if (changes.tabProfiles && activeTabId !== null) {
    const profile = changes.tabProfiles.newValue?.[String(activeTabId)];
    if (profile) {
      activeProfile = profile;
      profileInput.value = profile.name;
      profileMeta.textContent = "Profile ID " + profile.id.slice(0, 8) + "… · bound to browser tab " + activeTabId;
    }
  }
});

restore();
