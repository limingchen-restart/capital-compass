const $ = (id) => document.getElementById(id);
let sessionToken = "";
let savedSettings;
let conversation = null;
let busy = false;
let activeRun = null;
let stopRequested = false;
let plaidScript = null;
let plaidHandler = null;
let modelMetadata = new Map();
let modelMetadataErrors = new Map();
const optionFields = {
  ollama_base_url: "ollama-url", remote_base_url: "remote-url", remote_auth: "remote-auth",
  remote_models: "remote-models", plaid_env: "plaid-env", plaid_client_id: "plaid-client-id",
  plaid_redirect_uri: "plaid-redirect", model_timeout_seconds: "model-timeout",
  max_agent_steps: "max-steps", default_risk_tolerance: "risk", default_horizon_years: "horizon",
  context_window_tokens: "context-window", max_output_tokens: "max-output",
};
const secretFields = {
  remote_api_key: ["remote-key", "clear-remote-key", "remote-key-state"],
  plaid_secret: ["plaid-key", "clear-plaid-key", "plaid-key-state"],
  tavily_api_key: ["search-key", "clear-search-key", "search-key-state"],
};

function status(id, text = "", error = false) {
  $(id).textContent = text;
  $(id).classList.toggle("error", error);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", "X-Session-Token": sessionToken, ...options.headers },
  });
  const data = await response.json();
  if (!response.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map((item) => `${item.loc.join(".")}: ${item.msg}`).join("; ")
      : data.detail;
    throw new Error(detail || `Request failed (${response.status}).`);
  }
  return data;
}

function activeSelection() {
  return conversation || (savedSettings?.model.provider === "ollama" ? savedSettings.model
    : { provider: "ollama", model: "" });
}

function updateWorkspace() {
  const selection = activeSelection();
  $("active-model").textContent = selection.model
    ? `${selection.provider === "ollama" ? "Local" : "Remote"} / ${selection.model}`
    : "Choose a model in Settings";
  $("active-model").title = conversation
    ? "This chat keeps its original provider and model. Start a new chat to use saved defaults."
    : "Default model for your next conversation";
  $("remote-consent-row").hidden = true;
  $("delete-chat").disabled = busy || !conversation;
  $("clear-context").disabled = busy || !conversation;
  for (const id of ["new-chat", "history-list"]) $(id).disabled = busy || !savedSettings;
  $("submit").disabled = busy || !savedSettings || selection.provider === "remote";
  $("question").disabled = busy || !savedSettings || selection.provider === "remote";
  $("question").placeholder = selection.provider === "remote"
    ? "Remote chat is read-only. Choose a local model in Settings and start a new chat."
    : "Ask a question or describe a research task...";
  $("save-settings").disabled = busy;
  $("stop-agent").hidden = !busy || !activeRun;
  $("stop-agent").disabled = stopRequested;
  $("stop-agent").textContent = stopRequested ? "Stopping..." : "Stop";
  document.querySelectorAll("[data-resume-turn]").forEach((button) => {
    button.disabled = busy || conversation?.provider === "remote";
  });
}

function setBusy(value) {
  busy = value;
  const label = value ? "Researching..." : "Send message";
  $("submit").setAttribute("aria-label", label);
  $("submit").setAttribute("aria-busy", String(value));
  $("submit").title = label;
  updateWorkspace();
}

