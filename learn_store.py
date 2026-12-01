"""精通（/learn/）存储层：SQLite 表结构、BYOK 密钥加密、按用户严格隔离的状态读写。

遵循平台约定：
- 所有表带 owner 列并走索引过滤，任何单条读取/修改均校验 owner，写冲突返回 409；
- PRAGMA journal_mode=WAL 仅在 init() 执行一次；连接统一 busy_timeout=10000；
- API Key 用独立 learn.key（Fernet）加密落库；若用户尚未在精通单独配置，
  可只读自动复用其在练习簿（practice.db + practice.key）已保存的 API Key。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hmac import compare_digest
from pathlib import Path
from typing import Any

from learn_scope import resolve_scope

from cryptography.fernet import Fernet, InvalidToken

import learn_blocks
import learn_prompts

DATA = Path(os.environ.get("DAYC_DATA", Path(__file__).resolve().parent / "data"))
DB = DATA / "learn.db"
KEY_PATH = DATA / "learn.key"

PROVIDERS: dict[str, dict[str, str]] = {
    "deepseek": {
        "name": "DeepSeek",
        "baseUrl": "https://api.deepseek.com/v1",
        "chatModel": "deepseek-chat",
        "visionModel": "",
    },
    "dashscope": {
        "name": "阿里云百炼（通义千问）",
        "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "chatModel": "qwen-plus",
        "visionModel": "qwen-vl-plus",
    },
    "siliconflow": {
        "name": "硅基流动",
        "baseUrl": "https://api.siliconflow.cn/v1",
        "chatModel": "deepseek-ai/DeepSeek-V3",
        "visionModel": "Qwen/Qwen2.5-VL-72B-Instruct",
    },
    "openai": {
        "name": "OpenAI",
        "baseUrl": "https://api.openai.com/v1",
        "chatModel": "gpt-4.1-mini",
        "visionModel": "gpt-4.1-mini",
    },
    "openrouter": {
        "name": "OpenRouter",
        "baseUrl": "https://openrouter.ai/api/v1",
        "chatModel": "google/gemini-2.5-flash",
        "visionModel": "google/gemini-2.5-flash",
    },
    "custom": {
        "name": "自定义（OpenAI 兼容接口）",
        "baseUrl": "",
        "chatModel": "",
        "visionModel": "",
    },
}

VALID_MODES = ("chapter", "point")
VALID_TASK_STATUS = ("active", "completed", "archived")
VALID_THREAD_STATUS = ("active", "resolved", "parked")
VALID_EXAMPLE_INTENTS = ("demo", "guided", "self")
TOKEN_RE = re.compile(r"^lrn_[A-Za-z0-9_-]{43}$")


class LearnError(Exception):
    """可直接向前端展示的业务异常。"""

    def __init__(self, message: str, status: int = 400, *, upstream_status: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.upstream_status = upstream_status


def _now() -> int:
    return int(time.time())


def _gen_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _jload(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _mask_secret(raw: str) -> str:
    s = raw.strip()
    if len(s) <= 8:
        return "••••"
    return f"{s[:3]}••••{s[-4:]}"


def _token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _ensure_key(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".learn-key-", delete=False) as tmp:
            tmp.write(Fernet.generate_key())
            tmp_name = tmp.name
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        try:
            os.replace(tmp_name, path) if not path.exists() else os.unlink(tmp_name)
        except OSError:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    raw = path.read_bytes().strip()
    Fernet(raw)
    return raw


def cipher() -> Fernet:
    return Fernet(_ensure_key(KEY_PATH))


def init() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    _ensure_key(KEY_PATH)
    with closing(db()) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS learn_prompt_preferences (
                owner TEXT NOT NULL,
                rule_key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (owner, rule_key)
            );

            CREATE TABLE IF NOT EXISTS learn_result_versions (
                owner TEXT NOT NULL,
                task_id TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                revision INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                attachments_json TEXT NOT NULL,
                notes_json TEXT NOT NULL,
                feedback_json TEXT,
                updated INTEGER NOT NULL,
                PRIMARY KEY (owner, task_id, scope_key, revision)
            );

            CREATE TABLE IF NOT EXISTS learn_result_extracts (
                owner TEXT NOT NULL,
                task_id TEXT NOT NULL,
                file_rel TEXT NOT NULL,
                page INTEGER NOT NULL,
                body TEXT NOT NULL,
                PRIMARY KEY (owner, task_id, file_rel, page)
            );

            CREATE TABLE IF NOT EXISTS learn_task_prerequisites (
                owner TEXT NOT NULL,
                task_id TEXT NOT NULL,
                source_task_id TEXT NOT NULL,
                priority TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (owner, task_id, source_task_id)
            );
            CREATE INDEX IF NOT EXISTS learn_prerequisites_source
                ON learn_task_prerequisites (owner, source_task_id);

            CREATE TABLE IF NOT EXISTS user_ai_configs (
                owner            TEXT PRIMARY KEY,
                provider         TEXT NOT NULL DEFAULT 'deepseek',
                base_url         TEXT NOT NULL DEFAULT '',
                api_key_enc      BLOB,
                api_key_hint     TEXT NOT NULL DEFAULT '',
                chat_model       TEXT NOT NULL DEFAULT '',
                vision_model     TEXT NOT NULL DEFAULT '',
                vision_base_url  TEXT NOT NULL DEFAULT '',
                vision_api_key_enc BLOB,
                vision_api_key_hint TEXT NOT NULL DEFAULT '',
                agent_digest     BLOB,
                agent_enc        BLOB,
                agent_created    INTEGER NOT NULL DEFAULT 0,
                token_calls      INTEGER NOT NULL DEFAULT 0,
                vision_calls     INTEGER NOT NULL DEFAULT 0,
                prompt_chars     INTEGER NOT NULL DEFAULT 0,
                reply_chars      INTEGER NOT NULL DEFAULT 0,
                updated          INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS learn_tasks (
                id               TEXT PRIMARY KEY,
                owner            TEXT NOT NULL,
                mode             TEXT NOT NULL,
                title            TEXT NOT NULL,
                raw_goal         TEXT NOT NULL DEFAULT '',
                task_brief       TEXT NOT NULL DEFAULT '',
                learner_notes    TEXT NOT NULL DEFAULT '',
                guide_json       TEXT NOT NULL DEFAULT '{}',
                gaps_json        TEXT NOT NULL DEFAULT '[]',
                cursor_json      TEXT NOT NULL DEFAULT '{}',
                source_app       TEXT NOT NULL DEFAULT '',
                source_ref       TEXT NOT NULL DEFAULT '{}',
                return_url       TEXT NOT NULL DEFAULT '',
                status           TEXT NOT NULL DEFAULT 'active',
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_tasks_owner ON learn_tasks(owner, updated DESC);

            CREATE TABLE IF NOT EXISTS learn_materials (
                id               TEXT PRIMARY KEY,
                task_id          TEXT NOT NULL,
                owner            TEXT NOT NULL,
                title            TEXT NOT NULL,
                kind             TEXT NOT NULL,
                role_note        TEXT NOT NULL DEFAULT '',
                file_rel         TEXT NOT NULL DEFAULT '',
                mime_type        TEXT NOT NULL DEFAULT '',
                page_count       INTEGER NOT NULL DEFAULT 1,
                created          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_materials_task ON learn_materials(owner, task_id, created ASC);

            CREATE TABLE IF NOT EXISTS learn_material_chunks (
                id               TEXT PRIMARY KEY,
                material_id      TEXT NOT NULL,
                task_id          TEXT NOT NULL,
                owner            TEXT NOT NULL,
                seq              INTEGER NOT NULL,
                label            TEXT NOT NULL,
                text_content     TEXT NOT NULL DEFAULT '',
                has_visual       INTEGER NOT NULL DEFAULT 0,
                page_image_rel   TEXT NOT NULL DEFAULT '',
                vision_digest    TEXT NOT NULL DEFAULT '',
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_chunks_task ON learn_material_chunks(owner, task_id, material_id, seq);

            CREATE TABLE IF NOT EXISTS learn_nodes (
                id               TEXT PRIMARY KEY,
                task_id          TEXT NOT NULL,
                owner            TEXT NOT NULL,
                seq              INTEGER NOT NULL,
                question         TEXT NOT NULL,
                why_here         TEXT NOT NULL DEFAULT '',
                prereq_hint      TEXT NOT NULL DEFAULT '',
                status           TEXT NOT NULL DEFAULT 'pending',
                messages_json    TEXT NOT NULL DEFAULT '[]',
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_nodes_task ON learn_nodes(owner, task_id, seq ASC);

            CREATE TABLE IF NOT EXISTS learn_threads (
                id               TEXT PRIMARY KEY,
                task_id          TEXT NOT NULL,
                owner            TEXT NOT NULL,
                anchor_type      TEXT NOT NULL,
                anchor_id        TEXT NOT NULL,
                anchor_block     TEXT NOT NULL,
                quote_text       TEXT NOT NULL,
                title            TEXT NOT NULL DEFAULT '',
                takeaway         TEXT NOT NULL DEFAULT '',
                status           TEXT NOT NULL DEFAULT 'active',
                messages_json    TEXT NOT NULL DEFAULT '[]',
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_threads_task ON learn_threads(owner, task_id, updated DESC);
            CREATE INDEX IF NOT EXISTS idx_learn_threads_status ON learn_threads(owner, status, updated DESC);

            CREATE TABLE IF NOT EXISTS learn_examples (
                id               TEXT PRIMARY KEY,
                task_id          TEXT NOT NULL,
                node_id          TEXT NOT NULL DEFAULT '',
                owner            TEXT NOT NULL,
                intent           TEXT NOT NULL,
                source_chunk_id  TEXT NOT NULL DEFAULT '',
                variant_reason   TEXT NOT NULL DEFAULT '',
                title            TEXT NOT NULL DEFAULT '',
                stem             TEXT NOT NULL DEFAULT '',
                steps_json       TEXT NOT NULL DEFAULT '[]',
                current_step     INTEGER NOT NULL DEFAULT 0,
                dialogue_json    TEXT NOT NULL DEFAULT '[]',
                status           TEXT NOT NULL DEFAULT 'in_progress',
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_examples_task ON learn_examples(owner, task_id, created ASC);

            CREATE TABLE IF NOT EXISTS learn_syntheses (
                id               TEXT PRIMARY KEY,
                task_id          TEXT NOT NULL,
                owner            TEXT NOT NULL,
                kind             TEXT NOT NULL,
                instruction      TEXT NOT NULL DEFAULT '',
                sections_json    TEXT NOT NULL DEFAULT '[]',
                cheat_sheet      TEXT NOT NULL DEFAULT '',
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_syntheses_task ON learn_syntheses(owner, task_id, updated DESC);

            CREATE TABLE IF NOT EXISTS learn_observations (
                id          TEXT PRIMARY KEY,
                owner       TEXT NOT NULL,
                title       TEXT NOT NULL,
                observation TEXT NOT NULL,
                sources     TEXT NOT NULL,
                created     INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_learn_observations_owner ON learn_observations(owner, created DESC);

            /* 笔记库 → 子笔记库 → 笔记本或便签。learn_note_books 保留旧笔记的位置映射，
               两种可写文档都在 learn_notes；新界面按子笔记库列出同级文档。 */
            CREATE TABLE IF NOT EXISTS learn_note_libraries (
                id               TEXT PRIMARY KEY,
                owner            TEXT NOT NULL,
                name             TEXT NOT NULL,
                seq              INTEGER NOT NULL DEFAULT 0,
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_note_libs_owner ON learn_note_libraries(owner, seq);

            CREATE TABLE IF NOT EXISTS learn_note_shelves (
                id               TEXT PRIMARY KEY,
                owner            TEXT NOT NULL,
                library_id       TEXT NOT NULL,
                name             TEXT NOT NULL,
                seq              INTEGER NOT NULL DEFAULT 0,
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_note_shelves_owner ON learn_note_shelves(owner, library_id, seq);

            CREATE TABLE IF NOT EXISTS learn_note_books (
                id               TEXT PRIMARY KEY,
                owner            TEXT NOT NULL,
                shelf_id         TEXT NOT NULL,
                name             TEXT NOT NULL,
                seq              INTEGER NOT NULL DEFAULT 0,
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_note_books_owner ON learn_note_books(owner, shelf_id, seq);

            CREATE TABLE IF NOT EXISTS learn_notes (
                id               TEXT PRIMARY KEY,
                owner            TEXT NOT NULL,
                book_id          TEXT NOT NULL,
                title            TEXT NOT NULL DEFAULT '',
                content          TEXT NOT NULL DEFAULT '',
                blocks           TEXT NOT NULL DEFAULT '',
                tags             TEXT NOT NULL DEFAULT '',
                pinned           INTEGER NOT NULL DEFAULT 0,
                task_id          TEXT NOT NULL DEFAULT '',
                node_id          TEXT NOT NULL DEFAULT '',
                thread_id        TEXT NOT NULL DEFAULT '',
                source_label     TEXT NOT NULL DEFAULT '',
                created          INTEGER NOT NULL,
                updated          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_notes_owner_book ON learn_notes(owner, book_id, updated DESC);
            CREATE INDEX IF NOT EXISTS idx_notes_owner_task ON learn_notes(owner, task_id, updated DESC);
            CREATE INDEX IF NOT EXISTS idx_notes_owner_pin ON learn_notes(owner, pinned DESC, updated DESC);
            """
        )
        # 老库补列：视觉模型可以完全独立的接口与密钥（换供应商也不必动主模型配置）
        _ensure_columns(
            conn,
            "user_ai_configs",
            {
                "vision_base_url": "TEXT NOT NULL DEFAULT ''",
                "vision_api_key_enc": "BLOB",
                "vision_api_key_hint": "TEXT NOT NULL DEFAULT ''",
            },
        )
        # 老库补列：章末查漏「这次核对到哪」。
        # 空串 = 还没扫过；有内容 = 扫过了，这句话就是"查过什么范围、有没有缺口"。
        # 有了它，前端才能把"还没查"和"查了没问题"分开——否则两种情况长得一模一样。
        _ensure_columns(conn, "learn_tasks", {"gap_scope": "TEXT NOT NULL DEFAULT ''", "pinned": "INTEGER NOT NULL DEFAULT 0"})
        _ensure_columns(conn, "learn_materials", {"focus_range": "TEXT NOT NULL DEFAULT ''"})
        _ensure_columns(conn, "learn_examples", {"message_id": "TEXT NOT NULL DEFAULT ''", "thread_id": "TEXT NOT NULL DEFAULT ''"})
        # 老库补列：便签的块结构（块编辑器的权威数据，content 由它派生）。
        # 空串 = 老便签或从侧栏随手记存进来的，前端会按 Markdown 现场解析成块。
        _ensure_columns(conn, "learn_notes", {"blocks": "TEXT NOT NULL DEFAULT ''", "revision": "INTEGER NOT NULL DEFAULT 1"})
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS learn_note_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL,
                note_id TEXT NOT NULL, snapshot TEXT NOT NULL,
                reason TEXT NOT NULL, created INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_note_history ON learn_note_history(owner, note_id, id DESC);
        """)
        _migrate_note_kinds(conn)
        # 老库补列：列表用的短标题与标签归属。
        # display_title 空串 = 还没整理过，前端按短化规则回退，绝不再拿整段初始提示词当标题；
        # title_source='user' / tags_locked=1 表示用户已经亲手定过，AI 后续不得覆盖。
        _ensure_columns(
            conn,
            "learn_tasks",
            {
                "display_title": "TEXT NOT NULL DEFAULT ''",
                "title_source": "TEXT NOT NULL DEFAULT ''",
                "tags_locked": "INTEGER NOT NULL DEFAULT 0",
                "gap_coverage_json": "TEXT NOT NULL DEFAULT '{}'",
            },
        )
        _ensure_columns(conn, "learn_nodes", {"prereq_ids": "TEXT NOT NULL DEFAULT '[]'"})
        _ensure_columns(conn, "learn_nodes", {"scope_json": "TEXT NOT NULL DEFAULT '{}'"})
        _ensure_columns(conn, "learn_tasks", {"learning_scope_json": "TEXT NOT NULL DEFAULT '{}'"})
        _ensure_columns(conn, "learn_examples", {"scope_json": "TEXT NOT NULL DEFAULT '{}'"})
        # 标签库由用户手动维护，AI 只能从已有标签里挑，不自动新建。
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS learn_tags (
                id               TEXT PRIMARY KEY,
                owner            TEXT NOT NULL,
                name             TEXT NOT NULL,
                created          INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_learn_tags_name ON learn_tags(owner, name COLLATE NOCASE);

            CREATE TABLE IF NOT EXISTS learn_task_tags (
                task_id          TEXT NOT NULL,
                tag_id           TEXT NOT NULL,
                owner            TEXT NOT NULL,
                source           TEXT NOT NULL DEFAULT 'user',
                created          INTEGER NOT NULL,
                PRIMARY KEY (task_id, tag_id)
            );
            CREATE INDEX IF NOT EXISTS idx_learn_task_tags_tag ON learn_task_tags(owner, tag_id);
            """
        )


def get_prompt_preferences(owner: str) -> dict[str, str]:
    with closing(db()) as conn:
        return {
            row["rule_key"]: row["value"]
            for row in conn.execute("SELECT rule_key, value FROM learn_prompt_preferences WHERE owner=?", (owner,))
            if row["rule_key"] in learn_prompts.DEFAULTS
        }


