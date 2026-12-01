(function () {
  "use strict";

  const { api, uploadForm, esc, toast } = window.LearnCore;
  const $ = (id) => document.getElementById(id);
  const resultDialog = $("learn-result-dialog");
  const recordDialog = $("learn-record-dialog");
  const resultContent = $("learn-result-content");
  const speechClass = window.SpeechRecognition || window.webkitSpeechRecognition;
  let resultsView;
  let recordsView;
  let speech;

  function status(id, message = "") {
    const target = $(id);
    target.textContent = message;
    target.hidden = !message;
  }

  function taskPath(taskId) {
    return `/api/tasks/${encodeURIComponent(taskId)}`;
  }

  function scopePath(view) {
    return `${taskPath(view.task.id)}/results/${encodeURIComponent(view.scope)}`;
  }

  function resultText(result) {
    return [result.body, ...(result.notes || []).map((note) => note.text),
      ...(result.attachments || []).map((file) => file.confirmedText)].filter(Boolean).join("\n\n");
  }

  function activeResult(view, scope, revision) {
    return resultDialog.open && resultsView === view && view.scope === scope &&
      (revision === undefined || view.items.get(scope)?.revision === revision);
  }

  async function openResults(task, scope = task.mode, title = "") {
    const view = { task, scope: scope || task.mode, title, items: new Map() };
    resultsView = view;
    resultContent.replaceChildren();
    status("learn-result-status", "正在加载学习成果…");
    if (!resultDialog.open) resultDialog.showModal();
    try {
      const data = await api(`${taskPath(task.id)}/results`);
      if (!activeResult(view, view.scope)) return;
      view.items = new Map(data.results.map((item) => [item.scope, item]));
      if (!view.items.has(view.scope) && view.scope !== task.mode &&
          !task.nodes?.some((node) => task.mode === "chapter" && `node:${node.id}` === view.scope)) view.scope = task.mode;
      status("learn-result-status");
      renderResult(view);
    } catch (error) {
      if (resultsView === view) status("learn-result-status", error.message);
    }
  }

  function fileFields(view, file) {
    const href = `/learn${scopePath(view)}/files/${encodeURIComponent(file.id)}`;
    return `<div class="learn-record-item" data-result-file="${esc(file.id)}">
      <div class="learn-record-actions">
        <a href="${esc(href)}">${esc(file.name)}（下载原件）</a>
        ${[".pdf", ".jpg", ".png", ".webp", ".gif"].includes(file.type)
          ? `<a href="${esc(href)}?inline=1" target="_blank" rel="noopener">查看原件</a>` : ""}
        <button type="button" class="link-btn" data-remove-result-item>移除</button>
      </div>
      <div class="learn-record-actions">
        ${file.pageCount > 1 ? `<label>页码 <input type="number" min="1" max="${file.pageCount}" value="1" style="width:5em"></label>` : ""}
        <button type="button" class="btn" data-extract-result-file>提取文字</button>
        <small class="muted" data-extract-status role="status">${file.confirmedText ? "已保存转写" : "待确认转写"}</small>
      </div>
      <label class="field"><span>转写文字（核对后保存）</span><textarea maxlength="12000" rows="3">${esc(file.confirmedText)}</textarea></label>
    </div>`;
  }

  function noteFields(note) {
    return `<div class="learn-record-item" data-result-note="${esc(note.id)}">
      <div class="learn-record-actions"><strong>${esc(note.title)}</strong>
        <button type="button" class="link-btn" data-remove-result-item>移除</button></div>
      ${note.sourceLabel ? `<small class="muted">${esc(note.sourceLabel)}</small>` : ""}
      <label class="field"><span>保存的便签选段</span><textarea maxlength="12000" rows="3">${esc(note.text)}</textarea></label>
    </div>`;
  }

  function renderResult(view) {
    const current = view.items.get(view.scope);
    const mode = view.task.mode;
    const modeLabel = mode === "point" ? "单点成果" : "本章成果";
    const title = view.scope.startsWith("node:")
      ? (current?.title || view.title || "小问成果") : (view.scope === mode ? modeLabel : current?.title);
    const visible = [...view.items.values()].filter((item) =>
      item.scope !== view.scope && (resultText(item) || item.attachments.length));
    const compose = view.scope !== "chapter" ? [] : visible.filter((item) =>
      item.scope.startsWith("node:") && resultText(item));
    $("learn-result-heading").textContent = title || "学习成果";
    resultContent.innerHTML = `
      <div class="learn-record-actions" role="group" aria-label="回看已保存成果">
        ${view.scope !== mode ? `<button type="button" class="btn" data-result-scope="${mode}">${modeLabel}</button>` : ""}
        ${visible.filter((item) => item.scope !== mode).map((item) =>
          `<button type="button" class="btn" data-result-scope="${esc(item.scope)}">${esc(item.title)}</button>`).join("")}
      </div>
      <form id="learn-result-form" class="learn-result-form">
        <fieldset>
          <label class="field"><span>我的理解、步骤或疑问</span>
            <textarea id="learn-result-body" rows="5" maxlength="20000">${esc(current?.body || "")}</textarea></label>
          ${speechClass ? '<button type="button" class="btn" id="learn-result-dictate">语音转文字</button>' : ""}
          ${compose.length ? `<details class="learn-record-item"><summary>合入已保存的小问成果</summary>
            ${compose.map((item) => `<label><input type="checkbox" value="${esc(item.scope)}" data-merge-result> ${esc(item.title)}</label>`).join("")}
            <button type="button" class="btn" id="learn-result-merge">加入草稿</button></details>` : ""}
          <label class="field"><span>附件</span>
            <input type="file" id="learn-result-uploads" multiple accept="image/jpeg,image/png,image/webp,image/gif,.pdf,.docx,.md,.txt">
          </label>
          <div class="learn-record-list">${(current?.attachments || []).map((file) => fileFields(view, file)).join("")}</div>
          <details class="learn-record-item">
            <summary>选入笔记便签</summary>
            <div class="learn-record-actions">
              <input id="learn-result-note-search-input" type="search" aria-label="搜索便签" placeholder="搜索便签" maxlength="100">
              <button type="button" class="btn" id="learn-result-note-search">搜索便签</button>
            </div>
            <div id="learn-result-note-options"></div>
          </details>
          <div id="learn-result-notes" class="learn-record-list">${(current?.notes || []).map(noteFields).join("")}</div>
          <div class="learn-record-actions">
            <button type="submit" class="btn primary" value="save">保存</button>
            <button type="submit" class="btn" value="feedback">保存并获取 AI 建议</button>
            ${current ? '<button type="button" class="btn" id="learn-result-get-feedback">获取本版建议</button>' : ""}
            ${current && (resultText(current) || current.attachments.length) ?
              '<button type="button" class="link-btn" id="learn-result-withdraw">撤回成果</button>' : ""}
          </div>
        </fieldset>
      </form>
      <div id="learn-result-feedback" aria-live="polite"></div>`;
    renderFeedback(current?.feedback, "", current?.previousFeedback);
  }

  function renderFeedback(items, message = "", previous) {
    const target = $("learn-result-feedback");
    if (!target) return;
    target.innerHTML = `${message ? `<p>${esc(message)}</p>` : ""}
      ${items?.length ? `<h4>本版成果建议</h4><div class="learn-record-list">${items.map((item, index) =>
        `<div class="learn-record-item"><strong>${esc(item.advice)}</strong>
          ${item.reason ? `<span>${esc(item.reason)}</span>` : ""}
          ${item.evidence ? `<small class="muted">${esc(item.evidence)}</small>` : ""}
          <button type="button" class="btn" data-add-advice="${index}">加入草稿</button></div>`).join("")}</div>` :
        Array.isArray(items) ? "<p>本版没有额外建议。</p>" : ""}
      ${previous?.items?.length ? `<details class="learn-record-item">
        <summary>旧建议 · 第 ${previous.revision} 版</summary>
        <ul>${previous.items.map((item) => `<li>${esc(item.advice)}</li>`).join("")}</ul>
      </details>` : ""}`;
  }

  function appendDraft(text) {
    const body = $("learn-result-body");
    const next = [body.value.trim(), text].filter(Boolean).join("\n\n");
    if (next.length > body.maxLength) {
      status("learn-result-status", "合入后超过正文长度上限。请精简现有草稿后再试。");
      return;
    }
    body.value = next;
    body.focus();
  }

  async function feedback(view) {
    const item = view.items.get(view.scope);
    const scope = view.scope;
    const revision = item.revision;
    if (!activeResult(view, scope, revision)) return;
    const button = $("learn-result-get-feedback");
    button.disabled = true;
    renderFeedback(null, "正在准备本版成果建议…", item.previousFeedback);
    try {
      const data = await api(`${scopePath(view)}/feedback/${revision}`, { method: "POST" });
      if (view.items.get(scope)?.revision === revision) view.items.set(scope, data.result);
      if (activeResult(view, scope, revision)) renderFeedback(data.result.feedback);
    } catch (error) {
      if (activeResult(view, scope, revision)) renderFeedback(null, `成果已保存。建议获取失败：${error.message}`, item.previousFeedback);
    } finally {
      button.disabled = false;
    }
  }

  async function save(view, form, withFeedback, withdraw = false) {
    const scope = view.scope;
    const fieldset = form.querySelector("fieldset");
    if (fieldset.disabled) return;
    const attachments = [...form.querySelectorAll("[data-result-file]")].map((row) => ({
      id: row.dataset.resultFile, confirmedText: row.querySelector("textarea").value,
    }));
    const notes = [...form.querySelectorAll("[data-result-note]")].map((row) => ({
      id: row.dataset.resultNote, text: row.querySelector("textarea").value,
    }));
    const data = new FormData();
    data.append("data", JSON.stringify({
      expectedRevision: view.items.get(scope)?.revision || 0, withdraw,
      body: withdraw ? "" : $("learn-result-body").value,
      attachments: withdraw ? [] : attachments, notes: withdraw ? [] : notes,
    }));
    if (!withdraw) {
      for (const file of $("learn-result-uploads").files) data.append("files", file, file.name);
    }
    fieldset.disabled = true;
    status("learn-result-status", "正在保存成果…");
    try {
      const saved = await uploadForm(scopePath(view), data, "PUT");
      view.items.set(scope, saved.result);
      if (activeResult(view, scope)) {
        renderResult(view);
        status("learn-result-status", withdraw ? "已撤回成果。此记录仍可作为学习主题。" : "成果已保存。");
        if (withFeedback) void feedback(view);
      }
    } catch (error) {
      if (activeResult(view, scope)) status("learn-result-status", error.message);
    } finally {
      fieldset.disabled = false;
    }
  }

  async function extract(view, button) {
    const row = button.closest("[data-result-file]");
    const page = row.querySelector("input[type=number]")?.value || "1";
    const target = row.querySelector("textarea");
    const hint = row.querySelector("[data-extract-status]");
    button.disabled = true;
    hint.textContent = "正在提取…";
    try {
      const data = await api(`${scopePath(view)}/files/${row.dataset.resultFile}/extract?page=${encodeURIComponent(page)}`, { method: "POST" });
      const text = row.querySelector("input") ? `第 ${data.page} 页\n${data.text}` : data.text;
      const next = [target.value.trim(), text].filter(Boolean).join("\n\n");
      if (next.length > target.maxLength) throw new Error("已超过转写长度上限，请先精简现有文字。");
      target.value = next;
      hint.textContent = "已放入草稿，核对后保存。";
    } catch (error) {
      hint.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  async function findNotes(view, button) {
    const target = $("learn-result-note-options");
    button.disabled = true;
    target.textContent = "正在搜索便签…";
    try {
      const q = $("learn-result-note-search-input").value.trim();
      const {notes} = await api(`/api/notes?q=${encodeURIComponent(q)}&limit=12`);
      target.innerHTML = notes.length ? notes.map((note) =>
        `<details class="learn-record-item">
          <summary>${esc(note.title)}</summary>
          <div class="learn-record-preview">${esc(note.content.slice(0, 12000))}</div>
          <button type="button" class="btn" data-pick-result-note="${esc(note.id)}">选入便签</button>
        </details>`).join("") : "没有匹配的便签。";
      view.noteOptions = new Map(notes.map((note) => [note.id, note]));
    } catch (error) {
      target.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  function dictate(button) {
    if (speech) {
      speech.stop();
      return;
    }
    const body = $("learn-result-body");
    speech = new speechClass();
    speech.lang = "zh-CN";
    speech.onresult = (event) => {
      if (body.isConnected && resultDialog.open) appendDraft(event.results[event.resultIndex][0].transcript);
    };
    speech.onerror = () => status("learn-result-status", "听写未能完成。可以手输或使用系统听写。");
    speech.onend = () => { speech = null; button.textContent = "语音转文字"; };
    try {
      speech.start();
      button.textContent = "停止听写";
    } catch (_error) {
      speech = null;
      status("learn-result-status", "当前无法开始听写。");
    }
  }

  resultDialog.addEventListener("close", () => speech?.abort());
  resultContent.addEventListener("submit", (event) => {
    event.preventDefault();
    void save(resultsView, event.target, event.submitter?.value === "feedback");
  });
  resultContent.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target.id === "learn-result-note-search-input") {
      event.preventDefault();
      $("learn-result-note-search").click();
    }
  });
  resultContent.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button || button.type === "submit") return;
    const view = resultsView;
    if (button.dataset.resultScope) {
      view.scope = button.dataset.resultScope;
      status("learn-result-status");
      renderResult(view);
    } else if (button.hasAttribute("data-remove-result-item")) {
      button.closest(".learn-record-item").remove();
    } else if (button.hasAttribute("data-extract-result-file")) {
      void extract(view, button);
    } else if (button.hasAttribute("data-pick-result-note")) {
      const id = button.dataset.pickResultNote;
      if ([...resultContent.querySelectorAll("[data-result-note]")].some((row) => row.dataset.resultNote === id)) {
        status("learn-result-status", "这条便签已经选入。");
        return;
      }
      if (resultContent.querySelectorAll("[data-result-note]").length >= 8) {
        status("learn-result-status", "一份成果最多选入 8 条便签。");
        return;
      }
      const note = view.noteOptions?.get(id);
      if (note) $("learn-result-notes").insertAdjacentHTML("beforeend", noteFields({ ...note, text: note.content.slice(0, 12000) }));
    } else if (button.hasAttribute("data-add-advice")) {
      const item = view.items.get(view.scope)?.feedback?.[Number(button.dataset.addAdvice)];
      if (item) appendDraft(item.advice);
    } else if (button.id === "learn-result-merge") {
      const selected = [...resultContent.querySelectorAll("[data-merge-result]:checked")];
      if (selected.length) appendDraft(selected.map((box) => {
        const item = view.items.get(box.value);
        return `## ${item.title}\n${resultText(item)}`;
      }).join("\n\n"));
    } else if (button.id === "learn-result-dictate") {
      dictate(button);
    } else if (button.id === "learn-result-get-feedback") {
      void feedback(view);
    } else if (button.id === "learn-result-note-search") {
      void findNotes(view, button);
    } else if (button.id === "learn-result-withdraw" && window.confirm("撤回这份成果？之后引用此记录时将使用其他成果或主题。")) {
      void save(view, $("learn-result-form"), false, true);
    }
  });

  function candidateLabel(record) {
    return `${record.mode === "point" ? "单点" : "章节"} · ${record.hasResult ? "有可引用成果" : "仅提供学习主题"}`;
  }

  function renderRecords(view) {
    const selected = $("learn-record-selection");
    selected.innerHTML = [...view.selected.values()].map((record) =>
      `<div class="learn-record-item">
        <a href="/learn/?task=${encodeURIComponent(record.sourceTaskId)}" target="_blank" rel="noopener">${esc(record.title)}</a>
        <small class="muted">${candidateLabel(record)}</small>
        <div class="learn-record-actions">
          <select aria-label="参考优先级" data-record-priority="${esc(record.sourceTaskId)}">
            <option value="on_demand">按需参考</option>
            <option value="preferred"${record.priority === "preferred" ? " selected" : ""}>优先参考</option>
          </select>
          <button type="button" class="btn" data-remove-record="${esc(record.sourceTaskId)}">移除</button>
        </div>
      </div>`).join("");
    const list = $("learn-record-candidates");
    list.innerHTML = view.candidates.length ? view.candidates.map((record) =>
      `<details class="learn-record-item" data-preview-record="${esc(record.sourceTaskId)}">
        <summary>${esc(record.title)} <small class="muted">${candidateLabel(record)}</small></summary>
        <div class="learn-record-preview"></div>
        <button type="button" class="btn" data-pick-record="${esc(record.sourceTaskId)}"${view.selected.has(record.sourceTaskId) ? " disabled" : ""}>${view.selected.has(record.sourceTaskId) ? "已选入" : "选入"}</button>
      </details>`).join("") : "<p class=\"muted\">没有匹配的学习记录。</p>";
    $("learn-record-more").hidden = !view.hasMore;
  }

  async function findRecords(view, reload) {
    const request = ++view.request;
    if (reload) {
      view.offset = 0;
      view.candidates = [];
    }
    const q = $("learn-record-search").elements[0].value.trim();
    const params = new URLSearchParams({
      q, offset: String(view.offset), taskId: view.task?.id || "", tagIds: (view.tagIds || []).join(","),
    });
    status("learn-record-status", "正在查找学习记录…");
    try {
      const data = await api(`/api/prerequisite-candidates?${params}`);
      if (recordsView !== view || request !== view.request) return;
      view.candidates.push(...data.records);
      view.offset = data.nextOffset;
      view.hasMore = data.hasMore;
      status("learn-record-status");
      renderRecords(view);
    } catch (error) {
      if (recordsView === view && request === view.request) status("learn-record-status", error.message);
    }
  }

  async function openRecords({ task, selected = [], tagIds, onConfirm } = {}) {
    const view = { task, selected: new Map(selected.map((record) => [record.sourceTaskId, { ...record }])),
      tagIds, onConfirm, candidates: [], offset: 0, request: 0 };
    const saveButton = $("learn-record-save");
    recordsView = view;
    $("learn-record-search").reset();
    renderRecords(view);
    saveButton.disabled = Boolean(task);
    recordDialog.showModal();
    try {
      if (task) {
        status("learn-record-status", "正在加载已选记录…");
        const {records} = await api(`${taskPath(task.id)}/prerequisites`);
        if (recordsView !== view || !recordDialog.open) return;
        view.selected = new Map(records.map((record) => [record.sourceTaskId, record]));
        saveButton.disabled = false;
        renderRecords(view);
      }
      await findRecords(view, true);
    } catch (error) {
      if (recordsView === view) status("learn-record-status", error.message);
    }
  }

  $("learn-record-search").addEventListener("submit", (event) => {
    event.preventDefault();
    void findRecords(recordsView, true);
  });
  $("learn-record-more").onclick = () => findRecords(recordsView, false);
  $("learn-record-save").onclick = async (event) => {
    const view = recordsView;
    const button = event.currentTarget;
    const selected = [...view.selected.values()];
    if (view.task) {
      button.disabled = true;
      try {
        await api(`${taskPath(view.task.id)}/prerequisites`, { method: "PUT", body: {
          prerequisites: selected.map(({ sourceTaskId, priority }) => ({ sourceTaskId, priority })),
        } });
        toast("学习记录关联已保存。");
      } catch (error) {
        if (recordsView === view) status("learn-record-status", error.message);
        return;
      } finally {
        if (recordsView === view) button.disabled = false;
      }
    }
    if (recordsView === view) {
      view.onConfirm?.(selected);
      recordDialog.close();
    }
  };
  recordDialog.addEventListener("change", (event) => {
    const id = event.target.dataset.recordPriority;
    if (id && recordsView.selected.has(id)) recordsView.selected.get(id).priority = event.target.value;
  });
  recordDialog.addEventListener("click", (event) => {
    const pick = event.target.dataset.pickRecord;
    const remove = event.target.dataset.removeRecord;
    const view = recordsView;
    if (pick && view.candidates.some((record) => record.sourceTaskId === pick)) {
      if (view.selected.size >= 100) {
        status("learn-record-status", "最多可以关联 100 条学习记录。");
        return;
      }
      view.selected.set(pick, { ...view.candidates.find((record) => record.sourceTaskId === pick), priority: "on_demand" });
      renderRecords(view);
    } else if (remove) {
      view.selected.delete(remove);
      renderRecords(view);
    }
  });
  $("learn-record-candidates").addEventListener("toggle", async (event) => {
    const preview = event.target;
    const id = preview.dataset.previewRecord;
    if (!id || !preview.open || preview.dataset.previewLoaded) return;
    preview.dataset.previewLoaded = "1";
    const body = preview.querySelector(".learn-record-preview");
    body.textContent = "正在加载预览…";
    try {
      const data = await api(`${taskPath(id)}/results`);
      body.textContent = data.results.map((item) => {
        const text = resultText(item);
        return text ? `${item.title}\n${text.slice(0, 480)}` : "";
      }).filter(Boolean).slice(0, 3).join("\n\n") || "暂无已确认的成果文字。";
    } catch (error) {
      body.textContent = error.message;
      delete preview.dataset.previewLoaded;
    }
  }, true);

  for (const button of document.querySelectorAll("[data-record-close]")) {
    button.onclick = () => button.closest("dialog").close();
  }

  function renderReference(message) {
    const record = message.learningRecord;
    if (!record?.taskId) return "";
    const params = new URLSearchParams({task: record.taskId});
    if (record.scope) params.set("result", record.scope);
    return `<a class="learn-record-link" href="/learn/?${esc(params.toString())}" target="_blank" rel="noopener">回看学习记录 · ${esc(record.label || record.title)}</a>`;
  }

  window.LearnRecords = { openResults, openRecords, renderReference };
})();
