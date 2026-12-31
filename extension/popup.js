const endpointInput = document.querySelector("#endpoint");
const tokenInput = document.querySelector("#token");
const status = document.querySelector("#status");
const taskMeta = document.querySelector("#task-meta");
const processSteps = document.querySelector("#process-steps");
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
let selectedProfile = null;
let knownProfiles = {};
let deletedTabProfiles = {};
let editingProfile = false;

function setStatus(message, kind = "neutral") {
  status.textContent = message || "Ready.";
  status.dataset.kind = kind;
}

function formatTimestamp(value) {
  if (!value) return "saved";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function paintBridgeOpen(open) {
  openButton.dataset.active = String(open);
  closeButton.dataset.active = String(!open);
  openButton.disabled = open;
  closeButton.disabled = !open;
  taskMeta.textContent = open
    ? "Bridge open · waiting for a complete $OpenClaw$ task."
    : "Bridge closed · new tagged tasks will not be sent.";
}

function renderProgress(saved = {}) {
  const progress = saved.bridgeTerminalProgress?.[String(selectedProfile?.tabId)] || null;
  processSteps.replaceChildren();
  for (const item of progress?.steps || []) {
    // Ignore stale delivery warnings written by earlier extension versions.
    if (/^(Delivery in progress|NOT CONFIRMED:)/i.test(String(item.message || ""))) continue;
    const line = document.createElement("div");
    line.className = "process-step";
    line.dataset.kind = item.kind || "neutral";
    line.textContent = item.message || item.stage || "Processing";
    processSteps.append(line);
  }
}

function renderLatest(saved) {
  renderProgress(saved);
  const terminal = saved.bridgeTerminalReports?.[String(selectedProfile?.tabId)] || null;
  if (terminal?.report) {
    latestReport = terminal.report;
    resultBox.textContent = terminal.report;
    copyButton.hidden = false;
    deleteReportButton.hidden = true;
    taskMeta.textContent = selectedProfile.name + " · terminal execution report · " + formatTimestamp(terminal.createdAt);
    return;
  }
  const result = saved.bridgeProfileResults?.[selectedProfile?.id] || null;
  const queued = saved.bridgeProfileQueuedTasks?.[selectedProfile?.id] || null;
  if (result?.report) {
    latestReport = result.report;
    resultBox.textContent = result.report;
    copyButton.hidden = false;
    deleteReportButton.hidden = false;
    taskMeta.textContent = selectedProfile.name + " · latest task · " + (result.receivedAt || "result received");
    return;
  }
  if (queued?.task) {
    latestReport = queued.task;
    resultBox.textContent = "QUEUED TASK\n\n" + queued.task;
    copyButton.hidden = false;
    deleteReportButton.hidden = true;
    taskMeta.textContent = selectedProfile.name + " · task queued · " + (queued.queuedAt || "just now");
    return;
  }
  latestReport = "";
  resultBox.textContent = "";
  copyButton.hidden = true;
  deleteReportButton.hidden = true;
  taskMeta.textContent = selectedProfile
    ? selectedProfile.name + " · Tab " + selectedProfile.tabId + " · no task yet"
    : "Open a ChatGPT tab to assign its profile.";
}

function currentSettings() {
  return {
    endpoint: endpointInput.value.trim().replace(/\/$/, ""),
    token: tokenInput.value.trim()
  };
}

function validateLocalEndpoint(value) {
  let url;
  try {
    url = new URL(String(value || "").trim());
  } catch {
    throw new Error("Enter a valid local API URL.");
  }
  if (url.protocol !== "http:" ||
      !["127.0.0.1", "localhost"].includes(url.hostname) ||
      url.username || url.password || url.search || url.hash ||
      (url.pathname !== "/" && url.pathname !== "")) {
    throw new Error("The API URL must use HTTP on 127.0.0.1 or localhost.");
  }
}

function persistSettings(showConfirmation = false) {
  if (!restoreComplete) return settingsWrite;
  settingsWrite = settingsWrite.catch(() => {})
    .then(() => {
      const settings = currentSettings();
      validateLocalEndpoint(settings.endpoint);
      return chrome.storage.local.set(settings);
    })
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
  const { tabProfiles: storedProfiles = {}, deletedTabProfiles: deletedProfiles = {} } =
    await chrome.storage.local.get(["tabProfiles", "deletedTabProfiles"]);
  deletedTabProfiles = deletedProfiles;
  const tabProfiles = Object.fromEntries(Object.entries(storedProfiles).map(([key, profile]) => [
    key,
    profile?.id && /^Tab \d+$/.test(profile.name || "") ? { ...profile, name: "ChatGPT" } : profile
  ]));
  knownProfiles = tabProfiles;
  if (Object.values(tabProfiles).some(profile => profile?.id && /^Tab \d+$/.test(storedProfiles[String(profile.tabId)]?.name || ""))) {
    await chrome.storage.local.set({ tabProfiles });
  }

  if (!tab?.id || !/^https:\/\/chatgpt\.com\//.test(tab.url || "")) {
    activeTabId = null;
    activeProfile = null;
    renderProfileOptions();
    const profiles = Object.values(knownProfiles).filter(profile => profile?.id);
    selectedProfile = profiles[0] || null;
    profileInput.disabled = profiles.length === 0;
    if (selectedProfile) {
      profileInput.value = selectedProfile.name || "ChatGPT";
      profileMeta.textContent = "TAB " + selectedProfile.tabId;
      renderProfileOptions();
      const saved = await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks", "bridgeTerminalProgress", "bridgeTerminalReports"]);
      renderLatest(saved);
      await refreshActiveBridgeState();
    } else {
      profileInput.value = "";
      profileMeta.textContent = "Open ChatGPT in a tab to create its first profile.";
      renderLatest({});
    }
    return;
  }

  activeTabId = tab.id;
  const tabKey = String(tab.id);
  let profile = tabProfiles[tabKey];
  if (!profile?.id && !deletedTabProfiles[tabKey]) {
    profile = { id: crypto.randomUUID(), name: "ChatGPT", tabId: tab.id, createdAt: new Date().toISOString() };
    knownProfiles = { ...tabProfiles, [tabKey]: profile };
    await chrome.storage.local.set({ tabProfiles: knownProfiles });
  }
  if (!profile?.id) {
    activeProfile = null;
    selectedProfile = Object.values(knownProfiles).find(item => item?.id) || null;
    renderProfileOptions();
    profileInput.disabled = !selectedProfile;
    profileMeta.textContent = "PROFILE DELETED · Tab " + tab.id;
    const saved = await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks", "bridgeTerminalProgress", "bridgeTerminalReports"]);
    renderLatest(saved);
    await refreshActiveBridgeState();
    return;
  }
  // A newly registered tab starts explicitly closed. Preserve an existing
  // open state; only initialize tabs that do not yet have a saved state.
  const { bridgeTabStates = {} } = await chrome.storage.local.get("bridgeTabStates");
  if (typeof bridgeTabStates[String(tab.id)] !== "boolean") {
    await chrome.storage.local.set({
      bridgeTabStates: { ...bridgeTabStates, [String(tab.id)]: false }
    });
  }
  activeProfile = profile;
  knownProfiles = { ...knownProfiles, [String(tab.id)]: profile };
  selectedProfile = profile;
  renderProfileOptions();
  profileInput.disabled = false;
  profileInput.value = profile.name || "ChatGPT";
  profileMeta.textContent = "TAB " + tab.id;
  const saved = await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks", "bridgeTerminalProgress", "bridgeTerminalReports"]);
  renderLatest(saved);
  await refreshActiveBridgeState();
}

async function refreshActiveBridgeState() {
  const profileTabId = selectedProfile?.tabId;
  if (!Number.isInteger(profileTabId)) {
    paintBridgeOpen(false);
    return;
  }
  const response = await chrome.runtime.sendMessage({
    type: "openclaw-bridge-get-tab-state-for-tab",
    tabId: profileTabId
  });
  if (!response?.ok) throw new Error(response?.error || "Could not read the selected tab's bridge state.");
  // Ignore a late response if the user switched profiles while it was in flight.
  if (selectedProfile?.tabId === profileTabId) paintBridgeOpen(response.enabled === true);
}

function renderProfileOptions() {
  profileTabs.innerHTML = "";
  const profiles = Object.values(knownProfiles).filter(profile => profile?.id);
  profiles.sort((a, b) => Number(a.tabId) - Number(b.tabId));
  for (const profile of profiles) {
    const tab = document.createElement("button");
    tab.type = "button";
    tab.className = "profile-tab" + (profile.id === selectedProfile?.id ? " is-active" : "");
    tab.textContent = profile.name || "Unnamed profile";
    tab.setAttribute("aria-pressed", String(profile.id === selectedProfile?.id));
    tab.addEventListener("click", () => selectProfile(profile.id).catch(error => setStatus(error.message, "error")));
    profileTabs.append(tab);
  }
  profileTabs.setAttribute("aria-label", "View tab profile");
  profileInput.value = selectedProfile?.name || "";
  updateProfileEditState();
}

function updateProfileEditState() {
  const changed = Boolean(selectedProfile) && profileInput.value.trim() !== (selectedProfile.name || "");
  saveProfileButton.hidden = !editingProfile || !changed;
  profileInput.hidden = !editingProfile;
  editProfileButton.disabled = !selectedProfile;
  deleteProfileButton.hidden = !selectedProfile;
  addProfileButton.hidden = !activeTabId || !deletedTabProfiles[String(activeTabId)];
  editProfileButton.setAttribute("aria-label", editingProfile ? "Cancel profile name editing" : "Edit profile name");
  editProfileButton.title = editingProfile ? "Cancel editing" : "Edit profile name";
}

async function createActiveProfile() {
  if (!Number.isInteger(activeTabId)) throw new Error("Open a ChatGPT tab before adding its profile.");
  const tab = await chrome.tabs.get(activeTabId);
  if (!tab?.url?.startsWith("https://chatgpt.com/")) {
    throw new Error("The active tab is no longer a ChatGPT tab.");
  }
  const key = String(activeTabId);
  const { tabProfiles = {}, deletedTabProfiles: deleted = {} } =
    await chrome.storage.local.get(["tabProfiles", "deletedTabProfiles"]);
  const profile = {
    id: crypto.randomUUID(),
    name: "ChatGPT",
    tabId: activeTabId,
    createdAt: new Date().toISOString()
  };
  const nextDeleted = { ...deleted };
  delete nextDeleted[key];
  const nextProfiles = { ...tabProfiles, [key]: profile };
  await chrome.storage.local.set({ tabProfiles: nextProfiles, deletedTabProfiles: nextDeleted });
  deletedTabProfiles = nextDeleted;
  knownProfiles = nextProfiles;
  activeProfile = profile;
  selectedProfile = profile;
  editingProfile = false;
  profileInput.disabled = false;
  profileMeta.textContent = "TAB " + activeTabId;
  renderProfileOptions();
  const saved = await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks", "bridgeTerminalProgress", "bridgeTerminalReports"]);
  renderLatest(saved);
  await refreshActiveBridgeState();
  setStatus("Profile added for this ChatGPT tab.");
}

async function deleteSelectedProfile() {
  if (!selectedProfile) return;
  const profile = selectedProfile;
  const tabKey = String(profile.tabId);
  if (!window.confirm(
    "Delete the profile “" + profile.name + "”? Its locally saved report and queued task will be removed. The ChatGPT tab will stay open."
  )) return;

  try {
    // Disable the Bridge first so this tab cannot continue sending or receiving pings.
    try {
      const response = await chrome.runtime.sendMessage({
        type: "openclaw-bridge-set-tab-state-for-tab",
        tabId: profile.tabId,
        enabled: false
      });
      if (response?.ok === false && !/no longer available/i.test(response.error || "")) {
        throw new Error(response.error || "Could not close the selected tab's Bridge.");
      }
    } catch (error) {
      // A tab that has already closed can still have its stale profile removed.
      if (!/tab|receiving end|no longer available|not found/i.test(error.message || "")) throw error;
    }

    const {
      tabProfiles = {},
      deletedTabProfiles: deleted = {},
      bridgeTabStates = {},
      bridgeProfileResults = {},
      bridgeProfileQueuedTasks = {}
    } = await chrome.storage.local.get([
      "tabProfiles", "deletedTabProfiles", "bridgeTabStates",
      "bridgeProfileResults", "bridgeProfileQueuedTasks"
    ]);
    if (tabProfiles[tabKey]?.id !== profile.id) {
      throw new Error("This profile is no longer registered. Refresh the popup.");
    }

    const nextProfiles = { ...tabProfiles };
    const nextDeleted = { ...deleted, [tabKey]: true };
    const nextStates = { ...bridgeTabStates, [tabKey]: false };
    const nextResults = { ...bridgeProfileResults };
    const nextQueued = { ...bridgeProfileQueuedTasks };
    delete nextProfiles[tabKey];
    delete nextResults[profile.id];
    delete nextQueued[profile.id];
    await chrome.storage.local.set({
      tabProfiles: nextProfiles,
      deletedTabProfiles: nextDeleted,
      bridgeTabStates: nextStates,
      bridgeProfileResults: nextResults,
      bridgeProfileQueuedTasks: nextQueued
    });

    deletedTabProfiles = nextDeleted;
    knownProfiles = nextProfiles;
    if (activeProfile?.id === profile.id) activeProfile = null;
    if (selectedProfile?.id === profile.id) {
      selectedProfile = Object.values(nextProfiles).find(item => item?.id) || null;
    }
    editingProfile = false;
    profileInput.disabled = !selectedProfile;
    profileMeta.textContent = activeTabId === profile.tabId
      ? "PROFILE DELETED · Tab " + profile.tabId
      : selectedProfile ? "TAB " + selectedProfile.tabId : "No profiles";
    renderProfileOptions();
    const saved = await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks", "bridgeTerminalProgress", "bridgeTerminalReports"]);
    renderLatest(saved);
    await refreshActiveBridgeState();
    setStatus("Deleted profile “" + profile.name + "”. The ChatGPT tab remains open.");
  } catch (error) {
    setStatus("Could not delete profile: " + error.message, "error");
  }
}

async function selectProfile(profileId) {
  const profile = Object.values(knownProfiles).find(item => item?.id === profileId);
  if (!profile) return;
  selectedProfile = profile;
  editingProfile = false;
  profileInput.value = profile.name || "";
  profileMeta.textContent = "TAB " + profile.tabId;
  renderProfileOptions();
  const saved = await chrome.storage.local.get(["bridgeProfileResults", "bridgeProfileQueuedTasks", "bridgeTerminalProgress", "bridgeTerminalReports"]);
  renderLatest(saved);
  await refreshActiveBridgeState();
  await refreshUncertainPings();
}

async function saveSelectedProfile() {
  if (!selectedProfile) throw new Error("Select a tab profile before saving.");
  const name = profileInput.value.trim();
  if (!name) throw new Error("Profile name cannot be blank.");
  const { tabProfiles = {} } = await chrome.storage.local.get("tabProfiles");
  const key = String(selectedProfile.tabId);
  const current = tabProfiles[key];
  if (!current || current.id !== selectedProfile.id) throw new Error("This profile is no longer registered. Refresh the popup.");
  const updated = { ...current, name, updatedAt: new Date().toISOString() };
  const nextProfiles = { ...tabProfiles, [key]: updated };
  await chrome.storage.local.set({ tabProfiles: nextProfiles });
  knownProfiles = nextProfiles;
  selectedProfile = updated;
  if (activeProfile?.id === updated.id) activeProfile = updated;
  editingProfile = false;
  profileMeta.textContent = "TAB " + updated.tabId;
  renderProfileOptions();
  setStatus("Saved profile “" + name + "” for tab " + updated.tabId + ".");
}

async function sendBridgeCommand(type) {
  const targetTabId = selectedProfile?.tabId;
  if (!Number.isInteger(targetTabId)) throw new Error("Select a valid tab profile first.");
  const enabled = type === "openclaw-bridge-open";
  const response = await chrome.runtime.sendMessage({
    type: "openclaw-bridge-set-tab-state-for-tab",
    tabId: targetTabId,
    enabled
  });
  if (!response?.ok || response.enabled !== enabled) {
    throw new Error(response?.error || "The selected tab did not confirm the requested bridge state.");
  }
  return response;
}

// Compact profile tabs: names stay on the tabs; the browser tab number sits below.
const profileSection = document.createElement("section");
profileSection.className = "section profile-section";
const profileHeading = document.createElement("label");
profileHeading.textContent = "View tab profile";
const profileTabs = document.createElement("div");
profileTabs.className = "profile-tabs";
const profileDetails = document.createElement("div");
profileDetails.className = "profile-details";
const profileMeta = document.createElement("div");
profileMeta.id = "profile-meta";
profileMeta.style.cssText = "color:#777;font:10px/1.4 ui-monospace,monospace;letter-spacing:.04em";
const profileControls = document.createElement("div");
profileControls.className = "profile-controls";
const deleteProfileButton = document.createElement("button");
deleteProfileButton.type = "button";
deleteProfileButton.className = "profile-icon-button secondary";
deleteProfileButton.setAttribute("aria-label", "Delete tab profile");
deleteProfileButton.title = "Delete tab profile";
deleteProfileButton.hidden = true;
deleteProfileButton.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18M8 6V4h8v2m3 0-1 14H6L5 6m5 5v5m4-5v5"/></svg>';
const addProfileButton = document.createElement("button");
addProfileButton.type = "button";
addProfileButton.className = "profile-icon-button secondary";
addProfileButton.setAttribute("aria-label", "Add profile for this tab");
addProfileButton.title = "Add profile for this tab";
addProfileButton.hidden = true;
addProfileButton.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>';
const editProfileButton = document.createElement("button");
editProfileButton.type = "button";
editProfileButton.className = "profile-icon-button secondary";
editProfileButton.setAttribute("aria-label", "Edit profile name");
editProfileButton.title = "Edit profile name";
editProfileButton.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 5 4 4M4 20l4.2-.8L19 8.4a2.1 2.1 0 0 0-3-3L5.2 16.2 4 20Z"/></svg>';
const saveProfileButton = document.createElement("button");
saveProfileButton.type = "button";
saveProfileButton.className = "profile-icon-button secondary";
saveProfileButton.setAttribute("aria-label", "Save profile name");
saveProfileButton.title = "Save profile name";
saveProfileButton.hidden = true;
saveProfileButton.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12 4 4L19 6"/></svg>';
profileControls.append(deleteProfileButton, editProfileButton, saveProfileButton, addProfileButton);
profileDetails.append(profileMeta, profileControls);
const profileInput = document.createElement("input");
profileInput.id = "profile-name";
profileInput.type = "text";
profileInput.maxLength = 80;
profileInput.placeholder = "Enter profile name";
profileInput.autocomplete = "off";
profileInput.hidden = true;
profileInput.style.cssText = "margin-top:0";
const profileInputHalo = document.createElement("div");
profileInputHalo.className = "halo profile-input-halo";
profileInputHalo.append(profileInput);
profileSection.append(profileHeading, profileTabs, profileDetails, profileInputHalo);
document.querySelector(".actions").before(profileSection);

const uncertainPingSection = document.createElement("section");
uncertainPingSection.className = "section";
uncertainPingSection.hidden = true;
const uncertainPingHeading = document.createElement("label");
uncertainPingHeading.textContent = "Pings needing review";
const uncertainPingList = document.createElement("div");
uncertainPingList.style.cssText = "display:grid;gap:8px;margin-top:8px";
uncertainPingSection.append(uncertainPingHeading, uncertainPingList);
profileSection.after(uncertainPingSection);

async function refreshUncertainPings() {
  const tabId = selectedProfile?.tabId;
  if (!Number.isInteger(tabId)) { uncertainPingSection.hidden = true; return; }
  const saved = await chrome.storage.local.get(["endpoint", "token"]);
  const endpoint = (saved.endpoint || "http://127.0.0.1:8765").trim().replace(/\/$/, "");
  const token = (saved.token || "").trim();
  if (!token) { uncertainPingSection.hidden = true; return; }
  try {
    const response = await fetch(endpoint + "/v1/cross-convo/uncertain?tab_id=" + encodeURIComponent(String(tabId)), {
      headers: { "Authorization": "Bearer " + token }
    });
    if (!response.ok) throw new Error("Could not load uncertain ping deliveries.");
    const messages = await response.json();
    uncertainPingList.replaceChildren();
    uncertainPingSection.hidden = !messages.length;
    for (const item of messages) {
      const card = document.createElement("div");
      card.style.cssText = "padding:9px;border:1px solid var(--border,#8886);border-radius:8px;font-size:12px";
      const body = document.createElement("div");
      body.textContent = item.message || ("Ping " + item.message_id);
      body.style.cssText = "white-space:pre-wrap;overflow-wrap:anywhere;margin-bottom:8px";
      const actions = document.createElement("div");
      actions.style.cssText = "display:flex;gap:6px;flex-wrap:wrap";
      const retry = document.createElement("button");
      retry.type = "button"; retry.className = "secondary";
      retry.textContent = "Retry after checking chat";
      retry.addEventListener("click", () => resolveUncertainPing(item.message_id, tabId, true));
      const discard = document.createElement("button");
      discard.type = "button"; discard.className = "secondary";
      discard.textContent = "Discard";
      discard.addEventListener("click", () => resolveUncertainPing(item.message_id, tabId, false));
      actions.append(retry, discard);
      card.append(body, actions);
      uncertainPingList.append(card);
    }
  } catch (error) {
    uncertainPingSection.hidden = true;
    console.warn("Could not refresh uncertain ping list", error);
  }
}
async function resolveUncertainPing(messageId, tabId, retry) {
  const saved = await chrome.storage.local.get(["endpoint", "token"]);
  const endpoint = (saved.endpoint || "http://127.0.0.1:8765").trim().replace(/\/$/, "");
  const token = (saved.token || "").trim();
  try {
    const response = await fetch(endpoint + "/v1/cross-convo/messages/" + encodeURIComponent(messageId) +
      "/resolve?retry=" + String(retry), {
        method: "POST",
        headers: { "Authorization": "Bearer " + token, "Content-Type": "application/json" },
        body: JSON.stringify({ tab_id: tabId })
      });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || "Could not resolve uncertain ping.");
    setStatus(retry ? "Ping returned to the queue. It may be delivered again." : "Uncertain ping discarded.",
      retry ? "working" : "neutral");
    await refreshUncertainPings();
  } catch (error) { setStatus("Could not resolve uncertain ping: " + error.message, "error"); }
}