def update_prompt_preferences(owner: str, changes: dict[str, str | None]) -> dict[str, str]:
    for key, value in changes.items():
        if key not in learn_prompts.DEFAULTS:
            raise LearnError("未知的学习提示词项目。")
        if value is not None and (not value.strip() or len(value) > learn_prompts.RULE_MAX_LENGTH):
            raise LearnError(f"提示词须在 1～{learn_prompts.RULE_MAX_LENGTH} 字之间。")
    with closing(db()) as conn, conn:
        for key, value in changes.items():
            if value is None or value.strip() == learn_prompts.DEFAULTS[key]:
                conn.execute("DELETE FROM learn_prompt_preferences WHERE owner=? AND rule_key=?", (owner, key))
            else:
                conn.execute(
                    """INSERT INTO learn_prompt_preferences(owner, rule_key, value) VALUES (?, ?, ?)
                       ON CONFLICT(owner, rule_key) DO UPDATE SET value=excluded.value""",
                    (owner, key, value.strip()),
                )
    return get_prompt_preferences(owner)


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """幂等补列：SQLite 没有 IF NOT EXISTS 的 ADD COLUMN，只能先查 PRAGMA。"""
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, decl in columns.items():
        if name in have:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError as exc:
            # 并发启动时另一进程刚好补过这一列，忽略重复列错误即可
            if "duplicate column" not in str(exc).lower():
                raise


def _migrate_note_kinds(conn: sqlite3.Connection) -> None:
    # The column and notebook rows are installed together. On later starts the
    # column also distinguishes legacy folders from internal placement records.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if any(row[1] == "kind" for row in conn.execute("PRAGMA table_info(learn_notes)")):
            return
        conn.execute("ALTER TABLE learn_notes ADD COLUMN kind TEXT NOT NULL DEFAULT 'sticky'")
        conn.execute("""INSERT INTO learn_notes (id, owner, book_id, title, created, updated, kind)
                        SELECT 'nbdoc_' || id, owner, id, name, created, updated, 'notebook'
                        FROM learn_note_books""")