function startActivity(conversationId, previousTurnId, onComplete = null) {
  activeRun = null;
  stopRequested = false;
  updateWorkspace();
  let stopped = false;
  let pollTimer;
  let lastEventId = 0;
  let lastEvent = null;
  const started = Date.now();
  $("activity-panel").hidden = false;
  $("activity-panel").dataset.running = "true";
  $("activity-details").open = false;
  $("activity-title").textContent = "Research in progress";
  $("activity-current").textContent = "Waiting for the server to start this turn...";
  $("activity-log").replaceChildren();
  $("activity-wait").hidden = true;
  status("activity-warning");
  function tick() {
    const seconds = Math.floor((Date.now() - started) / 1000);
    $("activity-elapsed").textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")} elapsed`;
    $("activity-wait").hidden = stopped || lastEvent?.stage !== "model"
      || Date.now() - Date.parse(lastEvent.created_at) < 30000;
  }
  function render(data) {
    if (!data.turn_id || data.turn_id <= previousTurnId) return;
    activeRun = ["running", "stopping"].includes(data.status)
      ? { conversationId, turnId: data.turn_id } : null;
    if (data.status === "stopping") stopRequested = true;
    updateWorkspace();
    const event = data.events.at(-1);
    if (!event || event.id === lastEventId) return;
    lastEventId = event.id;
    lastEvent = event;
    const scroll = $("chat-scroll");
    const followLatest = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 80;
    const items = data.events.map((entry) => {
      const item = document.createElement("li");
      const time = document.createElement("time");
      time.dateTime = entry.created_at;
      time.textContent = new Date(entry.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      item.append(time, document.createTextNode(entry.message));
      return item;
    });
    $("activity-log").replaceChildren(...items);
    $("activity-current").textContent = event.message;
    $("activity-log").scrollTop = $("activity-log").scrollHeight;
    if (followLatest) scroll.scrollTop = scroll.scrollHeight;
    tick();
  }
  const path = `/api/conversations/${encodeURIComponent(conversationId)}/activity`;
  async function poll() {
    try {
      const data = await api(path, { signal: AbortSignal.timeout(5000) });
      if (stopped) return;
      render(data);
      status("activity-warning");
      if (onComplete && data.turn_id > previousTurnId
          && ["completed", "failed", "stopped"].includes(data.status)) {
        await monitor.finish(data.status === "completed", data.status === "stopped");
        await onComplete(data);
      }
    } catch (error) {
      if (!stopped) status("activity-warning", `Live updates unavailable: ${error.message}`, true);
    } finally {
      if (!stopped) pollTimer = setTimeout(poll, 1000);
    }
  }
  tick();
  const clock = setInterval(tick, 1000);
  $("chat-scroll").scrollTop = $("chat-scroll").scrollHeight;
  const monitor = {
    async finish(success, stoppedByUser = false) {
      stopped = true;
      clearTimeout(pollTimer);
      clearInterval(clock);
      try { render(await api(path, { signal: AbortSignal.timeout(5000) })); }
      catch (error) { status("activity-warning", `Could not refresh final activity: ${error.message}`, true); }
      $("activity-panel").dataset.running = "false";
      const cancelled = stoppedByUser || lastEvent?.stage === "stopped";
      $("activity-title").textContent = cancelled ? "Research stopped" : success ? "Research complete"
        : lastEvent?.stage === "failed" ? "Research failed" : "Request interrupted";
      if (!success && !cancelled && lastEvent?.stage !== "failed") {
        $("activity-current").textContent = "The request was interrupted. Research may still be running on the server; reopen the chat to check.";
      }
      tick();
    },
  };
  poll();
  return monitor;
}

function settingsVisibility() {
  const azure = $("remote-auth").value === "azure_cli";
  $("local-fields").hidden = false;
  $("remote-fields").hidden = true;
  $("remote-key-fields").hidden = azure;
  $("azure-hint").hidden = !azure;
}

function resetModelList() {
  modelMetadata.clear();
  modelMetadataErrors.clear();
  $("models").replaceChildren(new Option("Load models to see available choices", ""));
  $("models").disabled = true;
  renderModelMetadata();
}

function selectedModelMetadata() {
  const metadata = modelMetadata.get($("model").value.trim());
  return metadata && $("provider").value === "ollama"
    && metadata.base_url.replace(/\/+$/, "") === $("ollama-url").value.trim().replace(/\/+$/, "")
    ? metadata : null;
}

function renderModelMetadata() {
  const metadata = selectedModelMetadata();
  if (!metadata) {
    const error = modelMetadataErrors.get($("model").value.trim());
    status("model-capabilities", error || "Capabilities not loaded for this model. Click Load models.", !!error);
    return;
  }
  const capabilities = metadata.capabilities === null ? "not advertised"
    : metadata.capabilities.join(", ") || "none advertised";
  const fields = [
    `Capabilities: ${capabilities}`,
    `Maximum context: ${metadata.context_length === null ? "unknown" : metadata.context_length.toLocaleString() + " tokens"}`,
    metadata.architecture, metadata.parameter_size, metadata.quantization_level,
    `Read: ${new Date(metadata.fetched_at).toLocaleString()}`,
  ].filter(Boolean);
  const unavailable = metadata.is_cloud
    ? "Cloud models cannot be used for local research."
    : metadata.capabilities !== null && !metadata.capabilities.includes("completion")
      ? "This model does not advertise completion support required for JSON research actions." : "";
  if (unavailable) fields.push(unavailable);
  status("model-capabilities", fields.join(" | "), !!unavailable);
}

function fillSettings() {
  for (const [field, id] of Object.entries(optionFields)) $(id).value = savedSettings.options[field];
  $("provider").value = "ollama";
  $("model").value = savedSettings.model.provider === "ollama" ? savedSettings.model.model : "";
  for (const [field, [input, clear, indicator]] of Object.entries(secretFields)) {
    $(input).value = "";
    $(clear).checked = false;
    $(indicator).textContent = savedSettings.secrets[field] ? "(configured)" : "(not configured)";
  }
  resetModelList();
  if (savedSettings.model.metadata) {
    modelMetadata.set(savedSettings.model.model, savedSettings.model.metadata);
    renderModelMetadata();
  }
  $("environment").textContent = `Active broker environment: ${savedSettings.options.plaid_env}. Each environment has separate saved connections.`;
  settingsVisibility();
}

function draftSettings() {
  const update = {
    provider: $("provider").value, model: $("model").value.trim(),
    metadata: selectedModelMetadata(),
  };
  for (const [field, id] of Object.entries(optionFields)) {
    update[field] = $(id).type === "number" ? Number($(id).value) : $(id).value.trim();
  }
  for (const [field, [input, clear]] of Object.entries(secretFields)) {
    update[field] = $(input).value || null;
    update[`clear_${field}`] = $(clear).checked;
  }
  return update;
}

function selectSettingsTab(name) {
  document.querySelectorAll("[data-settings-tab]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.settingsTab === name));
  });
  document.querySelectorAll("[data-settings-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.settingsPanel !== name;
  });
}

