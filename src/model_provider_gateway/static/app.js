const CAPABILITY_LABELS = {
  text: "文本 LLM",
  vision: "视觉 VLM",
  asr: "语音识别 ASR",
  ocr: "文档 OCR",
  tts: "语音合成 TTS",
  embedding: "向量 Embedding",
  image_gen: "封面/生图",
};

const MODE_LABELS = {
  host_agent: "宿主直替（免 Key）",
  online_api: "在线 API",
  local: "本地适配器",
};

const state = {
  csrf: "",
  providers: [],
  profiles: [],
  routing: null,
  apiMode: "v2",
  selectedProviderId: "",
};

const colors = ["#2563eb", "#0f766e", "#c2410c", "#7c3aed", "#b45309", "#0369a1", "#be123c", "#4d7c0f", "#475569"];
const byId = (id) => document.getElementById(id);

function escapeText(value) {
  const node = document.createElement("span");
  node.textContent = String(value ?? "");
  return node.textContent;
}

function toast(message, kind = "info") {
  const element = byId("toast");
  element.textContent = message;
  element.dataset.kind = kind;
  element.classList.add("visible");
  window.setTimeout(() => element.classList.remove("visible"), 3400);
}

function selectedProvider() {
  return state.providers.find((provider) => provider.provider_id === state.selectedProviderId);
}

function providerColor(providerId) {
  const index = Math.max(0, state.providers.findIndex((provider) => provider.provider_id === providerId));
  return colors[index % colors.length];
}

function reviewedCapabilities(provider) {
  return Object.entries(provider.capability_status || {})
    .filter(([, status]) => status === "reviewed")
    .map(([capability]) => capability);
}

function providerSearchText(provider) {
  return [
    provider.provider_id,
    provider.label,
    provider.group_label,
    ...(provider.search_terms || []),
    ...provider.models.map((model) => model.model),
    ...reviewedCapabilities(provider),
  ].join(" ").toLowerCase();
}

function renderRouting() {
  const presetSelect = byId("host-agent-preset");
  const desc = byId("host-preset-desc");
  const body = byId("routing-body");
  if (!state.routing || !presetSelect || !body) return;

  presetSelect.replaceChildren();
  for (const preset of state.routing.host_agent_presets || []) {
    const option = document.createElement("option");
    option.value = preset.preset_id;
    option.textContent = preset.label;
    option.selected = preset.preset_id === state.routing.host_agent_preset;
    presetSelect.append(option);
  }
  const activePreset = (state.routing.host_agent_presets || []).find(
    (item) => item.preset_id === state.routing.host_agent_preset,
  );
  const missingCount = (state.routing.missing_slots || []).length;
  desc.textContent = activePreset
    ? `${activePreset.description} 当前待补缺口：${missingCount} 项。`
    : `当前待补缺口：${missingCount} 项。`;

  body.replaceChildren();
  for (const [capability, slot] of Object.entries(state.routing.slots || {})) {
    const row = document.createElement("tr");

    const capCell = document.createElement("td");
    const capStrong = document.createElement("strong");
    capStrong.textContent = CAPABILITY_LABELS[capability] || capability;
    capCell.append(capStrong);

    const modeCell = document.createElement("td");
    const modeSelect = document.createElement("select");
    modeSelect.className = "mode-select";
    modeSelect.setAttribute("aria-label", `${capability} 路由模式`);
    for (const mode of ["host_agent", "online_api", "local"]) {
      const opt = document.createElement("option");
      opt.value = mode;
      opt.textContent = MODE_LABELS[mode];
      opt.selected = slot.mode === mode;
      modeSelect.append(opt);
    }
    modeSelect.addEventListener("change", () => bindSlotMode(capability, modeSelect.value));
    modeCell.append(modeSelect);

    const statusCell = document.createElement("td");
    const badge = document.createElement("span");
    if (slot.mode === "host_agent") {
      badge.className = "slot-badge slot-host";
      badge.textContent = "宿主直替 · 免 Key";
    } else if (slot.mode === "local") {
      badge.className = "slot-badge slot-local";
      badge.textContent = "本地";
    } else if (slot.status === "ready") {
      badge.className = "slot-badge slot-ready";
      badge.textContent = "在线 API 已就绪";
    } else {
      badge.className = "slot-badge slot-missing";
      badge.textContent = "缺口 · 点此配 Key";
    }
    statusCell.append(badge);

    const targetCell = document.createElement("td");
    if (slot.mode === "host_agent") {
      targetCell.textContent = `宿主 Agent (${state.routing.host_agent_preset})`;
    } else if (slot.mode === "local") {
      targetCell.textContent = slot.local_adapter_id || "本地默认适配器";
    } else {
      targetCell.textContent = slot.provider_id
        ? `${slot.provider_id}${slot.model ? ` · ${slot.model}` : ""}`
        : "未绑定供应商";
    }

    const actionCell = document.createElement("td");
    if (slot.mode === "online_api") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "button-link";
      btn.textContent = "去配置";
      btn.addEventListener("click", () => focusCapability(capability, slot.provider_id));
      actionCell.append(btn);
    } else {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "button-link muted";
      btn.textContent = "切到在线";
      btn.addEventListener("click", () => bindSlotMode(capability, "online_api"));
      actionCell.append(btn);
    }

    row.append(capCell, modeCell, statusCell, targetCell, actionCell);
    body.append(row);
  }
}

