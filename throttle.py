"""登录与中转站共用的失败限流。

两边验的是同一个口令，所以必须共用同一份计数——各记一份等于把可尝试次数翻倍。
进程内存态，重启清零；单进程 uvicorn 够用。
"""

from __future__ import annotations

import time

from fastapi import HTTPException

_attempts: dict[str, list[float]] = {}

WINDOW = 60.0
MAX_PER_IP = 12
LOCK_SECONDS = 600
MAX_FAILS = 5


def check(ip: str) -> None:
    """请求进来先过一遍：窗口内请求过多或失败过多都拒掉。"""
    now = time.time()
    stamps = [t for t in _attempts.get(ip, []) if now - t < WINDOW]
    _attempts[ip] = stamps
    if len(stamps) >= MAX_PER_IP:
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    if len([t for t in stamps if now - t < LOCK_SECONDS]) >= MAX_FAILS:
        raise HTTPException(status_code=429, detail="尝试次数过多，请 10 分钟后再试")


def fail(ip: str) -> None:
    _attempts.setdefault(ip, []).append(time.time())


def reset(ip: str) -> None:
    _attempts.pop(ip, None)


def forget_all() -> None:
    """测试用：清空所有计数。"""
    _attempts.clear()
