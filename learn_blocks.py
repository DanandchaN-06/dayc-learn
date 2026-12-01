"""笔记块（blocks）→ Markdown。

块编辑器把一条便签存成块数组（JSON），但搜索、摘要、AI 排版都还需要一份纯文本，
所以：**块是权威数据，Markdown 是从它派生出来的视图**。这里只做这一个方向——
反方向（Markdown → 块）只在前端需要：老便签没有 blocks 时由浏览器解析，不必在后端重复实现。

为什么不在后端也做 Markdown → 块：两条解析链迟早会走偏，而 blocks 一旦写入就是权威，
只有「没有 blocks 的历史便签」才需要反解析，那种场合只发生一次，交给浏览器就够。
"""

from __future__ import annotations

import json
import re
from typing import Any

# 单条便签的块数上限：畸形数据（比如前端把整篇 HTML 塞进来）不该把渲染拖死
MAX_BLOCKS = 3000

# 标色、下划线是块编辑器独有的富文本，Markdown 没有对应语法。
# 派生 Markdown 时只留文字：搜索和 AI 该看到一句干净的话，不该冒出标签。
_RICH_TAG_RE = re.compile(
    r'(?P<literal>\x60[^\x60\n]+\x60|\$(?!\$)[^$\n]+\$|\\\([^\n]+?\\\))'
    r'|<span data-hl="[a-z]+">|</span>|</?u>|</?(?P<tag>strong|em|s)>'
)
_INLINE_MARKERS = {"strong": "**", "em": "*", "s": "~~"}

# 列表类块：相邻两条之间不空行，否则 Markdown 会把一个列表拆成好几个
_LIST_TYPES = {"bullet", "num", "todo", "toggleItem"}

_HEADING_PREFIX = {"h1": "# ", "h2": "## ", "h3": "### "}
_MEDIA_REL = re.compile(r"[A-Za-z0-9_-]{1,64}/[A-Za-z0-9_.-]{1,96}")


class BlockError(ValueError):
    """块数据无法解析。调用方应转成 400，而不是悄悄丢掉用户的内容。"""


def strip_rich_tags(text: str) -> str:
    """去掉只存在于编辑器里的富文本标签，留下纯文字。"""
    return _RICH_TAG_RE.sub(lambda match: match["literal"] or _INLINE_MARKERS.get(match["tag"], ""), str(text or ""))


def parse_blocks(raw: Any) -> list[dict[str, Any]]:
    """把前端传来的 blocks 解析成列表；空串表示「没有块」。"""
    if raw is None:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        try:
            items = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise BlockError("笔记结构无法解析，请刷新页面后重试。") from exc
    if not isinstance(items, list):
        raise BlockError("笔记结构格式不对，请刷新页面后重试。")
    if len(items) > MAX_BLOCKS:
        raise BlockError("这条笔记的块太多了，请拆成几条。")
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        out.append(it)
    return out


def _indent(block: dict[str, Any]) -> str:
    try:
        level = int(block.get("ind") or 0)
    except (TypeError, ValueError):
        level = 0
    return "  " * max(0, min(level, 6))


def _text(block: dict[str, Any]) -> str:
    text = str(block.get("x") or "")
    return text if block.get("t") in ("code", "math", "html") else strip_rich_tags(text)


def _one_line(prefix: str, block: dict[str, Any]) -> str:
    """引用块里的换行也要带 `> `，否则第二行会掉出引用。"""
    body = _text(block)
    if not body:
        return prefix.rstrip()
    lines = body.split("\n")
    if prefix.strip() == ">":
        return "\n".join(f"> {ln}" if ln else ">" for ln in lines)
    return "\n".join(prefix + ln for ln in lines)


def block_to_markdown(block: dict[str, Any]) -> str:
    t = str(block.get("t") or "p")
    ind = _indent(block)
    text = _text(block)
    if t in _HEADING_PREFIX:
        return (_HEADING_PREFIX[t] + text).rstrip() if text else ""
    if t == "bullet":
        return f"{ind}- {text}".rstrip() if text else ""
    if t == "num":
        return f"{ind}1. {text}".rstrip() if text else ""
    if t == "todo":
        mark = "x" if block.get("on") else " "
        return f"{ind}- [{mark}] {text}".rstrip() if text else ""
    if t == "quote":
        return _one_line("> ", block)
    if t == "callout":
        return "> [!NOTE]\n" + _one_line("> ", block) if text else ""
    if t == "table":
        cells = block.get("cells")
        if not isinstance(cells, list):
            return ""
        rows = [row[:10] for row in cells[:40] if isinstance(row, list)]
        width = max((len(row) for row in rows), default=0)
        if not width:
            return ""
        def line(row: list) -> str:
            values = [str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ") for value in row]
            return "| " + " | ".join(values + [""] * (width - len(values))) + " |"
        return "\n".join([line(rows[0]), line(["---"] * width), *(line(row) for row in rows[1:])])
    if t in ("image", "audio"):
        rel = block.get("fileRel")
        if not isinstance(rel, str) or not _MEDIA_REL.fullmatch(rel):
            return ""
        label = re.sub(r"[\[\]\r\n]", "", text).strip() or ("图片" if t == "image" else "音频")
        return ("!" if t == "image" else "") + f"[{label}](/learn/api/files/{rel})"
    if t == "html":
        fence = "`" * max(3, max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
        return f"{fence}html\n{text}\n{fence}" if text else ""
    if t == "code":
        lang = str(block.get("lang") or "").strip()[:20]
        return f"```{lang}\n{text}\n```" if text else ""
    if t == "math":
        return f"$$\n{text}\n$$" if text else ""
    if t == "divider":
        return "---"
    # 折叠标题在 Markdown 里就是标题（折叠状态属于编辑器状态，不进正文）
    if t == "toggle":
        try:
            lvl = max(1, min(int(block.get("lvl") or 3), 3))
        except (TypeError, ValueError):
            lvl = 3
        return (("#" * lvl) + " " + text).rstrip() if text else ""
    if t == "toggleItem":
        return f"{ind}- {text}".rstrip() if text else ""
    return text


def blocks_to_markdown(raw: Any) -> str:
    """块数组 → Markdown。空块直接丢掉（它们只是编辑器里的视觉间距）。"""
    blocks = parse_blocks(raw)
    chunks: list[str] = []
    prev_type = ""
    for block in blocks:
        md = block_to_markdown(block)
        if not md.strip():
            continue
        t = str(block.get("t") or "p")
        # 列表项紧挨着写，其它块之间空一行：这样 AI 读到的层次是清楚的
        if chunks and not (t in _LIST_TYPES and prev_type in _LIST_TYPES):
            chunks.append("")
        chunks.append(md)
        prev_type = t
    return "\n".join(chunks).strip()


def looks_empty(raw: Any) -> bool:
    """块数组里有没有实打实的内容（全是空段落就算空）。"""
    try:
        blocks = parse_blocks(raw)
    except BlockError:
        return False
    return not any(block_to_markdown(b).strip() for b in blocks)


def has_comments(raw: Any) -> bool:
    for block in parse_blocks(raw):
        comments = block.get("comments")
        if isinstance(comments, list) and any(
            isinstance(comment, dict) and isinstance(comment.get("text"), str) and comment["text"].strip()
            for comment in comments
        ):
            return True
    return False
