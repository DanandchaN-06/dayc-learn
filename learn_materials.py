"""精通（/learn/）资料管理与检索层：
- 多格式入库（Markdown / 纯文本 / PDF 页切片 / 课件与草稿图片）；
- 按 owner 子目录隔离存储原文件，防目录穿越；
- CJK 二元组 + 关键词相关性打分检索（控制单轮 Prompt 长度）；
- 按需视觉转述缓存（vision_digest）读写，确保同一张课件图/扫描页只调一次视觉模型。
"""

from __future__ import annotations

import base64
import os
import re
import secrets
import time
import zlib
from contextlib import closing
from itertools import groupby
from pathlib import Path
from threading import Lock
from typing import Any, Iterator

try:
    import pymupdf
except ImportError:
    pymupdf = None

import learn_store as store
from learn_store import LearnError

FILES_DIR = store.DATA / "learn_files"

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 150
MAX_IMAGE_BYTES = 6 * 1024 * 1024
MAX_NOTE_AUDIO_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
_pdf_render_lock = Lock()

IMAGE_EXT_BY_MIME = {
    "image/webp": ".webp",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
}
MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".gif": "image/gif",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".md": "text/plain",
    ".txt": "text/plain",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
}

DATA_URL_RE = re.compile(r"^data:(image/(?:webp|png|jpeg|jpg|gif));base64,([A-Za-z0-9+/=\s]+)$", re.ASCII)
SAFE_OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SAFE_REL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,96}$")


def _files_root() -> Path:
    # 跟随 store.DATA 动态变化（便于单元测试临时目录隔离）
    root = store.DATA / "learn_files"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _detect_image_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def save_owner_blob(owner: str, raw: bytes, ext: str, *, max_bytes: int) -> str:
    if not SAFE_OWNER_RE.fullmatch(owner) or owner in (".", ".."):
        raise LearnError("非法的用户目录标识。", 400)
    if not raw:
        raise LearnError("上传的文件内容为空。")
    if len(raw) > max_bytes:
        raise LearnError(f"文件大小超过上限（最大 {max_bytes // (1024 * 1024)} MB）。", 413)
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    if clean_ext not in MIME_BY_EXT:
        raise LearnError("不支持的文件类型。")
    sub = _files_root() / owner
    sub.mkdir(parents=True, exist_ok=True)
    fname = f"{int(time.time())}_{secrets.token_hex(6)}{clean_ext}"
    target = sub / fname
    target.write_bytes(raw)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return f"{owner}/{fname}"


def save_data_url_image(owner: str, data_url: str) -> tuple[str, str, bytes]:
    """解析前端压缩后的 data:image/...;base64,... 并按 owner 存储，返回 (rel_path, mime, bytes)。"""
    m = DATA_URL_RE.match(data_url.strip())
    if not m:
        raise LearnError("图片格式无效，请上传 PNG / JPG / WebP 图片。")
    try:
        raw = base64.b64decode(m.group(2), validate=False)
    except Exception:
        raise LearnError("图片 Base64 解码失败。") from None
    real_mime = _detect_image_mime(raw)
    if not real_mime:
        raise LearnError("图片文件头校验未通过，请换一张有效的截图或照片。")
    ext = IMAGE_EXT_BY_MIME[real_mime]
    rel = save_owner_blob(owner, raw, ext, max_bytes=MAX_IMAGE_BYTES)
    return rel, real_mime, raw


