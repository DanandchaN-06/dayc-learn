"""精通 · 笔记本（/learn/notes 与 /learn/api/notes/*）。

目录结构：笔记库 → 子笔记库 → 笔记本或便签。
设计取向：**随手记优先，分类后置**——第一次写笔记不需要先建目录，
默认路径自动就位；等真的需要分门别类了再去建库建本。

鉴权与响应封装直接复用 learn.py 的实现，保证「精通」这一套的权限口径只有一处：
平台账号、learn 权限、临时访客密钥一律按同一规则拦。
"""

from __future__ import annotations

from pathlib import Path
import json
from typing import Any, Literal

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import learn
import learn_ai as ai
import learn_store as store
import learn_blocks
import learn_materials as materials
import learn_scope as study
import webassets
from learn_store import LearnError

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"

router = APIRouter(prefix="/learn")


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


class FolderBody(BaseModel):
    level: str = Field(default="book", max_length=10)
    parentId: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=60)


class FolderPatchBody(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    parentId: str | None = Field(default=None, max_length=64)


class NoteBody(BaseModel):
    requestId: str = Field(default="", pattern=r"^(?:[a-f0-9]{32})?$", max_length=32)
    bookId: str = Field(default="", max_length=64)
    shelfId: str = Field(default="", max_length=64)
    kind: Literal["notebook", "sticky"] = "sticky"
    title: str = Field(default="", max_length=200)
    content: str = Field(default="", max_length=200_000)
    # 块结构（JSON 数组）。块编辑器的权威数据，给了它就由后端派生 content。
    blocks: str = Field(default="", max_length=400_000)
    tags: str = Field(default="", max_length=200)
    taskId: str = Field(default="", max_length=64)
    nodeId: str = Field(default="", max_length=64)
    threadId: str = Field(default="", max_length=64)
    sourceLabel: str = Field(default="", max_length=200)


class NotePatchBody(BaseModel):
    expectedRevision: int | None = Field(default=None, ge=1)
    title: str | None = Field(default=None, max_length=200)
    content: str | None = Field(default=None, max_length=200_000)
    blocks: str | None = Field(default=None, max_length=400_000)
    tags: str | None = Field(default=None, max_length=200)
    pinned: bool | None = None
    bookId: str | None = Field(default=None, max_length=64)
    shelfId: str | None = Field(default=None, max_length=64)


class PolishBody(BaseModel):
    blocks: str | None = Field(default=None, max_length=400_000)
    title: str = Field(default="", max_length=200)
    content: str = Field(default="", max_length=200_000)
    instruction: str = Field(default="", max_length=600)


class CardToNoteBody(BaseModel):
    """把明白卡 / 整章讲解存成一条笔记。

    `shelfId` 留空时使用默认分区。
    """

    bookId: str = Field(default="", max_length=64)
    shelfId: str = Field(default="", max_length=64)
    synthesisId: str = Field(default="", max_length=64)


class MergeNotesBody(BaseModel):
    noteIds: list[str] = Field(default_factory=list, max_length=200)
    bookId: str = Field(default="", max_length=64)
    shelfId: str = Field(default="", max_length=64)
    title: str = Field(default="", max_length=200)
    polish: bool = False
    instruction: str = Field(default="", max_length=600)


class RestoreBody(BaseModel):
    expectedRevision: int = Field(ge=0)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


@router.get("/notes", response_class=HTMLResponse)
def notes_page(request: Request):
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    redirect = learn._page_gate(request, target)
    if isinstance(redirect, RedirectResponse):
        return redirect
    page_html = (WEB_DIR / "learn-notes.html").read_text(encoding="utf-8")
    return HTMLResponse(webassets.stamp(page_html), headers=learn.NO_STORE)


# ---------------------------------------------------------------------------
# 目录（笔记库 / 子笔记库 / 笔记本）
#
# 注意路由顺序：具体路径必须写在 `/api/notes/{note_id}` 之前，
# 否则 "tree"、"folders" 会被当成便签 ID 吃掉。
# ---------------------------------------------------------------------------


@router.get("/api/notes/tree")
def api_note_tree(request: Request):
    owner = learn._api_owner(request)
    try:
        return learn._json_ok(store.note_tree(owner))
    except LearnError as exc:
        return learn._handle_err(exc)


@router.post("/api/notes/folders")
def api_create_note_folder(body: FolderBody, request: Request):
    owner = learn._api_owner(request)
    try:
        folder = store.create_note_folder(owner, body.level, body.parentId, body.name)
        return learn._json_ok({"folder": folder, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.patch("/api/notes/folders/{level}/{folder_id}")
def api_patch_note_folder(level: str, folder_id: str, body: FolderPatchBody, request: Request):
    owner = learn._api_owner(request)
    try:
        folder: dict[str, Any] | None = None
        if body.name is not None:
            folder = store.rename_note_folder(owner, level, folder_id, body.name)
        if body.parentId is not None:
            folder = store.move_note_folder(owner, level, folder_id, body.parentId)
        if folder is None:
            raise LearnError("没有要保存的改动。")
        return learn._json_ok({"folder": folder, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.delete("/api/notes/folders/{level}/{folder_id}")
def api_delete_note_folder(level: str, folder_id: str, request: Request):
    owner = learn._api_owner(request)
    try:
        result = store.delete_note_folder(owner, level, folder_id)
        return learn._json_ok({**result, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


# ---------------------------------------------------------------------------
# 便签
# ---------------------------------------------------------------------------


@router.get("/api/notes")
def api_list_notes(
    request: Request,
    bookId: str = Query(default="", max_length=64),
    shelfId: str = Query(default="", max_length=64),
    q: str = Query(default="", max_length=100),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=300),
    snapshot: str = Query(default="", max_length=64),
):
    owner = learn._api_owner(request)
    try:
        data = store.list_notes(owner, book_id=bookId, shelf_id=shelfId, query=q, offset=offset, limit=limit, snapshot=snapshot)
        return learn._json_ok(data)
    except LearnError as exc:
        return learn._handle_err(exc)


@router.post("/api/notes")
def api_create_note(body: NoteBody, request: Request):
    owner = learn._api_owner(request)
    try:
        note = store.create_note(
            owner,
            request_id=body.requestId,
            book_id=body.bookId,
            shelf_id=body.shelfId,
            kind=body.kind,
            title=body.title,
            content=body.content,
            blocks=body.blocks,
            tags=body.tags,
            task_id=body.taskId,
            node_id=body.nodeId,
            thread_id=body.threadId,
            source_label=body.sourceLabel,
        )
        return learn._json_ok({"note": note, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.post("/api/notes/media")
async def api_upload_note_media(request: Request, kind: Literal["image", "audio"] = Form(...), file: UploadFile = File(...)):
    owner = learn._api_owner(request)
    limit = materials.MAX_IMAGE_BYTES if kind == "image" else materials.MAX_NOTE_AUDIO_BYTES
    try:
        raw = await file.read(limit + 1)
        if len(raw) > limit:
            raise LearnError(f"文件超过 {limit // (1024 * 1024)} MB。", 413)
        rel = await run_in_threadpool(materials.save_note_media, owner, raw, kind)
        return learn._json_ok({"fileRel": rel})
    except LearnError as exc:
        return learn._handle_err(exc)
    finally:
        await file.close()


@router.get("/api/notes/recovery")
def api_note_history(request: Request, noteId: str = Query(default="", max_length=64), offset: int = Query(default=0, ge=0)):
    owner = learn._api_owner(request)
    return learn._json_ok(store.note_history(owner, noteId, offset))


@router.post("/api/notes/recovery/{history_id}/restore")
def api_restore_note(history_id: int, body: RestoreBody, request: Request):
    owner = learn._api_owner(request)
    try:
        note = store.restore_note_version(owner, history_id, body.expectedRevision)
        return learn._json_ok({"note": note, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.get("/api/notes/{note_id}")
def api_get_note(note_id: str, request: Request):
    owner = learn._api_owner(request)
    try:
        return learn._json_ok({"note": store.get_note(owner, note_id)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.patch("/api/notes/{note_id}")
def api_patch_note(note_id: str, body: NotePatchBody, request: Request):
    owner = learn._api_owner(request)
    try:
        if body.expectedRevision is None:
            store.get_note(owner, note_id)
            raise LearnError("页面版本过旧，请刷新后再保存；当前编辑内容请先复制保留。", 428)
        note = store.update_note(
            owner,
            note_id,
            title=body.title,
            content=body.content,
            blocks=body.blocks,
            tags=body.tags,
            pinned=body.pinned,
            book_id=body.bookId,
            shelf_id=body.shelfId,
            expected_revision=body.expectedRevision,
        )
        return learn._json_ok({"note": note, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.delete("/api/notes/{note_id}")
def api_delete_note(note_id: str, request: Request, expectedRevision: int | None = Query(default=None, ge=1)):
    owner = learn._api_owner(request)
    try:
        if expectedRevision is None:
            store.get_note(owner, note_id)
            raise LearnError("请刷新页面后再删除笔记。", 428)
        store.delete_note(owner, note_id, expected_revision=expectedRevision)
        return learn._json_ok({"ok": True, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.post("/api/notes/polish")
async def api_polish_note(
    body: PolishBody,
    request: Request,
    stream: int = Query(default=0),
):
    """AI 一键排版：只重排、不新增事实。

    收的是**编辑器里的草稿**而不是便签 ID，因为用户经常是「先写两句，觉得乱，想让它排一下」——
    这时候还没有便签，不该逼他先存一条垃圾再排版。
    排版结果也**不自动入库**：回填到编辑器里，用户看过、改过再点保存。
    笔记是学生自己的东西，模型不该有直接改写的权力。
    """
    owner = learn._api_owner(request)
    try:
        draft = {"title": body.title, "content": body.content}

        def execute(emit=None) -> dict[str, Any]:
            polished = (ai.polish_note_blocks(owner, body.title, body.blocks, instruction=body.instruction, on_progress=emit)
                        if body.blocks is not None else ai.polish_note(owner, draft, instruction=body.instruction, on_progress=emit))
            return {"draft": polished}

        if stream:
            return learn._sse_response(execute)
        return learn._json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return learn._handle_err(exc)


# ---------------------------------------------------------------------------
# 从精通侧把成果搬进笔记
# ---------------------------------------------------------------------------


@router.post("/api/tasks/{task_id}/card-to-note")
def api_card_to_note(task_id: str, body: CardToNoteBody, request: Request):
    """把最新一份明白卡 / 整章讲解存成一条便签。

    只写 Markdown、不写 blocks：块是编辑器打开时现场解析的（`create_note` 里已有这条约定），
    后端再实现一条 Markdown → 块的解析链迟早和前端走偏。
    """
    owner = learn._api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        syns = task.get("syntheses") or []
        if not syns:
            raise LearnError("还没有生成明白卡，先点一次「AI 精排」再存入笔记。")
        syn = syns[0]
        if body.synthesisId:
            syn = next((s for s in syns if s.get("id") == body.synthesisId), syns[0])

        is_point = task.get("mode") == "point"
        kind = "单点明白卡" if is_point else "整章讲解"
        lines: list[str] = [f"# {task['title']}", ""]
        brief = str(task.get("taskBrief") or "").strip()
        lines.append(f"> 来自「精通」· {kind}" + (f" · {brief[:120]}" if brief else ""))
        lines.append("")
        for sec in syn.get("sections") or []:
            heading = str(sec.get("heading") or "").strip() or "小节"
            lines.append(f"## {heading}")
            lines.append("")
            for b in sec.get("blocks") or []:
                txt = study.scoped_text(b, legacy=bool(task.get("materials"))).strip()
                if txt:
                    lines.append(txt)
                    lines.append("")
        cheat = str(syn.get("cheatSheet") or "").strip()
        if cheat:
            cheat_title = "考前速览" if "考前" in syn.get("instruction", "") else "核心速查"
            lines.append("## 30 秒速查" if is_point else f"## {cheat_title}")
            lines.append("")
            lines.append(cheat)
            lines.append("")

        note = store.create_note(
            owner,
            book_id=body.bookId,
            shelf_id=body.shelfId,
            title=f"{task['title']} · {kind}"[:200],
            content="\n".join(lines).strip(),
            task_id=task_id,
            source_label=f"精通 · {kind}",
        )
        return learn._json_ok({"note": note, "tree": store.note_tree(owner)})
    except LearnError as exc:
        return learn._handle_err(exc)


@router.post("/api/notes/merge")
async def api_merge_notes(
    body: MergeNotesBody,
    request: Request,
    stream: int = Query(default=0),
):
    """多选便签 → 合并成一篇。

    `polish=false` 时只做拼接（按传入顺序，保持用户看到的先后）；
    `polish=true` 走 `polish_note` 的同一份契约：**只重排、不新增事实**，结果存成新便签，
    原来的几条一条都不动——合并是可回退的，用户随时能删掉新笔记回到原样。
    """
    owner = learn._api_owner(request)
    try:
        ids = list(dict.fromkeys(str(x).strip() for x in body.noteIds if str(x).strip()))
        if len(ids) < 2:
            raise LearnError("至少选两条笔记才能合并。")
        picked: list[dict[str, Any]] = []
        for nid in ids:
            try:
                picked.append(store.get_note(owner, nid))
            except LearnError:
                # 已被删或不属于自己：跳过，不因为一条坏数据让整批失败
                continue
        if len(picked) < 2:
            raise LearnError("可用的笔记不足两条（可能已被删除）。")

        title = (body.title or "").strip() or f"合并笔记 · {(picked[0].get('title') or '')[:20]}"
        parts = []
        for n in picked:
            head = (n.get("title") or "").strip() or "未命名"
            parts.append(f"## {head}\n\n{(n.get('content') or '').strip()}")
        merged_md = f"# {title}\n\n" + "\n\n".join(parts)

        def execute(emit=None) -> dict[str, Any]:
            final_title, final_md, raw_blocks = title, merged_md, ""
            if any(note.get("blocks") for note in picked):
                # The editor expands legacy Markdown when loading the merged note.
                merged_blocks = [{"t": "h1", "x": title}]
                try:
                    for note in picked:
                        merged_blocks.append({"t": "h2", "x": note.get("title") or "未命名"})
                        merged_blocks.extend(
                            learn_blocks.parse_blocks(note.get("blocks"))
                            or [{"t": "markdown", "x": note.get("content") or ""}]
                        )
                except learn_blocks.BlockError as exc:
                    raise LearnError(str(exc)) from exc
                raw_blocks = json.dumps(merged_blocks, ensure_ascii=False)
                if body.polish:
                    polished = ai.polish_note_blocks(owner, title, raw_blocks, instruction=body.instruction, on_progress=emit)
                    raw_blocks = json.dumps(polished["blocks"], ensure_ascii=False)
            elif body.polish:
                polished = ai.polish_note(owner, {"title": title, "content": merged_md}, instruction=body.instruction, on_progress=emit)
                final_title, final_md = polished["title"], polished["content"]
            note = store.create_note(
                owner,
                book_id=body.bookId,
                shelf_id=body.shelfId,
                title=final_title,
                content=final_md,
                blocks=raw_blocks,
                source_label=f"合并 {len(picked)} 条笔记",
            )
            return {
                "note": note,
                "tree": store.note_tree(owner),
                "mergedFrom": [n["id"] for n in picked],
            }

        if stream:
            return learn._sse_response(execute)
        return learn._json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return learn._handle_err(exc)
