"""共享门禁的读写入口。

抽出来单独一个模块，避免 app.py 与各工具路由互相 import 成环。

两件事分开看：
- **身份**：平台只认 `dayc_user`（v2，带 uid）。v1 的 `dayc_session` 留着是给
  sudi / course / donelist 这些还没升级的子站用的，本平台不再把它当身份——
  否则任何人只要知道共享口令，就等于拿到了 owner 的一切。
- **权限**：本模块只管「你是谁」和「你能不能进这个工具」，「这个箱你能不能删」
  属于 drop.py 的箱级判定，别混进来。
"""

from __future__ import annotations

import os
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

import users

SECRET = os.environ.get("DAYC_AUTH_SECRET", "")


_UNSET = object()


def current_user(request: Request) -> dict | None:
    """从 cookie 还原当前用户；未登录 / 已禁用 / 令牌被顶掉都返回 None。
    同一请求内缓存结果，避免中间件与路由重复验签和查库。
    """
    cached = getattr(request.state, "_dayc_user", _UNSET)
    if cached is not _UNSET:
        return cached
    info = users.check_session(request.cookies.get(users.COOKIE_USER), SECRET)
    if not info:
        request.state._dayc_user = None
        return None
    if info.get("key_session"):
        # 临时密钥换来的会话没有 users 行，按「只带 scope 的访客」处理
        user = {
            "id": info["uid"],
            "name": "临时密钥",
            "nickname": "临时密钥",
            "role": users.ROLE_MEMBER,
            "status": users.STATUS_ACTIVE,
            "scope": info["scope"],
            # 密钥换来的会话没有私人空间，只能用别人共享给他的箱子
            "tier": users.TIER_GUEST,
            "keySession": True,
        }
        request.state._dayc_user = user
        return user
    user = dict(info["user"])
    user["scope"] = info["scope"]
    user["keySession"] = False
    request.state._dayc_user = user
    return user


def is_logged_in(request: Request) -> bool:
    return current_user(request) is not None


def is_owner(user: dict | None) -> bool:
    return bool(user) and user.get("role") == users.ROLE_OWNER


def is_admin(user: dict | None) -> bool:
    return bool(user) and user.get("role") in (users.ROLE_OWNER, users.ROLE_ADMIN)


def can_use(user: dict | None, tool: str) -> bool:
    if not user:
        return False
    if user.get("role") in (users.ROLE_OWNER, users.ROLE_ADMIN):
        return True
    return users.scope_allows(user.get("scope") or [], tool)


def page_gate(request: Request, target: str) -> RedirectResponse | None:
    """页面：没登录就带去登录页，登录后原路返回。"""
    if is_logged_in(request):
        return None
    return RedirectResponse(f"/login?target={quote(target)}", status_code=303)


def page_gate_tool(request: Request, target: str, tool: str) -> RedirectResponse | None:
    """登录了但没这个工具的权限：回首页，别在工具页里给一堆 403。"""
    redirect = page_gate(request, target)
    if redirect:
        return redirect
    if not can_use(current_user(request), tool):
        return RedirectResponse("/?denied=" + quote(tool), status_code=303)
    return None


def api_gate(request: Request) -> None:
    """只验「登录了没有」。需要身份的接口请用 api_user。"""
    if current_user(request) is None:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")


def api_user(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    return user


def api_user_tool(request: Request, tool: str) -> dict:
    user = api_user(request)
    if not can_use(user, tool):
        raise HTTPException(status_code=403, detail="这个工具没有对你开放")
    return user


def api_admin(request: Request) -> dict:
    user = api_user(request)
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="只有管理员能进这里")
    return user
