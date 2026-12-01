"""用户、临时密钥与身份令牌。

面向多用户的**最小**实现：两张表（users / invite_keys），密码用标准库 scrypt，
令牌仍然是无状态 HMAC——各子站本地验签即可，不回调中心、不建会话表。
这是刻意保留的性质：多一个中心校验点，就多一个能拖垮全站的地方。

令牌格式 `2.<uid>.<exp>.<ver>.<scope>.<mac>`：
- `uid`：用户 id（`u_xxx`），或以 `k` 开头的临时密钥会话
- `exp`：过期 unix 秒
- `ver`：凭证版本，改密码 / 强制下线时 +1，旧令牌立即失效（平台侧比对）
- `scope`：能进哪些工具，逗号分隔；`*` 表示全部。子站只认自己那一段
- `mac`：HMAC-SHA256(secret, "v2:uid:exp:ver:scope")[:40]

与旧版的关系：`exp.mac`（v1）只代表「共享口令已通过」，**不再被本平台当作身份**。
它继续发给 owner / admin，供 sudi、course、donelist 那些还没升级的子站使用；
普通成员只发 v2，避免顺手把私人站点的门也打开。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

DATA = Path(os.environ.get("DAYC_DATA", Path(__file__).resolve().parent / "data"))
DB = DATA / "users.db"

COOKIE_USER = "dayc_user"      # v2，带身份
COOKIE_LEGACY = "dayc_session"  # v1，只给未升级的子站用
TOKEN_VERSION = "v2"
DEFAULT_DAYS = 7

# 默认开放具备账号或箱级隔离的工具。
ORIGINAL_DEFAULT_TOOLS = ("drop", "memo", "fit", "schulte", "chou")
ACCOUNT_TOOLS = ("practice", "canvas")
DEFAULT_SCOPE = ",".join((*ORIGINAL_DEFAULT_TOOLS, *ACCOUNT_TOOLS))

# 去掉了 0 O 1 l I S 5 B 8 Z 2 G 6，手抄和口述时不容易串
CODE_ALPHABET = "ACDEFHJKMNPQRTUVWXY3479"
KEY_CODE_LEN = 4          # 临时密钥：4 组 → 形如 7KM2-9QXW
PICK_CODE_LEN = 6         # 取件码：6 位，纯大写无分隔

ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
ROLES = (ROLE_OWNER, ROLE_ADMIN, ROLE_MEMBER)

STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"

# 成员可创建自己的分组箱；访客可以查看已授权的箱子。
TIER_GUEST = "guest"
TIER_MEMBER = "member"
TIERS = (TIER_GUEST, TIER_MEMBER)
TIER_LABEL = {TIER_GUEST: "访客", TIER_MEMBER: "成员"}

KEY_KINDS = ("register", "login", "generic")
KEY_MAX_USES = 200
KEY_MAX_HOURS = 24 * 90

LEVELS = ("view", "download")
LEVEL_RANK = {"view": 1, "download": 2, "full": 3}


def shared_box_level(level: str | None) -> str:
    if level in LEVELS:
        return level
    return "download" if level in ("upload", "full") else ""


# --------------------------------------------------------------------------
# 存储
# --------------------------------------------------------------------------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id        TEXT PRIMARY KEY,
                name      TEXT NOT NULL UNIQUE,
                nickname  TEXT NOT NULL DEFAULT '',
                pwd       TEXT NOT NULL,
                role      TEXT NOT NULL DEFAULT 'member',
                status    TEXT NOT NULL DEFAULT 'active',
                scope     TEXT NOT NULL DEFAULT 'drop',
                tier      TEXT NOT NULL DEFAULT 'guest',
                ver       INTEGER NOT NULL DEFAULT 1,
                created   INTEGER NOT NULL,
                last_seen INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS invite_keys (
                code       TEXT PRIMARY KEY,
                kind       TEXT NOT NULL DEFAULT 'register',
                scope      TEXT NOT NULL DEFAULT '*',
                grants     TEXT NOT NULL DEFAULT '[]',
                max_uses   INTEGER NOT NULL DEFAULT 1,
                uses       INTEGER NOT NULL DEFAULT 0,
                expires    INTEGER NOT NULL,
                created_by TEXT NOT NULL DEFAULT '',
                created    INTEGER NOT NULL,
                note       TEXT NOT NULL DEFAULT '',
                revoked    INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_keys_created ON invite_keys(created DESC);

            CREATE TABLE IF NOT EXISTS audit (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                at      INTEGER NOT NULL,
                user_id TEXT NOT NULL DEFAULT '',
                action  TEXT NOT NULL,
                target  TEXT NOT NULL DEFAULT '',
                detail  TEXT NOT NULL DEFAULT '',
                ip      TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_audit_at ON audit(at DESC);

            CREATE TABLE IF NOT EXISTS tool_visibility (
                tool_key TEXT PRIMARY KEY,
                enabled  INTEGER,
                roles    TEXT
            );
            """
        )
        # 老库补列：以后再加字段都走这里，不要 DROP 重建
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "scope" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN scope TEXT NOT NULL DEFAULT 'drop'")
        if "tier" not in cols:
            # 默认按「访客」补，管理端可升为成员
            conn.execute("ALTER TABLE users ADD COLUMN tier TEXT NOT NULL DEFAULT 'guest'")
        # 主人和管理员永远有自己的空间
        conn.execute(
            "UPDATE users SET tier = ? WHERE role IN (?, ?) AND tier <> ?",
            (TIER_MEMBER, ROLE_OWNER, ROLE_ADMIN, TIER_MEMBER),
        )


