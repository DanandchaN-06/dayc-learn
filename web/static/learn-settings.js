/* 精通设置：账号内的讲解偏好与 AI 模型。 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const { api, streamPost, toast } = window.LearnCore;
  const fields = new Map();
  const preview = $("prompt-preview");
  const savePrompts = $("save-prompts");
  const generate = $("generate-prompts");
  let ai = null;
  let busy = false;

  function showSection() {
    const selected = location.hash === "#ai-model" ? "ai-model" : "prompts";
    for (const link of document.querySelectorAll("[data-section]")) {
      const active = link.dataset.section === selected;
      $(link.dataset.section).hidden = !active;
      if (active) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
  }

  const back = new URL(location.href).searchParams.get("back");
  if (back) {
    try {
      const target = new URL(back, location.origin);
      if (target.origin === location.origin && ["/learn", "/learn/"].includes(target.pathname)) {
        $("settings-back").href = target.pathname + target.search + target.hash;
      }
    } catch (_) {
      // Use the return link's built-in destination if the URL is malformed.
    }
  }
  showSection();
  window.addEventListener("hashchange", showSection);

  function hasChanges() {
    return [...fields.values()].some((field) => field.input.value.trim() !== field.saved);
  }

  function syncPromptButtons() {
    savePrompts.disabled = busy || !hasChanges();
    $("reset-all-prompts").disabled = busy || ![...fields.values()].some((f) => f.input.value.trim() !== f.default);
    for (const field of fields.values()) {
      const value = field.input.value.trim();
      field.input.readOnly = busy;
      field.reset.disabled = busy || value === field.default;
      field.state.textContent = value !== field.saved ? "待保存" : value === field.default ? "默认" : "已自定义";
    }
  }

  function addRule(rule, maxLength) {
    const details = document.createElement("details");
    details.className = "settings-rule";
    const summary = document.createElement("summary");
    const title = document.createElement("span");
    title.textContent = rule.label;
    const state = document.createElement("span");
    state.className = "settings-rule-state";
    summary.append(title, state);

    const body = document.createElement("div");
    body.className = "settings-rule-body";
    const input = document.createElement("textarea");
    input.value = rule.value;
    input.rows = 4;
    input.maxLength = maxLength;
    input.required = true;
    input.setAttribute("aria-label", rule.label);
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "btn";
    reset.textContent = "恢复默认";

    fields.set(rule.key, { ...rule, saved: rule.value, input, reset, state, details });
    reset.onclick = () => {
      input.value = rule.default;
      syncPromptButtons();
    };
    input.oninput = syncPromptButtons;
    body.append(input, reset);
    details.append(summary, body);
    $("prompt-rules").append(details);
  }

  $("reset-all-prompts").onclick = () => {
    for (const f of fields.values()) f.input.value = f.default;
    $("prompt-save-status").textContent = "已恢复为默认草稿，保存后生效。";
    syncPromptButtons();
  };

  $("prompt-settings-form").onsubmit = async (event) => {
    event.preventDefault();
    const changes = {};
    for (const [key, field] of fields) {
      const value = field.input.value.trim();
      if (!value) {
        field.details.open = true;
        field.input.focus();
        $("prompt-save-status").textContent = "请填写提示词，或恢复默认。";
        return;
      }
      if (value !== field.saved) changes[key] = value === field.default ? null : value;
    }
    if (!Object.keys(changes).length) return;

    busy = true;
    syncPromptButtons();
    $("prompt-save-status").textContent = "正在保存…";
    try {
      const config = await api("/api/settings/prompts", { method: "PATCH", body: { changes } });
      for (const rule of [...config.rules, { ...config.optimizer, key: "optimizer" }]) {
        const field = fields.get(rule.key);
        field.saved = rule.value;
        field.input.value = rule.value;
      }
      $("prompt-save-status").textContent = "已保存。";
    } catch (error) {
      $("prompt-save-status").textContent = error.message;
    } finally {
      busy = false;
      syncPromptButtons();
    }
  };

  function renderPreview(result) {
    preview.replaceChildren();
    preview.hidden = false;
    const heading = document.createElement("h3");
    heading.textContent = "建议稿";
    const scope = document.createElement("p");
    scope.className = "muted";
    scope.textContent = `${result.range.startDate} 至 ${result.range.endDate} · 参考 ${result.evidenceCount} 条回复`;
    preview.append(heading, scope);

    const proposals = Object.entries(result.changes || {}).filter(([key]) => fields.has(key));
    if (!proposals.length) {
      const message = document.createElement("p");
      message.textContent = "这次没有找到有依据的改动建议。";
      preview.append(message);
    }
    for (const [key, proposal] of proposals) {
      const field = fields.get(key);
      const article = document.createElement("article");
      article.className = "settings-proposal";
      const title = document.createElement("h4");
      title.textContent = field.label;
      const text = document.createElement("p");
      text.textContent = proposal.text;
      const reason = document.createElement("p");
      reason.className = "muted";
      reason.textContent = proposal.reason;
      const adopt = document.createElement("button");
      adopt.type = "button";
      adopt.className = "btn";
      adopt.textContent = "填入我的提示词";
      adopt.onclick = () => {
        if (busy) return;
        field.input.value = proposal.text;
        field.details.open = true;
        adopt.textContent = "已填入";
        adopt.disabled = true;
        $("prompt-save-status").textContent = "草稿已填入，保存提示词后生效。";
        syncPromptButtons();
        toast("已填入草稿，可以继续修改。");
      };
      article.append(title, text, reason, adopt);
      preview.append(article);
    }
  }

  $("prompt-optimizer-form").onsubmit = async (event) => {
    event.preventDefault();
    if (generate.disabled) return;
    generate.disabled = true;
    const status = $("optimizer-status");
    status.textContent = "正在读取选定范围的学习记录…";
    try {
      const result = await streamPost("/api/settings/prompts/optimize", {
        days: Number($("prompt-days").value),
        instruction: $("optimizer-instruction").value,
      }, (progress) => {
        if (progress.phase === "writing") status.textContent = "正在整理建议稿…";
      });
      renderPreview(result);
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      generate.disabled = false;
    }
  };

  const modelFields = {
    provider: "ai-provider",
    baseUrl: "ai-base-url",
    apiKey: "ai-api-key",
    chatModel: "ai-chat-model",
    visionModel: "ai-vision-model",
    visionBaseUrl: "ai-vision-base-url",
    visionApiKey: "ai-vision-api-key",
  };

  function toggleVisionFields() {
    $("ai-vision-fields").hidden = !$("ai-vision-separate").checked;
  }

  function fillModel() {
    for (const [key, id] of Object.entries(modelFields)) {
      $(id).value = key === "provider" ? ai.provider || "deepseek" : ai[key] || "";
    }
    $("ai-vision-separate").checked = Boolean(ai.visionBaseUrl || ai.visionApiKeyHint);
    $("ai-key-hint").textContent = ai.apiKeyHint ? `（已存：${ai.apiKeyHint}）` : "";
    $("ai-vision-key-hint").textContent = ai.visionApiKeyHint ? `（已存：${ai.visionApiKeyHint}）` : "";
    $("ai-inherit-banner").hidden = ai.inheritedFrom !== "practice";
    $("ai-inherit-banner").textContent = "当前沿用练习簿的 AI 配置。可以在这里单独保存精通使用的模型。";
    $("model-status").textContent = ai.configured ? `当前使用 ${ai.chatModel || "已配置模型"}` : "尚未配置 AI 模型";
    const count = ai.usage || {};
    $("ai-usage-line").textContent = `累计调用 ${count.calls || 0} 次，其中视觉调用 ${count.visionCalls || 0} 次。`;
    toggleVisionFields();
  }

  async function updateModel(vision) {
    const status = $(vision === true ? "ai-vision-test-msg" : "ai-test-msg");
    if (!$("form-ai-settings").reportValidity()) return;
    if (vision === true && !$("ai-vision-model").value.trim()) {
      status.textContent = "请先填写视觉模型名称。";
      return;
    }
    const buttons = ["btn-save-ai", "btn-test-ai", "btn-test-vision"].map($);
    buttons.forEach((button) => { button.disabled = true; });
    status.textContent = vision === undefined ? "正在保存…" : "正在保存并测试…";
    try {
      const settings = Object.fromEntries(Object.entries(modelFields).map(([key, id]) => [key, $(id).value]));
      settings.visionSeparate = $("ai-vision-separate").checked;
      ai = await api("/api/settings", { method: "PUT", body: settings });
      fillModel();
      if (vision === undefined) {
        status.textContent = "模型设置已保存。";
        return;
      }
      const ping = await api("/api/settings/test" + (vision ? "?vision=1" : ""), { method: "POST" });
      status.textContent = `连通正常（${ping.latencyMs} ms）`;
      if (vision && ping.visionModel) status.textContent += ` · ${ping.visionModel}`;
      if (!vision && ping.reasoningModel) status.textContent += " · 推理模型可能需要较长时间";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      buttons.forEach((button) => { button.disabled = false; });
    }
  }

  $("ai-provider").onchange = () => {
    const preset = ai?.providers?.[$("ai-provider").value];
    if (!preset) return;
    $("ai-base-url").value = preset.baseUrl || "";
    if (preset.chatModel) $("ai-chat-model").value = preset.chatModel;
    $("ai-vision-model").value = preset.visionModel || "";
  };
  $("ai-vision-separate").onchange = toggleVisionFields;
  $("btn-test-ai").onclick = () => updateModel(false);
  $("btn-test-vision").onclick = () => updateModel(true);
  $("form-ai-settings").onsubmit = (event) => {
    event.preventDefault();
    updateModel();
  };
  $("btn-gen-agent-token").onclick = async () => {
    try {
      const token = await api("/api/settings/token", { method: "POST" });
      $("agent-token-display").textContent = token.token;
      toast("已生成新令牌");
    } catch (error) {
      toast(error.message);
    }
  };
  $("agent-token-display").onclick = async () => {
    const token = $("agent-token-display").textContent;
    if (token === "尚未生成跨站令牌") return;
    try {
      await navigator.clipboard.writeText(token);
      toast("已复制令牌");
    } catch (error) {
      toast(error.message);
    }
  };

  window.addEventListener("beforeunload", (event) => {
    if (!hasChanges()) return;
    event.preventDefault();
    event.returnValue = "";
  });

  api("/api/settings/prompts").then((config) => {
    for (const rule of config.rules) addRule(rule, config.maxLength);
    addRule({ ...config.optimizer, key: "optimizer", label: "根据记录生成草稿的方法" }, config.maxLength);
    syncPromptButtons();
    generate.disabled = false;
  }).catch((error) => { $("prompt-save-status").textContent = error.message; });
  api("/api/settings").then((settings) => {
    ai = settings;
    fillModel();
  }).catch((error) => { $("ai-test-msg").textContent = error.message; });
  $("ai-model").querySelector("details").addEventListener("toggle", (event) => {
    if (!event.currentTarget.open) return;
    api("/api/settings/token").then((token) => {
      $("agent-token-display").textContent = token.token || "尚未生成跨站令牌";
    }).catch((error) => { $("ai-test-msg").textContent = error.message; });
  });
})();