function openSettings(tab = "models") {
  if (!savedSettings) return;
  fillSettings();
  selectSettingsTab(tab);
  status("settings-status", "Secrets are kept in OS credential storage and are never shown again.");
  if (!$("settings-dialog").open) $("settings-dialog").showModal();
  refreshConnections().catch((error) => status("broker-status", error.message, true));
}

function paragraph(parent, text, className = "") {
  const element = document.createElement("p");
  element.textContent = text;
  element.className = className;
  parent.append(element);
  return element;
}

function message(role, text) {
  const element = document.createElement("article");
  element.className = `message ${role}`;
  const heading = document.createElement("h3");
  heading.textContent = role === "user" ? "You" : "CapitalCompass";
  element.append(heading);
  if (text) paragraph(element, text);
  $("transcript").append(element);
  return element;
}

function renderReport(result) {
  const element = message("assistant");
  paragraph(element, result.report.summary);
  for (const suggestion of result.report.suggestions) {
    const card = document.createElement("section");
    card.className = "suggestion";
    const heading = document.createElement("h4");
    heading.textContent = suggestion.symbol;
    const badge = document.createElement("span");
    badge.className = "action-badge";
    badge.textContent = suggestion.action.replaceAll("_", " ");
    heading.append(badge);
    card.append(heading);
    paragraph(card, suggestion.rationale);
    paragraph(card, `Risks: ${suggestion.risks.join("; ")}`, "risks");
    const sources = document.createElement("div");
    sources.className = "sources";
    for (const id of suggestion.source_ids) {
      const source = document.createElement("span");
      source.textContent = id;
      sources.append(source);
    }
    card.append(sources);
    element.append(card);
  }
  paragraph(element, `Limitations: ${result.report.limitations.join("; ")}`, "limitations");
  if (result.disclaimer) paragraph(element, result.disclaimer, "disclaimer");
  if (result.context_usage) {
    const usage = result.context_usage;
    paragraph(element, `Model context: approximately ${usage.estimated_input_tokens} input tokens / ${usage.input_budget_tokens} budget. `
      + `${usage.omitted_history_turns} saved turns omitted; ${usage.shortened_messages} messages shortened; `
      + `${usage.removed_tool_exchanges} tool exchanges removed. Full saved history and evidence are unchanged.`, "hint");
  }
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = "Evidence and structured output";
  const pre = document.createElement("pre");
  pre.textContent = JSON.stringify(result, null, 2);
  details.append(summary, pre);
  element.append(details);
  return element;
}