async function restore() {
  try {
    const saved = await chrome.storage.local.get([
      "endpoint", "token", "bridgeLastStatus"
    ]);
    endpointInput.value = saved.endpoint || "http://127.0.0.1:8765";
    tokenInput.value = saved.token || "";
    restoreComplete = true;
    await ensureActiveProfile();
    await refreshActiveBridgeState();
    await refreshUncertainPings();
    setStatus(saved.bridgeLastStatus?.message || "Bridge state loaded for this tab.", saved.bridgeLastStatus?.kind);
  } catch (error) {
    setStatus("Could not load settings: " + error.message, "error");
  }
}

endpointInput.addEventListener("input", () => persistSettings());
tokenInput.addEventListener("input", () => persistSettings());
endpointInput.addEventListener("change", () => persistSettings(true));
tokenInput.addEventListener("change", () => persistSettings(true));
editProfileButton.addEventListener("click", () => {
  if (editingProfile) {
    editingProfile = false;
    profileInput.value = selectedProfile?.name || "";
    updateProfileEditState();
    return;
  }
  if (!selectedProfile) return;
  editingProfile = true;
  profileInput.value = selectedProfile.name || "";
  updateProfileEditState();
  profileInput.focus();
  profileInput.select();
});
profileInput.addEventListener("input", updateProfileEditState);
saveProfileButton.addEventListener("click", () => saveSelectedProfile().catch(error => setStatus(error.message, "error")));
deleteProfileButton.addEventListener("click", () => deleteSelectedProfile());
addProfileButton.addEventListener("click", () => createActiveProfile().catch(error => setStatus(error.message, "error")));

