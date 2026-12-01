"""Shared learning scope and source evidence for the teaching pipeline."""

import re
import unicodedata
from typing import Any


SCOPE_LABELS = {
    "material": "材料内",
    "prerequisite": "前置补充",
    "extension": "选学拓展",
    "unverified": "范围待核对",
    "general": "通用讲解",
    "exercise": "题内推导",
}
_KINDS = {label: key for key, label in SCOPE_LABELS.items() if key != "exercise"}
_MARK = re.compile(r"^(?:\*\*)?【范围[：:]\s*([^｜|】]+)(?:[｜|]([^｜|】]+)[｜|]([^】]+))?】(?:\*\*)?\s*")
_CITATION = re.compile(r"【出处：[^】]+】")


def resolve_scope(saved: dict | None) -> dict[str, str]:
    saved = saved or {}
    role, policy = saved.get("materialRole"), saved.get("policy")
    return {"materialRole": role if role in ("boundary", "reference") else "unconfirmed",
            "policy": policy if policy in ("prerequisite", "extend") else "material"}


def scope_rule(task: dict, chunks: list[dict], *, once: bool = False, structured: bool = False) -> str:
    if not chunks and not task.get("materials"):
        return ""
    scope = resolve_scope(task.get("learningScope"))
    role = {"boundary": "用户确定它们是本次学习范围", "reference": "用户将它们作为参考",
            "unconfirmed": "材料是否齐全尚未确认"}[scope["materialRole"]]
    policy = "extend" if once else scope["policy"]
    allowed = {
        "material": "正文仅讲材料支持的概念与深度。需要引入新定义、定理、方法时，止于说明材料未覆盖。",
        "prerequisite": "可以补理解当前内容必须用的最短前置解释，单独标为前置补充。其他拓展只提示可选，不展开。",
        "extend": "允许展开前置补充与明确相关的选学拓展，各自分块并标注，确保核心内容可单独阅读。",
    }
    marker_rule = (
        "正文每个同类段落组在首段开头写范围标记，类别或依据改变时另起段落并重新标记。"
        "格式为【范围：材料内｜片段ID｜资料中的逐字短句】、【范围：前置补充】、"
        "【范围：选学拓展】或【范围：范围待核对】。"
    )
    return (
        f"\n本次范围：{role}。{allowed[policy]}"
        "资料只提到名称或定义时，不把后续计算方法、性质或证明当成资料覆盖。"
        "补写材料内公式的普通代数步骤、白话解释和同方法的自编练习仍属材料内。"
        "对话、历史讲解、其他段落的引用以及模型常识都不能当作课件证据。不要猜考试要求。"
        f"{'' if structured else marker_rule}"
        "材料内短句须具体支撑该段主张，不能只引用相邻概念或页标题。"
        "资料未覆盖、读取不足或页间说法冲突时，简述已确认部分，并标范围待核对。"
        "本轮没有定位到的内容，只能说明当前片段未找到依据，不能据此断言整份材料没有讲。\n"
    )


def source_evidence(chunks: dict[str, dict], source_id: Any, quote: Any) -> dict | None:
    chunk = chunks.get(str(source_id or "").strip())
    quoted = str(quote or "").strip()
    if not chunk or not 3 <= len(quoted) <= 250:
        return None
    normalized = "".join(unicodedata.normalize("NFKC", quoted).split())
    if len(normalized) < 3:
        return None
    for field in ("text_content", "vision_digest"):
        original = unicodedata.normalize("NFKC", str(chunk.get(field) or ""))
        if normalized in "".join(original.split()):
            return {"chunkId": chunk["id"], "label": chunk["label"], "quote": quoted}
    return None


def permits(kind: str, task: dict, *, once: bool = False) -> bool:
    policy = "extend" if once else resolve_scope(task.get("learningScope"))["policy"]
    return (kind != "extension" or policy == "extend") and (kind != "prerequisite" or policy != "material")


