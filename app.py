"""Standalone entry point for 精通 and its exercise notebook integration."""

import html
import os
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import gate
import learn
import learn_notes
import practice_routes
import throttle
import users
import webassets

WEB = Path(__file__).resolve().parent / "web"
COOKIE_SECURE = os.environ.get("DAYC_COOKIE_SECURE", "1") != "0"
NO_STORE = {"Cache-Control": "no-store"}
PUBLIC_ENTRIES = (
    "/learn/api/handoff",
    "/practice/assets",
    "/practice/skill/SKILL.md",
    "/practice/api/agent",
)


def under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def safe_next(target: str) -> str:
    decoded = unquote(target)
    if not target.startswith("/") or decoded.startswith("//") or "\\" in decoded or any(ord(char) < 32 for char in decoded):
        return "/learn/"
    parsed = urlsplit(decoded)
    if parsed.netloc or not any(under(parsed.path, scope) for scope in ("/learn", "/practice")):
        return "/learn/"
    return target


@asynccontextmanager
async def lifespan(app: FastAPI):
    password = os.environ.get("DAYC_PASSWORD", "")
    if len(gate.SECRET) < 32 or not 12 <= len(password) <= 200 or password != password.strip():
        raise RuntimeError("Set DAYC_AUTH_SECRET (32+ characters) and DAYC_PASSWORD (12–200 characters).")
    users.init()
    users.ensure_owner(password)
    learn.init()
    practice_routes.init()
    yield


app = FastAPI(title="精通", lifespan=lifespan)
app.include_router(learn.router)
app.include_router(learn_notes.router)
app.include_router(practice_routes.router)
app.mount("/hub/static", StaticFiles(directory=WEB / "static"), name="static")


@app.middleware("http")
async def tool_scope_guard(request: Request, call_next):
    path = request.url.path
    if not any(under(path, prefix) for prefix in PUBLIC_ENTRIES):
        for tool in ("learn", "practice"):
            if under(path, "/" + tool):
                user = gate.current_user(request)
                if user and not gate.can_use(user, tool):
                    if "/api/" in path:
                        return JSONResponse({"detail": "这个工具没有对你开放"}, status_code=403)
                    return RedirectResponse("/?denied=" + tool, status_code=303)
                break
    return await call_next(request)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    redirect = gate.page_gate(request, "/learn/")
    if redirect:
        return redirect
    user = gate.current_user(request)
    page = (WEB / "index.html").read_text(encoding="utf-8")
    learn_links = ""
    practice_link = ""
    if not user.get("keySession"):
        if gate.can_use(user, "learn"):
            learn_links = '<li><a href="/learn/">精通</a></li><li><a href="/learn/notes">笔记库</a></li>'
        if gate.can_use(user, "practice"):
            practice_link = '<li><a href="/practice/">练习簿</a></li>'
    page = page.replace("<!--LEARN_LINKS-->", learn_links).replace("<!--PRACTICE_LINK-->", practice_link)
    return HTMLResponse(webassets.stamp(page), headers=NO_STORE)


@app.get("/login", response_class=HTMLResponse)
def login_page(target: str = ""):
    page = (WEB / "login.html").read_text(encoding="utf-8")
    return HTMLResponse(page.replace("<!--NEXT-->", html.escape(safe_next(target), quote=True), 1), headers=NO_STORE)


class LoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=40)
    next: str = Field(default="", max_length=4000)


@app.post("/auth/login")
def login(body: LoginBody, request: Request):
    ip = request.client.host if request.client else "?"
    throttle.check(ip)
    if name := body.name.strip():
        row = users.by_name(name)
    else:
        with closing(users.db()) as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE role = ? ORDER BY created LIMIT 1", (users.ROLE_OWNER,)
            ).fetchone()

    if not row or row["status"] != users.STATUS_ACTIVE or not users.check_password(body.password, row["pwd"]):
        throttle.fail(ip)
        raise HTTPException(status_code=403, detail="用户名或密码不对")

    throttle.reset(ip)
    user = users.row_to_user(row)
    users.touch(row["id"])
    users.audit(row["id"], "login", detail="网页登录", ip=ip)
    privileged = row["role"] in (users.ROLE_OWNER, users.ROLE_ADMIN)
    scope = "*" if privileged else (user["scope"] or "drop")
    token, max_age = users.make_token(gate.SECRET, row["id"], scope=scope, ver=row["ver"])
    response = JSONResponse({"ok": True, "next": safe_next(body.next), "user": user}, headers=NO_STORE)
    response.set_cookie(users.COOKIE_USER, token, max_age=max_age, httponly=True, samesite="lax", secure=COOKIE_SECURE)
    return response


@app.get("/auth/me")
def me(request: Request):
    user = gate.current_user(request)
    return JSONResponse({"authenticated": user is not None, "user": user}, headers=NO_STORE)


@app.post("/auth/logout")
def logout():
    response = RedirectResponse("/login", status_code=303, headers=NO_STORE)
    response.delete_cookie(users.COOKIE_USER, httponly=True, samesite="lax", secure=COOKIE_SECURE)
    return response


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(WEB / "static" / "sw.js", media_type="text/javascript", headers=NO_STORE)