openButton.addEventListener("click", async () => {
  const requestedProfile = selectedProfile;
  try {
    await persistSettings();
    const response = await sendBridgeCommand("openclaw-bridge-open");
    if (response?.enabled !== true) throw new Error("The selected tab did not confirm that its bridge is open.");
    if (selectedProfile?.tabId === requestedProfile?.tabId) paintBridgeOpen(true);
    setStatus("Bridge open for profile “" + requestedProfile.name + "” (Tab " + requestedProfile.tabId + ").", "working");
  } catch (error) {
    setStatus(error.message, "error");
  }
});

closeButton.addEventListener("click", async () => {
  const requestedProfile = selectedProfile;
  try {
    const response = await sendBridgeCommand("openclaw-bridge-close");
    if (response?.enabled !== false) throw new Error("The selected tab did not confirm that its bridge is closed.");
    if (selectedProfile?.tabId === requestedProfile?.tabId) paintBridgeOpen(false);
    if (response.queueClearError) {
      setStatus("Bridge closed, but queued pings could not be cleared: " + response.queueClearError, "error");
    } else {
      setStatus("Bridge closed for profile “" + requestedProfile.name + "”. Cleared " +
        (response.clearedPingCount || 0) + " queued ping(s).");
    }
  } catch (error) {
    setStatus(error.message, "error");
  }
});