function executionDetails(element, turn) {
  if (!turn.execution) return;
  const conversationId = conversation.id;
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = `Execution state and plans (v${turn.execution.plan_version})`;
  const content = document.createElement("div");
  details.append(summary, content);
  element.append(details);
  details.ontoggle = async () => {
    if (!details.open) return;
    content.replaceChildren();
    paragraph(content, "Loading saved execution records...");
    try {
      const state = await api(`/api/conversations/${encodeURIComponent(conversationId)}/turns/${turn.id}/execution/records`);
      content.replaceChildren();
      paragraph(content, `Status: ${state.status}. Checkpoint ${state.checkpoint_sequence}. `
        + `${state.step_records} separate model/tool records; ${state.plan_versions} plan versions.`, "hint");
      const plans = document.createElement("pre");
      plans.textContent = JSON.stringify({ plans: state.plans }, null, 2);
      content.append(plans);
      const iterations = new Map();
      for (const record of state.records) {
        if (!iterations.has(record.iteration)) iterations.set(record.iteration, []);
        iterations.get(record.iteration).push(record);
      }
      for (const [iteration, records] of iterations) {
        const heading = document.createElement("h4");
        heading.textContent = iteration === 0 ? "Preparation" : `Iteration ${iteration}`;
        content.append(heading);
        for (const record of records) {
          const entry = document.createElement("details");
          const title = document.createElement("summary");
          title.textContent = `${record.kind}: ${record.name} | ${record.status} | `
            + `attempt ${record.attempt} | plan v${record.plan_version}`;
          const payload = document.createElement("pre");
          payload.textContent = JSON.stringify(record, null, 2);
          entry.append(title, payload);
          content.append(entry);
        }
      }
      if (state.errors.length) {
        const errors = document.createElement("pre");
        errors.textContent = JSON.stringify({ errors: state.errors }, null, 2);
        content.append(errors);
      }
    } catch (error) {
      content.replaceChildren();
      paragraph(content, `Execution records unavailable: ${error.message}. Close and reopen to retry.`, "status error");
    }
  };
}

function renderConversation() {
  $("transcript").replaceChildren();
  $("context-notice").hidden = !conversation?.context_after_turn;
  const turns = conversation?.turns || [];
  $("empty-state").hidden = turns.length > 0;
  for (const turn of turns) {
    message("user", turn.request.question);
    let element;
    if (turn.result) element = renderReport(turn.result);
    else {
      element = message("assistant");
      paragraph(element, turn.status === "pending"
        ? "Reply is still pending. If the server restarted, reopen this chat."
        : turn.error || "This reply failed. Please retry.",
        turn.status === "stopped" ? "status" : "status error");
      if (turn.execution) {
        const state = turn.execution;
        paragraph(element, `Execution: ${state.status} / ${state.phase}. `
          + `${state.steps_used}/${state.max_steps} model steps used; `
          + `${state.pending_tool_calls} pending tool actions; `
          + `${state.evidence_sources} saved evidence sources.`, "hint");
        if (state.can_resume) {
          paragraph(element, "Resume reuses saved evidence with its original timestamps; "
            + "it may be stale. The original model, permissions and step budget apply. "
            + "An interrupted read-only tool may be retried.", "hint");
          const button = document.createElement("button");
          button.type = "button";
          button.className = "secondary";
          button.dataset.resumeTurn = String(turn.id);
          button.textContent = "Resume execution";
          button.onclick = () => resumeExecution(turn.id);
          element.append(button);
        }
      }
    }
    executionDetails(element, turn);
  }
  $("chat-scroll").scrollTop = $("chat-scroll").scrollHeight;
  updateWorkspace();
}