# --------------------------------------------------------------------------
# BYOK 设置与跨站 Agent Token（支持无缝继承练习簿已配密钥）
# --------------------------------------------------------------------------
def _read_practice_fallback(owner: str) -> dict[str, Any] | None:
    """若用户未在精通配置密钥，检查同目录 practice.db + practice.key 是否已有可用配置。"""
    p_db = DATA / "practice.db"
    p_key = DATA / "practice.key"
    if not (p_db.exists() and p_key.exists()):
        return None
    try:
        with closing(sqlite3.connect(f"{p_db.resolve().as_uri()}?mode=ro", uri=True, timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """SELECT a.provider, a.model, a.ciphertext, COALESCE(e.base_url, '') AS base_url
                   FROM exercise_ai AS a LEFT JOIN exercise_ai_endpoint AS e
                   ON a.owner = e.owner AND a.provider = 'custom' WHERE a.owner = ?""",
                (owner,),
            ).fetchone()
        if not row or not row["ciphertext"]:
            return None
        raw_key = Fernet(p_key.read_bytes().strip()).decrypt(row["ciphertext"]).decode("ascii")
        provider = row["provider"] if row["provider"] in PROVIDERS else "custom"
        preset = PROVIDERS[provider]
        base_url = row["base_url"] or preset["baseUrl"]
        # practice 的 deepseek 默认填过 deepseek-flash，统一兼容到有效模型名
        model = row["model"] or preset["chatModel"]
        return {
            "provider": provider,
            "baseUrl": base_url,
            "apiKey": raw_key,
            "apiKeyHint": _mask_secret(raw_key),
            "chatModel": model,
            "visionModel": preset.get("visionModel", ""),
            "inheritedFrom": "practice",
        }
    except Exception:
        return None


def get_ai_settings_public(owner: str) -> dict[str, Any]:
    with closing(db()) as conn:
        row = conn.execute("SELECT * FROM user_ai_configs WHERE owner = ?", (owner,)).fetchone()

    own_configured = bool(row and row["api_key_enc"] and row["chat_model"])
    fallback = None if own_configured else _read_practice_fallback(owner)

    if own_configured:
        provider = row["provider"] if row["provider"] in PROVIDERS else "custom"
        base_url = row["base_url"] or PROVIDERS[provider]["baseUrl"]
        return {
            "configured": True,
            "inheritedFrom": None,
            "provider": provider,
            "baseUrl": base_url,
            "apiKeyHint": row["api_key_hint"],
            "chatModel": row["chat_model"],
            "visionModel": row["vision_model"] or "",
            "visionBaseUrl": row["vision_base_url"] or "",
            "visionApiKeyHint": row["vision_api_key_hint"] or "",
            "agentTokenCreated": int(row["agent_created"] or 0),
            "usage": {
                "calls": int(row["token_calls"] or 0),
                "visionCalls": int(row["vision_calls"] or 0),
                "promptChars": int(row["prompt_chars"] or 0),
                "replyChars": int(row["reply_chars"] or 0),
            },
            "providers": PROVIDERS,
        }

    if fallback:
        return {
            "configured": True,
            "inheritedFrom": "practice",
            "provider": fallback["provider"],
            "baseUrl": fallback["baseUrl"],
            "apiKeyHint": fallback["apiKeyHint"],
            "chatModel": fallback["chatModel"],
            "visionModel": (row["vision_model"] if row and row["vision_model"] else fallback["visionModel"]),
            "visionBaseUrl": (row["vision_base_url"] if row else "") or "",
            "visionApiKeyHint": (row["vision_api_key_hint"] if row else "") or "",
            "agentTokenCreated": int(row["agent_created"] or 0) if row else 0,
            "usage": {
                "calls": int(row["token_calls"] or 0) if row else 0,
                "visionCalls": int(row["vision_calls"] or 0) if row else 0,
                "promptChars": int(row["prompt_chars"] or 0) if row else 0,
                "replyChars": int(row["reply_chars"] or 0) if row else 0,
            },
            "providers": PROVIDERS,
        }

    return {
        "configured": False,
        "inheritedFrom": None,
        "provider": row["provider"] if row else "deepseek",
        "baseUrl": row["base_url"] if row else PROVIDERS["deepseek"]["baseUrl"],
        "apiKeyHint": "",
        "chatModel": row["chat_model"] if row else PROVIDERS["deepseek"]["chatModel"],
        "visionModel": row["vision_model"] if row else "",
        "visionBaseUrl": (row["vision_base_url"] if row else "") or "",
        "visionApiKeyHint": (row["vision_api_key_hint"] if row else "") or "",
        "agentTokenCreated": int(row["agent_created"] or 0) if row else 0,
        "usage": {
            "calls": int(row["token_calls"] or 0) if row else 0,
            "visionCalls": int(row["vision_calls"] or 0) if row else 0,
            "promptChars": int(row["prompt_chars"] or 0) if row else 0,
            "replyChars": int(row["reply_chars"] or 0) if row else 0,
        },
        "providers": PROVIDERS,
    }


def resolve_ai_credentials(owner: str) -> dict[str, str]:
    """供服务端调用大模型时解密读取真实凭证；绝不直接序列化给前端。

    视觉模型可以配成完全独立的一套（接口 + 密钥）：很多人主模型用 DeepSeek，
    看图另开一个通义/OpenAI 兼容端点。留空即沿用主配置。
    """
    with closing(db()) as conn:
        row = conn.execute("SELECT * FROM user_ai_configs WHERE owner = ?", (owner,)).fetchone()

    if row and row["api_key_enc"] and row["chat_model"]:
        try:
            api_key = cipher().decrypt(bytes(row["api_key_enc"])).decode("utf-8")
        except (InvalidToken, UnicodeError):
            raise LearnError("已保存的 API Key 无法解密，请在「AI 设置」中重新保存。", 409) from None
        vision_key = ""
        if row["vision_api_key_enc"]:
            try:
                vision_key = cipher().decrypt(bytes(row["vision_api_key_enc"])).decode("utf-8")
            except (InvalidToken, UnicodeError):
                raise LearnError("已保存的视觉模型 Key 无法解密，请在「AI 设置」中重新填写。", 409) from None
        provider = row["provider"] if row["provider"] in PROVIDERS else "custom"
        base_url = (row["base_url"] or PROVIDERS[provider]["baseUrl"]).rstrip("/")
        vision_base = (row["vision_base_url"] or "").rstrip("/")
        return {
            "provider": provider,
            "baseUrl": base_url,
            "apiKey": api_key,
            "chatModel": row["chat_model"],
            "visionModel": row["vision_model"],
            "visionBaseUrl": vision_base,
            "visionApiKey": vision_key,
        }

    fallback = _read_practice_fallback(owner)
    if fallback:
        vision = (row["vision_model"] if row and row["vision_model"] else fallback["visionModel"])
        return {
            "provider": fallback["provider"],
            "baseUrl": fallback["baseUrl"].rstrip("/"),
            "apiKey": fallback["apiKey"],
            "chatModel": fallback["chatModel"],
            "visionModel": vision,
            "visionBaseUrl": (row["vision_base_url"] if row else "") or "",
            "visionApiKey": "",
        }

    raise LearnError("尚未配置 AI 接口，请先点击右上角「设置」配置 AI 模型。", 412)


def save_ai_settings(
    owner: str,
    *,
    provider: str,
    base_url: str,
    api_key: str,
    chat_model: str,
    vision_model: str = "",
    vision_base_url: str = "",
    vision_api_key: str = "",
    vision_separate: bool = False,
) -> dict[str, Any]:
    provider = provider.strip() or "custom"
    if provider not in PROVIDERS:
        raise LearnError("不支持的服务商类型。")
    preset = PROVIDERS[provider]
    clean_base = (base_url.strip() or preset["baseUrl"]).rstrip("/")
    if clean_base.endswith("/chat/completions"):
        clean_base = clean_base[: -len("/chat/completions")].rstrip("/")
    if not clean_base or not clean_base.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        raise LearnError("请填写以 https:// 开头的兼容 API 地址。")

    clean_chat = chat_model.strip() or preset["chatModel"]
    if not clean_chat:
        raise LearnError("请填写主讲解模型名称（例如 deepseek-chat、qwen-plus、gpt-4.1-mini）。")
    clean_vision = vision_model.strip()

    # 视觉模型独立配置：地址可留空（沿用主地址），Key 可留空（沿用主 Key）
    clean_vision_base = ""
    clean_vision_key = ""
    if vision_separate:
        clean_vision_base = vision_base_url.strip().rstrip("/")
        if clean_vision_base.endswith("/chat/completions"):
            clean_vision_base = clean_vision_base[: -len("/chat/completions")].rstrip("/")
        if clean_vision_base and not clean_vision_base.startswith(
            ("https://", "http://127.0.0.1", "http://localhost")
        ):
            raise LearnError("视觉模型地址要以 https:// 开头（留空则沿用主接口地址）。")
        clean_vision_key = vision_api_key.strip()
        if clean_vision_key and (not clean_vision_key.isascii() or len(clean_vision_key) < 6):
            raise LearnError("视觉模型的 API Key 格式不正确，请检查是否多粘了空格或中文字符。")

    clean_key = api_key.strip()
    now = _now()

    with closing(db()) as conn, conn:
        existing = conn.execute("SELECT * FROM user_ai_configs WHERE owner = ?", (owner,)).fetchone()
        if clean_key:
            if not clean_key.isascii() or len(clean_key) < 6:
                raise LearnError("API Key 格式不正确，请检查是否多粘了空格或中文字符。")
            enc = cipher().encrypt(clean_key.encode("utf-8"))
            hint = _mask_secret(clean_key)
        elif existing and existing["api_key_enc"]:
            enc = existing["api_key_enc"]
            hint = existing["api_key_hint"]
        else:
            # 允许在已继承练习簿密钥时仅单独补充 vision_model，否则要求填 Key
            fb = _read_practice_fallback(owner)
            if not fb:
                raise LearnError("首次保存请输入你的 API Key。")
            enc = cipher().encrypt(fb["apiKey"].encode("utf-8"))
            hint = fb["apiKeyHint"]

        if existing:
            # 未开启独立视觉配置时，连带清空专用地址与密钥，回到「沿用主配置」
            if vision_separate:
                if clean_vision_key:
                    v_enc = cipher().encrypt(clean_vision_key.encode("utf-8"))
                    v_hint = _mask_secret(clean_vision_key)
                else:
                    v_enc = existing["vision_api_key_enc"]
                    v_hint = existing["vision_api_key_hint"] or ""
            else:
                v_enc = None
                v_hint = ""
            conn.execute(
                """UPDATE user_ai_configs
                   SET provider = ?, base_url = ?, api_key_enc = ?, api_key_hint = ?,
                       chat_model = ?, vision_model = ?, vision_base_url = ?,
                       vision_api_key_enc = ?, vision_api_key_hint = ?, updated = ?
                   WHERE owner = ?""",
                (
                    provider, clean_base, enc, hint, clean_chat, clean_vision,
                    clean_vision_base if vision_separate else "",
                    v_enc, v_hint, now, owner,
                ),
            )
        else:
            v_enc = cipher().encrypt(clean_vision_key.encode("utf-8")) if clean_vision_key else None
            v_hint = _mask_secret(clean_vision_key) if clean_vision_key else ""
            conn.execute(
                """INSERT INTO user_ai_configs
                   (owner, provider, base_url, api_key_enc, api_key_hint, chat_model, vision_model,
                    vision_base_url, vision_api_key_enc, vision_api_key_hint, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    owner, provider, clean_base, enc, hint, clean_chat, clean_vision,
                    clean_vision_base if vision_separate else "", v_enc, v_hint, now,
                ),
            )
    return get_ai_settings_public(owner)


def clear_ai_settings(owner: str) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            """UPDATE user_ai_configs
               SET api_key_enc = NULL, api_key_hint = '', chat_model = '', vision_model = '',
                   vision_base_url = '', vision_api_key_enc = NULL, vision_api_key_hint = '',
                   updated = ?
               WHERE owner = ?""",
            (_now(), owner),
        )


def record_ai_usage(owner: str, *, prompt_chars: int, reply_chars: int, used_vision: bool = False) -> None:
    now = _now()
    with closing(db()) as conn, conn:
        conn.execute(
            """INSERT INTO user_ai_configs
               (owner, token_calls, vision_calls, prompt_chars, reply_chars, updated)
               VALUES (?, 1, ?, ?, ?, ?)
               ON CONFLICT(owner) DO UPDATE SET
                   token_calls = user_ai_configs.token_calls + 1,
                   vision_calls = user_ai_configs.vision_calls + excluded.vision_calls,
                   prompt_chars = user_ai_configs.prompt_chars + excluded.prompt_chars,
                   reply_chars = user_ai_configs.reply_chars + excluded.reply_chars,
                   updated = excluded.updated""",
            (owner, int(used_vision), max(0, prompt_chars), max(0, reply_chars), now),
        )


def issue_agent_token(owner: str) -> dict[str, Any]:
    token = "lrn_" + secrets.token_urlsafe(32)
    now = _now()
    digest = _token_digest(token)
    enc = cipher().encrypt(token.encode("ascii"))
    with closing(db()) as conn, conn:
        row = conn.execute("SELECT 1 FROM user_ai_configs WHERE owner = ?", (owner,)).fetchone()
        if row:
            conn.execute(
                "UPDATE user_ai_configs SET agent_digest = ?, agent_enc = ?, agent_created = ?, updated = ? WHERE owner = ?",
                (digest, enc, now, now, owner),
            )
        else:
            conn.execute(
                "INSERT INTO user_ai_configs (owner, agent_digest, agent_enc, agent_created, updated) VALUES (?, ?, ?, ?, ?)",
                (owner, digest, enc, now, now),
            )
    return {"token": token, "created": now}


def get_agent_token(owner: str) -> dict[str, Any]:
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT agent_digest, agent_enc, agent_created FROM user_ai_configs WHERE owner = ?", (owner,)
        ).fetchone()
    if not row or not row["agent_digest"] or not row["agent_enc"]:
        return {"token": None, "created": 0}
    try:
        val = cipher().decrypt(bytes(row["agent_enc"])).decode("ascii")
    except (InvalidToken, UnicodeError):
        return {"token": None, "created": int(row["agent_created"] or 0)}
    if not compare_digest(_token_digest(val), bytes(row["agent_digest"])):
        return {"token": None, "created": 0}
    return {"token": val, "created": int(row["agent_created"] or 0)}


def revoke_agent_token(owner: str) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "UPDATE user_ai_configs SET agent_digest = NULL, agent_enc = NULL, agent_created = 0 WHERE owner = ?",
            (owner,),
        )


def verify_agent_token(token: str) -> str | None:
    """支持精通自有 lrn_ 令牌，也兼容同用户练习簿 wpr_ 令牌跨站直调。"""
    if TOKEN_RE.fullmatch(token):
        digest = _token_digest(token)
        with closing(db()) as conn:
            row = conn.execute(
                "SELECT owner FROM user_ai_configs WHERE agent_digest = ?", (digest,)
            ).fetchone()
        return str(row["owner"]) if row else None

    if re.fullmatch(r"^wpr_[A-Za-z0-9_-]{43}$", token):
        p_db = DATA / "practice.db"
        if p_db.exists():
            try:
                with closing(sqlite3.connect(f"file:{p_db}?mode=ro", uri=True, timeout=3)) as conn:
                    row = conn.execute(
                        "SELECT owner FROM exercise_tokens WHERE digest = ?", (_token_digest(token),)
                    ).fetchone()
                return str(row[0]) if row else None
            except Exception:
                return None
    return None


# --------------------------------------------------------------------------
# 任务、节点、就地追问支线、例题与总结 CRUD（全量 owner 隔离）
# --------------------------------------------------------------------------
def _require_task_row(conn: sqlite3.Connection, owner: str, task_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM learn_tasks WHERE id = ? AND owner = ?", (task_id, owner)
    ).fetchone()
    if not row:
        raise LearnError("找不到这个学习任务，或无权访问。", 404)
    return row


def _describe_cursor(conn: sqlite3.Connection, owner: str, task_row: sqlite3.Row) -> str:
    cursor = _jload(task_row["cursor_json"], {})
    view = cursor.get("view") or ""
    if view == "review":
        return "正在阅读总结回顾"
    if cursor.get("threadId"):
        th = conn.execute(
            "SELECT title, quote_text FROM learn_threads WHERE id = ? AND task_id = ? AND owner = ?",
            (cursor["threadId"], task_row["id"], owner),
        ).fetchone()
        if th:
            label = (th["title"] or th["quote_text"])[:22]
            return f"追问支线：{label}"
    if cursor.get("exampleId"):
        ex = conn.execute(
            "SELECT title, stem, current_step, intent FROM learn_examples WHERE id = ? AND task_id = ? AND owner = ?",
            (cursor["exampleId"], task_row["id"], owner),
        ).fetchone()
        if ex:
            step_no = int(cursor.get("exampleStep", ex["current_step"]) or 0) + 1
            head = (ex["title"] or ex["stem"])[:18]
            return f"例题「{head}」· 第 {step_no} 步"
    if cursor.get("nodeId"):
        nd = conn.execute(
            "SELECT seq, question FROM learn_nodes WHERE id = ? AND task_id = ? AND owner = ?",
            (cursor["nodeId"], task_row["id"], owner),
        ).fetchone()
        if nd:
            if task_row["mode"] == "point":
                return f"单点精讲：{nd['question'][:22]}"
            return f"主线第 {nd['seq']} 问：{nd['question'][:20]}"
    if task_row["mode"] == "point":
        return "单点速懂进行中"
    return "章节导读"


# ---------------------------------------------------------------------------
# 学习记录的短标题与用户标签库
#
# 这里的分工必须守住：`title` 是用户最初提出的学习请求，是学习上下文，永远不改；
# `display_title` 只是列表上给人认的那一行。标签库由用户手动建，AI 只能在已有标签里挑。
# 用户一旦亲手定过标题或标签，对应字段就上锁（title_source='user' / tags_locked=1），
# 之后首次分析重跑、旧记录整理、学习观察候选都只能「建议」，不能直接写。
# ---------------------------------------------------------------------------
TAG_NAME_MAX = 24
DISPLAY_TITLE_MAX = 40


def _clean_tag_name(name: str) -> str:
    clean = re.sub(r"\s+", " ", str(name or "")).strip()
    if not clean:
        raise LearnError("标签名不能为空。")
    if len(clean) > TAG_NAME_MAX:
        raise LearnError(f"标签名最多 {TAG_NAME_MAX} 个字。")
    return clean


def _clean_display_title(title: str) -> str:
    clean = re.sub(r"\s+", " ", str(title or "")).strip()
    return clean[:DISPLAY_TITLE_MAX]


def _tags_for_task(conn: sqlite3.Connection, owner: str, task_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT g.id, g.name, j.source
             FROM learn_task_tags AS j
             JOIN learn_tags AS g ON g.id = j.tag_id AND g.owner = j.owner
            WHERE j.owner = ? AND j.task_id = ?
            ORDER BY g.name COLLATE NOCASE""",
        (owner, task_id),
    ).fetchall()
    return [{"id": r["id"], "name": r["name"], "source": r["source"]} for r in rows]


def list_tags(owner: str) -> list[dict[str, Any]]:
    with closing(db()) as conn:
        rows = conn.execute(
            """SELECT g.id, g.name, g.created,
                      (SELECT COUNT(*) FROM learn_task_tags AS j
                        JOIN learn_tasks AS t ON t.id = j.task_id AND t.owner = j.owner
                       WHERE j.owner = g.owner AND j.tag_id = g.id AND t.status != 'archived') AS used
                 FROM learn_tags AS g
                WHERE g.owner = ?
                ORDER BY used DESC, g.name COLLATE NOCASE""",
            (owner,),
        ).fetchall()
        return [
            {"id": r["id"], "name": r["name"], "count": int(r["used"] or 0), "created": int(r["created"])}
            for r in rows
        ]


def create_tag(owner: str, name: str) -> dict[str, Any]:
    clean = _clean_tag_name(name)
    now = _now()
    with closing(db()) as conn, conn:
        row = conn.execute(
            "SELECT id, name, created FROM learn_tags WHERE owner = ? AND name = ? COLLATE NOCASE",
            (owner, clean),
        ).fetchone()
        if row:
            return {"id": row["id"], "name": row["name"], "created": int(row["created"])}
        tid = _gen_id("tg")
        conn.execute(
            "INSERT INTO learn_tags (id, owner, name, created) VALUES (?, ?, ?, ?)",
            (tid, owner, clean, now),
        )
    return {"id": tid, "name": clean, "created": now}


def rename_tag(owner: str, tag_id: str, name: str) -> dict[str, Any]:
    clean = _clean_tag_name(name)
    with closing(db()) as conn, conn:
        row = conn.execute("SELECT id FROM learn_tags WHERE id = ? AND owner = ?", (tag_id, owner)).fetchone()
        if not row:
            raise LearnError("找不到这个标签。", 404)
        dup = conn.execute(
            "SELECT id FROM learn_tags WHERE owner = ? AND name = ? COLLATE NOCASE AND id != ?",
            (owner, clean, tag_id),
        ).fetchone()
        if dup:
            raise LearnError("已经有同名标签了。", 409)
        conn.execute("UPDATE learn_tags SET name = ? WHERE id = ? AND owner = ?", (clean, tag_id, owner))
    return {"id": tag_id, "name": clean}


def delete_tag(owner: str, tag_id: str) -> None:
    with closing(db()) as conn, conn:
        row = conn.execute("SELECT id FROM learn_tags WHERE id = ? AND owner = ?", (tag_id, owner)).fetchone()
        if not row:
            raise LearnError("找不到这个标签。", 404)
        conn.execute("DELETE FROM learn_task_tags WHERE owner = ? AND tag_id = ?", (owner, tag_id))
        conn.execute("DELETE FROM learn_tags WHERE id = ? AND owner = ?", (tag_id, owner))


def match_tag_ids(owner: str, names: list[str]) -> list[str]:
    """把 AI 给出的标签名映射成用户已有标签的 id；不认识的直接丢弃，绝不顺手新建。"""
    wanted = [_clean_display_title(n) for n in names if str(n or "").strip()]
    if not wanted:
        return []
    with closing(db()) as conn:
        rows = conn.execute("SELECT id, name FROM learn_tags WHERE owner = ?", (owner,)).fetchall()
    by_name = {r["name"].casefold(): r["id"] for r in rows}
    out: list[str] = []
    for name in wanted:
        tid = by_name.get(name.casefold())
        if tid and tid not in out:
            out.append(tid)
    return out


def set_task_tags(owner: str, task_id: str, tag_ids: list[str], *, source: str = "user") -> list[dict[str, Any]]:
    """全量设置一条学习记录的标签。

    source='user'：用户亲手选过，连 AI 之前贴的一并替换，并置 tags_locked=1；
    source='ai'：只在用户还没接管标签时生效。
    """
    clean_ids = list(dict.fromkeys(str(t or "").strip() for t in tag_ids if str(t or "").strip()))
    now = _now()
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        if source == "ai" and (t["tags_locked"] if "tags_locked" in t.keys() else 0):
            return _tags_for_task(conn, owner, task_id)
        owned = {
            r["id"]
            for r in conn.execute("SELECT id FROM learn_tags WHERE owner = ?", (owner,)).fetchall()
        }
        keep = [tid for tid in clean_ids if tid in owned]
        conn.execute("DELETE FROM learn_task_tags WHERE owner = ? AND task_id = ?", (owner, task_id))
        for tid in keep:
            conn.execute(
                "INSERT OR REPLACE INTO learn_task_tags (task_id, tag_id, owner, source, created) VALUES (?, ?, ?, ?, ?)",
                (task_id, tid, owner, source, now),
            )
        if source == "user":
            conn.execute("UPDATE learn_tasks SET tags_locked = 1 WHERE id = ? AND owner = ?", (task_id, owner))
        return _tags_for_task(conn, owner, task_id)


def apply_ai_tags(owner: str, task_id: str, names: list[str]) -> list[dict[str, Any]]:
    return set_task_tags(owner, task_id, match_tag_ids(owner, names), source="ai")


def set_display_title(owner: str, task_id: str, title: str, *, source: str = "user") -> str:
    clean = _clean_display_title(title)
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        if source == "ai" and (t["title_source"] or "") == "user":
            return t["display_title"] or ""
        conn.execute(
            "UPDATE learn_tasks SET display_title = ?, title_source = ? WHERE id = ? AND owner = ?",
            (clean, "user" if source == "user" else "ai", task_id, owner),
        )
    return clean


def apply_ai_title(owner: str, task_id: str, title: str) -> str:
    clean = _clean_display_title(title)
    if not clean:
        return ""
    return set_display_title(owner, task_id, clean, source="ai")


def list_tasks_missing_meta(owner: str) -> list[dict[str, Any]]:
    """旧记录整理用：还没有短标题、也没被用户改过标题的任务。"""
    with closing(db()) as conn:
        rows = conn.execute(
            """SELECT id, mode, title, raw_goal, task_brief
                 FROM learn_tasks
                WHERE owner = ? AND TRIM(display_title) = '' AND title_source != 'user'
                ORDER BY updated DESC""",
            (owner,),
        ).fetchall()
        return [dict(r) for r in rows]


def create_task(
    owner: str,
    *,
    mode: str,
    title: str,
    raw_goal: str = "",
    task_brief: str = "",
    guide: dict[str, Any] | None = None,
    nodes: list[dict[str, Any]] | None = None,
    source_app: str = "",
    source_ref: dict[str, Any] | None = None,
    return_url: str = "",
    task_id: str | None = None,
    learning_scope: dict[str, str] | None = None,
    prerequisites: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    if mode not in VALID_MODES:
        raise LearnError("学习模式只能是 chapter（攻克一整章）或 point（弄懂一个小点）。")
    clean_title = title.strip()
    if not clean_title:
        raise LearnError("请填写要学习的内容或问题标题。")
    if len(clean_title) > 160:
        clean_title = clean_title[:160]

    tid = task_id or _gen_id("lt")
    now = _now()
    with closing(db()) as conn, conn:
        if prerequisites:
            conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute("SELECT owner FROM learn_tasks WHERE id = ?", (tid,)).fetchone()
        if exists:
            raise LearnError("学习任务标识冲突，请重试。", 409)

        created_nodes: list[dict[str, Any]] = []
        initial_nodes = nodes or []
        node_ids = [item.get("id") or _gen_id("ln") for item in initial_nodes]
        for idx, (nid, item) in enumerate(zip(node_ids, initial_nodes), start=1):
            messages = item.get("messages") or []
            status = item.get("status") or ("learning" if messages else "pending")
            conn.execute(
                """INSERT INTO learn_nodes
                   (id, task_id, owner, seq, question, why_here, prereq_hint, status, messages_json, created, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    nid,
                    tid,
                    owner,
                    idx,
                    str(item.get("question") or clean_title).strip()[:300],
                    str(item.get("whyHere") or "").strip()[:300],
                    str(item.get("prereqHint") or "").strip()[:300],
                    status,
                    _jdump(messages),
                    now,
                    now,
                ),
            )
            _save_node_prerequisites(conn, nid, node_ids, idx - 1, item)
            created_nodes.append({"id": nid, "seq": idx})

        initial_cursor: dict[str, Any] = {
            "view": "node" if (mode == "point" and created_nodes) else "guide",
            "nodeId": created_nodes[0]["id"] if (mode == "point" and created_nodes) else "",
        }

        conn.execute(
            """INSERT INTO learn_tasks
               (id, owner, mode, title, raw_goal, task_brief, guide_json, cursor_json,
                source_app, source_ref, return_url, status, created, updated, learning_scope_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)""",
            (
                tid,
                owner,
                mode,
                clean_title,
                raw_goal.strip()[:4000],
                task_brief.strip()[:2000],
                _jdump(guide or {}),
                _jdump(initial_cursor),
                source_app.strip()[:40],
                _jdump(source_ref or {}),
                return_url.strip()[:500],
                now,
                now,
                _jdump(learning_scope or {}),
            ),
        )
        if prerequisites:
            replace_task_prerequisites(conn, owner, tid, mode, prerequisites)
    return get_task_detail(owner, tid)


def find_task_by_source(owner: str, source_app: str, source_key: str) -> str | None:
    """供 Practice 等外部网站对同一题/同一知识页重复点击时直接续接上次的学习任务。"""
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT id, source_ref FROM learn_tasks WHERE owner = ? AND source_app = ? AND status != 'archived' ORDER BY updated DESC LIMIT 30",
            (owner, source_app),
        ).fetchall()
    for r in rows:
        ref = _jload(r["source_ref"], {})
        if ref.get("dedupKey") == source_key:
            return str(r["id"])
    return None


def list_dashboard(
    owner: str,
    *,
    include_archived: bool = False,
    q: str = "",
    mode: str = "",
) -> dict[str, Any]:
    clean_q = q.strip().lower()
    clean_mode = mode.strip()
    with closing(db()) as conn:
        archived_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM learn_tasks WHERE owner = ? AND status = 'archived'",
                (owner,),
            ).fetchone()[0]
            or 0
        )
        where = ["owner = ?"]
        params: list[Any] = [owner]
        if clean_mode == "archived":
            where.append("status = 'archived'")
        elif not include_archived:
            where.append("status != 'archived'")
        if clean_mode in VALID_MODES:
            where.append("mode = ?")
            params.append(clean_mode)
        if clean_q:
            where.append("(LOWER(title) LIKE ? OR LOWER(task_brief) LIKE ? OR LOWER(raw_goal) LIKE ?)")
            like = f"%{clean_q}%"
            params.extend([like, like, like])

        task_rows = conn.execute(
            f"SELECT * FROM learn_tasks WHERE {' AND '.join(where)} ORDER BY pinned DESC, updated DESC LIMIT 80",
            params,
        ).fetchall()
        tasks = []
        for r in task_rows:
            tid = r["id"]
            node_counts = conn.execute(
                "SELECT COUNT(*) AS total, SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done FROM learn_nodes WHERE owner = ? AND task_id = ?",
                (owner, tid),
            ).fetchone()
            thread_count = conn.execute(
                "SELECT COUNT(*) FROM learn_threads WHERE owner = ? AND task_id = ?",
                (owner, tid),
            ).fetchone()[0]
            syn_count = conn.execute(
                "SELECT COUNT(*) FROM learn_syntheses WHERE owner = ? AND task_id = ?",
                (owner, tid),
            ).fetchone()[0]
            tasks.append(
                {
                    "id": tid,
                    "mode": r["mode"],
                    "title": r["title"],
                    "displayTitle": (r["display_title"] or "") if "display_title" in r.keys() else "",
                    "tags": _tags_for_task(conn, owner, tid),
                    "taskBrief": r["task_brief"],
                    "status": r["status"],
                    "pinned": bool(r["pinned"]) if "pinned" in r.keys() else False,
                    "sourceApp": r["source_app"],
                    "cursorLabel": _describe_cursor(conn, owner, r),
                    "cursor": _jload(r["cursor_json"], {}),
                    "nodeTotal": int(node_counts["total"] or 0),
                    "nodeDone": int(node_counts["done"] or 0),
                    "threadCount": int(thread_count or 0),
                    "hasSynthesis": bool(syn_count),
                    "created": int(r["created"]),
                    "updated": int(r["updated"]),
                }
            )

        parked_rows = conn.execute(
            """SELECT t.id, t.task_id, t.anchor_type, t.anchor_id, t.anchor_block,
                      t.quote_text, t.title, t.takeaway, t.updated, k.title AS task_title, k.mode AS task_mode
               FROM learn_threads AS t
               JOIN learn_tasks AS k ON k.id = t.task_id AND k.owner = t.owner
               WHERE t.owner = ? AND t.status = 'parked' AND k.status != 'archived'
               ORDER BY t.updated DESC LIMIT 30""",
            (owner,),
        ).fetchall()
        parked = [
            {
                "id": r["id"],
                "taskId": r["task_id"],
                "taskTitle": r["task_title"],
                "taskMode": r["task_mode"],
                "anchorType": r["anchor_type"],
                "anchorId": r["anchor_id"],
                "anchorBlock": r["anchor_block"],
                "quoteText": r["quote_text"],
                "title": r["title"] or r["quote_text"][:36],
                "takeaway": r["takeaway"],
                "updated": int(r["updated"]),
            }
            for r in parked_rows
        ]

        matched_threads: list[dict[str, Any]] = []
        if clean_q:
            like = f"%{clean_q}%"
            th_rows = conn.execute(
                """SELECT t.id, t.task_id, t.anchor_type, t.anchor_id, t.anchor_block,
                          t.quote_text, t.title, t.takeaway, t.status, t.updated,
                          k.title AS task_title, k.mode AS task_mode
                   FROM learn_threads AS t
                   JOIN learn_tasks AS k ON k.id = t.task_id AND k.owner = t.owner
                   WHERE t.owner = ?
                     AND (LOWER(t.title) LIKE ? OR LOWER(t.quote_text) LIKE ? OR LOWER(t.takeaway) LIKE ?)
                   ORDER BY t.updated DESC LIMIT 25""",
                (owner, like, like, like),
            ).fetchall()
            matched_threads = [
                {
                    "id": r["id"],
                    "taskId": r["task_id"],
                    "taskTitle": r["task_title"],
                    "taskMode": r["task_mode"],
                    "anchorType": r["anchor_type"],
                    "anchorId": r["anchor_id"],
                    "anchorBlock": r["anchor_block"],
                    "quoteText": r["quote_text"],
                    "title": r["title"] or r["quote_text"][:36],
                    "takeaway": r["takeaway"],
                    "status": r["status"],
                    "updated": int(r["updated"]),
                }
                for r in th_rows
            ]
    return {
        "tasks": tasks,
        "archivedCount": archived_count,
        "parkedThreads": parked,
        "matchedThreads": matched_threads,
    }


def _row_to_node(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "seq": int(r["seq"]),
        "question": r["question"],
        "whyHere": r["why_here"],
        "prereqHint": r["prereq_hint"],
        "prereqNodeIds": _jload(r["prereq_ids"], []),
        "learningSource": _jload(r["scope_json"], {}),
        "status": r["status"],
        "messages": _jload(r["messages_json"], []),
        "created": int(r["created"]),
        "updated": int(r["updated"]),
    }


def _row_to_thread(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "taskId": r["task_id"],
        "anchorType": r["anchor_type"],
        "anchorId": r["anchor_id"],
        "anchorBlock": r["anchor_block"],
        "quoteText": r["quote_text"],
        "title": r["title"],
        "takeaway": r["takeaway"],
        "status": r["status"],
        "messages": _jload(r["messages_json"], []),
        "created": int(r["created"]),
        "updated": int(r["updated"]),
    }


def _row_to_example(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "taskId": r["task_id"],
        "nodeId": r["node_id"],
        "messageId": r["message_id"],
        "threadId": r["thread_id"],
        "intent": r["intent"],
        "sourceChunkId": r["source_chunk_id"],
        "variantReason": r["variant_reason"],
        "title": r["title"],
        "stem": r["stem"],
        "learningSource": _jload(r["scope_json"], {}),
        "steps": _jload(r["steps_json"], []),
        "currentStep": int(r["current_step"]),
        "dialogue": _jload(r["dialogue_json"], []),
        "status": r["status"],
        "created": int(r["created"]),
        "updated": int(r["updated"]),
    }


def _row_to_synthesis(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "taskId": r["task_id"],
        "kind": r["kind"],
        "instruction": r["instruction"],
        "sections": _jload(r["sections_json"], []),
        "cheatSheet": r["cheat_sheet"],
        "created": int(r["created"]),
        "updated": int(r["updated"]),
    }


def get_task_detail(owner: str, task_id: str) -> dict[str, Any]:
    with closing(db()) as conn:
        t = _require_task_row(conn, owner, task_id)
        mats = conn.execute(
            "SELECT * FROM learn_materials WHERE owner = ? AND task_id = ? ORDER BY created ASC",
            (owner, task_id),
        ).fetchall()
        chunks = conn.execute(
            "SELECT id, material_id, seq, label, text_content, has_visual, page_image_rel, vision_digest FROM learn_material_chunks WHERE owner = ? AND task_id = ? ORDER BY material_id, seq ASC",
            (owner, task_id),
        ).fetchall()
        chunks_by_mat: dict[str, list[dict[str, Any]]] = {}
        for c in chunks:
            chunks_by_mat.setdefault(c["material_id"], []).append(
                {
                    "id": c["id"],
                    "seq": int(c["seq"]),
                    "label": c["label"],
                    "textPreview": (c["text_content"] or "")[:240],
                    "textContent": c["text_content"] or "",
                    "hasVisual": bool(c["has_visual"]),
                    "pageImageRel": c["page_image_rel"] or "",
                    "hasVisionDigest": bool(c["vision_digest"]),
                    "visionDigest": c["vision_digest"] or "",
                }
            )
        materials = [
            {
                "id": m["id"],
                "title": m["title"],
                "kind": m["kind"],
                "roleNote": m["role_note"],
                "focusRange": (m["focus_range"] or "") if "focus_range" in m.keys() else "",
                "fileRel": m["file_rel"],
                "mimeType": m["mime_type"],
                "pageCount": int(m["page_count"]),
                "created": int(m["created"]),
                "chunks": chunks_by_mat.get(m["id"], []),
            }
            for m in mats
        ]

        nodes = [
            _row_to_node(n)
            for n in conn.execute(
                "SELECT * FROM learn_nodes WHERE owner = ? AND task_id = ? ORDER BY seq ASC",
                (owner, task_id),
            ).fetchall()
        ]
        threads = [
            _row_to_thread(th)
            for th in conn.execute(
                "SELECT * FROM learn_threads WHERE owner = ? AND task_id = ? ORDER BY created ASC",
                (owner, task_id),
            ).fetchall()
        ]
        examples = [
            _row_to_example(ex)
            for ex in conn.execute(
                "SELECT * FROM learn_examples WHERE owner = ? AND task_id = ? ORDER BY created ASC",
                (owner, task_id),
            ).fetchall()
        ]
        syntheses = [
            _row_to_synthesis(sy)
            for sy in conn.execute(
                "SELECT * FROM learn_syntheses WHERE owner = ? AND task_id = ? ORDER BY updated DESC",
                (owner, task_id),
            ).fetchall()
        ]

        return {
            "id": t["id"],
            "mode": t["mode"],
            "title": t["title"],
            "displayTitle": (t["display_title"] or "") if "display_title" in t.keys() else "",
            "titleSource": (t["title_source"] or "") if "title_source" in t.keys() else "",
            "tagsLocked": bool(t["tags_locked"]) if "tags_locked" in t.keys() else False,
            "tags": _tags_for_task(conn, owner, t["id"]),
            "rawGoal": t["raw_goal"],
            "taskBrief": t["task_brief"],
            "learnerNotes": t["learner_notes"],
            "learningScope": resolve_scope(_jload(t["learning_scope_json"], {})),
            "guide": _jload(t["guide_json"], {}),
            "gaps": _jload(t["gaps_json"], []),
            "gapScope": t["gap_scope"] or "",
            "gapCoverage": _jload(t["gap_coverage_json"], {}),
            "cursor": _jload(t["cursor_json"], {}),
            "cursorLabel": _describe_cursor(conn, owner, t),
            "sourceApp": t["source_app"],
            "sourceRef": _jload(t["source_ref"], {}),
            "returnUrl": t["return_url"],
            "status": t["status"],
            "pinned": bool(t["pinned"]) if "pinned" in t.keys() else False,
            "created": int(t["created"]),
            "updated": int(t["updated"]),
            "materials": materials,
            "nodes": nodes,
            "threads": threads,
            "examples": examples,
            "syntheses": syntheses,
        }


# ---------------------------------------------------------------------------
# 学习足迹与观察
# ---------------------------------------------------------------------------

_FOOTPRINT_TZ = timezone(timedelta(hours=8))


def footprint_scope(start: str, end: str, subjects: list[str]) -> dict[str, Any]:
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first.isoformat() != start or last.isoformat() != end or first > last:
            raise ValueError
    except ValueError:
        raise LearnError("请选择有效且顺序正确的开始和结束日期。") from None
    if len(subjects) > 100 or any(len(subject) > 120 for subject in subjects):
        raise LearnError("所选学科过多或名称过长。")
    return {"startDate": start, "endDate": end, "subjects": list(dict.fromkeys(s.strip() for s in subjects if s.strip()))}


def _tags_by_task(conn: sqlite3.Connection, owner: str, task_ids: list[str]) -> dict[str, list[str]]:
    """一次取出这些任务挂的标签名（按名称排序，保证分组顺序稳定）。"""
    if not task_ids:
        return {}
    marks = ",".join("?" * len(task_ids))
    rows = conn.execute(
        f"""SELECT j.task_id AS task_id, g.name AS name
              FROM learn_task_tags AS j
              JOIN learn_tags AS g ON g.id = j.tag_id AND g.owner = j.owner
             WHERE j.owner = ? AND j.task_id IN ({marks})
             ORDER BY g.name COLLATE NOCASE""",
        (owner, *task_ids),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for row in rows:
        out.setdefault(row["task_id"], []).append(row["name"])
    return out


def _footprint_rows(conn: sqlite3.Connection, owner: str, task_id: str | None = None):
    where = "owner = ?" + (" AND id = ?" if task_id is not None else "")
    args = (owner, task_id) if task_id is not None else (owner,)
    tasks = conn.execute(f"SELECT id, mode, title, display_title, source_ref FROM learn_tasks WHERE {where}", args).fetchall()
    child_where = "owner = ?" + (" AND task_id = ?" if task_id is not None else "")
    nodes = conn.execute(
        f"SELECT id, task_id, question, status, messages_json, created FROM learn_nodes WHERE {child_where} ORDER BY seq", args
    )
    thread_where = "h.owner = ?" + (" AND h.task_id = ?" if task_id is not None else "")
    threads = conn.execute(
        f"""SELECT h.id, h.task_id, h.title, h.messages_json, h.created,
                   CASE WHEN h.anchor_type = 'node' THEN h.anchor_id ELSE e.node_id END AS node_id
              FROM learn_threads AS h
              LEFT JOIN learn_examples AS e ON h.anchor_type = 'example' AND h.anchor_id = e.id
                                          AND h.owner = e.owner AND h.task_id = e.task_id
             WHERE {thread_where}
               AND h.anchor_type IN ('node', 'example')""",
        args,
    )
    return tasks, nodes, threads


def _footprint_messages(row: sqlite3.Row, source: dict[str, str], scope: dict[str, Any] | None):
    for message in _jload(row["messages_json"], []):
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        at = message.get("at") or row["created"]
        try:
            day = datetime.fromtimestamp(int(at), _FOOTPRINT_TZ).date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if scope and not scope["startDate"] <= day <= scope["endDate"]:
            continue
        reference = dict(source)
        if message.get("id"):
            reference["messageId"] = message["id"]
        base = {"at": int(at), "date": day, "role": role}
        text = str(message.get("content") or "").strip()[:900]
        if text:
            yield {**base, "text": text, "source": reference}
        for block in (message.get("blocks") or [])[:12]:
            text = str(block.get("text") or "").strip()[:900]
            if text:
                block_reference = {**reference, "blockId": block["id"]} if block.get("id") else reference
                yield {**base, "text": text, "source": block_reference}


def _collect_footprint(conn: sqlite3.Connection, owner: str, scope: dict[str, Any] | None = None,
                       task_id: str | None = None, node_id: str | None = None):
    task_rows, nodes, threads = _footprint_rows(conn, owner, task_id)
    tasks = {task["id"]: task for task in task_rows}
    tags_of = _tags_by_task(conn, owner, list(tasks))
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for node in nodes:
        task = tasks.get(node["task_id"])
        if not task or (node_id is not None and node["id"] != node_id):
            continue
        ref = _jload(task["source_ref"], {})
        # 分类口径以用户亲手打的标签为准——标签才是他眼里的「这门课」；
        # 早期的 subject 字段只做兜底，避免旧记录因为没标签就被丢进「未分类」。
        tags = [str(name).strip()[:60] for name in tags_of.get(task["id"], []) if str(name).strip()]
        legacy = str(ref.get("subject") or "").strip()[:120]
        candidates = tags or ([legacy] if legacy else ["未分类"])
        chapter = str(ref.get("chapter") or task["display_title"] or task["title"]).strip()[:160] or task["title"]
        task_key, node_key = task["id"], node["id"]
        group = {"taskId": task_key, "nodeId": node_key, "title": node["question"],
                 "subject": candidates[0], "subjects": candidates, "tags": tags,
                 "chapter": chapter, "status": node["status"], "evidence": []}
        groups[(task_key, node_key)] = group
        source = {"taskId": task_key, "nodeId": node_key, "label": "主线讨论"}
        group["evidence"].extend(_footprint_messages(node, source, scope))
    for thread in threads:
        group = groups.get((thread["task_id"], thread["node_id"]))
        if group is None:
            continue
        source = {"taskId": group["taskId"], "nodeId": group["nodeId"], "threadId": thread["id"],
                  "label": f"追问：{thread['title']}" if thread["title"] else "就地追问"}
        group["evidence"].extend(_footprint_messages(thread, source, scope))
    for group in groups.values():
        group["evidence"].sort(key=lambda item: item["at"], reverse=True)
    return groups


def observation_candidates(owner: str) -> list[dict[str, Any]]:
    """列出「可以生成学习观察」的记录：单个知识点，以及整章（该章每个点都讲过）。

    以前是学完就弹窗，用户被流程打断、也找不到回看的地方；现在统一在「学习观察」
    里挑一条记录发起，所以这里要把候选算出来给他选。候选不要求显式标成「完成」，
    只要 AI 讲过就算——学一半也能观察，这正是「对学习记录做观察」的本意。
    """
    out: list[dict[str, Any]] = []
    with closing(db()) as conn, conn:
        conn.execute("BEGIN")
        task_rows, nodes, _threads = _footprint_rows(conn, owner)
        tags_of = _tags_by_task(conn, owner, [task["id"] for task in task_rows])
        tasks = {task["id"]: task for task in task_rows}
        by_task: dict[str, list[sqlite3.Row]] = {}
        for node in nodes:
            by_task.setdefault(node["task_id"], []).append(node)
        for task_id, task in tasks.items():
            rows = by_task.get(task_id) or []
            if not rows:
                continue
            label = (task["display_title"] or task["title"] or "").strip()[:120]
            ready = [node for node in rows if _node_ready_for_observation(node)]
            if not ready:
                continue
            tags = tags_of.get(task_id, [])
            if task["mode"] == "chapter" and len(ready) == len(rows):
                out.append({
                    "taskId": task_id, "nodeId": "", "kind": "chapter", "mode": "chapter",
                    "title": label, "chapter": "", "tags": tags,
                    "status": "done" if all(node["status"] == "done" for node in rows) else "learning",
                    "at": max(_node_last_at(node) for node in rows),
                })
            for node in ready:
                out.append({
                    "taskId": task_id, "nodeId": node["id"], "kind": "node", "mode": task["mode"],
                    "title": (node["question"] or label)[:120], "chapter": label, "tags": tags,
                    "status": node["status"] or "learning",
                    "at": _node_last_at(node),
                })
    # 最近的排前面：刚学完的那条通常就是想观察的那条。
    out.sort(key=lambda item: (-item["at"], item["title"]))
    return out[:40]


def _node_ready_for_observation(node: sqlite3.Row) -> bool:
    """只要 AI 已经讲过，这段记录就有可观察的东西。

    不再卡 status == "done"：用户很少会手动把知识点标成完成，线上记录几乎全部停在
    learning，按「完成」筛会让人打开页面看到一片空。真正决定能不能观察的是有没有
    AI 回复——没有回复的节点没有内容可看，那才该排除。
    """
    return any(message.get("role") == "assistant" for message in _jload(node["messages_json"], []))


def _group_ready_for_observation(group: dict[str, Any]) -> bool:
    """同一口径的足迹版本：候选列表用 row 判，取证据时用分组判，两边不能各说一套。"""
    return any(item.get("role") == "assistant" for item in group["evidence"])


def _node_last_at(node: sqlite3.Row) -> int:
    stamps = [
        int(message.get("at") or 0)
        for message in _jload(node["messages_json"], [])
        if str(message.get("at") or "").isdigit()
    ]
    return max(stamps) if stamps else int(node["created"] or 0)


def list_footprint(owner: str, scope: dict[str, Any], *, task_id: str | None = None, node_id: str | None = None):
    with closing(db()) as conn, conn:
        conn.execute("BEGIN")
        if task_id is not None:
            _require_task_row(conn, owner, task_id)
        groups = _collect_footprint(conn, owner, scope, task_id, node_id)
    if node_id is not None and (task_id, node_id) not in groups:
        raise LearnError("找不到该问题节点。", 404)
    active = [group for group in groups.values() if group["evidence"]]
    subjects = sorted({name for group in active for name in group["subjects"]})
    wanted = set(scope["subjects"])
    selected: list[dict[str, Any]] = []
    for group in active:
        if wanted:
            hit = [name for name in group["subjects"] if name in wanted]
            if not hit:
                continue
            # 用户按某个分类筛选时，就按他选中的那一类归组：
            # 一条记录同时挂「数电」和「科研」，筛「科研」时应该出现在科研下面。
            group["subject"] = hit[0]
        else:
            group["subject"] = group["subjects"][0]
        selected.append(group)
    selected.sort(key=lambda group: (-group["evidence"][0]["at"], group["title"], group["nodeId"]))
    return subjects, selected


def prompt_learning_evidence(owner: str, days: int, *, limit: int = 44) -> tuple[dict[str, str], list[dict[str, str]]]:
    """Read recent student messages with the nearby explanation from the same conversation."""
    today = datetime.now(_FOOTPRINT_TZ).date()
    start = today - timedelta(days=days - 1)
    since = int(datetime.combine(start, datetime.min.time(), tzinfo=_FOOTPRINT_TZ).timestamp())
    with closing(db()) as conn:
        rows = conn.execute(
            """WITH conversations AS (
                   SELECT task_id, owner, question AS context, '' AS quote, messages_json AS turns, created, updated FROM learn_nodes
                   UNION ALL
                   SELECT task_id, owner, title, quote_text, messages_json, created, updated FROM learn_threads
                   UNION ALL
                   SELECT task_id, owner, title, '', dialogue_json, created, updated FROM learn_examples
               )
               SELECT c.*, COALESCE(NULLIF(t.display_title, ''), t.title) AS task
               FROM conversations c JOIN learn_tasks t ON c.task_id=t.id AND c.owner=t.owner
               WHERE c.owner=? AND c.updated>=? ORDER BY c.updated DESC LIMIT 300""",
            (owner, since),
        ).fetchall()

    def message_text(message: dict[str, Any], limit: int) -> str:
        blocks = " ".join(str(block.get("text") or "") for block in message.get("blocks") or [])
        return " ".join(str(blocks or message.get("content") or "").split())[:limit]

    evidence = []
    for row in rows:
        turns = _jload(row["turns"], [])
        previous = ""
        for loc, turn in enumerate(turns):
            if turn.get("role") == "assistant":
                previous = message_text(turn, 470)
                continue
            if turn.get("role") != "user":
                continue
            content = message_text(turn, 570)
            stamp = int(turn.get("at") or row["created"])
            if not content or stamp < since:
                continue
            following = turns[loc + 1] if loc + 1 < len(turns) else {}
            evidence.append((stamp, {
                "task": row["task"][:100],
                "context": " ".join(row["context"].split())[:150],
                "student": content,
                "before": str(row["quote"] or "")[:340] if not previous else previous,
                "after": message_text(following, 250) if following.get("role") == "assistant" else "",
            }))
    evidence.sort(key=lambda item: item[0], reverse=True)
    selected = []
    seen = set()
    for _, item in evidence:
        key = (item["task"], item["student"])
        if key in seen:
            continue
        seen.add(key)
        selected.append(item)
        if len(selected) == limit:
            break
    return {"startDate": start.isoformat(), "endDate": today.isoformat()}, selected


def observation_evidence(owner: str, task_id: str, node_id: str | None):
    with closing(db()) as conn, conn:
        conn.execute("BEGIN")
        task = _require_task_row(conn, owner, task_id)
        if node_id is None and task["mode"] != "chapter":
            raise LearnError("单点任务请选择要观察的知识点。")
        groups = _collect_footprint(conn, owner, task_id=task_id, node_id=node_id)
        if node_id is not None and (task_id, node_id) not in groups:
            raise LearnError("找不到该问题节点。", 404)
        # 口径与候选一致：只要 AI 讲过就能观察，不要求先把状态标成「完成」。
        # 学一半也能观察，这才是「对学习记录做观察」；没讲过的才真的没内容可看。
        if node_id is not None:
            if not _group_ready_for_observation(groups[(task_id, node_id)]):
                raise LearnError("这个知识点还没有讲过的内容，先让 AI 讲一点再来观察。", 409)
        elif not groups or any(not _group_ready_for_observation(group) for group in groups.values()):
            raise LearnError("本章还有知识点没讲过，先逐个讲完再来观察整章。", 409)
        title = groups[(task_id, node_id)]["title"] if node_id is not None else (
            (task["display_title"] or "") if "display_title" in task.keys() else ""
        ) or task["title"]
    return title, [group for group in groups.values() if group["evidence"]]


def observation_preview_token(owner: str, task_id: str, node_id: str | None, title: str,
                              observation: str, sources: list[dict[str, str]]) -> str:
    payload = {"id": _gen_id("lob"), "owner": owner, "taskId": task_id, "nodeId": node_id,
               "title": title, "observation": observation, "sources": sources}
    return cipher().encrypt(_jdump(payload).encode()).decode("ascii")


def _row_to_observation(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "title": row["title"], "createdAt": int(row["created"]),
            "observation": row["observation"], "sources": _jload(row["sources"], [])}


def save_observation(owner: str, token: str) -> dict[str, Any]:
    try:
        payload = json.loads(cipher().decrypt(token.encode("ascii"), ttl=1800))
    except (InvalidToken, UnicodeError, ValueError):
        raise LearnError("观察预览无效或已过期，请重新生成。", 400) from None
    if payload["owner"] != owner:
        raise LearnError("找不到该观察预览。", 404)
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM learn_observations WHERE owner = ? AND id = ?", (owner, payload["id"])).fetchone()
        if row:
            return _row_to_observation(row)
        _require_task_row(conn, owner, payload["taskId"])
        if payload["nodeId"] and not conn.execute(
            "SELECT 1 FROM learn_nodes WHERE owner = ? AND task_id = ? AND id = ?",
            (owner, payload["taskId"], payload["nodeId"]),
        ).fetchone():
            raise LearnError("找不到该问题节点。", 404)
        conn.execute(
            "INSERT INTO learn_observations (id, owner, title, observation, sources, created) VALUES (?, ?, ?, ?, ?, ?)",
            (payload["id"], owner, payload["title"], payload["observation"], _jdump(payload["sources"]), _now()),
        )
        row = conn.execute("SELECT * FROM learn_observations WHERE owner = ? AND id = ?", (owner, payload["id"])).fetchone()
        return _row_to_observation(row)


def list_observations(owner: str) -> list[dict[str, Any]]:
    with closing(db()) as conn:
        return [_row_to_observation(row) for row in conn.execute(
            "SELECT * FROM learn_observations WHERE owner = ? ORDER BY created DESC, rowid DESC", (owner,)
        )]


def update_task(
    owner: str,
    task_id: str,
    *,
    title: str | None = None,
    subject: str | None = None,
    raw_goal: str | None = None,
    task_brief: str | None = None,
    learner_notes: str | None = None,
    guide: dict[str, Any] | None = None,
    gaps: list[dict[str, Any]] | None = None,
    gap_scope: str | None = None,
    gap_coverage: dict[str, list[str]] | None = None,
    cursor: dict[str, Any] | None = None,
    status: str | None = None,
    pinned: bool | None = None,
    mode: str | None = None,
    learning_scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    now = _now()
    with closing(db()) as conn, conn:
        if subject is not None:
            conn.execute("BEGIN IMMEDIATE")
        t = _require_task_row(conn, owner, task_id)
        sets: list[str] = []
        vals: list[Any] = []
        if subject is not None:
            ref = _jload(t["source_ref"], {})
            clean_subject = subject.strip()[:120]
            if clean_subject:
                ref["subject"] = clean_subject
            else:
                ref.pop("subject", None)
            sets.append("source_ref = ?")
            vals.append(_jdump(ref))
        if title is not None and title.strip():
            sets.append("title = ?")
            vals.append(title.strip()[:160])
        if raw_goal is not None:
            sets.append("raw_goal = ?")
            vals.append(raw_goal.strip()[:4000])
        if task_brief is not None:
            sets.append("task_brief = ?")
            vals.append(task_brief.strip()[:2000])
        if learner_notes is not None:
            sets.append("learner_notes = ?")
            vals.append(learner_notes.strip()[:3000])
        if guide is not None:
            sets.append("guide_json = ?")
            vals.append(_jdump(guide))
        if learning_scope is not None:
            sets.append("learning_scope_json = ?")
            vals.append(_jdump(learning_scope))
        if gaps is not None:
            sets.append("gaps_json = ?")
            vals.append(_jdump(gaps))
        if gap_scope is not None:
            sets.append("gap_scope = ?")
            vals.append(gap_scope.strip()[:600])
        if gap_coverage is not None:
            sets.append("gap_coverage_json = ?")
            vals.append(_jdump(gap_coverage))
        if cursor is not None:
            merged = _jload(t["cursor_json"], {})
            merged.update(cursor)
            sets.append("cursor_json = ?")
            vals.append(_jdump(merged))
        if status is not None:
            if status not in VALID_TASK_STATUS:
                raise LearnError("无效的任务状态。")
            sets.append("status = ?")
            vals.append(status)
        if pinned is not None:
            sets.append("pinned = ?")
            vals.append(1 if pinned else 0)
        if mode is not None:
            if mode not in VALID_MODES:
                raise LearnError("无效的模式。")
            sets.append("mode = ?")
            vals.append(mode)

        if sets:
            # 仅更新阅读游标时不强行顶起 updated 排序也可，但为了「最近刚学的排最前」，统一刷新 updated
            sets.append("updated = ?")
            vals.append(now)
            vals.extend([task_id, owner])
            conn.execute(f"UPDATE learn_tasks SET {', '.join(sets)} WHERE id = ? AND owner = ?", vals)
    return get_task_detail(owner, task_id)


def delete_task(owner: str, task_id: str) -> list[str]:
    """彻底删除属于当前用户的学习任务及所有关联子表数据，返回待清理的相对文件路径列表。"""
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_task_row(conn, owner, task_id)
        rels: list[str] = []
        for r in conn.execute(
            "SELECT file_rel FROM learn_materials WHERE owner = ? AND task_id = ? AND file_rel != ''",
            (owner, task_id),
        ).fetchall():
            rels.append(str(r[0]))
        for r in conn.execute(
            "SELECT page_image_rel FROM learn_material_chunks WHERE owner = ? AND task_id = ? AND page_image_rel != ''",
            (owner, task_id),
        ).fetchall():
            rels.append(str(r[0]))
        for tbl in (
            "learn_material_chunks",
            "learn_materials",
            "learn_nodes",
            "learn_threads",
            "learn_examples",
            "learn_syntheses",
            "learn_result_extracts",
        ):
            conn.execute(f"DELETE FROM {tbl} WHERE owner = ? AND task_id = ?", (owner, task_id))
        for row in conn.execute(
            "SELECT attachments_json FROM learn_result_versions WHERE owner=? AND task_id=?", (owner, task_id)
        ):
            rels.extend(item["rel"] for item in _jload(row["attachments_json"], []))
        conn.execute("DELETE FROM learn_result_versions WHERE owner=? AND task_id=?", (owner, task_id))
        conn.execute(
            "DELETE FROM learn_task_prerequisites WHERE owner=? AND (task_id=? OR source_task_id=?)",
            (owner, task_id, task_id),
        )
        conn.execute("DELETE FROM learn_tasks WHERE owner = ? AND id = ?", (owner, task_id))
        return list(dict.fromkeys(rels))


def replace_task_prerequisites(conn, owner: str, task_id: str, mode: str, records: list[dict[str, str]]) -> None:
    if mode != "chapter" and records:
        raise LearnError("引用学习记录可以在章节任务中设置。")
    sources = set()
    for record in records:
        source_id = record["sourceTaskId"]
        if source_id == task_id or source_id in sources:
            raise LearnError("请为每条学习记录只选择一次，且不能引用本任务。")
        _require_task_row(conn, owner, source_id)
        sources.add(source_id)
    conn.execute("DELETE FROM learn_task_prerequisites WHERE owner=? AND task_id=?", (owner, task_id))
    conn.executemany(
        "INSERT INTO learn_task_prerequisites (owner, task_id, source_task_id, priority, position) VALUES (?,?,?,?,?)",
        [(owner, task_id, item["sourceTaskId"], item["priority"], index) for index, item in enumerate(records)],
    )


def _save_node_prerequisites(conn: sqlite3.Connection, node_id: str, node_ids: list[str], offset: int, item: dict) -> None:
    candidates = item.get("prereqSeqs")
    if not isinstance(candidates, list):
        return
    prerequisites = list(dict.fromkeys(
        node_ids[seq - 1] for seq in candidates if type(seq) is int and 1 <= seq <= offset
    ))
    if prerequisites:
        conn.execute("UPDATE learn_nodes SET prereq_ids=? WHERE id=?", (_jdump(prerequisites), node_id))


def ensure_chapter_unused(conn: sqlite3.Connection, owner: str, task_id: str) -> None:
    used = conn.execute(
        """SELECT 1 FROM learn_nodes WHERE owner = ? AND task_id = ? AND messages_json <> '[]'
           UNION ALL SELECT 1 FROM learn_threads WHERE owner = ? AND task_id = ?
           UNION ALL SELECT 1 FROM learn_examples WHERE owner = ? AND task_id = ?
           UNION ALL SELECT 1 FROM learn_syntheses WHERE owner = ? AND task_id = ? LIMIT 1""",
        (owner, task_id) * 4,
    ).fetchone()
    if used:
        raise LearnError("本章已有学习记录，已保留原主线。可以保存新的学习范围再继续。", 409)


def replace_or_append_nodes(
    owner: str,
    task_id: str,
    nodes: list[dict[str, Any]],
    *,
    append: bool = False,
    require_unused: bool = False,
) -> list[dict[str, Any]]:
    now = _now()
    with closing(db()) as conn, conn:
        if require_unused:
            conn.execute("BEGIN IMMEDIATE")
        _require_task_row(conn, owner, task_id)
        if require_unused:
            ensure_chapter_unused(conn, owner, task_id)
        if not append:
            conn.execute("DELETE FROM learn_nodes WHERE owner = ? AND task_id = ?", (owner, task_id))
            start_seq = 1
        else:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM learn_nodes WHERE owner = ? AND task_id = ?",
                (owner, task_id),
            ).fetchone()
            start_seq = int(row[0] or 0) + 1

        node_ids = [item.get("id") or _gen_id("ln") for item in nodes]
        for offset, (nid, item) in enumerate(zip(node_ids, nodes)):
            seq = start_seq + offset
            messages = item.get("messages") or []
            status = item.get("status") or ("learning" if messages else "pending")
            conn.execute(
                """INSERT INTO learn_nodes
                   (id, task_id, owner, seq, question, why_here, prereq_hint, status, messages_json, created, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    nid,
                    task_id,
                    owner,
                    seq,
                    str(item.get("question") or "").strip()[:300],
                    str(item.get("whyHere") or "").strip()[:300],
                    str(item.get("prereqHint") or "").strip()[:300],
                    status,
                    _jdump(messages),
                    now,
                    now,
                ),
            )
            _save_node_prerequisites(conn, nid, node_ids, offset, item)
            if item.get("learningSource"):
                conn.execute("UPDATE learn_nodes SET scope_json = ? WHERE id = ? AND owner = ?",
                             (_jdump(item["learningSource"]), nid, owner))
        conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))
        rows = conn.execute(
            "SELECT * FROM learn_nodes WHERE owner = ? AND task_id = ? ORDER BY seq ASC",
            (owner, task_id),
        ).fetchall()
        return [_row_to_node(r) for r in rows]


