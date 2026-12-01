/* 学习足迹、主动复习与独立的学习观察。 */
(function () {
  "use strict";
  const { api, streamPost, renderMarkdown, formatInline, toast, showPendingBubble } = window.LearnCore;
  const $ = (id) => document.getElementById(id);
  const post = (path, body) => api(path, { method: "POST", body });

  function localDate(date) {
    return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
      .map((part, i) => String(part).padStart(i === 0 ? 4 : 2, "0")).join("-");
  }

  function weekScope(today = new Date()) {
    const start = new Date(today);
    start.setDate(start.getDate() - 6);
    return { startDate: localDate(start), endDate: localDate(today), subjects: [] };
  }

  function scopeQuery({ startDate, endDate, subjects }) {
    const query = new URLSearchParams({ startDate, endDate });
    subjects.forEach((subject) => query.append("subject", subject));
    return query.toString();
  }

  function element(tag, className = "", text = "") {
    const el = document.createElement(tag);
    el.className = className;
    el.textContent = text;
    return el;
  }

  function button(text, action, className = "btn") {
    const el = element("button", className, text);
    el.type = "button";
    el.addEventListener("click", action);
    return el;
  }

  function prose(text) {
    const el = element("div", "prose-content");
    el.innerHTML = renderMarkdown(text);
    return el;
  }

  // 标题、一句话总结里也可能带 $...$ 公式，走和正文一致的渲染
  function inlineEl(tag, className, text) {
    const el = element(tag, className);
    el.innerHTML = formatInline(String(text || ""), []);
    return el;
  }

  function bind({ openSource }) {
    const dialog = $("learn-history-dialog");
    const heading = $("learn-history-title");
    const content = $("learn-history-content");
    const form = $("learn-history-scope");
    const from = $("learn-history-from");
    const to = $("learn-history-to");
    const subjectList = $("learn-history-subject-list");
    const applyButton = $("btn-apply-learn-scope");
    const returnBar = $("learn-source-return");
    const statusEl = $("learn-history-status");
    let view;
    let returnToCard;
    let navigating = false;

    function status(text = "") {
      statusEl.textContent = text;
      statusEl.hidden = !text;
    }

    function show(mode, title) {
      view = { mode };
      heading.textContent = title;
      content.replaceChildren();
      status();
      form.hidden = !["footprint", "review", "summary"].includes(mode);
      applyButton.textContent = mode === "summary" ? "生成总结" : "应用范围";
      dialog.classList.toggle("is-summary", mode === "summary");
      if (!dialog.open) dialog.showModal();
      heading.focus();
      dialog.scrollTop = 0;
      return view;
    }

    function sourceKey(source) {
      return JSON.stringify([source.taskId, source.nodeId]);
    }

    function addSources(parent, sources = []) {
      // 出处只给文字链，最多两条，避免一排灰按钮
      const seen = new Set();
      const unique = [];
      for (const source of sources) {
        const key = [source.taskId, source.nodeId, source.threadId, source.messageId, source.blockId].join("|");
        if (seen.has(key)) continue;
        seen.add(key);
        unique.push(source);
      }
      if (!unique.length) return;
      const list = element("div", "learn-src-row");
      for (const source of unique.slice(0, 2)) {
        const trigger = button(source.label || "看原文", () => followSource(source, trigger), "learn-src-link");
        list.append(trigger);
      }
      parent.append(list);
    }

    async function followSource(source, trigger) {
      if (navigating || view.blockClose?.()) return;
      navigating = true;
      trigger.disabled = true;
      const active = view;
      const scroll = dialog.scrollTop;
      try {
        const restoreWorkspace = await openSource(source, () => dialog.open && view === active);
        if (!restoreWorkspace) return;
        const key = sourceKey(source);
        if (active.consulted) {
          active.consulted.add(key);
          active.cards.get(key)?.markConsulted();
        }
        returnToCard = () => {
          restoreWorkspace();
          dialog.showModal();
          trigger.focus({ preventScroll: true });
          dialog.scrollTop = scroll;
        };
        dialog.close();
        returnBar.hidden = false;
        $("btn-return-to-learn-history").focus({ preventScroll: true });
      } catch (err) {
        if (dialog.open && active === view) status(err.message);
      } finally {
        trigger.disabled = false;
        navigating = false;
      }
    }

    function renderSubjects(subjects, selected) {
      subjectList.replaceChildren();
      if (!subjects.length && !selected.length) subjectList.append(element("span", "muted", "暂无分类记录"));
      for (const subject of new Set([...subjects, ...selected])) {
        const label = element("label", "learn-history-subject");
        const checkbox = element("input");
        checkbox.type = "checkbox";
        checkbox.value = subject;
        checkbox.checked = selected.includes(subject);
        label.append(checkbox, document.createTextNode(subject));
        subjectList.append(label);
      }
    }

    // 学习足迹：一条一个知识点，左侧细时间轴，扫一眼就知道这几天学了什么
    function renderTimeline(parent, items) {
      const days = new Map();
      for (const item of items) {
        const day = item.date || "";
        if (!days.has(day)) days.set(day, []);
        days.get(day).push(item);
      }
      for (const [day, dayItems] of [...days].sort(([a], [b]) => String(b).localeCompare(String(a)))) {
        const section = element("section", "foot-day");
        const head = element("div", "foot-day-head");
        head.append(element("span", "foot-day-date", day));
        head.append(element("span", "foot-day-count", `${dayItems.length} 条`));
        section.append(head);
        const list = element("ol", "foot-list");
        for (const item of dayItems) {
          const li = element("li", "foot-item");
          const main = element("div", "foot-item-main");
          main.append(inlineEl("span", "foot-item-title", item.title || "未命名知识点"));
          const meta = [item.subject, item.chapter].filter(Boolean).join(" · ");
          if (meta) main.append(element("span", "foot-item-meta", meta));
          li.append(main);
          const source = { taskId: item.taskId, nodeId: item.nodeId, label: "回到知识点" };
          const link = button("回原文", () => followSource(source, link), "learn-src-link");
          li.append(link);
          list.append(li);
        }
        section.append(list);
        parent.append(section);
      }
    }

    // 学习总结：按分类分卡，知识点一条一行；一句话总结由后端按分类生成
    function renderSummary(panel, result) {
      const subjects = Array.isArray(result.subjects) ? result.subjects : [];
      const range = result.range || {};
      const total = subjects.reduce((sum, s) => sum + (Number(s.pointCount) || 0), 0);
      const openCount = subjects.reduce((sum, s) => sum + (Number(s.openCount) || 0), 0);
      const head = element("div", "sum-head");
      if (range.startDate) {
        head.append(element("span", "sum-range", `${range.startDate} → ${range.endDate} · ${range.days} 天`));
      }
      head.append(element(
        "p", "sum-overview",
        result.overview || "这段时间的记录还不足以概括出一句话，下面只列出学过的知识点。"
      ));
      head.append(element(
        "p", "sum-facts",
        `${subjects.length} 个分类 · ${total} 个知识点${openCount ? ` · ${openCount} 个还没收口` : ""}`
      ));
      panel.append(head);
      if (!subjects.length) {
        panel.append(element("p", "empty", "这个范围里还没有学习记录，换个日期或分类再看看。"));
        return;
      }
      for (const subject of subjects) {
        const card = element("article", "sum-subject");
        const cardHead = element("div", "sum-subject-head");
        cardHead.append(inlineEl("h4", "sum-subject-name", subject.subject || "未分类"));
        const open = Number(subject.openCount) || 0;
        cardHead.append(element(
          "span", "sum-subject-count",
          `${Number(subject.pointCount) || 0} 个知识点${open ? ` · ${open} 个还没收口` : ""}`
        ));
        card.append(cardHead);
        if (subject.focus) card.append(inlineEl("p", "sum-focus", subject.focus));
        const list = element("ol", "sum-points");
        for (const point of subject.points || []) {
          const isOpen = point.status === "open";
          const li = element("li", `sum-point${isOpen ? " is-open" : ""}`);
          const main = element("div", "sum-point-main");
          main.append(inlineEl("span", "sum-point-title", point.title || "未命名知识点"));
          if (point.summary) main.append(inlineEl("span", "sum-point-line", point.summary));
          if (isOpen && point.openNote) main.append(inlineEl("span", "sum-point-note", `还悬着：${point.openNote}`));
          li.append(main);
          if (point.source) {
            const link = button("看原文", () => followSource(point.source, link), "learn-src-link");
            li.append(link);
          }
          list.append(li);
        }
        card.append(list);
        panel.append(card);
      }
    }

    async function loadSummary(panel, scope, active) {
      panel.replaceChildren();
      // 和其他 AI 请求一样：打字点 + 已用时 + 阶段说明，不是一句静态文案
      const bubble = showPendingBubble(panel, "正在按分类整理学习总结");
      try {
        const result = await streamPost("/api/footprint/summary", scope, bubble.update, { idleTimeoutMs: 120000 });
        bubble();
        if (view !== active) return;
        panel.replaceChildren();
        renderSummary(panel, result);
      } catch (err) {
        bubble();
        if (view !== active) return;
        panel.replaceChildren(
          element("p", "", err.message),
          button("重试总结", () => loadSummary(panel, scope, active))
        );
      }
    }

    function renderRecall(parent, item, scope, active, startImmediately) {
      const card = element("article", "learn-history-card");
      const title = element("h5", "", item.title);
      const meta = element("p", "muted", [item.date, item.subject, item.chapter].filter(Boolean).join(" · "));
      const body = element("div", "learn-recall-body");
      const key = sourceKey(item);
      let consulted = active.consulted.has(key);
      let revealed = false;
      let result;
      let outcome = "";
      let assessment;
      let attemptNote;
      function updateAssessment() {
        if (attemptNote) attemptNote.textContent = consulted ? "已查看原文，本次不计为独立回忆。" : "先在心里回想，也可以写下关键词，再揭晓答案。";
        if (!assessment) return;
        assessment.replaceChildren();
        if (consulted) {
          assessment.append(element("p", "muted", "本次为查阅原文后复习，不计为独立回忆。"));
        } else if (revealed) {
          assessment.append(element("p", "", outcome ? `本次独立回忆：${outcome}` : "查看答案前，你想起了多少？"));
          if (!outcome) {
            const options = element("div", "learn-history-actions");
            for (const label of ["想起来了", "只想起一部分", "没想起来"]) {
              options.append(button(label, () => { outcome = label; updateAssessment(); assessment.focus(); }));
            }
            assessment.append(options);
          }
        }
      }
      active.cards.set(key, { markConsulted() { consulted = true; updateAssessment(); } });
      const start = button("开始回想", () => generate(true));
      async function generate(byClick) {
        start.disabled = true;
        message.textContent = "";
        const bubble = showPendingBubble(body, "正在出回想题");
        try {
          result = await streamPost(
            "/api/footprint/review",
            { ...scope, taskId: item.taskId, nodeId: item.nodeId },
            bubble.update,
            { idleTimeoutMs: 120000 }
          );
          bubble();
          if (view !== active) return;
          if (!result.question.trim() || !result.answer.trim()) {
            body.replaceChildren(element("p", "muted", "这条学习记录还不足以生成回想题。"));
            return;
          }
          const question = prose(result.question);
          const answer = element("div", "learn-recall-answer");
          attemptNote = element("p", "muted");
          const label = element("label", "field");
          const draft = element("textarea");
          draft.rows = 2;
          label.append(element("span", "", "我的回想（可选，仅保留在本次复习中）"), draft);
          assessment = element("div");
          assessment.tabIndex = -1;
          assessment.setAttribute("aria-live", "polite");
          const reveal = button("我已回想，揭晓答案", () => {
            revealed = true;
            answer.append(element("h6", "", "参考答案"), prose(result.answer));
            reveal.remove();
            updateAssessment();
            assessment.focus();
          }, "btn primary");
          body.replaceChildren(question, attemptNote, label, reveal, answer, assessment);
          addSources(body, result.sources?.length ? result.sources : [{ taskId: item.taskId, nodeId: item.nodeId, label: "查阅原文" }]);
          updateAssessment();
          if (byClick) draft.focus();
        } catch (err) {
          bubble();
          if (view !== active) return;
          message.textContent = err.message;
          start.textContent = "重试回想题";
          start.disabled = false;
        }
      }
      const message = element("p", "muted");
      message.setAttribute("role", "status");
      body.append(start, message);
      card.append(title, meta, body);
      parent.append(card);
      if (startImmediately) void generate(false);
    }

    async function loadScope(scope, { deferSummary = false } = {}) {
      const active = view = { mode: view.mode, consulted: new Set(), cards: new Map() };
      status("正在读取学习记录…");
      content.replaceChildren();
      applyButton.disabled = true;
      try {
        const result = await api(`/api/footprint?${scopeQuery(scope)}`);
        if (view !== active) return;
        renderSubjects(result.subjects, scope.subjects);
        status();
        if (!result.items.length) {
          content.append(element("p", "empty", "这段时间没有匹配的学习记录，试试其他日期或分类。"));
          return;
        }
        if (active.mode === "footprint") {
          renderTimeline(content, result.items);
        } else if (active.mode === "summary") {
          if (deferSummary) {
            // 只把范围读出来：让用户看清这段时间有几条记录、有哪些分类可选
            const ready = element("div", "sum-ready");
            ready.append(element(
              "p", "sum-ready-text",
              `这段时间有 ${result.items.length} 个知识点。选好分类后点「生成总结」开始整理。`
            ));
            content.append(ready);
            return;
          }
          const panel = element("section", "sum-panel");
          panel.setAttribute("aria-live", "polite");
          content.append(panel);
          void loadSummary(panel, scope, active);
        } else {
          const cards = element("section", "recall-list");
          cards.append(element("h4", "recall-heading", "知识点回想"));
          content.append(cards);
          result.items.forEach((item, index) => renderRecall(cards, item, scope, active, index === 0));
        }
      } catch (err) {
        if (view === active) status(err.message);
      } finally {
        if (view === active) applyButton.disabled = false;
      }
    }

    function openScope(mode, title) {
      const scope = weekScope();
      from.value = scope.startDate;
      to.value = scope.endDate;
      subjectList.replaceChildren();
      show(mode, title);
      // 总结要烧一次模型调用，必须先让用户把日期和分类选好，不能一打开就生成
      void loadScope(scope, { deferSummary: mode === "summary" });
    }

    // 学习观察：先挑一段学完的记录 → 生成预览 → 你点保存才落库；下面接已保存的历史。
    // 以前是「学完就弹窗」，既打断学习流程，又只有那一刻能找到入口。
    async function openObservations() {
      const active = show("observations", "学习观察");
      content.append(element(
        "p", "learn-obs-note",
        "观察是对一段学习记录的回看：你在哪里追问、可能卡在哪、习惯怎么理解。生成后先给你看，点保存才存到服务器。"
      ));
      status("正在读取可观察的学习记录…");
      let candidates = [];
      let saved = [];
      try {
        const [pick, list] = await Promise.all([api("/api/observations/candidates"), api("/api/observations")]);
        if (view !== active) return;
        candidates = Array.isArray(pick.items) ? pick.items : [];
        saved = Array.isArray(list.items) ? list.items : [];
      } catch (err) {
        if (view !== active) return;
        status(err.message);
        content.append(button("重新读取", openObservations));
        return;
      }
      if (view !== active) return;
      status();

      const savedSection = renderSavedObservations(saved);
      if (!candidates.length) {
        content.append(element(
          "p", "empty",
          "还没有可以观察的记录。让 AI 讲过一段内容之后（学完或学到一半都行），回来这里就能对它生成观察。"
        ));
      } else {
        content.append(renderObservationPicker(candidates, savedSection, active));
      }
      content.append(savedSection);
    }

    // 候选列表：一条记录一行，最近学完的排在最前并默认选中
    function renderObservationPicker(candidates, savedSection, active) {
      const section = element("section", "obs-pick");
      section.append(element("h4", "obs-pick-head", "选一段学习记录"));
      // 用户以前找不到入口、也以为只能观察「学完的」，这里把口径写清楚
      section.append(element("p", "field-hint obs-pick-hint", "AI 讲过的记录都在这儿：学完或学到一半都能观察。"));
      const list = element("div", "obs-pick-list");
      const rows = [];
      let selected = candidates[0];
      for (const item of candidates) {
        const row = element("button", "obs-pick-item");
        row.type = "button";
        row.append(inlineEl("span", "obs-pick-title", item.title));
        const bits = [item.kind === "chapter" ? "整章" : "知识点"];
        // 学一半也能观察，但要标出来，免得用户以为这段已经收口了
        if (item.status && item.status !== "done") bits.push("学到一半");
        // 单点任务的「章节」就是它自己的标题，重复一遍只是噪音
        if (item.chapter && item.chapter !== item.title) bits.push(item.chapter);
        if (item.tags?.length) bits.push(item.tags.join("、"));
        row.append(element("span", "obs-pick-meta", bits.join(" · ")));
        const on = item === selected;
        row.setAttribute("aria-pressed", String(on));
        row.classList.toggle("is-on", on);
        row.addEventListener("click", () => {
          selected = item;
          for (const other of rows) {
            const active = other.item === item;
            other.el.setAttribute("aria-pressed", String(active));
            other.el.classList.toggle("is-on", active);
          }
        });
        rows.push({ el: row, item });
        list.append(row);
      }

      const slot = element("div", "obs-slot");
      const generate = button("生成观察预览", async () => {
        if (!selected) return;
        generate.disabled = true;
        slot.replaceChildren();
        const bubble = showPendingBubble(slot, "正在整理这段学习记录");
        try {
          const result = await streamPost(
            "/api/observations/preview",
            selected.nodeId ? { taskId: selected.taskId, nodeId: selected.nodeId } : { taskId: selected.taskId },
            bubble.update,
            { idleTimeoutMs: 120000 }
          );
          bubble();
          if (view !== active || !dialog.open) return;
          if (!String(result.observation || "").trim() || !result.previewToken) {
            slot.append(element("p", "empty", "现有学习记录还不足以生成观察，没有保存任何内容。"));
            return;
          }
          slot.append(renderObservationPreview(result, selected, active, savedSection));
        } catch (err) {
          bubble();
          if (view === active) slot.append(element("p", "status-msg", err.message));
        } finally {
          generate.disabled = false;
        }
      }, "btn primary");
      const foot = element("div", "obs-pick-foot");
      foot.append(generate);
      section.append(list, foot, slot);
      return section;
    }

    // 预览：显式标「未保存」，标题/标签只给候选，点「采用」才写回记录
    function renderObservationPreview(result, picked, active, savedSection) {
      const preview = element("article", "learn-history-card obs-preview");
      preview.append(element("h4", "", "预览（未保存）"), prose(result.observation));
      const suggestion = result.titleSuggestion || {};
      const suggestedTitle = String(suggestion.displayTitle || "").trim();
      const suggestedTags = suggestion.tagIds || [];
      if (suggestedTitle || suggestedTags.length) {
        const box = element("div", "learn-history-suggest");
        box.append(element("p", "field-hint", "顺便为这条记录整理了标题与标签，采用才会替换："));
        const row = (label, action) => {
          const line = element("div", "learn-history-suggest-row");
          line.append(element("span", "learn-history-suggest-value", label), action);
          box.append(line);
        };
        if (suggestedTitle) {
          const apply = button("采用标题", async () => {
            apply.disabled = true;
            try {
              await api(`/api/tasks/${encodeURIComponent(picked.taskId)}`, {
                method: "PATCH", body: { displayTitle: suggestedTitle },
              });
              apply.textContent = "已采用";
              toast("已替换列表标题");
            } catch (err) {
              apply.disabled = false;
              toast(err.message);
            }
          });
          row(suggestedTitle, apply);
        }
        if (suggestedTags.length) {
          const apply = button("采用标签", async () => {
            apply.disabled = true;
            try {
              await api(`/api/tasks/${encodeURIComponent(picked.taskId)}`, {
                method: "PATCH", body: { tagIds: suggestedTags },
              });
              apply.textContent = "已采用";
              toast("已替换标签");
            } catch (err) {
              apply.disabled = false;
              toast(err.message);
            }
          });
          row((suggestion.tagNames || []).join("、"), apply);
        }
        preview.append(box);
      }
      addSources(preview, result.sources);
      const actions = element("div", "learn-history-actions");
      const save = button("保存这份学习观察", async () => {
        if (save.disabled) return;
        save.disabled = true;
        status("正在保存…");
        try {
          await post("/api/observations", { previewToken: result.previewToken });
          if (view !== active) return;
          preview.querySelector("h4").textContent = "已保存的学习观察";
          save.remove();
          status("已保存。下面「已保存的观察」里能再找到它。");
          void refreshSaved(savedSection);
        } catch (err) {
          if (view !== active) return;
          status(err.message);
          if (err.status === 400) {
            // 预览过期：让它能重新生成，而不是留一个永远点不动的按钮
            const again = button("重新生成预览", () => {
              preview.remove();
              const pick = content.querySelector(".obs-pick-foot .btn.primary");
              pick?.click();
            });
            save.replaceWith(again);
          } else save.disabled = false;
        }
      }, "btn primary");
      actions.append(save);
      preview.append(actions);
      return preview;
    }

    function renderSavedObservations(items) {
      const section = element("section", "obs-saved");
      section.append(element("h4", "obs-saved-head", items.length ? `已保存的观察 · ${items.length}` : "已保存的观察"));
      if (!items.length) {
        section.append(element("p", "empty", "还没有保存过观察。"));
        return section;
      }
      for (const item of items) {
        const details = element("details", "learn-history-card");
        const date = new Date(typeof item.createdAt === "number" ? item.createdAt * 1000 : item.createdAt);
        const when = Number.isNaN(date.getTime()) ? "" : ` · ${date.toLocaleString("zh-CN")}`;
        details.append(element("summary", "", `${item.title || "学习观察"}${when}`), prose(item.observation));
        addSources(details, item.sources);
        section.append(details);
      }
      return section;
    }

    async function refreshSaved(section) {
      if (!section || !section.isConnected) return;
      try {
        const { items } = await api("/api/observations");
        section.replaceWith(renderSavedObservations(Array.isArray(items) ? items : []));
      } catch (_err) {
        // 列表刷新失败不影响已经存下的那一份
      }
    }


    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (from.value > to.value) { status("开始日期不能晚于结束日期。"); return; }
      const subjects = [...subjectList.querySelectorAll("input:checked")].map((input) => input.value);
      void loadScope({ startDate: from.value, endDate: to.value, subjects });
    });
    $("btn-open-footprint").addEventListener("click", () => openScope("footprint", "学习足迹"));
    $("btn-open-summary").addEventListener("click", () => openScope("summary", "学习总结"));
    $("btn-open-recall").addEventListener("click", () => openScope("review", "主动复习"));
    $("btn-open-observations").addEventListener("click", openObservations);
    $("btn-close-learn-history").addEventListener("click", () => { if (!view.blockClose?.()) dialog.close(); });
    dialog.addEventListener("cancel", (event) => { if (view.blockClose?.()) event.preventDefault(); });
    dialog.addEventListener("close", () => {
      if (returnToCard || dialog.open) return;
      view = undefined;
    });
    function returnFromSource() {
      if (!returnToCard) return false;
      const restore = returnToCard;
      returnToCard = undefined;
      returnBar.hidden = true;
      restore();
      return true;
    }
    $("btn-return-to-learn-history").addEventListener("click", returnFromSource);
    return { returnFromSource };
  }

  window.LearnHistory = { bind, weekScope, scopeQuery };
})();
