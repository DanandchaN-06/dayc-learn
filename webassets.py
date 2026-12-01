"""给静态资源加版本参数。

浏览器对 CSS/JS 的缓存很顽固，改了样式却还看到旧样子，是最容易产生误解的一类问题。
这里按文件 mtime 生成 ?v=，配合页面本身的 no-store，改完立刻生效，不用教用户强制刷新。
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).parent / "web" / "static"

# 只匹配 /hub/static/<name>，name 里不允许出现 ? 或引号，避免重复加参数
PATTERN = re.compile(r"/hub/static/([A-Za-z0-9._/-]+)")


def _version(name: str) -> str:
    try:
        return str(int((STATIC / name).stat().st_mtime))
    except OSError:
        return "0"


def _inject_theme(html: str) -> str:
    """为所有页面统一注入多主题样式、脚本与 PWA manifest（幂等）。"""
    if "</head>" not in html:
        return html
    snippets: list[str] = []
    if "app.webmanifest" not in html:
        snippets.append('<link rel="manifest" href="/hub/static/app.webmanifest">')
    if "/hub/static/theme.css" not in html:
        snippets.append('<link rel="stylesheet" href="/hub/static/theme.css">')
    if "/hub/static/theme.js" not in html:
        snippets.append('<script src="/hub/static/theme.js"></script>')
    if not snippets:
        return html
    return html.replace("</head>", "\n".join(snippets) + "\n</head>", 1)


def stamp(html: str) -> str:
    html = _inject_theme(html)
    return PATTERN.sub(lambda m: f"/hub/static/{m.group(1)}?v={_version(m.group(1))}", html)