copyButton.addEventListener("click", async () => {
  if (!latestReport) return;
  try {
    await navigator.clipboard.writeText(latestReport);
    setStatus("Copied latest report from profile “" + (selectedProfile?.name || "Default") + "”.");
  } catch (error) {
    setStatus("Could not copy: " + error.message, "error");
  }
});

deleteReportButton.addEventListener("click", async () => {
  const profileId = selectedProfile?.id;
  const { endpoint, token, bridgeProfileResults = {}, bridgeProfileQueuedTasks = {} } =
    await chrome.storage.local.get(["endpoint", "token", "bridgeProfileResults", "bridgeProfileQueuedTasks"]);
  const latest = bridgeProfileResults[profileId];
  if (!latest?.taskId) {
    setStatus("There is no finished report in this tab profile.", "error");
    return;
  }
  if (!window.confirm("Delete the latest report for “" + selectedProfile.name + "”? This cannot be undone.")) return;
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
      bridgeLastStatus: { message: "Latest report deleted from profile " + selectedProfile.name + ".", kind: "neutral" }
    });
    latestReport = "";
    resultBox.textContent = "";
    copyButton.hidden = true;
    deleteReportButton.hidden = true;
    taskMeta.textContent = selectedProfile.name + " · latest report deleted";
    setStatus("Latest report deleted from this tab profile.");
  } catch (error) {
    setStatus("Could not delete report: " + error.message, "error");
  }
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  if (changes.bridgeTabStates) refreshActiveBridgeState().catch(error => setStatus(error.message, "error"));
  if (changes.bridgeLastStatus?.newValue) {
    setStatus(changes.bridgeLastStatus.newValue.message, changes.bridgeLastStatus.newValue.kind);
  }
  if (changes.bridgeProfileQueuedTasks || changes.bridgeProfileResults || changes.bridgeTerminalProgress || changes.bridgeTerminalReports) {
    chrome.storage.local.get(["bridgeProfileQueuedTasks", "bridgeProfileResults", "bridgeTerminalProgress", "bridgeTerminalReports"]).then(renderLatest);
  }
  if (changes.deletedTabProfiles) {
    deletedTabProfiles = changes.deletedTabProfiles.newValue || {};
    updateProfileEditState();
  }
  if (changes.tabProfiles) {
    knownProfiles = changes.tabProfiles.newValue || {};
    renderProfileOptions();
    const updated = Object.values(knownProfiles).find(profile => profile?.id === selectedProfile?.id);
    if (updated) {
      selectedProfile = updated;
      if (activeProfile?.id === updated.id) activeProfile = updated;
      profileInput.value = updated.name || "ChatGPT";
      profileMeta.textContent = "TAB " + updated.tabId;
      renderProfileOptions();
    }
  }
});

restore();
