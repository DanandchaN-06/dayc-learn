/* Shared recovery UI and per-account, per-tab durable draft journal. */
(function () {
  "use strict";
  // Duplicated tabs can inherit sessionStorage. Each document needs its own journal key.
  const tab = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;

  function journal(owner, channel) {
    const namespace = window.LearnCore.noteDraftNamespace || "dayc";
    const prefix = `${namespace}.notes.draft.${encodeURIComponent(owner)}.`;
    const key = `${prefix}${tab}.${channel}`;
    let warned = false;
    return {
      write(draft) {
        if (!owner) return false;
        try {
          localStorage.setItem(key, JSON.stringify({ ...draft, at: Date.now(), token: crypto.randomUUID?.() || Math.random().toString(36) }));
          return true;
        } catch (_) {
          if (!warned) window.LearnCore.toast("本地草稿空间不足，请保持页面打开并尽快保存。", 5000);
          warned = true;
          return false;
        }
      },
      clear() { try { localStorage.removeItem(key); } catch (_) {} },
      remove(draft) {
        if (!owner || !draft.key.startsWith(prefix)) return;
        try {
          const current = JSON.parse(localStorage.getItem(draft.key));
          if (current && (draft.token ? current.token === draft.token : current.at === draft.at)) localStorage.removeItem(draft.key);
        } catch (_) {}
      },
      list() {
        const drafts = [];
        if (!owner) return drafts;
        try {
          for (let i = 0; i < localStorage.length; i++) {
            const k = localStorage.key(i);
            if (!k?.startsWith(prefix)) continue;
            try { drafts.push({ ...JSON.parse(localStorage.getItem(k)), key: k }); } catch (_) {}
          }
        } catch (_) {}
        return drafts.sort((a, b) => b.at - a.at);
      },
    };
  }

  async function openRecovery({ owner, noteId = "", onRestore, onDraft }) {
    const { api, toast } = window.LearnCore;
    const drafts = journal(owner, "recovery");
    const dialog = document.createElement("dialog");
    dialog.className = "learn-modal";
    const heading = document.createElement("h2");
    heading.id = "note-recovery-title";
    dialog.setAttribute("aria-labelledby", heading.id);
    heading.textContent = noteId ? "笔记历史版本" : "本地草稿与回收站";
    const list = document.createElement("div"); list.className = "modal-body";
    const preview = document.createElement("textarea");
    preview.className = "field-input"; preview.rows = 10; preview.readOnly = true;
    preview.setAttribute("aria-label", "恢复内容预览"); preview.hidden = true;
    const actions = document.createElement("div"); actions.className = "modal-actions";
    const close = document.createElement("button"); close.type = "button"; close.className = "btn"; close.textContent = "关闭";
    let restoring = false;
    close.onclick = () => dialog.close(); actions.append(close);
    dialog.addEventListener("cancel", (event) => { if (restoring) event.preventDefault(); });
    dialog.append(heading, list, preview, actions); document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove(), { once: true }); dialog.showModal();
    function item(label, note, restore, caption) {
      const row = document.createElement("p");
      const show = document.createElement("button"); show.type = "button"; show.className = "link-btn";
      show.textContent = label; show.onclick = () => {
        preview.value = window.NoteEditor.blocksToMarkdown(note.blocks && Array.isArray(note.blocks) ? note.blocks : []) || note.content || "";
        if (typeof note.blocks === "string" && note.blocks) {
          try { preview.value = window.NoteEditor.blocksToMarkdown(JSON.parse(note.blocks)); } catch (_) {}
        }
        preview.hidden = false;
      };
      const button = document.createElement("button"); button.type = "button"; button.className = "btn"; button.textContent = caption;
      button.onclick = async () => {
        if (restoring) return;
        restoring = true;
        close.disabled = button.disabled = true;
        try { if (await restore() !== false) dialog.close(); }
        catch (error) { toast(error.message); }
        finally {
          restoring = false;
          close.disabled = button.disabled = false;
        }
      };
      row.append(show, " ", button); list.append(row);
    }
    if (!noteId) {
      for (const draft of drafts.list()) {
        item(`草稿 · ${draft.title || "未命名"} · ${new Date(draft.at).toLocaleString()}`, draft,
          async () => { const ok = await onDraft(draft); if (ok !== false) drafts.remove(draft); return ok; }, "恢复为新笔记");
      }
    }
    let offset = 0;
    const more = document.createElement("button"); more.type = "button"; more.className = "btn"; more.textContent = "加载更多";
    more.hidden = true;
    async function load() {
      more.disabled = true;
      try {
        const data = await api(`/api/notes/recovery?noteId=${encodeURIComponent(noteId)}&offset=${offset}`);
        for (const version of data.versions) {
          item(`${version.reason === "delete" ? "已删除" : "历史"} · ${version.note.title || "未命名"} · ${new Date(version.created * 1000).toLocaleString()}`, version.note,
            async () => {
              if (!await (window.NotesFrame?.ask || confirm)("恢复这个版本？当前版本也会保留在历史中。")) return false;
              // Guard the restore with the revision observed when opening this dialog.
              const res = await api(`/api/notes/recovery/${version.id}/restore`, { method: "POST", body: { expectedRevision: noteId ? data.currentRevision : 0 } });
              await onRestore(res.note); toast("已恢复笔记");
            }, "恢复");
        }
        offset = data.nextOffset; more.hidden = !data.hasMore;
        if (!list.children.length) list.textContent = noteId ? "暂时没有历史版本。" : "暂无待恢复的草稿或已删除笔记。";
      } catch (error) { toast(error.message); }
      finally { more.disabled = false; }
    }
    more.onclick = load; actions.prepend(more); await load();
  }
  function keepDraft(owner, draft) {
    const key = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
    return journal(owner, `conflict-${key}`).write(draft);
  }

  window.NoteSafety = { journal, keepDraft, openRecovery };
})();