function focusCapability(capability, preferredProviderId = "") {
  byId("capability-filter").value = capability;
  renderProviders(byId("provider-search").value);
  const matching = state.providers.filter((p) => p.capability_status?.[capability] === "reviewed");
  const target = (preferredProviderId && matching.find((p) => p.provider_id === preferredProviderId)) || matching[0];
  if (target) {
    selectProvider(target.provider_id, capability);
  }
  byId("provider-grid").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function renderProviders(query = "") {
  const grid = byId("provider-grid");
  grid.replaceChildren();
  const normalized = query.trim().toLowerCase();
  const capability = byId("capability-filter").value;
  const visible = state.providers.filter((provider) => {
    const queryMatches = !normalized || providerSearchText(provider).includes(normalized);
    const capabilityMatches = !capability || provider.capability_status?.[capability] === "reviewed";
    return queryMatches && capabilityMatches;
  });
  if (!visible.length) {
    const empty = document.createElement("p");
    empty.className = "provider-search-empty";
    empty.textContent = "没有匹配的审核预设";
    grid.append(empty);
    return;
  }
  const grouped = new Map();
  for (const provider of visible) {
    const group = grouped.get(provider.group_label) || [];
    group.push(provider);
    grouped.set(provider.group_label, group);
  }
  for (const [groupLabel, providers] of grouped) {
    const section = document.createElement("section");
    section.className = "provider-group";
    const heading = document.createElement("h3");
    heading.textContent = `${groupLabel} · ${providers.length}`;
    const cards = document.createElement("div");
    cards.className = "provider-group-grid";
    section.append(heading, cards);
    grid.append(section);
    for (const provider of providers) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = `provider-card${provider.provider_id === state.selectedProviderId ? " selected" : ""}`;
      button.setAttribute("aria-pressed", String(provider.provider_id === state.selectedProviderId));
      button.addEventListener("click", () => selectProvider(provider.provider_id, capability));

      const swatch = document.createElement("span");
      swatch.className = "provider-swatch";
      swatch.style.backgroundColor = providerColor(provider.provider_id);
      const text = document.createElement("span");
      text.className = "provider-card-text";
      const label = document.createElement("strong");
      label.textContent = provider.label;
      const meta = document.createElement("span");
      const capabilities = reviewedCapabilities(provider);
      const setup = provider.setup_mode === "api_key_only" ? "只填 Key" : "最少字段";
      const keyTag = provider.credential_ready ? " · Key 已保存" : "";
      meta.textContent = `${provider.models.length} 个预设 · ${capabilities.join(" / ") || "待审核"} · ${setup}${keyTag}`;
      text.append(label, meta);
      const marker = document.createElement("span");
      marker.className = "select-marker";
      marker.textContent = provider.provider_id === state.selectedProviderId ? "已选" : "选择";
      button.append(swatch, text, marker);
      cards.append(button);
    }
  }
}

function renderProviderFields(provider) {
  const container = byId("provider-fields");
  container.replaceChildren();
  const fields = [...(provider.required_fields || []), ...(provider.optional_fields || [])];
  for (const field of fields) {
    const label = document.createElement("label");
    label.htmlFor = `provider-field-${field.field_id}`;
    label.textContent = field.label;
    const input = document.createElement("input");
    input.id = `provider-field-${field.field_id}`;
    input.dataset.providerField = field.field_id;
    input.type = field.input_type === "url" ? "url" : "text";
    input.placeholder = field.placeholder || field.default || "";
    const isRequired = (provider.required_fields || []).some((item) => item.field_id === field.field_id);
    input.required = isRequired && !field.default;
    input.disabled = provider.onboarding_status !== "ready";
    container.append(label, input);
    if (field.help) {
      const help = document.createElement("small");
      help.textContent = field.help;
      container.append(help);
    }
  }
}

