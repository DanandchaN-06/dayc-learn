"""精通（/learn/）FastAPI 路由层：
- 页面入口（/learn/）、外部轻量启动（/learn/launch）、练习簿一键联动（/learn/from-practice）；
- 跨站建单 API（POST /learn/api/handoff，同时兼容平台 Cookie 与 Bearer 令牌）；
- 双模式全流程接口：建单、导读/单点直讲、逐问学习、就地追问支线、三模式例题、章末查漏、三层总结与导出。
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlencode, urlparse

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from pydantic import ValidationError
from starlette.datastructures import UploadFile as FormUploadFile

import gate
import learn_ai as ai
import learn_materials as mats
import learn_prerequisites as prerequisites
import learn_prompts
import learn_results as results
import learn_scope as study
import learn_store as store
import users
import webassets
from learn_store import LearnError

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"

router = APIRouter(prefix="/learn")

NO_STORE = {
    "Cache-Control": "no-store, must-revalidate",
    "X-Content-Type-Options": "nosniff",
}
ALLOWED_RETURN_HOSTS = ("dayc.top", "dengyucheng.com")
CORS_ALLOWED_ORIGINS = {
    "https://work.dayc.top",
    "https://course.dayc.top",
    "https://donelist.dayc.top",
    "https://dengyucheng.com",
    "https://www.dengyucheng.com",
}


def init() -> None:
    store.init()
    mats._files_root()


def _safe_return_url(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if s.startswith("/") and not s.startswith("//"):
        return s[:500]
    parsed = urlparse(s)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and any(host == d or host.endswith("." + d) for d in ALLOWED_RETURN_HOSTS):
        return s[:500]
    return ""


def _page_gate(request: Request, target: str) -> RedirectResponse | None:
    user = gate.current_user(request)
    if user is None:
        return RedirectResponse(f"/login?target={quote(target, safe='')}", status_code=303)
    if user.get("keySession") or not gate.can_use(user, "learn"):
        return RedirectResponse("/?denied=learn", status_code=303)
    return None


def _api_owner(request: Request, *, allow_bearer: bool = False) -> str:
    if allow_bearer:
        auth_hdr = request.headers.get("authorization", "")
        scheme, _, tok = auth_hdr.partition(" ")
        if scheme.lower() == "bearer" and tok.strip():
            owner = store.verify_agent_token(tok.strip())
            u_row = users.by_id(owner) if owner else None
            if not owner or not u_row or u_row["status"] != users.STATUS_ACTIVE:
                raise HTTPException(status_code=401, detail="跨站调用令牌无效或已撤销。")
            # 令牌签发后管理员可能收回 learn 权限：每次调用都按当前 scope 复核。
            if not gate.can_use(dict(u_row), "learn"):
                raise HTTPException(status_code=403, detail="这个工具没有对你开放")
            return owner

    user = gate.current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="登录已过期，请先登录 Work 账号。")
    if user.get("keySession"):
        raise HTTPException(status_code=403, detail="临时访客密钥不支持使用精通，请登录个人账号。")
    if not gate.can_use(user, "learn"):
        raise HTTPException(status_code=403, detail="这个工具没有对你开放")
    return str(user["id"])


def _cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin", "")
    if origin in CORS_ALLOWED_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Vary": "Origin",
        }
    return {}


def _json_ok(data: dict[str, Any], request: Request | None = None, *, cors: bool = False) -> JSONResponse:
    headers = dict(NO_STORE)
    if cors and request is not None:
        headers.update(_cors_headers(request))
    return JSONResponse(data, headers=headers)


def _handle_err(exc: LearnError, request: Request | None = None, *, cors: bool = False) -> JSONResponse:
    headers = dict(NO_STORE)
    if cors and request is not None:
        headers.update(_cors_headers(request))
    return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers=headers)


def _sse_response(worker_fn) -> StreamingResponse:
    """在后台线程跑耗时 AI 任务并实时把思考/写作进度以 SSE 推给前端，完成后推送结构化入库结果。"""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    def emit(ev: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, ("progress", ev))

    async def runner() -> None:
        try:
            payload = await run_in_threadpool(worker_fn, emit)
            await queue.put(("done", payload))
        except LearnError as exc:
            await queue.put(("error", {"detail": str(exc), "status": exc.status}))
        except Exception as exc:  # noqa: BLE001
            await queue.put(("error", {"detail": f"处理失败：{exc}", "status": 500}))

    asyncio.create_task(runner())

    async def gen():
        yield f"event: progress\ndata: {json.dumps({'phase': 'thinking', 'chars': 0, 'reasoningChars': 0, 'preview': ''}, ensure_ascii=False)}\n\n"
        while True:
            try:
                kind, data = await asyncio.wait_for(queue.get(), timeout=10.0)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            if kind in ("done", "error"):
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream; charset=utf-8",
        headers={**NO_STORE, "X-Accel-Buffering": "no"},
    )


# --------------------------------------------------------------------------
# Pydantic 请求体
# --------------------------------------------------------------------------
class SettingsBody(BaseModel):
    provider: str = Field(default="deepseek", max_length=40)
    baseUrl: str = Field(default="", max_length=512)
    apiKey: str = Field(default="", max_length=512)
    chatModel: str = Field(default="", max_length=120)
    visionModel: str = Field(default="", max_length=120)
    # 视觉模型可以单独走另一套接口与密钥（主模型用 DeepSeek、看图用通义等）
    visionBaseUrl: str = Field(default="", max_length=512)
    visionApiKey: str = Field(default="", max_length=512)
    visionSeparate: bool = False


class PromptPreferencesBody(BaseModel):
    changes: dict[str, str | None] = Field(max_length=len(learn_prompts.DEFAULTS))


class PromptOptimizeBody(BaseModel):
    days: int = Field(default=14, ge=1, le=90)
    instruction: str = Field(default="", max_length=1200)


class MaterialItemIn(BaseModel):
    title: str = Field(default="学习资料", max_length=120)
    kind: str = Field(default="text", max_length=20)
    roleNote: str = Field(default="", max_length=200)
    focusRange: str = Field(default="", max_length=80)
    content: str = Field(default="", max_length=600_000)
    imageDataUrl: str = Field(default="", max_length=8_500_000)
    pages: list[dict[str, Any]] | None = None


class MaterialPatchBody(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    roleNote: str | None = Field(default=None, max_length=200)
    focusRange: str | None = Field(default=None, max_length=80)


class LearningScopeBody(BaseModel):
    materialRole: Literal["boundary", "reference", "unconfirmed"] = "unconfirmed"
    policy: Literal["material", "prerequisite", "extend"] = "material"


class PrerequisiteSelection(BaseModel):
    sourceTaskId: str = Field(min_length=1, max_length=80)
    priority: Literal["on_demand", "preferred"] = "on_demand"


class PrerequisiteBody(BaseModel):
    prerequisites: list[PrerequisiteSelection] = Field(default_factory=list, max_length=100)


class CreateTaskBody(BaseModel):
    mode: str = Field(default="chapter", max_length=16)
    title: str = Field(min_length=1, max_length=160)
    rawGoal: str = Field(default="", max_length=4000)
    inlineImageDataUrl: str = Field(default="", max_length=8_500_000)
    materials: list[MaterialItemIn] = Field(default_factory=list)
    learningScope: LearningScopeBody | None = None
    prerequisites: list[PrerequisiteSelection] = Field(default_factory=list, max_length=100)
    sourceApp: str = Field(default="", max_length=40)
    sourceRef: dict[str, Any] = Field(default_factory=dict)
    # 建单时就能选分类：标签是总结分组的唯一口径，不该等建完再回去补。
    tagIds: list[str] = Field(default_factory=list)
    subject: str = Field(default="", max_length=120)
    returnUrl: str = Field(default="", max_length=500)
    autoStart: bool = True


class PatchTaskBody(BaseModel):
    title: str | None = Field(default=None, max_length=160)
    displayTitle: str | None = Field(default=None, max_length=40)
    tagIds: list[str] | None = None
    subject: str | None = Field(default=None, max_length=120)
    rawGoal: str | None = Field(default=None, max_length=4000)
    taskBrief: str | None = Field(default=None, max_length=2000)
    learnerNotes: str | None = Field(default=None, max_length=3000)
    learningScope: LearningScopeBody | None = None
    cursor: dict[str, Any] | None = None
    status: str | None = Field(default=None, max_length=20)
    pinned: bool | None = None
    upgradeToChapter: bool = False
    revertToPoint: bool = False


class ResultAttachmentEdit(BaseModel):
    id: str = Field(max_length=80)
    confirmedText: str = Field(default="", max_length=results.MAX_TRANSCRIPT)


class ResultNoteEdit(BaseModel):
    id: str = Field(max_length=80)
    text: str = Field(max_length=results.MAX_TRANSCRIPT)


class ResultSaveBody(BaseModel):
    expectedRevision: int = Field(ge=0)
    body: str = Field(default="", max_length=results.MAX_BODY)
    attachments: list[ResultAttachmentEdit] = Field(default_factory=list, max_length=results.MAX_FILES)
    notes: list[ResultNoteEdit] = Field(default_factory=list, max_length=8)
    withdraw: bool = False


class NodeAskBody(BaseModel):
    message: str = Field(default="", max_length=4000)
    imageDataUrl: str = Field(default="", max_length=8_500_000)
    markCurrentDone: bool = False
    allowExtension: bool = False


class PatchNodeBody(BaseModel):
    status: str | None = Field(default=None, max_length=20)


class AddCustomNodeBody(BaseModel):
    question: str = Field(min_length=1, max_length=300)
    whyHere: str = Field(default="学习中途主动追加的问题", max_length=300)


class CreateThreadBody(BaseModel):
    anchorType: str = Field(default="node", max_length=20)
    anchorId: str = Field(min_length=1, max_length=64)
    anchorBlock: str = Field(default="b_1", max_length=64)
    quoteText: str = Field(min_length=1, max_length=800)
    anchorContext: str = Field(default="", max_length=2000)
    question: str = Field(min_length=1, max_length=2000)
    allowExtension: bool = False
    imageDataUrl: str = Field(default="", max_length=8_500_000)


class ReplyThreadBody(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    allowExtension: bool = False
    anchorContext: str = Field(default="", max_length=2000)
    imageDataUrl: str = Field(default="", max_length=8_500_000)


class PatchThreadBody(BaseModel):
    status: str = Field(min_length=1, max_length=20)
    takeaway: str | None = Field(default=None, max_length=240)
    title: str | None = Field(default=None, max_length=120)


class CreateExampleBody(BaseModel):
    intent: str = Field(default="demo", max_length=16)
    nodeId: str = Field(default="", max_length=64)
    messageId: str = Field(default="", max_length=64)
    threadId: str = Field(default="", max_length=64)
    sourceChunkId: str = Field(default="", max_length=64)
    variantPrompt: str = Field(default="", max_length=300)


class StepExampleBody(BaseModel):
    action: str = Field(default="reply", max_length=24)  # reply | tell_me | reveal_next | reveal_all
    message: str = Field(default="", max_length=3000)
    imageDataUrl: str = Field(default="", max_length=8_500_000)


class VisionChunkBody(BaseModel):
    imageDataUrl: str = Field(default="", max_length=8_500_000)
    force: bool = True


class GapReviewBody(BaseModel):
    allPages: bool = False


class GapDecisionBody(BaseModel):
    decision: str = Field(min_length=1, max_length=20)  # teach_now | include | skip


class SynthesizeScopeBody(BaseModel):
    """取材范围。不传整个 scope 表示全量；传了但某类为空，表示这一类一条都不要。"""

    nodeIds: list[str] = Field(default_factory=list, max_length=60)
    threadIds: list[str] = Field(default_factory=list, max_length=200)
    exampleIds: list[str] = Field(default_factory=list, max_length=100)
    includeMaterials: bool = True


class SynthesizeBody(BaseModel):
    instruction: str = Field(default="", max_length=1000)
    scope: SynthesizeScopeBody | None = None


# --------------------------------------------------------------------------
# 页面与外部跳转联动入口
# --------------------------------------------------------------------------
@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def learn_page(request: Request):
    full_target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    redirect = _page_gate(request, full_target)
    if redirect:
        return redirect
    page_html = (WEB_DIR / "learn.html").read_text(encoding="utf-8")
    return HTMLResponse(webassets.stamp(page_html), headers=NO_STORE)


@router.get("/settings", response_class=HTMLResponse)
def learn_settings_page(request: Request):
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    redirect = _page_gate(request, target)
    if redirect:
        return redirect
    page_html = (WEB_DIR / "learn-settings.html").read_text(encoding="utf-8")
    return HTMLResponse(webassets.stamp(page_html), headers=NO_STORE)


@router.get("/launch")
def launch_from_external(
    request: Request,
    mode: str = Query(default="point", max_length=16),
    title: str = Query(default="", max_length=160),
    q: str = Query(default="", max_length=1500),
    context: str = Query(default="", max_length=4000),
    source: str = Query(default="", max_length=40),
    back: str = Query(default="", max_length=500),
    autostart: int = Query(default=1),
):
    """供外部网站以简单 URL 链接直接拉起精通页面（默认进入「弄懂一个小点」，不画无关导图）。"""
    full_target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    redirect = _page_gate(request, full_target)
    if redirect:
        return redirect
    owner = _api_owner(request)

    use_mode = "chapter" if mode == "chapter" else "point"
    clean_title = (title.strip() or q.strip()[:60]).strip()
    safe_back = _safe_return_url(back)

    if not clean_title:
        params = {"mode": use_mode}
        if safe_back:
            params["back"] = safe_back
        return RedirectResponse("/learn/?" + urlencode(params), status_code=303, headers=NO_STORE)

    if autostart:
        task = store.create_task(
            owner,
            mode=use_mode,
            title=clean_title,
            raw_goal=q.strip() if q.strip() and q.strip() != clean_title else "",
            source_app=source.strip() or "external",
            return_url=safe_back,
        )
        if context.strip():
            mats.add_material(
                owner,
                task["id"],
                title=f"来自 {source or '外部页面'} 的背景资料",
                kind="text",
                role_note="调用方传入的题目或上下文",
                content=context.strip(),
            )
        return RedirectResponse(f"/learn/?task={task['id']}&boot=1", status_code=303, headers=NO_STORE)

    params = {"mode": use_mode, "prefillTitle": clean_title, "prefillGoal": q, "back": safe_back}
    return RedirectResponse("/learn/?" + urlencode({k: v for k, v in params.items() if v}), status_code=303, headers=NO_STORE)


@router.get("/from-practice")
def launch_from_practice(
    request: Request,
    group: str = Query(min_length=1, max_length=80),
    question: str = Query(default="", max_length=80),
    lesson: str = Query(default="", max_length=80),
    fresh: int = Query(default=0),
):
    """与同平台 Practice（练习簿）零配置深度联动：
    读取对应知识页与题目上下文（未提交作答前严格不泄露标准答案），直接进入精通单点工作台。
    同一题二次点击默认直接回到上次探索进度与疑问现场。
    """
    full_target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    redirect = _page_gate(request, full_target)
    if redirect:
        return redirect
    owner = _api_owner(request)

    dedup_key = f"{group}:{lesson}:{question}"
    if not fresh:
        existing_tid = store.find_task_by_source(owner, "practice", dedup_key)
        if existing_tid:
            return RedirectResponse(f"/learn/?task={existing_tid}", status_code=303, headers=NO_STORE)

    back_params: dict[str, str] = {"group": group}
    if question:
        back_params["question"] = question
    back_url = "/practice/?" + urlencode(back_params)

    title = "练习簿知识点精讲"
    raw_goal = "帮我把这个知识点和对应题目的关键推导弄明白，不要只给死结论。"
    mat_items: list[tuple[str, str, str]] = []

    try:
        import practice_routes as pr  # 延迟导入，避免模块循环

        if lesson:
            l_data = pr.store.lesson(owner, group, lesson, question or None)
            pg = l_data["page"]
            title = pg["title"]
            parts = [pg.get("overview", "")]
            if pg.get("steps"):
                parts.append("【解题步骤】\n" + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(pg["steps"])))
            if pg.get("example"):
                parts.append(pg["example"])
            if pg.get("pitfall"):
                parts.append("【易错点】\n" + pg["pitfall"])
            mat_items.append((f"知识页：{pg['title']}", "练习簿内置知识页", "\n\n".join(p for p in parts if p)))

        if question:
            q_ctx, reviewed = pr.store.ai_context(owner, group, question)
            q_obj = q_ctx.get("题目") or {}
            q_prompt = str(q_obj.get("prompt") or "")
            if not lesson and q_prompt:
                title = q_prompt.splitlines()[0][:48]
            q_lines = [f"题组：{q_ctx.get('题组', '')}", f"题干：\n{q_prompt}"]
            if q_obj.get("options"):
                opts = "\n".join(f"{chr(65 + i)}. {opt}" for i, opt in enumerate(q_obj["options"]))
                q_lines.append(f"选项：\n{opts}")
            if reviewed and q_ctx.get("已提交作答、参考答案和解析"):
                fb = q_ctx["已提交作答、参考答案和解析"]
                q_lines.append(f"我的作答与判分结果：\n{json.dumps(fb, ensure_ascii=False, indent=2)}")
                raw_goal = "结合我刚才这道题的作答与解析，帮我弄懂背后的核心原理和容易卡住的那一步。"
            else:
                raw_goal = "这道题我还没提交最终答案，请先不要直接告诉我标准选项，帮我把解题所需的知识点和第一步思路讲透。"
            mat_items.append(("关联练习题", "当前正在做的题目", "\n\n".join(q_lines)))
    except Exception:
        pass

    task = store.create_task(
        owner,
        mode="point",
        title=title,
        raw_goal=raw_goal,
        source_app="practice",
        source_ref={"dedupKey": dedup_key, "groupId": group, "lessonId": lesson, "questionId": question},
        return_url=back_url,
    )
    for m_title, m_role, m_content in mat_items:
        if m_content.strip():
            mats.add_material(owner, task["id"], title=m_title, kind="text", role_note=m_role, content=m_content)

    return RedirectResponse(f"/learn/?task={task['id']}&boot=1", status_code=303, headers=NO_STORE)


@router.options("/api/handoff")
def handoff_preflight(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True}, headers=_cors_headers(request))


@router.post("/api/handoff")
async def api_handoff(body: CreateTaskBody, request: Request) -> JSONResponse:
    """跨站富上下文预建单 API：支持 Cookie 同站调用与 Bearer 令牌跨站调用，返回可直接打开的精通页面 URL。"""
    owner = _api_owner(request, allow_bearer=True)
    try:
        task = await _create_and_optionally_bootstrap(owner, body, run_ai=False)
        host = request.headers.get("host") or "work.dayc.top"
        scheme = "https" if "dayc.top" in host else request.url.scheme
        rel_url = f"/learn/?task={task['id']}&boot=1"
        return _json_ok(
            {
                "ok": True,
                "taskId": task["id"],
                "relativeUrl": rel_url,
                "url": f"{scheme}://{host}{rel_url}",
            },
            request,
            cors=True,
        )
    except LearnError as exc:
        return _handle_err(exc, request, cors=True)


# --------------------------------------------------------------------------
# AI 设置与跨站令牌接口
# --------------------------------------------------------------------------
@router.get("/api/settings")
def api_get_settings(request: Request) -> JSONResponse:
    owner = _api_owner(request)
    return _json_ok(store.get_ai_settings_public(owner))


@router.put("/api/settings")
def api_save_settings(body: SettingsBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        saved = store.save_ai_settings(
            owner,
            provider=body.provider,
            base_url=body.baseUrl,
            api_key=body.apiKey,
            chat_model=body.chatModel,
            vision_model=body.visionModel,
            vision_base_url=body.visionBaseUrl,
            vision_api_key=body.visionApiKey,
            vision_separate=body.visionSeparate,
        )
        return _json_ok(saved)
    except LearnError as exc:
        return _handle_err(exc)


@router.delete("/api/settings")
def api_delete_settings(request: Request) -> JSONResponse:
    owner = _api_owner(request)
    store.clear_ai_settings(owner)
    return _json_ok(store.get_ai_settings_public(owner))


@router.post("/api/settings/test")
async def api_test_settings(request: Request, vision: bool = False) -> JSONResponse:
    owner = _api_owner(request)
    try:
        res = await run_in_threadpool(ai.test_connectivity, owner, vision=vision)
        return _json_ok(res)
    except LearnError as exc:
        return _handle_err(exc)


def _prompt_settings(owner: str) -> dict[str, Any]:
    overrides = store.get_prompt_preferences(owner)
    return {
        "rules": [
            {"key": key, "label": item[0], "default": item[1], "value": overrides.get(key, item[1]),
             "custom": key in overrides}
            for key, item in learn_prompts.RULES.items()
        ],
        "optimizer": {
            "default": learn_prompts.OPTIMIZER_DEFAULT,
            "value": overrides.get("optimizer", learn_prompts.OPTIMIZER_DEFAULT),
            "custom": "optimizer" in overrides,
        },
        "maxLength": learn_prompts.RULE_MAX_LENGTH,
    }


@router.get("/api/settings/prompts")
def api_get_prompt_preferences(request: Request) -> JSONResponse:
    return _json_ok(_prompt_settings(_api_owner(request)))


@router.patch("/api/settings/prompts")
def api_set_prompt_preferences(body: PromptPreferencesBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        store.update_prompt_preferences(owner, body.changes)
        return _json_ok(_prompt_settings(owner))
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/settings/prompts/optimize")
async def api_optimize_prompt_preferences(
    body: PromptOptimizeBody, request: Request, stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        def execute(emit=None):
            return ai.optimize_prompt_preferences(owner, body.days, body.instruction.strip(), on_progress=emit)

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/settings/token")
def api_peek_token(request: Request) -> JSONResponse:
    owner = _api_owner(request)
    return _json_ok(store.get_agent_token(owner))


@router.post("/api/settings/token")
def api_issue_token(request: Request) -> JSONResponse:
    owner = _api_owner(request)
    return _json_ok(store.issue_agent_token(owner))


@router.delete("/api/settings/token")
def api_revoke_token(request: Request) -> JSONResponse:
    owner = _api_owner(request)
    store.revoke_agent_token(owner)
    return _json_ok({"ok": True, "created": 0})


# --------------------------------------------------------------------------
# 首页看板、任务创建、启动与资料上传
# --------------------------------------------------------------------------
class FootprintScopeBody(BaseModel):
    startDate: str = Field(max_length=10)
    endDate: str = Field(max_length=10)
    subjects: list[str] = Field(default_factory=list)

    def scope(self) -> dict[str, Any]:
        return store.footprint_scope(self.startDate, self.endDate, self.subjects)


class FootprintReviewBody(FootprintScopeBody):
    taskId: str = Field(min_length=1, max_length=64)
    nodeId: str = Field(min_length=1, max_length=64)


class ObservationPreviewBody(BaseModel):
    taskId: str = Field(min_length=1, max_length=64)
    nodeId: str | None = Field(default=None, min_length=1, max_length=64)


class SaveObservationBody(BaseModel):
    previewToken: str = Field(min_length=1, max_length=40_000)


class TagBody(BaseModel):
    name: str = Field(min_length=1, max_length=40)


class RenameTagBody(BaseModel):
    name: str = Field(min_length=1, max_length=40)


@router.get("/api/tags")
def api_list_tags(request: Request) -> JSONResponse:
    return _json_ok({"items": store.list_tags(_api_owner(request))})


@router.post("/api/tags")
def api_create_tag(body: TagBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        tag = store.create_tag(owner, body.name)
        return _json_ok({"tag": tag, "items": store.list_tags(owner)})
    except LearnError as exc:
        return _handle_err(exc)


@router.patch("/api/tags/{tag_id}")
def api_rename_tag(tag_id: str, body: RenameTagBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        store.rename_tag(owner, tag_id, body.name)
        return _json_ok({"items": store.list_tags(owner)})
    except LearnError as exc:
        return _handle_err(exc)


@router.delete("/api/tags/{tag_id}")
def api_delete_tag(tag_id: str, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        store.delete_tag(owner, tag_id)
        return _json_ok({"items": store.list_tags(owner)})
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/footprint")
def api_footprint(
    request: Request,
    startDate: str = Query(max_length=10),
    endDate: str = Query(max_length=10),
    subject: list[str] = Query(default=[]),
) -> JSONResponse:
    owner = _api_owner(request)
    try:
        scope = store.footprint_scope(startDate, endDate, subject)
        subjects, groups = store.list_footprint(owner, scope)
        items = [
            {**{key: group[key] for key in ("taskId", "nodeId", "title", "subject", "chapter")},
             "date": group["evidence"][0]["date"], "sources": [record["source"] for record in group["evidence"][:8]]}
            for group in groups
        ]
        return _json_ok({"subjects": subjects, "items": items, "scope": scope})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/footprint/summary")
async def api_footprint_summary(
    body: FootprintScopeBody,
    request: Request,
    stream: int = Query(default=0),
) -> JSONResponse:
    owner = _api_owner(request)
    try:
        scope = body.scope()
        start = date.fromisoformat(scope["startDate"])
        end = date.fromisoformat(scope["endDate"])
        span = {**scope, "days": (end - start).days + 1}

        def execute(emit=None) -> dict[str, Any]:
            _, groups = store.list_footprint(owner, scope)
            result = ai.summarize_learning(owner, groups, on_progress=emit)
            result["range"] = span
            return result

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/footprint/review")
async def api_footprint_review(
    body: FootprintReviewBody,
    request: Request,
    stream: int = Query(default=0),
) -> JSONResponse:
    owner = _api_owner(request)
    try:
        scope = body.scope()

        def execute(emit=None) -> dict[str, Any]:
            _, groups = store.list_footprint(owner, scope, task_id=body.taskId, node_id=body.nodeId)
            return ai.reflect_on_learning(owner, "footprint_review", groups, on_progress=emit)

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/observations/preview")
async def api_observation_preview(
    body: ObservationPreviewBody,
    request: Request,
    stream: int = Query(default=0),
) -> JSONResponse:
    owner = _api_owner(request)
    try:
        title, groups = store.observation_evidence(owner, body.taskId, body.nodeId)
        tag_options = [tag["name"] for tag in store.list_tags(owner)]

        def execute(emit=None) -> dict[str, Any]:
            result = ai.reflect_on_learning(
                owner, "observation_preview", groups, tag_options=tag_options, on_progress=emit
            )
            suggestion = result.get("titleSuggestion") or {}
            result["titleSuggestion"] = {
                "displayTitle": suggestion.get("displayTitle") or "",
                "tagNames": suggestion.get("tagNames") or [],
                "tagIds": store.match_tag_ids(owner, suggestion.get("tagNames") or []),
            }
            token = (
                store.observation_preview_token(
                    owner, body.taskId, body.nodeId, title, result["observation"], result["sources"]
                )
                if result["observation"]
                else ""
            )
            return {**result, "previewToken": token}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/observations")
def api_save_observation(body: SaveObservationBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        return _json_ok({"item": store.save_observation(owner, body.previewToken)})
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/observations")
def api_observations(request: Request) -> JSONResponse:
    return _json_ok({"items": store.list_observations(_api_owner(request))})


@router.get("/api/observations/candidates")
def api_observation_candidates(request: Request) -> JSONResponse:
    """可以生成观察的学习记录：整章（全部知识点完成）与单个知识点。"""
    return _json_ok({"items": store.observation_candidates(_api_owner(request))})


@router.get("/api/dashboard")
def api_dashboard(
    request: Request,
    include_archived: int = Query(default=0),
    q: str = Query(default="", max_length=120),
    mode: str = Query(default="", max_length=20),
) -> JSONResponse:
    owner = _api_owner(request)
    data = store.list_dashboard(
        owner,
        include_archived=bool(include_archived),
        q=q,
        mode=mode,
    )
    data["ai"] = store.get_ai_settings_public(owner)
    return _json_ok(data)


def _bootstrap_task_sync(owner: str, task_id: str, inline_image_rel: str = "", on_progress=None) -> dict[str, Any]:
    task = store.get_task_detail(owner, task_id)
    # 首次分析顺带整理列表用的短标题与标签：只从用户已建的标签里挑，不新造。
    tag_options = [tag["name"] for tag in store.list_tags(owner)]
    if task["mode"] == "chapter":
        with closing(store.db()) as conn:
            store.ensure_chapter_unused(conn, owner, task_id)
        plan = ai.generate_chapter_plan(
            owner,
            task_id,
            title=task["title"],
            raw_goal=task["rawGoal"],
            inline_image_rel=inline_image_rel,
            on_progress=on_progress,
            tag_options=tag_options,
            learning_scope=task["learningScope"],
        )
        store.replace_or_append_nodes(owner, task_id, plan["nodes"], append=False, require_unused=True)
        store.apply_ai_title(owner, task_id, plan.get("displayTitle") or "")
        store.apply_ai_tags(owner, task_id, plan.get("tagNames") or [])
        return store.update_task(
            owner,
            task_id,
            task_brief=plan["taskBrief"],
            guide=plan["guide"],
            cursor={"view": "guide", "nodeId": "", "threadId": "", "exampleId": ""},
        )

    res = ai.generate_point_direct(
        owner,
        task_id,
        title=task["title"],
        raw_goal=task["rawGoal"],
        inline_image_rel=inline_image_rel,
        on_progress=on_progress,
        tag_options=tag_options,
        learning_scope=task["learningScope"],
    )
    store.apply_ai_title(owner, task_id, res.get("displayTitle") or "")
    store.apply_ai_tags(owner, task_id, res.get("tagNames") or [])
    init_msgs: list[dict[str, Any]] = []
    if task["rawGoal"] or inline_image_rel:
        init_msgs.append(
            {
                "id": f"umsg_{int(time.time())}",
                "role": "user",
                "content": task["rawGoal"] or task["title"],
                "imageRel": inline_image_rel,
                "imageDigest": res["imageDigest"],
                "at": int(time.time()),
            }
        )
    init_msgs.append(res["assistantMessage"])
    created_nodes = store.replace_or_append_nodes(
        owner,
        task_id,
        [
            {
                "question": task["title"],
                "whyHere": res["contextLine"],
                "status": "learning",
                "messages": init_msgs,
            }
        ],
        append=False,
    )
    first_nid = created_nodes[0]["id"] if created_nodes else ""
    return store.update_task(
        owner,
        task_id,
        task_brief=res["contextLine"],
        guide={"contextLine": res["contextLine"]},
        cursor={"view": "node", "nodeId": first_nid, "threadId": "", "exampleId": ""},
    )


async def _bootstrap_task_ai(owner: str, task_id: str, inline_image_rel: str = "") -> dict[str, Any]:
    return await run_in_threadpool(_bootstrap_task_sync, owner, task_id, inline_image_rel, None)


async def _create_and_optionally_bootstrap(owner: str, body: CreateTaskBody, *, run_ai: bool) -> dict[str, Any]:
    inline_rel = ""
    if body.inlineImageDataUrl.strip():
        inline_rel, _, _ = mats.save_data_url_image(owner, body.inlineImageDataUrl)

    task = store.create_task(
        owner,
        mode=body.mode,
        title=body.title,
        raw_goal=body.rawGoal,
        source_app=body.sourceApp,
        source_ref={**body.sourceRef, **({"subject": body.subject.strip()} if body.subject.strip() else {})},
        return_url=_safe_return_url(body.returnUrl),
        learning_scope=body.learningScope.model_dump() if body.learningScope else None,
        prerequisites=[record.model_dump() for record in body.prerequisites],
    )
    tid = task["id"]
    if body.tagIds:
        # 用户在建单时亲手选的分类，记为 user 来源：之后 AI 整理不会再改掉。
        store.set_task_tags(owner, tid, body.tagIds[:20], source="user")

    if inline_rel and not body.materials:
        # 用户在建单框顺手贴的题目/板书截图，同时挂入右侧资料栏以便随时核对原图
        mats.add_material(
            owner,
            tid,
            title="提问附图",
            kind="image",
            role_note="建单时附带的截图",
            content=body.rawGoal,
            image_data_url=body.inlineImageDataUrl,
        )

    for m in body.materials[:20]:
        mats.add_material(
            owner,
            tid,
            title=m.title,
            kind=m.kind,
            role_note=m.roleNote,
            focus_range=m.focusRange,
            content=m.content,
            pages=m.pages,
            image_data_url=m.imageDataUrl,
        )

    if run_ai and body.autoStart:
        try:
            return await _bootstrap_task_ai(owner, tid, inline_image_rel=inline_rel)
        except LearnError as exc:
            # 任务和资料已安全落库，返回前端并附带 needsBootstrap 提示，绝不白白丢掉用户刚填的大段资料
            saved = store.get_task_detail(owner, tid)
            saved["needsBootstrap"] = True
            saved["bootstrapError"] = str(exc)
            return saved

    return store.get_task_detail(owner, tid)


@router.post("/api/tasks")
async def api_create_task(body: CreateTaskBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        data = await _create_and_optionally_bootstrap(owner, body, run_ai=True)
        return _json_ok({"task": data})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/bootstrap")
async def api_bootstrap_task(
    task_id: str,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        store.get_task_detail(owner, task_id)
        if stream:
            return _sse_response(lambda emit: {"task": _bootstrap_task_sync(owner, task_id, "", emit)})
        data = await _bootstrap_task_ai(owner, task_id)
        return _json_ok({"task": data})
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/tasks/{task_id}")
def api_get_task(task_id: str, request: Request) -> JSONResponse:
    owner = _api_owner(request, allow_bearer=True)
    try:
        return _json_ok({"task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/prerequisite-candidates")
def api_prerequisite_candidates(
    request: Request,
    q: str = Query(default="", max_length=120),
    offset: int = Query(default=0, ge=0),
    taskId: str = Query(default="", max_length=80),
    tagIds: str = Query(default="", max_length=2000),
):
    try:
        return _json_ok(prerequisites.candidates(_api_owner(request), q.strip(), offset, taskId, tagIds.split(",")[:20]))
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/tasks/{task_id}/prerequisites")
def api_get_prerequisites(task_id: str, request: Request):
    try:
        return _json_ok({"records": prerequisites.list_records(_api_owner(request), task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.put("/api/tasks/{task_id}/prerequisites")
def api_put_prerequisites(task_id: str, body: PrerequisiteBody, request: Request):
    try:
        records = prerequisites.update_records(_api_owner(request), task_id, [
            record.model_dump() for record in body.prerequisites
        ])
        return _json_ok({"records": records})
    except LearnError as exc:
        return _handle_err(exc)


@router.delete("/api/tasks/{task_id}")
def api_delete_task(task_id: str, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        rels = store.delete_task(owner, task_id)
        mats.cleanup_owner_files(owner, rels)
        return _json_ok({"ok": True})
    except LearnError as exc:
        return _handle_err(exc)


@router.patch("/api/tasks/{task_id}")
async def api_patch_task(
    task_id: str,
    body: PatchTaskBody,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        if body.revertToPoint:
            reverted = store.revert_task_to_point(owner, task_id)
            return _json_ok({"task": reverted})

        if body.upgradeToChapter:
            # 从「弄懂一个小点」中途升级扩展为「攻克一整章」：先等 AI 规划成功，再切换 mode='chapter'，避免中途报错把任务卡在半途
            cur = store.get_task_detail(owner, task_id)
            use_title = (body.title or cur["title"]).strip()
            use_goal = body.rawGoal if body.rawGoal is not None else cur["rawGoal"]

            def execute_upgrade(emit=None) -> dict[str, Any]:
                plan = ai.generate_chapter_plan(
                    owner,
                    task_id,
                    title=use_title,
                    raw_goal=use_goal,
                    on_progress=emit,
                    tag_options=[tag["name"] for tag in store.list_tags(owner)],
                    learning_scope=body.learningScope.model_dump() if body.learningScope else cur["learningScope"],
                )
                store.apply_ai_title(owner, task_id, plan.get("displayTitle") or "")
                store.apply_ai_tags(owner, task_id, plan.get("tagNames") or [])
                store.replace_or_append_nodes(owner, task_id, plan["nodes"], append=True)
                updated_task = store.update_task(
                    owner,
                    task_id,
                    mode="chapter",
                    title=use_title,
                    subject=body.subject,
                    raw_goal=use_goal,
                    task_brief=plan["taskBrief"],
                    guide=plan["guide"],
                    learning_scope=body.learningScope.model_dump() if body.learningScope else None,
                    cursor={"view": "guide"},
                )
                return {"task": updated_task}

            if stream:
                return _sse_response(execute_upgrade)
            return _json_ok(await run_in_threadpool(execute_upgrade, None))

        updated = store.update_task(
            owner,
            task_id,
            title=body.title,
            subject=body.subject,
            raw_goal=body.rawGoal,
            task_brief=body.taskBrief,
            learner_notes=body.learnerNotes,
            learning_scope=body.learningScope.model_dump() if body.learningScope else None,
            cursor=body.cursor,
            status=body.status,
            pinned=body.pinned,
        )
        # 标题与标签分开上锁：用户只改了标题，标签仍可继续由 AI 匹配；
        # 反过来手动清空标签也算明确选择，之后 AI 不得再补。
        if body.displayTitle is not None:
            store.set_display_title(owner, task_id, body.displayTitle, source="user")
        if body.tagIds is not None:
            store.set_task_tags(owner, task_id, body.tagIds, source="user")
        if body.displayTitle is not None or body.tagIds is not None:
            updated = store.get_task_detail(owner, task_id)
        return _json_ok({"task": updated})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/materials")
def api_add_material_json(task_id: str, body: MaterialItemIn, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        mat = mats.add_material(
            owner,
            task_id,
            title=body.title,
            kind=body.kind,
            role_note=body.roleNote,
            focus_range=body.focusRange,
            content=body.content,
            pages=body.pages,
            image_data_url=body.imageDataUrl,
        )
        return _json_ok({"material": mat, "task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.patch("/api/tasks/{task_id}/materials/{material_id}")
def api_patch_material(
    task_id: str,
    material_id: str,
    body: MaterialPatchBody,
    request: Request,
) -> JSONResponse:
    owner = _api_owner(request)
    try:
        mats.update_material(
            owner,
            task_id,
            material_id,
            title=body.title,
            role_note=body.roleNote,
            focus_range=body.focusRange,
        )
        return _json_ok({"task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.delete("/api/tasks/{task_id}/materials/{material_id}")
def api_delete_material(task_id: str, material_id: str, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        mats.delete_material(owner, task_id, material_id)
        return _json_ok({"task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/materials/upload")
async def api_upload_material_file(
    task_id: str,
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(default=""),
    roleNote: str = Form(default=""),
    focusRange: str = Form(default=""),
    pagesJson: str = Form(default=""),
) -> JSONResponse:
    owner = _api_owner(request)
    try:
        raw = await file.read(mats.MAX_PDF_BYTES + 1024)
        fname = (file.filename or "material").strip()
        lower = fname.lower()
        pages = None
        if pagesJson.strip():
            try:
                parsed = json.loads(pagesJson)
                if isinstance(parsed, list):
                    pages = parsed
            except Exception:
                pass

        if lower.endswith(".pdf") or raw.startswith(b"%PDF-"):
            kind = "pdf"
            mat = await run_in_threadpool(
                mats.add_material,
                owner,
                task_id,
                title=title.strip() or fname,
                kind="pdf",
                role_note=roleNote,
                focus_range=focusRange,
                pages=pages,
                file_bytes=raw,
            )
        elif mats._detect_image_mime(raw):
            kind = "image"
            mat = await run_in_threadpool(
                mats.add_material,
                owner,
                task_id,
                title=title.strip() or fname,
                kind="image",
                role_note=roleNote,
                focus_range=focusRange,
                file_bytes=raw,
            )
        else:
            kind = "markdown" if lower.endswith(".md") else "text"
            text = raw.decode("utf-8", errors="replace")
            mat = await run_in_threadpool(
                mats.add_material,
                owner,
                task_id,
                title=title.strip() or fname,
                kind=kind,
                role_note=roleNote,
                focus_range=focusRange,
                content=text,
            )
        return _json_ok({"material": mat, "task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/chunks/{chunk_id}/vision")
async def api_extract_chunk_vision(
    task_id: str,
    chunk_id: str,
    body: VisionChunkBody,
    request: Request,
) -> JSONResponse:
    """按需让视觉模型细看某一页课件图/电路图，并将图面转述写入永久缓存。"""
    owner = _api_owner(request)
    try:
        chunk = mats.attach_chunk_image_and_get(owner, task_id, chunk_id, body.imageDataUrl)
        if not chunk.get("page_image_rel"):
            raise LearnError("该页尚未附带渲染图像，请在页面打开 PDF 预览后点击看图解析。")
        digest = await run_in_threadpool(ai.extract_chunk_vision_digest, owner, chunk, force=body.force)
        return _json_ok({"chunkId": chunk_id, "visionDigest": digest, "task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/files/{file_owner}/{filename}")
def api_get_file(file_owner: str, filename: str, request: Request):
    owner = _api_owner(request)
    try:
        full_path, mime = mats.resolve_owner_file(owner, f"{file_owner}/{filename}")
        return FileResponse(
            full_path,
            media_type=mime,
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/tasks/{task_id}/results")
def api_list_results(task_id: str, request: Request) -> JSONResponse:
    try:
        return _json_ok({"results": results.list_results(_api_owner(request), task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.put("/api/tasks/{task_id}/results/{scope}")
async def api_save_result(task_id: str, scope: str, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        with closing(store.db()) as conn:
            store._require_task_row(conn, owner, task_id)
        async with request.form(max_files=results.MAX_FILES, max_fields=1) as form:
            try:
                change = ResultSaveBody.model_validate_json(str(form.get("data", ""))).model_dump()
            except ValidationError:
                raise LearnError("成果数据无效，或文字超过长度上限。", 422) from None
            uploads = []
            remaining = results.MAX_TOTAL_BYTES
            for file in form.getlist("files"):
                if not isinstance(file, FormUploadFile):
                    raise LearnError("上传的附件无效。")
                limit = min(remaining, mats.MAX_PDF_BYTES)
                if file.size is not None and file.size > limit:
                    raise LearnError("附件过大。附件合计最多 20 MB。", 413)
                raw = await file.read(limit + 1)
                if len(raw) > limit:
                    raise LearnError("附件过大。附件合计最多 20 MB。", 413)
                remaining -= len(raw)
                uploads.append((file.filename or "附件", raw))
        saved = await run_in_threadpool(results.save_result, owner, task_id, scope, change, uploads)
        return _json_ok({"result": saved})
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/tasks/{task_id}/results/{scope}/files/{file_id}")
def api_result_file(task_id: str, scope: str, file_id: str, request: Request, inline: bool = False):
    owner = _api_owner(request)
    try:
        item = results.result_file(owner, task_id, scope, file_id)
        path, mime = mats.resolve_owner_file(owner, item["rel"])
        disposition = "inline" if inline and (mime.startswith("image/") or mime == "application/pdf") else "attachment"
        return FileResponse(path, media_type=mime, filename=item["name"], content_disposition_type=disposition, headers=NO_STORE)
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/results/{scope}/files/{file_id}/extract")
def api_extract_result_file(task_id: str, scope: str, file_id: str, request: Request, page: int = 1):
    try:
        text = results.extract_attachment(_api_owner(request), task_id, scope, file_id, page)
        return _json_ok({"text": text, "page": page})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/results/{scope}/feedback/{revision}")
def api_result_feedback(task_id: str, scope: str, revision: int, request: Request):
    try:
        saved = results.result_feedback(_api_owner(request), task_id, scope, revision)
        return _json_ok({"result": saved})
    except LearnError as exc:
        return _handle_err(exc)


# --------------------------------------------------------------------------
# 逐问学习（主线问题节点）
# --------------------------------------------------------------------------
@router.post("/api/tasks/{task_id}/nodes")
def api_add_custom_node(task_id: str, body: AddCustomNodeBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        nodes = store.replace_or_append_nodes(
            owner,
            task_id,
            [{"question": body.question, "whyHere": body.whyHere}],
            append=True,
        )
        return _json_ok({"nodes": nodes, "newNode": nodes[-1]})
    except LearnError as exc:
        return _handle_err(exc)


@router.patch("/api/tasks/{task_id}/nodes/{node_id}")
def api_patch_node(task_id: str, node_id: str, body: PatchNodeBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    try:
        node = store.set_node_status(owner, task_id, node_id, body.status or "done")
        return _json_ok({"node": node, "task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/nodes/{node_id}/ask")
async def api_ask_node(
    task_id: str,
    node_id: str,
    body: NodeAskBody,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        node = next((n for n in task["nodes"] if n["id"] == node_id), None)
        if not node:
            raise LearnError("找不到该问题节点。", 404)

        img_rel = ""
        if body.imageDataUrl.strip():
            img_rel, _, _ = mats.save_data_url_image(owner, body.imageDataUrl)

        def execute(emit=None) -> dict[str, Any]:
            res = ai.answer_node_question(
                owner,
                task,
                node,
                user_message=body.message.strip(),
                inline_image_rel=img_rel,
                on_progress=emit,
                allow_extension=body.allowExtension,
            )
            to_append: list[dict[str, Any]] = []
            if body.message.strip() or img_rel:
                to_append.append(
                    {
                        "id": f"umsg_{int(time.time() * 1000)}",
                        "role": "user",
                        "content": body.message.strip() or "（附上了推导图）",
                        "imageRel": img_rel,
                        "imageDigest": res["imageDigest"],
                        "allowExtension": body.allowExtension,
                        "at": int(time.time()),
                    }
                )
            to_append.append(res["assistantMessage"])
            updated_node = store.append_node_messages(
                owner,
                task_id,
                node_id,
                to_append,
                status="done" if body.markCurrentDone else "learning",
                learner_note_delta=res["learnerNoteDelta"],
            )
            return {
                "node": updated_node,
                "assistantMessage": res["assistantMessage"],
                "task": store.get_task_detail(owner, task_id),
            }

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/nodes/{node_id}/regenerate")
async def api_regenerate_node(
    task_id: str,
    node_id: str,
    request: Request,
    stream: int = Query(default=0),
):
    """原地重新生成主线节点最后一轮讲解，不重复添加学生提问气泡。"""
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        node, user_msg, prior_msgs = store.prepare_node_regeneration(owner, task_id, node_id)

        def execute(emit=None) -> dict[str, Any]:
            node_ctx = {**node, "messages": prior_msgs}
            res = ai.answer_node_question(
                owner,
                task,
                node_ctx,
                user_message=(user_msg.get("content") or "") if user_msg else "",
                inline_image_rel=(user_msg.get("imageRel") or "") if user_msg else "",
                allow_extension=bool(user_msg and user_msg.get("allowExtension")),
                on_progress=emit,
            )
            updated_node = store.replace_node_tail_assistant(
                owner,
                task_id,
                node_id,
                res["assistantMessage"],
                learner_note_delta=res["learnerNoteDelta"],
            )
            return {
                "node": updated_node,
                "assistantMessage": res["assistantMessage"],
                "task": store.get_task_detail(owner, task_id),
            }

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


class SuggestionsBody(BaseModel):
    messageId: str = Field(default="", max_length=100)
    auto: bool = False


@router.post("/api/tasks/{task_id}/nodes/{node_id}/suggestions")
async def api_refresh_suggestions(
    task_id: str, node_id: str, request: Request, body: SuggestionsBody | None = None,
) -> JSONResponse:
    """基于指定讲解生成或更换推荐，不重新讲解。"""
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        node = next((n for n in task["nodes"] if n["id"] == node_id), None)
        if not node:
            raise LearnError("找不到该问题节点。", 404)
        target = next((m for m in reversed(node.get("messages") or []) if m.get("role") == "assistant"), None)
        if not target:
            raise LearnError("这个点还没有讲解内容。", 400)
        message_id = str(target.get("id") or "")
        automatic = bool(body and body.auto)
        if body and (body.messageId or automatic) and body.messageId != message_id:
            raise LearnError("讲解已更新，请在当前讲解下重试。", 409)
        if automatic and not target.get("suggestionsPending"):
            return _json_ok({"suggestions": target.get("suggestions") or [], "node": node})
        anchors: dict[str, str] = {}
        suggestions = await run_in_threadpool(ai.refresh_suggestions, owner, task, node, anchors=anchors)
        updated_node = store.set_last_suggestions(
            owner, task_id, node_id, suggestions, expected_message_id=message_id, automatic=automatic,
            anchors=anchors,
        )
        updated = next(m for m in reversed(updated_node["messages"]) if m.get("role") == "assistant")
        return _json_ok({"suggestions": updated.get("suggestions") or [], "node": updated_node})
    except LearnError as exc:
        return _handle_err(exc)


# --------------------------------------------------------------------------
# 就地追问支线（核心亮点：划选原句/步骤 → 连续追问 → 原位返回或暂存）
# --------------------------------------------------------------------------
@router.post("/api/tasks/{task_id}/threads")
async def api_create_thread(
    task_id: str,
    body: CreateThreadBody,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        img_rel = ""
        if body.imageDataUrl.strip():
            img_rel, _, _ = mats.save_data_url_image(owner, body.imageDataUrl)

        def execute(emit=None) -> dict[str, Any]:
            res = ai.answer_inline_thread(
                owner,
                task,
                quote_text=body.quoteText,
                anchor_context=_resolve_thread_anchor_context(task, {
                    "anchorType": body.anchorType, "anchorId": body.anchorId, "anchorBlock": body.anchorBlock,
                    "quoteText": body.anchorContext or body.quoteText,
                }),
                example_anchor=body.anchorType == "example",
                question=body.question,
                prior_messages=[],
                inline_image_rel=img_rel,
                on_progress=emit,
                allow_extension=body.allowExtension,
            )
            msgs = [
                {
                    "id": f"tum_{int(time.time() * 1000)}",
                    "role": "user",
                    "content": body.question.strip(),
                    "allowExtension": body.allowExtension,
                    "imageRel": img_rel,
                    "imageDigest": res["imageDigest"],
                    "at": int(time.time()),
                },
                res["assistantMessage"],
            ]
            thread = store.create_thread(
                owner,
                task_id,
                anchor_type=body.anchorType,
                anchor_id=body.anchorId,
                anchor_block=body.anchorBlock,
                quote_text=body.quoteText,
                title=res["title"],
                takeaway=res["takeaway"],
                messages=msgs,
            )
            return {"thread": thread, "task": store.get_task_detail(owner, task_id)}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/threads/{thread_id}/reply")
async def api_reply_thread(
    task_id: str,
    thread_id: str,
    body: ReplyThreadBody,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        th = store.get_thread(owner, task_id, thread_id)
        img_rel = ""
        if body.imageDataUrl.strip():
            img_rel, _, _ = mats.save_data_url_image(owner, body.imageDataUrl)

        def execute(emit=None) -> dict[str, Any]:
            res = ai.answer_inline_thread(
                owner,
                task,
                quote_text=th["quoteText"],
                anchor_context=_resolve_thread_anchor_context(task, th),
                example_anchor=th["anchorType"] == "example",
                question=body.question,
                prior_messages=th["messages"],
                inline_image_rel=img_rel,
                on_progress=emit,
                allow_extension=body.allowExtension,
            )
            new_msgs = [
                {
                    "id": f"tum_{int(time.time() * 1000)}",
                    "role": "user",
                    "content": body.question.strip(),
                    "allowExtension": body.allowExtension,
                    "imageRel": img_rel,
                    "imageDigest": res["imageDigest"],
                    "at": int(time.time()),
                },
                res["assistantMessage"],
            ]
            updated = store.append_thread_messages(
                owner,
                task_id,
                thread_id,
                new_msgs,
                takeaway=res["takeaway"],
            )
            return {"thread": updated, "task": store.get_task_detail(owner, task_id)}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


def _resolve_thread_anchor_context(task: dict[str, Any], th: dict[str, Any]) -> str:
    atype = th.get("anchorType") or ""
    aid = th.get("anchorId") or ""
    ablock = th.get("anchorBlock") or ""
    if atype == "node":
        for nd in task.get("nodes") or []:
            if nd.get("id") == aid:
                turns = nd.get("messages") or []
                for idx, m in enumerate(turns):
                    for b in m.get("blocks") or []:
                        if b.get("id") == ablock and b.get("text"):
                            parts = [str(b["text"])[:460]]
                            if idx and turns[idx - 1].get("role") == "user":
                                parts.append("原轮学生问题或题面：" + str(turns[idx - 1].get("content") or "")[:570])
                            worked = m.get("workedExample") or {}
                            if worked.get("stem"):
                                parts.append("原题：" + str(worked["stem"])[:700])
                            return "\n".join(parts)
    elif atype == "example":
        for ex in task.get("examples") or []:
            if ex.get("id") == aid:
                context = f"当前例题：{ex['title']}\n完整题干：\n{ex['stem']}"
                for st in ex.get("steps") or []:
                    step_id = st.get("id")
                    if step_id and (step_id == ablock or any(
                        ablock == f"{step_id}_{idx}"
                        for idx in range(1, len(st.get("scopeBlocks") or []))
                    )):
                        return f"{context}\n当前步骤：{st.get('title', '')}\n{st.get('content', '')}"
                return context
    elif atype == "synthesis":
        for syn in task.get("syntheses") or []:
            if syn.get("id") == aid:
                for sec in syn.get("sections") or []:
                    for b in sec.get("blocks") or []:
                        if b.get("id") == ablock and b.get("text"):
                            return str(b["text"])
    return str(th.get("quoteText") or "")


@router.post("/api/tasks/{task_id}/threads/{thread_id}/regenerate")
async def api_regenerate_thread(
    task_id: str,
    thread_id: str,
    request: Request,
    stream: int = Query(default=0),
):
    """原地重新生成就地追问支线最后一条 AI 回复（救回被截断或不满意的回答，不重复新增用户消息）。"""
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        th, user_msg, prior_msgs = store.prepare_thread_regeneration(owner, task_id, thread_id)
        anchor_ctx = _resolve_thread_anchor_context(task, th)

        def execute(emit=None) -> dict[str, Any]:
            res = ai.answer_inline_thread(
                owner,
                task,
                quote_text=th["quoteText"],
                anchor_context=anchor_ctx,
                example_anchor=th["anchorType"] == "example",
                question=user_msg.get("content") or "",
                prior_messages=prior_msgs,
                inline_image_rel=user_msg.get("imageRel") or "",
                on_progress=emit,
                allow_extension=bool(user_msg.get("allowExtension")),
            )
            updated = store.replace_thread_tail_assistant(
                owner,
                task_id,
                thread_id,
                res["assistantMessage"],
                takeaway=res["takeaway"],
                title=res["title"] if not prior_msgs else None,
            )
            return {"thread": updated, "task": store.get_task_detail(owner, task_id)}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.patch("/api/tasks/{task_id}/threads/{thread_id}")
def api_patch_thread(
    task_id: str,
    thread_id: str,
    body: PatchThreadBody,
    request: Request,
) -> JSONResponse:
    owner = _api_owner(request)
    try:
        updated = store.update_thread_status(
            owner,
            task_id,
            thread_id,
            status=body.status,
            takeaway=body.takeaway,
            title=body.title,
        )
        return _json_ok({"thread": updated, "task": store.get_task_detail(owner, task_id)})
    except LearnError as exc:
        return _handle_err(exc)


# --------------------------------------------------------------------------
# 通过例题学习（三种意图 + 上传作业题 + 逐步推进）
# --------------------------------------------------------------------------
def _node_explanation_digest(task: dict[str, Any], node_id: str, limit: int = 900) -> str:
    """取某个主线问题下**已经讲过的正文**，给例题生成/教练对话当上下文。

    只传问题标题的话，模型不知道刚才讲了什么，出题时会把概念从头再讲一遍，
    学生看到的就是「又在重复之前的讲解」。取最近两条 AI 回答，拼起来限长。
    """
    if not node_id:
        return ""
    node = next((n for n in task.get("nodes") or [] if n.get("id") == node_id), None)
    if not node:
        return ""
    chunks: list[str] = []
    for msg in node.get("messages") or []:
        if msg.get("role") != "assistant":
            continue
        text = "\n".join(str(b.get("text") or "") for b in (msg.get("blocks") or [])).strip()
        if text:
            chunks.append(text)
    if not chunks:
        return ""
    return ("\n\n".join(chunks[-2:]))[:limit]


def _example_turn_context(turns: list, index: int, background: str) -> str:
    reply = turns[index]
    preceding = turns[index - 1] if index > 0 else {}
    question = preceding.get("content", "") if preceding.get("role") == "user" else ""
    answer = ai._assistant_turn_text(reply)
    return f"原位背景：{background[:800]}\n该轮学生问题：{question[:700]}\n该轮讲解：{answer[:2500]}"


def _saved_example_context(task: dict[str, Any], example: dict[str, Any]) -> str:
    message_id = example.get("messageId")
    node = next((n for n in task.get("nodes", []) if n["id"] == example.get("nodeId")), {})
    thread_id = example.get("threadId")
    anchor = next((th for th in task.get("threads", []) if th["id"] == thread_id), {}) if thread_id else node
    if not message_id:
        return _node_explanation_digest(task, example.get("nodeId") or "")
    turns = anchor.get("messages", [])
    for idx, reply in enumerate(turns):
        if reply.get("role") == "assistant" and (reply.get("exampleTurnId") or reply.get("id")) == message_id:
            background = _resolve_thread_anchor_context(task, anchor) if thread_id else node.get("question", "")
            return _example_turn_context(turns, idx, background)
    return ""


@router.post("/api/tasks/{task_id}/examples")
async def api_create_example(
    task_id: str,
    body: CreateExampleBody,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)
        if body.intent not in store.VALID_EXAMPLE_INTENTS:
            raise LearnError("例题学习意图只能是 demo / guided / self。")
        node_id = body.nodeId
        node_q = ""
        node_ctx = ""
        if body.threadId:
            th = store.get_thread(owner, task_id, body.threadId)
            turns = th["messages"]
            node_q = th["title"] or th["quoteText"]
            node_ctx = _resolve_thread_anchor_context(task, th)
            if th["anchorType"] == "node":
                node_id = th["anchorId"]
            elif th["anchorType"] == "example":
                node_id = store.get_example(owner, task_id, th["anchorId"])["nodeId"]
            else:
                node_id = ""
        else:
            nd = next((n for n in task["nodes"] if n["id"] == node_id), None)
            if node_id and not nd:
                raise LearnError("找不到该主线问题节点。", 404)
            turns = (nd or {}).get("messages") or []
            if nd:
                node_q = nd["question"]
                node_ctx = _node_explanation_digest(task, node_id) if not body.messageId else node_q
        message_id = body.messageId
        if message_id or body.threadId:
            turn_index = next((i for i, m in enumerate(turns) if m.get("role") == "assistant" and (m.get("exampleTurnId") or m.get("id")) == message_id), None)
            if turn_index is None:
                raise LearnError("找不到要挂载例题的这轮讲解。", 404)
            node_ctx = _example_turn_context(turns, turn_index, node_ctx)

        def execute(emit=None) -> dict[str, Any]:
            gen = ai.generate_example_problem(
                owner,
                task,
                intent=body.intent,
                node_question=node_q,
                node_context=node_ctx,
                source_chunk_id=body.sourceChunkId,
                variant_prompt=body.variantPrompt,
                on_progress=emit,
            )
            example = store.create_example(
                owner,
                task_id,
                node_id=node_id,
                message_id=message_id,
                thread_id=body.threadId,
                intent=body.intent,
                source_chunk_id=body.sourceChunkId,
                variant_reason=gen["variantReason"],
                title=gen["title"],
                stem=gen["stem"],
                steps=gen["steps"],
                learning_source=gen.get("learningSource"),
            )
            return {"example": example, "task": store.get_task_detail(owner, task_id)}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/examples/{ex_id}/step")
async def api_step_example(
    task_id: str,
    ex_id: str,
    body: StepExampleBody,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        ex = store.get_example(owner, task_id, ex_id)
        steps = ex["steps"]
        if body.action == "reveal_next":
            next_idx = min(len(steps) - 1, ex["currentStep"] + 1)
            status = None
            if ex["intent"] == "guided" and ex["status"] != "completed":
                status = "completed" if ex["currentStep"] >= len(steps) - 1 else ex["status"]
            updated = store.update_example_progress(owner, task_id, ex_id, current_step=next_idx, status=status)
            return _json_ok({"example": updated, "task": store.get_task_detail(owner, task_id)})

        if body.action == "reveal_all":
            updated = store.update_example_progress(
                owner, task_id, ex_id, current_step=len(steps) - 1, status="completed"
            )
            return _json_ok({"example": updated, "task": store.get_task_detail(owner, task_id)})

        task = store.get_task_detail(owner, task_id)
        img_rel = ""
        if body.imageDataUrl.strip():
            img_rel, _, _ = mats.save_data_url_image(owner, body.imageDataUrl)

        if body.action not in ("reply", "tell_me", "ask"):
            raise LearnError("例题交互只支持 reply / tell_me / ask。")

        user_msg = body.message.strip() or ("这一步你来讲" if body.action == "tell_me" else "请看看我这一步")
        node_ctx = _saved_example_context(task, ex)

        def execute(emit=None) -> dict[str, Any]:
            coach = ai.coach_example_turn(
                owner,
                task,
                ex,
                user_input=user_msg,
                action=body.action,
                node_context=node_ctx,
                inline_image_rel=img_rel,
                on_progress=emit,
            )
            new_diag = [
                {
                    "id": f"edm_{int(time.time() * 1000)}",
                    "role": "user",
                    "stepIndex": max(0, ex["currentStep"]),
                    "content": user_msg,
                    "imageRel": img_rel,
                    "imageDigest": coach["imageDigest"],
                    "at": int(time.time()),
                },
                {
                    "id": f"eda_{int(time.time() * 1000) + 1}",
                    "role": "assistant",
                    "stepIndex": max(0, ex["currentStep"]),
                    "content": coach["reply"],
                    "blocks": coach.get("blocks", []),
                    "at": int(time.time()),
                },
            ]
            updated = store.update_example_progress(
                owner,
                task_id,
                ex_id,
                new_dialogue=new_diag,
            )
            return {"example": updated, "coachReply": coach["reply"], "task": store.get_task_detail(owner, task_id)}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


# --------------------------------------------------------------------------
# 章末查漏与三层总结整理 / 导出
# --------------------------------------------------------------------------
@router.post("/api/tasks/{task_id}/gaps")
async def api_detect_gaps(
    task_id: str,
    request: Request,
    body: GapReviewBody | None = None,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)

        def execute(emit=None) -> dict[str, Any]:
            result = ai.detect_uncovered_gaps(owner, task, all_pages=bool(body and body.allPages), on_progress=emit)
            gaps = result.get("gaps") or []
            scope = str(result.get("scope") or "")
            updated = store.update_task(
                owner, task_id, gaps=gaps, gap_scope=scope, gap_coverage=result.get("coverage"), cursor={"view": "gaps"},
            )
            return {"gaps": gaps, "gapScope": scope, "task": updated}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.patch("/api/tasks/{task_id}/gaps/{gap_id}")
def api_decide_gap(task_id: str, gap_id: str, body: GapDecisionBody, request: Request) -> JSONResponse:
    owner = _api_owner(request)
    if body.decision not in ("teach_now", "include", "skip"):
        return _handle_err(LearnError("查漏决策只能是 teach_now / include / skip。"))
    try:
        task = store.get_task_detail(owner, task_id)
        gaps = task.get("gaps", [])
        target = next((g for g in gaps if g.get("id") == gap_id), None)
        if not target:
            raise LearnError("找不到该查漏条目。", 404)
        if body.decision != "skip" and not target.get("sourceRefs"):
            raise LearnError("这条旧建议还没有核对到具体材料，请重新核对。", 409)

        created_node = None
        if body.decision == "teach_now":
            target["status"] = "taught"
            nodes = store.replace_or_append_nodes(
                owner,
                task_id,
                [{"question": target["title"], "whyHere": target.get("why", "章末核对"),
                  "learningSource": {"scopeKind": "material", "sourceRefs": target["sourceRefs"]}}],
                append=True,
            )
            created_node = nodes[-1]
            updated = store.update_task(
                owner,
                task_id,
                gaps=gaps,
                cursor={"view": "node", "nodeId": created_node["id"], "threadId": "", "exampleId": ""},
            )
        else:
            target["status"] = body.decision
            updated = store.update_task(owner, task_id, gaps=gaps)

        return _json_ok({"task": updated, "newNode": created_node})
    except LearnError as exc:
        return _handle_err(exc)


@router.post("/api/tasks/{task_id}/synthesize")
async def api_synthesize(
    task_id: str,
    body: SynthesizeBody,
    request: Request,
    stream: int = Query(default=0),
):
    owner = _api_owner(request)
    try:
        task = store.get_task_detail(owner, task_id)

        def execute(emit=None) -> dict[str, Any]:
            scope = body.scope.model_dump() if body.scope is not None else None
            syn_data = ai.synthesize_document(
                owner, task, instruction=body.instruction, scope=scope, on_progress=emit
            )
            saved = store.save_synthesis(
                owner,
                task_id,
                kind=syn_data["kind"],
                instruction=body.instruction,
                sections=syn_data["sections"],
                cheat_sheet=syn_data["cheatSheet"],
            )
            return {"synthesis": saved, "task": store.get_task_detail(owner, task_id)}

        if stream:
            return _sse_response(execute)
        return _json_ok(await run_in_threadpool(execute, None))
    except LearnError as exc:
        return _handle_err(exc)


@router.get("/api/tasks/{task_id}/export")
def api_export_task(
    task_id: str,
    request: Request,
    fmt: str = Query(default="markdown", max_length=16),
):
    owner = _api_owner(request, allow_bearer=True)
    try:
        task = store.get_task_detail(owner, task_id)
        if fmt == "json":
            return _json_ok({"task": task})

        th_map = {t["id"]: t for t in task["threads"]}
        ex_map = {e["id"]: e for e in task["examples"]}
        lines = [f"# {task['title']}", ""]
        legacy_scope = bool(task["materials"])
        if task["taskBrief"]:
            lines.extend([f"> {task['taskBrief']}", ""])

        latest = task["syntheses"][0] if task["syntheses"] else None
        if latest:
            for sec in latest["sections"]:
                lines.extend([f"## {sec['heading']}", ""])
                for b in sec.get("blocks") or []:
                    lines.extend([study.scoped_text(b, legacy=legacy_scope), ""])
                for tid in sec.get("threadIds") or []:
                    th = th_map.get(tid)
                    if th:
                        lines.append(f"> **【我问过】{th['title']}**（针对原文：「{th['quoteText']}」）")
                        lines.append(f"> 结论：{th['takeaway']}")
                        lines.append("")
                for eid in sec.get("exampleIds") or []:
                    ex = ex_map.get(eid)
                    if ex:
                        lines.append(f"### 例题：{ex['title']}")
                        lines.append(study.scoped_text({**ex["learningSource"], "text": ex["stem"]}, legacy=legacy_scope))
                        for st in ex.get("steps") or []:
                            lines.extend([f"#### {st['title']}", ""])
                            for step_block in st.get("scopeBlocks") or [{"text": st["content"]}]:
                                lines.extend([study.scoped_text(step_block, legacy=legacy_scope), ""])
                        lines.append("")
            if latest.get("cheatSheet"):
                cheat_title = "考前速览" if "考前" in latest.get("instruction", "") else "核心速查"
                lines.extend(["---", "", f"## {cheat_title}", "", latest["cheatSheet"], ""])
        else:
            for nd in task["nodes"]:
                lines.extend([f"## {nd['seq']}. {nd['question']}", ""])
                for m in nd.get("messages") or []:
                    if m.get("role") == "assistant":
                        for b in m.get("blocks") or []:
                            lines.extend([study.scoped_text(b, legacy=legacy_scope), ""])

        md = "\n".join(lines).strip() + "\n"
        # 前端用 <a download> 直接落盘，这里给上真实文件名（标题），
        # 否则浏览器只能存成 export.md 这种看不出是哪一章的名字。
        safe_title = "".join(ch for ch in task["title"] if ch not in '\\/:*?"<>|\r\n').strip() or "learn-notes"
        return PlainTextResponse(
            md,
            media_type="text/markdown; charset=utf-8",
            headers={
                **NO_STORE,
                "Content-Disposition": f"attachment; filename=\"learn-notes.md\"; filename*=UTF-8''{quote(safe_title)}.md",
            },
        )
    except LearnError as exc:
        return _handle_err(exc)
