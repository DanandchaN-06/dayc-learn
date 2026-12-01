import { api, dateTime, heading, icon, main, safe } from "./ui.js";

const sample = "用「Work 练习簿」Skill，把这份笔记整理成一个题组：先告诉我题组名称和题型分布，确认后导入。";

export function showSettings(settings) {
  const options = Object.entries(settings.providers).map(([id, preset]) =>
    '<option value="' + safe(id) + '">' + safe(preset.name) + '</option>').join("");
  main.innerHTML = heading("设置", "AI 设置保存在当前 Work 账号，可在其他设备上继续使用。") +
    '<section class="surface settings-card"><header><span class="group-icon mint">' + icon("spark") +
    '</span><div><h2>AI 答疑</h2><p>当前题目和对话会发给你配置的服务商。</p></div></header>' +
    '<form id="ai-settings"><label class="field">服务商<select name="provider">' + options +
    '</select><small class="field-note preset-url"></small></label>' +
    '<label class="field custom-endpoint" hidden>API 地址<input type="url" name="baseUrl" maxlength="512" ' +
    'placeholder="https://api.example.com/v1" spellcheck="false" autocomplete="off">' +
    '<small class="field-note">填写公网 HTTPS Base URL 或完整的 /chat/completions 地址。</small></label>' +
    '<label class="field">模型 ID<input name="model" maxlength="180" spellcheck="false" autocomplete="off"></label>' +
    '<label class="field">API Key<input type="password" name="apiKey" maxlength="512" autocomplete="new-password">' +
    '<small class="field-note key-note"></small></label><p class="inline-status" role="status"></p>' +
    '<div class="button-row"><button type="submit" class="btn primary">保存设置</button>' +
    (settings.hasKey ? '<button type="button" class="btn test-ai">测试连接</button>' +
      '<button type="button" class="btn remove-key">移除 API Key</button>' : '') +
    '</div></form></section>';
  const form = main.querySelector("form");
  const { provider, baseUrl, model, apiKey } = form.elements;
  const status = form.querySelector("p[role=status]");
  const submit = form.querySelector("button[type=submit]");
  const test = form.querySelector(".test-ai");
  const remove = form.querySelector(".remove-key");
  provider.value = settings.provider;
  baseUrl.value = settings.baseUrl || "";
  model.value = settings.model;
  let busy = false;

  function sameDestination() {
    if (provider.value !== settings.provider) return false;
    if (provider.value !== "custom") return true;
    try {
      const url = new URL(baseUrl.value.trim());
      const path = url.pathname.replace(/\/+$/, "").replace(/\/chat\/completions$/, "");
      return url.origin + path === settings.baseUrl;
    } catch {
      return false;
    }
  }

  function sync() {
    const preset = settings.providers[provider.value];
    const custom = provider.value === "custom";
    const keepKey = settings.hasKey && sameDestination();
    const currentModel = model.value.trim() || preset.model;
    form.querySelector(".preset-url").textContent = preset.baseUrl;
    form.querySelector(".custom-endpoint").hidden = !custom;
    baseUrl.required = custom;
    model.placeholder = preset.model || "输入服务商提供的模型 ID";
    model.required = !preset.model;
    form.querySelector(".key-note").textContent = keepKey ?
      "密钥已保存。留空会保留当前密钥。" : "请输入此服务商或地址对应的 API Key。";
    apiKey.required = !keepKey;
    for (const field of [provider, baseUrl, model, apiKey, submit]) field.disabled = busy;
    if (test) test.disabled = busy || !keepKey || currentModel !== settings.model || Boolean(apiKey.value.trim());
    if (remove) remove.disabled = busy;
  }

  provider.onchange = () => {
    baseUrl.value = provider.value === settings.provider ? settings.baseUrl : "";
    model.value = provider.value === settings.provider ? settings.model : "";
    apiKey.value = "";
    sync();
  };
  for (const field of [baseUrl, model, apiKey]) field.oninput = sync;
  form.onsubmit = async (event) => {
    event.preventDefault();
    busy = true;
    sync();
    status.textContent = "正在保存…";
    try {
      const result = await api("settings/ai", "PUT", {
        provider: provider.value, baseUrl: baseUrl.value.trim(), model: model.value.trim(), apiKey: apiKey.value.trim(),
      });
      if (!form.isConnected) return;
      showSettings({ ...settings, ...result });
      main.querySelector("p[role=status]").textContent = "AI 设置已保存。";
      main.querySelector("button[type=submit]").focus();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy = false;
      sync();
    }
  };
  if (test) test.onclick = async () => {
    busy = true;
    sync();
    status.textContent = "正在用已保存的配置测试连接…";
    try {
      await api("settings/ai/test", "POST", {});
      status.textContent = "连接成功，模型已响应测试请求。";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy = false;
      sync();
    }
  };
  if (remove) remove.onclick = async () => {
    if (!window.confirm("移除已保存的 API Key？")) return;
    busy = true;
    sync();
    status.textContent = "正在移除…";
    try {
      await api("settings/ai", "DELETE", {});
      if (!form.isConnected) return;
      showSettings({ ...settings, hasKey: false, provider: "deepseek", baseUrl: "", model: "" });
      main.querySelector("p[role=status]").textContent = "API Key 已移除。";
      main.querySelector("button[type=submit]").focus();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy = false;
      sync();
    }
  };
  sync();
}