async function resumeExecution(turnId) {
  if (busy || !conversation || conversation.provider !== "ollama") return;
  if (!confirm("Resume with saved evidence that may be stale? No step budget is added. "
    + "An interrupted read-only tool may run again.")) return;
  const id = conversation.id;
  setBusy(true);
  let monitor = null;
  let completed = false;
  let stopped = false;
  status("status", "Resuming the saved execution...");
  try {
    monitor = startActivity(id, turnId - 1);
    const response = await api(`/api/conversations/${encodeURIComponent(id)}/turns/${turnId}/resume`, {
      method: "POST",
    });
    stopped = response.status === "stopped";
    completed = !stopped;
    status("status", stopped ? "Stopped by user." : "");
  } catch (error) {
    status("status", error.message, true);
  } finally {
    if (monitor) await monitor.finish(completed, stopped);
    try {
      conversation = await api(`/api/conversations/${encodeURIComponent(id)}`);
      renderConversation();
      await loadHistory();
    } catch (error) { status("status", `History refresh failed: ${error.message}`, true); }
    activeRun = null;
    setBusy(false);
  }
}

async function loadHistory() {
  const data = await api("/api/conversations");
  $("history-list").replaceChildren(new Option("Conversation history", ""));
  for (const item of data.conversations) {
    $("history-list").add(new Option(item.title, item.id));
  }
  $("history-list").value = conversation?.id || "";
}

async function openConversation(id) {
  const next = await api(`/api/conversations/${encodeURIComponent(id)}`);
  conversation = next;
  $("activity-panel").hidden = true;
  $("remote-consent").checked = false;
  $("include").checked = false;
  $("compact-context").checked = false;
  renderConversation();
  const pending = next.turns.find((turn) => turn.status === "pending");
  if (pending) {
    const activity = await api(`/api/conversations/${encodeURIComponent(id)}/activity`);
    if (["running", "stopping"].includes(activity.status) && activity.turn_id === pending.id) {
      setBusy(true);
      startActivity(id, pending.id - 1, async (finished) => {
        try {
          conversation = await api(`/api/conversations/${encodeURIComponent(id)}`);
          renderConversation();
          await loadHistory();
          status("status", finished.status === "stopped" ? "Stopped by user." : "");
        } catch (error) { status("status", `History refresh failed: ${error.message}`, true); }
        finally { activeRun = null; setBusy(false); }
      });
    } else {
      conversation = await api(`/api/conversations/${encodeURIComponent(id)}`);
      renderConversation();
    }
  }
}

async function refreshConnections(path = "/api/broker/connections", method = "GET") {
  const data = await api(path, { method });
  $("broker-connections").replaceChildren();
  for (const item of data.connections) {
    const entry = document.createElement("li");
    entry.textContent = `${item.name} \u00b7 ${item.status || "saved"}`;
    $("broker-connections").append(entry);
  }
  if (!data.connections.length) {
    const entry = document.createElement("li");
    entry.textContent = "No broker connected";
    $("broker-connections").append(entry);
  }
}