# --------------------------------------------------------------------------
# 密码
# --------------------------------------------------------------------------
SCRYPT_N, SCRYPT_R, SCRYPT_P = 16384, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, hash_hex = (stored or "").split("$")
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p), dklen=len(hash_hex) // 2,
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------
# 令牌
# --------------------------------------------------------------------------
def _mac(secret: str, uid: str, exp: int, ver: int, scope: str) -> str:
    msg = f"{TOKEN_VERSION}:{uid}:{exp}:{ver}:{scope}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:40]


def make_token(secret: str, uid: str, scope: str = "*", days: int = DEFAULT_DAYS,
               ver: int = 1) -> tuple[str, int]:
    """返回 (token, max_age_seconds)。"""
    max_age = int(days * 86400)
    exp = int(time.time()) + max_age
    mac = _mac(secret, uid, exp, ver, scope)
    return f"{TOKEN_VERSION}.{uid}.{exp}.{ver}.{scope}.{mac}", max_age


def parse_token(token: str | None, secret: str) -> dict | None:
    """只验签名与时效，不查库。子站拿到 uid 就够了。"""
    if not token or not secret:
        return None
    parts = token.split(".")
    if len(parts) != 6 or parts[0] != TOKEN_VERSION:
        return None
    _, uid, exp_s, ver_s, scope, mac = parts
    if not uid or not exp_s.isdigit() or not ver_s.isdigit():
        return None
    exp, ver = int(exp_s), int(ver_s)
    if exp < int(time.time()):
        return None
    if not hmac.compare_digest(mac, _mac(secret, uid, exp, ver, scope)):
        return None
    return {
        "uid": uid,
        "exp": exp,
        "ver": ver,
        "scope": [s for s in scope.split(",") if s],
        "key_session": uid.startswith("k"),
    }


def scope_text(scopes) -> str:
    if not scopes:
        return ""
    if isinstance(scopes, str):
        return scopes
    return ",".join(scopes)


def scope_allows(scope, tool: str) -> bool:
    """`*` 通吃；否则要在列表里。"""
    if isinstance(scope, str):
        scope = [s for s in scope.split(",") if s]
    return "*" in scope or tool in scope


def make_code(groups: int = 2, size: int = KEY_CODE_LEN) -> str:
    """7KM2-9QXW 这种形状：可分两段念，也不容易抄错。"""
    return "-".join(
        "".join(secrets.choice(CODE_ALPHABET) for _ in range(size))
        for _ in range(groups)
    )


def make_pick_code(length: int = PICK_CODE_LEN) -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))


def clean_code(raw: str) -> str:
    """允许用户输小写、带空格、带横线，统一成大写不带分隔。"""
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())


# --------------------------------------------------------------------------
# 用户
# --------------------------------------------------------------------------
def row_to_user(row: sqlite3.Row | None) -> dict | None:
    if not row:
        return None
    keys = row.keys()
    role = row["role"]
    if "tier" in keys:
        tier = row["tier"]
    else:
        tier = TIER_MEMBER if role in (ROLE_OWNER, ROLE_ADMIN) else TIER_GUEST
    return {
        "id": row["id"],
        "name": row["name"],
        "nickname": row["nickname"] or row["name"],
        "role": role,
        "status": row["status"],
        "scope": row["scope"] if "scope" in keys else "drop",
        "tier": tier,
        "created": row["created"],
        "lastSeen": row["last_seen"],
    }


