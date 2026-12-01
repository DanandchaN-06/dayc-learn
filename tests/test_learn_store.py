"""精通（/learn/）存储层单元测试：建表、owner 严格隔离、BYOK 加密与轮换、
跨站令牌签发/吊销、断点游标持久化与 ID 冲突 409。

与 `test_learn.py` 的全链路 API 测试分开，这里直接打 `learn_store`，
不启动 FastAPI，保证存储契约的失败能第一时间定位到 SQL/加密层。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DAYC_DATA", tempfile.mkdtemp(prefix="learn-store-boot-"))
os.environ.setdefault("DAYC_AUTH_SECRET", "test-secret-" + "x" * 32)

import learn_store  # noqa: E402
from learn_store import LearnError  # noqa: E402

EXPECTED_TABLES = {
    "user_ai_configs",
    "learn_tasks",
    "learn_materials",
    "learn_material_chunks",
    "learn_nodes",
    "learn_threads",
    "learn_examples",
    "learn_syntheses",
}


@pytest.fixture(autouse=True)
def store_env():
    """每个用例一个独立数据目录，避免 WAL 与密钥文件互相干扰。"""
    prev = (learn_store.DATA, learn_store.DB, learn_store.KEY_PATH)
    d = Path(tempfile.mkdtemp(prefix="learn-store-case-"))
    learn_store.DATA = d
    learn_store.DB = d / "learn.db"
    learn_store.KEY_PATH = d / "learn.key"
    learn_store.init()
    try:
        yield d
    finally:
        learn_store.DATA, learn_store.DB, learn_store.KEY_PATH = prev


def make_task(owner: str, title: str = "戴维南定理") -> dict:
    return learn_store.create_task(
        owner,
        mode="chapter",
        title=title,
        raw_goal="我会节点法，想弄懂等效电源",
        nodes=[
            {"question": "什么叫两个电路等效？", "whyHere": "先明确端口特性"},
            {"question": "怎么求开路电压与等效内阻？", "whyHere": "落到计算步骤"},
        ],
    )


# --------------------------------------------------------------------------
# 建表与连接参数
# --------------------------------------------------------------------------
def test_init_creates_eight_tables_in_wal_mode():
    with sqlite3.connect(learn_store.DB) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
    assert EXPECTED_TABLES <= tables
    assert mode == "wal"
    assert learn_store.KEY_PATH.exists()


# --------------------------------------------------------------------------
# owner 严格隔离
# --------------------------------------------------------------------------
def test_owner_isolation_blocks_cross_account_read_and_write():
    a_task = make_task("u_alpha")
    b_task = make_task("u_bravo", "单点：受控源能不能置零")

    assert learn_store.get_task_detail("u_alpha", a_task["id"])["id"] == a_task["id"]

    with pytest.raises(LearnError) as err:
        learn_store.get_task_detail("u_bravo", a_task["id"])
    assert err.value.status == 404

    with pytest.raises(LearnError) as err:
        learn_store.update_task("u_bravo", a_task["id"], title="篡改")
    assert err.value.status == 404

    # 首页看板只列自己的任务
    dash_a = learn_store.list_dashboard("u_alpha")
    dash_b = learn_store.list_dashboard("u_bravo")
    assert {t["id"] for t in dash_a["tasks"]} == {a_task["id"]}
    assert {t["id"] for t in dash_b["tasks"]} == {b_task["id"]}


def test_thread_and_cursor_are_owner_scoped():
    task = make_task("u_alpha")
    node_id = task["nodes"][0]["id"]
    th = learn_store.create_thread(
        "u_alpha",
        task["id"],
        anchor_type="node",
        anchor_id=node_id,
        anchor_block="b_1",
        quote_text="两个电路等效",
        title="等效到底保留什么？",
        takeaway="端口伏安关系相同即等效",
        messages=[{"id": "m1", "role": "assistant", "content": "保留端口 U-I 关系。"}],
    )
    assert learn_store.get_thread("u_alpha", task["id"], th["id"])["id"] == th["id"]

    with pytest.raises(LearnError) as err:
        learn_store.get_thread("u_bravo", task["id"], th["id"])
    assert err.value.status == 404


# --------------------------------------------------------------------------
# BYOK 加密、轮换与清除
# --------------------------------------------------------------------------
def test_byok_key_is_encrypted_and_never_echoed_in_plaintext():
    plain = "sk-learn-secret-abcd1234"
    public = learn_store.save_ai_settings(
        "u_alpha",
        provider="deepseek",
        base_url="",
        api_key=plain,
        chat_model="deepseek-chat",
        vision_model="qwen-vl-plus",
    )
    assert public["configured"] is True
    assert public["apiKeyHint"].endswith("1234")
    assert "secret" not in str(public)

    with sqlite3.connect(learn_store.DB) as conn:
        row = conn.execute(
            "SELECT api_key_enc, api_key_hint FROM user_ai_configs WHERE owner = 'u_alpha'"
        ).fetchone()
    raw_blob = bytes(row[0])
    assert plain.encode() not in raw_blob  # 落库是密文
    assert plain not in (row[1] or "")

    creds = learn_store.resolve_ai_credentials("u_alpha")
    assert creds["apiKey"] == plain
    assert creds["visionModel"] == "qwen-vl-plus"
    assert creds["baseUrl"].startswith("https://api.deepseek.com")


def test_empty_api_key_keeps_existing_secret_and_clear_drops_it():
    learn_store.save_ai_settings(
        "u_alpha", provider="dashscope", base_url="",
        api_key="sk-first-key-9999", chat_model="qwen-plus",
    )
    # 只改模型、Key 留空 → 沿用旧密钥
    learn_store.save_ai_settings(
        "u_alpha", provider="dashscope", base_url="",
        api_key="", chat_model="qwen-max", vision_model="qwen-vl-max",
    )
    creds = learn_store.resolve_ai_credentials("u_alpha")
    assert creds["apiKey"] == "sk-first-key-9999"
    assert creds["chatModel"] == "qwen-max"

    learn_store.clear_ai_settings("u_alpha")
    assert learn_store.get_ai_settings_public("u_alpha")["configured"] is False


def test_rejects_non_ascii_or_short_api_key():
    with pytest.raises(LearnError):
        learn_store.save_ai_settings(
            "u_alpha", provider="deepseek", base_url="",
            api_key="sk-中文密钥", chat_model="deepseek-chat",
        )
    with pytest.raises(LearnError):
        learn_store.save_ai_settings(
            "u_alpha", provider="deepseek", base_url="",
            api_key="abc", chat_model="deepseek-chat",
        )


# --------------------------------------------------------------------------
# 跨站 Agent Token
# --------------------------------------------------------------------------
def test_agent_token_issue_verify_and_revoke():
    issued = learn_store.issue_agent_token("u_alpha")
    token = issued["token"]
    assert token.startswith("lrn_")
    assert learn_store.verify_agent_token(token) == "u_alpha"
    assert learn_store.verify_agent_token("lrn_" + "z" * 43) is None

    # 明文可回读（供用户在自己设置页再取一次），但库里只存摘要
    assert learn_store.get_agent_token("u_alpha")["token"] == token
    with sqlite3.connect(learn_store.DB) as conn:
        digest = conn.execute(
            "SELECT agent_digest FROM user_ai_configs WHERE owner = 'u_alpha'"
        ).fetchone()[0]
    assert bytes(digest) != token.encode()

    learn_store.revoke_agent_token("u_alpha")
    assert learn_store.verify_agent_token(token) is None
    assert learn_store.get_agent_token("u_alpha")["token"] is None


def test_rotating_agent_token_invalidates_previous_one():
    first = learn_store.issue_agent_token("u_alpha")["token"]
    second = learn_store.issue_agent_token("u_alpha")["token"]
    assert first != second
    assert learn_store.verify_agent_token(first) is None
    assert learn_store.verify_agent_token(second) == "u_alpha"


# --------------------------------------------------------------------------
# 断点游标与冲突
# --------------------------------------------------------------------------
def test_cursor_persists_exact_breakpoint_with_description():
    task = make_task("u_alpha")
    node_id = task["nodes"][1]["id"]
    updated = learn_store.update_task(
        "u_alpha",
        task["id"],
        cursor={"view": "node", "nodeId": node_id, "threadId": "", "scrollBlockId": "b_2"},
    )
    assert updated["cursor"]["nodeId"] == node_id
    assert updated["cursor"]["scrollBlockId"] == "b_2"

    detail = learn_store.get_task_detail("u_alpha", task["id"])
    assert detail["cursor"]["nodeId"] == node_id
    # 首页「上次停下的精确位置」用一句话描述，便于一键续学
    dash = learn_store.list_dashboard("u_alpha")
    task_row = next(t for t in dash["tasks"] if t["id"] == task["id"])
    assert "怎么求开路电压" in task_row["cursorLabel"]


def test_duplicate_task_id_returns_409_instead_of_overwriting():
    task = make_task("u_alpha")
    with pytest.raises(LearnError) as err:
        learn_store.create_task(
            "u_bravo", mode="point", title="另一个人想抢同一个 ID", task_id=task["id"]
        )
    assert err.value.status == 409
    # 原任务内容没有被覆盖
    assert learn_store.get_task_detail("u_alpha", task["id"])["title"] == "戴维南定理"


def test_thread_status_transitions_restore_origin_cursor():
    task = make_task("u_alpha")
    node_id = task["nodes"][0]["id"]
    th = learn_store.create_thread(
        "u_alpha",
        task["id"],
        anchor_type="node",
        anchor_id=node_id,
        anchor_block="b_1",
        quote_text="独立电压源置零",
        title="为什么是短路？",
        takeaway="",
        messages=[],
    )
    learn_store.update_task(
        "u_alpha", task["id"], cursor={"view": "thread", "nodeId": node_id, "threadId": th["id"]}
    )

    parked = learn_store.update_thread_status(
        "u_alpha", task["id"], th["id"], status="parked", takeaway="端电压不变即理想导线"
    )
    assert parked["status"] == "parked"
    assert parked["takeaway"] == "端电压不变即理想导线"
    # 暂存后游标回到原节点，不把用户留在已收起的支线里
    after = learn_store.get_task_detail("u_alpha", task["id"])["cursor"]
    assert after["threadId"] == ""
    assert after["nodeId"] == node_id

    dash = learn_store.list_dashboard("u_alpha")
    assert any(p["id"] == th["id"] for p in dash["parkedThreads"])
