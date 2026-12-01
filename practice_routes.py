"""Work routes for the exercise notebook."""
import json
import os
import re
from hmac import compare_digest
from pathlib import Path
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

import gate
import users
import practice_ai
import practice_lessons
from practice_store import Problem, Store, string, token_hash

ORIGIN = os.environ.get("DAYC_ORIGIN", "http://127.0.0.1:8000").rstrip("/")
BASE = "/practice"
WEB = Path(__file__).resolve().parent / "practice_web"
KEY_PATH = Path(users.DATA) / "practice.key"
store = Store(Path(users.DATA) / "practice.db")
router = APIRouter(prefix=BASE)
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"}
PAGE_HEADERS = NO_STORE | {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self'; connect-src 'self'; frame-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'self'",
    "X-Robots-Tag": "noindex, nofollow",
}
ASSETS = {"style.css", "lesson.css", "app.js", "practice.js", "settings.js", "ui.js", "mark.svg", "lesson.js", "chat.js"}


def init():
    store.init()
    practice_ai.init_key(KEY_PATH)


def account(request):
    user = gate.current_user(request)
    if not user or user.get("keySession"):
        raise HTTPException(401, "请使用 Work 账号登录。")
    return user


def agent(request):
    header = request.headers.get("authorization", "")
    prefix, _, token = header.partition(" ")
    if prefix.lower() != "bearer" or not token:
        raise HTTPException(401, "请提供练习簿的 Agent 令牌。")
    owner = store.token_owner(token)
    user = users.by_id(owner) if owner else None
    if not user or user["status"] != users.STATUS_ACTIVE:
        raise HTTPException(401, "Agent 令牌无效或已撤销。")
    if not gate.can_use(users.row_to_user(user), "practice"):
        raise HTTPException(403, "这个工具没有对你开放")
    return owner


def result(data):
    return JSONResponse(data, headers=NO_STORE)


def error(exc):
    return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers=NO_STORE)


async def json_body(request, maximum=32_768, browser=True):
    if browser and request.headers.get("origin") != ORIGIN:
        raise Problem("请求来源无效。", 403)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise Problem("请求需要使用 application/json。", 415)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > maximum:
            raise Problem("请求内容过长。", 413)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise Problem("请求不是有效的 JSON。") from None
    if not isinstance(data, dict):
        raise Problem("请求需要一个 JSON 对象。")
    return data


@router.get("/", include_in_schema=False)
def page(request: Request):
    try:
        account(request)
    except HTTPException:
        target = BASE + "/"
        view = request.query_params.get("view")
        group_id = request.query_params.get("group", "")
        if re.fullmatch(r"(g-[a-f0-9]{32}|demo-(logic|math|english))", group_id):
            target += "?group=" + group_id
            question_id = request.query_params.get("question", "")
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}", question_id):
                target += "&question=" + quote(question_id, safe="")
        elif view in ("groups", "history", "agent", "settings"):
            target += "?view=" + view
        if gate.current_user(request):
            return RedirectResponse("/?denied=practice", status_code=303, headers=NO_STORE)
        return RedirectResponse("/login?target=" + quote(target, safe=""), status_code=303, headers=NO_STORE)
    return FileResponse(WEB / "index.html", headers=PAGE_HEADERS)


@router.get("/assets/{asset}", include_in_schema=False)
def assets(asset: str):
    if asset not in ASSETS:
        raise HTTPException(404)
    return FileResponse(WEB / asset, headers=NO_STORE)


@router.get("/skill/SKILL.md", include_in_schema=False)
def skill():
    return FileResponse(WEB / "SKILL.md", filename="SKILL.md", media_type="text/markdown; charset=utf-8",
                        headers=NO_STORE)


@router.get("/learn/{group_id}/{lesson_id}", include_in_schema=False)
def learn(group_id: str, lesson_id: str, request: Request,
          question: str | None = Query(None, max_length=80), embed: bool = False):
    owner = account(request)["id"]
    try:
        data = store.lesson(owner, group_id, lesson_id, question)
        return HTMLResponse(practice_lessons.render(data, embed), headers=PAGE_HEADERS)
    except Problem as exc:
        return error(exc)