function loadPlaid() {
  if (window.Plaid) return Promise.resolve();
  if (plaidScript) return plaidScript;
  plaidScript = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    const timer = setTimeout(() => fail(), 15000);
    const fail = () => {
      clearTimeout(timer);
      script.remove();
      plaidScript = null;
      reject(new Error("Plaid could not load. Check network access or content blockers and retry."));
    };
    script.src = "https://cdn.plaid.com/link/v2/stable/link-initialize.js";
    script.onload = () => {
      if (!window.Plaid) return fail();
      clearTimeout(timer);
      resolve();
    };
    script.onerror = fail;
    document.head.append(script);
  });
  return plaidScript;
}

async function connectBroker(resume = false) {
  $("connect").disabled = true;
  status("broker-status", "Opening secure broker login...");
  try {
    await loadPlaid();
    let token = resume ? sessionStorage.getItem("capital-compass-link-token") : null;
    if (resume && !token) throw new Error("Broker login could not resume. Please connect again.");
    if (!token) token = (await api("/api/broker/link", { method: "POST" })).link_token;
    sessionStorage.setItem("capital-compass-link-token", token);
    const options = {
      token,
      onSuccess: async (publicToken, metadata) => {
        sessionStorage.removeItem("capital-compass-link-token");
        if (!$("settings-dialog").open) $("settings-dialog").showModal();
        try {
          await api("/api/broker/exchange", { method: "POST", body: JSON.stringify({
            public_token: publicToken, institution_name: metadata.institution?.name || null,
            institution_id: metadata.institution?.institution_id || null,
          }) });
          await refreshConnections();
          status("broker-status", "Broker connected. Use portfolio in chat only when you want to share holdings.");
        } catch (error) { status("broker-status", error.message, true); }
      },
      onExit: (error) => {
        sessionStorage.removeItem("capital-compass-link-token");
        if (!$("settings-dialog").open) $("settings-dialog").showModal();
        status("broker-status", error ? "Broker login did not complete. Please retry." : "Broker login closed.", !!error);
      },
    };
    if (resume) options.receivedRedirectUri = location.href;
    plaidHandler?.destroy();
    plaidHandler = window.Plaid.create(options);
    $("settings-dialog").close();
    plaidHandler.open();
  } catch (error) {
    if (!$("settings-dialog").open) $("settings-dialog").showModal();
    status("broker-status", error.message, true);
  }
  finally { $("connect").disabled = false; }
}