def by_id(uid: str) -> sqlite3.Row | None:
    try:
        with db() as conn:
            return conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    except sqlite3.OperationalError:
        # 还没 init 就被调用（首次启动、或测试里直接打接口）：当作没有这个人，
        # 让上层走「登录失败」而不是抛 500。
        return None


def by_name(name: str) -> sqlite3.Row | None:
    try:
        with db() as conn:
            return conn.execute(
                "SELECT * FROM users WHERE name = ? COLLATE NOCASE", ((name or "").strip(),)
            ).fetchone()
    except sqlite3.OperationalError:
        return None


def count() -> int:
    try:
        with db() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return 0


def create_user(name: str, password: str, nickname: str = "",
                role: str = ROLE_MEMBER, scope: str = DEFAULT_SCOPE,
                enforce: bool = True, tier: str = TIER_MEMBER) -> sqlite3.Row:
    """`enforce=False` 只给 ensure_owner 用：老部署的口令可能短于 6 位，
    迁移时把它当成新设密码拦下来，等于升级即拒启。

    默认给「成员」（有自己的投递空间）；注册码注册出来的账号走 `tier="guest"`。
    """
    name = (name or "").strip()
    if not (2 <= len(name) <= 20):
        raise ValueError("用户名要 2–20 个字")
    if role not in ROLES:
        raise ValueError("角色不对")
    if tier not in TIERS:
        raise ValueError("身份只能是访客或成员")
    if not password:
        raise ValueError("密码不能为空")
    if enforce and len(password) < 6:
        raise ValueError("密码至少 6 位")
    if role in (ROLE_OWNER, ROLE_ADMIN):
        tier = TIER_MEMBER
    uid = "u_" + secrets.token_hex(6)
    now = int(time.time())
    with db() as conn:
        conn.execute(
            "INSERT INTO users (id, name, nickname, pwd, role, status, scope, tier, ver, created,"
            " last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0)",
            (uid, name, (nickname or name).strip()[:20], hash_password(password), role,
             STATUS_ACTIVE, scope.strip() or "drop", tier, now),
        )
        return conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()


def set_tier(uid: str, tier: str) -> None:
    """访客 ↔ 成员。不动 ver：手里已有的令牌继续有效，只是能力变了。"""
    if tier not in TIERS:
        raise ValueError("身份只能是访客或成员")
    with db() as conn:
        conn.execute("UPDATE users SET tier = ? WHERE id = ?", (tier, uid))


SCOPE_BACKFILL_MARK = "scope.default.20261110"
ACCOUNT_TOOLS_BACKFILL_MARK = "scope.account_tools.20261127"


def backfill_scope() -> int:
    return _backfill_scopes(SCOPE_BACKFILL_MARK, ORIGINAL_DEFAULT_TOOLS)


def backfill_account_tools() -> int:
    """保留正式账号和已发注册码原有的练习簿、Canvas 签到访问权限。"""
    return _backfill_scopes(ACCOUNT_TOOLS_BACKFILL_MARK, ACCOUNT_TOOLS, include_invites=True)


def _add_scope_tools(scope: str, tools: tuple[str, ...]) -> str:
    current = [key for key in (scope or "").split(",") if key]
    missing = [key for key in tools if key not in current]
    if "*" in current or not missing:
        return scope
    return ",".join(current + missing)


def _backfill_scopes(mark: str, tools: tuple[str, ...], *, include_invites: bool = False) -> int:
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM audit WHERE action = ? LIMIT 1", (mark,)
        ).fetchone():
            return 0
        rows = conn.execute(
            "SELECT id, scope FROM users WHERE role = ?", (ROLE_MEMBER,)
        ).fetchall()
        changed = 0
        for row in rows:
            scope = _add_scope_tools(row["scope"], tools)
            if scope == row["scope"]:
                continue
            conn.execute("UPDATE users SET scope = ? WHERE id = ?", (scope, row["id"]))
            changed += 1
        if include_invites:
            invites = conn.execute(
                "SELECT code, scope FROM invite_keys WHERE kind IN ('register', 'generic')"
                " AND revoked = 0 AND uses < max_uses AND expires > ?", (int(time.time()),)
            ).fetchall()
            for invite in invites:
                scope = _add_scope_tools(invite["scope"], tools)
                if scope != invite["scope"]:
                    conn.execute("UPDATE invite_keys SET scope = ? WHERE code = ?", (scope, invite["code"]))
        conn.execute(
            "INSERT INTO audit (at, user_id, action, target, detail, ip)"
            " VALUES (?, '', ?, '', ?, '')",
            (int(time.time()), mark, f"{changed} 个成员补默认工具"),
        )
        return changed


