/* 精通（/learn/）完整交互层：
 * - 首页显式双入口（攻克一整章 vs 弄懂一个小点，彻底区分界面与导图策略）
 * - 逐问学习（防长滚历史折叠 + 贴图提问 + 按需零压力例题入口）
 * - 划词/按步就地追问支线（支持连续十轮追问、一键原位返回高亮、多入口搜索互通）
 * - 章末查漏补缺与三层整章讲解 / 单点明白卡生成导出
 */
(function () {
  "use strict";

  const { esc, toast, api, streamPost, uploadForm, readFileAsText, compressImageFile, renderMarkdown, polishMathText, formatInline, truncateSafeMath, formatRelTime, showPendingBubble, noteShelves, noteKindLabel, noteDraftShelf } = window.LearnCore;
  const fi = (text) => formatInline(text, []);
  const safeSlice = (text, maxLen = 46) => truncateSafeMath(text, maxLen);

  const referenceRole = "外部整理 · 参考资料（仅作资料参考，不代表用户的学习情况或要求）";
  const referencePrompt = `请把我提供的文件整理为一份中文 Markdown 学习参考资料，不要直接授课，也不要推测我的基础、目标或学习要求。
- PDF、课件：提取章节、定义、公式及适用条件、关键例题，保留原符号。
- 文档、笔记：整理术语、要点、推导与例题，区分原文与概括。
- 表格：保留表头、单位、关键数值和可复核的计算关系。
- 图片、扫描件：转录清晰可见的文字和公式，描述必要的图示关系；看不清就注明，不猜测。
- 每项要点注明来源：文件名和可识别的页码、幻灯片号、工作表或图号。不同文件有冲突时分别列出。
- 只处理实际读到的文件；列出未能读取、缺页或不确定的内容。按“来源清单 → 主题与要点 → 待核对”输出。`;

  const state = {
    ai: null,
    dashboard: null,
    task: null,
    view: "dashboard", // 'dashboard' | 'guide' | 'node' | 'example' | 'gaps' | 'review'
    activeNodeId: "",
    activeExampleId: "",
    activeThreadId: "",
    draftThreadAnchor: null, // { anchorType, anchorId, anchorBlock, quoteText, anchorContext }
    drawerOpen: false,
    drawerTab: "thread", // 'thread' | 'doubts' | 'notes' | 'sources'
    highlightChunkLabel: "",
    // 笔记：整棵树缓存一次，切目录/再开侧栏都不重复请求；
    // noteSource 记「这条笔记是从哪段讲解/追问记下来的」，保存时一并入库，方便以后回溯。
    noteTree: null,
    noteSource: null,
    noteLastShelfId: "",
    noteBusy: false,
    noteEditor: null, // 侧栏随手记的块编辑器实例（懒创建）
    noteSave: null,
    noteCreation: null,
    noteId: "",
    noteKind: "sticky",
    noteTags: "",
    noteTaskId: "",
    recentNoteByTask: new Map(),
    noteSavedFields: null,
    notePickerListRequest: 0,
    notePickerSnapshot: "",
    notePickerOpenRequest: 0,
    notePickerTimer: 0,
    stagedChapterMats: [],
    stagedPointMats: [],
    stagedLearningRecords: [],
    pasteTargetMode: "chapter", // 'chapter' | 'point' | 'workspace'
    pasteAsReference: false,
    composerImages: {
      node: "",
      thread: "",
      example: "",
    },
    foldedTurns: new Set(),
    returnBackOverride: "",
    dashFilterMode: "",
    dashSearchQ: "",
    dashTagFilter: "",
    tagLibrary: [],
    // 新建任务时选好的分类标签：建单当下就把分类定下来，不用建完再回去补。
    createTags: { chapter: new Set(), point: new Set() },
  };

  const $ = (id) => document.getElementById(id);
  let learnHistory;
  const mobileLearning = window.matchMedia("(max-width: 780px)");

  // 列表上给人认的那一行：优先用整理过的短标题。
  // 旧记录还没整理时把整段初始提问压成一行，绝不原样铺在列表和顶栏里。
  function taskLabel(task) {
    const short = String((task && task.displayTitle) || "").trim();
    if (short) return short;
    const raw = String((task && task.title) || "").replace(/\s+/g, " ").trim();
    if (raw.length <= 18) return raw;
    return `${raw.slice(0, 18).replace(/[，。、；：？！,.;:?!\s]+$/, "")}…`;
  }

  function tagChips(tags, className = "task-tag") {
    return (tags || []).map((g) => `<span class="${className}">${esc(g.name)}</span>`).join("");
  }

  // -------------------- PDF 逐页解析（本地 pdf.js，失败时服务端兜底） --------------------
  async function pdfPagesJson(file, label) {
    try {
      const pages = await window.LearnCore.extractPdfPages(file, (i, total) => {
        if (i === 1 || i === total || i % 10 === 0) toast(`正在解析「${label}」第 ${i}/${total} 页…`, 1200);
      });
      return JSON.stringify(pages);
    } catch (err) {
      toast(`「${label}」本地逐页解析未完成（${err.message}），改由服务端兜底读取`);
      return "";
    }
  }

  function findChunkById(chunkId) {
    for (const m of (state.task && state.task.materials) || []) {
      const hit = (m.chunks || []).find((c) => c.id === chunkId);
      if (hit) return { material: m, chunk: hit };
    }
    return null;
  }

  function looksTruncatedReply(raw) {
    const s = String(raw || "").trim();
    if (!s) return false;
    const openParen = (s.match(/\\\(/g) || []).length;
    const closeParen = (s.match(/\\\)/g) || []).length;
    if (openParen > closeParen) return true;
    const openBracket = (s.match(/\\\[/g) || []).length;
    const closeBracket = (s.match(/\\\]/g) || []).length;
    if (openBracket > closeBracket) return true;
    const dd = (s.match(/\$\$/g) || []).length;
    if (dd % 2 === 1) return true;
    const noDd = s.replace(/\$\$[\s\S]*?\$\$/g, "").replace(/`[^`\n]+`/g, "");
    const singles = (noDd.match(/\$/g) || []).length;
    if (singles % 2 === 1) return true;
    return false;
  }

  function appendStreamErrorCard(container, { message, partialPreview, retryAttr, retryVal, retryLabel = "↻ 立即重试" }) {
    if (!container) return;
    const prev = container.querySelector(".stream-error-card");
    if (prev) prev.remove();
    const card = document.createElement("div");
    card.className = "block stream-error-card";
    const previewHtml = partialPreview
      ? `<details class="stream-error-preview"><summary>查看中断前已流出的草稿片段（${partialPreview.length} 字）</summary><div class="prose-content" style="margin-top:6px">${renderMarkdown(partialPreview)}</div></details>`
      : "";
    const btnHtml = retryAttr
      ? `<button type="button" class="btn primary stream-retry-btn" ${retryAttr}="${esc(retryVal || "")}">${esc(retryLabel)}</button>`
      : "";
    card.innerHTML =
      `<div class="stream-error-head"><span>⚠ ${esc(message || "生成中断")}</span>${btnHtml}</div>` +
      previewHtml;
    container.appendChild(card);
    try {
      card.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (_e) {}
  }

  // 回复到达后自动平滑滚到新内容的开头（避开顶部吸顶栏）并短暂高亮边框，解决"不知道回复好了没 / 没跳过去"的问题
  function scrollToLatestReply(el, msg = "", block = "start") {
    if (!el) return;
    el.classList.remove("is-just-arrived");
    void el.offsetWidth;
    el.classList.add("is-just-arrived");
    try {
      el.scrollIntoView({ behavior: "smooth", block });
    } catch (_e) {}
    if (msg) toast(msg, 2200);
    setTimeout(() => el.classList.remove("is-just-arrived"), 2300);
  }

  function earlierReplyPosition(stream) {
    if (!mobileLearning.matches) return null;
    const last = Array.from(stream.querySelectorAll("[data-learn-message-id]")).at(-1);
    const pane = stream.closest(".drawer-pane");
    const viewportBottom = (window.visualViewport?.height ?? window.innerHeight) +
      (window.visualViewport?.offsetTop ?? 0);
    const bottom = Math.min(pane?.getBoundingClientRect().bottom ?? viewportBottom, viewportBottom);
    if (!last || last.getBoundingClientRect().bottom <= bottom + 96) return null;
    const scroller = pane || document.scrollingElement;
    const top = Math.max(pane?.getBoundingClientRect().top ?? 0, document.querySelector(".learn-bar").getBoundingClientRect().bottom);
    const anchor = Array.from(stream.querySelectorAll(".learn-block[id], .thread-msg[data-learn-message-id]")).find((item) => {
      const rect = item.getBoundingClientRect();
      return rect.height > 0 && rect.bottom > top && rect.top < bottom;
    });
    const selector = anchor?.id ? `#${CSS.escape(anchor.id)}` : anchor
      ? `[data-learn-message-id="${CSS.escape(anchor.dataset.learnMessageId)}"]` : "";
    return { scroller, scrollTop: scroller.scrollTop, stream, selector, anchorTop: anchor?.getBoundingClientRect().top };
  }

  function restoreReadingPosition(position) {
    const anchor = position.selector && position.stream.querySelector(position.selector);
    position.scroller.scrollTop = anchor
      ? position.scroller.scrollTop + anchor.getBoundingClientRect().top - position.anchorTop
      : position.scrollTop;
  }

  function replyJumpTarget(button, stream) {
    const id = button.dataset.replyId;
    return id ? stream.querySelector(`[data-learn-message-id="${CSS.escape(id)}"]`) : null;
  }

  function showReplyArrival(reply, button, message, position, block = "start") {
    if (!reply) return;
    if (position) {
      restoreReadingPosition(position);
      button.dataset.replyId = reply.dataset.learnMessageId;
      button.hidden = false;
    } else {
      button.hidden = true;
      scrollToLatestReply(reply, message, block);
    }
  }

  function closeMobileQuestion(restoreFocus = false) {
    if (!$("node-quick-editor").classList.contains("is-open")) return;
    $("node-quick-editor").classList.remove("is-open");
    document.body.classList.remove("is-node-quick-open");
    const opener = $("btn-node-quick-ask");
    opener.setAttribute("aria-expanded", "false");
    if (restoreFocus) opener.focus({ preventScroll: true });
  }

  // -------------------- 顶栏与全局导航同步 --------------------
  function syncHeader() {
    $("btn-learn-settings").href = settingsUrl();
    const extBack = $("nav-external-back");
    const homeBack = $("nav-home-back");
    const modePill = $("header-mode-pill");
    const titleEl = $("header-title");
    const btnRetypeset = $("btn-header-retypeset");
    const btnDoubts = $("btn-open-doubts");
    const btnSources = $("btn-open-sources");
    const btnReview = $("btn-header-review");
    const btnOutline = $("btn-toggle-outline");
    $("learn-mobile-tools").hidden = !state.task;
    document.querySelector(".learn-bar").classList.toggle("is-learning", Boolean(state.task));
    if (!state.task) $("learn-mobile-more").open = false;

    if (!state.task) {
      titleEl.textContent = "精 通";
      modePill.hidden = true;
      if (btnRetypeset) btnRetypeset.hidden = true;
      btnDoubts.hidden = true;
      btnSources.hidden = true;
      btnReview.hidden = true;
      btnOutline.hidden = true;
      homeBack.href = "/";
      homeBack.textContent = "← 工具集";
      homeBack.onclick = null;
      if (state.returnBackOverride) {
        extBack.href = state.returnBackOverride;
        extBack.textContent = state.returnBackOverride.includes("/practice") ? "← 返回练习簿" : "← 返回原页面";
        extBack.hidden = false;
      } else {
        extBack.hidden = true;
      }
      return;
    }

    const t = state.task;
    const isPoint = t.mode === "point";
    titleEl.innerHTML = fi(taskLabel(t));
    modePill.hidden = false;
    modePill.textContent = isPoint ? "单点速懂" : "整章精通";
    modePill.className = "mode-pill" + (isPoint ? " is-point" : "");

    btnOutline.hidden = isPoint;
    if (btnRetypeset) btnRetypeset.hidden = false;
    btnDoubts.hidden = false;
    btnSources.hidden = false;
    btnReview.hidden = false;
    btnReview.textContent = isPoint ? "单点明白卡" : "整章讲解";

    $("header-doubt-count").textContent = String((t.threads || []).length);
    $("header-source-count").textContent = String((t.materials || []).length);

    homeBack.href = "/learn/";
    homeBack.textContent = "← 学习首页";
    homeBack.onclick = (e) => {
      e.preventDefault();
      if (!learnHistory?.returnFromSource()) leaveTaskToDashboard();
    };

    const retUrl = t.returnUrl || state.returnBackOverride;
    const mobileBack = $("nav-mobile-external-back");
    mobileBack.hidden = !retUrl;
    if (retUrl) {
      extBack.href = retUrl;
      extBack.textContent = retUrl.includes("/practice") ? "← 返回练习簿" : "← 返回原网站";
      mobileBack.href = retUrl;
      mobileBack.textContent = extBack.textContent.slice(2);
      extBack.hidden = false;
    } else {
      extBack.hidden = true;
    }
  }

  async function leaveTaskToDashboard() {
    closeMobileQuestion();
    state.task = null;
    state.activeThreadId = "";
    state.draftThreadAnchor = null;
    state.drawerOpen = false;
    history.replaceState(null, "", "/learn/");
    $("view-workspace").hidden = true;
    $("view-dashboard").hidden = false;
    await loadDashboard();
  }

  // 纯前端一键重新排版：遍历当前任务所有文本字段，修复残缺定界符/裸公式/双转义换行并原地重绘，零 AI 调用
  function retypesetCurrentTask() {
    const t = state.task;
    if (!t || typeof polishMathText !== "function") return;
    let fixedCount = 0;
    const fixField = (obj, key) => {
      if (!obj || typeof obj[key] !== "string" || !obj[key]) return;
      const res = polishMathText(obj[key]);
      if (res.changed) {
        obj[key] = res.text;
        fixedCount++;
      }
    };

    fixField(t, "title");
    fixField(t, "taskBrief");
    fixField(t, "gapScope");
    if (t.guide) {
      ["hookQuestion", "problem", "relations", "outcome", "contextLine"].forEach((k) => fixField(t.guide, k));
    }
    for (const nd of t.nodes || []) {
      ["question", "whyHere", "prereqHint"].forEach((k) => fixField(nd, k));
      for (const m of nd.messages || []) {
        fixField(m, "content");
        fixField(m, "examplePitch");
        if (Array.isArray(m.suggestions)) {
          m.suggestions = m.suggestions.map((s) => {
            const r = polishMathText(s);
            if (r.changed) fixedCount++;
            return r.text;
          });
        }
        for (const b of m.blocks || []) fixField(b, "text");
      }
    }
    for (const th of t.threads || []) {
      ["title", "quoteText", "takeaway"].forEach((k) => fixField(th, k));
      for (const m of th.messages || []) {
        fixField(m, "content");
        for (const b of m.blocks || []) fixField(b, "text");
      }
    }
    for (const ex of t.examples || []) {
      ["title", "stem", "variantReason"].forEach((k) => fixField(ex, k));
      for (const st of ex.steps || []) {
        ["title", "hint", "content", "conceptLink", "nextVariant"].forEach((k) => fixField(st, k));
      }
      for (const d of ex.dialogue || []) fixField(d, "content");
    }
    for (const g of t.gaps || []) {
      ["title", "missing", "why"].forEach((k) => fixField(g, k));
    }
    for (const syn of t.syntheses || []) {
      fixField(syn, "cheatSheet");
      for (const sec of syn.sections || []) {
        fixField(sec, "heading");
        for (const b of sec.blocks || []) fixField(b, "text");
      }
    }
    for (const mat of t.materials || []) {
      for (const ch of mat.chunks || []) fixField(ch, "visionDigest");
    }
    if (state.draftThreadAnchor) {
      fixField(state.draftThreadAnchor, "quoteText");
    }

    syncHeader();
    renderLeftNav();
    renderCurrentMainStage();
    if (state.drawerOpen && !state.threadBusy) {
      if (state.drawerTab === "thread") renderThreadDrawerPane();
      else if (state.drawerTab === "doubts") renderDoubtsDrawerPane();
      else if (state.drawerTab === "sources") renderSourcesDrawerPane();
    }
    toast(
      fixedCount > 0
        ? `✨ 已纯前端重新排版（自动修复 ${fixedCount} 处公式与格式细节）`
        : "✨ 已重新校验并刷新全页公式与段落排版"
    );
  }

  // 误触「扩展为整章」后的无损一键回退
  async function revertCurrentTaskToPoint() {
    if (!state.task || state.task.mode !== "chapter") return;
    const ok = window.confirm(
      "确认切回「单点速懂」模式吗？\n\n将收起整章导读与尚未开始学习的空白主线节点；你已有的全部讲解、对话和就地追问记录都会 100% 保留。"
    );
    if (!ok) return;
    try {
      const res = await api(`/api/tasks/${encodeURIComponent(state.task.id)}`, {
        method: "PATCH",
        body: { revertToPoint: true },
      });
      enterWorkspace(res.task);
      toast("已无损切回「单点速懂」模式，原有问答全部保留");
    } catch (err) {
      toast(err.message);
    }
  }

  // -------------------- 首页渲染与显式双入口建单 --------------------
  async function loadDashboard() {
    const qs = new URLSearchParams();
    if (state.dashFilterMode === "archived") {
      qs.set("include_archived", "1");
      qs.set("mode", "archived");
    } else if (state.dashFilterMode) {
      qs.set("mode", state.dashFilterMode);
    }
    if (state.dashSearchQ) {
      qs.set("q", state.dashSearchQ);
    }
    const queryStr = qs.toString() ? `?${qs.toString()}` : "";
    const data = await api(`/api/dashboard${queryStr}`);
    state.dashboard = data;
    state.ai = data.ai;
    // 标签筛选靠这份库渲染；加载失败不该拖垮整页记录
    try {
      await loadTags();
    } catch (err) {
      state.tagLibrary = [];
    }
    syncHeader();

    const archTab = $("tab-dash-archived");
    if (archTab) {
      const archNum = Number(data.archivedCount || 0);
      archTab.hidden = archNum === 0 && state.dashFilterMode !== "archived";
      $("dash-archived-num").textContent = String(archNum);
    }
    document.querySelectorAll("[data-dash-filter]").forEach((b) => {
      b.classList.toggle("is-on", (b.dataset.dashFilter || "") === state.dashFilterMode);
    });

    // 1. 暂存疑问（跨任务）
    const parked = data.parkedThreads || [];
    const parkedBlock = $("dash-parked-block");
    if (parked.length && !state.dashSearchQ && state.dashFilterMode !== "archived") {
      parkedBlock.hidden = false;
      $("dash-parked-count").textContent = `${parked.length} 条`;
      $("dash-parked-list").innerHTML = parked
        .map(
          (p) => `
          <button type="button" class="parked-card" data-open-parked="${esc(p.taskId)}" data-thread="${esc(p.id)}">
            <div class="parked-card-q">⏳ ${fi(p.title)}</div>
            <div class="parked-card-quote">「${fi(safeSlice(p.quoteText, 80))}」</div>
            <div class="parked-card-meta">来自：${fi(p.taskTitle)} · 点击直接回原位置</div>
          </button>`
        )
        .join("");
    } else {
      parkedBlock.hidden = true;
    }

    // 1.5 跨任务命中「我问过」检索结果
    const matchedBox = $("dash-matched-threads");
    const matched = data.matchedThreads || [];
    if (matchedBox) {
      if (state.dashSearchQ && matched.length) {
        matchedBox.hidden = false;
        matchedBox.innerHTML =
          `<div class="sub-head">跨任务命中的历史疑问（${matched.length} 条，点击直达原步骤）：</div>` +
          matched
            .map(
              (th) => `
              <button type="button" class="thread-pill" data-open-parked="${esc(th.taskId)}" data-thread="${esc(th.id)}">
                <div class="thread-pill-main">
                  <div class="thread-pill-title">💬 ${fi(th.title)} <span class="muted">· 来自「${fi(th.taskTitle)}」</span></div>
                  ${th.takeaway ? `<div class="thread-pill-takeaway">${fi(th.takeaway)}</div>` : ""}
                </div>
                <span class="summary-caret">回原位 ↗</span>
              </button>`
            )
            .join("");
      } else {
        matchedBox.hidden = true;
        matchedBox.innerHTML = "";
      }
    }

    // 2. 学习任务列表
    const allTasks = data.tasks || [];
    const tasks = state.dashTagFilter
      ? allTasks.filter((t) => (t.tags || []).some((g) => g.id === state.dashTagFilter))
      : allTasks;
    renderDashTagFilter();
    $("dash-task-count").textContent = `${tasks.length} 个`;
    $("dash-task-empty").hidden = tasks.length > 0;
    $("dash-task-empty").textContent = state.dashTagFilter
      ? "这个标签下还没有学习记录。"
      : state.dashSearchQ
      ? "没有找到匹配的学习任务。"
      : state.dashFilterMode === "archived"
      ? "没有已归档的任务。"
      : "还没有学习记录。从上方选择「攻克一整章」或「弄懂一个小点」开始吧。";
    $("dash-task-list").innerHTML = tasks
      .map((t) => {
        const isPoint = t.mode === "point";
        const badge = `<span class="mode-pill ${isPoint ? "is-point" : ""}">${isPoint ? "单点速懂" : "整章精通"}</span>`;
        const pinBadge = t.pinned ? `<span class="tag">📌 置顶</span>` : "";
        const srcTag = t.sourceApp ? `<span class="tag">${esc(t.sourceApp === "practice" ? "练习簿联动" : t.sourceApp)}</span>` : "";
        const tagLine = t.tags && t.tags.length ? `<div class="task-tag-line">${tagChips(t.tags)}</div>` : "";
        const progress = isPoint
          ? (t.hasSynthesis ? "已生成明白卡" : `${t.threadCount} 条追问`)
          : `主线 ${t.nodeDone}/${t.nodeTotal} · 疑问 ${t.threadCount}`;
        const archLabel = t.status === "archived" ? "恢复" : "归档";
        return `
          <div class="task-card" data-open-task="${esc(t.id)}" tabindex="0" role="button">
            <div class="task-card-main">
              <div class="task-card-top">
                ${pinBadge}${badge}
                <span class="task-card-title">${fi(taskLabel(t))}</span>
                ${srcTag}
              </div>
              ${tagLine}
              <div class="task-cursor-line">上次停在：<strong>${fi(t.cursorLabel)}</strong> · ${esc(progress)} · ${esc(formatRelTime(t.updated))}</div>
            </div>
            <div class="task-card-right">
              <span class="btn primary task-go">接着学 →</span>
              <details class="task-more">
                <summary class="task-more-toggle" title="更多操作" aria-label="更多操作">⋯</summary>
                <div class="task-more-menu">
                  <button type="button" class="task-more-item" data-task-meta="${esc(t.id)}">标题与标签</button>
                  <button type="button" class="task-more-item" data-task-pin="${esc(t.id)}|${t.pinned ? "0" : "1"}">${t.pinned ? "取消置顶" : "置顶"}</button>
                  <button type="button" class="task-more-item" data-task-archive="${esc(t.id)}|${t.status === "archived" ? "active" : "archived"}">${archLabel}</button>
                  <button type="button" class="task-more-item is-danger" data-task-delete="${esc(t.id)}">删除</button>
                </div>
              </details>
            </div>
          </div>`;
      })
      .join("");
  }

  // -------------------- 学习记录短标题与用户标签 --------------------
  async function loadTags(force = false) {
    if (!force && state.tagLibrary.length) return state.tagLibrary;
    const data = await api("/api/tags");
    state.tagLibrary = data.items || [];
    return state.tagLibrary;
  }

  function renderDashTagFilter() {
    const box = $("dash-tag-filter");
    if (!box) return;
    const tags = state.tagLibrary.filter((g) => g.count > 0);
    if (state.dashTagFilter && !tags.some((g) => g.id === state.dashTagFilter)) state.dashTagFilter = "";
    if (!tags.length) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    box.innerHTML = tags
      .map((g) => `<button type="button" class="chip-mini ${state.dashTagFilter === g.id ? "is-on" : ""}" data-dash-tag="${esc(g.id)}">${esc(g.name)}<span class="tag-count">${g.count}</span></button>`)
      .join("");
  }

  // 建单面板里的分类选择：和「标题与标签」共用同一个标签库，不用两套分类。
  function renderCreateTags(mode) {
    const box = $(mode === "chapter" ? "ch-tags" : "pt-tags");
    if (!box) return;
    const picked = state.createTags[mode];
    if (!state.tagLibrary.length) {
      box.innerHTML = `<p class="field-hint">还没有分类。在下面输一个名字，边建边选。</p>`;
      return;
    }
    box.innerHTML = state.tagLibrary
      .map((g) => {
        const on = picked.has(g.id);
        return `<button type="button" class="tag-choice ${on ? "is-on" : ""}" data-create-tag="${esc(g.id)}" data-mode="${mode}" aria-pressed="${on}">${esc(g.name)}</button>`;
      })
      .join("");
  }

  async function ensureCreateTags(mode) {
    try {
      await loadTags();
    } catch (err) {
      // 标签库读不到不该挡住建单，退化成「没有分类可选」
      state.tagLibrary = [];
    }
    renderCreateTags(mode);
  }

  async function createTagForPanel(mode) {
    const input = $(mode === "chapter" ? "ch-newtag" : "pt-newtag");
    const name = input.value.trim();
    if (!name) return;
    try {
      const res = await api("/api/tags", { method: "POST", body: { name } });
      state.tagLibrary = res.items || [];
      if (res.tag) state.createTags[mode].add(res.tag.id);
      input.value = "";
      renderCreateTags(mode);
      renderDashTagFilter();
    } catch (err) {
      toast(err.message || "新建分类失败");
    }
  }

  function renderMetaTags() {    const box = $("task-meta-tags");
    if (!box) return;
    if (!state.tagLibrary.length) {
      box.innerHTML = `<p class="field-hint">还没有标签。先在下面建一个，AI 只会在你建的标签里挑。</p>`;
      return;
    }
    box.innerHTML = state.tagLibrary
      .map((g) => {
        const on = state.metaSelected.has(g.id);
        return `<button type="button" class="tag-choice ${on ? "is-on" : ""}" data-tag-toggle="${esc(g.id)}" aria-pressed="${on}">${esc(g.name)}</button>`;
      })
      .join("");
  }

  async function openTaskMeta(taskId) {
    const dlg = $("modal-task-meta");
    const statusEl = $("task-meta-status");
    if (!dlg || !statusEl) return;
    statusEl.hidden = true;
    try {
      const [detail] = await Promise.all([api(`/api/tasks/${encodeURIComponent(taskId)}`), loadTags(true)]);
      const task = detail.task;
      state.metaTaskId = taskId;
      state.metaSelected = new Set((task.tags || []).map((g) => g.id));
      state.metaOriginal = {
        title: task.displayTitle || "",
        tags: [...state.metaSelected].sort().join(","),
      };
      $("task-meta-title").value = task.displayTitle || "";
      $("task-meta-title").placeholder = taskLabel(task);
      $("task-meta-original").textContent = `原始提问：${task.title}`;
      $("task-meta-newtag").value = "";
      renderMetaTags();
      dlg.showModal();
      $("task-meta-title").focus();
    } catch (err) {
      toast(`未能读取记录信息：${err.message}`);
    }
  }

  async function saveTaskMeta() {
    const taskId = state.metaTaskId;
    if (!taskId) return;
    const statusEl = $("task-meta-status");
    const body = {};
    const title = $("task-meta-title").value.trim();
    const tags = [...state.metaSelected].sort();
    if (title !== (state.metaOriginal?.title || "")) body.displayTitle = title;
    if (tags.join(",") !== (state.metaOriginal?.tags || "")) body.tagIds = tags;
    if (!Object.keys(body).length) {
      $("modal-task-meta").close();
      return;
    }
    const saveBtn = $("btn-save-task-meta");
    saveBtn.disabled = true;
    statusEl.hidden = true;
    try {
      const res = await api(`/api/tasks/${encodeURIComponent(taskId)}`, { method: "PATCH", body });
      if (state.task && state.task.id === taskId) {
        state.task = { ...state.task, ...res.task };
        syncHeader();
      }
      $("modal-task-meta").close();
      toast("已保存标题与标签");
      await loadTags(true);
      await loadDashboard();
    } catch (err) {
      statusEl.textContent = err.message;
      statusEl.hidden = false;
    } finally {
      saveBtn.disabled = false;
    }
  }

  function renderTagList() {
    const list = $("tag-manage-list");
    if (!list) return;
    if (!state.tagLibrary.length) {
      list.innerHTML = `<li class="tag-manage-empty">还没有标签。建好之后，AI 整理学习记录时才有得挑。</li>`;
      return;
    }
    list.innerHTML = state.tagLibrary
      .map(
        (g) => `
        <li class="tag-manage-item" data-tag-row="${esc(g.id)}">
          <span class="tag-manage-name">${esc(g.name)}</span>
          <span class="tag-manage-count">${g.count} 条记录</span>
          <button type="button" class="task-act-btn" data-tag-rename="${esc(g.id)}">改名</button>
          <button type="button" class="task-act-btn is-danger" data-tag-delete="${esc(g.id)}">删除</button>
        </li>`
      )
      .join("");
  }

  async function openTagManager() {
    const dlg = $("modal-tags");
    if (!dlg) return;
    $("tag-manage-status").hidden = true;
    $("tag-new-name").value = "";
    try {
      await loadTags(true);
    } catch (err) {
      toast(`未能读取标签：${err.message}`);
      return;
    }
    renderTagList();
    dlg.showModal();
    $("tag-new-name").focus();
  }

  async function createTagFrom(inputId, { select = false } = {}) {
    const input = $(inputId);
    const name = input.value.trim();
    if (!name) return;
    const statusEl = $("tag-manage-status");
    try {
      const res = await api("/api/tags", { method: "POST", body: { name } });
      state.tagLibrary = res.items || [];
      input.value = "";
      if (select && res.tag) state.metaSelected.add(res.tag.id);
      renderMetaTags();
      renderTagList();
      renderDashTagFilter();
      if (statusEl) statusEl.hidden = true;
    } catch (err) {
      if (statusEl) {
        statusEl.textContent = err.message;
        statusEl.hidden = false;
      } else toast(err.message);
    }
  }

  function toggleCreateMode(mode) {
    const chPanel = $("panel-create-chapter");
    const ptPanel = $("panel-create-point");
    const chCard = $("card-pick-chapter");
    const ptCard = $("card-pick-point");
    chCard.setAttribute("aria-expanded", String(mode === "chapter"));
    ptCard.setAttribute("aria-expanded", String(mode === "point"));

    if (mode === "chapter") {
      chPanel.hidden = false;
      ptPanel.hidden = true;
      chCard.classList.add("is-selected");
      ptCard.classList.remove("is-selected");
      void ensureCreateTags("chapter");
      $("ch-title").focus();
    } else if (mode === "point") {
      ptPanel.hidden = false;
      chPanel.hidden = true;
      ptCard.classList.add("is-selected");
      chCard.classList.remove("is-selected");
      void ensureCreateTags("point");
      $("pt-title").focus();
    } else {
      chPanel.hidden = true;
      ptPanel.hidden = true;
      chCard.classList.remove("is-selected");
      ptCard.classList.remove("is-selected");
    }
  }

  function renderStagedMaterials(mode) {
    const arr = mode === "chapter" ? state.stagedChapterMats : state.stagedPointMats;
    const box = $(mode === "chapter" ? "ch-materials-list" : "pt-materials-list");
    const scopeFields = $(mode === "chapter" ? "ch-learning-scope" : "pt-learning-scope");
    if (scopeFields) scopeFields.hidden = !arr.length;
    if (!arr.length) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML = arr
      .map(
        (m, idx) => `
        <div class="staged-mat-row">
          <span class="tag">${esc(m.kind.toUpperCase())}</span>
          <span class="staged-mat-title" title="${esc(m.title)}">${esc(m.title)}</span>
          ${m.roleNote === referenceRole ? '<span class="tag staged-reference-tag" title="外部整理 · 参考资料">外部整理 · 参考资料</span>' : `<input type="text" class="staged-mat-role" data-stage-mode="${mode}" data-stage-idx="${idx}"
            placeholder="注明用途（如：以老师课件为准）" value="${esc(m.roleNote || "")}">`}
          <input type="text" class="staged-mat-focus" data-stage-focus-mode="${mode}" data-stage-focus-idx="${idx}"
            placeholder="重点页如 12-28" value="${esc(m.focusRange || "")}">
          <button type="button" class="btn" data-remove-stage="${mode}:${idx}">移除</button>
        </div>`
      )
      .join("");
  }

  const stagedMaterialsFor = (mode) => mode === "chapter" ? state.stagedChapterMats : state.stagedPointMats;

  async function stageFilesInto(mode, fileList, { asReference = false, pasted = false } = {}) {
    const targetArr = stagedMaterialsFor(mode);
    const roleNote = asReference ? referenceRole : "";
    let added = 0;
    for (const file of Array.from(fileList || [])) {
      const lower = (file.name || "").toLowerCase();
      try {
        if (asReference && !/\.(pdf|md|txt)$/.test(lower)) throw new Error("整理结果请上传 Markdown、TXT 或 PDF 文件");
        const title = (pasted ? `粘贴截图 ${targetArr.length + 1}` : file.name || "未命名资料").slice(0, 120);
        if (file.type.startsWith("image/") || /\.(png|jpe?g|webp|gif)$/.test(lower)) {
          const dataUrl = await compressImageFile(file);
          targetArr.push({ title, kind: "image", roleNote, imageDataUrl: dataUrl });
        } else if (lower.endsWith(".pdf") || file.type === "application/pdf") {
          targetArr.push({ title, kind: "pdf", roleNote, rawFile: file });
        } else {
          const text = await readFileAsText(file);
          if (asReference && !text.trim()) throw new Error("整理结果为空，请检查文件内容");
          targetArr.push({ title, kind: lower.endsWith(".md") ? "markdown" : "text", roleNote, content: text });
        }
        added++;
      } catch (err) {
        toast(err.message || "读取文件失败");
      }
    }
    renderStagedMaterials(mode);
    return added;
  }

  async function submitCreateTask(mode, evt) {
    evt.preventDefault();
    const isCh = mode === "chapter";
    const title = $(isCh ? "ch-title" : "pt-title").value.trim();
    const rawGoal = $(isCh ? "ch-goal" : "pt-goal").value.trim();
    const msgEl = $(isCh ? "ch-create-msg" : "pt-create-msg");
    const submitBtn = $(isCh ? "btn-submit-chapter" : "btn-submit-point");
    if (!title) return;

    const staged = isCh ? state.stagedChapterMats : state.stagedPointMats;
    const jsonMats = staged.filter((m) => !m.rawFile);
    const pdfFiles = staged.filter((m) => m.rawFile);

    submitBtn.disabled = true;
    msgEl.textContent = isCh ? "正在阅读资料并梳理本章导读…" : "正在聚焦问题生成精讲…";

    try {
      // 先保存资料，再流式生成需要视觉预读或上传 PDF 的任务。
      const deferBoot = pdfFiles.length > 0 || (isCh && jsonMats.some((material) => material.kind === "image"));
      const created = await api("/api/tasks", {
        method: "POST",
        body: {
          mode,
          title,
          tagIds: [...state.createTags[isCh ? "chapter" : "point"]],
          rawGoal,
          materials: jsonMats,
          prerequisites: isCh ? state.stagedLearningRecords.map(({ sourceTaskId, priority }) => ({
            sourceTaskId, priority,
          })) : undefined,
          learningScope: staged.length ? readLearningScope(isCh ? "ch" : "pt") : undefined,
          returnUrl: state.returnBackOverride || "",
          autoStart: !deferBoot,
        },
      });
      let task = created.task;

      for (const pf of pdfFiles) {
        const fd = new FormData();
        fd.append("file", pf.rawFile);
        fd.append("title", pf.title);
        fd.append("roleNote", pf.roleNote || "");
        fd.append("focusRange", pf.focusRange || "");
        msgEl.textContent = `正在逐页解析「${pf.title}」…`;
        const pagesJson = await pdfPagesJson(pf.rawFile, pf.title);
        if (pagesJson) fd.append("pagesJson", pagesJson);
        const up = await uploadForm(`/api/tasks/${encodeURIComponent(task.id)}/materials/upload`, fd);
        task = up.task;
      }

      if (deferBoot) {
        try {
          msgEl.textContent = isCh ? "正在准备逐页视觉解析…" : "正在聚焦问题生成精讲…";
          const booted = await streamPost(
            `/api/tasks/${encodeURIComponent(task.id)}/bootstrap`,
            {},
            (progress) => { if (progress.note) msgEl.textContent = progress.note; }
          );
          task = booted.task;
        } catch (bootErr) {
          task.needsBootstrap = true;
          task.bootstrapError = bootErr.message;
        }
      }

      if (isCh) {
        state.stagedChapterMats = [];
        state.stagedLearningRecords = [];
        $("btn-create-learning-records").textContent = "引用学习记录";
        state.createTags.chapter.clear();
        $("form-create-chapter").reset();
      } else {
        state.stagedPointMats = [];
        state.createTags.point.clear();
        $("form-create-point").reset();
      }
      renderStagedMaterials(mode);
      toggleCreateMode("");
      msgEl.textContent = "";

      enterWorkspace(task);
      if (task.needsBootstrap) {
        toast(task.bootstrapError || "任务与资料已保存，配置好 AI 后点「立即生成」即可开始");
        if (!state.ai || !state.ai.configured) {
          openAiSettings();
        }
      }
    } catch (err) {
      msgEl.textContent = err.message || "创建失败";
    } finally {
      submitBtn.disabled = false;
    }
  }

  // -------------------- 进入学习工作台与精确断点还原 --------------------
  function enterWorkspace(task, opts = {}) {
    if (state.task?.id !== task.id && state.drawerTab === "notes") state.drawerOpen = false;
    state.task = task;
    state.foldedTurns.clear();
    $("view-dashboard").hidden = true;
    $("view-workspace").hidden = false;

    const url = new URL(location.href);
    url.search = `?task=${encodeURIComponent(task.id)}`;
    history.replaceState(null, "", url.pathname + url.search);

    const shell = $("view-workspace");
    const isPoint = task.mode === "point";
    shell.classList.toggle("is-point-mode", isPoint);
    $("ws-left-nav").hidden = isPoint;
    $("btn-edit-learning-records").hidden = isPoint;
    $("btn-review-result").textContent = isPoint ? "单点学习成果" : "提交本章成果";

    // 检查是否尚未完成首次 AI 生成
    const missingInit =
      task.needsBootstrap ||
      (isPoint && (!task.nodes || !task.nodes.length || !(task.nodes[0].messages || []).length)) ||
      (!isPoint && (!task.nodes || !task.nodes.length));
    const banner = $("ws-bootstrap-banner");
    if (missingInit) {
      banner.hidden = false;
      $("ws-bootstrap-msg").textContent =
        task.bootstrapError ||
        (state.ai && state.ai.configured
          ? "资料已就绪，点击右侧「立即生成」即可开始讲解。"
          : "学习任务与资料已妥善保存！请先点「配置 AI」填入你的 API Key，再点「立即生成」。");
    } else {
      banner.hidden = true;
    }

    // 依据持久化 cursor 恢复上次停下的精确位置。引用浏览不改学习断点。
    if (opts.sourceNodeId) {
      state.activeNodeId = opts.sourceNodeId;
      switchStage("node", { skipSaveCursor: true });
      syncDrawerVisibility();
      syncHeader();
      return;
    }
    const cur = task.cursor || {};
    if (opts.forceThreadId) {
      const th = (task.threads || []).find((x) => x.id === opts.forceThreadId);
      if (th) {
        syncHeader();
        renderLeftNav();
        renderDrawerLists();
        renderPointViewSwitch();
        jumpToThreadOrigin(th);
        return;
      }
    }

    let targetView = cur.view || (isPoint ? "node" : "guide");
    if (isPoint && (targetView === "guide" || targetView === "gaps")) {
      targetView = "node";
    }

    if (targetView === "example" && cur.exampleId && (task.examples || []).some((e) => e.id === cur.exampleId)) {
      state.activeExampleId = cur.exampleId;
      switchStage("example", { skipSaveCursor: true });
    } else if (targetView === "review" && (task.syntheses || []).length) {
      switchStage("review", { skipSaveCursor: true });
    } else if (targetView === "gaps" && !isPoint) {
      switchStage("gaps", { skipSaveCursor: true });
    } else if (targetView === "node" || isPoint) {
      const firstId = task.nodes && task.nodes[0] ? task.nodes[0].id : "";
      const validNode = (task.nodes || []).find((n) => n.id === cur.nodeId);
      state.activeNodeId = validNode ? validNode.id : firstId;
      switchStage("node", { skipSaveCursor: true });
    } else {
      switchStage("guide", { skipSaveCursor: true });
    }

    if (cur.threadId && (task.threads || []).some((th) => th.id === cur.threadId && th.status === "active")) {
      state.activeThreadId = cur.threadId;
      openDrawer("thread");
    } else {
      syncDrawerVisibility();
    }

    syncHeader();
    renderLeftNav();
    renderDrawerLists();

    if (cur.scrollBlockId) {
      setTimeout(() => flashAndScrollBlock(cur.scrollBlockId), 90);
    }
  }

  function saveCursorQuietly(patch) {
    if (!state.task || state.browsingLearnSource) return;
    state.task.cursor = Object.assign({}, state.task.cursor || {}, patch);
    api(`/api/tasks/${encodeURIComponent(state.task.id)}`, {
      method: "PATCH",
      body: { cursor: patch },
    }).catch(() => {});
  }

  function switchStage(stageName, opts = {}) {
    closeMobileQuestion();
    state.view = stageName;
    for (const id of ["stage-guide", "stage-node", "stage-example", "stage-gaps", "stage-review"]) {
      $(id).hidden = id !== `stage-${stageName}`;
    }
    $("ws-left-nav").classList.remove("is-open-mobile");

    if (stageName === "guide") renderStageGuide();
    else if (stageName === "node") renderStageNode();
    else if (stageName === "example") renderStageExample();
    else if (stageName === "gaps") renderStageGaps();
    else if (stageName === "review") renderStageReview();

    renderLeftNav();
    renderPointViewSwitch();
    if (!opts.skipSaveCursor) {
      saveCursorQuietly({
        view: stageName,
        nodeId: state.activeNodeId,
        exampleId: stageName === "example" ? state.activeExampleId : "",
      });
    }
  }

  // -------------------- 单点模式：讲解 / 明白卡 双视图切换 --------------------
  // 单点模式不显示左侧目录，生成明白卡后 view 会被切成 review。没有这个控件的话，
  // 用户就只剩「明白卡」一屏，原来那段讲解和追问记录再也点不回去（数据在，入口没了）。
  function renderPointViewSwitch() {
    const t = state.task;
    const box = $("point-view-switch");
    if (!box) return;
    const isPoint = !!t && t.mode === "point";
    box.hidden = !isPoint;
    if (!isPoint) return;

    const inReview = state.view === "review";
    box.querySelectorAll("[data-point-view]").forEach((btn) => {
      const want = btn.dataset.pointView;
      btn.classList.toggle("is-active", want === (inReview ? "review" : "node"));
    });

    const nTh = (t.threads || []).length;
    const num = $("pvs-thread-num");
    if (num) {
      num.hidden = nTh === 0;
      num.textContent = nTh ? `${nTh} 条追问` : "";
    }

    // 回顾页里的显式返回按钮：用户刚点完「整理成明白卡」，最想知道的是「刚才那些去哪了」
    const back = $("btn-back-to-node");
    if (back) back.hidden = !inReview;
  }

  // -------------------- 左侧章节目录（仅章节模式） --------------------
  function renderLeftNav() {
    const t = state.task;
    if (!t || t.mode === "point") return;

    $("nav-go-guide").className = "nav-item" + (state.view === "guide" ? " is-active" : "");
    $("nav-go-gaps").className = "nav-item" + (state.view === "gaps" ? " is-active" : "");
    $("nav-go-review").className = "nav-item" + (state.view === "review" ? " is-active" : "");

    $("ws-node-list").innerHTML = (t.nodes || [])
      .map((n) => {
        const active = state.view === "node" && state.activeNodeId === n.id;
        const done = n.status === "done";
        return `
          <button type="button" class="nav-item ${active ? "is-active" : ""} ${done ? "is-done" : ""}" data-pick-node="${esc(n.id)}">
            <span class="nav-idx">${done ? "✓" : n.seq}</span>
            <span class="nav-label">${fi(n.question)}</span>
          </button>`;
      })
      .join("");

    $("ws-example-nav").innerHTML = (t.examples || [])
      .map((ex, i) => {
        const active = state.view === "example" && state.activeExampleId === ex.id;
        return `
          <button type="button" class="nav-item ${active ? "is-active" : ""} ${ex.status === "completed" ? "is-done" : ""}" data-pick-example="${esc(ex.id)}">
            <span class="nav-idx">例${i + 1}</span>
            <span class="nav-label">${fi(ex.title)}</span>
          </button>`;
      })
      .join("");
  }

  // -------------------- 画布 1：章节导读 --------------------
  function renderPrerequisites(task, node) {
    const prerequisites = (node.prereqNodeIds || [])
      .map((id) => (task.nodes || []).find((item) => item.id === id))
      .filter(Boolean);
    if (!prerequisites.length && !node.prereqHint) return "";
    const links = prerequisites.map((item) =>
      `<button type="button" class="btn prereq-link" data-start-node="${esc(item.id)}">${item.seq}. ${fi(item.question)}</button>`
    ).join("");
    return `<div class="learn-prerequisites"><span>${node.prereqHint ? fi(node.prereqHint) : "可先了解"}</span>${links}</div>`;
  }

  function renderStageGuide() {
    const t = state.task;
    if (!t) return;
    const g = t.guide || {};
    // 导读区的每一句都是模型写的，里面常有 $U=f(I)$ 这类公式；
    // 用 textContent 会把 $ 原样露出来，统一走行内渲染（内部已做转义，安全）。
    $("guide-brief-text").innerHTML = fi(t.taskBrief || t.rawGoal || t.title);
    $("edit-brief-input").value = t.taskBrief || "";
    $("edit-goal-input").value = t.rawGoal || "";
    if ($("guide-learning-scope")) {
      const scope = t.learningScope || {};
      const role = {boundary: "资料划定本次学习范围", reference: "资料用于参考", unconfirmed: "资料范围尚未确认"};
      const policy = {material: "只学材料", prerequisite: "允许前置补充", extend: "允许选学拓展"};
      $("guide-learning-scope").textContent = t.materials?.length
        ? `${role[scope.materialRole] || role.unconfirmed} · ${policy[scope.policy] || policy.material}`
        : "按本次目标通用讲解";
      $("edit-material-role").value = scope.materialRole || "unconfirmed";
      $("edit-learning-policy").value = scope.policy || "material";
    }
    $("btn-regen-guide").hidden = Boolean((t.nodes || []).some((n) => n.messages?.length)
      || t.threads?.length || t.examples?.length || t.syntheses?.length);

    const visionStatus = $("guide-material-vision");
    const unread = g.materialVision?.unread || [];
    visionStatus.hidden = !unread.length;
    visionStatus.textContent = unread.length
      ? `生成导读时已视觉解析 ${g.materialVision.read}/${g.materialVision.pages} 页/张。以下资料暂按已有文本处理：${unread.slice(0, 5).join("、")}${unread.length > 5 ? " 等" : ""}。`
      : "";
    $("guide-hook").innerHTML = fi(g.hookQuestion || `进入「${t.title}」之前，先看清它为什么要出现：`);
    $("guide-problem").innerHTML = fi(g.problem || "待生成导读");
    $("guide-relations").innerHTML = fi(g.relations || "待生成导读");
    $("guide-outcome").innerHTML = fi(g.outcome || "待生成导读");

    $("guide-spine-tbody").innerHTML = (t.nodes || [])
      .map((n) => {
        const btnText = (n.messages || []).length ? (n.status === "done" ? "回顾" : "继续") : "学习这问";
        return `
          <tr>
            <td>
              <strong>${n.seq}. ${fi(n.question)}</strong>
              ${t.materials?.length && n.learningSource ? scopeBadge(n.learningSource) : ""}
              ${renderPrerequisites(t, n)}
            </td>
            <td class="muted">${fi(n.whyHere)}</td>
            <td class="col-act">
              <button type="button" class="btn ${n.status === "pending" ? "primary" : ""}" data-start-node="${esc(n.id)}">${btnText}</button>
            </td>
          </tr>`;
      })
      .join("");
  }

  // -------------------- 段落块与原位「我问过」胶囊渲染器 --------------------
  function readLearningScope(prefix) {
    return {
      materialRole: $(`${prefix}-material-role`)?.value || "unconfirmed",
      policy: $(`${prefix}-learning-policy`)?.value || "material",
    };
  }

  const scopeLabels = {material: "材料内", prerequisite: "前置补充", extension: "选学拓展",
    unverified: "范围待核对", general: "通用讲解", exercise: "题内推导"};

  function scopeLabel(block, legacy = false) {
    const label = scopeLabels[block.scopeKind] || (legacy ? "历史内容 · 范围待核对" : "");
    const refs = (block.sourceRefs || []).map((r) => r.label).filter(Boolean);
    return [label, ...refs].filter(Boolean).join(" · ");
  }

  function scopeBadge(block, legacy = false) {
    const label = scopeLabel(block, legacy);
    return label ? `<div class="scope-badge">${esc(label)}</div>` : "";
  }

  function renderScopedGroups(blocks, render, {legacy = false, fold = true, compactExample = false} = {}) {
    const groups = [];
    const hasUnverified = !compactExample && (blocks || []).some((b) =>
      b.scopeKind === "unverified" || (legacy && !b.scopeKind));
    const notice = hasUnverified ? '<p class="scope-badge">本段讲解有内容尚未对应到课件出处。</p>' : "";
    for (const block of blocks || []) {
      const coveredAtCard = compactExample && (!block.scopeKind || ["exercise", "unverified"].includes(block.scopeKind));
      const label = coveredAtCard || block.scopeKind === "unverified" || (legacy && !block.scopeKind) ? "" : scopeLabel(block);
      const last = groups.at(-1);
      if (last && last.label === label && last.kind === block.scopeKind) last.blocks.push(block);
      else groups.push({label, kind: block.scopeKind, blocks: [block]});
    }
    return notice + groups.map(({label, kind, blocks: items}) => {
      const content = items.map(render).join("");
      if (!label) return content;
      if (fold && ["prerequisite", "extension"].includes(kind)) {
        return `<details class="scope-block-group"><summary>${esc(label)}</summary>${content}</details>`;
      }
      const refs = items[0].sourceRefs || [];
      const badge = fold && refs.length
        ? `${esc(scopeLabels[kind])} · ${refs.map((ref) =>
            `<button type="button" class="link-btn" data-cite="${esc(ref.label)}" title="${esc(ref.quote || "")}">${esc(ref.label)}</button>`).join(" · ")}`
        : esc(label);
      return `<div class="scope-block-group"><div class="scope-badge">${badge}</div>${content}</div>`;
    }).join("");
  }

  function renderAddressableBlocks(blocks, anchorType, anchorId) {
    const threads = (state.task && state.task.threads) || [];
    return renderScopedGroups(blocks, (b) => {
        const attached = threads.filter(
          (th) => th.anchorType === anchorType && th.anchorId === anchorId && th.anchorBlock === b.id
        );
        const pillsHtml = attached.length
          ? `<div class="inline-thread-pills">` +
            attached
              .map((th) => {
                // 段落旁只留一小片：一行、单行省略、只显示结论标题。
                // 结论正文放到 title 里，悬停能看全，不再把整段讲解挤成半屏。
                const label = `${th.status === "parked" ? "⏳ 留待解决：" : "💬 我问过："}${th.title || safeSlice(th.quoteText, 22)}`;
                const tip = [th.title, th.takeaway].filter(Boolean).join(" · ");
                return `
              <button type="button" class="thread-pill is-inline ${th.status === "parked" ? "is-parked" : ""}"
                      data-open-thread="${esc(th.id)}" title="${esc(tip)}">
                <span class="thread-pill-title">${window.LearnCore.formatInline(label, [])}</span>
              </button>`;
              })
              .join("") +
            `</div>`
          : "";

        const askAttr = `data-quick-block-ask="${esc(anchorType)}|${esc(anchorId)}|${esc(b.id)}"`;
        const rephraseAttr = `data-rephrase-block="${esc(anchorId)}|${esc(b.id)}"`;
        const rephraseBtn = anchorType === "node"
          ? `<button type="button" class="block-mini-btn" ${rephraseAttr} title="换个更直观的比喻/大白话重讲这一段" aria-label="换个讲法重讲这段">💡</button>`
          : "";
        return `
          <div class="learn-block" id="dom-${esc(anchorType)}-${esc(anchorId)}-${esc(b.id)}"
               data-anchor-type="${esc(anchorType)}"
               data-anchor-id="${esc(anchorId)}"
               data-block-id="${esc(b.id)}"
               data-raw-text="${esc(b.text)}">
            <button type="button" class="block-ask-trigger" ${askAttr}
                    title="针对这一段追问" aria-label="针对这一段追问"><span class="bat-icon">💬</span></button>
            ${rephraseBtn}
            <button type="button" class="block-mini-btn" data-note-block title="针对这一段记一条笔记" aria-label="记笔记">📝</button>
            <button type="button" class="block-mini-btn" data-copy-block title="复制这一段内容" aria-label="复制这一段">📋</button>
            <details class="block-mobile-actions">
              <summary aria-label="本段操作">⋯</summary>
              <div class="block-mobile-menu">
                <button type="button" ${askAttr}>追问此步</button>
                ${anchorType === "node" ? `<button type="button" ${rephraseAttr}>换个讲法</button>` : ""}
                <button type="button" data-note-block>记笔记</button>
                <button type="button" data-copy-block>复制本段</button>
              </div>
            </details>
            <div class="prose-content">${renderMarkdown(b.text)}</div>
            ${pillsHtml}
          </div>`;
      }, {legacy: Boolean(state.task?.materials?.length), compactExample: anchorType === "example"});
  }

  // -------------------- 画布 2：逐问学习 / 单点直讲 --------------------
  async function openAndMaybeStartNode(nodeId) {
    state.activeNodeId = nodeId;
    switchStage("node");
    const node = (state.task.nodes || []).find((n) => n.id === nodeId);
    if (node && !(node.messages || []).length) {
      await sendNodeQuestion("");
    }
  }

  const initializedTeachingRevisions = new Set();

  function renderStageNode() {
    const t = state.task;
    if (!t) return;
    const isPoint = t.mode === "point";
    const nodes = t.nodes || [];
    if ($("node-extension-option")) {
      $("node-extension-option").hidden = !t.materials?.length || t.learningScope?.policy === "extend";
    }
    let node = nodes.find((n) => n.id === state.activeNodeId) || nodes[0];

    $("point-context-bar").hidden = !isPoint;
    $("point-upgrade-foot").hidden = !isPoint;
    if (isPoint && !state.upgradingChapter) {
      const upPrompt = $("point-upgrade-prompt");
      const upConf = $("point-upgrade-confirm");
      if (upPrompt) upPrompt.hidden = false;
      if (upConf) upConf.hidden = true;
    }
    $("node-header-box").hidden = isPoint;
    $("btn-node-result").hidden = !isPoint && !node;
    $("btn-node-result").textContent = isPoint ? "单点学习成果" : "记下我的理解";

    if (isPoint) {
      const ctxLine = (t.guide && t.guide.contextLine) || t.taskBrief || t.title;
      $("point-context-line").innerHTML = fi(ctxLine);
      $("btn-node-done-next").textContent = "✓ 懂了，收成单点明白卡";
    } else if (node) {
      $("node-seq-tag").textContent = `主线第 ${node.seq} / ${nodes.length} 问`;
      $("node-why-here").innerHTML = fi(node.whyHere || "");
      $("node-question-title").innerHTML = fi(node.question);
      const preBar = $("node-prereq-bar");
      preBar.innerHTML = renderPrerequisites(t, node);
      preBar.hidden = !preBar.innerHTML;
      $("btn-node-done-next").textContent = "✓ 这一问懂了，继续下一主线问题";
    }

    const streamEl = $("node-dialogue-stream");
    const nextPanel = $("node-next-panel");
    const newReplyButton = $("btn-node-new-reply");
    if (!node || !(node.messages || []).length) {
      streamEl.innerHTML = `<div class="block empty">尚未展开讲解，在下方输入你的想法或点击「发送」直接开讲。</div>`;
      nextPanel.hidden = true;
      newReplyButton.hidden = true;
      renderInlineExamples(node);
      return;
    }

    // 问答按时间顺序完整展开；只在用户主动收起某条讲解时折叠。
    const msgs = node.messages || [];
    for (const m of msgs) {
      const oldKey = `${node.id}:${m.supersedes}`;
      if (m.supersedes && !initializedTeachingRevisions.has(oldKey)) {
        state.foldedTurns.add(oldKey);
        initializedTeachingRevisions.add(oldKey);
      }
    }
    const assistantIndices = msgs.map((m, idx) => (m.role === "assistant" ? idx : -1)).filter((i) => i >= 0);
    const lastAssistantIdx = assistantIndices.length ? assistantIndices[assistantIndices.length - 1] : -1;

    const cardsHtml = msgs
      .map((m, idx) => {
        if (m.role === "user") {
          const imgHtml = m.imageRel ? `<img class="msg-attached-img" src="/learn/api/files/${esc(m.imageRel)}" alt="提问附图">` : "";
          return `
            <div class="turn-card is-user-turn" data-learn-message-id="${esc(m.id)}">
              <div class="prose-content"><strong>我：</strong>${fi(m.content)}</div>
              ${imgHtml}
            </div>`;
        }

        const turnKey = `${node.id}:${m.id}`;
        const isLatest = idx === lastAssistantIdx;
        const collapsed = !isLatest && state.foldedTurns.has(turnKey);
        const firstLine = safeSlice(((m.blocks && m.blocks[0] && m.blocks[0].text) || "").replace(/^#+\s*/gm, ""), 46);
        const foldHeader = !isLatest
          ? `<button type="button" class="link-btn turn-fold-head" data-toggle-turn="${esc(turnKey)}" aria-expanded="${!collapsed}">
               <span class="turn-fold-preview">前序讲解：${fi(firstLine)}</span>
               <span>${collapsed ? "展开阅读 ▾" : "收起 ▴"}</span>
             </button>`
          : "";

        const fullRaw = (m.blocks || []).map((b) => b.text).join("\n\n");
        const isTrunc = isLatest && looksTruncatedReply(fullRaw);
        const regenFoot = isLatest
          ? `<div class="msg-foot-actions">
               ${isTrunc ? '<span class="trunc-warn">⚠ 回答似乎未写完</span>' : ""}
               <button type="button" class="link-btn regen-btn" data-retypeset-now="1" title="纯前端一键修复公式定界符与段落排版（不调用 AI、不耗额度）">✨ 重新排版</button>
               <button type="button" class="link-btn regen-btn" data-regen-node="${esc(node.id)}">↻ ${isTrunc ? "重新生成完整讲解" : "重新生成"}</button>
             </div>`
          : "";

        return `
          <article class="turn-card ${collapsed ? "is-collapsed" : ""}" data-turn-key="${esc(turnKey)}" data-learn-message-id="${esc(m.id)}">
            ${foldHeader}
            <div class="turn-body">
              ${renderAddressableBlocks(m.blocks || [], "node", node.id)}
              ${window.LearnRecords.renderReference(m)}
              ${regenFoot}
              ${renderExampleTurn(m)}
            </div>
          </article>`;
      })
      .join("");

    streamEl.innerHTML = cardsHtml;
    if (!replyJumpTarget(newReplyButton, streamEl)) newReplyButton.hidden = true;

    // 推荐只针对当前最新一轮，例题入口与结果则一直留在各自的轮次。
    const latestAsst = lastAssistantIdx >= 0 ? msgs[lastAssistantIdx] : null;
    if (latestAsst) {
      nextPanel.hidden = false;
      const key = suggestionKey(t.id, node.id, latestAsst.id);
      renderSuggestionList(latestAsst.suggestions, key, latestAsst.suggestionsPending, latestAsst.suggestionAnchors);
      if (latestAsst.id && latestAsst.suggestionsPending && !suggestionAttempts.has(key) && !state.browsingLearnSource) {
        requestAnimationFrame(() => void refreshSuggestions(true, key));
      }

      const exDetails = $("node-example-details");
      exDetails.classList.toggle("is-pitched", Boolean(latestAsst.suggestExample && latestAsst.examplePitch));
      $("node-example-pitch").innerHTML =
        latestAsst.suggestExample && latestAsst.examplePitch
          ? `📐 例题：${fi(latestAsst.examplePitch)}`
          : "📐 为这轮讲解生成例题";

      // 已上传资料切片选择器（供「用我这道题讲」）
      const allChunks = [];
      for (const mat of t.materials || []) {
        for (const ch of mat.chunks || []) {
          allChunks.push(ch);
        }
      }
      const pickerRow = $("uploaded-prob-picker");
      if (allChunks.length) {
        pickerRow.hidden = false;
        $("select-uploaded-chunk").innerHTML = allChunks
          .map((c) => `<option value="${esc(c.id)}">${esc(c.label)} — ${esc((c.textPreview || "").slice(0, 28))}</option>`)
          .join("");
      } else {
        pickerRow.hidden = true;
      }
    } else {
      nextPanel.hidden = true;
    }

    renderInlineExamples(node);
  }

  function renderExampleTurn(message, threadId = "") {
    const turnId = message.exampleTurnId || message.id;
    const examples = (state.task?.examples || []).filter((ex) =>
      ex.messageId && ex.messageId === turnId && (ex.threadId || "") === threadId
    );
    if (message.workedExample) examples.unshift({ ...message.workedExample, id: message.id, messageExample: true });
    return `<div class="inline-examples turn-examples" data-example-turn="${esc(turnId || "")}" data-example-thread="${esc(threadId)}">${examples.map(renderInlineExampleCard).join("")}</div>`;
  }

  function renderInlineExamples(node) {
    const box = $("node-inline-examples");
    const list = (state.task?.examples || []).filter((ex) => !ex.threadId && ex.nodeId === node?.id &&
      (!ex.messageId || !(node.messages || []).some((m) => (m.exampleTurnId || m.id) === ex.messageId)));
    box.innerHTML = list.map(renderInlineExampleCard).join("");
    box.hidden = !list.length;
  }

  const openInlineExamples = new Set();
  function renderInlineExampleCard(ex) {
    const intentText = { demo: "例题讲解", guided: "带我一步一步做", self: "给我一道题自己试" };
    const open = openInlineExamples.has(ex.id);
    const isDemo = ex.intent === "demo";
    const hasMaterials = Boolean(state.task?.materials?.length);
    const steps = (ex.steps || []).map((st, idx) => {
      const blocks = exampleStepBlocks(st, idx);
      return `<div class="ex-step-card">${ex.messageExample
        ? renderScopedGroups(blocks, (block) => renderMarkdown(block.text), {legacy: hasMaterials, compactExample: true})
        : renderAddressableBlocks(blocks, "example", ex.id)}${
        st.conceptLink ? `<div class="ex-concept-link">🔗 对应概念：${fi(st.conceptLink)}</div>` : ""
      }</div>`;
    }).join("");
    return `
        <details class="inline-example-card" data-inline-example="${esc(ex.id)}" ${open ? "open" : ""}>
          <summary>
            <span>📐 ${fi(ex.title)}</span>
            <span class="ie-tag">${esc(intentText[ex.intent] || "例题")}</span>
            <span class="ie-caret"></span>
          </summary>
          <div class="ie-body">
            ${ex.variantReason ? `<div class="variant-note">递进变体关注点：${fi(ex.variantReason)}</div>` : ""}
            <div class="ie-stem prose-content">${exampleScopeHeader(ex, hasMaterials)}${renderMarkdown(ex.stem)}</div>
            ${
              isDemo
                ? `<div class="ie-steps">${steps}</div>`
                : `<div class="ie-note" style="margin-top:10px">这道题是「${esc(
                    intentText[ex.intent] || "互动"
                  )}」模式，要一步步作答，点下面按钮进专注模式。</div>`
            }
            <div class="ie-foot">
              ${
                isDemo
                  ? ex.messageExample ? "" : `<button type="button" class="btn" data-inline-focus="${esc(ex.id)}">💬 就这道题问一句</button>`
                  : `<button type="button" class="btn primary" data-inline-focus="${esc(ex.id)}">开始做这道题 →</button>`
              }
              <button type="button" class="btn" data-inline-export-example="${esc(ex.id)}" aria-haspopup="dialog">导出例题</button>
              <span class="ie-note">答完留在这一页，不用来回跳。</span>
            </div>
          </div>
        </details>`;
  }

  function exampleStepBlocks(step, index) {
    const id = step.id || `step_${index + 1}`;
    const title = `**第 ${index + 1} 步 · ${step.title}**\n\n`;
    const blocks = step.scopeBlocks?.length ? step.scopeBlocks : [{text: step.content || "", scopeKind: step.scopeKind}];
    return blocks.map((block, i) => ({...block, id: i ? `${id}_${i}` : id,
      text: (i ? "" : title) + block.text}));
  }

  function exampleScopeHeader(ex, hasMaterials, {interactive = true} = {}) {
    const source = ex.learningSource || {};
    const origin = {generated: "生成例题", provided: "指定资料题"}[source.origin];
    const stemBadge = source.scopeKind && !["exercise", "unverified"].includes(source.scopeKind) && !source.basisRef
      ? scopeBadge(source) : "";
    const ref = source.basisRef;
    const basis = ref ? `<div class="scope-badge">解法依据 · ${interactive
      ? `<button type="button" class="link-btn" data-cite="${esc(ref.label)}" title="${esc(ref.quote || "")}">${esc(ref.label)}</button>`
      : esc(ref.label)}</div>` : "";
    const needsCheck = (scopeKind) => scopeKind === "unverified" || (hasMaterials && !scopeKind);
    const missing = needsCheck(source.scopeKind) || (ex.steps || []).some((step) =>
      (step.scopeBlocks?.length ? step.scopeBlocks : [step]).some((block) => needsCheck(block.scopeKind)));
    return (origin ? `<div class="scope-badge">${esc(origin)}</div>` : "") + stemBadge + basis
      + (missing ? '<div class="scope-badge">部分内容未定位到课件出处。</div>' : "");
  }

  const suggestionRequests = new Set();
  const suggestionAttempts = new Set();
  const suggestionKey = (taskId, nodeId, messageId) => JSON.stringify([taskId, nodeId, messageId || ""]);

  function activeSuggestionTarget() {
    const task = state.task;
    if (!task || $("view-workspace").hidden || $("stage-node").hidden) return null;
    const nodes = task.nodes || [];
    const node = nodes.find((n) => n.id === state.activeNodeId) || nodes[0];
    const msg = (node?.messages || []).slice().reverse().find((m) => m.role === "assistant");
    return msg ? { task, node, msg, key: suggestionKey(task.id, node.id, msg.id) } : null;
  }

  function renderSuggestionList(sugs, key, pending, anchors = {}, error = "") {
    const items = (Array.isArray(sugs) ? sugs : []).filter((s) => String(s || "").trim());
    const busy = suggestionRequests.has(key);
    const button = $("btn-refresh-suggestions");
    button.disabled = busy;
    button.textContent = busy ? "正在生成…" : items.length ? "换一批" : "生成推荐";
    const status = $("node-suggestions-status");
    status.textContent = error || (!busy && !pending && !items.length ? "暂无推荐追问。" : "");
    status.hidden = !status.textContent;
    const below = $("node-suggestions-list");
    below.replaceChildren();
    $("stage-node").querySelectorAll("[data-inline-suggestions]").forEach((element) => element.remove());
    for (const question of items) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "suggest-btn";
      button.dataset.clickSuggest = question;
      button.innerHTML = "→ " + window.LearnCore.formatInline(question, []);
      const block = anchors?.[question] && document.getElementById(`dom-node-${state.activeNodeId}-${anchors[question]}`);
      if (block) {
        let group = block.querySelector("[data-inline-suggestions]");
        if (!group) {
          group = document.createElement("div");
          group.className = "inline-learn-suggestions";
          group.dataset.inlineSuggestions = "";
          block.append(group);
        }
        button.dataset.suggestBlock = anchors[question];
        group.append(button);
      } else {
        below.append(button);
      }
    }
  }

  // 仅更新同一条讲解的推荐，不替换节点或重绘正文。
  async function refreshSuggestions(auto = false, expectedKey = "") {
    const target = activeSuggestionTarget();
    if (!target) return;
    const { task, node, msg, key } = target;
    if (expectedKey && expectedKey !== key) return;
    if (suggestionRequests.has(key) || (auto && (!msg.id || !msg.suggestionsPending || suggestionAttempts.has(key)))) return;
    if (auto) {
      if (suggestionAttempts.size >= 256) suggestionAttempts.delete(suggestionAttempts.values().next().value);
      suggestionAttempts.add(key);
    }
    suggestionRequests.add(key);
    renderSuggestionList(msg.suggestions, key, msg.suggestionsPending, msg.suggestionAnchors);
    let error = "";
    try {
      const res = await api(
        `/api/tasks/${encodeURIComponent(task.id)}/nodes/${encodeURIComponent(node.id)}/suggestions`,
        { method: "POST", body: { messageId: msg.id || "", auto } }
      );
      const returned = (res.node?.messages || []).slice().reverse().find((m) => m.role === "assistant");
      if (!returned || (returned.id || "") !== (msg.id || "") || state.task?.id !== task.id) return;
      const liveNode = (state.task.nodes || []).find((n) => n.id === node.id);
      const liveMsg = (liveNode?.messages || []).slice().reverse().find((m) => m.role === "assistant");
      if (!liveMsg || (liveMsg.id || "") !== (msg.id || "")) return;
      liveMsg.suggestions = res.suggestions || [];
      liveMsg.suggestionAnchors = returned.suggestionAnchors;
      delete liveMsg.suggestionsPending;
    } catch (err) {
      error = err.message;
      if (!auto && err.status === 412 && activeSuggestionTarget()?.key === key) openAiSettings();
    } finally {
      suggestionRequests.delete(key);
      const current = activeSuggestionTarget();
      if (current?.key === key) {
        renderSuggestionList(current.msg.suggestions, key, current.msg.suggestionsPending, current.msg.suggestionAnchors, error);
      }
    }
  }

  async function sendNodeQuestion(overrideText, opts = {}) {
    if (!state.task) return;
    const node = (state.task.nodes || []).find((n) => n.id === state.activeNodeId) || (state.task.nodes || [])[0];
    if (!node) return;
    const msg = overrideText !== undefined ? overrideText : $("node-ask-input").value.trim();
    const imgData = state.composerImages.node;
    const taskId = state.task.id;
    const currentNode = () => state.task?.id === taskId && state.activeNodeId === node.id;
    const prevMsgCount = (node.messages || []).length;

    const btn = $("btn-node-send");
    if (btn.disabled) return;
    btn.disabled = true;
    btn.textContent = "思考中…";
    const stream = $("node-dialogue-stream");
    const abortCtrl = new AbortController();
    const clearPending = showPendingBubble(stream, "正在组织这一段推导", () => abortCtrl.abort(), {
      scroll: !earlierReplyPosition(stream),
    });
    const renderReply = (task) => {
      const position = earlierReplyPosition(stream);
      state.task = task;
      if (overrideText === undefined) $("node-ask-input").value = "";
      clearComposerImage("node");
      renderStageNode();
      renderLeftNav();
      syncHeader();
      if (state.view === "node" && !state.drawerOpen) {
        const reply = stream.querySelector(".turn-card:last-child:not(.is-user-turn)");
        showReplyArrival(reply, $("btn-node-new-reply"), "新讲解已就绪", position);
      }
    };
    let pendingErrCard = null;
    try {
      const res = await streamPost(
        `/api/tasks/${encodeURIComponent(state.task.id)}/nodes/${encodeURIComponent(node.id)}/ask`,
        {
          message: msg,
          imageDataUrl: imgData,
          markCurrentDone: Boolean(opts.markDone),
          allowExtension: Boolean(opts.allowExtension),
        },
        clearPending.update,
        { signal: abortCtrl.signal, idleTimeoutMs: 120000 }
      );
      if (!currentNode()) return;
      renderReply(res.task);
    } catch (err) {
      if (!currentNode()) return;
      if (err.networkInterrupted) {
        try {
          const fresh = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
          if (!currentNode()) return;
          const freshNode = ((fresh.task && fresh.task.nodes) || []).find((n) => n.id === node.id);
          if (freshNode && (freshNode.messages || []).length > prevMsgCount) {
            renderReply(fresh.task);
            return;
          }
        } catch (_e) {}
      }
      if (err.aborted) {
        toast("已停止生成");
      } else {
        toast(err.message);
        if (err.status === 412) openAiSettings();
        pendingErrCard = {
          message: err.message,
          partialPreview: err.partialPreview || "",
          retryAttr: "data-retry-node-ask",
          retryVal: msg,
          retryLabel: "↻ 重新发送",
        };
      }
    } finally {
      clearPending();
      if (pendingErrCard) appendStreamErrorCard($("node-dialogue-stream"), pendingErrCard);
      btn.disabled = false;
      btn.textContent = "发送";
    }
  }

  async function regenerateNodeReply(nodeId) {
    if (!state.task || !nodeId) return;
    const btn = $("btn-node-send");
    btn.disabled = true;
    const abortCtrl = new AbortController();
    const stream = $("node-dialogue-stream");
    const clearPending = showPendingBubble(stream, "正在重新生成这一轮讲解", () => abortCtrl.abort(), {
      scroll: !earlierReplyPosition(stream),
    });
    let pendingErrCard = null;
    try {
      const res = await streamPost(
        `/api/tasks/${encodeURIComponent(state.task.id)}/nodes/${encodeURIComponent(nodeId)}/regenerate`,
        {},
        clearPending.update,
        { signal: abortCtrl.signal, idleTimeoutMs: 120000 }
      );
      const position = earlierReplyPosition(stream);
      state.task = res.task;
      renderStageNode();
      renderLeftNav();
      syncHeader();
      if (state.view === "node" && !state.drawerOpen) {
        showReplyArrival(stream.querySelector(".turn-card:last-child"), $("btn-node-new-reply"), "已重新生成讲解", position);
      }
    } catch (err) {
      if (err.aborted) {
        toast("已停止重新生成");
      } else {
        toast(err.message);
        pendingErrCard = {
          message: err.message,
          partialPreview: err.partialPreview || "",
          retryAttr: "data-regen-node",
          retryVal: nodeId,
          retryLabel: "↻ 再试一次",
        };
      }
    } finally {
      clearPending();
      if (pendingErrCard) appendStreamErrorCard($("node-dialogue-stream"), pendingErrCard);
      btn.disabled = false;
    }
  }

  // -------------------- 画布 3：通过例题学习（三种意图 + 按步锚点） --------------------
  async function createExampleWithIntent(intent, opts = {}) {
    if (!state.task) return;
    const taskId = state.task.id;
    const nodeId = state.activeNodeId || "";
    const threadId = opts.threadId || "";
    const turns = threadId
      ? (state.task.threads || []).find((thread) => thread.id === threadId)?.messages
      : (state.task.nodes || []).find((node) => node.id === nodeId)?.messages;
    const reply = turns?.findLast((message) => message.role === "assistant");
    const messageId = opts.messageId ?? (reply?.exampleTurnId || reply?.id || "");
    if (threadId && !messageId) return;
    const trigger = opts.trigger;
    if (trigger?.disabled) return;
    if (trigger) {
      trigger.disabled = true;
      trigger.setAttribute("aria-busy", "true");
    }
    const inTurn = Boolean(messageId);
    const progressHost = trigger?.closest("#node-next-panel, #form-thread-ask, #ex-variant-offer")
      || $("node-dialogue-stream");
    const clearPending = showPendingBubble(progressHost, "正在生成例题");
    try {
      const res = await streamPost(
        `/api/tasks/${encodeURIComponent(taskId)}/examples`,
        {
          intent,
          nodeId,
          messageId,
          threadId,
          sourceChunkId: opts.sourceChunkId || "",
          variantPrompt: opts.variantPrompt || "",
        },
        clearPending.update,
        { idleTimeoutMs: 120000 }
      );
      if (state.task?.id !== taskId) return;
      if (inTurn) {
        const examples = state.task.examples ||= [];
        if (!examples.some((ex) => ex.id === res.example.id)) examples.push(res.example);
        const pile = Array.from(document.querySelectorAll("[data-example-turn]")).find((el) =>
          el.dataset.exampleTurn === messageId && el.dataset.exampleThread === threadId
        );
        if (pile && !Array.from(pile.children).some((el) => el.dataset.inlineExample === res.example.id)) {
          pile.insertAdjacentHTML("beforeend", renderInlineExampleCard(res.example));
        }
        renderLeftNav();
        toast("例题已生成，点击卡片展开");
      } else {
        state.task = res.task;
        state.activeExampleId = res.example.id;
        switchStage("example");
        syncHeader();
      }
    } catch (err) {
      if (state.task?.id !== taskId) return;
      toast(err.message);
      if (err.status === 412) openAiSettings();
    } finally {
      clearPending();
      if (trigger) {
        trigger.disabled = false;
        trigger.removeAttribute("aria-busy");
      }
    }
  }

  const findExample = (id) => (state.task?.examples || []).find((ex) => ex.id === id)
    || [...(state.task?.nodes || []), ...(state.task?.threads || [])]
      .flatMap((item) => item.messages || []).find((message) => message.id === id)?.workedExample;
  const hasExampleSolution = (ex) => (ex.steps || []).some((step) => step.content?.trim());

  function openExampleExport(id) {
    const ex = findExample(id);
    if (!ex) return;
    const dialog = $("modal-export-example");
    dialog.dataset.exampleId = id;
    const note = $("export-example-note");
    const hasSolution = hasExampleSolution(ex);
    $("btn-export-example-solution").disabled = !hasSolution;
    note.textContent = !hasSolution ? "这道例题暂无解析，可先导出原题。"
      : ex.intent !== "demo" && ex.status !== "completed" ? "含解析的文件会包含完整解答，但不会改变当前做题进度。" : "";
    note.hidden = !note.textContent;
    dialog.showModal();
  }

  function buildExampleExportHtml(ex, includeSolution) {
    // MathML uses native browser layout; the exported file needs no script, font download or login.
    const md = (text) => renderMarkdown(text, { mathOutput: "mathml" });
    const inline = (text) => formatInline(text, [], "mathml");
    const title = (ex.title || "例题").trim() || "例题";
    const steps = includeSolution ? (ex.steps || []).map((step, index) => {
      if (!step.content?.trim()) return "";
      return `<section class="step">${renderScopedGroups(exampleStepBlocks(step, index),
        (block) => md(block.text), {legacy: Boolean(state.task?.materials?.length), fold: false, compactExample: true})}</section>`;
    }).join("") : "";
    return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>${esc(title)} · 精通例题</title>
<style>
:root{color-scheme:light;--ink:#192637;--muted:#536579;--line:#d9e2eb;--accent:#24536b}
*{box-sizing:border-box}
body{margin:0;background:#eef2f6;color:var(--ink);font:16px/1.8 system-ui,"Microsoft YaHei",sans-serif;overflow-wrap:anywhere}
.sheet{max-width:800px;margin:clamp(0px,5vw,52px) auto;padding:clamp(22px,6vw,54px);background:#fff;border:1px solid var(--line);border-radius:16px}
header{padding-bottom:22px;border-bottom:1px solid var(--line)}
.kicker{margin:0 0 8px;color:var(--accent);font-size:13px;font-weight:700;letter-spacing:.12em}
h1{font-size:clamp(24px,5vw,36px);line-height:1.3;margin:0}
.part{margin-top:24px}.part>h2{color:var(--accent);font-size:18px;margin:0 0 12px}
.step{border-top:1px solid var(--line);padding-top:12px;margin-top:16px}.step>h3{margin:0 0 8px;font-size:16px}
p,ul,ol,blockquote,pre{margin:0 0 12px}ul,ol{padding-inline-start:1.5em}
blockquote{padding:8px 12px;border-inline-start:3px solid var(--line);background:#f5f8fb}
pre{white-space:pre-wrap;background:#f5f8fb;padding:12px;border-radius:6px}
.prose-table-wrap,.math-display{max-width:100%;overflow-x:auto;margin:12px 0}
table{border-collapse:collapse;width:100%;font-size:.95em}th,td{border:1px solid var(--line);padding:6px 10px;text-align:left}th{background:#f3f7fb}
.math-display{text-align:center;padding:7px 4px}.math-inline,.math-display{font-family:"Cambria Math",math,serif}
.math-frac{display:inline-flex;flex-direction:column;vertical-align:middle;text-align:center;line-height:1.15}.math-frac>.num{border-bottom:1px solid;padding:0 3px}.math-frac>.den{padding:0 3px}
.math-radicand{border-top:1px solid}.math-root-idx{font-size:.65em;vertical-align:super}.math-cases{display:inline-flex;align-items:center}.math-cases-brace{font-size:2em}
.export-citation{color:var(--muted)}
@media(max-width:820px){.sheet{margin-inline:12px}}
@media print{@page{margin:16mm}body{background:white;font-size:11pt}.sheet{border:0;margin:0;padding:0;max-width:none}.part>h2,.step>h3{break-after:avoid}.math-display,.prose-table-wrap{overflow:visible}}
</style>
</head>
<body><main class="sheet">
<header><p class="kicker">精通 · 例题</p><h1>${inline(title)}</h1></header>
<section class="part"><h2>题干</h2>${exampleScopeHeader(ex, Boolean(state.task?.materials?.length), {interactive: false})}${md(ex.stem)}</section>
${steps ? `<section class="part"><h2>解析</h2>${steps}</section>` : ""}
</main></body>
</html>`;
  }

  function downloadExample(includeSolution) {
    const dialog = $("modal-export-example");
    const ex = findExample(dialog.dataset.exampleId);
    if (!ex || (includeSolution && !hasExampleSolution(ex))) return;
    const safeTitle = (ex.title || "例题").replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_").trim().slice(0, 80) || "例题";
    const url = URL.createObjectURL(new Blob([buildExampleExportHtml(ex, includeSolution)], { type: "text/html;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `${safeTitle} - ${includeSolution ? "原题与解析" : "原题"}.html`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    dialog.close();
  }

  function renderStageExample() {
    const t = state.task;
    if (!t) return;
    const ex = (t.examples || []).find((e) => e.id === state.activeExampleId) || (t.examples || [])[0];
    if (!ex) {
      switchStage("node");
      return;
    }
    state.activeExampleId = ex.id;

    const intentMap = {
      demo: "模式：举个例子讲给我看",
      guided: "模式：带我一步一步做",
      self: "模式：给我一道题自己试",
    };
    $("ex-intent-badge").textContent = intentMap[ex.intent] || "例题学习";
    $("ex-title").innerHTML = fi(ex.title);
    $("ex-stem").innerHTML = exampleScopeHeader(ex, Boolean(state.task?.materials?.length)) + renderMarkdown(ex.stem);

    const varBanner = $("ex-variant-banner");
    if (ex.variantReason) {
      varBanner.hidden = false;
      varBanner.innerHTML = `递进变体关注点：${fi(ex.variantReason)}`;
    } else {
      varBanner.hidden = true;
    }

    const steps = ex.steps || [];
    const curStep = ex.currentStep; // demo: steps.length-1; guided: >=0; self: starts at -1

    $("ex-steps-list").innerHTML = steps
      .map((st, idx) => {
        if (ex.intent === "self" && curStep < idx) return "";
        if (ex.intent === "guided" && idx > curStep) return "";

        // guided 模式下最新一步若尚未完成整题，先展示引导提示，等学生试答或点「这一步你来讲」再解锁完整算式
        const showHintOnly = ex.intent === "guided" && idx === curStep && ex.status !== "completed";

        if (showHintOnly) {
          return `
            <div class="ex-step-card">
              <div class="ex-step-top">
                <span class="ex-step-title">第 ${idx + 1} 步引导：${fi(st.title)}</span>
                <span class="tag">请先思考或试算</span>
              </div>
              ${["material", "prerequisite", "extension"].includes(st.scopeKind) ? scopeBadge(st.scopeBlocks?.[0] || st) : ""}
              ${st.hint ? `<div class="ex-hint-only" id="ex-self-hint-box" hidden>提示：${fi(st.hint)}</div>` : ""}
            </div>`;
        }

        const blockObj = exampleStepBlocks(st, idx);
        return `
          <div class="ex-step-card">
            ${renderAddressableBlocks(blockObj, "example", ex.id)}
            ${st.conceptLink ? `<div class="ex-concept-link">🔗 对应概念：${fi(st.conceptLink)}</div>` : ""}
          </div>`;
      })
      .join("");

    // 控制按钮与作答框
    const ctrlBox = $("ex-controls");
    const stepForm = $("form-ex-step");
    if (ex.intent === "self" && ex.status !== "completed" && curStep < steps.length - 1) {
      const nextHint = steps[Math.max(0, curStep + 1)] ? steps[Math.max(0, curStep + 1)].hint : "";
      ctrlBox.innerHTML = `
        ${nextHint ? `<button type="button" class="btn" data-self-hint="${esc(nextHint)}">💡 看下一步提示</button>` : ""}
        <button type="button" class="btn" id="btn-self-next">展开第 ${curStep + 2} 步解答</button>
        <button type="button" class="btn primary" id="btn-self-all">直接展开完整解答</button>
        ${nextHint ? `<div class="ex-hint-only" id="ex-self-hint-box" style="width:100%;margin-top:6px" hidden>💡 提示：${fi(nextHint)}</div>` : ""}
      `;
      stepForm.hidden = false;
    } else if (ex.intent === "guided" && ex.status !== "completed") {
      const hint = steps[curStep]?.hint;
      ctrlBox.innerHTML = `
        ${hint ? `<button type="button" class="btn" data-self-hint="${esc(hint)}">给一点提示</button>` : ""}
        <button type="button" class="btn primary" id="btn-guided-next">${curStep < steps.length - 1 ? "继续下一步" : "完成例题"}</button>
        <button type="button" class="btn" id="btn-guided-all">直接展开全部步骤</button>`;
      stepForm.hidden = false;
    } else {
      ctrlBox.innerHTML = "";
      // demo / 已做完的题也要能提问：以前这里直接 hidden，学生想问「为什么」就没入口了。
      stepForm.hidden = false;
    }

    // 只做题不提问的模式（demo、已完结）只留「问一句」，避免把疑问当成本步作答提交。
    const askOnly = ex.intent === "demo" || ex.status === "completed";
    const sendBtnEl = $("btn-ex-send");
    const tellBtnEl = $("btn-ex-tell-me");
    if (sendBtnEl) sendBtnEl.hidden = askOnly;
    if (tellBtnEl) tellBtnEl.hidden = askOnly;
    const stepInputEl = $("ex-step-input");
    if (stepInputEl) {
      stepInputEl.placeholder = askOnly
        ? "有疑问直接问，如：为什么这一步要除以 β？（只回答疑问，不会重新出题）"
        : "写下你这一步的算式或想法；只想问问题就点「问一句」…";
    }

    // 逐步教练互动记录
    $("ex-dialogue-list").innerHTML = (ex.dialogue || [])
      .map((d) => {
        const isUser = d.role === "user";
        const imgHtml = d.imageRel ? `<img class="msg-attached-img" src="/learn/api/files/${esc(d.imageRel)}" alt="草稿图">` : "";
        return `
          <div class="turn-card ${isUser ? "is-user-turn" : ""}">
            <div class="prose-content">${isUser ? `<strong>我的试算：</strong>${fi(d.content)}` :
              renderScopedGroups(d.blocks?.length ? d.blocks : [{text: d.content}],
                (block) => renderMarkdown(block.text), {legacy: Boolean(state.task?.materials?.length)})}</div>
            ${imgHtml}
          </div>`;
      })
      .join("");

    // 递进变体建议（最多提供一道有明确区分目的的第二题）
    const lastStep = steps[steps.length - 1] || {};
    const offerBox = $("ex-variant-offer");
    if ((ex.status === "completed" || ex.intent === "demo") && lastStep.nextVariant) {
      offerBox.hidden = false;
      // 变体建议是模型写的，十有八九带公式；用 textContent 会把 $\overline{U}_{oc}$ 原样露在按钮上。
      $("ex-variant-offer-text").innerHTML = `进阶思考：${window.LearnCore.formatInline(lastStep.nextVariant, [])}`;
      $("btn-accept-variant").dataset.variantPrompt = lastStep.nextVariant;
    } else {
      offerBox.hidden = true;
    }
  }

  async function stepExampleAction(action) {
    const t = state.task;
    if (!t || !state.activeExampleId) return;
    const msg = $("ex-step-input").value.trim();
    const imgData = state.composerImages.example;
    const sendBtn = $("btn-ex-send");
    const askBtn = $("btn-ex-ask");
    sendBtn.disabled = true;
    if (askBtn) askBtn.disabled = true;
    const clearPending = showPendingBubble(
      $("ex-dialogue-list"),
      action === "ask" ? "正在回答你的疑问" : "正在看你的这一步"
    );
    try {
      const res = await streamPost(
        `/api/tasks/${encodeURIComponent(t.id)}/examples/${encodeURIComponent(state.activeExampleId)}/step`,
        { action, message: msg, imageDataUrl: imgData },
        clearPending.update
      );
      state.task = res.task;
      if (action === "reply" || action === "ask") $("ex-step-input").value = "";
      clearComposerImage("example");
      renderStageExample();
      renderLeftNav();
      const diagCards = document.querySelectorAll("#ex-dialogue-list .turn-card:not(.is-user-turn)");
      if (diagCards.length) {
        scrollToLatestReply(diagCards[diagCards.length - 1], action === "ask" ? "已回答" : "这一步已批改", "start");
      }
    } catch (err) {
      toast(err.message);
    } finally {
      clearPending();
      sendBtn.disabled = false;
      if (askBtn) askBtn.disabled = false;
    }
  }

  // -------------------- 画布 4：章末查漏补充 --------------------
  function renderStageGaps() {
    const t = state.task;
    if (!t) return;
    const allGaps = t.gaps || [];
    const gaps = allGaps.filter((gap) => gap.priority === "core" && gap.sourceRefs?.length && gap.status === "pending");
    const scope = (t.gapScope || "").split("；发现 ")[0].trim();
    const listEl = $("gaps-list");
    const pageGroups = Object.entries(t.gapCoverage || {}).filter(([, pages]) => pages.length);
    const coverage = pageGroups.length
      ? `<details class="gap-scope-details"><summary>查看核对页</summary>${pageGroups.map(([label, pages]) =>
          `<p><strong>${esc(label)}</strong>　${pages.map(esc).join("、")}</p>`).join("")}</details>`
      : "";
    const scopeHtml = scope ? `<div class="gap-scope">本次核对范围：${fi(scope)}${coverage}</div>` : "";
    if (!gaps.length) {
      // 「还没扫过」和「扫过了确实没缺口」必须长得不一样，否则用户会反复点扫描。
      listEl.innerHTML = scope
        ? `${scopeHtml}<p class="empty">${allGaps.some((gap) => !gap.priority)
          ? "你可以直接总结，也可以按核心目标重新核对旧结果。"
          : !t.materials?.length ? "当前没有可以对照的材料，可以直接进入总结。"
          : pageGroups.length && pageGroups.every(([label]) => label === "未核对")
          ? "这些资料页还没有可供核对的正文。"
          : "在已核对的资料里没有待补的核心内容，可以收尾了。"}</p>`
        : `<p class="empty">可以先核对相关资料页，也可以分批核对整章。结果会显示实际核对范围。</p>`;
      return;
    }
    const statusText = {
      taught: "已加入主线学习",
      include: "将写进最终整章讲解",
      skip: "本次已跳过",
    };
    listEl.innerHTML =
      scopeHtml +
      gaps
        .map((g) => {
          const decided = g.status && g.status !== "pending";
          const pageTag = g.page || g.sourceLabel || "";
          return `
          <div class="gap-card">
            <div class="gap-card-main">
              <div class="gap-card-title">
                ${fi(g.title)}
                ${pageTag ? `<span class="tag">${esc(pageTag)}</span>` : ""}
              </div>
              ${g.missing ? `<div class="gap-card-missing">漏了什么：${fi(g.missing)}</div>` : ""}
              <div class="gap-card-why">为什么值得学：${fi(g.why)}</div>
            </div>
            <div class="gap-card-btns">
              ${
                decided
                  ? `<span class="tag">${esc(statusText[g.status] || g.status)}</span>`
                  : ""
              }
              <button type="button" class="btn primary" data-gap-act="${esc(g.id)}|teach_now">现在讲</button>
              <button type="button" class="btn" data-gap-act="${esc(g.id)}|include">放进最终讲解</button>
              <button type="button" class="btn" data-gap-act="${esc(g.id)}|skip">这次跳过</button>
            </div>
          </div>`;
        })
        .join("");
  }

  // -------------------- 画布 5：三层整章讲解 / 单点明白卡 --------------------
  // 纯前端本地成稿：不调 AI，直接把库里已有的讲解按学习顺序组装成文档。
  // 为什么必须有它：回顾页原来在没有 AI 整理稿时只有一句"点击生成"，
  // 模型一慢或一失败，用户就完全没有可读的成品——而内容其实早就存在了。
  // 追问与例题按锚点挂回各自的主线问题；挂不上的收进「其他疑问与例题」，
  // 与后端 AI 整理稿的兜底规则保持一致。
  function buildLocalSections(t) {
    const nodes = t.nodes || [];
    const threads = t.threads || [];
    const examples = t.examples || [];
    const exById = new Map(examples.map((x) => [x.id, x]));
    const MISC = "__misc__";
    const bucket = (map, key, val) => {
      const k = key || MISC;
      if (!map.has(k)) map.set(k, []);
      map.get(k).push(val);
    };

    const thByNode = new Map();
    const exByNode = new Map();
    for (const th of threads) {
      let nid = "";
      if (th.anchorType === "node") nid = th.anchorId;
      else if (th.anchorType === "example") {
        const ex = exById.get(th.anchorId);
        nid = ex ? ex.nodeId : "";
      }
      bucket(thByNode, nid, th.id);
    }
    for (const ex of examples) bucket(exByNode, ex.nodeId, ex.id);

    const sections = [];
    for (const nd of nodes) {
      const blocks = [];
      for (const m of nd.messages || []) {
        if (m.role !== "assistant") continue;
        for (const b of m.blocks || []) blocks.push(b);
      }
      const thIds = thByNode.get(nd.id) || [];
      const exIds = exByNode.get(nd.id) || [];
      if (!blocks.length && !thIds.length && !exIds.length) continue;
      sections.push({
        id: `local_${nd.id}`,
        heading: `${nd.seq}. ${nd.question}`,
        blocks,
        threadIds: thIds,
        exampleIds: exIds,
        // 走 synthesis 锚点渲染：块旁不再重复挂小片，疑问统一收在下方折叠层，
        // 与 AI 整理稿的观感一致；「回到当时那一步」仍按 thread.id 跳转，不受影响。
        anchorType: "synthesis",
        anchorId: "local",
      });
    }

    const miscTh = thByNode.get(MISC) || [];
    const miscEx = exByNode.get(MISC) || [];
    if (miscTh.length || miscEx.length) {
      sections.push({
        id: "local_misc",
        heading: "其他疑问与例题",
        blocks: [],
        threadIds: miscTh,
        exampleIds: miscEx,
        anchorType: "synthesis",
        anchorId: "local",
      });
    }
    return sections;
  }

  // -------------------- 取材范围（收成明白卡 / 整章讲解前选料） --------------------
  function renderSynScope(t) {
    const box = $("syn-scope-box");
    if (!box) return;
    const nodes = t.nodes || [];
    const threads = t.threads || [];
    const exs = t.examples || [];
    if (!nodes.length && !threads.length && !exs.length) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const row = (kind, id, label, sub) => `
      <label class="syn-scope-item">
        <input type="checkbox" data-scope-kind="${kind}" value="${esc(id)}" checked>
        <span class="ssi-label">${fi(label)}</span>
        ${sub ? `<span class="ssi-sub">${esc(sub)}</span>` : ""}
      </label>`;
    $("syn-scope-nodes").innerHTML = nodes
      .map((n) => row("node", n.id, `${n.seq}. ${n.question}`, ""))
      .join("");
    const intentShort = { demo: "讲给我看", guided: "带我一步步做", self: "自己试" };
    $("syn-scope-threads").innerHTML =
      threads
        .map((th) => row("thread", th.id, th.title, th.quoteText ? `针对「${th.quoteText.slice(0, 16)}」` : ""))
        .join("") || `<div class="syn-scope-empty">这次没有追问记录。</div>`;
    $("syn-scope-examples").innerHTML =
      exs.map((ex) => row("example", ex.id, ex.title, intentShort[ex.intent] || "")).join("") ||
      `<div class="syn-scope-empty">这次没有做例题。</div>`;
    updateSynScopeCount();
  }

  function updateSynScopeCount() {
    const box = $("syn-scope-box");
    if (!box) return;
    const kinds = ["node", "thread", "example"];
    const tally = (kind) => {
      const all = box.querySelectorAll(`input[data-scope-kind="${kind}"]`).length;
      const on = box.querySelectorAll(`input[data-scope-kind="${kind}"]:checked`).length;
      return all ? (on === all ? `${all} 项` : `${on}/${all} 项`) : "无";
    };
    const label = { node: "syn-count-node", thread: "syn-count-thread", example: "syn-count-example" };
    for (const k of kinds) {
      const el = $(label[k]);
      if (el) el.textContent = tally(k);
    }
    const hint = $("syn-scope-hint");
    if (hint) {
      const total = kinds.reduce((s, k) => s + box.querySelectorAll(`input[data-scope-kind="${k}"]`).length, 0);
      const on = kinds.reduce((s, k) => s + box.querySelectorAll(`input[data-scope-kind="${k}"]:checked`).length, 0);
      hint.textContent = on === total ? "默认全部" : `已选 ${on}/${total} 项`;
    }
  }

  // 收起面板时返回 null，等于「全量」——不让默认值意外变成「一条都不选」。
  function collectSynScope() {
    const box = $("syn-scope-box");
    if (!box || box.hidden) return null;
    const pick = (kind) =>
      Array.from(box.querySelectorAll(`input[data-scope-kind="${kind}"]:checked`)).map((i) => i.value);
    const mat = $("syn-scope-materials");
    return {
      nodeIds: pick("node"),
      threadIds: pick("thread"),
      exampleIds: pick("example"),
      includeMaterials: mat ? mat.checked : true,
    };
  }

  function renderStageReview() {
    const t = state.task;
    if (!t) return;
    const isPoint = t.mode === "point";
    $("review-page-heading").textContent = isPoint ? "单点明白卡" : "整章三层讲解";
    $("review-page-desc").textContent = isPoint
      ? "把刚才弄懂的核心结论、适用边界、你追问透的卡点与微例题收在一页卡片里，随时复盘或继续追问。"
      : "连贯正文按知识内在逻辑串起，你问过的关键疑问与做过的例题直接挂在对应段落旁；支持按你的要求重新压缩或继续划词追问。";
    $("syn-instruction").placeholder = isPoint
      ? "可选整理要求，如：突出判断条件和易错符号对比"
      : "可选整理要求，如：推导保留，我已经会的计算步骤压缩；最后给我一页考前回顾";

    renderSynScope(t);

    const syns = t.syntheses || [];
    const area = $("review-content-area");
    const localSections = buildLocalSections(t);
    let latest = syns[0];
    let localNotice = "";
    if (!latest) {
      if (!localSections.length) {
        area.innerHTML = `<div class="block empty">还没有可排版的讲解内容。先在上面「逐问学习」里聊上两轮，这里会自动把讲过的内容排成一份文档；也可以点上方「AI 精排」让模型重新组织一版。</div>`;
        return;
      }
      // 没有 AI 整理稿时直接给本地成稿：秒出、零额度，不用等模型。
      latest = { id: "local", sections: localSections, cheatSheet: "", isLocal: true };
      localNotice = `<div class="local-draft-notice">
        📄 <strong>这是本地排版稿</strong>：按你刚才的学习顺序直接成稿，不调用 AI、不等模型，公式与你问过的疑问都已挂好。
        想让正文更连贯（合并重复、补过渡、按你的要求压缩），点上方「AI 精排」再重排一版。
      </div>`;
    }
    const thMap = new Map((t.threads || []).map((x) => [x.id, x]));
    const exMap = new Map((t.examples || []).map((x) => [x.id, x]));

    const secsHtml = (latest.sections || [])
      .map((sec) => {
        const linkedThreads = (sec.threadIds || []).map((id) => thMap.get(id)).filter(Boolean);
        const linkedExamples = (sec.exampleIds || []).map((id) => exMap.get(id)).filter(Boolean);

        const doubtsLayer = linkedThreads.length
          ? `<div class="review-attached-layer">
               <div class="sub-head">💬 我在这部分问过的疑问（可展开或跳回发生原位）：</div>
               ${linkedThreads
                 .map(
                   (th) => `
                 <details class="source-chunk-box">
                   <summary style="cursor:pointer;font-weight:600;color:var(--learn-accent)">
                     ${fi(th.title || safeSlice(th.quoteText, 26))} — <span class="muted" style="font-weight:400">${fi(th.takeaway)}</span>
                   </summary>
                   <div style="margin-top:8px">
                     <div class="muted small-note">当时选中的原文：「${fi(th.quoteText)}」
                       <button type="button" class="link-btn" data-jump-origin="${esc(th.id)}">回到当时那一步 ↗</button>
                     </div>
                   </div>
                 </details>`
                 )
                 .join("")}
             </div>`
          : "";

        const exLayer = linkedExamples.length
          ? `<div class="review-attached-layer">
               <div class="sub-head">📐 配套例题：</div>
               ${linkedExamples
                 .map(
                   (ex) => `
                 <div class="source-chunk-box">
                   <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
                     <strong>${fi(ex.title)}</strong>
                     <button type="button" class="link-btn" data-pick-example="${esc(ex.id)}">打开例题完整步骤 →</button>
                   </div>
                   <div class="prose-content" style="margin-top:4px">${renderMarkdown(ex.stem)}</div>
                 </div>`
                 )
                 .join("")}
             </div>`
          : "";

        return `
          <article class="review-sec-card">
            <h3>${fi(sec.heading)}</h3>
            ${sec.fromRecord ? '<p class="muted small-note">本节从原学习记录补入。</p>' : ""}
            ${renderAddressableBlocks(sec.blocks || [], sec.anchorType || "synthesis", sec.anchorId || latest.id)}
            ${doubtsLayer}
            ${exLayer}
          </article>`;
      })
      .join("");

    const cheatHtml = latest.cheatSheet
      ? `<article class="review-sec-card cheat-sheet-card">
           <h3>⚡ ${isPoint ? "30 秒速查判据" : summaryQuickTitle(latest)}</h3>
           <div class="prose-content">${renderMarkdown(latest.cheatSheet)}</div>
         </article>`
      : "";

    area.innerHTML = localNotice + secsHtml + cheatHtml;
  }

  // -------------------- 打印 / 存为 PDF：把回顾内容拼成一份自包含文档 --------------------
  // 为什么不用「长图」：html2canvas 一类库要么依赖海外 CDN、要么对本地公式排版
  // （.math-frac 的 flex 上下分式）还原不可靠。打印视图复用同一套 renderMarkdown，
  // 排版与页面所见一致，且零外部依赖；手机端可在系统打印面板里「存为 PDF」。
  const PRINT_STYLE = `
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 34px 18px 56px;
      background: #f6f4ef; color: #23201b;
      /* 打印稿就是"论文"，字体必须跟页面正文一致：西文 Times New Roman + 中文宋体 */
      font-family: "Times New Roman", "SimSun", "Songti SC", "STSong",
                   "Source Han Serif SC", "Noto Serif SC", serif;
      font-size: 15px; line-height: 1.78;
      -webkit-text-size-adjust: 100%;
    }
    .paper {
      max-width: 760px; margin: 0 auto; background: #fff;
      border: 1px solid #e6e1d7; border-radius: 14px;
      padding: 34px 40px 40px;
      box-shadow: 0 10px 30px rgba(60, 48, 30, .08);
    }
    .paper-head { border-bottom: 2px solid #23201b; padding-bottom: 14px; margin-bottom: 22px; }
    .paper-kind { font-size: 12px; letter-spacing: .18em; text-transform: uppercase; color: #9a8f7c; }
    h1 { font-size: 25px; line-height: 1.35; margin: 8px 0 6px; font-weight: 700; }
    .paper-meta { font-size: 12.5px; color: #8a8073; }
    .lead {
      margin: 0 0 22px; padding: 12px 16px; border-left: 3px solid #b08a4a;
      background: #faf7f0; border-radius: 0 8px 8px 0; color: #4a4238;
    }
    h2 {
      font-size: 18px; margin: 28px 0 12px; padding-bottom: 6px;
      border-bottom: 1px solid #eae4d8; break-after: avoid; page-break-after: avoid;
    }
    h3 { font-size: 16px; margin: 18px 0 8px; break-after: avoid; page-break-after: avoid; }
    p { margin: 0 0 12px; }
    ul, ol { margin: 0 0 12px; padding-left: 22px; }
    li { margin-bottom: 5px; }
    blockquote {
      margin: 0 0 12px; padding: 8px 14px; border-left: 3px solid #d8cfbd;
      background: #faf8f3; color: #574f43;
    }
    code {
      font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
      font-size: .92em; background: #f3efe6; padding: 1px 5px; border-radius: 4px;
    }
    pre {
      background: #f7f4ec; border: 1px solid #eae4d8; border-radius: 8px;
      padding: 12px 14px; overflow-x: auto; font-size: .9em;
    }
    pre code { background: none; padding: 0; }
    table { width: 100%; border-collapse: collapse; margin: 0 0 14px; font-size: .95em; }
    th, td { border: 1px solid #e6e1d7; padding: 7px 10px; text-align: left; vertical-align: top; }
    th { background: #f7f4ec; font-weight: 600; }
    sup { font-size: .72em; }
    .math-inline { font-family: "Cambria Math", "Times New Roman", serif; font-size: 1.04em; padding: 0 2px; }
    .math-display {
      display: block; margin: 10px 0; padding: 10px 14px; border-radius: 9px;
      background: #faf8f3; border: 1px solid #eae4d8;
      font-family: "Cambria Math", "Times New Roman", serif; font-size: 1.08em;
      overflow-x: auto;
    }
    .math-frac {
      display: inline-flex; flex-direction: column; align-items: center;
      vertical-align: middle; margin: 0 3px; font-size: .92em; line-height: 1.15;
    }
    .math-frac > .num { border-bottom: 1px solid currentColor; padding: 0 3px 1px; }
    .math-frac > .den { padding: 1px 3px 0; }
    .math-sqrt { display: inline-flex; align-items: flex-start; }
    .math-sqrt > .math-radicand { border-top: 1px solid currentColor; padding: 1px 3px 0; margin-left: 1px; }
    .math-root-idx { font-size: .66em; line-height: 1; margin-right: -3px; transform: translateY(-1px); }
    .math-cases { display: inline-flex; align-items: center; gap: 2px; vertical-align: middle; }
    .math-cases-brace { font-size: 2.2em; line-height: .9; font-weight: 300; transform: scaleY(1.12); }
    .math-cases-body { display: inline-flex; flex-direction: column; gap: 3px; }
    .math-case-row { display: flex; align-items: baseline; gap: 12px; }
    .math-case-cond { color: #7a7065; }
    .math-matrix { display: inline-flex; align-items: center; gap: 3px; vertical-align: middle; }
    .math-mdelim { font-size: 1.7em; line-height: 1; font-weight: 300; }
    .math-mgrid { display: inline-flex; flex-direction: column; gap: 3px; }
    .math-mrow { display: flex; gap: 14px; }
    .math-mcell { min-width: 1.1em; text-align: center; }
    .math-lines { display: inline-flex; flex-direction: column; gap: 3px; vertical-align: middle; }
    .math-line { display: block; }
    .math-text { font-family: inherit; font-style: normal; }
    .math-op { font-style: normal; padding-right: 1px; }
    .math-bigop { font-size: 1.24em; vertical-align: -.08em; }
    .math-align { display: inline-block; width: .5em; }
    .math-overline, .math-bar { text-decoration: overline; }
    .math-underline { text-decoration: underline; }
    .cite { font-size: .78em; color: #8a8073; white-space: nowrap; }
    .thread {
      margin: 0 0 12px; padding: 10px 14px; border: 1px solid #eae4d8;
      border-radius: 10px; background: #fdfbf7; break-inside: avoid; page-break-inside: avoid;
    }
    .thread-q { font-weight: 600; color: #23201b; }
    .thread-a { color: #4a4238; }
    .thread-a::before { content: "→ "; color: #b08a4a; }
    .cheat {
      margin-top: 26px; padding: 16px 18px; border: 1px dashed #c9bda4;
      border-radius: 12px; background: #faf7f0; break-inside: avoid; page-break-inside: avoid;
      /* 口诀是"要背下来的话"，跟正文区分开：楷体 */
      font-family: "Times New Roman", "Kaiti SC", "KaiTi", "STKaiti", "楷体", serif;
    }
    .cheat h2 { margin-top: 0; border-bottom: none; font-size: 16px; }
    .paper-foot {
      margin-top: 30px; padding-top: 12px; border-top: 1px solid #eae4d8;
      font-size: 12px; color: #9a8f7c; display: flex; justify-content: space-between; gap: 12px;
    }
    .bar {
      position: sticky; top: 0; z-index: 9; max-width: 760px; margin: 0 auto 18px;
      display: flex; gap: 10px; justify-content: flex-end;
    }
    .bar button {
      font: inherit; font-size: 14px; padding: 9px 18px; border-radius: 9px; cursor: pointer;
      border: 1px solid #d6cdb9; background: #fff; color: #23201b;
    }
    .bar button.primary { background: #23201b; border-color: #23201b; color: #fff; }
    @media print {
      @page { size: A4; margin: 12mm 10mm; }
      /* body 再留一层薄内边距：部分查看器（尤其手机内置打印）不认 @page margin，
         只靠它会把标题和页脚直接切在纸边。两层叠加后左右约 12mm，正常观感。 */
      body { background: #fff; padding: 3mm 2mm; font-size: 12pt; line-height: 1.7; }
      .paper { max-width: none; border: none; border-radius: 0; padding: 0; box-shadow: none; }
      .bar { display: none !important; }
      .math-display, .cheat, .thread { background: #fff; }
      a { color: inherit; text-decoration: none; }
      /* 长稿别让章节标题孤零零落在页底 */
      h1, h2, h3 { break-after: avoid; page-break-after: avoid; }
      .paper-foot { break-inside: avoid; page-break-inside: avoid; }
    }
  `;

  function printBlockHtml(blocks) {
    return renderScopedGroups(blocks,
      (block) => `<div class="prose-content">${renderMarkdown(block.text || "")}</div>`,
      {legacy: Boolean(state.task?.materials?.length), fold: false});
  }

  const summaryQuickTitle = (synthesis) => synthesis?.instruction?.includes("考前") ? "考前速览" : "核心速查";

  function buildPrintDoc() {
    const t = state.task;
    if (!t) return "";
    const isPoint = t.mode === "point";
    const syns = t.syntheses || [];
    const latest = syns[0] || null;
    const thMap = new Map((t.threads || []).map((x) => [x.id, x]));
    const exMap = new Map((t.examples || []).map((x) => [x.id, x]));

    let body = "";
    if (latest) {
      body = (latest.sections || [])
        .map((sec) => {
          const ths = (sec.threadIds || []).map((id) => thMap.get(id)).filter(Boolean);
          const exs = (sec.exampleIds || []).map((id) => exMap.get(id)).filter(Boolean);
          const thHtml = ths.length
            ? `<h3>我在这部分问过的疑问</h3>` +
              ths
                .map(
                  (th) =>
                    `<div class="thread"><div class="thread-q">${fi(th.title || th.quoteText)}</div>` +
                    `<blockquote>「${fi(th.quoteText)}」</blockquote>` +
                    `<div class="thread-a">${renderMarkdown(th.takeaway || "")}</div></div>`
                )
                .join("")
            : "";
          const exHtml = exs.length
            ? `<h3>配套例题</h3>` +
              exs
                .map((ex) => {
                  const steps = (ex.steps || [])
                    .map((st, i) => `<li>${printBlockHtml(exampleStepBlocks(st, i))}</li>`)
                    .join("");
                  return (
                    `<div class="thread"><div class="thread-q">${fi(ex.title)}</div>` +
                    `<div>${scopeBadge(ex.learningSource || {}, Boolean(t.materials?.length))}${renderMarkdown(ex.stem || "")}</div>` +
                    (steps ? `<ol>${steps}</ol>` : "") +
                    `</div>`
                  );
                })
                .join("")
            : "";
          return `<h2>${fi(sec.heading)}</h2>${printBlockHtml(sec.blocks)}${thHtml}${exHtml}`;
        })
        .join("");
    } else {
      // 还没生成整理稿：退化成「按主线问题顺读」，至少保证导出的东西能看。
      body = (t.nodes || [])
        .map((nd) => {
          const said = (nd.messages || [])
            .filter((m) => m.role === "assistant")
            .map((m) => printBlockHtml(m.blocks))
            .join("");
          return `<h2>${nd.seq}. ${fi(nd.question)}</h2>${said}`;
        })
        .join("");
    }

    const cheat = latest && latest.cheatSheet
      ? `<section class="cheat"><h2>${isPoint ? "30 秒速查判据" : summaryQuickTitle(latest)}</h2>${renderMarkdown(latest.cheatSheet)}</section>`
      : "";

    const lead = t.taskBrief ? `<div class="lead">${renderMarkdown(t.taskBrief)}</div>` : "";
    const kind = isPoint ? "单点明白卡" : "整章讲解";
    const today = new Date().toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric" });
    const mats = (t.materials || []).length;
    let katexCss = "";
    try {
      for (const ss of Array.from(document.styleSheets || [])) {
        if (ss.href && ss.href.includes("katex")) {
          katexCss = Array.from(ss.cssRules || []).map((r) => r.cssText).join("\n");
          break;
        }
      }
    } catch (_e) {
      katexCss = "";
    }

    return (
      `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">` +
      `<meta name="viewport" content="width=device-width,initial-scale=1">` +
      `<title>${esc(taskLabel(t))} · ${kind}</title>` +
      `<style>${katexCss}\n${PRINT_STYLE}</style></head><body>` +
      `<div class="bar"><button type="button" class="primary" id="btn-do-print">打印 / 存为 PDF</button>` +
      `<button type="button" id="btn-do-close">关闭</button></div>` +
      `<div class="paper">` +
      `<div class="paper-head"><div class="paper-kind">精通 · ${kind}</div>` +
      `<h1>${fi(taskLabel(t))}</h1>` +
      `<div class="paper-meta">${today}${mats ? ` · 参考 ${mats} 份资料` : ""}</div></div>` +
      lead +
      body +
      cheat +
      `<div class="paper-foot"><span>由「精通」整理</span><span>work.dayc.top/learn</span></div>` +
      `</div>` +
      `<script>document.getElementById("btn-do-print").onclick=function(){window.print()};` +
      `document.getElementById("btn-do-close").onclick=function(){window.close()};</script>` +
      `</body></html>`
    );
  }

  // -------------------- 明白卡 → 笔记 --------------------
  async function openNoteSaveDialog() {
    if (!state.task) return;
    // 本地排版稿不是「明白卡」——它是原样串起来的讲解，存进笔记只会得到一份没收敛的流水账。
    if (!(state.task.syntheses || []).length) {
      toast("还没有生成明白卡，先点上方「AI 精排」生成一版再存入笔记。", 3600);
      $("syn-instruction").focus();
      return;
    }
    const dlg = $("note-save-dialog");
    const sel = $("note-save-shelf");
    $("note-save-msg").textContent = "";
    try {
      const shelves = noteShelves(await loadNoteTree(true));
      sel.replaceChildren();
      for (const shelf of shelves) sel.add(new Option(shelf.label, shelf.id));
      if (!shelves.length) sel.add(new Option("保存时自动创建默认分区", ""));
      $("note-save-desc").textContent =
        state.task.mode === "point"
          ? "把这张单点明白卡存成一条便签，之后可以在笔记页继续编辑、加标签、跨任务检索。"
          : "把这份整章讲解存成一条便签，之后可以在笔记页继续编辑、加标签、跨任务检索。";
      dlg.showModal();
    } catch (err) {
      toast(err.message);
    }
  }

  async function saveCardToNote() {
    if (!state.task) return;
    const btn = $("btn-note-save-confirm");
    const msg = $("note-save-msg");
    btn.disabled = true;
    msg.textContent = "正在存入…";
    try {
      const res = await api(`/api/tasks/${encodeURIComponent(state.task.id)}/card-to-note`, {
        method: "POST",
        body: { shelfId: $("note-save-shelf").value || "" },
      });
      $("note-save-dialog").close();
      toast(`已存入笔记：${res.note.title}`, 3000);
      // 顶栏笔记角标是从笔记树的总数来的，存完不刷一次就会停在旧数字，
      // 用户会以为没存进去（再去记一条才发现是 2）。
      loadNoteTree(true).catch(() => {});
    } catch (err) {
      msg.textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  }

  function openPrintView() {
    if (!state.task) return;
    const html = buildPrintDoc();
    if (!html) return;
    const url = URL.createObjectURL(new Blob([html], { type: "text/html;charset=utf-8" }));
    const win = window.open(url, "_blank");
    // 被弹窗拦截时退化成当前页下载，至少不让用户白点一下。
    if (!win) {
      const a = document.createElement("a");
      a.href = url;
      a.download = `${(taskLabel(state.task) || "精通").replace(/[\\/:*?"<>|]/g, "_")}.html`;
      document.body.appendChild(a);
      a.click();
      a.remove();
    }
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }

  // -------------------- 右侧情境栏：就地追问 & 我的疑问 & 原资料核对 --------------------
  function syncDrawerVisibility() {
    const shell = $("view-workspace");
    const drawer = $("ws-right-drawer");
    drawer.hidden = !state.drawerOpen;
    shell.classList.toggle("has-drawer", state.drawerOpen);
    $("mobile-drawer-backdrop").hidden = !state.drawerOpen;
    for (const tab of ["sources", "thread", "doubts"]) {
      $(`btn-mobile-${tab}`).setAttribute("aria-expanded", String(state.drawerOpen && state.drawerTab === tab));
    }

    for (const tab of ["thread", "doubts", "notes", "sources"]) {
      $(`tab-btn-${tab}`).classList.toggle("is-active", state.drawerTab === tab);
      $(`drawer-pane-${tab}`).hidden = state.drawerTab !== tab;
    }
    if (!state.drawerOpen || state.drawerTab !== "notes") closeDrawerNotePicker();
    if (state.drawerOpen) {
      if (state.drawerTab === "thread") {
        if (!state.threadBusy) renderThreadDrawerPane();
      } else if (state.drawerTab === "doubts") renderDoubtsDrawerPane();
      else if (state.drawerTab === "notes") renderNotesDrawerPane();
      else if (state.drawerTab === "sources") renderSourcesDrawerPane();
    }
  }

  function openDrawer(tab) {
    closeMobileQuestion();
    state.drawerOpen = true;
    state.drawerTab = tab;
    syncDrawerVisibility();
  }

  function startInlineThreadDraft(anchor) {
    if (state.threadBusy) {
      toast("当前有一条追问正在回答中，请稍候或先点停止");
      openDrawer("thread");
      return;
    }
    const threads = state.task?.threads || [];
    const matching = threads.filter((th) =>
      th.anchorType === anchor.anchorType && th.anchorId === anchor.anchorId &&
      th.anchorBlock === anchor.anchorBlock && th.quoteText === anchor.quoteText.trim());
    const existing = matching.find((th) => th.id === state.activeThreadId) ||
      [...matching].sort((a, b) => (b.updated || 0) - (a.updated || 0))[0];
    state.activeThreadId = existing?.id || "";
    state.draftThreadAnchor = existing ? null : anchor;
    if (existing) saveCursorQuietly({ threadId: existing.id });
    openDrawer("thread");
    if (!window.matchMedia("(max-width: 780px)").matches) {
      setTimeout(() => $("thread-ask-input").focus(), 40);
    }
  }

  function renderThreadDrawerPane() {
    const t = state.task;
    if (!t) return;
    if ($("thread-extension-option")) {
      $("thread-extension-option").hidden = !t.materials?.length || t.learningScope?.policy === "extend";
    }
    const activeTh = state.activeThreadId ? (t.threads || []).find((x) => x.id === state.activeThreadId) : null;
    const anchor = activeTh
      ? {
          anchorType: activeTh.anchorType,
          anchorId: activeTh.anchorId,
          anchorBlock: activeTh.anchorBlock,
          quoteText: activeTh.quoteText,
        }
      : state.draftThreadAnchor;

    if (!anchor) {
      $("thread-empty-guide").hidden = false;
      $("thread-active-box").hidden = true;
      return;
    }

    $("thread-empty-guide").hidden = true;
    $("thread-active-box").hidden = false;
    $("btn-thread-example").hidden = !(activeTh?.messages || []).some((message) => message.role === "assistant");
    // 引用块也要走行内渲染：原文里带 $U=f(I)$、**等效**、【出处：…】的片段
    // 直接塞 textContent 会把标记原样露出来，看着像没渲染完的半成品。
    const quoteStash = [];
    $("thread-quote-text").innerHTML = window.LearnCore.formatInline(anchor.quoteText, quoteStash);

    const msgBox = $("thread-messages");
    const newReplyButton = $("btn-thread-new-reply");
    if (activeTh && (activeTh.messages || []).length) {
      const msgs = activeTh.messages;
      let lastAsstIdx = -1;
      for (let i = msgs.length - 1; i >= 0; i--) {
        if (msgs[i].role === "assistant") {
          lastAsstIdx = i;
          break;
        }
      }
      msgBox.innerHTML = msgs
        .map((m, idx) => {
          const isUser = m.role === "user";
          const rawBody = m.content || (m.blocks || []).map((b) => b.text).join("\n\n");
          const bodyHtml = isUser ? fi(m.content) : renderMarkdown(rawBody);
          const imgHtml = m.imageRel ? `<img class="msg-attached-img" src="/learn/api/files/${esc(m.imageRel)}" alt="追问附图">` : "";
          const isLastAsst = !isUser && idx === lastAsstIdx;
          const isTrunc = isLastAsst && looksTruncatedReply(rawBody);
          const footHtml = isLastAsst
            ? `<div class="msg-foot-actions">
                 ${isTrunc ? '<span class="trunc-warn">⚠ 回答似乎未写完</span>' : ""}
                 <button type="button" class="link-btn regen-btn" data-retypeset-now="1" title="纯前端一键修复公式定界符与段落排版（不调用 AI、不耗额度）">✨ 重新排版</button>
                 <button type="button" class="link-btn regen-btn" data-regen-thread="${esc(activeTh.id)}">↻ ${isTrunc ? "重新生成完整回答" : "重新生成"}</button>
               </div>`
            : "";
          const threadBlocks = !isUser && m.blocks?.length
            ? renderScopedGroups(m.blocks,
                (b) => `<div data-learn-reference-block="${esc(b.id)}">${renderMarkdown(b.text)}</div>`,
                {legacy: Boolean(t.materials?.length)})
            : bodyHtml;
          const record = isUser ? "" : window.LearnRecords.renderReference(m);
          return `<div class="thread-msg ${isUser ? "is-user" : "is-assistant"}" data-learn-message-id="${esc(m.id)}"><strong class="thread-speaker">${isUser ? "我" : "AI"}</strong><div class="prose-content">${threadBlocks}</div>${record}${imgHtml}${footHtml}${isUser ? "" : renderExampleTurn(m, activeTh.id)}</div>`;
        })
        .join("");
      $("thread-return-bar").hidden = false;
      $("thread-ask-input").placeholder = "还不清楚？继续顺着这条支线追问…";
    } else {
      msgBox.innerHTML = `<div class="muted small-note">直接写下你对上面这句原文或这一步推导的疑问（例如：为什么是短路？受控源也这样吗？）。</div>`;
      $("thread-return-bar").hidden = true;
      $("thread-ask-input").placeholder = "问问为什么这样写、符号代表什么…";
    }
    if (!replyJumpTarget(newReplyButton, msgBox)) newReplyButton.hidden = true;
  }

  function renderDoubtsDrawerPane() {
    const t = state.task;
    if (!t) return;
    const q = ($("doubt-search-input").value || "").trim().toLowerCase();
    const list = (t.threads || []).filter((th) => {
      if (!q) return true;
      const hay = `${th.title} ${th.quoteText} ${th.takeaway}`.toLowerCase();
      return hay.includes(q);
    });

    const box = $("doubt-all-list");
    if (!list.length) {
      box.innerHTML = `<div class="drawer-empty">${q ? "没有匹配的追问记录。" : "还没有追问记录。在正文选中任意句子即可发起就地追问。"}</div>`;
      return;
    }

    box.innerHTML = list
      .map((th) => {
        // 疑问列表里公式不少（$\overline{U}_{oc}$ 之类），一律走行内渲染，
        // 否则按钮上会露出一串原始 $ 和反斜杠命令。
        return `
        <button type="button" class="thread-pill ${th.status === "parked" ? "is-parked" : ""}" data-jump-origin="${esc(th.id)}">
          <div class="thread-pill-main">
            <div class="thread-pill-title">${th.status === "parked" ? "⏳ " : "💬 "}${fi(th.title || safeSlice(th.quoteText, 24))}</div>
            <div class="thread-pill-takeaway">原文：「${fi(safeSlice(th.quoteText, 38))}」</div>
            ${th.takeaway ? `<div class="thread-pill-takeaway"><strong>结论：</strong>${fi(th.takeaway)}</div>` : ""}
          </div>
          <span class="summary-caret">回原位 ↗</span>
        </button>`;
      })
      .join("");
  }

  // -------------------- 右侧抽屉：笔记（学习途中随手记） --------------------
  async function loadNoteTree(force = false) {
    if (state.noteTree && !force) return state.noteTree;
    const data = await api("/api/notes/tree");
    state.noteTree = data;
    if (!state.noteJournal && data.owner) state.noteJournal = window.NoteSafety.journal(data.owner, "drawer");
    const total = Number(data.total || 0);
    const badge = $("header-note-count");
    if (badge) {
      badge.hidden = total === 0;
      badge.textContent = String(total);
    }
    return data;
  }

  function recentNoteKey(taskId) {
    const owner = state.noteTree?.owner;
    return owner && taskId ? `learn.notes.recent.${encodeURIComponent(owner)}.${encodeURIComponent(taskId)}` : "";
  }

  function recentDrawerNote(taskId) {
    const key = recentNoteKey(taskId);
    try {
      if (key) return localStorage.getItem(key) || state.recentNoteByTask.get(taskId) || "";
    } catch (_) {}
    return state.recentNoteByTask.get(taskId) || "";
  }

  function rememberDrawerNote(taskId, noteId) {
    if (!taskId) return;
    state.recentNoteByTask.set(taskId, noteId);
    const key = recentNoteKey(taskId);
    try {
      if (key && noteId) localStorage.setItem(key, noteId);
      else if (key) localStorage.removeItem(key);
    } catch (_) {}
  }

  function setNoteShelfOptions(select, shelves, selected, emptyLabel) {
    select.replaceChildren();
    if (!selected) select.add(new Option(emptyLabel, ""));
    for (const shelf of shelves) select.add(new Option(shelf.label, shelf.id));
    select.value = selected;
    select.disabled = !shelves.length;
  }

  function renderNotePathSelects() {
    if (!state.noteTree) return;
    const shelves = noteShelves(state.noteTree);
    const selected = shelves.some((shelf) => shelf.id === state.noteLastShelfId)
      ? state.noteLastShelfId
      : (state.noteId ? "" : (shelves[0]?.id || ""));
    setNoteShelfOptions($("note-path-shelf"), shelves, selected, state.noteId ? "请选择子笔记库" : "保存时自动创建默认分区");
  }

  function syncDrawerNoteLink() {
    const link = $("note-open-library");
    link.hidden = !state.noteId && (!state.noteSave?.pending() ||
      (state.noteEditor.isEmpty() && !$("note-title-input").value.trim()));
    link.href = state.noteId ? `/learn/notes?note=${encodeURIComponent(state.noteId)}` : "/learn/notes";
  }

  async function openDrawerNoteInLibrary(event) {
    if (!state.noteSave?.pending()) return;
    event.preventDefault();
    const noteId = state.noteId;
    // Reserve the new tab while the click still permits opening it.
    const tab = window.open("about:blank", "_blank");
    if (!tab) {
      toast("浏览器拦截了新标签页，请允许后重试。");
      return;
    }
    tab.opener = null;
    const saved = await state.noteSave.flush();
    const savedId = noteId || state.noteId;
    if (!saved || !savedId) {
      tab.close();
      return;
    }
    tab.location.replace(`/learn/notes?note=${encodeURIComponent(savedId)}`);
  }

  function drawerNoteDraft() {
    const src = state.noteSource || {};
    return { id: state.noteId, kind: state.noteKind, title: $("note-title-input").value, tags: state.noteTags,
      shelfId: $("note-path-shelf").value, blocks: state.noteEditor.getBlocks(), sourceLabel: src.label || "",
      taskId: src.taskId || state.noteTaskId, nodeId: src.nodeId || "", threadId: src.threadId || "" };
  }

  function renderDrawerNoteStatus(status, error) {
    if ((status === "pending" || status === "saving" || status === "error") && state.noteEditor) {
      state.noteJournal?.write(drawerNoteDraft());
    }
    if (status === "saved" || status === "idle") state.noteJournal?.clear();
    const conflict = status === "error" && (error?.status === 409 || error?.status === 404);
    $("btn-note-conflict-copy").hidden = !conflict;
    $("btn-note-conflict-latest").hidden = !conflict || !state.noteId;
    const hint = $("note-pane-hint");
    hint.dataset.saveStatus = status;
    hint.textContent = ({ pending: "等待自动保存…", saving: "正在保存…", saved: "已保存", idle: "输入后自动保存",
      error: `保存失败，改动仍在编辑器中。 ${error?.message || ""}` })[status] || "";
    $("btn-note-save-retry").hidden = status !== "error" || (conflict && Boolean(state.noteId));
    syncDrawerNoteLink();
  }

  function closeDrawerNotePicker(restoreFocus = false) {
    const picker = $("note-picker");
    if (!picker || picker.hidden) return;
    picker.hidden = true;
    clearTimeout(state.notePickerTimer);
    state.notePickerListRequest++;
    state.notePickerOpenRequest++;
    const button = $("btn-note-open");
    button.setAttribute("aria-expanded", "false");
    if (restoreFocus) button.focus();
  }

  function searchDrawerNotes(delay = 0, offset = 0, limit = 100) {
    const request = ++state.notePickerListRequest;
    const status = $("note-picker-status");
    const list = $("note-picker-list");
    const query = $("note-picker-search").value.trim();
    clearTimeout(state.notePickerTimer);
    const moreButton = list.querySelector("[data-note-more]");
    if (!offset) list.replaceChildren();
    else if (moreButton) moreButton.disabled = true;
    const params = new URLSearchParams({ q: query, offset, limit });
    if (offset && state.notePickerSnapshot) params.set("snapshot", state.notePickerSnapshot);
    status.textContent = "正在查找笔记…";
    state.notePickerTimer = setTimeout(async () => {
      try {
        const data = await api(`/api/notes?${params}`);
        if (request !== state.notePickerListRequest) return;
        moreButton?.remove();
        state.notePickerSnapshot = data.snapshot;
        status.textContent = data.notes.length ? "" : (query ? "没有找到匹配的笔记。" : "还没有已保存的笔记。");
        for (const note of data.notes) {
          const button = document.createElement("button");
          button.type = "button";
          button.dataset.pickNote = note.id;
          button.setAttribute("aria-current", String(note.id === state.noteId));
          const path = document.createElement("small");
          path.textContent = `${noteKindLabel(note.kind)}${note.shelfName ? ` · ${note.libraryName} / ${note.shelfName}` : ""}`;
          button.append(note.title || "无标题", path);
          const excerpt = window.LearnCore.noteMatchExcerpt(note.content, query);
          if (excerpt) {
            const preview = document.createElement("small");
            preview.textContent = excerpt;
            button.append(preview);
          }
          list.append(button);
        }
        if (data.hasMore) {
          const more = document.createElement("button"); more.type = "button";
          more.textContent = "加载更多笔记"; more.dataset.noteMore = data.nextOffset; list.append(more);
        }
      } catch (error) {
        if (request !== state.notePickerListRequest) return;
        if (error.status === 409 && offset) {
          searchDrawerNotes(0, 0, Math.min(300, offset + 100));
          return;
        }
        if (moreButton) moreButton.disabled = false;
        status.textContent = error.message;
      }
    }, delay);
  }

  async function openDrawerSavedNote(noteId, { restoring = false } = {}) {
    const ed = ensureNoteEditor();
    const taskId = state.task?.id || "";
    const request = ++state.notePickerOpenRequest;
    const current = () => request === state.notePickerOpenRequest && taskId === (state.task?.id || "");
    const status = $("note-picker-status");
    if (state.noteBusy) {
      status.textContent = "排版完成后即可切换笔记。";
      return;
    }
    status.textContent = "正在打开笔记…";
    try {
      if (!(await state.noteSave.flush())) throw new Error("当前笔记保存失败，请重试后再切换。");
      if (!current()) return;
      const [{ note }] = await Promise.all([api(`/api/notes/${encodeURIComponent(noteId)}`), loadNoteTree(!restoring)]);
      if (!(await state.noteSave.flush())) throw new Error("当前笔记保存失败，请重试后再切换。");
      if (!current() || state.noteBusy) return;
      if (state.noteId !== note.id || state.noteTaskId !== taskId || note.revision > state.noteRevision) {
        loadDrawerNote(note);
      }
      rememberDrawerNote(taskId, note.id);
      renderNotesDrawerPane();
      renderDrawerNoteStatus("saved");
      $("note-pane-operation").textContent = "";
      $("note-outline").open = false;
      closeDrawerNotePicker();
      if (!restoring) ed.focusEnd();
      return true;
    } catch (error) {
      if (!current()) return;
      if (restoring) throw error;
      status.textContent = error.message;
    }
  }

  function loadDrawerNote(note) {
    state.noteCreation.reset();
    state.noteId = note.id;
    state.noteKind = note.kind;
    state.noteTags = note.tags || "";
    state.noteRevision = note.revision;
    state.noteLastShelfId = note.shelfId;
    state.noteSource = { label: note.sourceLabel, taskId: note.taskId, nodeId: note.nodeId, threadId: note.threadId };
    state.noteTaskId = state.task?.id || "";
    $("note-title-input").value = note.title || "";
    state.noteEditor.loadNote(note);
    state.noteSavedFields = {
      title: note.title || "", shelfId: note.shelfId, blocks: JSON.stringify(state.noteEditor.getBlocks()),
    };
    syncDrawerNoteUndo();
  }

  async function openLatestDrawerNote() {
    const id = state.noteId;
    if (!id || state.noteBusy) return;
    const button = $("btn-note-conflict-latest");
    button.disabled = true;
    try {
      const latest = await api(`/api/notes/${encodeURIComponent(id)}`)
        .then(({ note }) => note, (error) => { if (error.status !== 404) throw error; return null; });
      if (state.noteId !== id || state.noteBusy) return;
      if (!window.NoteSafety.keepDraft(state.noteTree?.owner, drawerNoteDraft())) return;
      if (!state.noteSave.releaseConflict()) return;
      state.noteJournal?.clear();
      closeDrawerNotePicker();
      if (latest) loadDrawerNote(latest);
      else {
        rememberDrawerNote(state.noteTaskId, "");
        await resetDrawerNote(state.task?.id || "", "");
      }
      renderNotesDrawerPane();
      renderDrawerNoteStatus(latest ? "saved" : "idle");
      $("note-pane-operation").textContent = "";
      $("note-outline").open = false;
      toast(latest ? "已打开最新版本。你的改动可在「恢复」中找回。" : "原笔记已不可用。你的改动可在「恢复」中找回。");
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  }

  // -------------------- 侧栏随手记：块编辑器 --------------------
  // 和 /learn/notes 用的是同一个 NoteEditor，不是「一个大 textarea」。
  // 学习途中记的东西公式密度很高，写完还得回笔记库再整理一遍等于记了两次。
  function ensureNoteEditor() {
    if (state.noteEditor) return state.noteEditor;
    const host = $("note-blocks");
    if (!host || !window.NoteEditor) return null;
    state.noteSave = window.NoteEditor.createAutosave(persistDrawerNote, renderDrawerNoteStatus);
    state.noteCreation = window.NoteEditor.createNoteSubmitter((body) => api("/api/notes", { method: "POST", body }));
    state.noteEditor = window.NoteEditor.create(host, {
      toast,
      writingSpace: true,
      outline: $("note-outline"),
      onChange: () => {
        state.noteSave.schedule();
        syncDrawerNoteUndo();
      },
      onPolishSelection: polishNoteDraft,
    });
    state.noteEditor.ensureBubble();
    return state.noteEditor;
  }

  function renderNotesDrawerPane() {
    $("note-kind-label").textContent = noteKindLabel(state.noteKind);
    const chip = $("note-source-chip");
    const src = state.noteSource;
    if (chip) {
      chip.hidden = !src?.label;
      chip.textContent = src?.label || "";
    }
    ensureNoteEditor();
    if (!state.noteTaskId) state.noteTaskId = state.task?.id || "";
    loadNoteTree()
      .then(() => renderNotePathSelects())
      .catch(() => {
        $("note-pane-hint").textContent = "笔记库加载失败，稍后重试即可；已写的内容不会丢。";
      });
  }

  function syncDrawerNoteUndo() {
    $("btn-note-undo").hidden = !state.noteEditor?.undoDepth();
  }

  async function resetDrawerNote(taskId, shelfId, kind = "sticky") {
    const ed = ensureNoteEditor();
    closeDrawerNotePicker();
    if (state.noteBusy || !(await state.noteSave.flush())) return false;
    if (taskId !== (state.task?.id || "")) return false;
    if (shelfId && !noteShelves(state.noteTree).some((shelf) => shelf.id === shelfId)) {
      throw new Error("所选子笔记库已不可用，请取消后重新选择。");
    }
    if (shelfId !== undefined) state.noteLastShelfId = shelfId;
    state.noteId = "";
    state.noteKind = kind;
    state.noteTags = "";
    state.noteRevision = 1;
    state.noteSavedFields = null;
    state.noteCreation.reset();
    state.noteTaskId = taskId;
    state.noteSource = null;
    $("note-title-input").value = "";
    $("note-pane-hint").textContent = "输入后自动保存";
    $("note-pane-hint").dataset.saveStatus = "idle";
    $("note-pane-operation").textContent = "";
    $("note-outline").open = false;
    ed.setBlocks([]);
    syncDrawerNoteLink();
    syncDrawerNoteUndo();
    return true;
  }

  // 打开当前任务的便签；新建或换任务时先保存正在编辑的便签。
  async function openNotesForSource(source) {
    const ed = ensureNoteEditor();
    const taskId = state.task?.id || "";
    if (state.noteTaskId !== taskId) {
      await loadNoteTree().catch(() => {});
      if (taskId !== (state.task?.id || "")) return false;
      const remembered = recentDrawerNote(taskId);
      if (remembered) {
        try {
          if (!(await openDrawerSavedNote(remembered, { restoring: true }))) return false;
        } catch (error) {
          if (error.status !== 404) {
            toast(error.message);
            return false;
          }
          rememberDrawerNote(taskId, "");
        }
      }
      if (state.noteTaskId !== taskId && !(await resetDrawerNote(taskId))) return false;
    }
    if (taskId !== (state.task?.id || "")) return false;
    if (!state.noteId && ed.isEmpty() && !$("note-title-input").value.trim()) {
      state.noteSource = source || null;
    }
    openDrawer("notes");
    ed.focusEnd();
    return true;
  }

  async function polishNoteDraft(selection) {
    const ed = ensureNoteEditor();
    const range = selection || ed?.getSelection();
    const request = ed.polishRequest($("note-title-input").value.trim(), range);
    if (request.content.trim().length < 4) {
      toast("先写几句，再让 AI 排版");
      if (ed) ed.focusEnd();
      return;
    }
    if (state.noteBusy) return;
    const original = JSON.stringify(ed.getBlocks());
    state.noteBusy = true;
    const btn = $("btn-note-polish");
    btn.disabled = true;
    btn.textContent = "排版中…";
    const hint = $("note-pane-operation");
    hint.textContent = "正在整理…";
    try {
      const res = await streamPost(
        "/api/notes/polish",
        request,
        (ev) => {
          const chars = Number(ev.chars || 0);
          hint.textContent = ev.phase === "thinking" ? "正在读懂你记的东西…" : `正在排版（已写 ${chars} 字）…`;
        },
        { idleTimeoutMs: 120000 }
      );
      const draft = res?.draft;
      if (JSON.stringify(ed.getBlocks()) !== original) {
        hint.textContent = "笔记已变动，请对最新内容重新排版。";
        return;
      }
      const blocks = ed.polishedBlocks(draft, request);
      ed.pushUndo("AI 排版");
      if (range) ed.replaceSelection(range, blocks);
      else ed.setBlocks(blocks, true);
      if (draft.title && !$("note-title-input").value.trim()) $("note-title-input").value = draft.title;
      state.noteSave.schedule();
      syncDrawerNoteUndo();
      hint.textContent = "排版结果已回填，可撤销，改动会自动保存。";
      toast("已整理成结构化笔记，可直接改");
    } catch (err) {
      hint.textContent = "";
      toast(err.message);
    } finally {
      state.noteBusy = false;
      btn.disabled = false;
      btn.textContent = "✨ AI 排版";
    }
  }

  async function persistDrawerNote() {
    const ed = state.noteEditor;
    const uploads = ed.waitForMedia();
    if (uploads) await uploads;
    const title = $("note-title-input").value.trim();
    const id = state.noteId;
    const taskId = state.noteTaskId;
    if (!id && !state.noteCreation.pending() && ed.isEmpty() && !title) return false;
    const shelfId = $("note-path-shelf").value;
    const fields = { title, blocks: JSON.stringify(ed.getBlocks()) };
    if (shelfId) fields.shelfId = shelfId;
    const body = Object.fromEntries(Object.entries(fields).filter(([key, value]) => value !== state.noteSavedFields?.[key]));
    if (id && !Object.keys(body).length) return;
    if (id) body.expectedRevision = state.noteRevision;
    if (!id) {
      const src = state.noteSource || {};
      Object.assign(body, {
        taskId: src.taskId || state.noteTaskId,
        nodeId: src.nodeId || "",
        threadId: src.threadId || "",
        sourceLabel: src.label || "",
        kind: state.noteKind,
        tags: state.noteTags,
      });
    }
    const { note, tree, submitted = fields, hasNewEdits } = id
      ? await api(`/api/notes/${encodeURIComponent(id)}`, { method: "PATCH", body })
      : await state.noteCreation.save(body, fields);
    state.noteId = note.id;
    state.noteRevision = note.revision;
    state.noteSavedFields = { ...submitted, shelfId: note.shelfId };
    if (!id && note.revision > 1) {
      state.noteRevision = 1;
      throw Object.assign(new Error("首次保存已成功，随后这条笔记在另一处被修改。请保留草稿后打开最新版本。"), { status: 409 });
    }
    if (hasNewEdits) state.noteSave.schedule();
    if (tree) state.noteTree = tree;
    if (!id) rememberDrawerNote(taskId, note.id);
    if (!tree) return;
    const badge = $("header-note-count");
    badge.hidden = !tree.total;
    badge.textContent = String(tree.total || 0);
    if (!id && $("note-path-shelf").value === (submitted.shelfId || "")) {
      state.noteLastShelfId = note.shelfId || state.noteLastShelfId;
      if (!submitted.shelfId) renderNotePathSelects();
    }
  }

  function renderSourcesDrawerPane() {
    const t = state.task;
    if (!t) return;
    const matsList = t.materials || [];
    const box = $("sources-viewer-list");
    if (!matsList.length) {
      box.innerHTML = `<div class="drawer-empty">当前没有附加参考资料。可点击上方「+ 补充资料 / 图片」随时添加新课件或考纲。</div>`;
      return;
    }

    box.innerHTML = matsList
      .map((m) => {
        const fileLink = m.fileRel
          ? `<a class="link-btn" href="/learn/api/files/${esc(m.fileRel)}" target="_blank" rel="noopener">打开原文件 ↗</a>`
          : "";
        const chunksHtml = (m.chunks || [])
          .map((ch) => {
            const hl = state.highlightChunkLabel && ch.label.includes(state.highlightChunkLabel);
            const imgPreview =
              m.kind === "image" && m.fileRel
                ? `<img class="source-img-preview" src="/learn/api/files/${esc(m.fileRel)}" alt="${esc(ch.label)}">`
                : ch.pageImageRel
                ? `<img class="source-img-preview" src="/learn/api/files/${esc(ch.pageImageRel)}" alt="${esc(ch.label)}">`
                : "";
            const isPdf = m.kind === "pdf";
            const canVision =
              (ch.hasVisual || m.kind === "image" || isPdf) &&
              (ch.pageImageRel || m.kind === "image" || (isPdf && m.fileRel));
            const visionLabel = ch.hasVisionDigest
              ? "重跑视觉解析"
              : ch.pageImageRel || m.kind === "image"
              ? "👁 让 AI 细看此图并缓存"
              : `👁 让 AI 细看第 ${ch.seq} 页原图`;
            const visionBtn = canVision
              ? `<button type="button" class="link-btn" data-run-vision="${esc(ch.id)}"${
                  isPdf && m.fileRel ? ` data-pdf-file="${esc(m.fileRel)}" data-pdf-page="${esc(ch.seq)}"` : ""
                }>${visionLabel}</button>`
              : "";
            return `
              <div class="source-chunk-box ${hl ? "is-highlighted" : ""}" id="src-chunk-${esc(ch.id)}">
                <div class="source-chunk-head">
                  <strong class="source-chunk-title" title="${esc(ch.label)}">${esc(ch.label)}</strong>
                  ${visionBtn}
                </div>
                ${imgPreview}
                ${ch.textContent ? `<div class="muted small-note prose-content" style="margin-top:4px">${fi(safeSlice(ch.textContent, 420))}</div>` : ""}
                ${ch.visionDigest ? `<div class="prereq-bar vision-digest-box" style="margin-top:6px;color:var(--ink-2)"><strong>已缓存图面结构：</strong><div class="prose-content vision-digest-prose">${renderMarkdown(ch.visionDigest)}</div></div>` : ""}
              </div>`;
          })
          .join("");

        return `
          <div class="source-card" data-mat-card="${esc(m.id)}">
            <div class="source-card-head">
              <strong class="source-card-title" title="${esc(m.title)}">${esc(m.title)}</strong>
              <div class="source-card-actions">
                ${fileLink}
                <button type="button" class="link-btn" style="color:var(--bad)" data-mat-delete="${esc(m.id)}">移除</button>
              </div>
            </div>
            <div class="mat-edit-row">
              <input type="text" data-mat-role="${esc(m.id)}" placeholder="用途约定（如：以此为准）" value="${esc(m.roleNote || "")}">
              <input type="text" data-mat-focus="${esc(m.id)}" placeholder="重点页如 12-28" value="${esc(m.focusRange || "")}" style="max-width:110px">
              <button type="button" class="btn" style="height:26px;padding:0 9px;font-size:11.5px" data-mat-save="${esc(m.id)}">保存</button>
            </div>
            ${chunksHtml}
          </div>`;
      })
      .join("");
  }

  function renderDrawerLists() {
    if (!state.drawerOpen) return;
    syncDrawerVisibility();
  }

  // -------------------- 原位定位与跨入口跳回发生现场 --------------------
  function flashAndScrollBlock(blockId, anchorType, anchorId, quoteText = "") {
    let targetEl = null;
    if (anchorType && anchorId) {
      targetEl = document.getElementById(`dom-${anchorType}-${anchorId}-${blockId}`);
    }
    if (!targetEl) {
      targetEl = document.querySelector(`.learn-block[data-block-id="${CSS.escape(blockId)}"]`);
    }
    const foldedScope = targetEl?.closest("details.scope-block-group");
    if (foldedScope) foldedScope.open = true;
    scrollAndHighlightSource(targetEl, quoteText);
  }

  function locateQuoteRange(target, quote) {
    const prose = target.querySelector(".prose-content");
    if (!prose || !quote) return null;
    const walker = document.createTreeWalker(prose, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    let text = "";
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      textNodes.push({ node, start: text.length });
      text += node.data;
    }
    const start = text.indexOf(quote);
    if (start < 0) return null;
    const end = start + quote.length;
    const first = textNodes.find((item) => start < item.start + item.node.length);
    const last = textNodes.find((item) => end <= item.start + item.node.length);
    const range = document.createRange();
    range.setStart(first.node, start - first.start);
    range.setEnd(last.node, end - last.start);
    return range;
  }

  let quoteHighlightTimer;
  function scrollAndHighlightSource(targetEl, quote = "") {
    if (!targetEl) return;
    const foldedCard = targetEl.closest(".turn-card.is-collapsed");
    if (foldedCard && foldedCard.dataset.turnKey) {
      state.foldedTurns.delete(foldedCard.dataset.turnKey);
      foldedCard.classList.remove("is-collapsed");
      const toggle = foldedCard.querySelector(".turn-fold-head");
      toggle?.setAttribute("aria-expanded", "true");
      if (toggle?.lastElementChild) toggle.lastElementChild.textContent = "收起 ▴";
    }

    const range = locateQuoteRange(targetEl, quote);
    const rect = range?.getBoundingClientRect();
    if (rect && rect.height > 0) {
      const top = rect.top + rect.height / 2 - window.innerHeight / 2;
      window.scrollBy({ top, behavior: "smooth" });
      if (CSS.highlights && typeof Highlight === "function") {
        clearTimeout(quoteHighlightTimer);
        CSS.highlights.set("learn-return-quote", new Highlight(range));
        quoteHighlightTimer = setTimeout(() => CSS.highlights.delete("learn-return-quote"), 2600);
        return;
      }
    } else {
      targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
    }
    targetEl.classList.add("is-anchor-flash");
    setTimeout(() => targetEl.classList.remove("is-anchor-flash"), 2200);
  }

  async function openLearnHistorySource(source, stillOpen) {
    const { taskId, nodeId, threadId, blockId, messageId } = source;
    const { task } = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
    if (!stillOpen()) return null;
    if (!(task.nodes || []).some((node) => node.id === nodeId)) throw new Error("原知识点已不可用。");
    const thread = threadId && (task.threads || []).find((item) => item.id === threadId);
    if (threadId && !thread) throw new Error("原追问已不可用。");

    const prior = {
      task: state.task, view: state.view, activeNodeId: state.activeNodeId,
      activeExampleId: state.activeExampleId, activeThreadId: state.activeThreadId,
      draftThreadAnchor: state.draftThreadAnchor, drawerOpen: state.drawerOpen,
      drawerTab: state.drawerTab, foldedTurns: new Set(state.foldedTurns),
    };
    const priorUrl = location.pathname + location.search + location.hash;
    const priorBootstrapHidden = $("ws-bootstrap-banner").hidden;
    const y = window.scrollY;
    const drawerScroll = $("drawer-pane-thread").scrollTop;
    state.browsingLearnSource = true;
    state.drawerOpen = false;
    state.activeThreadId = "";
    state.draftThreadAnchor = null;
    $("view-workspace").classList.add("is-source-preview");
    enterWorkspace(task, { sourceNodeId: nodeId });
    if (thread) jumpToThreadOrigin(thread, { skipSaveCursor: true, skipScroll: true });

    requestAnimationFrame(() => {
      if (!state.browsingLearnSource) return;
      const messages = $(thread ? "thread-messages" : "node-dialogue-stream");
      const message = messageId && messages.querySelector(`[data-learn-message-id="${CSS.escape(messageId)}"]`);
      const block = blockId && (thread
        ? messages.querySelector(`[data-learn-reference-block="${CSS.escape(blockId)}"]`)
        : document.getElementById(`dom-node-${nodeId}-${blockId}`));
      const anchor = thread?.anchorBlock && document.getElementById(`dom-${thread.anchorType}-${thread.anchorId}-${thread.anchorBlock}`);
      const target = block || message || (thread ? $("thread-active-box") : $("node-dialogue-stream"));
      scrollAndHighlightSource(target);
      if (anchor && anchor !== target) {
        anchor.classList.add("is-anchor-flash");
        setTimeout(() => anchor.classList.remove("is-anchor-flash"), 2200);
      }
      const targetsAnchor = Boolean(anchor && thread.anchorBlock === blockId);
      if ((blockId && !block && !targetsAnchor) || (messageId && !message)) toast("原文位置可能已更新，已定位到仍可查看的内容。");
    });

    return () => {
      Object.assign(state, prior, { browsingLearnSource: false });
      const shell = $("view-workspace");
      shell.classList.remove("is-source-preview");
      shell.hidden = !prior.task;
      $("view-dashboard").hidden = Boolean(prior.task);
      if (prior.task) {
        shell.classList.toggle("is-point-mode", prior.task.mode === "point");
        $("ws-left-nav").hidden = prior.task.mode === "point";
        switchStage(prior.view, { skipSaveCursor: true });
        $("ws-bootstrap-banner").hidden = priorBootstrapHidden;
      }
      syncDrawerVisibility();
      syncHeader();
      history.replaceState(null, "", priorUrl);
      window.scrollTo(0, y);
      $("drawer-pane-thread").scrollTop = drawerScroll;
    };
  }

  function jumpToThreadOrigin(th, opts = {}) {
    if (!state.task) return;
    if (th.anchorType === "example") {
      state.activeExampleId = th.anchorId;
      switchStage("example", opts);
    } else if (th.anchorType === "synthesis") {
      switchStage("review", opts);
    } else {
      state.activeNodeId = th.anchorId;
      switchStage("node", opts);
    }
    state.activeThreadId = th.id;
    state.draftThreadAnchor = null;
    openDrawer("thread");
    if (!opts.skipScroll) setTimeout(() => flashAndScrollBlock(th.anchorBlock, th.anchorType, th.anchorId), 60);
  }

  // -------------------- 附图预览辅助 --------------------
  function setComposerImage(slot, dataUrl) {
    state.composerImages[slot] = dataUrl;
    const map = { node: "node-img-preview", thread: "thread-img-preview", example: "ex-img-preview" };
    const box = $(map[slot]);
    if (!box) return;
    if (!dataUrl) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    box.innerHTML = `<img src="${dataUrl}" alt="待发送图片"><span class="muted small-note">本轮将携带此图分析</span><button type="button" class="btn" data-clear-img="${slot}">移除</button>`;
  }

  function clearComposerImage(slot) {
    setComposerImage(slot, "");
  }

  function settingsUrl(openModel = false) {
    const back = new URL(location.href);
    if (state.task && !$("ws-bootstrap-banner").hidden && openModel) back.searchParams.set("boot", "1");
    const params = new URLSearchParams({ back: back.pathname + back.search + back.hash });
    return "/learn/settings?" + params + (openModel ? "#ai-model" : "");
  }

  function openAiSettings() {
    location.assign(settingsUrl(true));
  }

  // -------------------- 全局事件委托与划词浮标监听 --------------------
  function bindEvents() {
    learnHistory = window.LearnHistory.bind({ openSource: openLearnHistorySource });
    const records = window.LearnRecords;
    $("btn-create-learning-records").onclick = () => records.openRecords({
      selected: state.stagedLearningRecords,
      tagIds: [...state.createTags.chapter],
      onConfirm(selected) {
        state.stagedLearningRecords = selected;
        $("btn-create-learning-records").textContent = selected.length
          ? `引用学习记录 · 已选 ${selected.length} 条` : "引用学习记录";
      },
    });
    $("btn-edit-learning-records").onclick = () => records.openRecords({ task: state.task });
    $("btn-task-results").onclick = $("btn-review-result").onclick = () => records.openResults(state.task);
    $("btn-node-result").onclick = () => {
      const task = state.task;
      if (task.mode === "point") {
        records.openResults(task);
        return;
      }
      const node = task.nodes.find((item) => item.id === state.activeNodeId) || task.nodes[0];
      if (node) records.openResults(task, `node:${node.id}`, node.question);
    };
    // 双入口卡片切换
    for (const mode of ["chapter", "point"]) {
      const card = $("card-pick-" + mode);
      card.onclick = () => toggleCreateMode(mode);
      card.onkeydown = (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        if (!event.repeat) toggleCreateMode(mode);
      };
    }
    document.querySelectorAll("[data-close-create]").forEach((btn) => {
      btn.onclick = () => toggleCreateMode("");
    });

    // 快捷学情短语芯片
    document.querySelectorAll(".quick-chips .chip-mini").forEach((chip) => {
      chip.onclick = () => {
        const area = $("ch-goal");
        area.value = (area.value ? area.value.trim() + " " : "") + chip.dataset.snippet;
        area.focus();
      };
    });

    // 建单文件上传与粘贴文本弹窗
    $("ch-file-input").onchange = (e) => {
      stageFilesInto("chapter", e.target.files);
      e.target.value = "";
    };
    $("pt-img-input").onchange = (e) => {
      stageFilesInto("point", e.target.files);
      e.target.value = "";
    };
    function openMaterialPaste(mode, asReference = false) {
      state.pasteTargetMode = mode;
      state.pasteAsReference = asReference;
      $("form-paste-material").reset();
      $("paste-mat-heading").textContent = asReference ? "粘贴外部整理参考资料" : "添加文本 / Markdown 学习资料";
      $("paste-mat-role").closest("label").hidden = asReference;
      if (asReference) $("paste-mat-title").value = "外部整理结果";
      $("modal-paste-text").showModal();
      if (asReference) $("paste-mat-content").focus();
    }
    $("btn-ch-add-text").onclick = () => openMaterialPaste("chapter");
    $("btn-pt-add-text").onclick = () => openMaterialPaste("point");
    $("btn-drawer-add-text").onclick = () => openMaterialPaste("workspace");
    document.querySelectorAll("[data-reference-paste]").forEach((btn) => {
      btn.onclick = () => openMaterialPaste(btn.dataset.referencePaste, true);
    });
    document.querySelectorAll("[data-reference-file]").forEach((input) => {
      input.onchange = async () => {
        const files = Array.from(input.files);
        input.value = "";
        await stageFilesInto(input.dataset.referenceFile, files, { asReference: true });
      };
    });
    document.querySelectorAll("[data-reference-copy]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          await navigator.clipboard.writeText(referencePrompt);
          toast("已复制整理提示词");
        } catch {
          window.prompt("请手动复制整理提示词", referencePrompt);
        }
      };
    });
    $("form-paste-material").onsubmit = async (e) => {
      e.preventDefault();
      const item = {
        title: $("paste-mat-title").value.trim(),
        kind: "markdown",
        roleNote: state.pasteAsReference ? referenceRole : $("paste-mat-role").value.trim(),
        content: $("paste-mat-content").value.trim(),
      };
      if (!item.title || !item.content) return;
      if (state.pasteTargetMode === "workspace" && state.task) {
        try {
          const res = await api(`/api/tasks/${encodeURIComponent(state.task.id)}/materials`, {
            method: "POST",
            body: item,
          });
          state.task = res.task;
          syncHeader();
          renderSourcesDrawerPane();
          toast("已补充文本资料");
        } catch (err) {
          toast(err.message);
        }
      } else if (state.pasteTargetMode !== "workspace") {
        stagedMaterialsFor(state.pasteTargetMode).push(item);
        renderStagedMaterials(state.pasteTargetMode);
      }
      $("modal-paste-text").close();
    };

    $("form-create-chapter").onsubmit = (e) => submitCreateTask("chapter", e);
    $("form-create-point").onsubmit = (e) => submitCreateTask("point", e);

    // 工作台中途补充文件
    const handleWorkspaceFiles = async (files) => {
      if (!state.task || !files || !files.length) return;
      toast("正在上传补充资料…");
      for (const f of Array.from(files)) {
        const fd = new FormData();
        fd.append("file", f);
        fd.append("title", f.name);
        if (/\.pdf$/i.test(f.name) || f.type === "application/pdf") {
          const pagesJson = await pdfPagesJson(f, f.name);
          if (pagesJson) fd.append("pagesJson", pagesJson);
        }
        try {
          const res = await uploadForm(`/api/tasks/${encodeURIComponent(state.task.id)}/materials/upload`, fd);
          state.task = res.task;
        } catch (err) {
          toast(err.message);
        }
      }
      syncHeader();
      openDrawer("sources");
      toast("资料已补充，后续问答将自动结合新资料");
    };
    $("ws-add-file-input").onchange = (e) => handleWorkspaceFiles(e.target.files);
    $("pt-ws-add-file").onchange = (e) => handleWorkspaceFiles(e.target.files);
    $("drawer-add-file").onchange = (e) => handleWorkspaceFiles(e.target.files);

    // 顶栏按钮
    $("btn-open-doubts").onclick = () => openDrawer("doubts");
    $("btn-open-sources").onclick = () => openDrawer("sources");
    for (const tab of ["sources", "thread", "doubts"]) {
      $(`btn-mobile-${tab}`).onclick = () => {
        $("learn-mobile-more").open = false;
        openDrawer(tab);
        $("btn-close-drawer").focus({ preventScroll: true });
      };
    }
    document.querySelectorAll("[data-mobile-action]").forEach((btn) => {
      btn.onclick = () => {
        $("learn-mobile-more").open = false;
        $(btn.dataset.mobileAction).click();
      };
    });
    // 笔记：从顶栏打开时不带来源，就是一条纯粹的随手记
    $("btn-open-notes").onclick = () => {
      // 这个按钮在主页（任务列表）也是常驻的，但抽屉长在 #view-workspace 里面，
      // 而主页上整个工作区是 hidden 的——点了按钮其实什么都发生不了，用户只会觉得「点不进去」。
      // 没有任务上下文时直接进笔记库整页：那里本来就是笔记的家，也比塞进侧栏好用。
      if (!state.task || $("view-workspace").hidden) {
        window.open("/learn/notes", "_blank", "noopener");
        return;
      }
      openNotesForSource(null);
    };
    $("note-open-library").onclick = openDrawerNoteInLibrary;
    $("note-open-library").onauxclick = (event) => {
      if (event.button === 1) openDrawerNoteInLibrary(event);
    };
    $("btn-note-polish").onclick = () => polishNoteDraft();
    $("btn-note-open").onclick = () => {
      if (!$("note-picker").hidden) return closeDrawerNotePicker(true);
      $("note-picker").hidden = false;
      $("btn-note-open").setAttribute("aria-expanded", "true");
      $("note-picker-search").value = "";
      $("note-picker-search").focus();
      searchDrawerNotes();
    };
    $("note-picker-search").oninput = () => searchDrawerNotes(180);
    window.LearnCore.bindNoteResults($("note-picker-search"), $("note-picker-list"), "[data-pick-note]");
    document.addEventListener("keydown", (event) => {
      if (!state.drawerOpen || state.drawerTab !== "notes" || event.isComposing ||
          document.querySelector("dialog[open]") || !event.altKey || !event.shiftKey || event.code !== "KeyF") return;
      event.preventDefault();
      if ($("note-picker").hidden) $("btn-note-open").click();
      $("note-picker-search").focus();
      $("note-picker-search").select();
    });
    $("note-picker-list").onclick = (event) => {
      const more = event.target.closest("[data-note-more]");
      if (more) { searchDrawerNotes(0, Number(more.dataset.noteMore)); return; }
      const target = event.target.closest("[data-pick-note]");
      if (target) openDrawerSavedNote(target.dataset.pickNote);
    };
    $("note-picker").onkeydown = (event) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        closeDrawerNotePicker(true);
      }
    };
    $("note-path-shelf").onchange = () => {
      state.noteLastShelfId = $("note-path-shelf").value;
      state.noteSave?.schedule();
    };
    $("btn-note-retypeset").onclick = () => toast(window.NoteEditor.retypesetMessage(ensureNoteEditor().retypeset()));
    $("btn-note-undo").onclick = () => {
      const label = ensureNoteEditor().undo();
      if (label) toast(`已撤销「${label}」`);
    };
    const newNoteDialog = $("note-new-dialog");
    const newNoteShelf = $("note-new-shelf");
    const newNoteKind = $("note-new-kind");
    const newNoteConfirm = $("btn-note-new-confirm");
    const newNoteCancel = $("btn-note-new-cancel");
    const newNoteStatus = $("note-new-status");
    let newNoteRequest = 0;
    $("btn-note-new").onclick = async () => {
      const request = ++newNoteRequest;
      newNoteKind.value = "notebook";
      setNoteShelfOptions(newNoteShelf, [], "", "正在加载子笔记库…");
      newNoteConfirm.disabled = true;
      newNoteStatus.hidden = true;
      newNoteDialog.showModal();
      try {
        const shelves = noteShelves(await loadNoteTree(true));
        if (request !== newNoteRequest || !newNoteDialog.open) return;
        const selected = shelves.find((shelf) => shelf.id === state.noteLastShelfId) || shelves[0];
        setNoteShelfOptions(newNoteShelf, shelves, selected?.id || "", "默认分区");
        newNoteConfirm.disabled = false;
        newNoteKind.focus();
      } catch {
        if (request !== newNoteRequest || !newNoteDialog.open) return;
        newNoteShelf.options[0].textContent = "无法加载子笔记库";
        newNoteStatus.textContent = "请关闭窗口后再试。";
        newNoteStatus.hidden = false;
      }
    };
    newNoteCancel.onclick = () => newNoteDialog.close();
    newNoteDialog.oncancel = (event) => {
      if (newNoteCancel.disabled) event.preventDefault();
    };
    $("note-new-form").onsubmit = async (event) => {
      event.preventDefault();
      if (newNoteConfirm.disabled) return;
      newNoteConfirm.disabled = true;
      newNoteCancel.disabled = true;
      newNoteStatus.textContent = "正在保存当前笔记…";
      newNoteStatus.hidden = false;
      try {
        if (state.noteBusy) throw new Error("排版完成后即可新建笔记。");
        if (!(await resetDrawerNote(state.task?.id || "", newNoteShelf.value, newNoteKind.value))) {
          throw new Error("当前笔记保存失败，请取消后重试保存。");
        }
        renderNotesDrawerPane();
        newNoteDialog.close();
        $("note-title-input").focus();
      } catch (error) {
        newNoteStatus.textContent = error.message;
      } finally {
        newNoteConfirm.disabled = false;
        newNoteCancel.disabled = false;
      }
    };
    $("btn-note-save-retry").onclick = () => state.noteSave?.flush();
    $("btn-note-conflict-latest").onclick = openLatestDrawerNote;
    $("btn-note-conflict-copy").onclick = async () => {
      if (state.noteBusy) return;
      state.noteId = ""; state.noteRevision = 1; state.noteSavedFields = null;
      state.noteCreation.reset();
      $("note-title-input").value = `${($("note-title-input").value || "笔记").slice(0, 195)} · 副本`;
      state.noteSave.schedule(); await state.noteSave.flush();
    };
    $("btn-drawer-note-recovery").onclick = async () => {
      ensureNoteEditor(); await loadNoteTree();
      if (state.noteBusy || !(await state.noteSave.flush()) || state.noteBusy) return;
      await window.NoteSafety.openRecovery({ owner: state.noteTree.owner,
        onRestore: async (note) => { await loadNoteTree(true); await openDrawerSavedNote(note.id); },
        onDraft: async (draft) => {
          const shelfId = noteDraftShelf(noteShelves(state.noteTree), draft);
          if (!(await resetDrawerNote(state.task?.id || "", shelfId, draft.kind || "sticky"))) return false;
          $("note-title-input").value = draft.title || "恢复的草稿";
          state.noteTags = draft.tags || "";
          state.noteSource = { label: draft.sourceLabel, taskId: draft.taskId, nodeId: draft.nodeId, threadId: draft.threadId };
          renderNotePathSelects();
          renderNotesDrawerPane();
          state.noteEditor.setBlocks(Array.isArray(draft.blocks) ? draft.blocks : window.NoteEditor.mdToBlocks(draft.content || ""));
          state.noteSave.schedule(); return await state.noteSave.flush();
        },
      });
    };
    $("note-title-input").oninput = () => state.noteSave?.schedule();
    window.addEventListener("beforeunload", (e) => {
      if (state.noteSave?.pending()) {
        e.preventDefault();
        e.returnValue = "";
      }
    });
    $("drawer-pane-notes").addEventListener("keydown", (e) => {
      if (!e.isComposing && (e.ctrlKey || e.metaKey) &&
          (e.key.toLowerCase() === "s" || (e.key === "Enter" && $("note-blocks").contains(e.target)))) {
        e.preventDefault();
        state.noteSave?.flush();
      }
    });
    $("btn-header-review").onclick = () => switchStage("review");
    $("btn-point-card").onclick = () => switchStage("review");
    $("btn-toggle-outline").onclick = () => $("ws-left-nav").classList.toggle("is-open-mobile");

    // 单点双视图切换：讲解与追问 ⇄ 明白卡
    document.querySelectorAll("[data-point-view]").forEach((btn) => {
      btn.onclick = () => switchStage(btn.dataset.pointView === "review" ? "review" : "node");
    });
    $("btn-back-to-node").onclick = () => switchStage("node");

    // 左侧导航固定按钮
    $("nav-go-guide").onclick = () => switchStage("guide");
    $("nav-go-gaps").onclick = () => switchStage("gaps");
    $("nav-go-review").onclick = () => switchStage("review");
    $("btn-add-node").onclick = async () => {
      if (!state.task) return;
      const q = prompt("输入你想加入本章主线的一个具体问题：");
      if (!q || !q.trim()) return;
      try {
        const res = await api(`/api/tasks/${encodeURIComponent(state.task.id)}/nodes`, {
          method: "POST",
          body: { question: q.trim() },
        });
        state.task.nodes = res.nodes;
        openAndMaybeStartNode(res.newNode.id);
      } catch (err) {
        toast(err.message);
      }
    };

    // Bootstrap 重试与导读编辑
    $("btn-banner-ai").onclick = openAiSettings;
    $("btn-banner-retry").onclick = async () => {
      if (!state.task) return;
      const btn = $("btn-banner-retry");
      btn.disabled = true;
      btn.textContent = "生成中…";
      const clearPending = showPendingBubble($("ws-center"), "正在阅读资料并生成初始讲解");
      try {
        const res = await streamPost(
          `/api/tasks/${encodeURIComponent(state.task.id)}/bootstrap`,
          {},
          clearPending.update
        );
        enterWorkspace(res.task);
      } catch (err) {
        toast(err.message);
        if (err.status === 412) openAiSettings();
      } finally {
        clearPending();
        btn.disabled = false;
        btn.textContent = "立即生成";
      }
    };

    $("btn-edit-brief").onclick = () => {
      const ed = $("guide-brief-editor");
      ed.hidden = !ed.hidden;
    };
    $("btn-save-brief").onclick = async () => {
      if (!state.task) return;
      const res = await api(`/api/tasks/${encodeURIComponent(state.task.id)}`, {
        method: "PATCH",
        body: {
          taskBrief: $("edit-brief-input").value,
          rawGoal: $("edit-goal-input").value,
          learningScope: readLearningScope("edit"),
        },
      });
      state.task = res.task;
      $("guide-brief-editor").hidden = true;
      renderStageGuide();
      toast("任务说明已更新");
    };
    $("btn-regen-guide").onclick = async () => {
      if (!state.task) return;
      const clearPending = showPendingBubble($("stage-guide"), "正在按新要求重排章节导读");
      try {
        await api(`/api/tasks/${encodeURIComponent(state.task.id)}`, {
          method: "PATCH",
          body: {
            taskBrief: $("edit-brief-input").value,
            rawGoal: $("edit-goal-input").value,
            learningScope: readLearningScope("edit"),
          },
        });
        const res = await streamPost(
          `/api/tasks/${encodeURIComponent(state.task.id)}/bootstrap`,
          {},
          clearPending.update
        );
        $("guide-brief-editor").hidden = true;
        enterWorkspace(res.task);
        toast("导读与主线已更新");
      } catch (err) {
        toast(err.message);
      } finally {
        clearPending();
      }
    };

    // 主线提问与继续下一问
    $("btn-node-quick-ask").onclick = () => {
      if (!mobileLearning.matches || state.drawerOpen) return;
      $("node-quick-editor").classList.add("is-open");
      document.body.classList.add("is-node-quick-open");
      $("btn-node-quick-ask").setAttribute("aria-expanded", "true");
      $("node-ask-input").focus({ preventScroll: true });
    };
    $("btn-node-quick-close").onclick = () => closeMobileQuestion(true);
    mobileLearning.addEventListener("change", () => closeMobileQuestion());
    for (const [buttonId, streamId] of [
      ["btn-node-new-reply", "node-dialogue-stream"],
      ["btn-thread-new-reply", "thread-messages"],
    ]) {
      const button = $(buttonId);
      button.onclick = () => {
        button.hidden = true;
        scrollToLatestReply(replyJumpTarget(button, $(streamId)));
      };
    }
    $("form-node-ask").onsubmit = (e) => {
      e.preventDefault();
      if (!$("node-ask-input").value.trim() && !state.composerImages.node) return;
      closeMobileQuestion();
      const option = $("node-allow-extension");
      const allowExtension = Boolean(option?.checked);
      if (option) option.checked = false;
      sendNodeQuestion(undefined, {allowExtension});
    };
    $("node-ask-img").onchange = async (e) => {
      if (e.target.files && e.target.files[0]) {
        setComposerImage("node", await compressImageFile(e.target.files[0]));
        e.target.value = "";
      }
    };
    $("btn-node-done-next").onclick = async () => {
      const t = state.task;
      const curIdx = (t?.nodes || []).findIndex((n) => n.id === state.activeNodeId);
      const node = t?.nodes?.[curIdx];
      if (!node?.messages?.some((msg) => msg.role === "assistant")) return;
      const btn = $("btn-node-done-next");
      btn.disabled = true;
      const continueStudy = () => {
        if (state.task?.id !== t.id) return;
        if (t.mode === "point") {
          switchStage("review");
          if (!(state.task.syntheses || []).length) $("btn-run-synthesize").click();
          return;
        }
        const nextNode = state.task.nodes.find((n, idx) => idx > curIdx && n.status !== "done") ||
          state.task.nodes.find((n) => n.status !== "done");
        if (nextNode) void openAndMaybeStartNode(nextNode.id);
        else {
          switchStage("gaps");
          toast("主线问题已全部学完！来看看有没有遗漏内容吧");
        }
      };
      try {
        if (node.status !== "done") {
          const res = await api(`/api/tasks/${encodeURIComponent(t.id)}/nodes/${encodeURIComponent(node.id)}`,
            { method: "PATCH", body: { status: "done" } });
          if (state.task?.id !== t.id || state.activeNodeId !== node.id) return;
          state.task = res.task;
          renderLeftNav();
          // 观察不再在这里弹窗打断：统一到首页「学习观察」里挑记录发起
          continueStudy();
          toast("这一问已记下。想回看的话，去「回看与复习 → 学习观察」里生成观察。");
        } else continueStudy();
      } catch (err) {
        toast(`未能标记学习完成：${err.message}`);
      } finally {
        btn.disabled = false;
      }
    };

    if ($("btn-header-retypeset")) {
      $("btn-header-retypeset").onclick = () => retypesetCurrentTask();
    }
    if ($("btn-thread-retypeset")) {
      $("btn-thread-retypeset").onclick = () => retypesetCurrentTask();
    }
    if ($("btn-revert-to-point")) {
      $("btn-revert-to-point").onclick = () => revertCurrentTaskToPoint();
    }
    if ($("nav-revert-point")) {
      $("nav-revert-point").onclick = () => revertCurrentTaskToPoint();
    }

    // 单点扩展为整章：先展开二次确认框，绝不一点即发
    $("btn-upgrade-chapter").onclick = () => {
      if (!state.task) return;
      const upPrompt = $("point-upgrade-prompt");
      const upConf = $("point-upgrade-confirm");
      if (upPrompt) upPrompt.hidden = true;
      if (upConf) {
        upConf.hidden = false;
        try {
          upConf.scrollIntoView({ behavior: "smooth", block: "nearest" });
        } catch (_e) {}
      }
    };
    const closeUpgradeConfirm = () => {
      if ($("point-upgrade-confirm")) $("point-upgrade-confirm").hidden = true;
      if ($("point-upgrade-prompt")) $("point-upgrade-prompt").hidden = false;
    };
    if ($("btn-cancel-upgrade")) $("btn-cancel-upgrade").onclick = closeUpgradeConfirm;
    // 点遮罩空白处或按 Esc 也能退出：确认框盖住整屏后，用户第一反应是点外面。
    if ($("point-upgrade-confirm")) {
      $("point-upgrade-confirm").addEventListener("click", (e) => {
        if (e.target === $("point-upgrade-confirm")) closeUpgradeConfirm();
      });
    }
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      const box = $("point-upgrade-confirm");
      if (box && !box.hidden) closeUpgradeConfirm();
    });
    if ($("btn-confirm-upgrade")) {
      $("btn-confirm-upgrade").onclick = async () => {
        if (!state.task || state.upgradingChapter) return;
        const confirmBtn = $("btn-confirm-upgrade");
        const cancelBtn = $("btn-cancel-upgrade");
        state.upgradingChapter = true;
        confirmBtn.disabled = true;
        if (cancelBtn) cancelBtn.disabled = true;
        confirmBtn.textContent = "正在规划整章导读…";
        const abortCtrl = new AbortController();
        const clearPending = showPendingBubble(
          $("point-upgrade-confirm"),
          "正在基于当前资料梳理整章导读与主线目录",
          () => abortCtrl.abort()
        );
        try {
          const res = await streamPost(
            `/api/tasks/${encodeURIComponent(state.task.id)}`,
            { upgradeToChapter: true },
            clearPending.update,
            { method: "PATCH", signal: abortCtrl.signal, idleTimeoutMs: 120000 }
          );
          state.upgradingChapter = false;
          enterWorkspace(res.task);
          toast("已扩展为整章；如需还原，左侧目录底部有「切回单点速懂」");
        } catch (err) {
          if (err.aborted) {
            toast("已取消扩展为整章，仍保持当前单点模式");
          } else if (err.idleTimeout || err.networkInterrupted) {
            // 关键：规划失败时任务仍是单点模式（后端先规划成功才切 mode），不会半途而废
            toast(`${err.message} 本次未做任何改动，仍是单点模式，可直接重试。`);
          } else {
            toast(err.message);
          }
        } finally {
          state.upgradingChapter = false;
          clearPending();
          confirmBtn.disabled = false;
          if (cancelBtn) cancelBtn.disabled = false;
          confirmBtn.textContent = "确认扩展为整章";
        }
      };
    }

    // 例题控制
    $("btn-back-from-example").onclick = () => switchStage("node");
    $("btn-export-current-example").onclick = () => openExampleExport(state.activeExampleId);
    $("btn-export-example-stem").onclick = () => downloadExample(false);
    $("btn-export-example-solution").onclick = () => downloadExample(true);
    document.addEventListener("toggle", (event) => {
      const card = event.target.closest?.("[data-inline-example]");
      if (!card || !card.isConnected) return;
      if (card.open) openInlineExamples.add(card.dataset.inlineExample);
      else openInlineExamples.delete(card.dataset.inlineExample);
    }, true);
    $("form-ex-step").onsubmit = (e) => {
      e.preventDefault();
      // 只留了「问一句」的模式下，Enter 也走提问，不能悄悄变成「提交本步」。
      stepExampleAction($("btn-ex-send").hidden ? "ask" : "reply");
    };
    $("btn-ex-tell-me").onclick = () => stepExampleAction("tell_me");
    // 「问一句」走独立 action：只回答疑问，不推进步骤、不重出题。
    $("btn-ex-ask").onclick = () => {
      if (!$("ex-step-input").value.trim()) {
        toast("先写下你想问的那一点，再点「问一句」。");
        $("ex-step-input").focus();
        return;
      }
      stepExampleAction("ask");
    };

    // 三个提问输入框统一支持 Enter 直接发送、Shift+Enter 换行（跳过中文输入法选字状态）
    const bindEnterSubmit = (inputId, formId) => {
      const el = $(inputId);
      if (!el) return;
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
          e.preventDefault();
          $(formId).requestSubmit();
        }
      });
    };
    bindEnterSubmit("node-ask-input", "form-node-ask");
    bindEnterSubmit("thread-ask-input", "form-thread-ask");
    bindEnterSubmit("ex-step-input", "form-ex-step");
    $("ex-step-img").onchange = async (e) => {
      if (e.target.files && e.target.files[0]) {
        setComposerImage("example", await compressImageFile(e.target.files[0]));
        e.target.value = "";
      }
    };
    $("btn-accept-variant").onclick = (e) => {
      const trigger = e.currentTarget;
      const vp = trigger.dataset.variantPrompt || "";
      const ex = findExample(state.activeExampleId);
      createExampleWithIntent("guided", { variantPrompt: vp, messageId: ex?.messageId || "", threadId: ex?.threadId || "", trigger });
    };
    $("btn-example-from-chunk").onclick = (event) => {
      const cid = $("select-uploaded-chunk").value;
      if (cid) createExampleWithIntent("guided", { sourceChunkId: cid, trigger: event.currentTarget });
    };
    $("btn-thread-example").onclick = (event) => {
      if (state.activeThreadId && !state.threadBusy) {
        createExampleWithIntent("demo", { threadId: state.activeThreadId, trigger: event.currentTarget });
      }
    };

    // 查漏与整章生成/导出
    const runGaps = async (allPages) => {
      if (!state.task) return;
      const btn = $(allPages ? "btn-run-gaps-all" : "btn-run-gaps");
      const label = btn.textContent;
      $("btn-run-gaps").disabled = true;
      $("btn-run-gaps-all").disabled = true;
      btn.textContent = "正在比对资料…";
      const clearPending = showPendingBubble($("gaps-list"), "正在逐页比对资料与已聊内容");
      try {
        const res = await streamPost(
          `/api/tasks/${encodeURIComponent(state.task.id)}/gaps`,
          { allPages },
          clearPending.update
        );
        state.task = res.task;
        renderStageGaps();
      } catch (err) {
        toast(err.message);
      } finally {
        clearPending();
        $("btn-run-gaps").disabled = false;
        $("btn-run-gaps-all").disabled = false;
        btn.textContent = label;
      }
    };
    $("btn-run-gaps").onclick = () => runGaps(false);
    $("btn-run-gaps-all").onclick = () => runGaps(true);
    $("btn-gaps-to-review").onclick = () => switchStage("review");

    // 取材范围：全选 / 全不选，勾选数实时回显在分组标题上
    const scopeBox = $("syn-scope-box");
    if (scopeBox) {
      scopeBox.addEventListener("change", (e) => {
        if (e.target.matches("input[data-scope-kind]")) updateSynScopeCount();
      });
      $("btn-syn-scope-all").onclick = () => {
        scopeBox.querySelectorAll("input[data-scope-kind]").forEach((i) => (i.checked = true));
        updateSynScopeCount();
      };
      $("btn-syn-scope-none").onclick = () => {
        scopeBox.querySelectorAll("input[data-scope-kind]").forEach((i) => (i.checked = false));
        updateSynScopeCount();
      };
    }

    $("form-synthesize").onsubmit = async (e) => {
      e.preventDefault();
      if (!state.task) return;
      const btn = $("btn-run-synthesize");
      btn.disabled = true;
      btn.textContent = "正在整理成篇…";
      const clearPending = showPendingBubble($("review-content-area"), "正在梳理并撰写完整讲解");
      try {
        const scope = collectSynScope();
        const res = await streamPost(
          `/api/tasks/${encodeURIComponent(state.task.id)}/synthesize`,
          { instruction: $("syn-instruction").value.trim(), scope },
          clearPending.update,
          { idleTimeoutMs: 120000 }
        );
        state.task = res.task;
        renderStageReview();
        renderPointViewSwitch();
        toast("AI 精排完成！");
      } catch (err) {
        toast(err.message);
        // 失败不能留一屏空白：立刻退回本地排版稿，用户手上始终有能读的成品。
        renderStageReview();
      } finally {
        clearPending();
        btn.disabled = false;
        btn.textContent = "AI 精排";
      }
    };

    // 明白卡 / 整章讲解 → 笔记：明白卡是「收尾快照」，笔记是「长期资产」，
    // 这一步就是把快照归档进资产库，之后能在笔记页继续改、加标签、跨任务检索。
    $("btn-card-to-note").onclick = () => openNoteSaveDialog();
    $("btn-note-save-cancel").onclick = () => $("note-save-dialog").close();
    $("btn-note-save-x").onclick = () => $("note-save-dialog").close();
    $("btn-note-save-confirm").onclick = () => saveCardToNote();

    $("btn-print-view").onclick = () => openPrintView();

    $("btn-export-md").onclick = () => {
      if (!state.task) return;
      // 之前是 window.open 直接看一个无标题的纯文本页，手机端既存不下也分享不了；
      // 改成带文件名的下载，落盘就是 {标题}.md。
      const safe = (taskLabel(state.task) || "精通笔记").replace(/[\\/:*?"<>|]/g, "_");
      const a = document.createElement("a");
      a.href = `/learn/api/tasks/${encodeURIComponent(state.task.id)}/export?fmt=markdown`;
      a.download = `${safe}.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
    };

    // 右侧抽屉：就地追问、返回原位、暂存以后
    $("btn-close-drawer").onclick = () => {
      const opener = $(`btn-mobile-${state.drawerTab}`);
      state.drawerOpen = false;
      syncDrawerVisibility();
      if (opener?.getClientRects().length) opener.focus({ preventScroll: true });
    };
    const viewport = window.visualViewport;
    if (viewport) {
      const syncViewport = () => {
        const lift = viewport.scale === 1 ? Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop) : 0;
        document.body.style.setProperty("--learn-mobile-bottom", `${lift}px`);
        document.body.style.setProperty("--learn-mobile-available", viewport.scale === 1 ? `${viewport.height}px` : "100dvh");
      };
      viewport.addEventListener("resize", syncViewport);
      viewport.addEventListener("scroll", syncViewport);
      syncViewport();
    }
    $("mobile-drawer-backdrop").onclick = () => $("btn-close-drawer").click();
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
      if ($("node-quick-editor").classList.contains("is-open")) {
        closeMobileQuestion(true);
        return;
      }
      const sectionMenu = document.querySelector(".block-mobile-actions[open]");
      if (sectionMenu) {
        sectionMenu.open = false;
        sectionMenu.querySelector("summary").focus();
        return;
      }
      if (state.drawerOpen) $("btn-close-drawer").click();
      else if ($("learn-mobile-more").open) $("learn-mobile-more").open = false;
    });
    document.addEventListener("click", (event) => {
      const menu = $("learn-mobile-more");
      if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
    document.querySelectorAll("[data-drawer-tab]").forEach((btn) => {
      btn.onclick = () => btn.dataset.drawerTab === "notes" ? openNotesForSource(null) : openDrawer(btn.dataset.drawerTab);
    });
    $("doubt-search-input").oninput = () => renderDoubtsDrawerPane();

    $("thread-ask-img").onchange = async (e) => {
      if (e.target.files && e.target.files[0]) {
        setComposerImage("thread", await compressImageFile(e.target.files[0]));
        e.target.value = "";
      }
    };
    const submitThreadQuestion = async (overrideQ) => {
      if (!state.task || state.threadBusy) return;
      const q = (overrideQ !== undefined ? overrideQ : $("thread-ask-input").value).trim();
      if (!q) return;
      const btn = $("btn-thread-send");
      const msgBox = $("thread-messages");
      const prevThreadId = state.activeThreadId || "";
      if (!prevThreadId && !state.draftThreadAnchor) return;
      const taskId = state.task.id;
      const imageDataUrl = state.composerImages.thread;
      const option = $("thread-allow-extension");
      const allowExtension = overrideQ === undefined && Boolean(option?.checked);
      if (option && overrideQ === undefined) option.checked = false;
      const prevThreadCount = ((state.task && state.task.threads) || []).length;
      const existingTh = prevThreadId ? ((state.task && state.task.threads) || []).find((x) => x.id === prevThreadId) : null;
      const prevMsgCount = existingTh ? (existingTh.messages || []).length : 0;

      state.threadBusy = true;
      btn.disabled = true;
      btn.textContent = "解答中…";

      // 立刻显示乐观用户提问气泡，避免等待或断流时整个对话区看起来空白或消失
      let optUserEl = null;
      if (msgBox) {
        const emptyHint = msgBox.querySelector(".small-note");
        if (emptyHint) emptyHint.hidden = true;
        optUserEl = document.createElement("div");
        optUserEl.className = "thread-msg is-user is-optimistic";
        optUserEl.innerHTML = `<strong class="thread-speaker">我</strong><div class="prose-content">${fi(q)}</div>${imageDataUrl ? `<img class="msg-attached-img" src="${esc(imageDataUrl)}" alt="追问附图">` : ""}`;
        msgBox.appendChild(optUserEl);
      }

      const abortCtrl = new AbortController();
      const clearPending = showPendingBubble(msgBox, "正在回答这条追问", () => abortCtrl.abort(), {
        scroll: !earlierReplyPosition(msgBox),
      });
      let pendingErrCard = null;
      try {
        if (state.activeThreadId) {
          const res = await streamPost(
            `/api/tasks/${encodeURIComponent(state.task.id)}/threads/${encodeURIComponent(state.activeThreadId)}/reply`,
            {
              question: q,
              imageDataUrl: state.composerImages.thread,
              allowExtension,
            },
            clearPending.update,
            { signal: abortCtrl.signal, idleTimeoutMs: 120000 }
          );
          if (state.task?.id !== taskId) return;
          state.task = res.task;
          state.activeThreadId = res.thread.id;
        } else if (state.draftThreadAnchor) {
          const a = state.draftThreadAnchor;
          const res = await streamPost(
            `/api/tasks/${encodeURIComponent(state.task.id)}/threads`,
            {
              anchorType: a.anchorType,
              anchorId: a.anchorId,
              anchorBlock: a.anchorBlock,
              quoteText: a.quoteText,
              anchorContext: a.anchorContext || a.quoteText,
              question: q,
              imageDataUrl: state.composerImages.thread,
              allowExtension,
            },
            clearPending.update,
            { signal: abortCtrl.signal, idleTimeoutMs: 120000 }
          );
          if (state.task?.id !== taskId) return;
          state.task = res.task;
          state.activeThreadId = res.thread.id;
          state.draftThreadAnchor = null;
        }
        const position = earlierReplyPosition(msgBox);
        $("thread-ask-input").value = "";
        clearComposerImage("thread");
        state.threadBusy = false;
        syncHeader();
        renderCurrentMainStage();
        saveCursorQuietly({ threadId: state.activeThreadId });
        renderThreadDrawerPane();
        if (state.drawerOpen && state.drawerTab === "thread") {
          showReplyArrival(msgBox.querySelector(".thread-msg.is-assistant:last-child"),
            $("btn-thread-new-reply"), "追问已回复", position);
        }
      } catch (err) {
        if (state.task?.id !== taskId) return;
        if (err.networkInterrupted) {
          try {
            const fresh = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
            if (state.task?.id !== taskId) return;
            const freshThreads = (fresh.task && fresh.task.threads) || [];
            if (prevThreadId) {
              const fTh = freshThreads.find((x) => x.id === prevThreadId);
              if (fTh && (fTh.messages || []).length > prevMsgCount) {
                state.task = fresh.task;
                $("thread-ask-input").value = "";
                clearComposerImage("thread");
                state.threadBusy = false;
                syncHeader();
                renderCurrentMainStage();
                renderThreadDrawerPane();
                toast("已同步完成的追问回复");
                return;
              }
            } else if (freshThreads.length > prevThreadCount) {
              state.task = fresh.task;
              state.activeThreadId = freshThreads[freshThreads.length - 1].id;
              state.draftThreadAnchor = null;
              $("thread-ask-input").value = "";
              clearComposerImage("thread");
              state.threadBusy = false;
              syncHeader();
              renderCurrentMainStage();
              renderThreadDrawerPane();
              toast("已同步完成的追问回复");
              return;
            }
          } catch (_e) {}
        }
        if (err.aborted) {
          toast("已停止追问生成");
        } else {
          toast(err.message);
          if (err.status === 412) openAiSettings();
          pendingErrCard = {
            message: err.message,
            partialPreview: err.partialPreview || "",
            retryAttr: "data-retry-thread-ask",
            retryVal: q,
            retryLabel: "↻ 重新发送",
          };
        }
      } finally {
        state.threadBusy = false;
        clearPending();
        if (optUserEl && !pendingErrCard) {
          optUserEl.remove();
        }
        if (pendingErrCard) {
          appendStreamErrorCard(msgBox, pendingErrCard);
        }
        btn.disabled = false;
        btn.textContent = "追问";
      }
    };

    const regenerateThreadReply = async (threadId) => {
      if (!state.task || !threadId || state.threadBusy) return;
      const btn = $("btn-thread-send");
      const msgBox = $("thread-messages");
      state.threadBusy = true;
      btn.disabled = true;
      const abortCtrl = new AbortController();
      const clearPending = showPendingBubble(msgBox, "正在重新生成这条回答", () => abortCtrl.abort(), {
        scroll: !earlierReplyPosition(msgBox),
      });
      let pendingErrCard = null;
      try {
        const res = await streamPost(
          `/api/tasks/${encodeURIComponent(state.task.id)}/threads/${encodeURIComponent(threadId)}/regenerate`,
          {},
          clearPending.update,
          { signal: abortCtrl.signal, idleTimeoutMs: 120000 }
        );
        const position = earlierReplyPosition(msgBox);
        state.task = res.task;
        state.activeThreadId = res.thread.id;
        state.threadBusy = false;
        syncHeader();
        renderCurrentMainStage();
        renderThreadDrawerPane();
        if (state.drawerOpen && state.drawerTab === "thread") {
          showReplyArrival(msgBox.querySelector(".thread-msg.is-assistant:last-child"),
            $("btn-thread-new-reply"), "已重新生成回答", position, "nearest");
        }
      } catch (err) {
        if (err.aborted) {
          toast("已停止重新生成");
        } else {
          toast(err.message);
          pendingErrCard = {
            message: err.message,
            partialPreview: err.partialPreview || "",
            retryAttr: "data-regen-thread",
            retryVal: threadId,
            retryLabel: "↻ 再试一次",
          };
        }
      } finally {
        state.threadBusy = false;
        clearPending();
        if (pendingErrCard) appendStreamErrorCard(msgBox, pendingErrCard);
        btn.disabled = false;
      }
    };

    state.submitThreadQuestion = submitThreadQuestion;
    state.regenerateThreadReply = regenerateThreadReply;

    $("form-thread-ask").onsubmit = async (e) => {
      e.preventDefault();
      await submitThreadQuestion();
    };

    const finishThreadWithStatus = async (status) => {
      if (!state.task || !state.activeThreadId) return;
      const th = (state.task.threads || []).find((x) => x.id === state.activeThreadId);
      const res = await api(
        `/api/tasks/${encodeURIComponent(state.task.id)}/threads/${encodeURIComponent(state.activeThreadId)}`,
        { method: "PATCH", body: { status } }
      );
      state.task = res.task;
      state.activeThreadId = "";
      state.drawerOpen = false;
      syncDrawerVisibility();
      renderCurrentMainStage();
      if (th) {
        requestAnimationFrame(() => flashAndScrollBlock(th.anchorBlock, th.anchorType, th.anchorId, th.quoteText));
      }
      toast(status === "parked" ? "已加入「留待解决」，回到刚才的位置继续" : "已将结论收在原段落旁，回到原处继续");
    };
    $("btn-thread-resolve").onclick = () => finishThreadWithStatus("resolved");
    $("btn-thread-park").onclick = () => finishThreadWithStatus("parked");
    $("btn-jump-anchor").onclick = () => {
      const th = state.task && (state.task.threads || []).find((x) => x.id === state.activeThreadId);
      const a = th || state.draftThreadAnchor;
      if (!a) return;
      if (mobileLearning.matches) $("btn-close-drawer").click();
      flashAndScrollBlock(a.anchorBlock, a.anchorType, a.anchorId, a.quoteText);
    };

    // 全局点击事件委托（动态渲染元素）
    document.addEventListener("click", async (e) => {
      for (const menu of document.querySelectorAll(".block-mobile-actions[open]")) {
        if (!menu.querySelector("summary").contains(e.target)) menu.open = false;
      }
      // 记录卡右侧「⋯」菜单：点别处就收起，避免同时开着好几个
      if (!e.target.closest(".task-more")) {
        document.querySelectorAll("details.task-more[open]").forEach((d) => d.removeAttribute("open"));
      }

      const closeModalBtn = e.target.closest("[data-close-modal]");
      if (closeModalBtn) {
        $(closeModalBtn.dataset.closeModal).close();
        return;
      }

      const rmStage = e.target.closest("[data-remove-stage]");
      if (rmStage) {
        const [m, idxStr] = rmStage.dataset.removeStage.split(":");
        const arr = m === "chapter" ? state.stagedChapterMats : state.stagedPointMats;
        arr.splice(Number(idxStr), 1);
        renderStagedMaterials(m);
        return;
      }

      const dashFilterBtn = e.target.closest("[data-dash-filter]");
      if (dashFilterBtn) {
        state.dashFilterMode = dashFilterBtn.dataset.dashFilter || "";
        loadDashboard();
        return;
      }

      const metaBtn = e.target.closest("[data-task-meta]");
      if (metaBtn) {
        e.stopPropagation();
        await openTaskMeta(metaBtn.dataset.taskMeta);
        return;
      }

      const dashTagBtn = e.target.closest("[data-dash-tag]");
      if (dashTagBtn) {
        const id = dashTagBtn.dataset.dashTag;
        state.dashTagFilter = state.dashTagFilter === id ? "" : id;
        loadDashboard();
        return;
      }

      const tagToggle = e.target.closest("[data-tag-toggle]");
      if (tagToggle) {
        const id = tagToggle.dataset.tagToggle;
        if (state.metaSelected.has(id)) state.metaSelected.delete(id);
        else state.metaSelected.add(id);
        renderMetaTags();
        return;
      }

      const createTag = e.target.closest("[data-create-tag]");
      if (createTag) {
        const mode = createTag.dataset.mode === "point" ? "point" : "chapter";
        const id = createTag.dataset.createTag;
        const picked = state.createTags[mode];
        if (picked.has(id)) picked.delete(id);
        else picked.add(id);
        renderCreateTags(mode);
        return;
      }

      const createTagAdd = e.target.closest("[data-create-tag-add]");
      if (createTagAdd) {
        void createTagForPanel(createTagAdd.dataset.createTagAdd === "point" ? "point" : "chapter");
        return;
      }

      const tagRenameBtn = e.target.closest("[data-tag-rename]");
      if (tagRenameBtn) {
        const id = tagRenameBtn.dataset.tagRename;
        const row = tagRenameBtn.closest("[data-tag-row]");
        const nameEl = row?.querySelector(".tag-manage-name");
        if (!nameEl || row.querySelector("input")) return;
        const current = state.tagLibrary.find((g) => g.id === id);
        const original = current ? current.name : "";
        const input = document.createElement("input");
        input.type = "text";
        input.className = "tag-rename-input";
        input.maxLength = 24;
        input.value = original;
        nameEl.replaceWith(input);
        input.focus();
        input.select();
        let settled = false;
        const cancel = () => {
          if (settled) return;
          settled = true;
          input.replaceWith(nameEl);
        };
        const commit = async () => {
          if (settled) return;
          const next = input.value.trim();
          if (!next || next === original) { cancel(); return; }
          settled = true;
          try {
            const res = await api(`/api/tags/${encodeURIComponent(id)}`, { method: "PATCH", body: { name: next } });
            state.tagLibrary = res.items || [];
            renderTagList();
            renderDashTagFilter();
            renderMetaTags();
            toast("标签已改名");
          } catch (err) {
            // 重名等错误留在原地改，不弹系统窗
            settled = false;
            input.classList.add("is-invalid");
            const statusEl = $("tag-manage-status");
            if (statusEl) { statusEl.textContent = err.message; statusEl.hidden = false; }
            input.focus();
          }
        };
        input.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter") { ev.preventDefault(); ev.stopPropagation(); commit(); }
          else if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); cancel(); }
        });
        input.addEventListener("blur", () => { if (!settled) commit(); });
        return;
      }

      const tagDeleteBtn = e.target.closest("[data-tag-delete]");
      if (tagDeleteBtn) {
        const id = tagDeleteBtn.dataset.tagDelete;
        const current = state.tagLibrary.find((g) => g.id === id);
        if (tagDeleteBtn.dataset.armed !== "1") {
          tagDeleteBtn.dataset.armed = "1";
          tagDeleteBtn.dataset.label = tagDeleteBtn.textContent;
          tagDeleteBtn.textContent = "再点一次删除";
          tagDeleteBtn.classList.add("is-armed");
          clearTimeout(tagDeleteBtn._armTimer);
          tagDeleteBtn._armTimer = setTimeout(() => {
            if (!tagDeleteBtn.isConnected) return;
            tagDeleteBtn.dataset.armed = "";
            tagDeleteBtn.textContent = tagDeleteBtn.dataset.label || "删除";
            tagDeleteBtn.classList.remove("is-armed");
          }, 4000);
          return;
        }
        try {
          const res = await api(`/api/tags/${encodeURIComponent(id)}`, { method: "DELETE" });
          state.tagLibrary = res.items || [];
          renderTagList();
          renderDashTagFilter();
          renderMetaTags();
          toast(`已删除标签「${current ? current.name : ""}」，记录本身没动`);
          await loadDashboard();
        } catch (err) {
          const statusEl = $("tag-manage-status");
          if (statusEl) { statusEl.textContent = err.message; statusEl.hidden = false; }
          else toast(err.message);
        }
        return;
      }

      const pinBtn = e.target.closest("[data-task-pin]");
      if (pinBtn) {
        e.stopPropagation();
        const [tid, val] = pinBtn.dataset.taskPin.split("|");
        await api(`/api/tasks/${encodeURIComponent(tid)}`, { method: "PATCH", body: { pinned: val === "1" } });
        toast(val === "1" ? "已置顶任务" : "已取消置顶");
        loadDashboard();
        return;
      }

      const archBtn = e.target.closest("[data-task-archive]");
      if (archBtn) {
        e.stopPropagation();
        const [tid, st] = archBtn.dataset.taskArchive.split("|");
        await api(`/api/tasks/${encodeURIComponent(tid)}`, { method: "PATCH", body: { status: st } });
        toast(st === "archived" ? "已归档到「已归档」分类" : "已恢复到学习列表");
        loadDashboard();
        return;
      }

      const delBtn = e.target.closest("[data-task-delete]");
      if (delBtn) {
        e.stopPropagation();
        const tid = delBtn.dataset.taskDelete;
        // 行内二次确认：第一次点变成确认态，4 秒内再点才真的删，不弹系统窗
        if (delBtn.dataset.armed !== "1") {
          delBtn.dataset.armed = "1";
          delBtn.dataset.label = delBtn.textContent;
          delBtn.textContent = "再点一次，彻底删除";
          delBtn.classList.add("is-armed");
          clearTimeout(delBtn._armTimer);
          delBtn._armTimer = setTimeout(() => {
            if (!delBtn.isConnected) return;
            delBtn.dataset.armed = "";
            delBtn.textContent = delBtn.dataset.label || "删除";
            delBtn.classList.remove("is-armed");
          }, 4000);
          return;
        }
        delBtn.disabled = true;
        await api(`/api/tasks/${encodeURIComponent(tid)}`, { method: "DELETE" });
        toast("已删除学习任务");
        loadDashboard();
        return;
      }

      // 「⋯」菜单本身不该顺带把任务打开；顺便决定往上还是往下展开
      const moreToggle = e.target.closest(".task-more-toggle");
      if (moreToggle) {
        const more = moreToggle.closest(".task-more");
        requestAnimationFrame(() => {
          if (!more.open) {
            more.classList.remove("is-up");
            return;
          }
          const menu = more.querySelector(".task-more-menu");
          const rect = more.getBoundingClientRect();
          const need = (menu?.offsetHeight || 170) + 12;
          more.classList.toggle("is-up", window.innerHeight - rect.bottom < need);
        });
        return;
      }
      if (e.target.closest(".task-more")) return;

      const matSaveBtn = e.target.closest("[data-mat-save]");
      if (matSaveBtn && state.task) {
        const mid = matSaveBtn.dataset.matSave;
        const roleEl = document.querySelector(`[data-mat-role="${CSS.escape(mid)}"]`);
        const focusEl = document.querySelector(`[data-mat-focus="${CSS.escape(mid)}"]`);
        const res = await api(`/api/tasks/${encodeURIComponent(state.task.id)}/materials/${encodeURIComponent(mid)}`, {
          method: "PATCH",
          body: {
            roleNote: roleEl ? roleEl.value : "",
            focusRange: focusEl ? focusEl.value : "",
          },
        });
        state.task = res.task;
        toast("资料用途与重点页范围已保存");
        return;
      }

      const matDelBtn = e.target.closest("[data-mat-delete]");
      if (matDelBtn && state.task) {
        const mid = matDelBtn.dataset.matDelete;
        if (!confirm("确定从本任务移除这份资料吗？")) return;
        const res = await api(`/api/tasks/${encodeURIComponent(state.task.id)}/materials/${encodeURIComponent(mid)}`, {
          method: "DELETE",
        });
        state.task = res.task;
        syncHeader();
        renderSourcesDrawerPane();
        toast("已移除该份资料");
        return;
      }

      const openTaskEl = e.target.closest("[data-open-task]");
      if (openTaskEl) {
        const tid = openTaskEl.dataset.openTask;
        const res = await api(`/api/tasks/${encodeURIComponent(tid)}`);
        enterWorkspace(res.task);
        return;
      }

      const openParkedEl = e.target.closest("[data-open-parked]");
      if (openParkedEl) {
        const tid = openParkedEl.dataset.openParked;
        const thId = openParkedEl.dataset.thread;
        const res = await api(`/api/tasks/${encodeURIComponent(tid)}`);
        enterWorkspace(res.task, { forceThreadId: thId });
        return;
      }

      const pickNode = e.target.closest("[data-pick-node],[data-start-node]");
      if (pickNode) {
        const nid = pickNode.dataset.pickNode || pickNode.dataset.startNode;
        openAndMaybeStartNode(nid);
        return;
      }

      const pickEx = e.target.closest("[data-pick-example]");
      if (pickEx) {
        state.activeExampleId = pickEx.dataset.pickExample;
        switchStage("example");
        return;
      }

      // 内联例题卡上的「问一句 / 开始做」：进专注画布，那里有作答框与教练对话
      const inlineFocus = e.target.closest("[data-inline-focus]");
      if (inlineFocus) {
        state.activeExampleId = inlineFocus.dataset.inlineFocus;
        switchStage("example");
        return;
      }

      const toggleTurn = e.target.closest("[data-toggle-turn]");
      if (toggleTurn) {
        const k = toggleTurn.dataset.toggleTurn;
        if (state.foldedTurns.has(k)) state.foldedTurns.delete(k);
        else state.foldedTurns.add(k);
        renderStageNode();
        return;
      }

      const refreshSug = e.target.closest("#btn-refresh-suggestions");
      if (refreshSug) {
        refreshSuggestions();
        return;
      }

      const suggestBtn = e.target.closest("[data-click-suggest]");
      if (suggestBtn) {
        const question = suggestBtn.dataset.clickSuggest;
        const id = suggestBtn.dataset.suggestBlock;
        const block = id && suggestBtn.closest(".learn-block");
        if (block && !state.threadBusy) {
          const text = block.dataset.rawText || "";
          startInlineThreadDraft({ anchorType: "node", anchorId: state.activeNodeId, anchorBlock: id,
            quoteText: text.slice(0, 220), anchorContext: text });
          $("thread-ask-input").value = question;
          $("form-thread-ask").requestSubmit();
        } else if (!block) {
          sendNodeQuestion(question);
        }
        return;
      }

      const quickSay = e.target.closest("[data-quick-say]");
      if (quickSay) {
        sendNodeQuestion(quickSay.dataset.quickSay);
        return;
      }

      const exportInlineExample = e.target.closest("[data-inline-export-example]");
      if (exportInlineExample) {
        openExampleExport(exportInlineExample.dataset.inlineExportExample);
        return;
      }

      const exIntent = e.target.closest("[data-example-intent]");
      if (exIntent) {
        createExampleWithIntent(exIntent.dataset.exampleIntent, { trigger: exIntent });
        return;
      }


      const quickBlockAsk = e.target.closest("[data-quick-block-ask]");
      if (quickBlockAsk) {
        const [aType, aId, bId] = quickBlockAsk.dataset.quickBlockAsk.split("|");
        const blockDom = quickBlockAsk.closest(".learn-block");
        const rawText = (blockDom && blockDom.dataset.rawText) || "";
        startInlineThreadDraft({
          anchorType: aType,
          anchorId: aId,
          anchorBlock: bId,
          quoteText: rawText.slice(0, 220),
          anchorContext: rawText,
        });
        return;
      }

      // 针对这一段记笔记：把「第 N 问 · 该段首句」作为来源带进侧栏，
      // 以后在笔记库里能一眼看出这条笔记是从哪段讲解上记下来的。
      const noteBlockBtn = e.target.closest("[data-note-block]");
      if (noteBlockBtn) {
        const blockDom = noteBlockBtn.closest(".learn-block");
        const rawText = (blockDom && blockDom.dataset.rawText) || "";
        const t = state.task;
        const node = t ? (t.nodes || []).find((n) => n.id === state.activeNodeId) : null;
        const head = rawText.replace(/\s+/g, " ").trim().slice(0, 40);
        if (!(await openNotesForSource({
          taskId: t ? t.id : "",
          nodeId: node ? node.id : "",
          threadId: "",
          label: node ? `第 ${node.seq} 问${head ? ` · ${head}` : ""}` : head,
        }))) return;
        // 顺手把这段原文预填进编辑器：多数人记笔记就是「这段 + 一句自己的话」。
        // 用 quote 块而不是 "> " 字符串——侧栏正文是块编辑器，预填也得是块。
        const ed = ensureNoteEditor();
        if (ed && !state.noteId && head && ed.isEmpty()) {
          ed.setBlocks([{ t: "quote", x: head }, { t: "p", x: "" }]);
          ed.focusEnd();
        }
        return;
      }

      const copyBlockBtn = e.target.closest("[data-copy-block]");
      if (copyBlockBtn) {
        const blockDom = copyBlockBtn.closest(".learn-block");
        const rawText = (blockDom && blockDom.dataset.rawText) || "";
        if (!rawText) return;
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(rawText);
          } else {
            const ta = document.createElement("textarea");
            ta.value = rawText;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            ta.remove();
          }
          toast("已复制这一段内容");
        } catch (_err) {
          toast("复制失败，请手动选中复制");
        }
        return;
      }

      const rephraseBtn = e.target.closest("[data-rephrase-block]");
      if (rephraseBtn) {
        const blockDom = rephraseBtn.closest(".learn-block");
        const rawText = (blockDom && blockDom.dataset.rawText) || "";
        const snippet = rawText.replace(/\s+/g, " ").slice(0, 80);
        sendNodeQuestion(`针对这一段「${snippet}」，我还是觉得有点抽象，请换一个更直观的生活比喻或一步步大白话重新讲一遍，保留关键条件。`);
        return;
      }

      const openThBtn = e.target.closest("[data-open-thread]");
      if (openThBtn) {
        if (state.threadBusy) {
          toast("当前追问正在回答，完成后可切换对话");
          return;
        }
        state.activeThreadId = openThBtn.dataset.openThread;
        state.draftThreadAnchor = null;
        saveCursorQuietly({ threadId: state.activeThreadId });
        openDrawer("thread");
        return;
      }

      const retypesetBtn = e.target.closest("[data-retypeset-now]");
      if (retypesetBtn) {
        retypesetCurrentTask();
        return;
      }

      const regenThBtn = e.target.closest("[data-regen-thread]");
      if (regenThBtn && state.regenerateThreadReply) {
        await state.regenerateThreadReply(regenThBtn.dataset.regenThread);
        return;
      }

      const regenNodeBtn = e.target.closest("[data-regen-node]");
      if (regenNodeBtn) {
        await regenerateNodeReply(regenNodeBtn.dataset.regenNode);
        return;
      }

      const retryThBtn = e.target.closest("[data-retry-thread-ask]");
      if (retryThBtn && state.submitThreadQuestion) {
        // 移除先前失败时留下的乐观气泡与错误卡，干净重发
        document.querySelectorAll("#thread-messages .is-optimistic, #thread-messages .stream-error-card").forEach((el) => el.remove());
        await state.submitThreadQuestion(retryThBtn.dataset.retryThreadAsk);
        return;
      }

      const retryNodeBtn = e.target.closest("[data-retry-node-ask]");
      if (retryNodeBtn) {
        document.querySelectorAll("#node-dialogue-stream .stream-error-card").forEach((el) => el.remove());
        await sendNodeQuestion(retryNodeBtn.dataset.retryNodeAsk);
        return;
      }

      const jumpOriginBtn = e.target.closest("[data-jump-origin]");
      if (jumpOriginBtn && state.task) {
        if (state.threadBusy) {
          toast("当前追问正在回答，完成后可切换对话");
          return;
        }
        const th = (state.task.threads || []).find((x) => x.id === jumpOriginBtn.dataset.jumpOrigin);
        if (th) jumpToThreadOrigin(th);
        return;
      }

      const citeBtn = e.target.closest("[data-cite]");
      if (citeBtn) {
        state.highlightChunkLabel = citeBtn.dataset.cite;
        openDrawer("sources");
        return;
      }

      const visionBtn = e.target.closest("[data-run-vision]");
      if (visionBtn && state.task) {
        const cid = visionBtn.dataset.runVision;
        const pdfFile = visionBtn.dataset.pdfFile || "";
        const pdfPage = Number(visionBtn.dataset.pdfPage || 0);
        const hit = findChunkById(cid);
        const body = { force: true };
        visionBtn.disabled = true;
        try {
          // PDF 页默认没有单页渲染图：点「细看」时在本地渲染这一页再上传，只对真看过的页花图片 Token
          if (pdfFile && pdfPage && hit && !hit.chunk.pageImageRel) {
            visionBtn.textContent = `渲染第 ${pdfPage} 页…`;
            const resp = await fetch(`/learn/api/files/${pdfFile}`, { credentials: "same-origin" });
            if (!resp.ok) throw new Error("原 PDF 读取失败，请刷新后重试");
            const blob = new Blob([await resp.arrayBuffer()], { type: "application/pdf" });
            body.imageDataUrl = await window.LearnCore.renderPdfPage(blob, pdfPage);
          }
          visionBtn.textContent = "解析图面中…";
          const res = await api(
            `/api/tasks/${encodeURIComponent(state.task.id)}/chunks/${encodeURIComponent(cid)}/vision`,
            { method: "POST", body }
          );
          state.task = res.task;
          renderSourcesDrawerPane();
          toast("图面结构解析已缓存，后续提问将自动引用");
        } catch (err) {
          toast(err.message);
          renderSourcesDrawerPane();
        }
        return;
      }

      const clearImgBtn = e.target.closest("[data-clear-img]");
      if (clearImgBtn) {
        clearComposerImage(clearImgBtn.dataset.clearImg);
        return;
      }

      const gapBtn = e.target.closest("[data-gap-act]");
      if (gapBtn && state.task) {
        const [gid, dec] = gapBtn.dataset.gapAct.split("|");
        const res = await api(
          `/api/tasks/${encodeURIComponent(state.task.id)}/gaps/${encodeURIComponent(gid)}`,
          { method: "PATCH", body: { decision: dec } }
        );
        state.task = res.task;
        if (dec === "teach_now" && res.newNode) {
          openAndMaybeStartNode(res.newNode.id);
        } else {
          renderStageGaps();
        }
        return;
      }

      if (["btn-self-next", "btn-guided-next"].includes(e.target.id)) {
        stepExampleAction("reveal_next");
        return;
      }
      if (e.target.id === "btn-self-all" || e.target.id === "btn-guided-all") {
        stepExampleAction("reveal_all");
        return;
      }
      const selfHint = e.target.closest("[data-self-hint]");
      if (selfHint) {
        const hintBox = $("ex-self-hint-box");
        if (hintBox) {
          hintBox.hidden = !hintBox.hidden;
        } else {
          toast(`提示：${selfHint.dataset.selfHint}`, 5000);
        }
      }
    });

    let dashSearchTimer = null;
    const dashSearchEl = $("dash-search-input");
    if (dashSearchEl) {
      dashSearchEl.addEventListener("input", () => {
        clearTimeout(dashSearchTimer);
        dashSearchTimer = setTimeout(() => {
          state.dashSearchQ = dashSearchEl.value.trim();
          loadDashboard();
        }, 220);
      });
    }

    // 学习记录信息：标题与标签的人工入口
    $("btn-manage-tags")?.addEventListener("click", () => openTagManager());
    $("btn-save-task-meta")?.addEventListener("click", () => saveTaskMeta());
    $("btn-task-meta-addtag")?.addEventListener("click", () => createTagFrom("task-meta-newtag", { select: true }));

    [["ch-newtag", "chapter"], ["pt-newtag", "point"]].forEach(([id, mode]) => {
      $(id)?.addEventListener("keydown", (e) => {
        if (e.key !== "Enter") return;
        e.preventDefault(); // 别把建分类当成提交建单
        void createTagForPanel(mode);
      });
    });
    $("task-meta-newtag")?.addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      e.preventDefault();
      createTagFrom("task-meta-newtag", { select: true });
    });
    $("btn-create-tag")?.addEventListener("click", () => createTagFrom("tag-new-name"));
    $("tag-new-name")?.addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      e.preventDefault();
      createTagFrom("tag-new-name");
    });

    // 同步建单资料用途说明与重点页范围输入
    document.addEventListener("input", (e) => {
      if (e.target.matches(".staged-mat-role")) {
        const m = e.target.dataset.stageMode;
        const idx = Number(e.target.dataset.stageIdx);
        const arr = m === "chapter" ? state.stagedChapterMats : state.stagedPointMats;
        if (arr[idx]) arr[idx].roleNote = e.target.value;
      } else if (e.target.matches(".staged-mat-focus")) {
        const m = e.target.dataset.stageFocusMode;
        const idx = Number(e.target.dataset.stageFocusIdx);
        const arr = m === "chapter" ? state.stagedChapterMats : state.stagedPointMats;
        if (arr[idx]) arr[idx].focusRange = e.target.value;
      }
    });

    // 全局 Ctrl+V 粘贴截图支持（建单面板 + 逐问输入框 + 就地追问框 + 例题框）
    document.addEventListener("paste", async (e) => {
      if (e.defaultPrevented || !e.clipboardData) return;
      const isImage = (item) => item.type && item.type.startsWith("image/");
      const items = Array.from(e.clipboardData.items || []).filter(isImage);
      const fromItems = items.map((item) => item.getAsFile()).filter(Boolean);
      const files = fromItems.length ? fromItems : Array.from(e.clipboardData.files || []).filter(isImage);
      if (!files.length) return;
      const file = files[0];

      const activeEl = document.activeElement;
      if (activeEl && activeEl.closest("#form-thread-ask")) {
        e.preventDefault();
        setComposerImage("thread", await compressImageFile(file));
        toast("已在追问中附上剪贴板图片");
      } else if (activeEl && activeEl.closest("#form-ex-step")) {
        e.preventDefault();
        setComposerImage("example", await compressImageFile(file));
        toast("已在例题试算中附上草稿截图");
      } else if (activeEl && activeEl.closest("#form-node-ask")) {
        e.preventDefault();
        setComposerImage("node", await compressImageFile(file));
        toast("已在提问框附上剪贴板图片");
      } else if (!$('view-dashboard').hidden && !document.querySelector('dialog[open]')) {
        const mode = !$('panel-create-point').hidden ? 'point' : !$('panel-create-chapter').hidden ? 'chapter' : '';
        if (!mode) return;
        e.preventDefault();
        const added = await stageFilesInto(mode, files, { pasted: true });
        if (added === files.length) toast(added === 1 ? "已添加截图资料" : `已添加 ${added} 张截图资料`);
      }
    });

    // -------------------- 划词就地追问浮标 --------------------
    let pendingSelection = null;
    let pressedSelection = null;
    let selectionFrame = 0;
    const pop = $("selection-popover");
    const askSelection = $("btn-pop-ask");
    const workspace = $("view-workspace");
    const learnBar = document.querySelector(".learn-bar");
    const touchSelection = window.matchMedia("(max-width: 780px), (pointer: coarse)");
    const selectionBlock = (node) => (node.nodeType === 1 ? node : node.parentElement)
      ?.closest(".learn-block .prose-content")?.closest(".learn-block");

    function hideSelection() {
      pendingSelection = null;
      pop.hidden = true;
    }

    function checkTextSelection() {
      const selection = window.getSelection();
      if (!selection?.rangeCount || selection.isCollapsed || !state.task || workspace.hidden || state.drawerOpen) {
        return hideSelection();
      }
      const quote = selection.toString().trim();
      if (!quote || quote.length > 600) return hideSelection();

      const range = selection.getRangeAt(0);
      const block = selectionBlock(range.startContainer);
      const endBlock = selectionBlock(range.endContainer);
      if (!block || !endBlock || !workspace.contains(block) || !workspace.contains(endBlock)) {
        return hideSelection();
      }

      const rect = range.getBoundingClientRect();
      const viewport = window.visualViewport;
      const top = viewport?.offsetTop ?? 0;
      const bottom = top + (viewport?.height ?? window.innerHeight);
      const headerBottom = Math.max(top, learnBar.getBoundingClientRect().bottom);
      if ((!rect.width && !rect.height) || rect.bottom <= headerBottom || rect.top >= bottom) {
        return hideSelection();
      }

      pendingSelection = {
        anchorType: block.dataset.anchorType,
        anchorId: block.dataset.anchorId,
        anchorBlock: block.dataset.blockId,
        quoteText: quote,
        anchorContext: block.dataset.rawText || quote,
      };
      const onTouch = touchSelection.matches;
      pop.classList.toggle("is-touch-selection", onTouch);
      pop.hidden = false;
      const leftEdge = viewport?.offsetLeft ?? 0;
      const width = viewport?.width ?? window.innerWidth;
      if (onTouch) {
        pop.classList.remove("is-below");
        pop.style.left = `${leftEdge + width / 2}px`;
        pop.style.top = `${headerBottom + 8}px`;
        return;
      }

      const above = rect.top - pop.offsetHeight - 8 > headerBottom + 4;
      const safe = pop.offsetWidth / 2 + 8;
      const left = Math.min(leftEdge + width - safe, Math.max(leftEdge + safe, rect.left + rect.width / 2));
      pop.style.left = `${left}px`;
      pop.style.top = `${above ? rect.top : Math.max(headerBottom + 4, Math.min(rect.bottom, bottom - pop.offsetHeight - 12))}px`;
      pop.classList.toggle("is-below", !above);
    }

    function scheduleSelectionCheck() {
      if (selectionFrame) return;
      selectionFrame = requestAnimationFrame(() => {
        selectionFrame = 0;
        checkTextSelection();
      });
    }

    // 手机长按和拖动系统选区手柄时，浏览器会改变选区，未必再触发页面的 touchend。
    document.addEventListener("selectionchange", scheduleSelectionCheck);
    document.addEventListener("mouseup", scheduleSelectionCheck);
    document.addEventListener("touchend", scheduleSelectionCheck);
    document.addEventListener("scroll", () => {
      if (!pop.hidden) scheduleSelectionCheck();
    }, true);
    window.visualViewport?.addEventListener("resize", scheduleSelectionCheck);
    window.visualViewport?.addEventListener("scroll", scheduleSelectionCheck);

    askSelection.onpointerdown = (event) => {
      pressedSelection = pendingSelection;
      event.preventDefault();
    };
    askSelection.onpointercancel = () => { pressedSelection = null; };
    askSelection.onclick = () => {
      const anchor = pressedSelection || pendingSelection;
      pressedSelection = null;
      if (!anchor) return;
      hideSelection();
      window.getSelection()?.removeAllRanges();
      startInlineThreadDraft(anchor);
    };
  }

  function renderCurrentMainStage() {
    if (state.view === "node") renderStageNode();
    else if (state.view === "example") renderStageExample();
    else if (state.view === "review") renderStageReview();
    else if (state.view === "guide") renderStageGuide();
  }

  // -------------------- 启动入口（支持 URL 参数与 Practice 跨站拉起） --------------------
  // 划词追问提示只对第一次进来的人有价值，关掉后不再出现（localStorage 记住）。
  // 收起提示不影响选择正文后发起追问。
  const TIP_KEY = "learn.tip.selection.dismissed";
  function initSelectTip() {
    const bar = $("select-tip-bar");
    const btn = $("btn-dismiss-tip");
    if (!bar || !btn) return;
    let dismissed = false;
    try {
      dismissed = localStorage.getItem(TIP_KEY) === "1";
    } catch (_e) {}
    if (dismissed) {
      bar.hidden = true;
      return;
    }
    btn.onclick = () => {
      bar.hidden = true;
      try {
        localStorage.setItem(TIP_KEY, "1");
      } catch (_e) {}
    };
  }

  async function boot() {
    bindEvents();
    initSelectTip();
    const params = new URLSearchParams(location.search);
    const taskId = params.get("task") || "";
    const forceThread = params.get("thread") || "";
    const resultScope = params.get("result") || "";
    const autoBoot = params.get("boot") === "1";
    const backParam = params.get("back") || "";
    if (backParam.startsWith("/") || backParam.startsWith("https://")) {
      state.returnBackOverride = backParam;
    }

    try {
      state.ai = await api("/api/settings");
    } catch (_e) {}

    // 顺手把笔记数拉到顶栏角标上：失败不提示、不阻塞，
    // 笔记是辅助功能，不该因为它在启动时报错就让整个精通打不开。
    loadNoteTree().catch(() => {});

    if (taskId) {
      try {
        const res = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
        let task = res.task;
        const emptyStart = !task.nodes || !task.nodes.length || (task.mode === "point" && !(task.nodes[0].messages || []).length);
        if (autoBoot && emptyStart && state.ai && state.ai.configured) {
          enterWorkspace(task);
          $("btn-banner-retry").click();
          return;
        }
        enterWorkspace(task, { forceThreadId: forceThread });
        if (resultScope) window.LearnRecords.openResults(task, resultScope);
        return;
      } catch (err) {
        toast(err.message || "无法加载指定学习任务");
      }
    }

    await loadDashboard();

    const preMode = params.get("mode");
    if (preMode === "point" || preMode === "chapter") {
      toggleCreateMode(preMode);
      const pTitle = params.get("prefillTitle") || "";
      const pGoal = params.get("prefillGoal") || "";
      if (preMode === "point") {
        if (pTitle) $("pt-title").value = pTitle;
        if (pGoal) {
          $("pt-goal").value = pGoal;
          // 折叠区默认收起：预填了内容就展开，否则用户看不见自己带过来的信息
          const fold = $("fold-pt-goal");
          if (fold) fold.open = true;
        }
      } else {
        if (pTitle) $("ch-title").value = pTitle;
        if (pGoal) {
          $("ch-goal").value = pGoal;
          const fold = $("fold-ch-goal");
          if (fold) fold.open = true;
        }
      }
    }
  }

  boot();
})();