export function showAgent(settings) {
  main.innerHTML = heading("Agent 管理", "让 Agent 建题组、批量导入题目、调整题组资料和查看练习统计。") +
    '<div class="agent-grid"><section class="surface settings-card"><header><span class="group-icon mint">' + icon("agent") +
    '</span><div><h2>Work 练习簿 Skill</h2><p>下载 SKILL.md，安装到使用的 Agent。然后让它根据学习材料出题。</p></div></header>' +
    '<a class="btn primary" href="./skill/SKILL.md" download>' + icon("download") + '下载 Skill</a>' +
    '<div class="sample"><p>' + safe(sample) + '</p><button class="btn copy-prompt" type="button">复制示例</button></div>' +
    '<p class="inline-status prompt-status" role="status"></p></section><section class="surface settings-card">' +
    '<header><div><h2>Agent 令牌</h2><p>令牌能管理当前账号的题组并读取练习统计。只提供给你信任的 Agent。</p></div></header>' +
    '<p id="token-status"></p><div class="button-row"><button type="button" class="btn primary" id="generate"></button>' +
    '<button type="button" class="btn" id="revoke">撤销令牌</button></div><div id="token-output" hidden>' +
    '<label class="field">当前令牌<input type="text" autocomplete="off" spellcheck="false" readonly></label>' +
    '<button type="button" class="btn copy-token">复制令牌</button></div><p class="inline-status token-notice" role="status"></p>' +
    '</section></div>';
  const status = main.querySelector("#token-status");
  const generate = main.querySelector("#generate");
  const revoke = main.querySelector("#revoke");
  const output = main.querySelector("#token-output");
  const token = output.querySelector("input");
  const notice = main.querySelector(".token-notice");
  let active = settings.tokenCreated;
  function displayToken(data) {
    active = data.created;
    token.value = data.token || "";
    output.hidden = !data.token;
    refresh();
  }

  function refresh() {
    status.textContent = active ? "当前令牌创建于 " + dateTime(active) : "尚未创建令牌";
    generate.textContent = active ? "更换令牌" : "创建令牌";
    revoke.hidden = !active;
  }
  async function copy(value, target, success) {
    try {
      await navigator.clipboard.writeText(value);
      target.textContent = success;
    } catch {
      target.textContent = "复制失败，请选中文本后手动复制。";
      if (target === notice) token.select();
    }
  }
  main.querySelector(".copy-prompt").onclick = () =>
    copy(sample, main.querySelector(".prompt-status"), "示例已复制。");
  output.querySelector("button").onclick = () => copy(token.value, notice, "令牌已复制。");
  generate.onclick = async () => {
    if (active && !window.confirm("更换后，旧令牌会立即失效。继续更换？")) return;
    generate.disabled = revoke.disabled = true;
    try {
      const data = await api("settings/agent-token", "POST", {});
      displayToken(data);
      notice.textContent = "新令牌已创建。";
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      generate.disabled = revoke.disabled = false;
    }
  };
  revoke.onclick = async () => {
    if (!window.confirm("撤销后，使用当前令牌的 Agent 将失去访问权限。继续撤销？")) return;
    generate.disabled = revoke.disabled = true;
    try {
      await api("settings/agent-token", "DELETE", {});
      displayToken({ token: null, created: null });
      notice.textContent = "令牌已撤销。";
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      generate.disabled = revoke.disabled = false;
    }
  };
  refresh();
  generate.disabled = revoke.disabled = true;
  api("settings/agent-token")
    .then(data => {
      displayToken(data);
      if (data.created && !data.token) notice.textContent = "旧令牌仍可使用。更换后可以随时查看新令牌。";
    })
    .catch(error => { notice.textContent = error.message; })
    .finally(() => { generate.disabled = revoke.disabled = false; });
}