def revert_task_to_point(owner: str, task_id: str) -> dict[str, Any]:
    """将误升为整章模式的任务无损切回「单点速懂」：保留所有已有对话或挂有追问的节点，仅移除空白未学节点。"""
    now = _now()
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        rows = conn.execute(
            "SELECT * FROM learn_nodes WHERE owner = ? AND task_id = ? ORDER BY seq ASC",
            (owner, task_id),
        ).fetchall()
        anchored_node_ids = {
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT anchor_id FROM learn_threads WHERE owner = ? AND task_id = ? AND anchor_type = 'node'",
                (owner, task_id),
            ).fetchall()
        }
        keep_rows = [
            r for r in rows if _jload(r["messages_json"], []) or str(r["id"]) in anchored_node_ids
        ]
        if not keep_rows and rows:
            keep_rows = [rows[0]]
        keep_ids = {str(r["id"]) for r in keep_rows}
        for r in rows:
            if str(r["id"]) not in keep_ids:
                conn.execute("DELETE FROM learn_nodes WHERE owner = ? AND id = ?", (owner, r["id"]))
        for new_seq, r in enumerate(keep_rows, start=1):
            conn.execute(
                "UPDATE learn_nodes SET seq = ?, updated = ? WHERE owner = ? AND id = ?",
                (new_seq, now, owner, r["id"]),
            )
        primary_nid = str(keep_rows[0]["id"]) if keep_rows else ""
        cursor = _jload(t["cursor_json"], {})
        cursor.update({"view": "node", "nodeId": primary_nid, "threadId": "", "exampleId": ""})
        conn.execute(
            "UPDATE learn_tasks SET mode = 'point', cursor_json = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(cursor), now, task_id, owner),
        )
    return get_task_detail(owner, task_id)