def ensure_owner(password: str, name: str = "owner") -> sqlite3.Row | None:
    """首次部署时把共享口令变成一个真正的 owner 账号。

    已经有人了就不再动——重启不会把 owner 密码重置回环境变量里的那个。
    """
    if not password:
        return None
    with db() as conn:
        existing = conn.execute(
            "SELECT * FROM users WHERE role = ? ORDER BY created LIMIT 1", (ROLE_OWNER,)
        ).fetchone()
        if existing:
            return existing
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            # 有用户但没有 owner（异常状态），把最早的那个提上来
            first = conn.execute("SELECT * FROM users ORDER BY created LIMIT 1").fetchone()
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (ROLE_OWNER, first["id"]))
            return conn.execute("SELECT * FROM users WHERE id = ?", (first["id"],)).fetchone()
    try:
        return create_user(name, password, "主人", ROLE_OWNER, scope="*", enforce=False)
    except ValueError:
        # 用户名被占：退一步用更强的名字重试一次
        return create_user(
            "owner" + secrets.token_hex(2), password, "主人", ROLE_OWNER, scope="*", enforce=False
        )


def list_users() -> list[dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY created").fetchall()
    return [row_to_user(r) for r in rows]


def set_status(uid: str, status: str) -> None:
    if status not in (STATUS_ACTIVE, STATUS_DISABLED):
        raise ValueError("状态不对")
    with db() as conn:
        conn.execute(
            "UPDATE users SET status = ?, ver = ver + 1 WHERE id = ?", (status, uid)
        )


def reset_password(uid: str, password: str) -> None:
    if len(password) < 6:
        raise ValueError("密码至少 6 位")
    with db() as conn:
        conn.execute(
            "UPDATE users SET pwd = ?, ver = ver + 1 WHERE id = ?",
            (hash_password(password), uid),
        )


def bump_ver(uid: str) -> None:
    """强制下线：所有已签发的令牌立刻失效。"""
    with db() as conn:
        conn.execute("UPDATE users SET ver = ver + 1 WHERE id = ?", (uid,))


def touch(uid: str) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET last_seen = ? WHERE id = ?", (int(time.time()), uid))


def check_session(token: str | None, secret: str) -> dict | None:
    """平台侧完整校验：签名 → 时效 → 库里状态与 ver。

    scope 以库里的为准而不是令牌里的：管理端刚收窄的权限要立刻生效，
    不能让一张昨天签发的令牌把旧权限再带 7 天。令牌里的 scope 仍参与验签，
    所以改不了；只是不再是权威来源。
    """
    info = parse_token(token, secret)
    if not info:
        return None
    if info["key_session"]:
        return info
    row = by_id(info["uid"])
    if not row or row["status"] != STATUS_ACTIVE:
        return None
    if int(row["ver"]) != info["ver"]:
        return None
    live = [s for s in (row["scope"] if "scope" in row.keys() else "drop").split(",") if s]
    if row["role"] in (ROLE_OWNER, ROLE_ADMIN):
        live = ["*"]
    return {**info, "scope": live, "user": row_to_user(row)}


# --------------------------------------------------------------------------
# 临时密钥
# --------------------------------------------------------------------------
def make_key(kind: str, scope: str = "*", grants: list | None = None,
             max_uses: int = 1, hours: int = 24, created_by: str = "",
             note: str = "") -> dict:
    if kind not in KEY_KINDS:
        raise ValueError("用途不对")
    max_uses = max(1, min(int(max_uses or 1), KEY_MAX_USES))
    hours = max(1, min(int(hours or 24), KEY_MAX_HOURS))
    now = int(time.time())
    code = make_code()
    with db() as conn:
        # 撞码概率极低，但既然能免费重试，就别留下这个可能
        for _ in range(5):
            if not conn.execute(
                "SELECT 1 FROM invite_keys WHERE code = ?", (code,)
            ).fetchone():
                break
            code = make_code()
        conn.execute(
            "INSERT INTO invite_keys"
            " (code, kind, scope, grants, max_uses, uses, expires, created_by, created, note)"
            " VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (code, kind, scope or "*", json.dumps(grants or [], ensure_ascii=False),
             max_uses, now + hours * 3600, created_by, now, (note or "")[:60]),
        )
        return row_to_key(conn.execute(
            "SELECT * FROM invite_keys WHERE code = ?", (code,)
        ).fetchone())