def annotate_blocks(blocks: list[dict], task: dict, chunks: list[dict], *, once: bool = False,
                    general: bool = False) -> list[dict]:
    if not chunks and not task.get("materials"):
        return [{**block, "scopeKind": "general"} for block in blocks] if general else blocks
    sources = {c["id"]: c for c in chunks}
    kind, evidence = "unverified", None
    result = []
    for block in blocks:
        text = block["text"]
        marker = _MARK.match(text)
        if marker:
            kind = _KINDS.get(marker[1].strip(), "unverified")
            evidence = source_evidence(sources, marker[2], marker[3]) if kind == "material" else None
            if kind == "general" or (kind == "material" and not evidence):
                kind = "unverified"
            text = text[marker.end():]
        text = _CITATION.sub("", text).strip()
        if not text or not permits(kind, task, once=once):
            continue
        refs = [evidence] if evidence else []
        result.append({**block, "text": text, "scopeKind": kind, "sourceRefs": refs,
                       "citations": [ref["label"] for ref in refs]})
    if not result and blocks:
        result.append({"id": blocks[0]["id"], "text": "当前资料未能支持这部分讲解，可以补充对应资料或单独查看选学内容。",
                       "scopeKind": "unverified", "sourceRefs": [], "citations": []})
    return result


def classify_parts(parts: Any, task: dict, chunks: list[dict], split, *, prefix: str,
                   once: bool = False, allow_exercise: bool = False,
                   evidence_index: dict[str, dict] | None = None) -> list[dict]:
    if not isinstance(parts, list):
        return []
    sources = {c["id"]: c for c in chunks}
    result = []
    for idx, part in enumerate(parts[:30], start=1):
        if not isinstance(part, dict):
            continue
        content = str(part.get("text") or "").strip()
        if not content:
            continue
        kind = part.get("scopeKind")
        if kind not in ("material", "prerequisite", "extension", "unverified") and not (
            allow_exercise and kind == "exercise"
        ):
            kind = "unverified"
        evidence = None
        if kind == "material":
            anchor = (evidence_index or {}).get(str(part.get("sourceAnchor") or "").strip())
            if anchor:
                evidence = source_evidence(sources, anchor["chunkId"], anchor["quote"])
            if not evidence:
                evidence = source_evidence(sources, part.get("sourceChunkId"), part.get("sourceQuote"))
        if kind == "material" and not evidence:
            kind = "unverified"
        if not permits(kind, task, once=once):
            continue
        for block in split(_CITATION.sub("", content), prefix=f"{prefix}_{idx}"):
            result.append({**block, "scopeKind": kind, "sourceRefs": [evidence] if evidence else [],
                           "citations": [evidence["label"]] if evidence else []})
    return result


def parts_format(*, allow_exercise: bool = False) -> str:
    kinds = "material、prerequisite、extension、unverified 或 exercise" if allow_exercise else (
        "material、prerequisite、extension 或 unverified"
    )
    boundary = "需要引入未获允许的新方法时，只说明边界。" if allow_exercise else (
        "材料只提到定义时，只写定义。确需标材料未覆盖时，只说到边界，省略具体推导、公式和方法。"
    )
    return (
        '每个内容组写成对象 {"text":"同一范围内的 Markdown 正文，可含多个段落",'
        f'"scopeKind":"{kinds}",'
        '"sourceAnchor":"有证据编号时抄编号，其余留空",'
        '"sourceChunkId":"材料内时填实际片段ID，其余留空",'
        '"sourceQuote":"资料中逐字出现且直接支持该组说法的短句，其他类别留空"}。'
        + boundary
    )


PARTS_FORMAT = parts_format()


def scoped_text(block: dict, *, legacy: bool = False) -> str:
    kind = block.get("scopeKind") or ("unverified" if legacy else "")
    text = block.get("text") or ""
    if not kind or not text:
        return text
    labels = [ref["label"] for ref in block.get("sourceRefs") or []]
    label = SCOPE_LABELS.get(kind, SCOPE_LABELS["unverified"])
    return f"**【{' · '.join([label, *labels])}】**\n\n{text}"


def verified_progress(callback, scoped: bool):
    if not scoped or not callback:
        return callback

    def report(event):
        callback({**event, "preview": ""})

    return report