# 学情备忘里「替学生下结论」的措辞。一旦出现，说明模型在凭一轮对话推断掌握程度，
# 而"问过一道题"并不等于"学会了"——这类判断绝不能影响后面要不要跳步。
_LEARNER_JUDGEMENT_WORDS = (
    "已掌握", "未掌握", "已学会", "没学会", "已理解", "未理解", "理解了", "没理解",
    "不熟悉", "不太熟", "已熟悉", "很熟悉", "基础薄弱", "基础较差", "基础不错",
    "掌握良好", "掌握较好", "掌握较差", "比较熟练", "不熟练", "已熟练", "很熟练",
    "已会", "还不会", "零基础", "有基础", "理解到位", "理解不深", "已经懂了",
)

_NOTE_ITEM_SEP = re.compile(r"[\n；;。]+")
_QUOTE_CHARS = re.compile(r"[「『\"'“”]")


def _split_note_items(text: str) -> list[str]:
    out: list[str] = []
    for piece in _NOTE_ITEM_SEP.split(text or ""):
        item = piece.strip(" 　\t-—·*•")
        if item:
            out.append(item)
    return out


def sanitize_learner_note(raw: str) -> str:
    """把模型给的「学情增量」压成学生自己说过的话。

    提示词已经要求只记学生明说的内容（`[明说]`）与只是聊过的话题（`[讨论]`），
    但模型偶尔仍会写「已掌握 KCL」「基础薄弱」这类判断。这里做最后一道过滤：

    - 带判断词的短句整句删掉（引号里的是学生原话，保留）；
    - 没打标签的降级成 `[讨论]`——没确认过的话按最弱的说法记；
    - 什么都不剩就返回空串，一条也不写。
    """
    items: list[str] = []
    for item in _split_note_items(raw):
        keep: list[str] = []
        for clause in re.split(r"[，,]", item):
            c = clause.strip()
            if not c:
                continue
            if any(w in c for w in _LEARNER_JUDGEMENT_WORDS) and not _QUOTE_CHARS.search(c):
                continue
            keep.append(c)
        body = "，".join(keep)
        body = body.replace("[明说]", "").replace("[讨论]", "").strip(" 　，,：:、")
        if not body:
            continue
        prefix = "[明说]" if item.startswith("[明说]") else "[讨论]"
        items.append(f"{prefix} {body}")
    return "；".join(items)[:600]