def save_note_media(owner: str, raw: bytes, kind: str) -> str:
    if kind == "image":
        mime = _detect_image_mime(raw)
        if not mime:
            raise LearnError("请选择 PNG、JPG、WebP 或 GIF 图片。", 415)
        return save_owner_blob(owner, raw, IMAGE_EXT_BY_MIME[mime], max_bytes=MAX_IMAGE_BYTES)
    if len(raw) >= 12 and raw.startswith(b"RIFF") and raw[8:12] == b"WAVE":
        ext = ".wav"
    elif raw.startswith(b"OggS") and any(codec in raw[:256] for codec in (b"OpusHead", b"\x01vorbis")):
        ext = ".ogg"
    elif raw.startswith(b"\x1a\x45\xdf\xa3") and any(codec in raw[:4096] for codec in (b"A_OPUS", b"A_VORBIS")):
        ext = ".webm"
    elif raw[4:8] == b"ftyp" and b"mp4a" in raw:
        ext = ".m4a"
    elif raw.startswith(b"ID3") or (len(raw) > 4 and raw[0] == 0xFF and raw[1] & 0xE0 == 0xE0 and raw[1] & 0x06):
        ext = ".mp3"
    else:
        raise LearnError("请选择 MP3、M4A、WAV、OGG 或 WebM 音频。", 415)
    return save_owner_blob(owner, raw, ext, max_bytes=MAX_NOTE_AUDIO_BYTES)


def resolve_owner_file(owner: str, rel_path: str) -> tuple[Path, str]:
    """严格校验 rel_path 首段必须等于当前登录 owner，阻止跨用户文件读取与目录穿越。"""
    clean = rel_path.strip().lstrip("/")
    if not SAFE_REL_RE.fullmatch(clean):
        raise LearnError("非法的文件路径。", 404)
    file_owner, _, fname = clean.partition("/")
    if file_owner != owner:
        raise LearnError("无权访问他人的学习附件。", 403)
    root = _files_root().resolve()
    full = (root / file_owner / fname).resolve()
    if root not in full.parents or not full.is_file():
        raise LearnError("找不到该附件文件。", 404)
    mime = MIME_BY_EXT.get(full.suffix.lower(), "application/octet-stream")
    return full, mime