$("open-settings").onclick = () => openSettings();
$("active-model").onclick = () => openSettings();
$("close-settings").onclick = () => $("settings-dialog").close();
$("settings-dialog").onkeydown = (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    $("settings-dialog").close();
  }
};
$("settings-dialog").addEventListener("close", () => {
  for (const [input] of Object.values(secretFields)) $(input).value = "";
});
document.querySelectorAll("[data-settings-tab]").forEach((button) => {
  button.onclick = () => selectSettingsTab(button.dataset.settingsTab);
});
$("provider").onchange = () => { $("model").value = ""; resetModelList(); settingsVisibility(); };
$("models").onchange = () => {
  if ($("models").value) $("model").value = $("models").value;
  renderModelMetadata();
};
$("model").oninput = () => {
  $("models").value = $("model").value.trim();
  renderModelMetadata();
};
$("ollama-url").oninput = resetModelList;
$("remote-auth").onchange = settingsVisibility;
$("load-models").onclick = async () => {
  $("load-models").disabled = true;
  status("settings-status", "Loading available models...");
  const draft = draftSettings();
  resetModelList();
  try {
    const data = await api("/api/settings/models", { method: "POST", body: JSON.stringify(draft) });
    if (draft.provider !== $("provider").value
        || draft.ollama_base_url !== $("ollama-url").value.trim()) {
      status("settings-status", "Connection changed while loading. Load models again.", true);
      return;
    }
    modelMetadata = new Map(Object.entries(data.model_metadata));
    modelMetadataErrors = new Map(Object.entries(data.metadata_errors));
    $("models").replaceChildren(
      new Option(data.models.length ? "Select an available model" : "No models available", ""),
      ...data.models.map((model) => {
        const metadata = modelMetadata.get(model);
        const label = metadata
          ? metadata.is_cloud ? "cloud" : metadata.capabilities?.join(", ") || "capabilities not advertised"
          : "metadata unavailable";
        return new Option(`${model} [${label}]`, model);
      }),
    );
    $("models").disabled = !data.models.length;
    if (!$("model").value && data.models.length) $("model").value = data.models[0];
    $("models").value = data.models.includes($("model").value) ? $("model").value : "";
    renderModelMetadata();
    const failures = modelMetadataErrors.size;
    status("settings-status", data.models.length
      ? `${data.models.length} models available. Choose one and save settings.`
        + (failures ? ` Capabilities could not be read for ${failures} model(s); select one to see its error.` : "")
      : "No models returned by this provider.", failures > 0);
  } catch (error) { status("settings-status", error.message, true); }
  finally { $("load-models").disabled = false; }
};
$("settings-form").onsubmit = async (event) => {
  event.preventDefault();
  $("save-settings").disabled = true;
  status("settings-status", "Saving settings securely...");
  try {
    savedSettings = await api("/api/settings", { method: "PUT", body: JSON.stringify(draftSettings()) });
    fillSettings();
    updateWorkspace();
    await refreshConnections();
    $("portfolio").hidden = true;
    $("portfolio").textContent = "";
    status("settings-status", conversation ? "Saved. Start a new chat to use a different model." : "Settings saved. You're ready to chat.");
  } catch (error) { status("settings-status", error.message, true); }
  finally { $("save-settings").disabled = busy; }
};
$("new-chat").onclick = () => {
  conversation = null;
  $("activity-panel").hidden = true;
  $("history-list").value = "";
  $("remote-consent").checked = false;
  $("include").checked = false;
  $("compact-context").checked = false;
  $("question").value = "";
  status("status");
  renderConversation();
  $("question").focus();
};
$("history-list").onchange = async () => {
  const id = $("history-list").value;
  if (!id) { $("history-list").value = conversation?.id || ""; return; }
  try { await openConversation(id); status("status"); }
  catch (error) { status("status", error.message, true); $("history-list").value = conversation?.id || ""; }
};
$("clear-context").onclick = async () => {
  if (busy || !conversation || !confirm(
    "Exclude all earlier messages and portfolio snapshots from future model context? "
    + "Saved history and execution records are retained, but older executions cannot resume."
  )) return;
  setBusy(true);
  status("status", "Clearing model context...");
  try {
    conversation = await api(
      `/api/conversations/${encodeURIComponent(conversation.id)}/context/clear`,
      { method: "POST" },
    );
    renderConversation();
    status("status", "Model context cleared. Saved history is unchanged.");
  } catch (error) { status("status", error.message, true); }
  finally { setBusy(false); }
};
$("delete-chat").onclick = async () => {
  if (!conversation || !confirm("Delete this conversation and all of its saved messages?")) return;
  try {
    await api(`/api/conversations/${encodeURIComponent(conversation.id)}`, { method: "DELETE" });
    $("new-chat").click();
    await loadHistory();
  } catch (error) { status("status", error.message, true); }
};
document.querySelectorAll("[data-prompt]").forEach((button) => {
  button.onclick = () => { $("question").value = button.dataset.prompt; $("question").focus(); };
});
$("question").onkeydown = (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!busy) $("research").requestSubmit();
  }
};
$("stop-agent").onclick = async () => {
  if (!busy || !activeRun || stopRequested) return;
  const run = activeRun;
  stopRequested = true;
  updateWorkspace();
  try {
    await api(`/api/conversations/${encodeURIComponent(run.conversationId)}/stop`, {
      method: "POST", body: JSON.stringify({ turn_id: run.turnId }),
      signal: AbortSignal.timeout(5000),
    });
  } catch (error) {
    stopRequested = false;
    if (busy) status("activity-warning", `Could not confirm Stop: ${error.message}`, true);
    updateWorkspace();
  }
};
$("research").onsubmit = async (event) => {
  event.preventDefault();
  const question = $("question").value.trim();
  if (busy || !question || !savedSettings) return;
  const selection = activeSelection();
  if (!selection.model) { openSettings(); status("settings-status", "Choose a default model and save settings first.", true); return; }
  if (selection.provider === "remote") {
    status("status", "Remote models are temporarily disabled. Choose a local model in Settings and start a new chat.", true);
    return;
  }
  const request = {
    provider: selection.provider, model: selection.model, question,
    risk_tolerance: savedSettings.options.default_risk_tolerance,
    horizon_years: savedSettings.options.default_horizon_years,
    include_portfolio: $("include").checked, consent_search: $("search-consent").checked,
    consent_remote: false,
    compact_context: $("compact-context").checked,
  };
  setBusy(true);
  let activityMonitor = null;
  let completed = false;
  let stoppedByUser = false;
  status("status", "Researching your question. Local models may take a few minutes.");
  try {
    if (!conversation) {
      conversation = await api("/api/conversations", { method: "POST", body: JSON.stringify(request) });
      conversation.turns = [];
    }
    $("empty-state").hidden = true;
    message("user", question);
    $("question").value = "";
    $("chat-scroll").scrollTop = $("chat-scroll").scrollHeight;
    const previousTurnId = conversation.turns?.at(-1)?.id || 0;
    activityMonitor = startActivity(conversation.id, previousTurnId);
    const response = await api("/api/chat", { method: "POST", body: JSON.stringify({ ...request, conversation_id: conversation.id }) });
    stoppedByUser = response.status === "stopped";
    completed = !stoppedByUser;
    conversation = await api(`/api/conversations/${encodeURIComponent(conversation.id)}`);
    renderConversation();
    await loadHistory();
    status("status", stoppedByUser ? "Stopped by user." : "");
  } catch (error) {
    status("status", error.message, true);
    if (!$("question").value) $("question").value = question;
    if (conversation) {
      try {
        conversation = await api(`/api/conversations/${encodeURIComponent(conversation.id)}`);
        renderConversation();
        await loadHistory();
      } catch (reloadError) { status("status", `${error.message} History refresh failed: ${reloadError.message}`, true); }
    }
  } finally {
    if (activityMonitor) await activityMonitor.finish(completed, stoppedByUser);
    activeRun = null;
    setBusy(false);
    $("question").focus();
  }
};
$("connect").onclick = () => connectBroker();
$("refresh-brokers").onclick = async () => {
  try { await refreshConnections("/api/broker/connections/refresh", "POST"); status("broker-status", "Broker names refreshed."); }
  catch (error) { status("broker-status", error.message, true); }
};
$("holdings").onclick = async () => {
  status("broker-status", "Fetching current holdings...");
  try {
    const holdings = await api("/api/broker/holdings");
    $("portfolio").textContent = JSON.stringify(holdings, null, 2);
    $("portfolio").hidden = false;
    status("broker-status", "Current holdings fetched. They have not been sent to a model.");
  } catch (error) { status("broker-status", error.message, true); }
};
$("disconnect").onclick = async () => {
  if (!confirm("Revoke and remove all saved broker connections in the active environment?")) return;
  try {
    await api("/api/broker", { method: "DELETE" });
    $("portfolio").hidden = true;
    $("portfolio").textContent = "";
    await refreshConnections();
    status("broker-status", "All broker connections in this environment were removed.");
  } catch (error) { status("broker-status", error.message, true); }
};

async function initialize() {
  updateWorkspace();
  try {
    sessionToken = (await api("/api/session")).token;
    savedSettings = await api("/api/settings");
    fillSettings();
    await loadHistory();
    if ($("history-list").options.length > 1) {
      const id = $("history-list").options[1].value;
      await openConversation(id);
      $("history-list").value = id;
    }
    updateWorkspace();
    if (new URL(location.href).searchParams.has("oauth_state_id")) {
      openSettings("brokers");
      await connectBroker(true);
    }
  } catch (error) { status("status", error.message, true); }
}
initialize();