def merge_learner_notes(existing: str, delta: str) -> str:
    """把新学情并进备忘：同一条不重复记，超长时按整条淘汰最旧的。"""
    items = _split_note_items(existing)
    for piece in _split_note_items(delta):
        if piece not in items:
            items.append(piece)
    while len(items) > 1 and len("\n".join(items)) > 3000:
        items.pop(0)
    return "\n".join(items)[-3000:]


def append_node_messages(
    owner: str,
    task_id: str,
    node_id: str,
    new_messages: list[dict[str, Any]],
    *,
    status: str | None = None,
    learner_note_delta: str = "",
) -> dict[str, Any]:
    now = _now()
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        t = _require_task_row(conn, owner, task_id)
        node = conn.execute(
            "SELECT * FROM learn_nodes WHERE id = ? AND task_id = ? AND owner = ?",
            (node_id, task_id, owner),
        ).fetchone()
        if not node:
            raise LearnError("找不到该主线问题节点。", 404)
        msgs = _jload(node["messages_json"], [])
        msgs.extend(new_messages)
        next_status = status or ("learning" if node["status"] == "pending" else node["status"])
        conn.execute(
            "UPDATE learn_nodes SET messages_json = ?, status = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(msgs), next_status, now, node_id, owner),
        )

        cursor = _jload(t["cursor_json"], {})
        cursor.update({"view": "node", "nodeId": node_id, "threadId": "", "exampleId": ""})
        notes = t["learner_notes"]
        delta = sanitize_learner_note(learner_note_delta)
        if delta:
            notes = merge_learner_notes(notes, delta)
        conn.execute(
            "UPDATE learn_tasks SET cursor_json = ?, learner_notes = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(cursor), notes, now, task_id, owner),
        )
        updated_node = conn.execute(
            "SELECT * FROM learn_nodes WHERE id = ? AND owner = ?", (node_id, owner)
        ).fetchone()
        return _row_to_node(updated_node)


def set_last_suggestions(
    owner: str,
    task_id: str,
    node_id: str,
    suggestions: list[str],
    *,
    expected_message_id: str | None = None,
    automatic: bool = False,
    anchors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """只替换目标讲解的追问，不新增消息或改变正文时间戳。"""
    clean = [str(s).strip() for s in (suggestions or []) if str(s).strip()][:4]
    now = _now()
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_task_row(conn, owner, task_id)
        node = conn.execute(
            "SELECT * FROM learn_nodes WHERE id = ? AND task_id = ? AND owner = ?",
            (node_id, task_id, owner),
        ).fetchone()
        if not node:
            raise LearnError("找不到该主线问题节点。", 404)
        msgs = _jload(node["messages_json"], [])
        target = next((m for m in reversed(msgs) if m.get("role") == "assistant"), None)
        if target is None:
            raise LearnError("这个点还没有讲解内容，先让它讲一遍再换一批追问。", 400)
        if expected_message_id is not None and str(target.get("id") or "") != expected_message_id:
            raise LearnError("讲解已更新，请在当前讲解下重试。", 409)
        if automatic and not target.get("suggestionsPending"):
            return _row_to_node(node)
        target["suggestions"] = clean
        if anchors:
            target["suggestionAnchors"] = {text: anchors[text] for text in clean if text in anchors}
        else:
            target.pop("suggestionAnchors", None)
        target.pop("suggestionsPending", None)
        conn.execute(
            "UPDATE learn_nodes SET messages_json = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(msgs), now, node_id, owner),
        )
        row = conn.execute(
            "SELECT * FROM learn_nodes WHERE id = ? AND owner = ?", (node_id, owner)
        ).fetchone()
        return _row_to_node(row)


def set_node_status(owner: str, task_id: str, node_id: str, status: str) -> dict[str, Any]:
    if status not in ("pending", "learning", "done"):
        raise LearnError("无效的节点状态。")
    now = _now()
    with closing(db()) as conn, conn:
        _require_task_row(conn, owner, task_id)
        res = conn.execute(
            "UPDATE learn_nodes SET status = ?, updated = ? WHERE id = ? AND task_id = ? AND owner = ?",
            (status, now, node_id, task_id, owner),
        )
        if not res.rowcount:
            raise LearnError("找不到该问题节点。", 404)
        conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))
        row = conn.execute("SELECT * FROM learn_nodes WHERE id = ? AND owner = ?", (node_id, owner)).fetchone()
        return _row_to_node(row)


def create_thread(
    owner: str,
    task_id: str,
    *,
    anchor_type: str,
    anchor_id: str,
    anchor_block: str,
    quote_text: str,
    title: str,
    takeaway: str,
    messages: list[dict[str, Any]],
) -> dict[str, Any]:
    if anchor_type not in ("node", "example", "synthesis"):
        raise LearnError("无效的追问锚点类型。")
    clean_quote = quote_text.strip()
    if not clean_quote:
        raise LearnError("请先选中或指定要追问的原句或步骤。")
    th_id = _gen_id("lth")
    now = _now()
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        conn.execute(
            """INSERT INTO learn_threads
               (id, task_id, owner, anchor_type, anchor_id, anchor_block, quote_text,
                title, takeaway, status, messages_json, created, updated)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)""",
            (
                th_id,
                task_id,
                owner,
                anchor_type,
                anchor_id.strip()[:64],
                anchor_block.strip()[:64],
                clean_quote[:800],
                title.strip()[:120],
                takeaway.strip()[:240],
                _jdump(messages),
                now,
                now,
            ),
        )
        cursor = _jload(t["cursor_json"], {})
        cursor["threadId"] = th_id
        conn.execute(
            "UPDATE learn_tasks SET cursor_json = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(cursor), now, task_id, owner),
        )
        row = conn.execute("SELECT * FROM learn_threads WHERE id = ? AND owner = ?", (th_id, owner)).fetchone()
        return _row_to_thread(row)


def get_thread(owner: str, task_id: str, thread_id: str) -> dict[str, Any]:
    with closing(db()) as conn:
        _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_threads WHERE id = ? AND task_id = ? AND owner = ?",
            (thread_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到这条追问记录。", 404)
        return _row_to_thread(row)


def append_thread_messages(
    owner: str,
    task_id: str,
    thread_id: str,
    new_messages: list[dict[str, Any]],
    *,
    takeaway: str | None = None,
) -> dict[str, Any]:
    now = _now()
    with closing(db()) as conn, conn:
        _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_threads WHERE id = ? AND task_id = ? AND owner = ?",
            (thread_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到这条追问记录。", 404)
        msgs = _jload(row["messages_json"], [])
        msgs.extend(new_messages)
        new_takeaway = takeaway.strip()[:240] if takeaway is not None else row["takeaway"]
        conn.execute(
            "UPDATE learn_threads SET messages_json = ?, takeaway = ?, status = 'active', updated = ? WHERE id = ? AND owner = ?",
            (_jdump(msgs), new_takeaway, now, thread_id, owner),
        )
        conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))
        updated = conn.execute("SELECT * FROM learn_threads WHERE id = ? AND owner = ?", (thread_id, owner)).fetchone()
        return _row_to_thread(updated)