@router.get("/api/overview")
def overview(request: Request):
    user = account(request)
    owner = user["id"]
    return result({"groups": store.groups(owner), "stats": store.stats(owner),
                   "recent": store.history(owner, limit=3)["items"],
                   "name": user.get("nickname") or user.get("name") or ""})


@router.get("/api/groups/{group_id}")
def group(group_id: str, request: Request):
    try:
        return result(store.practice(account(request)["id"], group_id))
    except Problem as exc:
        return error(exc)


@router.get("/api/history")
def history(request: Request, before: int | None = Query(None, ge=1),
            verdict: str | None = Query(None, pattern="^(correct|incorrect|review)$")):
    return result(store.history(account(request)["id"], before, verdict=verdict))


@router.post("/api/attempts")
async def submit(request: Request):
    owner = account(request)["id"]
    try:
        data = await json_body(request)
        arguments = [string(data.get("groupId"), "题组", 80), string(data.get("questionId"), "题目", 80),
                     data.get("answer"), data.get("requestId")]
        return result(await run_in_threadpool(store.submit, owner, *arguments))
    except Problem as exc:
        return error(exc)


@router.get("/api/settings")
def settings(request: Request):
    owner = account(request)["id"]
    settings = store.ai_settings(owner)
    return result({"provider": settings["provider"] if settings else "deepseek",
                   "model": settings["model"] if settings else "",
                   "baseUrl": settings["base_url"] if settings else "",
                   "hasKey": settings is not None, "tokenCreated": store.token_status(owner),
                   "providers": practice_ai.PROVIDERS})


@router.put("/api/settings/ai")
async def save_ai(request: Request):
    owner = account(request)["id"]
    try:
        data = await json_body(request, 4096)
        provider = data.get("provider")
        if not isinstance(provider, str) or provider not in practice_ai.PROVIDERS:
            raise Problem("请选择 AI 服务商。")
        base_url = ""
        if provider == "custom":
            base_url = practice_ai.normalize_base_url(string(data.get("baseUrl"), "API 地址", 512))
        model = string(data.get("model", ""), "模型 ID", 180, True) or practice_ai.PROVIDERS[provider]["model"]
        if not re.fullmatch(r"[A-Za-z0-9._:/@+-]+", model):
            raise Problem("请填写有效的模型 ID。")
        api_key = string(data.get("apiKey", ""), "API Key", 512, True)
        ciphertext = None
        if api_key:
            if not re.fullmatch(r"[!-~]{8,512}", api_key):
                raise Problem("API Key 格式无效。")
            ciphertext = Fernet(KEY_PATH.read_bytes()).encrypt(api_key.encode("ascii"))
        await run_in_threadpool(store.set_ai, owner, provider, model, base_url, ciphertext)
        return result({"provider": provider, "model": model, "baseUrl": base_url, "hasKey": True})
    except Problem as exc:
        return error(exc)


@router.delete("/api/settings/ai")
async def forget_ai(request: Request):
    owner = account(request)["id"]
    try:
        await json_body(request, 512)
        await run_in_threadpool(store.delete_ai, owner)
        return result({"hasKey": False})
    except Problem as exc:
        return error(exc)


def configured_ai(owner):
    settings = store.ai_settings(owner)
    if settings is None:
        raise Problem("请先在设置中保存 AI 服务商的 API Key。", 409)
    return settings


@router.post("/api/settings/ai/test")
async def test_ai(request: Request):
    owner = account(request)["id"]
    try:
        await json_body(request, 512)
        settings = configured_ai(owner)
        await run_in_threadpool(store.consume_ai_quota, owner)
        await run_in_threadpool(practice_ai.test_connection, Fernet(KEY_PATH.read_bytes()), settings)
        return result({"ok": True})
    except Problem as exc:
        return error(exc)


@router.post("/api/settings/agent-token")
async def issue_token(request: Request):
    owner = account(request)["id"]
    try:
        await json_body(request, 512)
        return result(await run_in_threadpool(store.issue_token, owner, Fernet(KEY_PATH.read_bytes())))
    except Problem as exc:
        return error(exc)