def read_image_as_data_url(owner: str, rel_path: str) -> str | None:
    try:
        full, mime = resolve_owner_file(owner, rel_path)
        b64 = base64.b64encode(full.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except LearnError:
        return None


# --------------------------------------------------------------------------
# 文本切块与纯 Python 轻量 PDF 兜底提取
# --------------------------------------------------------------------------
HEADING_RE = re.compile(r"(?m)^(#{1,4}\s+.+|第[一二三四五六七八九十百0-9]+[章节篇部分条]\s*.+)$")


def split_text_chunks(title: str, text: str, max_chars: int = 1200) -> list[dict[str, Any]]:
    clean = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not clean:
        return []

    # 优先按 Markdown 标题或中文「第X章/节」切分，保留自然结构
    positions = [m.start() for m in HEADING_RE.finditer(clean)]
    raw_sections: list[tuple[str, str]] = []
    if positions:
        if positions[0] > 0:
            lead = clean[: positions[0]].strip()
            if lead:
                raw_sections.append(("导言", lead))
        for i, start in enumerate(positions):
            end = positions[i + 1] if i + 1 < len(positions) else len(clean)
            block = clean[start:end].strip()
            first_line = block.split("\n", 1)[0].lstrip("#").strip()[:28]
            raw_sections.append((first_line or f"第 {len(raw_sections) + 1} 段", block))
    else:
        raw_sections.append(("", clean))

    chunks: list[dict[str, Any]] = []
    seq = 1
    for sec_title, body in raw_sections:
        if len(body) <= max_chars:
            label = f"{title} · {sec_title}" if sec_title else (title if len(raw_sections) == 1 else f"{title} #{seq}")
            chunks.append({"seq": seq, "label": label[:80], "text": body, "hasVisual": False})
            seq += 1
            continue
        # 超长段落按双换行拼装到 max_chars
        paras = [p.strip() for p in re.split(r"\n{2,}", body) if p.strip()]
        buf = ""
        part = 1
        for p in paras:
            if len(buf) + len(p) + 2 <= max_chars:
                buf = f"{buf}\n\n{p}" if buf else p
            else:
                if buf:
                    suffix = f" · {sec_title}({part})" if sec_title else f" #{seq}"
                    chunks.append({"seq": seq, "label": f"{title}{suffix}"[:80], "text": buf, "hasVisual": False})
                    seq += 1
                    part += 1
                while len(p) > max_chars:
                    suffix = f" · {sec_title}({part})" if sec_title else f" #{seq}"
                    chunks.append({"seq": seq, "label": f"{title}{suffix}"[:80], "text": p[:max_chars], "hasVisual": False})
                    p = p[max_chars:]
                    seq += 1
                    part += 1
                buf = p
        if buf:
            suffix = f" · {sec_title}({part})" if (sec_title and part > 1) else (f" · {sec_title}" if sec_title else f" #{seq}")
            chunks.append({"seq": seq, "label": f"{title}{suffix}"[:80], "text": buf, "hasVisual": False})
            seq += 1
    return chunks


def fallback_pdf_sniff(raw_pdf: bytes, title: str) -> list[dict[str, Any]]:
    """当 API 调用方未经过前端 PDF.js 预抽页直接传 PDF 时的纯标准库轻量兜底。"""
    page_matches = list(re.finditer(rb"/Type\s*/Page\b", raw_pdf))
    est_pages = max(1, len(page_matches))
    extracted_streams: list[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw_pdf, re.DOTALL):
        data = m.group(1)
        with_decomp = data
        try:
            with_decomp = zlib.decompress(data)
        except Exception:
            pass
        # 提取括号内可见 ASCII/Latin 文本片段作为轻量索引线索
        literals = re.findall(rb"\(([^()]{2,200})\)", with_decomp)
        if literals:
            joined = " ".join(
                seg.decode("utf-8", errors="ignore").strip() for seg in literals
            ).strip()
            if len(joined) >= 6:
                extracted_streams.append(joined)
        if len(extracted_streams) >= est_pages * 2:
            break

    if not extracted_streams:
        return [
            {
                "seq": p,
                "label": f"{title} P.{p}",
                "text": "（此页为含图/扫描或内嵌字库 PDF 页，可在精通页面打开时按需提取原页文本与图示）",
                "hasVisual": True,
            }
            for p in range(1, min(est_pages, 80) + 1)
        ]

    chunks = []
    per_page = max(1, len(extracted_streams) // est_pages)
    for p in range(1, min(est_pages, 80) + 1):
        seg = "\n".join(extracted_streams[(p - 1) * per_page : p * per_page])[:1500]
        chunks.append(
            {
                "seq": p,
                "label": f"{title} P.{p}",
                "text": seg or "（含图示页）",
                "hasVisual": len(seg) < 80,
            }
        )
    return chunks


def pdf_text_chunks(raw_pdf: bytes, title: str) -> list[dict[str, Any]]:
    """服务端直传 PDF 时按真实页码建立索引，保留旧版兜底。"""
    if pymupdf is not None:
        try:
            with _pdf_render_lock, pymupdf.open(stream=raw_pdf, filetype="pdf") as doc:
                if doc.page_count and not doc.needs_pass:
                    chunks = []
                    for n in range(min(doc.page_count, MAX_PDF_PAGES)):
                        page = doc[n]
                        body = page.get_text().strip()[:3000]
                        chunks.append({
                            "seq": n + 1, "label": f"{title} P.{n + 1}", "text": body,
                            "hasVisual": len(body) < 45 or bool(page.get_images()),
                        })
                    return chunks
        except (RuntimeError, ValueError):
            pass
    return fallback_pdf_sniff(raw_pdf, title)


def iter_chunk_images(
    owner: str, chunks: list[dict[str, Any]],
) -> Iterator[tuple[dict[str, Any], str]]:
    """逐份打开原件，在同一线程渲染页图，只把压缩图交给模型调用线程。"""
    by_material = sorted(chunks, key=lambda chunk: (chunk["material_id"], chunk["seq"]))
    for _, group in groupby(by_material, key=lambda chunk: chunk["material_id"]):
        doc = None
        try:
            for chunk in group:
                image = ""
                if chunk.get("page_image_rel"):
                    image = read_image_as_data_url(owner, chunk["page_image_rel"]) or ""
                if not image and pymupdf is not None and chunk.get("mat_kind") == "pdf" and chunk.get("material_file_rel"):
                    try:
                        with _pdf_render_lock:
                            if doc is None:
                                path, _ = resolve_owner_file(owner, chunk["material_file_rel"])
                                doc = pymupdf.open(path)
                            page = doc[chunk["seq"] - 1]
                            scale = min(2.4, 1280 / max(1, page.rect.width, page.rect.height))
                            pixels = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                            jpeg = pixels.tobytes("jpeg", jpg_quality=82)
                        encoded = base64.b64encode(jpeg).decode("ascii")
                        image = f"data:image/jpeg;base64,{encoded}"
                    except (LearnError, OSError, RuntimeError, ValueError, IndexError):
                        pass
                yield chunk, image
        finally:
            if doc is not None:
                with _pdf_render_lock:
                    doc.close()


def chunk_needs_vision(chunk: dict[str, Any]) -> bool:
    return bool(chunk.get("has_visual") or (
        chunk.get("mat_kind") == "pdf"
        and any("\ue000" <= letter <= "\uf8ff" for letter in chunk.get("text_content") or "")
    ))


# --------------------------------------------------------------------------
# 资料写入与切片 CRUD
# --------------------------------------------------------------------------
def add_material(
    owner: str,
    task_id: str,
    *,
    title: str,
    kind: str,
    role_note: str = "",
    focus_range: str = "",
    content: str = "",
    pages: list[dict[str, Any]] | None = None,
    file_bytes: bytes | None = None,
    image_data_url: str = "",
) -> dict[str, Any]:
    """统一入库入口：支持 text / markdown / image / pdf。"""
    clean_title = (title or "").strip()[:120] or "未命名资料"
    clean_role = (role_note or "").strip()[:200]
    clean_focus = (focus_range or "").strip()[:80]
    if kind not in ("text", "markdown", "pdf", "image"):
        raise LearnError("资料类型只能是 text / markdown / pdf / image。")

    file_rel = ""
    mime_type = "text/plain"
    chunk_specs: list[dict[str, Any]] = []

    if kind in ("text", "markdown"):
        if len(content.encode("utf-8")) > MAX_TEXT_BYTES:
            raise LearnError("单份文本资料不超过 2 MB。", 413)
        if not content.strip():
            raise LearnError("文本资料内容不能为空。")
        mime_type = "text/markdown" if kind == "markdown" else "text/plain"
        chunk_specs = split_text_chunks(clean_title, content)

    elif kind == "image":
        if image_data_url:
            file_rel, mime_type, _ = save_data_url_image(owner, image_data_url)
        elif file_bytes:
            real_mime = _detect_image_mime(file_bytes)
            if not real_mime:
                raise LearnError("上传的图片格式不受支持。")
            mime_type = real_mime
            file_rel = save_owner_blob(owner, file_bytes, IMAGE_EXT_BY_MIME[real_mime], max_bytes=MAX_IMAGE_BYTES)
        else:
            raise LearnError("请提供图片内容。")
        chunk_specs = [
            {
                "seq": 1,
                "label": clean_title,
                "text": content.strip()[:1200],
                "hasVisual": True,
                "pageImageRel": file_rel,
            }
        ]

    elif kind == "pdf":
        if file_bytes:
            if not file_bytes.startswith(b"%PDF-"):
                raise LearnError("上传的文件不是有效的 PDF。")
            file_rel = save_owner_blob(owner, file_bytes, ".pdf", max_bytes=MAX_PDF_BYTES)
        mime_type = "application/pdf"
        if pages:
            for i, pg in enumerate(pages[:MAX_PDF_PAGES], start=1):
                seq = int(pg.get("seq") or i)
                pg_text = str(pg.get("text") or "").strip()[:3000]
                # 前端 pdf.js 已看过图片算子表，显式给了 hasVisual 就以它为准；
                # 仅当 API 调用方没给时才退回「文本太短多半是图」的长度启发式。
                has_vis = bool(pg.get("hasVisual")) if "hasVisual" in pg else len(pg_text) < 45
                pg_img_rel = ""
                if pg.get("imageDataUrl"):
                    pg_img_rel, _, _ = save_data_url_image(owner, str(pg["imageDataUrl"]))
                chunk_specs.append(
                    {
                        "seq": seq,
                        "label": f"{clean_title} P.{seq}"[:80],
                        "text": pg_text,
                        "hasVisual": has_vis,
                        "pageImageRel": pg_img_rel,
                    }
                )
        elif file_bytes:
            chunk_specs = pdf_text_chunks(file_bytes, clean_title)
        elif content.strip():
            chunk_specs = split_text_chunks(clean_title, content)
        else:
            raise LearnError("请提供 PDF 文件或页文本。")

    now = int(time.time())
    mat_id = f"lm_{secrets.token_hex(8)}"
    with closing(store.db()) as conn, conn:
        t = conn.execute("SELECT 1 FROM learn_tasks WHERE id = ? AND owner = ?", (task_id, owner)).fetchone()
        if not t:
            raise LearnError("找不到对应的学习任务。", 404)

        conn.execute(
            """INSERT INTO learn_materials
               (id, task_id, owner, title, kind, role_note, focus_range, file_rel, mime_type, page_count, created)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (mat_id, task_id, owner, clean_title, kind, clean_role, clean_focus, file_rel, mime_type, max(1, len(chunk_specs)), now),
        )
        out_chunks = []
        for spec in chunk_specs:
            cid = f"lmc_{secrets.token_hex(8)}"
            conn.execute(
                """INSERT INTO learn_material_chunks
                   (id, material_id, task_id, owner, seq, label, text_content, has_visual, page_image_rel, vision_digest, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (
                    cid,
                    mat_id,
                    task_id,
                    owner,
                    int(spec["seq"]),
                    spec["label"],
                    spec.get("text", ""),
                    1 if spec.get("hasVisual") else 0,
                    spec.get("pageImageRel", ""),
                    now,
                ),
            )
            out_chunks.append(
                {
                    "id": cid,
                    "seq": int(spec["seq"]),
                    "label": spec["label"],
                    "textPreview": spec.get("text", "")[:240],
                    "hasVisual": bool(spec.get("hasVisual")),
                    "pageImageRel": spec.get("pageImageRel", ""),
                }
            )
        conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))

    return {
        "id": mat_id,
        "title": clean_title,
        "kind": kind,
        "roleNote": clean_role,
        "focusRange": clean_focus,
        "fileRel": file_rel,
        "mimeType": mime_type,
        "pageCount": max(1, len(out_chunks)),
        "chunks": out_chunks,
    }


def cleanup_owner_files(owner: str, rels: list[str]) -> None:
    for rel in rels:
        if not rel:
            continue
        try:
            full, _ = resolve_owner_file(owner, rel)
            full.unlink(missing_ok=True)
        except Exception:
            pass


def update_material(
    owner: str,
    task_id: str,
    material_id: str,
    *,
    title: str | None = None,
    role_note: str | None = None,
    focus_range: str | None = None,
) -> None:
    now = int(time.time())
    with closing(store.db()) as conn, conn:
        row = conn.execute(
            "SELECT * FROM learn_materials WHERE id = ? AND task_id = ? AND owner = ?",
            (material_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到该份资料，或无权修改。", 404)
        sets: list[str] = []
        vals: list[Any] = []
        if title is not None and title.strip():
            sets.append("title = ?")
            vals.append(title.strip()[:120])
        if role_note is not None:
            sets.append("role_note = ?")
            vals.append(role_note.strip()[:200])
        if focus_range is not None:
            sets.append("focus_range = ?")
            vals.append(focus_range.strip()[:80])
        if sets:
            vals.extend([material_id, task_id, owner])
            conn.execute(f"UPDATE learn_materials SET {', '.join(sets)} WHERE id = ? AND task_id = ? AND owner = ?", vals)
            conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))


def delete_material(owner: str, task_id: str, material_id: str) -> None:
    now = int(time.time())
    with closing(store.db()) as conn, conn:
        row = conn.execute(
            "SELECT file_rel FROM learn_materials WHERE id = ? AND task_id = ? AND owner = ?",
            (material_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到该份资料，或无权删除。", 404)
        rels = [str(row["file_rel"])] if row["file_rel"] else []
        for r in conn.execute(
            "SELECT page_image_rel FROM learn_material_chunks WHERE owner = ? AND task_id = ? AND material_id = ? AND page_image_rel != ''",
            (owner, task_id, material_id),
        ).fetchall():
            rels.append(str(r[0]))
        conn.execute(
            "DELETE FROM learn_material_chunks WHERE owner = ? AND task_id = ? AND material_id = ?",
            (owner, task_id, material_id),
        )
        conn.execute(
            "DELETE FROM learn_materials WHERE id = ? AND task_id = ? AND owner = ?",
            (material_id, task_id, owner),
        )
        conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))
    cleanup_owner_files(owner, rels)


def attach_chunk_image_and_get(owner: str, task_id: str, chunk_id: str, image_data_url: str = "") -> dict[str, Any]:
    """前端按需把 PDF 某一页渲染为压缩 WebP 上传到对应 chunk，准备走一次性视觉转述。"""
    now = int(time.time())
    new_rel = ""
    if image_data_url:
        new_rel, _, _ = save_data_url_image(owner, image_data_url)

    with closing(store.db()) as conn, conn:
        row = conn.execute(
            "SELECT * FROM learn_material_chunks WHERE id = ? AND task_id = ? AND owner = ?",
            (chunk_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到该资料页切片。", 404)
        if new_rel:
            conn.execute(
                "UPDATE learn_material_chunks SET page_image_rel = ?, has_visual = 1, updated = ? WHERE id = ? AND owner = ?",
                (new_rel, now, chunk_id, owner),
            )
            row = conn.execute(
                "SELECT * FROM learn_material_chunks WHERE id = ? AND owner = ?", (chunk_id, owner)
            ).fetchone()
        return dict(row)


def save_chunk_vision_digest(owner: str, chunk_id: str, digest_text: str) -> None:
    now = int(time.time())
    with closing(store.db()) as conn, conn:
        conn.execute(
            "UPDATE learn_material_chunks SET vision_digest = ?, updated = ? WHERE id = ? AND owner = ?",
            (digest_text.strip()[:3000], now, chunk_id, owner),
        )


# --------------------------------------------------------------------------
# 相关性检索（CJK 二元组 + 词元重合度 + 资料用途加权）
# --------------------------------------------------------------------------
TOKEN_SPLIT_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def _query_grams(text: str) -> set[str]:
    clean = text.lower()
    words = {m.group(0) for m in re.finditer(r"[a-z0-9_]{2,}", clean)}
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]+", clean))
    bigrams = {cjk[i : i + 2] for i in range(len(cjk) - 1)} if len(cjk) >= 2 else set(cjk)
    return words | bigrams


def text_grams(text: str) -> set[str]:
    """对外暴露的字/词 n-gram 切分，供其它模块做粗粒度相关性判断。"""
    return _query_grams(text)


def list_chunk_labels(owner: str, task_id: str) -> list[str]:
    """按资料阅读顺序返回全部片段标签（含页码/节名）。

    章末查漏要先知道「这一章到底有多少页」，才能说清自己核对了哪一段；
    只给 Top-K 片段的话，模型根本无从判断自己有没有漏看。
    """
    with closing(store.db()) as conn:
        rows = conn.execute(
            """SELECT c.label FROM learn_material_chunks AS c
               JOIN learn_materials AS m ON m.id = c.material_id AND m.owner = c.owner
               WHERE c.owner = ? AND c.task_id = ?
               ORDER BY m.created ASC, c.seq ASC""",
            (owner, task_id),
        ).fetchall()
    return [str(r["label"]) for r in rows if str(r["label"] or "").strip()]


def parse_page_range(spec: str) -> set[int]:
    """解析用户填写的重点页范围，如 '12-28'、'3, 5-9'、'P.12-P.28'。"""
    if not spec or not spec.strip():
        return set()
    cleaned = re.sub(r"[Pp]\.?", "", spec).replace("，", ",").replace("～", "-").replace("~", "-")
    pages: set[int] = set()
    for part in re.split(r"[,;\s]+", cleaned.strip()):
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            if a.isdigit() and b.isdigit():
                lo, hi = int(a), int(b)
                if 1 <= lo <= hi <= 500 and (hi - lo) <= 150:
                    pages.update(range(lo, hi + 1))
        elif part.isdigit():
            n = int(part)
            if 1 <= n <= 500:
                pages.add(n)
    return pages


def list_task_chunks(owner: str, task_id: str) -> list[dict[str, Any]]:
    with closing(store.db()) as conn:
        rows = conn.execute(
            """SELECT c.*, m.title AS mat_title, m.role_note AS role_note, m.kind AS mat_kind,
                      m.file_rel AS material_file_rel,
                      COALESCE(m.focus_range, '') AS focus_range
               FROM learn_material_chunks AS c
               JOIN learn_materials AS m ON m.id = c.material_id AND m.owner = c.owner
               WHERE c.owner = ? AND c.task_id = ?
               ORDER BY m.created ASC, c.seq ASC""",
            (owner, task_id),
        ).fetchall()
    return [dict(row) for row in rows]


def select_relevant_chunks(
    owner: str,
    task_id: str,
    query: str,
    *,
    limit: int = 5,
    prefer_chunk_id: str = "",
) -> list[dict[str, Any]]:
    """选出与当前问题最相关的 Top-K 资料页，避免整本教材塞爆上下文。"""
    rows = list_task_chunks(owner, task_id)

    if not rows:
        return []
    if len(rows) <= limit:
        return [dict(r) for r in rows]

    grams = _query_grams(query)
    focus_cache: dict[str, set[int]] = {}
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, r in enumerate(rows):
        d = dict(r)
        if prefer_chunk_id and d["id"] == prefer_chunk_id:
            scored.append((999.0, -idx, d))
            continue
        mid = d["material_id"]
        if mid not in focus_cache:
            focus_cache[mid] = parse_page_range(str(d.get("focus_range") or ""))
        focus_pages = focus_cache[mid]
        in_focus = bool(focus_pages) and int(d["seq"]) in focus_pages

        hay = f"{d['label']} {d['text_content']} {d['vision_digest']}".lower()
        hits = sum(1.0 for g in grams if g in hay)
        # 若用户标注了「为准 / 重点 / 课件」，给轻微基础权重
        role = (d.get("role_note") or "")
        boost = 1.4 if any(k in role for k in ("准", "主", "重点", "课件", "范围")) else 1.0
        focus_bonus = 4.0 if in_focus else (-0.8 if focus_pages else 0.0)
        # 首页导言微调保底，保证没有任何词命中时优先取开头核心定义页
        head_bonus = 0.35 if int(d["seq"]) <= 2 else 0.0
        scored.append((hits * boost + focus_bonus + head_bonus, -idx, d))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    picked = [item[2] for item in scored[:limit]]
    # 按原始资料阅读顺序排列，方便模型理解前后文推导
    picked.sort(key=lambda d: (d["material_id"], int(d["seq"])))
    return picked


def format_chunks_for_prompt(chunks: list[dict[str, Any]], max_total_chars: int = 6500, *,
                             include_ids: bool = False) -> str:
    if not chunks:
        return "（用户暂未上传参考资料，请依据学科标准定义与用户学情严谨讲解。）"
    parts: list[str] = []
    used = 0
    for c in chunks:
        role_tag = f"（用途说明：{c['role_note']}）" if c.get("role_note") else ""
        body = (c.get("text_content") or "").strip()
        vis = (c.get("vision_digest") or "").strip()
        seg = f"【出处：{c['label']}】{role_tag}\n"
        if include_ids:
            seg += f"片段ID：{c['id']}\n"
        if vis:
            seg += f"[图面与公式结构解析]：{vis}\n"
        elif chunk_needs_vision(c):
            seg += "[提示：本页的图示或公式待核对，如涉及关键参数，请核对原页]\n"
        if body:
            seg += body + "\n"
        if used + len(seg) > max_total_chars and parts:
            break
        parts.append(seg.strip())
        used += len(seg)
    return "\n\n---\n\n".join(parts)