def prepare_thread_regeneration(
    owner: str, task_id: str, thread_id: str
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """读取追问支线最后一条用户提问及其前序历史，供原地「重新生成」使用（生成成功前不改动数据库）。"""
    th = get_thread(owner, task_id, thread_id)
    msgs = list(th.get("messages") or [])
    last_user_idx = -1
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get("role") == "user":
            last_user_idx = i
            break
    if last_user_idx < 0:
        raise LearnError("没有找到可重新生成的提问。", 400)
    return th, msgs[last_user_idx], msgs[:last_user_idx]


def replace_thread_tail_assistant(
    owner: str,
    task_id: str,
    thread_id: str,
    assistant_msg: dict[str, Any],
    *,
    takeaway: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """用新生成的 AI 回复替换最后一条用户提问之后的旧 AI 回复，不重复堆叠提问气泡。"""
    now = _now()
    with closing(db()) as conn, conn:
        _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_threads WHERE id = ? AND task_id = ? AND owner = ?",
            (thread_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到这条追问记录。", 404)
        msgs = _jload(row["messages_json"], [])
        last_user_idx = -1
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "user":
                last_user_idx = i
                break
        old_reply = next((m for m in msgs[last_user_idx + 1:] if m.get("role") == "assistant"), None)
        if old_reply and old_reply.get("id"):
            assistant_msg = {**assistant_msg, "exampleTurnId": old_reply.get("exampleTurnId") or old_reply["id"]}
        if last_user_idx < 0:
            msgs = [assistant_msg]
        else:
            msgs = msgs[: last_user_idx + 1] + [assistant_msg]
        new_takeaway = takeaway.strip()[:240] if takeaway is not None and takeaway.strip() else row["takeaway"]
        new_title = title.strip()[:120] if title is not None and title.strip() else row["title"]
        conn.execute(
            "UPDATE learn_threads SET messages_json = ?, takeaway = ?, title = ?, status = 'active', updated = ? WHERE id = ? AND owner = ?",
            (_jdump(msgs), new_takeaway, new_title, now, thread_id, owner),
        )
        conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))
        updated = conn.execute("SELECT * FROM learn_threads WHERE id = ? AND owner = ?", (thread_id, owner)).fetchone()
        return _row_to_thread(updated)


def prepare_node_regeneration(
    owner: str, task_id: str, node_id: str
) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]]]:
    """读取主线节点最后一轮提问及其前序历史（若尚无用户追问则为首轮开讲重生成）。"""
    with closing(db()) as conn:
        _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_nodes WHERE id = ? AND task_id = ? AND owner = ?",
            (node_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到该主线问题节点。", 404)
        node = _row_to_node(row)
    msgs = list(node.get("messages") or [])
    if not msgs:
        return node, None, []
    last_user_idx = -1
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get("role") == "user":
            last_user_idx = i
            break
    if last_user_idx < 0:
        return node, None, []
    return node, msgs[last_user_idx], msgs[:last_user_idx]


def replace_node_tail_assistant(
    owner: str,
    task_id: str,
    node_id: str,
    assistant_msg: dict[str, Any],
    *,
    learner_note_delta: str = "",
) -> dict[str, Any]:
    """原地替换主线节点最后一轮 AI 回复。"""
    now = _now()
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        t = _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_nodes WHERE id = ? AND task_id = ? AND owner = ?",
            (node_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到该主线问题节点。", 404)
        msgs = _jload(row["messages_json"], [])
        last_user_idx = -1
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "user":
                last_user_idx = i
                break
        old_reply = next((m for m in msgs[last_user_idx + 1:] if m.get("role") == "assistant"), None)
        if old_reply and old_reply.get("id"):
            assistant_msg = {**assistant_msg, "exampleTurnId": old_reply.get("exampleTurnId") or old_reply["id"]}
        if last_user_idx < 0:
            msgs = [assistant_msg]
        else:
            msgs = msgs[: last_user_idx + 1] + [assistant_msg]
        next_status = "learning" if row["status"] == "pending" else row["status"]
        conn.execute(
            "UPDATE learn_nodes SET messages_json = ?, status = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(msgs), next_status, now, node_id, owner),
        )
        notes = t["learner_notes"]
        delta = sanitize_learner_note(learner_note_delta)
        if delta:
            notes = merge_learner_notes(notes, delta)
        conn.execute(
            "UPDATE learn_tasks SET learner_notes = ?, updated = ? WHERE id = ? AND owner = ?",
            (notes, now, task_id, owner),
        )
        updated = conn.execute("SELECT * FROM learn_nodes WHERE id = ? AND owner = ?", (node_id, owner)).fetchone()
        return _row_to_node(updated)


def update_thread_status(
    owner: str,
    task_id: str,
    thread_id: str,
    *,
    status: str,
    takeaway: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    if status not in VALID_THREAD_STATUS:
        raise LearnError("追问状态只能是 active、resolved（回到原处）或 parked（暂存以后）。")
    now = _now()
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_threads WHERE id = ? AND task_id = ? AND owner = ?",
            (thread_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到这条追问记录。", 404)
        next_takeaway = takeaway.strip()[:240] if takeaway is not None else row["takeaway"]
        next_title = title.strip()[:120] if title is not None else row["title"]
        conn.execute(
            "UPDATE learn_threads SET status = ?, takeaway = ?, title = ?, updated = ? WHERE id = ? AND owner = ?",
            (status, next_takeaway, next_title, now, thread_id, owner),
        )
        cursor = _jload(t["cursor_json"], {})
        if status in ("resolved", "parked") and cursor.get("threadId") == thread_id:
            cursor["threadId"] = ""
            # 原位返回：恢复到锚定的主线节点或例题原步骤
            if row["anchor_type"] == "example":
                cursor["view"] = "example"
                cursor["exampleId"] = row["anchor_id"]
                cursor["scrollBlockId"] = row["anchor_block"]
            elif row["anchor_type"] == "node":
                cursor["view"] = "node"
                cursor["nodeId"] = row["anchor_id"]
                cursor["scrollBlockId"] = row["anchor_block"]
            elif row["anchor_type"] == "synthesis":
                cursor["view"] = "review"
                cursor["scrollBlockId"] = row["anchor_block"]
        elif status == "active":
            cursor["threadId"] = thread_id
        conn.execute(
            "UPDATE learn_tasks SET cursor_json = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(cursor), now, task_id, owner),
        )
        updated = conn.execute("SELECT * FROM learn_threads WHERE id = ? AND owner = ?", (thread_id, owner)).fetchone()
        return _row_to_thread(updated)


def create_example(
    owner: str,
    task_id: str,
    *,
    node_id: str = "",
    message_id: str = "",
    thread_id: str = "",
    intent: str,
    source_chunk_id: str = "",
    variant_reason: str = "",
    title: str,
    stem: str,
    steps: list[dict[str, Any]],
    learning_source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if intent not in VALID_EXAMPLE_INTENTS:
        raise LearnError("例题学习意图只能是 demo / guided / self。")
    ex_id = _gen_id("lex")
    now = _now()
    # demo（讲给我看）直接展开全部步骤；guided 默认展示第 1 步引导（current_step=0）；self 先只看题干（current_step=-1）
    init_step = len(steps) - 1 if intent == "demo" else (0 if intent == "guided" else -1)
    init_status = "completed" if intent == "demo" else "in_progress"
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        conn.execute(
            """INSERT INTO learn_examples
               (id, task_id, node_id, message_id, thread_id, owner, intent, source_chunk_id, variant_reason,
                title, stem, steps_json, current_step, dialogue_json, status, created, updated, scope_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?)""",
            (
                ex_id,
                task_id,
                node_id,
                message_id,
                thread_id,
                owner,
                intent,
                source_chunk_id,
                variant_reason.strip()[:240],
                title.strip()[:160],
                stem.strip()[:4000],
                _jdump(steps),
                init_step,
                init_status,
                now,
                now,
                _jdump(learning_source or {}),
            ),
        )
        if message_id:
            conn.execute("UPDATE learn_tasks SET updated = ? WHERE id = ? AND owner = ?", (now, task_id, owner))
        else:
            cursor = _jload(t["cursor_json"], {})
            cursor.update(
                {"view": "example", "exampleId": ex_id, "exampleStep": max(0, init_step), "threadId": ""}
            )
            conn.execute(
                "UPDATE learn_tasks SET cursor_json = ?, updated = ? WHERE id = ? AND owner = ?",
                (_jdump(cursor), now, task_id, owner),
            )
        row = conn.execute("SELECT * FROM learn_examples WHERE id = ? AND owner = ?", (ex_id, owner)).fetchone()
        return _row_to_example(row)


def get_example(owner: str, task_id: str, ex_id: str) -> dict[str, Any]:
    with closing(db()) as conn:
        _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_examples WHERE id = ? AND task_id = ? AND owner = ?",
            (ex_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到这道例题。", 404)
        return _row_to_example(row)


def update_example_progress(
    owner: str,
    task_id: str,
    ex_id: str,
    *,
    current_step: int | None = None,
    new_dialogue: list[dict[str, Any]] | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    now = _now()
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        row = conn.execute(
            "SELECT * FROM learn_examples WHERE id = ? AND task_id = ? AND owner = ?",
            (ex_id, task_id, owner),
        ).fetchone()
        if not row:
            raise LearnError("找不到这道例题。", 404)
        steps = _jload(row["steps_json"], [])
        dialogue = _jload(row["dialogue_json"], [])
        if new_dialogue:
            dialogue.extend(new_dialogue)
        next_step = int(row["current_step"]) if current_step is None else min(len(steps) - 1, max(-1, current_step))
        next_status = status or (
            "completed" if current_step is not None and steps and next_step >= len(steps) - 1 else row["status"]
        )
        conn.execute(
            "UPDATE learn_examples SET current_step = ?, dialogue_json = ?, status = ?, updated = ? WHERE id = ? AND owner = ?",
            (next_step, _jdump(dialogue), next_status, now, ex_id, owner),
        )
        cursor = _jload(t["cursor_json"], {})
        cursor.update({"view": "example", "exampleId": ex_id, "exampleStep": max(0, next_step)})
        conn.execute(
            "UPDATE learn_tasks SET cursor_json = ?, updated = ? WHERE id = ? AND owner = ?",
            (_jdump(cursor), now, task_id, owner),
        )
        updated = conn.execute("SELECT * FROM learn_examples WHERE id = ? AND owner = ?", (ex_id, owner)).fetchone()
        return _row_to_example(updated)


def save_synthesis(
    owner: str,
    task_id: str,
    *,
    kind: str,
    instruction: str,
    sections: list[dict[str, Any]],
    cheat_sheet: str = "",
) -> dict[str, Any]:
    if kind not in ("chapter_guide", "point_card"):
        raise LearnError("无效的整理文档类型。")
    sy_id = _gen_id("lsy")
    now = _now()
    with closing(db()) as conn, conn:
        t = _require_task_row(conn, owner, task_id)
        conn.execute(
            """INSERT INTO learn_syntheses
               (id, task_id, owner, kind, instruction, sections_json, cheat_sheet, created, updated)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (sy_id, task_id, owner, kind, instruction.strip()[:1000], _jdump(sections), cheat_sheet.strip()[:4000], now, now),
        )
        cursor = _jload(t["cursor_json"], {})
        cursor["view"] = "review"
        conn.execute(
            "UPDATE learn_tasks SET cursor_json = ?, status = 'completed', updated = ? WHERE id = ? AND owner = ?",
            (_jdump(cursor), now, task_id, owner),
        )
        row = conn.execute("SELECT * FROM learn_syntheses WHERE id = ? AND owner = ?", (sy_id, owner)).fetchone()
        return _row_to_synthesis(row)


# ---------------------------------------------------------------------------
# 笔记体系：笔记库 → 子笔记库 → 笔记本 → 便签条
#
# 为什么做成四级：用户收东西时的自然分类是「学科 → 章节/专题 → 用途 → 单条」。
# 少一级（比如把「课堂笔记」和「错题」平铺在一起）找东西就只能靠搜，
# 而学习笔记恰恰是「以后想起来要翻」的东西，找不到等于没记。
#
# 但四级不该成为负担：第一次写笔记时自动建好「我的笔记库 / 默认分区 / 随手记」，
# 用户什么都不用选就能直接记；等真的需要分门别类了再去建目录。
# ---------------------------------------------------------------------------

NOTE_LEVELS = ("library", "shelf", "book")
_NOTE_FOLDER_TABLE: dict[str, tuple[str, str | None]] = {
    "library": ("learn_note_libraries", None),
    "shelf": ("learn_note_shelves", "library_id"),
    "book": ("learn_note_books", "shelf_id"),
}
_NOTE_FOLDER_PREFIX = {"library": "nlib", "shelf": "nsh", "book": "nbk"}
_NOTE_FOLDER_LABEL = {"library": "笔记库", "shelf": "子笔记库", "book": "笔记本"}

DEFAULT_NOTE_LIBRARY = "我的笔记库"
DEFAULT_NOTE_SHELF = "默认分区"
DEFAULT_NOTE_BOOK = "随手记"

_NOTE_CONTENT_LIMIT = 200_000
_NOTE_BLOCKS_LIMIT = 400_000


def _note_folder_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "seq": int(row["seq"]),
        "created": int(row["created"]),
        "updated": int(row["updated"]),
    }


def _note_row(row: sqlite3.Row) -> dict[str, Any]:
    # 老库可能还没有 blocks 列（init 之前被读到的极端情况），用 keys() 兜一下
    keys = row.keys()
    return {
        "id": str(row["id"]),
        "bookId": str(row["book_id"]),
        "shelfId": str(row["shelf_id"] or "") if "shelf_id" in keys else "",
        "kind": str(row["kind"]) if "kind" in keys else "sticky",
        "title": str(row["title"]),
        "content": str(row["content"]),
        "blocks": str(row["blocks"]) if "blocks" in keys else "",
        "tags": str(row["tags"]),
        "pinned": bool(row["pinned"]),
        "taskId": str(row["task_id"]),
        "nodeId": str(row["node_id"]),
        "threadId": str(row["thread_id"]),
        "sourceLabel": str(row["source_label"]),
        "created": int(row["created"]),
        "updated": int(row["updated"]),
        "revision": int(row["revision"]) if "revision" in keys else 1,
    }


def _require_note_folder(
    conn: sqlite3.Connection, owner: str, level: str, folder_id: str
) -> sqlite3.Row:
    """按层级取一个目录行；不存在或不属于该用户一律 404（不泄露他人目录是否存在）。"""
    if level not in _NOTE_FOLDER_TABLE:
        raise LearnError("无效的笔记目录层级。")
    table, _parent = _NOTE_FOLDER_TABLE[level]
    row = conn.execute(
        f"SELECT * FROM {table} WHERE id = ? AND owner = ?", (folder_id, owner)
    ).fetchone()
    if not row:
        raise LearnError(f"找不到这个{_NOTE_FOLDER_LABEL[level]}，或无权访问。", 404)
    return row


def _next_note_seq(conn: sqlite3.Connection, table: str, owner: str, parent_col: str | None, parent_id: str) -> int:
    if parent_col is None:
        row = conn.execute(
            f"SELECT COALESCE(MAX(seq), 0) AS m FROM {table} WHERE owner = ?", (owner,)
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT COALESCE(MAX(seq), 0) AS m FROM {table} WHERE owner = ? AND {parent_col} = ?",
            (owner, parent_id),
        ).fetchone()
    return int(row["m"]) + 1


def _book_for_note_shelf(conn: sqlite3.Connection, owner: str, shelf_id: str) -> str:
    """Resolve the storage location without creating a visible document."""
    _require_note_folder(conn, owner, "shelf", shelf_id)
    row = conn.execute(
        "SELECT id FROM learn_note_books WHERE owner = ? AND shelf_id = ? ORDER BY seq, created, id LIMIT 1",
        (owner, shelf_id),
    ).fetchone()
    if row:
        return str(row["id"])
    book_id = _gen_id("nbk")
    now = _now()
    conn.execute("""INSERT INTO learn_note_books (id, owner, shelf_id, name, seq, created, updated)
                    VALUES (?, ?, ?, ?, 1, ?, ?)""", (book_id, owner, shelf_id, DEFAULT_NOTE_BOOK, now, now))
    return book_id


def ensure_default_note_path(owner: str) -> dict[str, str]:
    """保证该用户至少有一条「能直接往里写」的路径，返回 `{libraryId, shelfId, bookId}`。

    第一次写笔记不该先逼用户建目录——那是最容易让人放弃的一步。

    这里逐层兜底，而不是「没有笔记本就新建三层」：
      · 已有笔记本 → 直接用最早建的那个；
      · 只有子笔记库（用户刚建完库还没建本）→ 在这个子库里补一个「随手记」，
        不能把他丢回「请先选笔记本」的死路——精通侧栏里根本没有建本的入口；
      · 只有笔记库 → 补「默认分区 / 随手记」；
      · 什么都没有 → 建完整三层。
    关键是不能在用户已有自己的目录时再造一个「我的笔记库」出来，
    那等于每次打开笔记页都往他的分类里塞垃圾。
    """
    now = _now()
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, shelf_id FROM learn_note_books WHERE owner = ? ORDER BY created ASC, seq ASC LIMIT 1",
            (owner,),
        ).fetchone()
        if row:
            book_id = str(row["id"])
            shelf_id = str(row["shelf_id"])
            sh = conn.execute(
                "SELECT library_id FROM learn_note_shelves WHERE id = ? AND owner = ?", (shelf_id, owner)
            ).fetchone()
            return {"libraryId": str(sh["library_id"]) if sh else "", "shelfId": shelf_id, "bookId": book_id}

        shelf = conn.execute(
            "SELECT id, library_id FROM learn_note_shelves WHERE owner = ? ORDER BY created ASC, seq ASC LIMIT 1",
            (owner,),
        ).fetchone()
        if shelf:
            shelf_id = str(shelf["id"])
            book_id = _gen_id(_NOTE_FOLDER_PREFIX["book"])
            seq = _next_note_seq(conn, "learn_note_books", owner, "shelf_id", shelf_id)
            conn.execute(
                "INSERT INTO learn_note_books (id, owner, shelf_id, name, seq, created, updated)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (book_id, owner, shelf_id, DEFAULT_NOTE_BOOK, seq, now, now),
            )
            return {"libraryId": str(shelf["library_id"]), "shelfId": shelf_id, "bookId": book_id}

        lib = conn.execute(
            "SELECT id FROM learn_note_libraries WHERE owner = ? ORDER BY created ASC, seq ASC LIMIT 1",
            (owner,),
        ).fetchone()
        if lib:
            lib_id = str(lib["id"])
            shelf_id = _gen_id(_NOTE_FOLDER_PREFIX["shelf"])
            book_id = _gen_id(_NOTE_FOLDER_PREFIX["book"])
            conn.execute(
                "INSERT INTO learn_note_shelves (id, owner, library_id, name, seq, created, updated)"
                " VALUES (?, ?, ?, ?, 1, ?, ?)",
                (shelf_id, owner, lib_id, DEFAULT_NOTE_SHELF, now, now),
            )
            conn.execute(
                "INSERT INTO learn_note_books (id, owner, shelf_id, name, seq, created, updated)"
                " VALUES (?, ?, ?, ?, 1, ?, ?)",
                (book_id, owner, shelf_id, DEFAULT_NOTE_BOOK, now, now),
            )
            return {"libraryId": lib_id, "shelfId": shelf_id, "bookId": book_id}

        lib_id = _gen_id(_NOTE_FOLDER_PREFIX["library"])
        shelf_id = _gen_id(_NOTE_FOLDER_PREFIX["shelf"])
        book_id = _gen_id(_NOTE_FOLDER_PREFIX["book"])
        conn.execute(
            "INSERT INTO learn_note_libraries (id, owner, name, seq, created, updated) VALUES (?, ?, ?, 1, ?, ?)",
            (lib_id, owner, DEFAULT_NOTE_LIBRARY, now, now),
        )
        conn.execute(
            "INSERT INTO learn_note_shelves (id, owner, library_id, name, seq, created, updated) VALUES (?, ?, ?, ?, 1, ?, ?)",
            (shelf_id, owner, lib_id, DEFAULT_NOTE_SHELF, now, now),
        )
        conn.execute(
            "INSERT INTO learn_note_books (id, owner, shelf_id, name, seq, created, updated) VALUES (?, ?, ?, ?, 1, ?, ?)",
            (book_id, owner, shelf_id, DEFAULT_NOTE_BOOK, now, now),
        )
        return {"libraryId": lib_id, "shelfId": shelf_id, "bookId": book_id}


def note_tree(owner: str) -> dict[str, Any]:
    """整棵笔记树 + 每个笔记本的便签数 + 总计。前端一次拉全，切目录不再请求。

    这里**不**顺手创建默认目录：读接口不该有副作用。
    早先版本在这里调 `ensure_default_note_path`，结果是用户刚建好自己的「电路原理」，
    响应里就被塞进一个「默认分区 / 随手记」——读一次多一层垃圾，删都删不干净。
    默认路径改由「真正要写笔记」的路径（create_note）按需生长。
    """
    with closing(db()) as conn:
        libs = conn.execute(
            "SELECT * FROM learn_note_libraries WHERE owner = ? ORDER BY seq ASC, created ASC", (owner,)
        ).fetchall()
        shelves = conn.execute(
            "SELECT * FROM learn_note_shelves WHERE owner = ? ORDER BY seq ASC, created ASC", (owner,)
        ).fetchall()
        books = conn.execute(
            "SELECT * FROM learn_note_books WHERE owner = ? ORDER BY seq ASC, created ASC", (owner,)
        ).fetchall()
        counts = {
            str(r["book_id"]): int(r["n"])
            for r in conn.execute(
                "SELECT book_id, COUNT(*) AS n FROM learn_notes WHERE owner = ? GROUP BY book_id", (owner,)
            ).fetchall()
        }
        total = int(
            conn.execute("SELECT COUNT(*) AS n FROM learn_notes WHERE owner = ?", (owner,)).fetchone()["n"]
        )

    shelf_map: dict[str, list[dict[str, Any]]] = {}
    for b in books:
        shelf_map.setdefault(str(b["shelf_id"]), []).append(
            {**_note_folder_row(b), "noteCount": counts.get(str(b["id"]), 0)}
        )
    lib_shelves: dict[str, list[dict[str, Any]]] = {}
    for s in shelves:
        books = shelf_map.get(str(s["id"]), [])
        lib_shelves.setdefault(str(s["library_id"]), []).append(
            {**_note_folder_row(s), "books": books, "noteCount": sum(book["noteCount"] for book in books)}
        )

    tree = []
    for lb in libs:
        kids = lib_shelves.get(str(lb["id"]), [])
        tree.append(
            {
                **_note_folder_row(lb),
                "shelves": kids,
                "noteCount": sum(sh["noteCount"] for sh in kids),
            }
        )
    return {"libraries": tree, "total": total, "owner": owner}


def create_note_folder(owner: str, level: str, parent_id: str, name: str) -> dict[str, Any]:
    clean = (name or "").strip()
    if not clean:
        raise LearnError("请给这个目录起个名字。")
    if len(clean) > 60:
        raise LearnError("目录名最多 60 个字。")
    if level not in _NOTE_FOLDER_TABLE:
        raise LearnError("无效的笔记目录层级。")
    table, parent_col = _NOTE_FOLDER_TABLE[level]
    now = _now()
    with closing(db()) as conn, conn:
        if parent_col is not None:
            if not parent_id:
                raise LearnError(f"请先指定这个{_NOTE_FOLDER_LABEL[level]}要放在哪里。")
            parent_level = "library" if level == "shelf" else "shelf"
            _require_note_folder(conn, owner, parent_level, parent_id)
        seq = _next_note_seq(conn, table, owner, parent_col, parent_id)
        fid = _gen_id(_NOTE_FOLDER_PREFIX[level])
        if parent_col is None:
            conn.execute(
                f"INSERT INTO {table} (id, owner, name, seq, created, updated) VALUES (?, ?, ?, ?, ?, ?)",
                (fid, owner, clean, seq, now, now),
            )
        else:
            conn.execute(
                f"INSERT INTO {table} (id, owner, {parent_col}, name, seq, created, updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (fid, owner, parent_id, clean, seq, now, now),
            )
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ? AND owner = ?", (fid, owner)).fetchone()
        return _note_folder_row(row)


def rename_note_folder(owner: str, level: str, folder_id: str, name: str) -> dict[str, Any]:
    clean = (name or "").strip()
    if not clean:
        raise LearnError("目录名不能为空。")
    if len(clean) > 60:
        raise LearnError("目录名最多 60 个字。")
    table, _parent = _NOTE_FOLDER_TABLE[level] if level in _NOTE_FOLDER_TABLE else (None, None)
    if not table:
        raise LearnError("无效的笔记目录层级。")
    now = _now()
    with closing(db()) as conn, conn:
        _require_note_folder(conn, owner, level, folder_id)
        conn.execute(
            f"UPDATE {table} SET name = ?, updated = ? WHERE id = ? AND owner = ?",
            (clean, now, folder_id, owner),
        )
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ? AND owner = ?", (folder_id, owner)).fetchone()
        return _note_folder_row(row)


def move_note_folder(owner: str, level: str, folder_id: str, parent_id: str) -> dict[str, Any]:
    """把子笔记库挪到另一个笔记库、或把笔记本挪到另一个子笔记库。"""
    if level not in ("shelf", "book"):
        raise LearnError("笔记库是最外层，不能再移动。")
    table, parent_col = _NOTE_FOLDER_TABLE[level]
    parent_level = "library" if level == "shelf" else "shelf"
    now = _now()
    with closing(db()) as conn, conn:
        _require_note_folder(conn, owner, level, folder_id)
        _require_note_folder(conn, owner, parent_level, parent_id)
        seq = _next_note_seq(conn, table, owner, parent_col, parent_id)
        conn.execute(
            f"UPDATE {table} SET {parent_col} = ?, seq = ?, updated = ? WHERE id = ? AND owner = ?",
            (parent_id, seq, now, folder_id, owner),
        )
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ? AND owner = ?", (folder_id, owner)).fetchone()
        return _note_folder_row(row)


def delete_note_folder(owner: str, level: str, folder_id: str) -> dict[str, int]:
    """删除一个目录连同其下全部内容。返回删掉的便签数，前端据此如实告知用户。"""
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_note_folder(conn, owner, level, folder_id)
        book_ids: list[str] = []
        if level == "book":
            book_ids = [folder_id]
        elif level == "shelf":
            book_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM learn_note_books WHERE owner = ? AND shelf_id = ?", (owner, folder_id)
                ).fetchall()
            ]
        else:
            shelf_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM learn_note_shelves WHERE owner = ? AND library_id = ?", (owner, folder_id)
                ).fetchall()
            ]
            for sid in shelf_ids:
                book_ids.extend(
                    str(r["id"])
                    for r in conn.execute(
                        "SELECT id FROM learn_note_books WHERE owner = ? AND shelf_id = ?", (owner, sid)
                    ).fetchall()
                )

        deleted_notes = 0
        for bid in book_ids:
            for row in conn.execute("SELECT * FROM learn_notes WHERE owner = ? AND book_id = ?", (owner, bid)).fetchall():
                _archive_note(conn, owner, row, "delete")
            cur = conn.execute("DELETE FROM learn_notes WHERE owner = ? AND book_id = ?", (owner, bid))
            deleted_notes += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.execute("DELETE FROM learn_note_books WHERE owner = ? AND id = ?", (owner, bid))
        if level in ("library", "shelf"):
            shelf_ids = [
                str(r["id"])
                for r in conn.execute(
                    ("SELECT id FROM learn_note_shelves WHERE owner = ? AND library_id = ?"
                     if level == "library"
                     else "SELECT id FROM learn_note_shelves WHERE owner = ? AND id = ?"),
                    (owner, folder_id),
                ).fetchall()
            ]
            for sid in shelf_ids:
                conn.execute("DELETE FROM learn_note_shelves WHERE owner = ? AND id = ?", (owner, sid))
        if level == "library":
            conn.execute("DELETE FROM learn_note_libraries WHERE owner = ? AND id = ?", (owner, folder_id))
        return {"deletedNotes": deleted_notes}


def note_title_from_body(text: str, limit: int = 60) -> str:
    """从正文里摘一个能看的标题。

    不能直接拿第一行：笔记正文常以 `> **一句话**：…` 或 `- ` 开头，
    原样截断会得到「一句话**：受控源不能置零。」这种带标记的标题，列表里很难看。
    """
    first = ""
    for ln in str(text or "").splitlines():
        cand = ln.strip().lstrip("#>-*+ \t")
        if cand:
            first = cand
            break
    return re.sub(r"[*_`~]+", "", first).strip()[:limit]


def create_note(
    owner: str,
    *,
    request_id: str = "",
    book_id: str = "",
    shelf_id: str = "",
    kind: str = "sticky",
    title: str = "",
    content: str = "",
    blocks: str = "",
    tags: str = "",
    task_id: str = "",
    node_id: str = "",
    thread_id: str = "",
    source_label: str = "",
) -> dict[str, Any]:
    """新建便签。

    `blocks`（块结构 JSON）是块编辑器的权威数据，给了它就以它为准派生 `content`——
    两份数据各写各的迟早对不上，只能让一份说话。
    只传 Markdown 的来源会在编辑器打开时解析成块。
    """
    if kind not in ("notebook", "sticky"):
        raise LearnError("无效的笔记类型。")
    if len(blocks) > _NOTE_BLOCKS_LIMIT:
        raise LearnError("这条笔记的块内容太长了，请拆成几条。")
    try:
        raw_blocks = learn_blocks.blocks_to_markdown(blocks) if blocks else ""
    except learn_blocks.BlockError as exc:
        raise LearnError(str(exc)) from exc
    body = (raw_blocks if blocks else (content or "")).strip()
    head = (title or "").strip()
    if not body and not head and not (blocks and learn_blocks.has_comments(blocks)):
        raise LearnError("笔记还是空的，写点东西再保存吧。")
    if len(body) > _NOTE_CONTENT_LIMIT:
        raise LearnError("这条笔记太长了，请拆成几条。")
    now = _now()
    # Reuse the same ID when the first POST committed but its response was lost.
    nid = f"note_{hashlib.sha256(f'{owner}:{request_id}'.encode()).hexdigest()[:32]}" if request_id else _gen_id("note")
    # 没指定放哪就落进默认笔记本：随手记的前提是"不用先做决定"。
    # 这一步要在开写事务之前算完——它自己会建默认目录，跟外层事务抢写锁容易撞 busy。
    if not book_id and not shelf_id:
        if request_id:
            with closing(db()) as conn:
                existing = _note_for_retried_create(conn, owner, nid)
                if existing:
                    return _note_row(existing)
        book_id = ensure_default_note_path(owner)["bookId"]
    with closing(db()) as conn, conn:
        if shelf_id or request_id:
            conn.execute("BEGIN IMMEDIATE")
        if request_id:
            existing = _note_for_retried_create(conn, owner, nid)
            if existing:
                return _note_row(existing)
        if shelf_id:
            book_id = _book_for_note_shelf(conn, owner, shelf_id)
        else:
            _require_note_folder(conn, owner, "book", book_id)
        conn.execute(
            """INSERT INTO learn_notes
               (id, owner, book_id, title, content, blocks, tags, pinned, task_id, node_id, thread_id, source_label, created, updated, kind)
               VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
            (
                nid,
                owner,
                book_id,
                head[:200] or note_title_from_body(body) or "未命名笔记",
                body,
                (blocks or "").strip(),
                (tags or "").strip()[:200],
                task_id or "",
                node_id or "",
                thread_id or "",
                (source_label or "").strip()[:200],
                now,
                now,
                kind,
            ),
        )
        return _note_row(_require_note_row(conn, owner, nid))


def _note_for_retried_create(conn: sqlite3.Connection, owner: str, note_id: str) -> sqlite3.Row | None:
    row = _find_note_row(conn, owner, note_id)
    if not row and conn.execute(
        "SELECT 1 FROM learn_note_history WHERE owner = ? AND note_id = ? LIMIT 1", (owner, note_id)
    ).fetchone():
        raise LearnError("之前保存的笔记已被删除，请从回收站恢复或另存副本。", 409)
    return row


def get_note(owner: str, note_id: str) -> dict[str, Any]:
    with closing(db()) as conn:
        return _note_row(_require_note_row(conn, owner, note_id))


def update_note(
    owner: str,
    note_id: str,
    *,
    title: str | None = None,
    content: str | None = None,
    blocks: str | None = None,
    tags: str | None = None,
    pinned: bool | None = None,
    book_id: str | None = None,
    shelf_id: str | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    fields: list[str] = []
    params: list[Any] = []
    if title is not None:
        fields.append("title = ?")
        params.append(title.strip()[:200])
    if blocks is not None:
        # 块是权威数据：给了块就用块派生正文，`content` 由后端算，前端不必也不该自己拼。
        if len(blocks) > _NOTE_BLOCKS_LIMIT:
            raise LearnError("这条笔记的块内容太长了，请拆成几条。")
        try:
            derived = learn_blocks.blocks_to_markdown(blocks)
        except learn_blocks.BlockError as exc:
            raise LearnError(str(exc)) from exc
        if len(derived) > _NOTE_CONTENT_LIMIT:
            raise LearnError("这条笔记太长了，请拆成几条。")
        fields.append("content = ?")
        params.append(derived)
        fields.append("blocks = ?")
        params.append((blocks or "").strip())
    elif content is not None:
        # 只给了 Markdown：把旧的块结构清掉，
        # 否则下次在编辑器里打开会看到一份过期的块——正文和显示对不上是最容易让人不信任的 bug。
        if len(content) > _NOTE_CONTENT_LIMIT:
            raise LearnError("这条笔记太长了，请拆成几条。")
        fields.append("content = ?")
        params.append(content)
        fields.append("blocks = ''")
    if tags is not None:
        fields.append("tags = ?")
        params.append(tags.strip()[:200])
    if pinned is not None:
        fields.append("pinned = ?")
        params.append(1 if pinned else 0)
    if not fields and book_id is None and shelf_id is None:
        raise LearnError("没有要保存的改动。")
    now = _now()
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = _require_note_row(conn, owner, note_id)
        if expected_revision is not None and int(previous["revision"]) != expected_revision:
            raise LearnError("这条笔记已在另一处更新。你的改动已保留，请另存副本或重新打开最新版本。", 409)
        if shelf_id is not None:
            book_id = previous["book_id"] if shelf_id == previous["shelf_id"] else _book_for_note_shelf(conn, owner, shelf_id)
        if book_id is not None:
            _require_note_folder(conn, owner, "book", book_id)
            fields.append("book_id = ?")
            params.append(book_id)
        fields.append("updated = ?")
        params.append(now)
        fields.append("revision = revision + 1")
        _archive_note(conn, owner, previous, "edit")
        params.extend([note_id, owner])
        conn.execute(f"UPDATE learn_notes SET {', '.join(fields)} WHERE id = ? AND owner = ?", params)
        return _note_row(_require_note_row(conn, owner, note_id))


def _find_note_row(conn: sqlite3.Connection, owner: str, note_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT n.*, b.shelf_id FROM learn_notes n LEFT JOIN learn_note_books b
           ON b.owner = n.owner AND b.id = n.book_id WHERE n.id = ? AND n.owner = ?""",
        (note_id, owner),
    ).fetchone()


def _require_note_row(conn: sqlite3.Connection, owner: str, note_id: str) -> sqlite3.Row:
    row = _find_note_row(conn, owner, note_id)
    if not row:
        raise LearnError("找不到这条笔记，或无权访问。", 404)
    return row


def delete_note(owner: str, note_id: str, *, expected_revision: int | None = None) -> dict[str, Any]:
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _require_note_row(conn, owner, note_id)
        if expected_revision is not None and int(row["revision"]) != expected_revision:
            raise LearnError("笔记已在另一处更新，请刷新后再删除。", 409)
        _archive_note(conn, owner, row, "delete")
        conn.execute("DELETE FROM learn_notes WHERE id = ? AND owner = ?", (note_id, owner))
    return {"ok": True}


def _archive_note(conn: sqlite3.Connection, owner: str, row: sqlite3.Row, reason: str) -> None:
    conn.execute("INSERT INTO learn_note_history(owner,note_id,snapshot,reason,created) VALUES(?,?,?,?,?)",
                 (owner, row["id"], _jdump(_note_row(row)), reason, _now()))
    # Each note keeps its latest 30 versions, including a deletion snapshot.
    conn.execute("""DELETE FROM learn_note_history WHERE owner=? AND note_id=? AND id NOT IN
                    (SELECT id FROM learn_note_history WHERE owner=? AND note_id=? ORDER BY id DESC LIMIT 30)""",
                 (owner, row["id"], owner, row["id"]))


def note_history(owner: str, note_id: str = "", offset: int = 0) -> dict[str, Any]:
    with closing(db()) as conn:
        if note_id:
            rows = conn.execute("SELECT * FROM learn_note_history WHERE owner=? AND note_id=? ORDER BY id DESC LIMIT 30", (owner, note_id)).fetchall()
        else:
            rows = conn.execute("""SELECT h.* FROM learn_note_history h WHERE h.owner=? AND h.reason='delete'
                AND NOT EXISTS(SELECT 1 FROM learn_notes n WHERE n.owner=h.owner AND n.id=h.note_id)
                AND h.id=(SELECT MAX(h2.id) FROM learn_note_history h2 WHERE h2.owner=h.owner AND h2.note_id=h.note_id)
                ORDER BY h.id DESC LIMIT 101 OFFSET ?""", (owner, max(0, offset))).fetchall()
        current = conn.execute("SELECT revision FROM learn_notes WHERE owner=? AND id=?", (owner, note_id)).fetchone()
    more = not note_id and len(rows) > 100
    return {"versions": [{"id": r["id"], "noteId": r["note_id"], "created": r["created"], "reason": r["reason"],
                           "note": _jload(r["snapshot"], {})} for r in rows[:100]],
            "currentRevision": int(current[0]) if current else 0, "hasMore": more, "nextOffset": offset + min(len(rows), 100)}


def restore_note_version(owner: str, history_id: int, expected_revision: int) -> dict[str, Any]:
    with closing(db()) as conn:
        row = conn.execute("SELECT snapshot FROM learn_note_history WHERE owner=? AND id=?", (owner, history_id)).fetchone()
    if not row:
        raise LearnError("找不到这个历史版本，或无权访问。", 404)
    note = _jload(row[0], {})
    # A deleted notebook may no longer exist. Restore the note into an available notebook.
    book_id = note["bookId"]
    with closing(db()) as conn:
        exists = conn.execute("SELECT 1 FROM learn_note_books WHERE owner=? AND id=?", (owner, book_id)).fetchone()
    if not exists:
        book_id = ensure_default_note_path(owner)["bookId"]
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM learn_notes WHERE owner=? AND id=?", (owner, note["id"])).fetchone()
        revision = int(current["revision"]) if current else 0
        if revision != expected_revision:
            raise LearnError("笔记状态已变化，请重新打开历史记录后恢复。", 409)
        _require_note_folder(conn, owner, "book", book_id)
        if current:
            _archive_note(conn, owner, current, "restore")
        else:
            latest = conn.execute(
                "SELECT snapshot FROM learn_note_history WHERE owner = ? AND note_id = ? ORDER BY id DESC LIMIT 1",
                (owner, note["id"]),
            ).fetchone()
            if latest:
                revision = int(_jload(latest["snapshot"], {}).get("revision", 1))
        revision = max(revision, int(note.get("revision", 1))) + 1
        values = (
            book_id, note["title"], note["content"], note.get("blocks", ""), note.get("tags", ""),
            int(note.get("pinned", False)), note.get("taskId", ""), note.get("nodeId", ""),
            note.get("threadId", ""), note.get("sourceLabel", ""), note["created"], _now(), revision,
            note.get("kind", "sticky"), note["id"], owner,
        )
        if current:
            conn.execute(
                """UPDATE learn_notes SET book_id = ?, title = ?, content = ?, blocks = ?, tags = ?,
                   pinned = ?, task_id = ?, node_id = ?, thread_id = ?, source_label = ?, created = ?,
                   updated = ?, revision = ?, kind = ? WHERE id = ? AND owner = ?""",
                values,
            )
        else:
            conn.execute(
                """INSERT INTO learn_notes (book_id, title, content, blocks, tags, pinned, task_id,
                   node_id, thread_id, source_label, created, updated, revision, kind, id, owner)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                values,
            )
        return _note_row(_require_note_row(conn, owner, note["id"]))


def list_notes(
    owner: str, *, book_id: str = "", shelf_id: str = "", query: str = "",
    limit: int = 300, offset: int = 0, snapshot: str = "",
) -> dict[str, Any]:
    """按笔记本取便签；`query` 同时搜标题、正文与标签。

    带出「库/子库/笔记本」三级名字，前端就能显示面包屑——只给一个 bookId
    的话，用户看到便签却不知道它在哪一层，移动或整理时容易放错。
    """
    where = ["n.owner = ?"]
    params: list[Any] = [owner]
    if book_id:
        where.append("n.book_id = ?")
        params.append(book_id)
    if shelf_id:
        where.append("n.book_id IN (SELECT id FROM learn_note_books WHERE owner = n.owner AND shelf_id = ?)")
        params.append(shelf_id)
    q = (query or "").strip()
    if q:
        where.append("(n.title LIKE ? ESCAPE '!' OR n.content LIKE ? ESCAPE '!' OR n.tags LIKE ? ESCAPE '!')")
        literal = q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        like = f"%{literal}%"
        params.extend([like, like, like])
    sql = f"""
        SELECT n.*, b.name AS book_name, s.name AS shelf_name, s.id AS shelf_id,
               l.name AS library_name, l.id AS library_id
        FROM learn_notes AS n
        LEFT JOIN learn_note_books AS b ON b.id = n.book_id AND b.owner = n.owner
        LEFT JOIN learn_note_shelves AS s ON s.id = b.shelf_id AND s.owner = n.owner
        LEFT JOIN learn_note_libraries AS l ON l.id = s.library_id AND l.owner = n.owner
        WHERE {' AND '.join(where)}
        ORDER BY n.pinned DESC, n.updated DESC, n.id DESC
        LIMIT ? OFFSET ?
    """
    filter_params = list(params)
    page_size = max(1, min(int(limit), 1000))
    params.extend([page_size, max(0, offset)])
    with closing(db()) as conn:
        conn.execute("BEGIN")
        total = conn.execute(f"SELECT COUNT(*) FROM learn_notes n WHERE {' AND '.join(where)}", filter_params).fetchone()[0]
        # Every edit, move, pin, and deletion archives the previous state.
        generation = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM learn_note_history WHERE owner = ?", (owner,)
        ).fetchone()[0]
        shelf_books = [
            row["id"] for row in conn.execute(
                "SELECT id FROM learn_note_books WHERE owner = ? AND shelf_id = ? ORDER BY id", (owner, shelf_id)
            )
        ] if shelf_id else []
        snapshot_state = _jdump([owner, book_id, shelf_id, q, total, generation, shelf_books])
        current_snapshot = hashlib.sha256(snapshot_state.encode()).hexdigest()[:32]
        if offset and snapshot and snapshot != current_snapshot:
            raise LearnError("笔记列表已更新，请重新加载。", 409)
        rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        item = _note_row(r)
        # 列表页不需要块结构：一条便签的 blocks 可能比正文大好几倍，
        # 一屏 300 条一起塞进响应里，只为显示两行摘要，不值。
        item.pop("blocks", None)
        item["bookName"] = str(r["book_name"] or "")
        item["shelfName"] = str(r["shelf_name"] or "")
        item["shelfId"] = str(r["shelf_id"] or "")
        item["libraryName"] = str(r["library_name"] or "")
        item["libraryId"] = str(r["library_id"] or "")
        out.append(item)
    return {"notes": out, "count": len(out), "total": total, "hasMore": offset + len(out) < total,
            "nextOffset": offset + len(out), "snapshot": current_snapshot}