function selectProvider(providerId, preferredCapability = "") {
  state.selectedProviderId = providerId;
  const provider = selectedProvider();
  if (!provider) return;
  renderProviders(byId("provider-search").value);
  byId("selected-swatch").style.backgroundColor = providerColor(providerId);
  byId("selected-label").textContent = provider.label;
  byId("selected-destination").textContent = provider.destination;
  byId("advanced-base-url").textContent = provider.base_url;
  byId("advanced-protocol").textContent = provider.protocols.join(" / ");
  byId("advanced-group").textContent = provider.group_label;
  byId("advanced-source").textContent = provider.evidence_sources
    .map((source) => `${source.project} ${source.version || source.commit?.slice(0, 8) || ""}`)
    .join("；");
  const ready = provider.onboarding_status === "ready";
  byId("setup-mode-badge").textContent = provider.setup_mode === "api_key_only" ? "Key-only" : "最少字段";
  const keyInput = byId("api-key");
  const keyHint = byId("api-key-hint");
  keyInput.disabled = !ready;
  if (provider.credential_ready && state.apiMode === "v2") {
    keyInput.required = false;
    keyInput.placeholder = "留空复用已保存的 API Key，或粘贴新 Key 覆盖";
    keyHint.hidden = false;
    keyHint.textContent = "已存入系统凭据库，可留空复用。";
  } else {
    keyInput.required = true;
    keyInput.placeholder = "粘贴供应商 API Key";
    keyHint.hidden = true;
    keyHint.textContent = "";
  }
  byId("save-profile").disabled = !ready;
  byId("provider-blocked").hidden = ready;
  byId("provider-blocked").textContent = ready
    ? ""
    : `${provider.note || "该模板尚不可生成可执行 Profile。"} 当前状态：${provider.onboarding_status}`;
  renderProviderFields(provider);
  const modelSelect = byId("model-preset");
  modelSelect.replaceChildren();
  modelSelect.disabled = !ready || !provider.models.length;
  const preferredModel = preferredCapability
    ? provider.models.find((m) => (m.capabilities || []).includes(preferredCapability))
    : null;
  for (const model of provider.models) {
    const option = document.createElement("option");
    option.value = model.preset_id;
    option.textContent = `${model.model} · ${model.capabilities.join(" / ")}`;
    option.selected = preferredModel
      ? model.preset_id === preferredModel.preset_id
      : model.preset_id === provider.recommended_preset_id;
    modelSelect.append(option);
  }
  if (!provider.models.length) {
    const option = document.createElement("option");
    option.textContent = "暂无可执行审核预设";
    option.value = "";
    modelSelect.append(option);
  }
  updateCapabilities();
}

function updateCapabilities() {
  const provider = selectedProvider();
  if (!provider) return;
  const model = provider.models.find((item) => item.preset_id === byId("model-preset").value) || provider.models[0];
  byId("advanced-capabilities").textContent = model ? model.capabilities.join(" / ") : "待审核";
}

function renderProfiles() {
  const body = byId("profiles-body");
  body.replaceChildren();
  byId("profile-count").textContent = `${state.profiles.length} 项`;
  byId("profiles-empty").hidden = state.profiles.length > 0;
  for (const profile of state.profiles) {
    const row = document.createElement("tr");
    const values = [
      profile.profile_id,
      profile.provider_id,
      profile.model,
      profile.capabilities.join(" / "),
      profile.auth_ready ? "已存入系统凭据库" : "凭据待补",
    ];
    values.forEach((value, index) => {
      const cell = document.createElement("td");
      cell.textContent = escapeText(value);
      if (index === 4) cell.className = profile.auth_ready ? "credential-ready" : "credential-missing";
      row.append(cell);
    });
    body.append(row);
  }
}

async function applyV2Payload(payload) {
  state.csrf = payload.csrf_token;
  state.routing = payload.routing;
  state.providers = payload.universal_catalog.providers;
  state.profiles = payload.profiles;
  renderRouting();
  if (state.selectedProviderId && state.providers.some((p) => p.provider_id === state.selectedProviderId)) {
    selectProvider(state.selectedProviderId, byId("capability-filter").value);
  } else if (state.providers.length) {
    selectProvider(state.providers[0].provider_id);
  }
  renderProfiles();
}

async function load() {
  try {
    const response = await fetch("/api/v2/routing", { cache: "no-store" });
    if (response.ok) {
      state.apiMode = "v2";
      await applyV2Payload(await response.json());
      return;
    }
  } catch {
    // Fallback to v1 bootstrap only if v2 endpoint is unavailable.
  }
  state.apiMode = "v1";
  const response = await fetch("/api/v1/bootstrap", { cache: "no-store" });
  if (!response.ok) throw new Error("无法读取配置台状态");
  const payload = await response.json();
  state.csrf = payload.csrf_token;
  state.providers = payload.catalog.providers;
  state.profiles = payload.profiles;
  if (state.providers.length) selectProvider(state.providers[0].provider_id);
  renderProfiles();
}

