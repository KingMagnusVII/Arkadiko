// User-armed ChatGPT -> local OpenClaw handoff.
// Only complete $OpenClaw$...$/OpenClaw$ blocks in new assistant turns are submitted.
(() => {
  if (window.__openClawBridgeLoaded) return;
  window.__openClawBridgeLoaded = true;

  // ChatGPT's DOM varies by view and release, so support several known assistant-turn markers.
  const SELECTOR = [
    '[data-message-author-role="assistant"]',
    '[data-chatgpt-assistant-response]',
    '[data-conversation-role="assistant"]',
    'article[data-turn="assistant"]',
    'section[data-turn="assistant"]',
    '[data-testid^="conversation-turn-"][data-turn="assistant"]',
    '[data-testid^="conversation-turn-"]:has([data-message-author-role="assistant"])',
    '[data-content-search-unit-key$=":assistant"]',
    '[data-chatgpt-search-unit-key$=":assistant"]',
    '[data-turn-key]:has([data-conversation-role="assistant"])',
    '[data-turn-key]:has([data-chatgpt-agent-turn-start])'
  ].join(',');

  const DEBOUNCE_MS = 100;
  const STABILITY_INTERVAL_MS = 150;
  const REQUIRED_STABLE_CHECKS = 1;
  const SCAN_INTERVAL_MS = 1200;
  const CONTEXT_FULL_SCAN_INTERVAL_MS = 1000;
  let contextFullClickInProgress = false;

  // ChatGPT can show a blocking "Context window full" panel. Start a fresh
  // summarized chat automatically by clicking that panel's own New chat button.
  // This watcher is independent of the OpenClaw Bridge's armed state.
  // Match the full warning panel, not any unrelated button labelled "New chat".
  function visibleContextFullPanel() {
    const headings = Array.from(document.querySelectorAll("h1,h2,h3,[role='heading']"));
    const heading = headings.find(element =>
      isVisible(element) &&
      (element.innerText || element.textContent || "").trim().toLowerCase() === "context window full"
    );
    if (!heading) return null;

    let panel = heading;
    for (let depth = 0; depth < 8 && panel; depth += 1, panel = panel.parentElement) {
      if (!(panel instanceof HTMLElement)) continue;
      const text = (panel.innerText || panel.textContent || "").toLowerCase();
      if (!text.includes("start a new chat with an automatic summary")) continue;
      const newChatButton = Array.from(panel.querySelectorAll("button,[role='button']"))
        .find(button => {
          const label = (button.getAttribute("aria-label") || button.innerText || button.textContent || "")
            .replace(/\s+/g, " ").trim().toLowerCase();
          return isVisible(button) && label === "new chat" &&
            !button.matches(":disabled,[aria-disabled='true']");
        });
      if (newChatButton) return newChatButton;
    }
    return null;
  }

  function handleContextWindowFull() {
    // The automatic New chat action follows the same Open/Close switch as task handoff.
    if (!stateReady || !enabled || !historyHydrationReady) {
      contextFullClickInProgress = false;
      return;
    }
    const button = visibleContextFullPanel();
    if (!button) {
      contextFullClickInProgress = false;
      return;
    }
    // Mutation and interval checks can fire together; allow only one click per visible panel.
    if (contextFullClickInProgress) return;
    contextFullClickInProgress = true;
    button.click();
  }

  const contextFullObserver = new MutationObserver(() => handleContextWindowFull());
  if (document.documentElement) {
    contextFullObserver.observe(document.documentElement, {
      childList: true, subtree: true, characterData: true, attributes: true
    });
  }
  setInterval(handleContextWindowFull, CONTEXT_FULL_SCAN_INTERVAL_MS);
  const TAG_RE = /\$OpenClaw\$([\s\S]*?)\$\/OpenClaw\$/gi;

  let enabled = false;
  let stateReady = false;
  let resolveStateReady;
  const stateReadyPromise = new Promise(resolve => { resolveStateReady = resolve; });
  const historicalNodes = new WeakSet();
  // Mirror ping detection's content-level history guard as well as its node guard.
  // This catches DOM node replacement/re-rendering of an already-visible turn.
  const taskHistoricalSignatures = new Set();
  const timers = new WeakMap();
  const processingNodes = new WeakSet();
  const processedTasks = new WeakMap();
  // Wait for restored conversation history before scanning for task tags.
  let taskHistoryReady = false;
  // A shared gate prevents task and ping observers from racing each other's hydration.

  // Mutation records may point at a turn wrapper or a nested message node.
  // Normalize both shapes to the actual assistant message before tracking it.
  function normalize(node) {
    if (!(node instanceof Element)) return null;
    // Prefer the complete response container over its nested screen-reader
    // heading. Current ChatGPT layouts expose the message at
    // [data-chatgpt-assistant-response], while the heading also carries
    // data-conversation-role="assistant" but contains only "ChatGPT said:".
    const response = node.closest?.('[data-chatgpt-assistant-response]') ||
      (node.matches('[data-chatgpt-assistant-response]') ? node : null);
    if (response) return response;
    if (node.getAttribute("data-message-author-role") === "assistant") return node;
    if (node.matches('[data-content-search-unit-key$=":assistant"],[data-chatgpt-search-unit-key$=":assistant"]')) return node;
    if (node.getAttribute("data-conversation-role") === "assistant") {
      return node.closest?.('[data-chatgpt-assistant-response]') || node;
    }
    if (node.getAttribute("data-turn") === "assistant" ||
        node.matches('[data-testid^="conversation-turn-"],[data-turn-key]')) {
      // The agent-turn-start element is only a marker, not the assistant
      // response body. Selecting it first can make getText() read an empty node
      // and silently miss every task/ping in the actual rendered answer.
      const response = node.querySelector(
        '[data-message-author-role="assistant"],[data-conversation-role="assistant"],' +
        '[data-content-search-unit-key$=":assistant"],[data-chatgpt-search-unit-key$=":assistant"],' +
        '[data-markdown-text-style="assistant-message"]'
      );
      return response || (node.getAttribute("data-turn") === "assistant" ? node : null);
    }
    return node.querySelector?.(
      '[data-message-author-role="assistant"],[data-conversation-role="assistant"],' +
      '[data-content-search-unit-key$=":assistant"],[data-chatgpt-search-unit-key$=":assistant"]'
    ) || null;
  }

  function isAssistant(node, original = node) {
    if (!(node instanceof Element)) return false;
    const roleMatch =
      node.getAttribute("data-message-author-role") === "assistant" ||
      node.matches('[data-chatgpt-assistant-response],[data-content-search-unit-key$=":assistant"],[data-chatgpt-search-unit-key$=":assistant"],[data-chatgpt-agent-turn-start]') ||
      node.getAttribute("data-turn") === "assistant" ||
      node.getAttribute("data-conversation-role") === "assistant";
    if (roleMatch) return true;
    if (original instanceof Element) {
      if (original.getAttribute("data-turn") === "assistant") return true;
      if (original.matches('[data-testid^="conversation-turn-"],[data-turn-key]')) {
        return Boolean(original.querySelector(
          '[data-message-author-role="assistant"],[data-conversation-role="assistant"],' +
          '[data-content-search-unit-key$=":assistant"],[data-chatgpt-search-unit-key$=":assistant"],' +
          '[data-chatgpt-agent-turn-start]'
        ));
      }
    }
    return false;
  }

  function getText(node) {
    if (!(node instanceof Element)) return "";
    const content = node.querySelector?.(
      '[data-chatgpt-assistant-response] [data-markdown-text-style="assistant-message"],' +
      '[data-chatgpt-assistant-response] [data-response-body],' +
      '[data-message-author-role="assistant"] .markdown,' +
      '[data-message-author-role="assistant"] .prose,' +
      '[data-markdown-text-style="assistant-message"],' +
      '[data-conversation-role="assistant"] .markdown,' +
      '[data-conversation-role="assistant"] .prose,.markdown.prose'
    );
    const source = content || node;

    // Preserve explicit OpenClaw handoff delimiters when reading rendered messages.
    // Dollar-delimited markers remain text in ChatGPT, so no custom-element recovery is needed.
    function readNode(current) {
      if (current.nodeType === Node.TEXT_NODE) return current.nodeValue || "";
      if (current.nodeType !== Node.ELEMENT_NODE) return "";

      const tag = current.tagName.toLowerCase();
      if (tag === "br") return "\n";

      const childText = Array.from(current.childNodes, readNode).join("");
      const blockTags = new Set([
        "address", "article", "blockquote", "div", "h1", "h2", "h3", "h4",
        "li", "ol", "p", "pre", "section", "ul"
      ]);
      return blockTags.has(tag) ? `\n${childText}\n` : childText;
    }

    return readNode(source).replace(/\u00a0/g, " ").replace(/\n{3,}/g, "\n\n").trim();
  }

  function generationActive() {
    return Array.from(document.querySelectorAll("button,[role='button']")).some(button => {
      if (!isVisible(button)) return false;
      const label = (button.getAttribute("aria-label") || "").toLowerCase();
      const testId = (button.getAttribute("data-testid") || "").toLowerCase();
      const text = (button.innerText || button.textContent || "").trim().toLowerCase();
      return testId.includes("stop") || label.includes("stop") ||
        text === "stop";
    });
  }
  function extractTasks(text) {
    const tasks = [];
    const matcher = new RegExp(TAG_RE.source, "gi");
    let match;
    while ((match = matcher.exec(text)) !== null) {
      const task = (match[1] || "").trim();
      if (task) tasks.push(task);
    }
    return tasks;
  }

  // Ignore messages already on screen when the user opens the Bridge.
  // Only assistant turns added afterward are eligible for task extraction.
  function seedHistory() {
    for (const element of document.querySelectorAll(SELECTOR)) {
      const node = normalize(element);
      if (!node || !isAssistant(node, element)) continue;
      historicalNodes.add(node);
      const turnText = getText(node);
      extractTasks(turnText).forEach((task, index) => {
        const key = JSON.stringify([index, task]);
        taskHistoricalSignatures.add(getTaskSignature(node, key, turnText));
      });
    }
  }

  async function reportStatus(message, kind = "neutral", extra = {}) {
    // Delivery reconciliation details stay internal; they are noisy and can
    // remain pending while ChatGPT's conversation DOM is still updating.
    if (/^(Delivery in progress|NOT CONFIRMED:)/i.test(String(message || ""))) return;
    await chrome.storage.local.set({ bridgeLastStatus: { message, kind, ...extra } });
  }

  // Ping reporting is best-effort: a storage/status failure must not block
  // independent terminal execution found in the same assistant response.
  // Status storage is diagnostic, never a prerequisite for dispatch. Keep
  // failures here from interrupting either ping or terminal command processing.
  async function reportStatusSafely(message, kind = "neutral", extra = {}) {
    let timeoutId;
    try {
      // Status is best-effort. A stalled storage write must not hold up a
      // ping batch or prevent terminal commands from reaching their dispatch.
      await Promise.race([
        reportStatus(message, kind, extra),
        new Promise((_, reject) => {
          timeoutId = setTimeout(
            () => reject(new Error("Bridge status storage timed out.")),
            1000
          );
        })
      ]);
    } catch (error) {
      console.warn("Could not save Bridge status:", error);
    } finally {
      if (timeoutId) clearTimeout(timeoutId);
    }
  }

  async function reportPingStatus(message, kind = "error") {
    await reportStatusSafely(message, kind);
  }

  // Wait for this tab's saved state before applying popup commands. This avoids
  // acknowledging an open/close request before it has actually been persisted.
  async function setEnabled(next) {
    if (!stateReady) await stateReadyPromise;
    enabled = next === true;
    // Never scan turns until both task and ping history have hydrated.
    taskHistoryReady = false;
    pingHistoryReady = false;
    historyHydrationReady = false;
    if (enabled) {
      await prepareHistoryForOpen();
      handleContextWindowFull();
    }
    const stateResult = await chrome.runtime.sendMessage({ type: "openclaw-bridge-set-tab-state", enabled });
    if (!stateResult?.ok) throw new Error(stateResult?.error || "Could not save this tab's bridge state.");
    const closeStatus = stateResult.queueClearError
      ? "Bridge closed, but tab cleanup needs attention: " + stateResult.queueClearError
      : "Bridge closed. All queued pings, tasks, and saved outputs were cleared.";
    await reportStatus(
      enabled ? "Bridge open. Waiting for tagged assistant tasks." : closeStatus,
      enabled ? "working" : (stateResult.queueClearError ? "error" : "neutral")
    );
    return { ok: true, enabled };
  }

  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

  // Runtime messaging can occasionally remain pending if the extension worker
  // is suspended or its response channel stalls. Bound ping waiting so a ping
  // cannot prevent independent $exec$ blocks in the same assistant turn.
  const PING_DISPATCH_TIMEOUT_MS = 10000;
  // Bound the whole ping section as well as each request. Several stalled pings
  // must not add their individual timeouts together before $exec$ is processed.
  const PING_BATCH_TIMEOUT_MS = 10000;
  async function sendRuntimeMessageWithTimeout(message, timeoutMs, label) {
    let timeoutId;
    try {
      return await Promise.race([
        chrome.runtime.sendMessage(message),
        new Promise((_, reject) => {
          timeoutId = setTimeout(
            () => reject(new Error(label + " timed out after " + timeoutMs + " ms.")),
            timeoutMs
          );
        })
      ]);
    } finally {
      if (timeoutId) clearTimeout(timeoutId);
    }
  }

  async function initializeTaskHistory() {
    // Match ping detection: do not scan restored turns until history has fully settled.
    if (!stateReady) await stateReadyPromise;
    if (!enabled) return;
    const deadline = Date.now() + 20000;
    let previousSnapshot = "";
    let stableChecks = 0;
    while (enabled && Date.now() < deadline && stableChecks < 8) {
      const composerReady = Boolean(findComposer());
      const snapshot = Array.from(document.querySelectorAll(SELECTOR))
        .map(element => getText(normalize(element) || element)).join("\\n");
      if (composerReady && !generationActive() && snapshot === previousSnapshot) {
        stableChecks += 1;
      } else {
        stableChecks = 0;
      }
      previousSnapshot = snapshot;
      await sleep(350);
    }
    if (!enabled) return;
    // Fail closed: late-loaded historical turns must never become new tasks.
    if (stableChecks < 8) {
      console.warn("Task history did not finish hydrating; OpenClaw task detection remains paused.");
      return;
    }
    seedHistory();
    taskHistoryReady = true;
  }

  function isVisible(element) {
    if (!(element instanceof HTMLElement) || !element.isConnected) return false;
    if (element.matches(":disabled,[aria-hidden='true']")) return false;
    if (element.closest("[hidden],[aria-hidden='true'],[inert]")) return false;
    const style = window.getComputedStyle(element);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
    return element.getClientRects().length > 0;
  }

  function findComposer() {
    const selectors = [
      '#prompt-textarea',
      '[data-testid="prompt-textarea"]',
      'textarea[placeholder]',
      '[contenteditable="true"].ProseMirror',
      '[contenteditable="true"][role="textbox"]'
    ];
    const candidates = selectors.flatMap(selector => Array.from(document.querySelectorAll(selector)));
    // Locate the editor even while ChatGPT temporarily disables it during
    // generation. A retained ping draft must remain discoverable so inbox
    // polling can resume it as soon as the Send control becomes available.
    // Send-button enabled state is checked separately at the point of delivery.
    const visible = [...new Set(candidates)].filter(isVisible);
    return visible.find(element => element.id === "prompt-textarea") ||
      visible.find(element => element.getAttribute("data-testid") === "prompt-textarea") ||
      visible.find(element => element.matches('[contenteditable="true"]')) ||
      visible.find(element => element.matches("textarea")) || null;
  }
  function composerText(composer) {
    if (!composer) return "";
    return "value" in composer ? String(composer.value || "") : String(composer.innerText || composer.textContent || "");
  }

  function findSendButton(composer = findComposer(), requireEnabled = true) {
    if (!composer) return null;

    // ChatGPT has moved the Send button between nested composer wrappers.
    // Search outward from this composer before using a narrowly filtered
    // page-level fallback; never select a button belonging to another dialog.
    const selectors = [
      'button[data-testid="send-button"]',
      'button[data-testid*="send"]',
      'button[aria-label="Send prompt"]',
      'button[aria-label^="Send"]',
      'button[type="submit"]'
    ];
    const scopes = [];
    const form = composer.closest("form");
    const composerRoot = composer.closest('[data-testid="composer"]');
    if (form) scopes.push(form);
    if (composerRoot && composerRoot !== form) scopes.push(composerRoot);

    let ancestor = composer.parentElement;
    for (let depth = 0; ancestor && depth < 6; depth += 1, ancestor = ancestor.parentElement) {
      if (!scopes.includes(ancestor)) scopes.push(ancestor);
      if (ancestor === form || ancestor === composerRoot) break;
    }

    // Before typing, the Send control may be disabled simply because the
    // composer is empty. Callers can still verify that the Send control exists;
    // after typing, requireEnabled=true ensures it is actually clickable.
    const isUsable = button => isVisible(button) && (!requireEnabled ||
      (!button.disabled && button.getAttribute("aria-disabled") !== "true"));
    for (const scope of scopes) {
      const candidates = selectors.flatMap(selector => Array.from(scope.querySelectorAll(selector)));
      const match = [...new Set(candidates)].find(isUsable);
      if (match) return match;
    }

    // Some layouts render the composer outside a form. Fall back only when
    // exactly one visible Send control exists, avoiding unrelated page actions.
    const pageCandidates = [...new Set(selectors.flatMap(selector =>
      Array.from(document.querySelectorAll(selector))
    ))].filter(isUsable);
    return pageCandidates.length === 1 ? pageCandidates[0] : null;
  }

  // ChatGPT renders controls asynchronously; poll briefly and fail with a useful message
  // instead of assuming the composer or Send button is immediately available.
  async function waitFor(predicate, timeoutMs, failureMessage) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const value = predicate();
      if (value) return value;
      await sleep(60);
    }
    throw new Error(failureMessage);
  }

  function setComposerText(composer, text) {
    composer.focus();
    if ("value" in composer) {
      const prototype = Object.getPrototypeOf(composer);
      const setter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
      if (!setter) throw new Error("Could not access the ChatGPT composer value setter.");
      setter.call(composer, text);
      composer.dispatchEvent(new Event("input", { bubbles: true }));
      composer.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      // Use the editor's native editing command so its framework receives a real
      // input event; do not replace React/Lexical-managed editor child nodes.
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(composer);
      selection.removeAllRanges();
      selection.addRange(range);
      if (!document.execCommand("insertText", false, text)) {
        throw new Error("ChatGPT rejected text insertion into its message editor.");
      }
      composer.dispatchEvent(new InputEvent("input", {
        bubbles: true, inputType: "insertText", data: text
      }));
    }
    const actual = composerText(composer).trim();
    if (text.trim() && (!actual || (!actual.includes(text.slice(0, Math.min(80, text.length))) && actual.length < text.length * 0.7))) {
      throw new Error("ChatGPT did not accept the full message in its composer.");
    }
  }

  // Normalize layout-only whitespace before comparing a submitted message
  // with the exact text that was placed in ChatGPT's composer.
  function normalizeSubmittedText(value) {
    return String(value || "").replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
  }

  function findSubmittedReport(resultId, expectedReport = null) {
    if (!resultId) return null;
    const expected = expectedReport === null ? null : normalizeSubmittedText(expectedReport);
    const nodes = document.querySelectorAll(
      '[data-message-author-role="user"],[data-conversation-role="user"]'
    );
    return Array.from(nodes).find(node => {
      const actual = node.innerText || node.textContent || "";
      if (!actual.includes("Execution ID: " + resultId)) return false;
      // The execution ID alone is not delivery proof: require the complete
      // normalized report so a partial or altered user turn stays pending.
      return expected === null || normalizeSubmittedText(actual) === expected;
    }) || null;
  }

  // Count exact user turns rather than relying on DOM node identity.
  // ChatGPT can replace/recycle message nodes during streaming and hydration,
  // which otherwise makes a successfully submitted ping look absent.
  function countSubmittedMessages(messageText) {
    const expected = normalizeSubmittedText(messageText);
    if (!expected) return 0;
    const nodes = document.querySelectorAll(
      '[data-message-author-role="user"],[data-conversation-role="user"]'
    );
    return Array.from(nodes).filter(node =>
      normalizeSubmittedText(node.innerText || node.textContent || "") === expected
    ).length;
  }

  async function markTerminalReportDelivered(resultId) {
    if (!resultId) return;
    const [delivered, attempts] = await Promise.all([
      chrome.storage.local.get("bridgeDeliveredTerminalResults"),
      chrome.storage.local.get("bridgeTerminalSendAttempts")
    ]);
    const nextAttempts = { ...(attempts.bridgeTerminalSendAttempts || {}) };
    delete nextAttempts[resultId];
    await chrome.storage.local.set({
      bridgeDeliveredTerminalResults: {
        ...(delivered.bridgeDeliveredTerminalResults || {}),
        [resultId]: new Date().toISOString()
      },
      bridgeTerminalSendAttempts: nextAttempts
    });
  }

  async function insertResultIntoChat(report, resultId = null) {
    if (!enabled) throw new Error("The bridge is closed; automatic report submission is disabled.");
    if (!resultId) throw new Error("The terminal report is missing its unique execution ID; refusing an unsafe retry.");
    const saved = await chrome.storage.local.get([
      "bridgeDeliveredTerminalResults", "bridgeTerminalSendAttempts"
    ]);
    if (saved.bridgeDeliveredTerminalResults?.[resultId]) {
      return { ok: true, submitted: true, confirmed: true, alreadyDelivered: true };
    }
    // Recover an accepted message after a worker/content-script restart.
    if (findSubmittedReport(resultId, report)) {
      await markTerminalReportDelivered(resultId);
      return { ok: true, submitted: true, confirmed: true, alreadyDelivered: true };
    }
    // A prior click with no visible matching turn has an uncertain outcome.
    // Never automatically click Send a second time: that could duplicate a
    // message accepted by ChatGPT but not yet restored into the DOM.
    if (saved.bridgeTerminalSendAttempts?.[resultId]) {
      // Reconcile a previous click before deciding whether another click is safe.
      const appeared = await waitFor(
        () => findSubmittedReport(resultId, report),
        3000,
        "The previous Send attempt has not appeared in the conversation."
      ).then(() => true).catch(() => false);
      if (appeared) {
        await markTerminalReportDelivered(resultId);
        return { ok: true, submitted: true, confirmed: true, recovered: true };
      }
      // If the exact report remains in the composer, the previous click did not
      // consume it. It is safe to retry; an empty/different composer is ambiguous.
      const composer = findComposer();
      const expected = normalizeSubmittedText(String(report || "").trim());
      if (!composer || normalizeSubmittedText(composerText(composer)) !== expected) {
        throw new Error("A previous Send attempt has an uncertain outcome. The report is not visible and the composer no longer contains the exact report, so automatic retry is paused to prevent duplicates.");
      }
      const attempts = await chrome.storage.local.get("bridgeTerminalSendAttempts");
      const nextAttempts = { ...(attempts.bridgeTerminalSendAttempts || {}) };
      delete nextAttempts[resultId];
      await chrome.storage.local.set({ bridgeTerminalSendAttempts: nextAttempts });
    }

    const text = String(report || "").trim();
    if (!text) throw new Error("OpenClaw returned an empty report.");
    const composer = await waitFor(
      findComposer, 8000,
      "Could not find ChatGPT's message editor. Keep the original ChatGPT tab open and try again."
    );
    if (!enabled) throw new Error("The Bridge closed before the execution report could be inserted.");

    // Never overwrite a draft the user has already started typing.
    if (composerText(composer).trim()) {
      throw new Error("ChatGPT's composer already contains a draft. The report was not sent to avoid overwriting it.");
    }

    await reportStatus("Execution report ready. Preparing ChatGPT message…", "working");
    setComposerText(composer, text);
    if (!enabled) {
      if (normalizeSubmittedText(composerText(composer)) === normalizeSubmittedText(text)) {
        setComposerText(composer, "");
      }
      throw new Error("The Bridge closed before the execution report could be sent.");
    }
    await reportStatus("Execution report inserted. Sending output to ChatGPT…", "working");
    const send = await waitFor(() => {
      const button = findSendButton(composer);
      return button || null;
    }, 5000, "The report is in ChatGPT's composer, but its Send button never became available.");

    // Check again immediately before clicking in case another retry delivered it.
    if (resultId && findSubmittedReport(resultId, text)) {
      const current = findComposer();
      if (current && normalizeSubmittedText(composerText(current)) === normalizeSubmittedText(text)) {
        setComposerText(current, "");
      }
      await markTerminalReportDelivered(resultId);
      return { ok: true, submitted: true, confirmed: true, alreadyDelivered: true };
    }

    await reportStatus("Delivery in progress — waiting for ChatGPT to confirm the report appears in the conversation…", "working");
    // Persist the attempt before clicking. If the worker dies immediately
    // afterwards, the next retry will reconcile the exact message instead of
    // blindly clicking Send again.
    const attempts = await chrome.storage.local.get("bridgeTerminalSendAttempts");
    await chrome.storage.local.set({
      bridgeTerminalSendAttempts: {
        ...(attempts.bridgeTerminalSendAttempts || {}),
        [resultId]: new Date().toISOString()
      }
    });

    // Revalidate after the asynchronous storage write. If the user changed
    // the draft or ChatGPT replaced the composer/button, remove the known-
    // not-clicked attempt so a later safe retry remains possible.
    const currentComposer = findComposer();
    const currentSend = currentComposer ? findSendButton(currentComposer) : null;
    if (!enabled || currentComposer !== composer ||
        normalizeSubmittedText(composerText(currentComposer)) !== normalizeSubmittedText(text) ||
        currentSend !== send || !currentSend || currentSend.disabled ||
        currentSend.getAttribute("aria-disabled") === "true") {
      // If close won before Send, remove only the report text we inserted.
      // Never clear a composer that the user has since edited.
      if (!enabled && currentComposer === composer &&
          normalizeSubmittedText(composerText(currentComposer)) === normalizeSubmittedText(text)) {
        setComposerText(currentComposer, "");
      }
      const latestAttempts = await chrome.storage.local.get("bridgeTerminalSendAttempts");
      const remainingAttempts = { ...(latestAttempts.bridgeTerminalSendAttempts || {}) };
      delete remainingAttempts[resultId];
      await chrome.storage.local.set({ bridgeTerminalSendAttempts: remainingAttempts });
      throw new Error("ChatGPT's composer changed before Send. The execution report was not sent.");
    }
    send.click();

    // A cleared composer or an already-running generation is not proof. Confirm
    // the exact uniquely identified report exists as a new user message instead.
    await waitFor(
      () => findSubmittedReport(resultId, text),
      15000,
      "NOT CONFIRMED: Send was clicked, but the exact execution report is not visible in the conversation. The report remains queued and is not marked as sent. Check the chat before retrying."
    );

    await markTerminalReportDelivered(resultId);
    await reportStatus("SENT: ChatGPT confirmed the exact execution report appears in the conversation.", "completed");
    return { ok: true, submitted: true, confirmed: true };
  }

  async function deliverPingToChat(messageText, messageId, tabId) {
    const ensureBridgeOpen = async () => {
      if (!stateReady || !enabled) throw new Error("Recipient Bridge closed; ping delivery cancelled.");
      const state = await chrome.runtime.sendMessage({ type: "openclaw-bridge-get-tab-state" });
      if (!state?.ok || state.enabled !== true) {
        enabled = false;
        throw new Error("Recipient Bridge closed; ping delivery cancelled.");
      }
    };
    await ensureBridgeOpen();
    // The Send control is the authoritative readiness signal. A page-level
    // generation indicator can remain visible after generation has finished,
    // which would otherwise prevent a retained composer draft from resuming.
    const composer = await waitFor(
      findComposer, 8000,
      "Could not find the recipient ChatGPT message editor."
    );
    await ensureBridgeOpen();
    // A previous poll may already have inserted this exact queued ping before
    // ChatGPT disabled Send. Resume that draft instead of inserting it again.
    // Any other composer content belongs to the user and must remain untouched.
    const existingText = composerText(composer).trim();
    const alreadyInserted = existingText === String(messageText).trim();
    if (existingText && !alreadyInserted) {
      throw new Error("Recipient composer contains a different draft; ping remains queued.");
    }

    let reserved = false;
    let submissionStarted = false;
    let submissionWindowOpen = false;
    let send = null;
    try {
      // Keep the exact ping in the composer while Send is unavailable. The next
      // inbox poll recognizes it and resumes this same queue item without
      // inserting a duplicate copy.
      if (!alreadyInserted) setComposerText(composer, messageText);
      send = await waitFor(() => {
        const button = findSendButton(composer);
        return button && !button.disabled && button.getAttribute("aria-disabled") !== "true" ? button : null;
      }, PING_SEND_RETRY_INTERVAL_MS, "Ping is safely retained in the recipient composer. Waiting for ChatGPT's Send button to become available; the queue item remains pending.");

      const ack = await chrome.runtime.sendMessage({
        type: "openclaw-bridge-ack-ping",
        messageId,
        tabId
      });
      if (!ack?.ok) throw new Error(ack?.error || "Could not reserve this ping for one-time delivery.");
      reserved = true;

      // If Close wins before the submission window opens, safely release the
      // reservation so the message remains available for the next Bridge session.
      await ensureBridgeOpen();
      const begin = await chrome.runtime.sendMessage({
        type: "openclaw-bridge-begin-ping-submit", messageId
      });
      if (!begin?.ok) throw new Error(begin?.error || "Bridge closed before ping submission.");
      submissionWindowOpen = true;

      // Validate while the queue row is still only reserved. If the user has
      // changed the draft during the begin call, release is safe because the
      // non-retryable 'sending' transition has not happened yet.
      const preflightComposer = findComposer();
      const preflightSend = preflightComposer ? findSendButton(preflightComposer) : null;
      if (preflightComposer !== composer ||
          normalizeSubmittedText(composerText(preflightComposer)) !== normalizeSubmittedText(messageText) ||
          preflightSend !== send || !preflightSend || preflightSend.disabled ||
          preflightSend.getAttribute("aria-disabled") === "true") {
        throw new Error("Recipient composer changed before submission. The ping was not sent and its reservation will be released.");
      }

      // Snapshot the exact-text count before sending. A count increase proves
      // a new user turn even if ChatGPT replaces older DOM nodes in the meantime.
      const previousMatchingCount = countSubmittedMessages(messageText);
      const started = await chrome.runtime.sendMessage({
        type: "openclaw-bridge-start-ping", messageId, tabId
      });
      if (!started?.ok) throw new Error(started?.error || "Could not start ping submission.");
      // Once 'sending' is recorded, never release or retry an ambiguous outcome.
      reserved = false;

      // The user may have edited the draft while the extension awaited the
      // API. Never send changed text or a button that no longer belongs to
      // the original composer.
      const currentComposer = findComposer();
      const currentSend = currentComposer ? findSendButton(currentComposer) : null;
      if (currentComposer !== composer ||
          normalizeSubmittedText(composerText(currentComposer)) !== normalizeSubmittedText(messageText) ||
          currentSend !== send || !currentSend || currentSend.disabled ||
          currentSend.getAttribute("aria-disabled") === "true") {
        throw new Error("Recipient composer changed before Send. The ping was not sent; its outcome is held for safety.");
      }

      // A click alone is not proof of delivery. Keep the queue row until a
      // new user turn with the exact message appears in this conversation.
      submissionStarted = true;
      send.click();
      await waitFor(
        () => countSubmittedMessages(messageText) > previousMatchingCount,
        15000,
        "NOT CONFIRMED: Send was clicked, but the exact ping is not visible as a new user message. The ping remains non-retryable to prevent duplicates."
      );
      const completed = await chrome.runtime.sendMessage({
        type: "openclaw-bridge-complete-ping", messageId, tabId
      });
      if (!completed?.ok) throw new Error(completed?.error || "ChatGPT showed the ping, but its queue record could not be completed.");
      return { ok: true, confirmed: true };
    } finally {
      if (reserved) {
        await chrome.runtime.sendMessage({
          type: "openclaw-bridge-release-ping", messageId, tabId
        }).catch(error => console.warn("Could not release an aborted ping reservation:", error));
      }
      if (submissionWindowOpen) {
        await chrome.runtime.sendMessage({
          type: "openclaw-bridge-end-ping-submit", messageId
        }).catch(() => {});
      }
      // Do not clear an unsent ping from the composer. It is the durable
      // visible recovery point for the still-queued inbox item; the next poll
      // will match it and resume sending when ChatGPT re-enables Send.
    }
  }

  // Ask the extension service worker to load the addressed profile's file.
  // The worker adds the API token and performs the cross-origin localhost request.
  async function loadTargetBridgeContext(targetProfileName, tabId) {
    const target = String(targetProfileName || "").trim();
    if (!target || target === "." || target === ".." ||
        target.includes("/") || target.includes(String.fromCharCode(92)) ||
        target.includes(String.fromCharCode(0))) {
      throw new Error("The incoming ping has no valid recipient profile name; context cannot be selected.");
    }

    // Do not silently deliver without context: that made API/configuration
    // failures indistinguishable from a successful context injection.
    // A sleeping/restarting extension service worker can occasionally fail to
    // deliver its first response. Retry only a missing response; real API and
    // validation errors are surfaced immediately and are not hidden.
    let result;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      result = await chrome.runtime.sendMessage({
        type: "openclaw-bridge-get-recipient-context",
        tabId,
        profileName: target
      });
      if (result && typeof result === "object") break;
      if (attempt === 0) await sleep(300);
    }
    if (!result || typeof result !== "object") {
      throw new Error(
        "Could not load context for " + target +
        ": the extension service worker did not respond. Reload the OpenClaw extension at opera://extensions and retry."
      );
    }
    if (result.ok !== true) {
      throw new Error("Could not load context for " + target + ": " +
        (result.error || "The extension returned an unsuccessful context lookup."));
    }
    if (result.found !== true) {
      throw new Error("Context file " + target + ".txt was not found in the API's context_injection folder. " +
        "Check that the API is running from the intended Arkadiko checkout.");
    }
    const context = typeof result.context === "string" ? result.context.trim() : "";
    if (!context) {
      throw new Error("Context file " + target + ".txt exists but is empty. Add text and save it before retrying.");
    }
    return context;
  }

  // Each ChatGPT tab checks its durable inbox every 1.5 seconds. A delivery
  // attempt waits up to 10 seconds for Send; after timeout, the next inbox poll
  // immediately retries the same queued item without reinserting its draft.
  const PING_SEND_RETRY_INTERVAL_MS = 10000;
  let pingInboxPollInProgress = false;
  async function pollPingInbox() {
    // Receiving queued messages is independent of outgoing-history hydration.
    // A failed or delayed history scan must not strand messages already in the API inbox.
    if (!stateReady || !enabled || pingInboxPollInProgress) return;
    pingInboxPollInProgress = true;
    try {
      const composer = findComposer();
      // A non-empty composer may be the exact ping retained by an earlier
      // attempt. Fetch the inbox so that item can be matched and resumed; the
      // delivery function refuses to overwrite any unrelated user draft.
      if (!composer) return;
      // The service worker owns API connection settings and authentication.
      // Keep the no-token idle behavior without reading an unused endpoint here.
      const { token = "" } = await chrome.storage.local.get("token");
      if (!token.trim()) return;
      const identity = await chrome.runtime.sendMessage({ type: "openclaw-bridge-get-current-tab-id" });
      if (!identity?.ok || !Number.isInteger(identity.tabId)) return;
      const inboxResult = await chrome.runtime.sendMessage({
        type: "openclaw-bridge-get-ping-inbox",
        tabId: identity.tabId,
        bridgeEnabled: enabled
      });
      if (!inboxResult?.ok) {
        throw new Error(inboxResult?.error || "The extension could not retrieve this tab's inbox.");
      }
      const inbox = inboxResult.messages || [];
      // A prior ping warning is stale once the recipient inbox is empty and
      // the composer no longer contains a retained ping draft. Do not leave
      // an obsolete "still queued" error visible after the queue has moved on.
      if (inbox.length === 0 && !composerText(findComposer()).trim()) {
        const { bridgeLastStatus } = await chrome.storage.local.get("bridgeLastStatus");
        if (typeof bridgeLastStatus?.message === "string" &&
            bridgeLastStatus.message.startsWith("Cross-chat ping ")) {
          await chrome.storage.local.remove("bridgeLastStatus");
        }
      }
      for (const item of inbox) {
        if (!stateReady || !enabled) break;
        const currentComposer = findComposer();
        if (!currentComposer) break;
        let expectedPingText = "";
        try {
          if (!stateReady || !enabled) break;
          const bridgeState = await chrome.runtime.sendMessage({ type: "openclaw-bridge-get-tab-state" });
          if (!bridgeState?.ok || bridgeState.enabled !== true) {
            enabled = false;
            break;
          }
          const formattedMessage = item.formatted_message || (
            "To: " + (item.target_profile_name || "Unknown") +
            "\nFrom: " + (item.source_profile_name || "ChatGPT") +
            "\n\n" + item.message
          );
          // Identify the addressed profile before reading its optional context file.
          // Its instructions are inserted before the API-generated To/From headers.
          const targetProfileName = item.target_profile_name || "Unknown";
          const targetContext = await loadTargetBridgeContext(targetProfileName, identity.tabId);
          const addressedMessage =
            "[Context for " + targetProfileName + "]\n" + targetContext + "\n\n" + formattedMessage;
          expectedPingText = addressedMessage;
          await deliverPingToChat(addressedMessage, item.message_id, identity.tabId);
        } catch (error) {
          const detail = error && typeof error.message === "string" && error.message
            ? error.message : String(error || "Unknown delivery error");
          const composerAfterFailure = findComposer();
          const composerAfterText = composerAfterFailure
            ? normalizeSubmittedText(composerText(composerAfterFailure)) : "";
          const expectedText = normalizeSubmittedText(expectedPingText);
          const composerState = expectedText && composerAfterText === expectedText
            ? " The exact ping text is still in the composer."
            : composerAfterText
              ? " The composer contains different text and was left untouched."
              : " The composer is empty or unavailable.";
          const outcomeState = detail.startsWith("NOT CONFIRMED:")
            ? " Delivery outcome is uncertain; this ping is held to prevent duplicate submission."
            : " The queue item will be retried when its delivery preconditions are met.";
          await reportStatus(
            "Cross-chat ping " + item.message_id + " delivery issue: " + detail +
            composerState + outcomeState,
            "error"
          );
          // Do not let one blocked or malformed inbox item cause permanent
          // head-of-line blocking for later independent pings. Each delivery
          // attempt is isolated; a failed item remains queued for a later poll.
          continue;
        }
      }
    } catch (error) {
      await reportStatus("Could not check cross-chat inbox: " + error.message, "error");
    } finally {
      pingInboxPollInProgress = false;
    }
  }

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message?.type === "openclaw-bridge-sync-tab-state") {
      enabled = message.enabled === true;
      taskHistoryReady = false;
      pingHistoryReady = false;
      historyHydrationReady = false;
      if (enabled) {
        prepareHistoryForOpen().then(() => {
          if (enabled) handleContextWindowFull();
          sendResponse({ ok: true, enabled, historyReady: historyHydrationReady });
        }).catch(error => {
          sendResponse({ ok: false, enabled, error: error.message });
        });
        return true;
      }
      contextFullClickInProgress = false;
      sendResponse({ ok: true, enabled, historyReady: false });
      return false;
    }
    if (message?.type === "openclaw-bridge-open") {
      setEnabled(true).then(sendResponse).catch(error => sendResponse({ ok: false, error: error.message }));
      return true;
    }
    if (message?.type === "openclaw-bridge-close") {
      setEnabled(false).then(sendResponse).catch(error => sendResponse({ ok: false, error: error.message }));
      return true;
    }
    if (message?.type === "openclaw-bridge-insert-result") {
      // A freshly injected content script may receive the result before its
      // asynchronous storage read has restored the Bridge's enabled state.
      // Wait for initialization instead of incorrectly rejecting valid output.
      stateReadyPromise
        .then(() => insertResultIntoChat(message.report, message.resultId || null))
        .then(sendResponse)
        .catch(error => sendResponse({ ok: false, error: error.message }));
      return true;
    }
    return false;
  });

  chrome.runtime.sendMessage({ type: "openclaw-bridge-get-tab-state" }).then(saved => {
    enabled = saved?.ok === true && saved.enabled === true;
    stateReady = true;
    resolveStateReady();
    if (enabled) seedHistory();
  }).catch(error => {
    stateReady = true;
    resolveStateReady();
    reportStatus("Could not initialize bridge state: " + error.message, "error");
  });

  // Ask the service worker to retry persisted output while this Bridge is open.
  setInterval(() => {
    if (stateReady && enabled) {
      chrome.runtime.sendMessage({ type: "openclaw-bridge-terminal-results-ready" })
        .catch(error => console.warn("Could not request pending terminal output:", error));
    }
  }, 5000);

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && changes.bridgeTabStates && stateReady) {
      chrome.runtime.sendMessage({ type: "openclaw-bridge-get-tab-state" }).then(async saved => {
        enabled = saved?.ok === true && saved.enabled === true;
        taskHistoryReady = false;
        pingHistoryReady = false;
        historyHydrationReady = false;
        if (enabled) {
          await prepareHistoryForOpen();
          handleContextWindowFull();
        } else {
          contextFullClickInProgress = false;
        }
      }).catch(error => reportStatus("Could not refresh this tab's bridge state: " + error.message, "error"));
    }
  });

  function schedule(node) {
    if (!historyHydrationReady || !taskHistoryReady || !enabled || !stateReady || !(node instanceof Element)) return;
    const captureNode = normalize(node);
    if (!captureNode || (!isAssistant(captureNode, captureNode) && !isAssistant(node, node)) ||
        historicalNodes.has(captureNode) || processingNodes.has(captureNode)) return;
    const previous = timers.get(captureNode);
    if (previous) clearTimeout(previous);
    const timer = setTimeout(async () => {
      if (!enabled || historicalNodes.has(captureNode) || processingNodes.has(captureNode)) return;
      processingNodes.add(captureNode);
      try {
        let lastText = getText(captureNode);
        if (!lastText) return;

        // Keep checking while generation is active or the message is still changing.
        // A missing/hidden Stop button must not cause a partial message to be finalized.
        let stableChecks = 0;
        while (enabled && stableChecks < REQUIRED_STABLE_CHECKS) {
          await sleep(STABILITY_INTERVAL_MS);
          if (!enabled || historicalNodes.has(captureNode)) return;
          const currentText = getText(captureNode);
          if (generationActive() || currentText !== lastText) {
            lastText = currentText;
            stableChecks = 0;
          } else {
            stableChecks += 1;
          }
        }
        if (!enabled || generationActive()) return;

        const completeText = getText(captureNode);
        if (!completeText) return;
        const tasks = extractTasks(completeText);
        if (!tasks.length) return;

        // Use ping detection's turn identity and content-signature history guard.
        // A replacement DOM node must not make an old tagged turn look new.
        const turnIdentity = getStablePingTurnIdentity(captureNode);
        if (!turnIdentity) {
          console.warn("OpenClaw task dispatch paused: this ChatGPT turn has no persistent identifier.");
          return;
        }
        const processed = processedTasks.get(captureNode) || new Set();
        for (let index = 0; index < tasks.length; index += 1) {
          const task = tasks[index];
          const taskKey = JSON.stringify([index, task]);
          const signature = getTaskSignature(captureNode, taskKey, completeText);
          if (processed.has(taskKey) || taskHistoricalSignatures.has(signature)) continue;
          if (!stateReady || !enabled || generationActive()) break;
          const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(signature));
          const requestId = Array.from(new Uint8Array(digest).slice(0, 16))
            .map(value => value.toString(16).padStart(2, "0")).join("");
          const storageKey = "bridgeTaskDispatches";
          const stored = await chrome.storage.local.get(storageKey);
          const dispatches = stored[storageKey] || {};
          // A pending entry is intentionally treated as consumed: if the bridge
          // lost the response to a POST, retrying blindly could create a duplicate.
          if (dispatches[requestId]) {
            processed.add(taskKey);
            processedTasks.set(captureNode, processed);
            continue;
          }

          const queuedAt = new Date().toISOString();
          await chrome.storage.local.set({
            [storageKey]: {
              ...dispatches,
              [requestId]: { state: "pending", task, queuedAt, turnIdentity }
            },
            bridgeQueuedTask: { task, queuedAt, sourceText: completeText, requestId },
            bridgeLastResult: null,
            bridgeLastStatus: { message: "Detected $OpenClaw$ task marker. Sending to local OpenClaw.", kind: "queued" }
          });
          // Record the signature once persisted as pending. Ambiguous transport
          // failures must not trigger a second submission from a replacement node.
          taskHistoricalSignatures.add(signature);
          try {
            // Re-check the session immediately before dispatch, just as ping does.
            if (!stateReady || !enabled) throw new Error("Bridge closed before task submission.");
            // Context files apply only to addressed pings; task handoffs stay unchanged.
            const response = await chrome.runtime.sendMessage({
              type: "openclaw-bridge-submit-task", task
            });
            if (!response?.ok) throw new Error(response?.error || "Task submission failed.");
            const latest = await chrome.storage.local.get(storageKey);
            const latestDispatches = latest[storageKey] || {};
            await chrome.storage.local.set({
              [storageKey]: {
                ...latestDispatches,
                [requestId]: { ...latestDispatches[requestId], state: "submitted", taskId: response.taskId || null }
              }
            });
            processed.add(taskKey);
            processedTasks.set(captureNode, processed);
          } catch (error) {
            await reportStatus("Could not send task to OpenClaw: " + error.message +
              " The dispatch is held to prevent accidental duplicate submission.", "error");
          }
        }
      } finally {
        processingNodes.delete(captureNode);
      }
    }, DEBOUNCE_MS);
    timers.set(captureNode, timer);
  }

  function inspect(node) {
    const element = node instanceof Element ? node : node?.parentElement;
    if (!element) return;
    const ancestor = element.closest?.(SELECTOR);
    if (ancestor) schedule(ancestor);
    if (element.matches?.(SELECTOR)) schedule(element);
    element.querySelectorAll?.(SELECTOR).forEach(schedule);
  }

  // Watch for new assistant turns; the periodic scan below catches UI updates
  // that do not produce a useful mutation record.
  const observer = new MutationObserver(records => {
    if (!enabled || !stateReady) return;
    for (const record of records) {
      if (record.type === "childList") record.addedNodes.forEach(inspect);
      inspect(record.target);
    }
  });
  if (document.documentElement) observer.observe(document.documentElement, {
    childList: true, subtree: true, characterData: true, attributes: true,
    attributeFilter: ["data-turn", "data-testid", "data-message-author-role", "data-conversation-role", "data-turn-key"]
  });
  setInterval(() => {
    if (enabled && stateReady) document.querySelectorAll(SELECTOR).forEach(schedule);
  }, SCAN_INTERVAL_MS);

  // Cross-tab pings are gated by this tab's Open/Close bridge state.
  const pingHistoricalNodes = new WeakSet();
  const pingTimers = new WeakMap();
  const pingProcessing = new WeakSet();
  const pingProcessed = new WeakMap();
  // Keep execution reservations by turn signature, not DOM node. ChatGPT can
  // replace a message element during a re-render; a node-local guard would then
  // allow the same command to be submitted a second time.
  const execDispatchSignatures = new Set();
  // Retry state also follows the immutable turn signature across DOM replacement.
  const execRetryState = new Map();
  // Retry only failures known to have happened before the API request. Bound
  // retries and space them out so a rejected command cannot create a tight loop.
  const EXEC_RETRY_LIMIT = 3;
  const EXEC_RETRY_DELAY_MS = 5000;
  // Prefer ChatGPT's persistent message/turn identifiers. Identical assistant
  // text can legitimately occur in separate turns, so text alone is not identity.
  // The position-plus-text fallback is used only by layouts that expose no ID.
  function getStablePingTurnIdentity(node) {
    // Check the normalized message first, then its wrappers. A wrapper's turn
    // key must not hide a more precise message ID on the actual response node.
    for (const attribute of ["data-message-id", "data-turn-id", "data-turn-key"]) {
      const value = node.getAttribute?.(attribute) ||
        node.closest?.("[" + attribute + "]")?.getAttribute(attribute);
      if (value) return attribute + ":" + value;
    }

    const identified = node.closest?.('[data-testid^="conversation-turn-"]') || node;
    const turnTestId = identified.getAttribute?.("data-testid") || "";
    if (/^conversation-turn-/.test(turnTestId)) return "testid:" + turnTestId;

    // Never use DOM position as identity: history virtualization or late
    // hydration can insert turns above this one and change its request ID.
    // A changed ID bypasses the API's durable idempotency tombstone and can
    // replay an already-dispatched ping. Fail closed on layouts with no
    // persistent message/turn identifier instead.
    return null;
  }

  // Tasks and pings use different marker formats, but share the same stable
  // turn identity and immutable text snapshot for history/deduplication.
  function getTaskSignature(node, key, turnText = getText(node)) {
    return [location.pathname, getStablePingTurnIdentity(node), turnText, key].join("|");
  }

  // The same turn identity is shared by the browser history guard and the API
  // idempotency key, keeping replay suppression consistent across both layers.
  async function getPingRequestId(node, key, turnText = getText(node)) {
    const turnIdentity = getStablePingTurnIdentity(node);
    const stableKey = [location.pathname, turnIdentity, turnText, key].join("|");
    // Derive the ID deterministically: two overlapping observers or a page
    // reload must produce the same API idempotency key for the same turn.
    const digest = await crypto.subtle.digest(
      "SHA-256", new TextEncoder().encode(stableKey)
    );
    return Array.from(new Uint8Array(digest).slice(0, 16))
      .map(value => value.toString(16).padStart(2, "0")).join("");
  }
  function extractExecCommands(text) {
    const commands = [];
    // Terminal execution is independent of both OpenClaw tasks and cross-chat pings.
    const matcher = /\$exec\$([\s\S]*?)\$\/exec\$/gi;
    let match;
    while ((match = matcher.exec(text)) !== null) {
      const command = (match[1] || "").trim();
      if (command) commands.push(command);
    }
    return commands;
  }
  function extractPings(text) {
    const pings = [];
    // The only supported cross-chat ping syntax is visible plain text:
    // $ping Target$Message$/ping$.
    const matcher = /\$ping\s+([^$]+)\$([\s\S]*?)\$\/ping\$/gi;
    let match;
    while ((match = matcher.exec(text)) !== null) {
      const targetName = (match[1] || "").trim().replace(/^["']|["']$/g, "");
      const message = (match[2] || "").trim();
      if (targetName && message) pings.push({ targetName, message });
    }
    return pings;
  }
  let pingHistoryReady = false;
  let historyHydrationReady = false;

  const pingHistoricalSignatures = new Set();
  const execHistoricalSignatures = new Set();

  function getPingSignature(node, key, turnText = getText(node)) {
    return [
      location.pathname,
      getStablePingTurnIdentity(node),
      turnText,
      key
    ].join("|");
  }

  function seedPingHistory() {
    for (const element of document.querySelectorAll(SELECTOR)) {
      const node = normalize(element);
      if (!node || !isAssistant(node, element)) continue;
      pingHistoricalNodes.add(node);
      const pings = extractPings(getText(node));
      pings.forEach((ping, index) => {
        const key = JSON.stringify([index, ping.targetName, ping.message]);
        pingHistoricalSignatures.add(getPingSignature(node, key));
      });
      // Re-rendered historical assistant turns must not replay terminal commands.
      const execs = extractExecCommands(getText(node));
      execs.forEach((command, index) => {
        const key = JSON.stringify([index, command]);
        execHistoricalSignatures.add(getPingSignature(node, key));
      });
    }
    pingHistoryReady = true;
  }

  // On a full tab reload, ChatGPT may hydrate old assistant turns after this
  // content script starts. Wait for the conversation to settle, then mark every
  // already-rendered turn as historical before allowing outgoing ping scans.
  async function initializePingHistory() {
    // Closed tabs must not read assistant text just to build ping history.
    if (!stateReady) await stateReadyPromise;
    if (!enabled) return;
    const deadline = Date.now() + 20000;
    let previousSnapshot = "";
    let stableChecks = 0;
    while (enabled && Date.now() < deadline && stableChecks < 8) {
      const composerReady = Boolean(findComposer());
      const snapshot = Array.from(document.querySelectorAll(SELECTOR))
        .map(element => getText(normalize(element) || element)).join("\\n");
      if (composerReady && !generationActive() && snapshot === previousSnapshot) {
        stableChecks += 1;
      } else {
        stableChecks = 0;
      }
      previousSnapshot = snapshot;
      await sleep(350);
    }
    if (!enabled) return;
    // Fail closed if the conversation never settles. Seeding an incomplete
    // history can make late-loaded old turns look like new pings and replay.
    if (stableChecks < 8) {
      console.warn("Ping history did not finish hydrating; outgoing ping detection remains paused.");
      return;
    }
    seedPingHistory();
  }

  // Reuse the same hydration gate whenever the Bridge is opened or re-enabled.
  // A partial history snapshot must never make restored turns eligible for replay.
  async function prepareHistoryForOpen() {
    historyHydrationReady = false;
    taskHistoryReady = false;
    pingHistoryReady = false;
    await Promise.all([initializeTaskHistory(), initializePingHistory()]);
    // Both independent scans must succeed before either observer may dispatch.
    historyHydrationReady = enabled && taskHistoryReady && pingHistoryReady;
  }

  function schedulePings(element) {
    const node = normalize(element);
    if (!historyHydrationReady || !pingHistoryReady || !stateReady || !enabled || !node || !isAssistant(node, element) ||
        pingHistoricalNodes.has(node) || pingProcessing.has(node)) return;
    const prior = pingTimers.get(node);
    if (prior) clearTimeout(prior);
    const timer = setTimeout(async () => {
      if (!stateReady || !enabled || pingProcessing.has(node)) return;
      pingProcessing.add(node);
      try {
        let lastText = getText(node);
        if (!lastText) return;
        let stableChecks = 0;
        while (stateReady && enabled && stableChecks < REQUIRED_STABLE_CHECKS) {
          await sleep(STABILITY_INTERVAL_MS);
          if (!stateReady || !enabled) return;
          const currentText = getText(node);
          if (generationActive() || currentText !== lastText) {
            lastText = currentText;
            stableChecks = 0;
          } else {
            stableChecks += 1;
          }
        }
        if (!stateReady || !enabled || generationActive()) return;
        // Snapshot the completed assistant turn once so exec and ping keys
        // are derived from exactly the same text seen by the observer.
        const turnText = getText(node);
        if (!turnText) return;

        // Run newly observed $exec$ blocks without a browser prompt. Terminal
        // execution does not depend on ChatGPT exposing a persistent turn ID.
        // The API still enforces its command allowlist and workspace boundary.
        // Record the key
        // before dispatch so a lost response cannot trigger a duplicate terminal.
        const execs = extractExecCommands(turnText);
        for (let index = 0; index < execs.length; index += 1) {
          const command = execs[index];
          const key = JSON.stringify([index, command]);
          const signature = getPingSignature(node, key, turnText);
          if (execDispatchSignatures.has(signature) || execHistoricalSignatures.has(signature)) continue;
          if (!stateReady || !enabled) break;
          const retryState = execRetryState.get(signature) || { count: 0, nextAt: 0 };
          if (Date.now() < retryState.nextAt) continue;
          // Reserve synchronously before the first await. Any overlapping
          // observer or replacement DOM node now sees this exact turn as claimed.
          execDispatchSignatures.add(signature);
          let result;
          try {
            result = await chrome.runtime.sendMessage({
              type: "openclaw-bridge-terminal-exec",
              command,
              // Stable across DOM replacement and page reload: the API uses
              // this key to return the original result instead of relaunching.
              requestId: await getPingRequestId(node, key, turnText)
            });
          } catch (error) {
            // The worker may have executed the command before its response channel
            // disconnected. Do not retry automatically: that could run it twice.
            await reportStatusSafely(
              "Terminal command outcome is unknown: " + error.message +
              " The dispatch is held to prevent accidental duplicate execution.",
              "error"
            );
            continue;
          }
          // The background worker owns terminal progress and report-delivery status.
          // A successful response means execution finished and the result was captured;
          // it does not necessarily mean the report was delivered to ChatGPT. In
          // particular, deliveryPending=true must not be overwritten by a generic
          // "Started command" message here.
          if (!result || result.ok !== true) {
            const detail = result?.error || "The extension returned no result.";
            if (result?.safeToRetry === true) {
              const count = retryState.count + 1;
              if (count < EXEC_RETRY_LIMIT) {
                execRetryState.set(signature, { count, nextAt: Date.now() + EXEC_RETRY_DELAY_MS });
                // This response proves the request was rejected before execution,
                // so releasing the reservation is safe; the timed retry can claim it.
                execDispatchSignatures.delete(signature);
                await reportStatusSafely(
                  "Terminal command was rejected before execution: " + detail +
                  " A safe retry is scheduled (" + (count + 1) + "/" + EXEC_RETRY_LIMIT + ").",
                  "error"
                );
              } else {
                execDispatchSignatures.add(signature);
                execHistoricalSignatures.add(signature);
                await reportStatusSafely(
                  "Terminal command was rejected before execution after " + EXEC_RETRY_LIMIT +
                  " attempts: " + detail + " Edit the command in a new assistant turn before retrying.",
                  "error"
                );
              }
            } else {
              // An API request was attempted; preserve the at-most-once guard
              // because the server may have run the command before the response failed.
              // Keep the reservation: once the API request may have started,
              // automatic retry could execute a non-idempotent command twice.
              execDispatchSignatures.add(signature);
              execHistoricalSignatures.add(signature);
              await reportStatusSafely("Terminal command outcome is uncertain: " + detail +
                " The dispatch is held to prevent accidental duplicate execution.", "error");
            }
          } else {
            execDispatchSignatures.add(signature);
            execHistoricalSignatures.add(signature);
            execRetryState.delete(signature);
          }
        }


        // Ping request IDs must remain stable across reloads, so fail closed
        // only for ping dispatch when ChatGPT exposes no persistent turn ID.
        if (!getStablePingTurnIdentity(node)) {
          if (extractPings(turnText).length) {
            await reportPingStatus("Ping dispatch paused: this ChatGPT turn has no persistent identifier.");
          }
          return;
        }

        // Derive every ping key from the immutable snapshot above.
        const pings = extractPings(turnText);
        const processed = pingProcessed.get(node) || new Set();
        const pingDeadline = Date.now() + PING_BATCH_TIMEOUT_MS;
        for (let index = 0; index < pings.length; index += 1) {
          const ping = pings[index];
          const key = JSON.stringify([index, ping.targetName, ping.message]);
          const signature = getPingSignature(node, key, turnText);
          if (processed.has(key) || pingHistoricalSignatures.has(signature)) continue;
          if (!stateReady || !enabled) break;
          let requestId;
          try {
            requestId = await getPingRequestId(node, key, turnText);
          } catch (error) {
            await reportPingStatus("Could not prepare ping to " + ping.targetName + ": " + error.message);
            continue;
          }
          // The Bridge may have been closed while the request ID was computed.
          if (!stateReady || !enabled) break;
          const remainingPingTime = pingDeadline - Date.now();
          if (remainingPingTime <= 0) {
            await reportPingStatus(
              "Ping batch reached its time limit; remaining pings will be retried on a later scan."
            );
            break;
          }
          let result;
          try {
            result = await sendRuntimeMessageWithTimeout({
              type: "openclaw-bridge-send-ping",
              targetName: ping.targetName,
              message: ping.message,
              requestId
            }, Math.min(PING_DISPATCH_TIMEOUT_MS, remainingPingTime), "Ping dispatch to " + ping.targetName);
          } catch (error) {
            // A ping transport failure must not abort this assistant turn's
            // independent $exec$ dispatch later in the same processing pass.
            await reportPingStatus(
              "Could not queue ping to " + ping.targetName + ": " + error.message
            );
            continue;
          }
          if (result?.ok) {
            processed.add(key);
            pingProcessed.set(node, processed);
            pingHistoricalSignatures.add(signature);
            await reportPingStatus(
              "Ping queued for " + result.targetName + " (message " + result.message_id + ").",
              "queued"
            );
          } else {
            await reportPingStatus("Could not queue ping to " + ping.targetName + ": " +
              (result?.error || "Unknown error."));
          }
        }

      } finally {
        pingProcessing.delete(node);
      }
    }, DEBOUNCE_MS);
    pingTimers.set(node, timer);
  }
  const pingObserver = new MutationObserver(records => {
    // Mutation observation is dormant while the Bridge is closed.
    if (!stateReady || !enabled) return;
    for (const record of records) {
      const element = record.target instanceof Element ? record.target : record.target?.parentElement;
      if (!element) continue;
      const ancestor = element.closest?.(SELECTOR);
      if (ancestor) schedulePings(ancestor);
      if (element.matches?.(SELECTOR)) schedulePings(element);
      element.querySelectorAll?.(SELECTOR).forEach(schedulePings);
      if (record.type === "childList") record.addedNodes.forEach(added => {
        if (!(added instanceof Element)) return;
        if (added.matches?.(SELECTOR)) schedulePings(added);
        added.querySelectorAll?.(SELECTOR).forEach(schedulePings);
      });
    }
  });
  if (document.documentElement) pingObserver.observe(document.documentElement, {
    childList: true, subtree: true, characterData: true, attributes: true
  });
  setInterval(() => {
    if (!stateReady || !enabled) return;
    document.querySelectorAll(SELECTOR).forEach(schedulePings);
    pollPingInbox();
  }, 1500);

  // Do not interpret messages restored by a page reload as fresh assistant output.
  prepareHistoryForOpen().catch(error => {
    // Fail closed for both automation paths if shared history preparation fails.
    taskHistoryReady = false;
    pingHistoryReady = false;
    historyHydrationReady = false;
    console.warn("Could not prepare ChatGPT history; task and ping detection remain paused.", error);
  });
})();