def row_to_key(row: sqlite3.Row | None) -> dict | None:
    if not row:
        return None
    try:
        grants = json.loads(row["grants"] or "[]")
    except ValueError:
        grants = []
    return {
        "code": row["code"],
        "kind": row["kind"],
        "scope": row["scope"],
        "grants": grants,
        "maxUses": row["max_uses"],
        "uses": row["uses"],
        "expires": row["expires"],
        "createdBy": row["created_by"],
        "created": row["created"],
        "note": row["note"],
        "revoked": bool(row["revoked"]),
        "alive": bool(
            not row["revoked"]
            and row["uses"] < row["max_uses"]
            and row["expires"] > int(time.time())
        ),
    }


def list_keys(include_dead: bool = True) -> list[dict]:
    sql = "SELECT * FROM invite_keys"
    if not include_dead:
        sql += " WHERE revoked = 0 AND uses < max_uses AND expires > " + str(int(time.time()))
    sql += " ORDER BY created DESC LIMIT 200"
    with db() as conn:
        return [row_to_key(r) for r in conn.execute(sql).fetchall()]


def revoke_key(code: str) -> bool:
    with db() as conn:
        cur = conn.execute("UPDATE invite_keys SET revoked = 1 WHERE code = ?", (code,))
        return cur.rowcount > 0


def peek_key(raw: str) -> dict | None:
    """只读查一次，用于在注册页提示「这个码有效」。"""
    norm = clean_code(raw)
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM invite_keys WHERE REPLACE(code, '-', '') = ?", (norm,)
        ).fetchone()
    key = row_to_key(row)
    return key if key and key["alive"] else None


def redeem_key(raw: str, kind: str | None = None) -> dict | None:
    """原子地占用一次。返回密钥信息，失败返回 None。

    用 UPDATE ... WHERE uses < max_uses 让并发请求里只有一个能拿到名额，
    不靠先查后改——那中间有窗口。
    """
    norm = clean_code(raw)
    now = int(time.time())
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM invite_keys WHERE REPLACE(code, '-', '') = ?", (norm,)
        ).fetchone()
        if not row:
            return None
        if kind and row["kind"] not in (kind, "generic"):
            return None
        cur = conn.execute(
            "UPDATE invite_keys SET uses = uses + 1"
            " WHERE code = ? AND revoked = 0 AND uses < max_uses AND expires > ?",
            (row["code"], now),
        )
        if cur.rowcount != 1:
            return None
        return row_to_key(conn.execute(
            "SELECT * FROM invite_keys WHERE code = ?", (row["code"],)
        ).fetchone())


def grant_boxes(grants: list, owner_id: str) -> list[dict]:
    """把密钥里写好的授权记到 box_members 上。

    这里不直接建表也不 import drop——投递箱自己的表由它自己管。
    本函数只负责把 grants 规整成干净结构，落库交给 drop.grant_from_key。
    """
    out = []
    for g in grants or []:
        if not isinstance(g, dict):
            continue
        level = shared_box_level(g.get("level"))
        if not level:
            continue
        box = (g.get("box") or "").strip()
        out.append({"box": box, "level": level, "by": owner_id})
    return out


# --------------------------------------------------------------------------
# 审计
# --------------------------------------------------------------------------
def audit(user_id: str, action: str, target: str = "", detail: str = "", ip: str = "") -> None:
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO audit (at, user_id, action, target, detail, ip)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (int(time.time()), user_id, action, target[:80], detail[:300], ip[:60]),
            )
    except sqlite3.Error:
        # 审计写失败不能把主流程带崩
        pass


def list_audit(limit: int = 100) -> list[dict]:
    with db() as conn:
        # 同一秒内可能落好几条，必须再按自增 id 排，否则顺序不稳定
        rows = conn.execute(
            "SELECT * FROM audit ORDER BY at DESC, id DESC LIMIT ?",
            (max(1, min(limit, 500)),),
        ).fetchall()
    return [
        {
            "at": r["at"],
            "userId": r["user_id"],
            "action": r["action"],
            "target": r["target"],
            "detail": r["detail"],
            "ip": r["ip"],
        }
        for r in rows
    ]


def prune_audit(days: int = 180) -> int:
    with db() as conn:
        cur = conn.execute("DELETE FROM audit WHERE at < ?", (int(time.time()) - days * 86400,))
        return cur.rowcount