async function applyHostPreset() {
  const preset = byId("host-agent-preset").value;
  if (!preset || state.apiMode !== "v2") return;
  try {
    const response = await fetch("/api/v2/routing/host-preset", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-MPG-CSRF": state.csrf },
      body: JSON.stringify({ host_agent_preset: preset, preserve_online_bindings: true }),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || "切换宿主预设失败");
    await applyV2Payload(payload);
    toast(`已切换宿主预设：${preset}`, "success");
  } catch (error) {
    toast(error.message || "切换宿主预设失败", "error");
  }
}

async function bindSlotMode(capability, mode) {
  if (state.apiMode !== "v2") return;
  try {
    const response = await fetch("/api/v2/routing/bind", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-MPG-CSRF": state.csrf },
      body: JSON.stringify({ capability, mode }),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || "更新能力路由失败");
    await applyV2Payload(payload);
    toast(`${CAPABILITY_LABELS[capability] || capability} 已设为：${MODE_LABELS[mode]}`, "success");
  } catch (error) {
    toast(error.message || "更新能力路由失败", "error");
  }
}

async function saveProfile(event) {
  event.preventDefault();
  const provider = selectedProvider();
  if (!provider) return toast("请先选择供应商", "error");
  if (provider.onboarding_status !== "ready") return toast("该供应商仍需受审核的本机配置模板", "error");
  const apiKey = byId("api-key").value;
  const canReuse = state.apiMode === "v2" && provider.credential_ready;
  if (!apiKey.trim() && !canReuse) return toast("请填写 API Key", "error");
  const presetId = byId("model-preset").value;
  const model = provider.models.find((item) => item.preset_id === presetId);
  const autoBind = byId("auto-bind-slots")?.checked && state.apiMode === "v2";
  const missingSet = new Set(state.routing?.missing_slots || []);
  let bindCapabilities = [];
  if (autoBind && model) {
    const missingHits = model.capabilities.filter((cap) => missingSet.has(cap));
    bindCapabilities = missingHits.length ? missingHits : [...model.capabilities];
  }

  const submit = byId("save-profile");
  submit.disabled = true;
  submit.textContent = "保存中";
  try {
    const endpoint = state.apiMode === "v2" ? "/api/v2/profiles" : "/api/v1/profiles";
    const body = {
      provider_id: provider.provider_id,
      preset_id: presetId,
      profile_id: byId("profile-id").value.trim() || undefined,
      provider_fields: Object.fromEntries(
        [...document.querySelectorAll("[data-provider-field]")]
          .map((input) => [input.dataset.providerField, input.value.trim()])
          .filter(([, value]) => value),
      ),
    };
    if (apiKey.trim()) body.api_key = apiKey;
    if (state.apiMode === "v2") {
      body.reuse_existing_secret = true;
      body.bind_capabilities = bindCapabilities;
    }

    const response = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-MPG-CSRF": state.csrf },
      body: JSON.stringify(body),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || "保存失败");
    byId("api-key").value = "";
    await load();
    const reused = payload.key_reused ? "（已复用已有 Key）" : "";
    const bound = (payload.bound_capabilities || []).length
      ? `，已绑定：${payload.bound_capabilities.join(" / ")}`
      : "";
    toast(`配置已保存${reused}${bound}，尚未执行模型调用`, "success");
  } catch (error) {
    toast(error.message || "保存失败", "error");
  } finally {
    submit.disabled = false;
    submit.textContent = "安全保存";
  }
}

async function runMockSmoke() {
  const button = byId("mock-smoke");
  button.disabled = true;
  button.textContent = "自检中";
  try {
    const endpoint = state.apiMode === "v2" ? "/api/v2/mock-smoke" : "/api/v1/mock-smoke";
    const capability = byId("capability-filter").value || "text";
    const response = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-MPG-CSRF": state.csrf },
      body: JSON.stringify({ capability, mode: "online_api" }),
    });
    const payload = await response.json();
    if (!response.ok || !payload.ok) throw new Error("本地自检未通过");
    toast(`本地回环自检通过（${capability}），未访问外部 Provider`, "success");
  } catch (error) {
    toast(error.message || "本地自检未通过", "error");
  } finally {
    button.disabled = false;
    button.textContent = "运行本地自检";
  }
}

byId("provider-search").addEventListener("input", (event) => renderProviders(event.target.value));
byId("capability-filter").addEventListener("change", () => renderProviders(byId("provider-search").value));
byId("model-preset").addEventListener("change", updateCapabilities);
byId("setup-form").addEventListener("submit", saveProfile);
byId("mock-smoke").addEventListener("click", runMockSmoke);
byId("apply-host-preset").addEventListener("click", applyHostPreset);
byId("toggle-key").addEventListener("click", () => {
  const input = byId("api-key");
  input.type = input.type === "password" ? "text" : "password";
  byId("toggle-key").textContent = input.type === "password" ? "显示" : "隐藏";
});

load().catch((error) => toast(error.message, "error"));