@router.get("/api/settings/agent-token")
def read_token(request: Request):
    record = store.stored_token(account(request)["id"])
    if record is None:
        return result({"token": None, "created": None})
    token = None
    if record["ciphertext"] is not None:
        try:
            value = Fernet(KEY_PATH.read_bytes()).decrypt(record["ciphertext"]).decode("ascii")
        except (InvalidToken, UnicodeError):
            return error(Problem("已保存的令牌无法读取。请更换令牌。", 409))
        if compare_digest(token_hash(value), record["digest"]):
            token = value
    return result({"token": token, "created": record["created"]})


@router.delete("/api/settings/agent-token")
async def revoke_token(request: Request):
    owner = account(request)["id"]
    try:
        await json_body(request, 512)
        await run_in_threadpool(store.revoke_token, owner)
        return result({"tokenCreated": None})
    except Problem as exc:
        return error(exc)


@router.post("/api/ai")
async def ask(request: Request):
    owner = account(request)["id"]
    try:
        data = await json_body(request, 90_000)
        group_id = string(data.get("groupId"), "题组", 80)
        lesson_id = string(data.get("lessonId", ""), "知识页", 80, True)
        question_id = string(data.get("questionId", ""), "题目", 80, bool(lesson_id))
        messages = data.get("messages")
        if not isinstance(messages, list) or not 1 <= len(messages) <= 9 or len(messages) % 2 != 1:
            raise Problem("提问格式无效。")
        turns = []
        for index, message in enumerate(messages):
            role = "assistant" if index % 2 else "user"
            if not isinstance(message, dict) or message.get("role") != role:
                raise Problem("提问格式无效。")
            turns.append({"role": role, "content": string(message.get("content"), "消息",
                                                          4000 if role == "assistant" else 2000)})
        settings = configured_ai(owner)
        if lesson_id:
            lesson = await run_in_threadpool(store.lesson, owner, group_id, lesson_id, question_id)
            context, reviewed = practice_lessons.ai_context(lesson), False
        else:
            context, reviewed = await run_in_threadpool(store.ai_context, owner, group_id, question_id)
        await run_in_threadpool(store.consume_ai_quota, owner)
        answer = await run_in_threadpool(practice_ai.ask, Fernet(KEY_PATH.read_bytes()), settings,
                                         context, reviewed, turns)
        return result({"reply": answer})
    except Problem as exc:
        return error(exc)


@router.get("/api/agent/groups")
def agent_list(request: Request):
    return result({"groups": store.groups(agent(request), include_archived=True, include_demo=False)})


@router.post("/api/agent/groups")
async def agent_create(request: Request):
    owner = agent(request)
    try:
        data = await json_body(request, browser=False)
        return result(await run_in_threadpool(store.create, owner, data))
    except Problem as exc:
        return error(exc)


@router.patch("/api/agent/groups/{group_id}")
async def agent_update(group_id: str, request: Request):
    owner = agent(request)
    try:
        data = await json_body(request, browser=False)
        return result(await run_in_threadpool(store.change, owner, group_id, data))
    except Problem as exc:
        return error(exc)


@router.get("/api/agent/groups/{group_id}/questions")
def agent_questions(group_id: str, request: Request):
    owner = agent(request)
    try:
        details = store.practice(owner, group_id)
        if details["group"]["demo"]:
            raise Problem("找不到个人题组。", 404)
        return result({"group": details["group"], "questions": details["questions"]})
    except Problem as exc:
        return error(exc)


@router.post("/api/agent/groups/{group_id}/questions")
async def agent_add(group_id: str, request: Request):
    owner = agent(request)
    try:
        data = await json_body(request, 1_400_000, browser=False)
        return result(await run_in_threadpool(store.add, owner, group_id, data.get("questions"), data.get("lessons")))
    except Problem as exc:
        return error(exc)


@router.get("/api/agent/stats")
def agent_stats(request: Request):
    return result(store.stats(agent(request)))
