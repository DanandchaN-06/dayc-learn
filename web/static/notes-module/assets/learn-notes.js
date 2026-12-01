/* 笔记库，按子笔记库浏览笔记本和便签，两者使用相同编辑器。 */
(function () {
  "use strict";

  const { esc, toast, api, streamPost, formatRelTime, noteShelves, noteKindLabel, noteDraftShelf } = window.LearnCore;

  const ask = window.NotesFrame?.ask || ((message, initial) =>
    initial === undefined ? confirm(message) : prompt(message, initial));
  const $ = (id) => document.getElementById(id);
  const mobileLayout = window.matchMedia("(max-width: 900px)");

  const state = {
    tree: null,
    shelves: [],
    shelfId: "",
    notes: [],
    current: null, // id 为空表示还没保存的笔记
    savedFields: null,
    busy: false,
    openRequest: 0,
    listRequest: 0,
    movingFolder: null,
    q: "",
    expanded: new Set(), // 展开的笔记库/子笔记库 id
    // 多选合并允许跨分区选择。
    selectMode: false,
    selected: new Set(),
  };

  // 块编辑器实例：正文的一切（块结构、行内格式、公式编译、选区）都归它管。
  // 页面负责标题、目录、标签与保存。
  let editor = null;
  let noteSave = null;
  let journal = null;
  let tagsJournal = null;
  const noteCreation = window.NoteEditor.createNoteSubmitter((body) => api("/api/notes", { method: "POST", body }));

  // -------------------- 数据 --------------------

  async function loadTree() {
    const data = await api("/api/notes/tree");
    state.tree = data;
    if (!journal && data.owner) journal = window.NoteSafety.journal(data.owner, "library");
    state.shelves = noteShelves(data);
    if (!state.expanded.size) {
      for (const library of data.libraries || []) state.expanded.add(library.id);
    }
    renderTree();
    renderShelfSelect();
  }

  async function loadNotes(append = false, minimum = 0, restartOnChange = true) {
    // 搜索跨分区，普通浏览按当前分区取。
    const request = ++state.listRequest;
    const params = new URLSearchParams();
    if (state.q) {
      params.set("q", state.q);
    } else if (state.shelfId) {
      params.set("shelfId", state.shelfId);
    }
    let notes = append ? [...state.notes] : [];
    const desired = append ? notes.length + 100 : Math.max(100, state.notes.length, minimum);
    let snapshot = append ? state.listSnapshot : "";
    let offset = notes.length;
    let data;
    try {
      do {
        params.set("offset", offset);
        params.set("limit", Math.min(300, desired - notes.length));
        if (offset && snapshot) params.set("snapshot", snapshot);
        data = await api(`/api/notes?${params}`);
        if (request !== state.listRequest) return;
        notes.push(...(data.notes || []));
        snapshot = data.snapshot;
        offset = data.nextOffset;
      } while (data.hasMore && notes.length < desired);
    } catch (error) {
      if (request !== state.listRequest) return;
      if (error.status === 409 && restartOnChange) return loadNotes(false, desired, false);
      throw error;
    }
    state.notes = notes;
    state.listSnapshot = snapshot;
    state.noteTotal = data.total;
    $("notes-load-more").hidden = !data.hasMore;
    renderList();
    return state.notes;
  }

  // -------------------- 渲染：目录树 --------------------

  function folderRow(kind, id, name, count, opts = {}) {
    const hasKids = Boolean(opts.hasKids);
    const open = state.expanded.has(id);
    const active = kind === "shelf" && state.shelfId === id;
    return `
      <div class="tree-row ${active ? "is-active" : ""} ${opts.depth ? `depth-${opts.depth}` : ""}" data-tree-row="${esc(id)}">
        ${
          hasKids
            ? `<button type="button" class="tree-caret" data-toggle="${esc(id)}" aria-label="展开/收起">${open ? "▾" : "▸"}</button>`
            : `<span class="tree-caret is-leaf">·</span>`
        }
        <button type="button" class="tree-name" data-${kind}="${esc(id)}" title="${esc(name)}">
          ${esc(name)}${count ? `<span class="tree-count">${count}</span>` : ""}
        </button>
        <span class="tree-actions">
          ${opts.canAddChild ? `<button type="button" class="tree-act" data-add-child="${kind}|${esc(id)}" title="新建${opts.childLabel || "子项"}">＋</button>` : ""}
          ${kind === "library" ? "" : `<button type="button" class="tree-act" data-move-folder="${kind}|${esc(id)}" title="移动到…">↗</button>`}
          <button type="button" class="tree-act" data-rename="${kind}|${esc(id)}" title="重命名">✎</button>
          <button type="button" class="tree-act" data-del-folder="${kind}|${esc(id)}" title="删除">🗑</button>
        </span>
      </div>`;
  }

  function renderTree() {
    const tree = state.tree;
    if (!tree) return;
    $("notes-total").textContent = `共 ${tree.total || 0} 条笔记`;
    const libs = tree.libraries || [];
    if (!libs.length) {
      $("notes-tree").innerHTML = '<p class="tree-empty">还没有目录。新笔记保存时会自动创建默认分区。</p>';
      return;
    }
    const html = libs
      .map((lib) => {
        const open = state.expanded.has(lib.id);
        const shelves = (lib.shelves || []).map((shelf) =>
          folderRow("shelf", shelf.id, shelf.name, shelf.noteCount, {
            depth: 2,
            canAddChild: true,
            childLabel: "笔记本",
          })
        ).join("");
        return (
          folderRow("library", lib.id, lib.name, lib.noteCount, {
            depth: 1,
            hasKids: (lib.shelves || []).length > 0,
            canAddChild: true,
            childLabel: "子笔记库",
          }) + (open ? `<div class="tree-kids">${shelves}</div>` : "")
        );
      })
      .join("");

    $("notes-tree").innerHTML =
      `<button type="button" class="tree-row tree-all ${state.shelfId ? "" : "is-active"}" data-tree-all="1">
        <span class="tree-caret is-leaf">·</span>
        <span class="tree-name">全部笔记<span class="tree-count">${tree.total || 0}</span></span>
      </button>` + html;
  }

  function renderShelfSelect(keepSelection = true) {
    const select = $("ed-shelf");
    const selected = (keepSelection && state.shelves.some((shelf) => shelf.id === select.value) && select.value)
      || state.current?.shelfId;
    select.replaceChildren();
    if (!selected && !state.shelves.length) select.add(new Option("保存时自动创建默认分区", ""));
    for (const shelf of state.shelves) select.add(new Option(shelf.label, shelf.id));
    if (selected) select.value = selected;
  }

  // -------------------- 渲染：列表 --------------------

  function excerpt(text) {
    const raw = String(text || "")
      // 先把行内/独立公式里的花括号、下划线、尖角去掉：$U_{oc}$ 在摘要里变成 "U [oc]" 很难看，
      // 而摘要只有两行，没空间放真公式（真公式在右侧编辑器里能正常渲染）。
      .replace(/\$\$?([^$]*)\$\$?/g, (_, inner) => inner.replace(/[_^{}\\]+/g, ""))
      .replace(/```[\s\S]*?```/g, " ")
      .replace(/[#>*`_~\-]+/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    return raw.slice(0, 110);
  }

  function renderList() {
    const box = $("notes-list");
    const crumb = $("list-crumb");
    const shelf = state.shelves.find((item) => item.id === state.shelfId);

    if (state.q) {
      crumb.innerHTML = `搜索「${esc(state.q)}」· 跨全部笔记库 · ${state.noteTotal ?? state.notes.length} 条`;
    } else if (shelf) {
      crumb.innerHTML = `${esc(shelf.libraryName)} › <strong>${esc(shelf.name)}</strong>`;
    } else {
      crumb.innerHTML = `全部笔记 · ${state.noteTotal ?? state.notes.length} 条`;
    }

    if (!state.notes.length) {
      box.innerHTML = state.q
        ? '<div class="list-empty">没有匹配的笔记，换个词试试。</div>'
        : '<div class="list-empty"><p>还没有笔记。</p><button type="button" class="btn primary" data-new-here>新建笔记本</button></div>';
      return;
    }

    box.innerHTML = state.notes
      .map((n) => {
        const active = state.current && state.current.id === n.id;
        const picked = state.selected.has(n.id);
        // 用 div 而不是 button：多选时里面要放 checkbox，button 里嵌表单控件是非法结构，
        // 浏览器会把它挪出去，点击事件也就跟着错位。role/tabindex 补回可访问性。
        return `
        <div class="note-item ${active ? "is-active" : ""} ${picked ? "is-picked" : ""}"
             role="button" tabindex="0" data-open-note="${esc(n.id)}"
             ${state.selectMode ? `aria-pressed="${picked}"` : active ? 'aria-current="true"' : ""}>
          <span class="note-check" data-check-note="${esc(n.id)}" title="选中这条">
            <span class="note-check-box" aria-hidden="true">${picked ? "✓" : ""}</span>
          </span>
          <div class="note-item-top">
            ${n.pinned ? `<span class="note-pin">📌</span>` : ""}
            <span class="note-item-title">${esc(n.title || "（无标题）")}</span>
            <span class="note-item-time">${esc(formatRelTime(n.updated))}</span>
          </div>
          <div class="note-item-excerpt">${esc(window.LearnCore.noteMatchExcerpt(n.content, state.q) || excerpt(n.content))}</div>
          <div class="note-item-foot">
            <span class="note-item-path">${noteKindLabel(n.kind)}${n.shelfName ? ` · ${esc(n.libraryName)} / ${esc(n.shelfName)}` : ""}</span>
            ${n.tags ? `<span class="note-item-tags">${esc(n.tags)}</span>` : ""}
            ${n.sourceLabel ? `<span class="note-item-src">📝 ${esc(n.sourceLabel)}</span>` : ""}
          </div>
        </div>`;
      })
      .join("");

    $("notes-list").classList.toggle("is-selecting", state.selectMode);
  }

  // -------------------- 多选合并 --------------------

  function togglePick(id) {
    const focused = document.activeElement?.dataset.openNote === id;
    if (!id) return;
    if (state.selected.has(id)) state.selected.delete(id);
    else state.selected.add(id);
    renderList();
    if (focused) $("notes-list").querySelector(`[data-open-note="${CSS.escape(id)}"]`)?.focus({ preventScroll: true });
    renderMergeBar();
  }

  function renderMergeBar() {
    const bar = $("notes-merge-bar");
    const modeBtn = $("btn-select-mode");
    if (!bar || !modeBtn) return;
    modeBtn.textContent = state.selectMode ? "退出多选" : "多选";
    modeBtn.classList.toggle("is-on", state.selectMode);
    bar.hidden = !state.selectMode;
    const n = state.selected.size;
    $("merge-count").textContent = n ? `已选 ${n} 条` : "点笔记左侧方框选中，可跨分区";
    $("btn-merge-run").disabled = n < 2;
  }

  function setSelectMode(on) {
    state.selectMode = !!on;
    if (!on) state.selected.clear();
    renderList();
    renderMergeBar();
  }

  async function runMerge() {
    const ids = Array.from(state.selected);
    if (ids.length < 2) return;
    const btn = $("btn-merge-run");
    const polish = Boolean($("merge-polish")?.checked);
    const oldLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = polish ? "正在排版…" : "正在合并…";
    try {
      if (!(await noteSave.flush())) return;
      const body = { noteIds: ids, shelfId: state.shelfId || "", polish };
      // polish 会调模型（几十秒），走流式免得网关先超时；纯拼接是本地操作，直接请求。
      const res = polish
        ? await streamPost("/api/notes/merge", body, () => {}, { idleTimeoutMs: 120000 })
        : await api("/api/notes/merge", { method: "POST", body });
      state.tree = res.tree;
      state.shelves = noteShelves(res.tree);
      renderTree();
      renderShelfSelect();
      setSelectMode(false);
      await loadNotes();
      await openNote(res.note.id);
      toast(`已合并成《${res.note.title}》，原来的 ${ids.length} 条都还在。`, 4000);
    } catch (err) {
      toast(err.message);
    } finally {
      btn.textContent = oldLabel;
      btn.disabled = state.selected.size < 2;
    }
  }

  // -------------------- 渲染：编辑器 --------------------

  function markEdited() {
    noteSave.schedule();
    syncUndoBtn();
  }

  function currentDraft() {
    return { ...state.current, title: $("ed-title").value, tags: $("ed-tags").value,
      shelfId: $("ed-shelf").value, blocks: editor.getBlocks() };
  }

  function stashDraft(target = journal) {
    if (target && state.current) target.write(currentDraft());
  }

  async function saveConflictCopy() {
    if (!state.current || state.busy) return;
    state.current = { ...state.current, id: "", revision: 1 };
    state.savedFields = null;
    noteCreation.reset();
    $("ed-title").value = `${($("ed-title").value || "笔记").slice(0, 195)} · 副本`;
    markEdited();
    await noteSave.flush();
  }

  async function openLatestAfterConflict() {
    const current = state.current;
    if (!current?.id || state.busy) return;
    const button = $("ed-conflict-latest");
    button.disabled = true;
    try {
      const latest = await api(`/api/notes/${encodeURIComponent(current.id)}`)
        .then(({ note }) => note, (error) => { if (error.status !== 404) throw error; return null; });
      if (state.current !== current || state.busy) return;
      if (!window.NoteSafety.keepDraft(state.tree?.owner, currentDraft())) return;
      if (!noteSave.releaseConflict()) return;
      journal?.clear();
      state.current = latest;
      renderEditor();
      renderList();
      loadNotes().catch(() => {});
      toast(latest ? "已打开最新版本。你的改动可在「恢复」中找回。" : "原笔记已不可用。你的改动可在「恢复」中找回。");
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  }

  async function showRecovery(noteId = "") {
    if (state.busy || !(await noteSave.flush()) || state.busy) return;
    await window.NoteSafety.openRecovery({ owner: state.tree?.owner, noteId,
      onRestore: async (note) => { state.current = null; await loadTree(); await loadNotes(); await openNote(note.id); },
      onDraft: async (draft) => {
        if (!(await newNote(draft.kind || "sticky", noteDraftShelf(state.shelves, draft)))) return false;
        const { taskId, nodeId, threadId, sourceLabel } = draft;
        Object.assign(state.current, { taskId, nodeId, threadId, sourceLabel });
        $("ed-title").value = draft.title || "恢复的草稿"; $("ed-tags").value = draft.tags || "";
        editor.setBlocks(Array.isArray(draft.blocks) ? draft.blocks : window.NoteEditor.mdToBlocks(draft.content || ""));
        markEdited(); return await noteSave.flush();
      },
    });
  }

  function syncUndoBtn() {
    const btn = $("ed-undo");
    if (!btn) return;
    const n = editor ? editor.undoDepth() : 0;
    btn.hidden = n === 0;
    btn.textContent = n > 1 ? `↶ 撤销（${n}）` : "↶ 撤销";
  }

  function renderEditor() {
    const cur = state.current;
    noteCreation.reset();
    updateNoteLocation(cur?.id);
    tagsJournal = null;
    $("editor-empty").hidden = Boolean(cur);
    $("editor-body").hidden = !cur;
    if (!cur) {
      setFocusMode(false);
      return;
    }
    $("ed-operation").textContent = "";
    $("ed-outline").open = false;

    $("ed-title").value = cur.title || "";
    $("ed-tags").value = cur.tags || "";
    renderShelfSelect(false);
    $("ed-kind").textContent = noteKindLabel(cur.kind);
    renderPin(Boolean(cur.pinned));
    $("ed-pin").hidden = !cur.id;
    $("ed-source").textContent = cur.sourceLabel ? `来源：${cur.sourceLabel}` : "";
    $("ed-updated").textContent = cur.updated ? `最后修改 ${formatRelTime(cur.updated)}` : "尚未保存";
    $("ed-delete").hidden = !cur.id;
    editor.loadNote(cur);
    state.savedFields = cur.id ? {
      title: cur.title || "", tags: cur.tags || "", shelfId: cur.shelfId,
      blocks: JSON.stringify(editor.getBlocks()), pinned: Boolean(cur.pinned),
    } : null;
    $("ed-hint").textContent = cur.id ? "已保存" : "输入后自动保存";
    $("ed-hint").dataset.saveStatus = cur.id ? "saved" : "idle";
    $("ed-save-retry").hidden = true;
    $("ed-conflict-copy").hidden = true;
    $("ed-conflict-latest").hidden = true;
    $("ed-history").hidden = !cur.id;
    syncUndoBtn();
  }

  function updateNoteLocation(noteId) {
    const url = new URL(location.href);
    if (noteId) url.searchParams.set("note", noteId);
    else url.searchParams.delete("note");
    if (url.href !== location.href) history.replaceState(history.state, "", url);
  }

  // -------------------- 操作 --------------------

  async function openNote(noteId, focusEditor = false) {
    if (state.busy) return;
    const request = ++state.openRequest;
    if (!(await noteSave.flush()) || request !== state.openRequest) return;
    try {
      const data = await api(`/api/notes/${encodeURIComponent(noteId)}`);
      if (!(await noteSave.flush()) || request !== state.openRequest || state.busy) return;
      if (state.current?.id !== noteId || data.note.revision > state.current.revision) {
        state.current = data.note;
        renderEditor();
      }
      renderList();
      setTreeOpen(false);
      if (focusEditor) editor.focus("start");
      revealMobileEditor();
    } catch (err) {
      if (request === state.openRequest) toast(err.message);
    }
  }

  async function newNote(kind, shelfId = state.shelfId || state.shelves[0]?.id || "") {
    if (state.busy) return;
    const request = ++state.openRequest;
    if (!(await noteSave.flush()) || request !== state.openRequest) return;
    state.current = { id: "", kind, shelfId, title: "", content: "", tags: "", pinned: false, updated: 0 };
    renderEditor();
    renderList();
    revealMobileEditor();
    $("ed-title").focus();
    return true;
  }

  async function openShelf(shelfId) {
    if (state.busy) return;
    const request = ++state.openRequest;
    if (!(await noteSave.flush()) || request !== state.openRequest) return;
    clearTimeout(state._qTimer);
    $("notes-search").value = "";
    state.q = "";
    state.shelfId = shelfId;
    renderTree();
    setTreeOpen(false);
    if (shelfId && state.current?.shelfId !== shelfId) {
      state.current = null;
      renderEditor();
    }
    state.notes = [];
    await loadNotes();
    return request === state.openRequest;
  }

  async function persistNote() {
    const uploads = editor.waitForMedia();
    if (uploads) await uploads;
    const cur = state.current;
    if (!cur) return false;
    const title = $("ed-title").value.trim();
    const tags = $("ed-tags").value.trim();
    if (!cur.id && !noteCreation.pending() && !title && editor.isEmpty()) return false;
    const shelfId = $("ed-shelf").value || cur.shelfId || "";
    const fields = { title, tags, blocks: JSON.stringify(editor.getBlocks()) };
    if (shelfId) fields.shelfId = shelfId;
    if (cur.id) fields.pinned = $("ed-pin").getAttribute("aria-pressed") === "true";
    const body = Object.fromEntries(Object.entries(fields).filter(([key, value]) => value !== state.savedFields?.[key]));
    if (cur.id && !Object.keys(body).length) return;
    if (cur.id) body.expectedRevision = cur.revision;
    else {
      const { taskId, nodeId, threadId, sourceLabel } = cur;
      Object.assign(body, { kind: cur.kind, taskId, nodeId, threadId, sourceLabel });
    }
    const { note, tree, submitted = fields, hasNewEdits } = cur.id
      ? await api(`/api/notes/${encodeURIComponent(cur.id)}`, { method: "PATCH", body })
      : await noteCreation.save(body, fields);
    state.current = note;
    if (!cur.id) updateNoteLocation(note.id);
    state.savedFields = { ...submitted, shelfId: note.shelfId, pinned: Boolean(note.pinned) };
    if (!cur.id && note.revision > 1) {
      state.current = { ...note, revision: 1 };
      throw Object.assign(new Error("首次保存已成功，随后这条笔记在另一处被修改。请保留草稿后打开最新版本。"), { status: 409 });
    }
    if (!cur.id) renderPin(Boolean(note.pinned));
    $("ed-updated").textContent = `最后修改 ${formatRelTime(note.updated)}`;
    $("ed-pin").hidden = false;
    $("ed-delete").hidden = false;
    $("ed-history").hidden = false;
    if (tree && (!cur.id || cur.shelfId !== note.shelfId)) {
      state.tree = tree;
      state.shelves = noteShelves(tree);
      renderTree();
      renderShelfSelect();
    }
    loadNotes().catch(() => {});
    if (hasNewEdits) noteSave.schedule();
  }

  async function polishNote(sel) {
    const cur = state.current;
    if (!cur || state.busy) return;
    // 有选区就只排选中的那几块：用户选了五行，说明他只想理顺这五行
    const range = sel || editor.getSelection();
    const request = editor.polishRequest($("ed-title").value.trim(), range);
    if (request.content.trim().length < 4) {
      toast(range ? "选中的内容太短了，先多写几句" : "先写几句，再让 AI 排版");
      return;
    }
    const original = JSON.stringify(editor.getBlocks());
    state.busy = true;
    const btn = $("ed-polish");
    btn.disabled = true;
    btn.textContent = range ? `排版选中 ${range.count} 块…` : "排版中…";
    const hint = $("ed-operation");
    hint.textContent = range ? `正在重排选中的 ${range.count} 块…` : "正在整理…";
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
      if (JSON.stringify(editor.getBlocks()) !== original) {
        hint.textContent = "笔记已变动，请对最新内容重新排版。";
        return;
      }
      // 先存快照再改：AI 排版是唯一会「整段换掉你写的东西」的操作，必须能退回去
      const blocks = editor.polishedBlocks(draft, request);
      editor.pushUndo(range ? `选中 ${range.count} 块` : "整篇");
      if (range) editor.replaceSelection(range, blocks);
      else editor.setBlocks(blocks, true);
      if (draft.title && !$("ed-title").value.trim()) $("ed-title").value = draft.title;
      markEdited();
      hint.textContent = "排版结果已回填，可撤销，改动会自动保存。";
      toast(range ? `已重排选中的 ${range.count} 块` : "已整理成结构化笔记");
    } catch (err) {
      hint.textContent = "";
      toast(err.message);
    } finally {
      state.busy = false;
      btn.disabled = false;
      btn.textContent = "✨ AI 排版";
    }
  }

  function undoPolish() {
    const label = editor.undo();
    if (!label) {
      toast("没有可撤销的操作");
      return;
    }
    syncUndoBtn();
    toast(`已撤销「${label}」`);
  }

  function renderPin(pinned) {
    const button = $("ed-pin");
    button.setAttribute("aria-pressed", String(pinned));
    button.textContent = pinned ? "取消置顶" : "置顶";
  }

  function togglePin() {
    if (state.busy || !state.current?.id) return;
    renderPin($("ed-pin").getAttribute("aria-pressed") !== "true");
    markEdited();
    return noteSave.flush();
  }

  async function deleteNote() {
    if (state.busy) return;
    if (!(await noteSave.flush()) || state.busy) return;
    const cur = state.current;
    if (!cur || !cur.id) return;
    if (!await ask(`将「${cur.title || "这条笔记"}」移入回收站？可通过顶栏「恢复」找回。`)) return;
    state.busy = $("editor-body").inert = true;
    try {
      await api(`/api/notes/${encodeURIComponent(cur.id)}?expectedRevision=${cur.revision}`, { method: "DELETE" });
      if (state.current?.id === cur.id) {
        state.current = null;
        renderEditor();
      }
      await loadTree();
      await loadNotes();
      toast("已删除");
    } catch (err) {
      toast(err.message);
    } finally {
      state.busy = $("editor-body").inert = false;
    }
  }

  async function createFolder(level, parentId, label) {
    const name = await ask(`新建${label}的名称：`, "");
    if (!name || !name.trim()) return;
    try {
      const res = await api("/api/notes/folders", {
        method: "POST",
        body: { level, parentId, name: name.trim() },
      });
      if (parentId) state.expanded.add(parentId);
      if (level === "library") state.expanded.add(res.folder.id);
      state.tree = res.tree;
      state.shelves = noteShelves(res.tree);
      renderTree();
      renderShelfSelect();
      if (level === "shelf") await openShelf(res.folder.id);
      toast(`已新建${label}`);
    } catch (err) {
      toast(err.message);
    }
  }

  function showMoveFolder(kind, id) {
    const target = $("note-move-folder-target");
    target.replaceChildren();
    const parent = state.tree?.libraries.find((library) => library.shelves?.some((shelf) => shelf.id === id));
    const name = parent?.shelves.find((shelf) => shelf.id === id)?.name || "";
    for (const library of state.tree?.libraries || []) {
      if (library.id !== parent?.id) target.add(new Option(library.name, library.id));
    }
    if (!target.options.length) {
      toast("先创建另一个笔记库，再移动这个分区。");
      return;
    }
    state.movingFolder = { kind, id };
    $("note-move-folder-title").textContent = `移动「${name}」`;
    $("note-move-folder").showModal();
  }

  async function moveFolder(event) {
    event.preventDefault();
    const { kind, id } = state.movingFolder;
    const parentId = $("note-move-folder-target").value;
    const btn = $("note-move-folder-apply");
    if (btn.disabled || !parentId) return;
    btn.disabled = true;
    try {
      if (!(await noteSave.flush())) return;
      const { tree } = await api(`/api/notes/folders/${kind}/${encodeURIComponent(id)}`, {
        method: "PATCH", body: { parentId },
      });
      state.tree = tree;
      state.shelves = noteShelves(tree);
      state.expanded.add(parentId);
      renderTree();
      renderShelfSelect();
      $("note-move-folder").close();
      await loadNotes();
      toast("目录已移动");
    } catch (error) {
      toast(error.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function renameFolder(kind, id) {
    const all = [];
    for (const lib of state.tree.libraries || []) {
      all.push({ id: lib.id, name: lib.name });
      for (const sh of lib.shelves || []) {
        all.push({ id: sh.id, name: sh.name });
      }
    }
    const cur = all.find((x) => x.id === id);
    const name = await ask("新名称：", cur ? cur.name : "");
    if (!name || !name.trim()) return;
    try {
      const res = await api(`/api/notes/folders/${kind}/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: { name: name.trim() },
      });
      state.tree = res.tree;
      state.shelves = noteShelves(res.tree);
      renderTree();
      renderShelfSelect();
    } catch (err) {
      toast(err.message);
    }
  }

  async function deleteFolder(kind, id) {
    if (state.busy) return;
    const label = kind === "library" ? "笔记库" : "子笔记库";
    if (!await ask(`删除这个${label}？其中的笔记会移入回收站，可通过「恢复」找回。`)) return;
    if (!(await noteSave.flush()) || state.busy) return;
    state.busy = $("editor-body").inert = true;
    try {
      const res = await api(`/api/notes/folders/${kind}/${encodeURIComponent(id)}`, { method: "DELETE" });
      state.tree = res.tree;
      state.shelves = noteShelves(res.tree);
      if (state.shelfId && !state.shelves.some((b) => b.id === state.shelfId)) state.shelfId = "";
      if (state.current?.shelfId && !state.shelves.some((b) => b.id === state.current.shelfId)) {
        state.current = null;
        renderEditor();
      }
      renderTree();
      renderShelfSelect();
      await loadNotes();
      toast(res.deletedNotes ? `已删除，连同 ${res.deletedNotes} 条笔记` : "已删除");
    } catch (err) {
      toast(err.message);
    } finally {
      state.busy = $("editor-body").inert = false;
    }
  }

  // -------------------- 事件 --------------------

  // 窄屏目录抽屉的开合：抽屉和遮罩必须一起动，否则会出现「目录收了但页面还蒙着一层灰」
  // 或者「目录开着却点不出去」。
  function setTreeOpen(open) {
    const trigger = $("btn-toggle-tree");
    const tree = $("notes-tree-pane");
    const expanded = mobileLayout.matches && open;
    if (mobileLayout.matches && !expanded && tree.contains(document.activeElement)) {
      trigger.focus({ preventScroll: true });
    }
    trigger.setAttribute("aria-expanded", String(expanded));
    tree.inert = mobileLayout.matches && !expanded;
    tree.classList.toggle("is-open", expanded);
    $("notes-backdrop").classList.toggle("is-open", expanded);
  }

  function revealMobileEditor() {
    if (mobileLayout.matches) {
      $("editor-body").scrollIntoView({ block: "start" });
    }
  }

  function setFocusMode(active) {
    document.querySelector(".notes-shell").classList.toggle("is-focused", active);
    $("ed-focus").setAttribute("aria-pressed", String(active));
    $("ed-focus").textContent = active ? "退出专注" : "专注写作";
  }

  function bind() {
    setTreeOpen(false);
    mobileLayout.addEventListener("change", () => setTreeOpen(false));
    $("ed-focus").onclick = () => setFocusMode($("ed-focus").getAttribute("aria-pressed") !== "true");
    $("notes-load-more").onclick = () => loadNotes(true).catch((error) => toast(error.message));
    $("btn-note-recovery").onclick = () => showRecovery();
    $("ed-history").onclick = () => showRecovery(state.current?.id || "");
    $("ed-conflict-copy").onclick = saveConflictCopy;
    $("btn-new-note").onclick = () => newNote("sticky");
    $("btn-new-notebook").onclick = () => newNote("notebook");
    $("note-move-folder-form").onsubmit = moveFolder;
    $("note-move-folder-cancel").onclick = () => $("note-move-folder").close();
    $("btn-new-library").onclick = () => createFolder("library", "", "笔记库");
    noteSave = window.NoteEditor.createAutosave(persistNote, (status, error) => {
      if (status === "pending" || status === "saving" || status === "error") stashDraft();
      const tagsDraft = status === "idle" && Boolean($("ed-tags").value.trim());
      if (tagsDraft && state.tree?.owner) {
        tagsJournal ||= window.NoteSafety.journal(state.tree.owner, `library-tags-${crypto.randomUUID()}`);
        stashDraft(tagsJournal);
      }
      if (status === "saved" || (status === "idle" && !tagsDraft)) tagsJournal?.clear();
      if (status === "saved" || status === "idle") journal?.clear();
      const conflict = status === "error" && (error?.status === 409 || error?.status === 404);
      $("ed-conflict-copy").hidden = !conflict;
      $("ed-conflict-latest").hidden = !conflict || !state.current?.id;
      $("ed-hint").dataset.saveStatus = status;
      $("ed-hint").textContent = ({
        pending: "等待自动保存…", saving: "正在保存…", saved: "已保存",
        idle: tagsDraft ? "标签已留在本地草稿，补上标题或正文后自动保存" : "输入后自动保存",
        error: `保存失败，改动仍在编辑器中。 ${error?.message || ""}`,
      })[status] || "";
      $("ed-save-retry").hidden = status !== "error" || (conflict && Boolean(state.current?.id));
    });
    $("ed-save-retry").onclick = () => noteSave.flush();
    $("ed-conflict-latest").onclick = openLatestAfterConflict;
    $("ed-retypeset").onclick = () => toast(window.NoteEditor.retypesetMessage(editor.retypeset()));
    if ($("ed-polish")) $("ed-polish").onclick = () => polishNote(null);
    $("ed-undo").onclick = undoPolish;
    $("ed-pin").onclick = togglePin;
    $("ed-delete").onclick = deleteNote;
    $("ed-shelf").onchange = markEdited;
    $("ed-title").oninput = markEdited;
    $("ed-tags").oninput = markEdited;

    // 编辑器实例：正文的渲染、格式、公式、选区都由它负责，这里只接它抛出来的事件
    editor = window.NoteEditor.create($("ed-blocks"), {
      toast,
      writingSpace: true,
      outline: $("ed-outline"),
      onChange: markEdited,
      onPolishSelection: $("ed-polish") ? (sel) => polishNote(sel) : undefined,
    });
    editor.ensureBubble();

    window.addEventListener("beforeunload", (e) => {
      if (!noteSave.pending()) return undefined;
      e.preventDefault();
      e.returnValue = "";
      return "";
    });

    $("notes-search").oninput = (e) => {
      const v = e.target.value.trim();
      state.listRequest++;
      state.q = v;
      state.notes = [];
      $("notes-list").replaceChildren();
      $("notes-load-more").hidden = true;
      $("list-crumb").textContent = "正在查找笔记…";
      clearTimeout(state._qTimer);
      state._qTimer = setTimeout(async () => {
        const request = loadNotes();
        const version = state.listRequest;
        try {
          await request;
        } catch (error) {
          if (version === state.listRequest) $("list-crumb").textContent = error.message || "查找失败，请重新搜索。";
        }
      }, 220);
    };

    $("btn-toggle-tree").onclick = () => {
      const open = !$("notes-tree-pane").classList.contains("is-open");
      setTreeOpen(open);
      if (open) $("btn-new-library").focus({ preventScroll: true });
    };
    $("notes-backdrop").onclick = () => {
      setTreeOpen(false);
      $("btn-toggle-tree").focus({ preventScroll: true });
    };
    $("ed-back-list").onclick = () => {
      setFocusMode(false);
      $("notes-search").focus({ preventScroll: true });
      $("notes-search").scrollIntoView({ block: "center" });
    };

    document.addEventListener("keydown", (e) => {
      if (e.isComposing || document.querySelector("dialog[open]")) return;
      if (e.key === "Escape" && $("notes-tree-pane").classList.contains("is-open")) {
        setTreeOpen(false);
        $("btn-toggle-tree").focus();
        return;
      }
      if (e.altKey && e.shiftKey && e.code === "KeyF") {
        e.preventDefault();
        setFocusMode(false);
        $("notes-search").focus();
        $("notes-search").select();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key === "s") {
        e.preventDefault();
        noteSave.flush();
      }
    });

    window.LearnCore.bindNoteResults($("notes-search"), $("notes-list"), "[data-open-note]");
    // 笔记库展开，子笔记库筛选中间的笔记列表。
    $("notes-tree").addEventListener("click", (e) => {
      const all = e.target.closest("[data-tree-all]");
      if (all) {
        openShelf("").catch((error) => toast(error.message));
        return;
      }
      const toggle = e.target.closest("[data-toggle]");
      if (toggle) {
        const id = toggle.dataset.toggle;
        if (state.expanded.has(id)) state.expanded.delete(id);
        else state.expanded.add(id);
        renderTree();
        return;
      }
      const addChild = e.target.closest("[data-add-child]");
      if (addChild) {
        const [kind, id] = addChild.dataset.addChild.split("|");
        if (kind === "library") createFolder("shelf", id, "子笔记库");
        else if (kind === "shelf") {
          openShelf(id).then((opened) => { if (opened) return newNote("notebook", id); })
            .catch((error) => toast(error.message));
        }
        return;
      }
      const rename = e.target.closest("[data-rename]");
      if (rename) {
        const [kind, id] = rename.dataset.rename.split("|");
        renameFolder(kind, id);
        return;
      }
      const move = e.target.closest("[data-move-folder]");
      if (move) {
        showMoveFolder(...move.dataset.moveFolder.split("|"));
        return;
      }
      const del = e.target.closest("[data-del-folder]");
      if (del) {
        const [kind, id] = del.dataset.delFolder.split("|");
        deleteFolder(kind, id);
        return;
      }
      const shelf = e.target.closest("[data-shelf]");
      if (shelf) {
        openShelf(shelf.dataset.shelf).catch((error) => toast(error.message));
        return;
      }
      const library = e.target.closest("[data-library]");
      if (library) {
        const id = library.dataset.library;
        if (state.expanded.has(id)) state.expanded.delete(id);
        else state.expanded.add(id);
        renderTree();
      }
    });

    $("notes-list").addEventListener("click", (e) => {
      if (e.target.closest("[data-new-here]")) {
        newNote("notebook");
        return;
      }
      // 勾选框自己处理，别再冒泡成「打开这条」
      const check = e.target.closest("[data-check-note]");
      if (check) {
        e.preventDefault();
        e.stopPropagation();
        togglePick(check.dataset.checkNote);
        return;
      }
      const item = e.target.closest("[data-open-note]");
      if (!item) return;
      if (state.selectMode) {
        togglePick(item.dataset.openNote);
        return;
      }
      openNote(item.dataset.openNote, e.detail === 0);
    });

    // div 化的列表项要自己补键盘可达性
    $("notes-list").addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      const item = e.target.closest("[data-open-note]");
      if (!item || e.target !== item) return;
      e.preventDefault();
      if (state.selectMode) togglePick(item.dataset.openNote);
      else openNote(item.dataset.openNote, true);
    });

    $("btn-select-mode").onclick = () => setSelectMode(!state.selectMode);
    $("btn-merge-cancel").onclick = () => setSelectMode(false);
    $("btn-merge-run").onclick = () => runMerge();
    renderMergeBar();
  }

  async function boot() {
    bind();
    try {
      await loadTree();
      await loadNotes();
      const params = new URLSearchParams(location.search);
      const noteId = params.get("note") || "";
      if (noteId) await openNote(noteId);
    } catch (err) {
      if (window.NotesFrame) throw err;
      toast(err.message || "笔记库加载失败");
    }
  }

  if (window.NotesFrame) window.startNotesManager = boot;
  else boot();
})();
