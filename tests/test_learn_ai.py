"""精通（/learn/）AI 引擎单元测试：双模式 Prompt 路由、段落块切分、
按需视觉转述的一次性缓存、纯文本模型拦截与中文错误翻译。

全部走 `set_mock_handler` 确定性桩，不发任何真实网络请求。
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DAYC_DATA", tempfile.mkdtemp(prefix="learn-ai-boot-"))
os.environ.setdefault("DAYC_AUTH_SECRET", "test-secret-" + "x" * 32)

import learn_ai  # noqa: E402
import learn_materials as mats  # noqa: E402
import learn_store  # noqa: E402
from learn_store import LearnError  # noqa: E402

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


@pytest.fixture(autouse=True)
def ai_env():
    prev = (learn_store.DATA, learn_store.DB, learn_store.KEY_PATH, mats.FILES_DIR)
    d = Path(tempfile.mkdtemp(prefix="learn-ai-case-"))
    learn_store.DATA = d
    learn_store.DB = d / "learn.db"
    learn_store.KEY_PATH = d / "learn.key"
    mats.FILES_DIR = d / "learn_files"
    learn_store.init()

    calls: list[dict] = []

    def handler(stage: str, payload: dict):
        calls.append({"stage": stage, **payload})
        if stage == "chapter_plan":
            return {
                "taskBrief": "掌握戴维南定理并独立求解含源二端网络。",
                "guide": {
                    "hookQuestion": "每次换负载都要重列整套方程吗？",
                    "problem": "只关心一个可变负载时全电路重解太慢。",
                    "relations": "先定义端口等效，再导出开路电压串内阻模型。",
                    "outcome": "能求开路电压与等效内阻并算任意负载电流。",
                },
                "nodes": [
                    {"question": "什么叫两个电路等效？", "whyHere": "先明确端口特性", "prereqHint": ""},
                    {"question": "怎么求开路电压与等效内阻？", "whyHere": "落到计算", "prereqHint": ""},
                ],
            }
        if stage == "point_direct":
            return {
                "contextLine": "出现在除源法求等效内阻时，用来判断哪些电源能消去。",
                "explanation": "独立电压源端电压恒定，置零即短路【出处：电路课件 P.1】。\n\n受控源受支路变量控制，不能置零。",
                "suggestExample": True,
                "examplePitch": "要不要看个微例题？",
                "suggestions": ["为什么是短路？", "电流源为什么是开路？"],
            }
        if stage == "vision_digest":
            return "图含独立电压源 Us 串联 R1，端口 a-b 开路电压 Uoc。"
        return "OK"

    learn_ai.set_mock_handler(handler)
    try:
        yield d, calls
    finally:
        learn_ai.set_mock_handler(None)
        learn_store.DATA, learn_store.DB, learn_store.KEY_PATH, mats.FILES_DIR = prev


@pytest.mark.parametrize("scope", ["node", "thread"])
def test_followup_keeps_original_question_and_previous_image(ai_env, monkeypatch, scope):
    task = {"id": new_task(), "title": "初始题 A", "mode": "point"}
    older_image = "data:image/png;base64,OLD"
    recent_image = "data:image/png;base64,NEW"
    history = [
        {"role": "user", "content": "旧截图", "imageRel": "a", "imageDigest": "旧图摘要"},
        {"role": "assistant", "content": "旧答"},
        {"role": "user", "content": "我新发的 B 题用到这个知识吗？", "imageRel": "b"},
        {"role": "assistant", "blocks": [{"text": "是的。"}]},
    ]
    queries, calls = [], []
    monkeypatch.setattr(mats, "read_image_as_data_url", lambda owner, rel: {"a": older_image, "b": recent_image}[rel])
    monkeypatch.setattr(mats, "select_relevant_chunks", lambda owner, tid, query, **kw: queries.append(query) or [])
    def capture(owner, messages, **kwargs):
        calls.append((messages, kwargs))
        return {"explanation": "解 B 题", "answer": "解 B 题"}, ""
    monkeypatch.setattr(learn_ai, "call_llm_json", capture)
    question = "请讲解这道题"
    if scope == "node":
        learn_ai.answer_node_question("u_a", task, {"id": "n1", "question": "初始题 A", "messages": history}, user_message=question)
    else:
        learn_ai.answer_inline_thread("u_a", task, quote_text="初始题 A", anchor_context="原文", question=question, prior_messages=history)
    messages, options = calls[0]
    assert options["use_vision"] is True
    assert "本轮原问" in messages[0]["content"]
    assert question in messages[-1]["content"].splitlines()[0]
    assert messages[-2] == {"role": "assistant", "content": "是的。"}
    assert "B 题" in messages[-3]["content"][0]["text"]
    assert messages[-3]["content"][1]["image_url"]["url"] == recent_image
    assert older_image not in str(messages)
    assert "旧图摘要" in str(messages)
    assert "B 题" in queries[0]


def test_history_limit_preserves_complete_pairs_and_one_older_image(monkeypatch):
    history = [{"role": "user", "content": "最初的截图", "imageRel": "stored"}, {"role": "assistant", "content": "旧答"}]
    for n in range(5):
        history.extend([{"role": "user", "content": f"问{n}"}, {"role": "assistant", "content": f"答{n}"}])
    monkeypatch.setattr(mats, "read_image_as_data_url", lambda *args: "data:image/png;base64,IMAGE")
    result = learn_ai._build_turn_history("u_a", history, keep_recent_image=True, max_turns=2)
    assert [m["content"] for m in result[1:]] == ["旧答", "问3", "答3", "问4", "答4"]
    assert result[0]["content"][0]["text"] == "最初的截图"


def new_task(owner: str = "u_a") -> str:
    task = learn_store.create_task(owner, mode="chapter", title="戴维南定理", raw_goal="会节点法")
    return task["id"]


def insert_visual_chunk(owner: str, task_id: str) -> str:
    """造一条「含图未转述」的资料切片，并放一张真实可读的 PNG。"""
    folder = mats.FILES_DIR / owner
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "p1.png").write_bytes(TINY_PNG)
    now = int(time.time())
    with learn_store.db() as conn:
        conn.execute(
            "INSERT INTO learn_materials (id, task_id, owner, title, kind, page_count, created)"
            " VALUES ('lm_test', ?, ?, '电路课件', 'pdf', 1, ?)",
            (task_id, owner, now),
        )
        conn.execute(
            "INSERT INTO learn_material_chunks"
            " (id, material_id, task_id, owner, seq, label, text_content, has_visual,"
            "  page_image_rel, vision_digest, updated)"
            " VALUES ('lmc_test', 'lm_test', ?, ?, 1, '电路课件 P.1', '含受控源电路图', 1, ?, '', ?)",
            (task_id, owner, f"{owner}/p1.png", now),
        )
    return "lmc_test"


# --------------------------------------------------------------------------
# 段落块切分（就地追问的锚点基础）
# --------------------------------------------------------------------------
def test_split_into_blocks_keeps_math_and_code_whole():
    md = (
        "第一段：端口等效的定义。\n\n"
        "$$\nU_{oc} = U_{ab}\\big|_{I=0}\n$$\n\n"
        "```python\nprint('a')\nprint('b')\n```\n\n"
        "最后一段引用【出处：电路课件 P.12】和 [作业题 #3 P.2]。"
    )
    blocks = learn_ai.split_into_blocks(md, prefix="b")
    assert [b["id"] for b in blocks] == ["b_1", "b_2", "b_3", "b_4"]
    assert blocks[1]["text"].startswith("$$") and blocks[1]["text"].endswith("$$")
    assert blocks[2]["text"].count("print") == 2  # 代码块没被空行/换行切碎
    assert "电路课件 P.12" in blocks[3]["citations"]
    assert any("作业题 #3" in c for c in blocks[3]["citations"])


def test_split_into_blocks_returns_empty_for_blank_text():
    assert learn_ai.split_into_blocks("   \n\n ") == []


# --------------------------------------------------------------------------
# 双模式 Prompt 路由
# --------------------------------------------------------------------------
def test_chapter_mode_prompt_builds_guide_and_spine(ai_env):
    _, calls = ai_env
    task_id = new_task()
    plan = learn_ai.generate_chapter_plan(
        "u_a", task_id, title="戴维南定理", raw_goal="我会节点法，想独立做作业"
    )
    assert calls[-1]["stage"] == "chapter_plan"
    sys_prompt = calls[-1]["messages"][0]["content"]
    assert "整章/整节精通任务" in sys_prompt
    assert "导读" in sys_prompt
    assert "弄懂一个小点" not in sys_prompt
    assert plan["guide"]["hookQuestion"].startswith("每次换负载")
    assert [n["question"] for n in plan["nodes"]][0] == "什么叫两个电路等效？"


def test_point_mode_prompt_carries_teaching_defaults_and_returns_blocks(ai_env):
    _, calls = ai_env
    task_id = new_task()
    out = learn_ai.generate_point_direct(
        "u_a", task_id, title="独立电压源置零为什么是短路", raw_goal="做题卡在这一步"
    )
    assert calls[-1]["stage"] == "point_direct"
    sys_prompt = calls[-1]["messages"][0]["content"]
    assert "单点速懂" in sys_prompt
    assert "主动交代它研究什么、解决什么问题" in sys_prompt
    assert "整章/整节精通任务" not in sys_prompt
    # 单点模式绝不产出导读/主线表
    assert "guide" not in out
    assert out["contextLine"].startswith("出现在除源法")
    msg = out["assistantMessage"]
    assert len(msg["blocks"]) == 2
    assert msg["blocks"][0]["citations"] == ["电路课件 P.1"]
    assert msg["suggestions"] == []
    assert msg["suggestionsPending"] is True
    assert len(calls) == 1

# --------------------------------------------------------------------------
# 视觉转述：一次提取、永久缓存
# --------------------------------------------------------------------------
def test_vision_digest_is_cached_after_first_extraction(ai_env):
    _, calls = ai_env
    task_id = new_task()
    chunk_id = insert_visual_chunk("u_a", task_id)
    chunk = {"id": chunk_id, "label": "电路课件 P.1", "page_image_rel": "u_a/p1.png", "vision_digest": ""}

    digest = learn_ai.extract_chunk_vision_digest("u_a", chunk)
    assert "Uoc" in digest
    assert [c["stage"] for c in calls].count("vision_digest") == 1
    assert calls[-1]["use_vision"] is True

    with learn_store.db() as conn:
        saved = conn.execute(
            "SELECT vision_digest FROM learn_material_chunks WHERE id = ?", (chunk_id,)
        ).fetchone()[0]
    assert "Uoc" in saved

    # 第二次命中缓存：不再调用视觉模型
    again = learn_ai.extract_chunk_vision_digest("u_a", chunk)
    assert again == digest
    assert [c["stage"] for c in calls].count("vision_digest") == 1


def test_vision_digest_skips_chunks_without_image(ai_env):
    _, calls = ai_env
    chunk = {"id": "lmc_none", "label": "纯文本页", "page_image_rel": "", "vision_digest": ""}
    assert learn_ai.extract_chunk_vision_digest("u_a", chunk) == ""
    assert "vision_digest" not in [c["stage"] for c in calls]


def test_ensure_visual_digests_caps_pages_per_turn(ai_env):
    _, calls = ai_env
    task_id = new_task()
    chunk_id = insert_visual_chunk("u_a", task_id)
    # 自动补扫只在用户已配置多模态模型时发生
    learn_store.save_ai_settings(
        "u_a", provider="dashscope", base_url="", api_key="sk-vision-123456",
        chat_model="qwen-plus", vision_model="qwen-vl-plus",
    )
    chunks = [
        {"id": chunk_id, "label": "P.1", "has_visual": True, "page_image_rel": "u_a/p1.png", "vision_digest": ""},
        {"id": "lmc_cached", "label": "P.2", "has_visual": True, "page_image_rel": "u_a/p1.png", "vision_digest": "已缓存"},
        {"id": "lmc_text", "label": "P.3", "has_visual": False, "page_image_rel": "", "vision_digest": ""},
    ]
    learn_ai.ensure_visual_digests_if_needed("u_a", chunks, max_pages=2)
    stages = [c["stage"] for c in calls]
    assert stages.count("vision_digest") == 1


def test_chapter_plans_after_every_pdf_page_and_reuses_the_cache(ai_env):
    pdf = pytest.importorskip("pymupdf")
    _, calls = ai_env
    task_id = new_task()
    with pdf.open() as doc:
        for number in range(1, 5):
            doc.new_page().insert_text((72, 72), f"Page {number}: text and formula")
        raw = doc.tobytes()
    mats.add_material(
        "u_a", task_id, title="课件.pdf", kind="pdf", file_bytes=raw,
        pages=[{"seq": n, "text": f"Page {n}", "hasVisual": False} for n in range(1, 5)],
    )

    first = learn_ai.generate_chapter_plan("u_a", task_id, title="电路", raw_goal="")
    assert [call["stage"] for call in calls] == ["vision_digest"] * 4 + ["chapter_plan"]
    assert first["guide"]["materialVision"] == {"pages": 4, "read": 4, "unread": []}
    assert calls[-1]["messages"][-1]["content"].count("端口 a-b 开路电压 Uoc") == 4
    assert all(chunk["vision_digest"] for chunk in mats.list_task_chunks("u_a", task_id))

    learn_ai.generate_chapter_plan("u_a", task_id, title="电路", raw_goal="改一下导读")
    assert [call["stage"] for call in calls].count("vision_digest") == 4


def test_chapter_reports_unread_pdf_pages_and_keeps_text_available(ai_env):
    _, calls = ai_env
    task_id = new_task()
    mats.add_material("u_a", task_id, title="课件.pdf", kind="pdf", pages=[{"text": "相合估计的定义"}])

    result = learn_ai.generate_chapter_plan("u_a", task_id, title="统计", raw_goal="")

    assert result["guide"]["materialVision"] == {"pages": 1, "read": 0, "unread": ["课件.pdf P.1"]}
    assert [call["stage"] for call in calls] == ["chapter_plan"]
    assert "相合估计的定义" in calls[-1]["messages"][-1]["content"]


def test_targeted_pdf_read_recovers_formulas_on_a_page_marked_text_only(ai_env):
    pdf = pytest.importorskip("pymupdf")
    _, calls = ai_env
    task_id = new_task()
    with pdf.open() as doc:
        doc.new_page().insert_text((72, 72), "Formula page")
        doc.new_page().insert_text((72, 72), "Ordinary page")
        raw = doc.tobytes()
    mats.add_material(
        "u_a", task_id, title="课件.pdf", kind="pdf", file_bytes=raw,
        pages=[{"text": "公式 \uf071", "hasVisual": False}, {"text": "普通文字", "hasVisual": False}],
    )
    chunks = mats.list_task_chunks("u_a", task_id)

    learn_ai.ensure_visual_digests_if_needed("u_a", chunks)

    assert [call["stage"] for call in calls] == ["vision_digest"]
    assert chunks[0]["vision_digest"]
    assert not chunks[1]["vision_digest"]


def test_chapter_reads_all_uploaded_slide_images_before_planning(ai_env):
    _, calls = ai_env
    task_id = new_task()
    for n in range(1, 5):
        mats.add_material("u_a", task_id, title=f"课件第 {n} 张", kind="image", file_bytes=TINY_PNG)

    result = learn_ai.generate_chapter_plan("u_a", task_id, title="电路", raw_goal="")

    assert [call["stage"] for call in calls] == ["vision_digest"] * 4 + ["chapter_plan"]
    assert result["guide"]["materialVision"] == {"pages": 4, "read": 4, "unread": []}


def test_text_only_fallback_is_not_mistaken_for_a_configured_vision_model(ai_env):
    learn_ai.set_mock_handler(None)
    learn_store.save_ai_settings(
        "u_a", provider="deepseek", base_url="", api_key="sk-main-key-123456", chat_model="deepseek-flash",
    )
    assert not learn_ai._can_read_page_images("u_a")
    with pytest.raises(LearnError, match="纯文本模型"):
        learn_ai.call_llm("u_a", [], stage="vision_digest", use_vision=True)


# --------------------------------------------------------------------------
# 纯文本模型拦截与错误翻译
# --------------------------------------------------------------------------
def test_text_only_model_rejects_image_with_actionable_hint():
    creds = {
        "provider": "deepseek",
        "baseUrl": "https://api.deepseek.com/v1",
        "apiKey": "sk-test-123456",
        "chatModel": "deepseek-chat",
        "visionModel": "",
    }
    # 关掉确定性桩，走到真实分支：这一步在建立连接前就应被拦下
    learn_ai.set_mock_handler(None)
    with pytest.raises(LearnError) as err:
        learn_ai.call_llm(
            "u_a",
            [{"role": "user", "content": "看这张图"}],
            stage="node_ask",
            use_vision=True,
            creds_override=creds,
        )
    assert err.value.status == 400
    assert "纯文本模型" in str(err.value)
    assert "视觉模型" in str(err.value)


def test_http_errors_are_translated_into_chinese_actions():
    assert "API Key 无效" in str(learn_ai._friendly_http_error(401, "{}", "deepseek-chat"))
    assert "余额不足" in str(learn_ai._friendly_http_error(402, "{}", "qwen-plus"))
    assert "找不到模型" in str(learn_ai._friendly_http_error(404, "{}", "no-such-model"))
    rate = learn_ai._friendly_http_error(429, "{}", "qwen-plus")
    assert rate.status == 429 and "限流" in str(rate)
    assert "AI 服务返回异常" in str(learn_ai._friendly_http_error(500, "boom", "x"))


def test_extract_json_obj_tolerates_fenced_and_prose_wrapping():
    fenced = '好的，结果如下：\n```json\n{"taskBrief": "x", "nodes": []}\n```\n以上。'
    assert learn_ai._extract_json_obj(fenced)["taskBrief"] == "x"
    assert learn_ai._extract_json_obj('{"a": 1}')["a"] == 1
    assert learn_ai._extract_json_obj("完全不是 JSON") == {}


# --------------------------------------------------------------------------
# 空输出防御：模型返回空白时不能给用户一个空气泡
# --------------------------------------------------------------------------
def _bare_task_node():
    task = {
        "id": "lt_fake",
        "mode": "point",
        "title": "戴维南定理",
        "taskBrief": "求等效内阻",
        "rawGoal": "",
        "learnerNotes": "",
        "nodes": [],
    }
    node = {"id": "ln_fake", "question": "为什么独立电压源置零是短路？", "messages": []}
    return task, node


def test_empty_reply_is_retried_once_then_succeeds():
    task, node = _bare_task_node()
    seen = {"n": 0}

    def handler(stage, payload):
        if stage != "node_ask":
            return "OK"
        seen["n"] += 1
        if seen["n"] == 1:
            return ""  # 第一次空回复
        return {
            "explanation": "独立电压源端电压恒定，置零后端口压降为零，等效于一条导线，也就是短路。",
            "suggestions": ["电流源为什么是开路？"],
        }

    learn_ai.set_mock_handler(handler)
    try:
        res = learn_ai.answer_node_question("u_a", task, node, user_message="")
    finally:
        learn_ai.set_mock_handler(None)

    assert seen["n"] == 2, "空回复必须自动重试一次"
    assert res["assistantMessage"]["blocks"], "重试成功后必须有可渲染的段落块"
    assert "短路" in res["assistantMessage"]["blocks"][0]["text"]


def test_two_empty_replies_raise_actionable_error():
    task, node = _bare_task_node()
    seen = {"n": 0}

    def handler(stage, payload):
        if stage == "node_ask":
            seen["n"] += 1
            return "   "  # 连续空白
        return "OK"

    learn_ai.set_mock_handler(handler)
    try:
        with pytest.raises(LearnError) as err:
            learn_ai.answer_node_question("u_a", task, node, user_message="")
    finally:
        learn_ai.set_mock_handler(None)

    assert seen["n"] == 2
    assert "重试" in str(err.value)
    assert "模型" in str(err.value)


def test_plain_text_reply_without_json_is_salvaged_without_retry():
    task, node = _bare_task_node()
    plain = "独立电压源的内阻为零，因此把它置零时端口之间没有任何阻碍，等效成一根导线，也就是短路。"
    seen = {"n": 0}

    def handler(stage, payload):
        if stage == "node_ask":
            seen["n"] += 1
            return plain
        return "OK"

    learn_ai.set_mock_handler(handler)
    try:
        res = learn_ai.answer_node_question("u_a", task, node, user_message="")
    finally:
        learn_ai.set_mock_handler(None)

    assert seen["n"] == 1, "正文扎实时不浪费一次重试"
    assert "导线" in res["assistantMessage"]["blocks"][0]["text"]


# --------------------------------------------------------------------------
# 推荐追问：三类意图分治、点名具体符号、按已问/上一批去重
# --------------------------------------------------------------------------
def test_suggestions_prompt_is_separate_and_diagnoses_gaps(ai_env):
    _, calls = ai_env
    task_id = new_task()
    task = learn_store.get_task_detail("u_a", task_id)
    out = learn_ai.generate_point_direct(
        "u_a", task_id, title="独立电压源置零为什么是短路", raw_goal="做题卡在这一步"
    )
    assert "推荐追问由独立环节生成" in calls[-1]["messages"][0]["content"]
    learn_ai.set_mock_handler(_explain_handler(calls, []))
    try:
        learn_ai.refresh_suggestions("u_a", task, {"messages": [out["assistantMessage"]]})
    finally:
        learn_ai.set_mock_handler(None)
    prompt = calls[-1]["messages"][0]["content"]
    assert "已解释清楚的内容不要重复问" in prompt
    assert "符号" in prompt and "跳步" in prompt
    assert "不要脱离题目情境" in prompt and "不要凑数" in prompt
    assert calls[-1]["reasoning_effort"] == "high"
    assert all(intent not in prompt for intent in ("clarity", "extend", "boundary"))


def _explain_handler(calls: list, extra_suggestions: list[str] | None = None):
    """给 node_ask 一个合法讲解，同时把调用记进 calls（自定义桩要自己记账）。"""

    def handler(stage, payload):
        calls.append({"stage": stage, **payload})
        if stage == "node_ask":
            return {
                "explanation": "独立电压源端电压恒为 $U_S$，置零后 $U_S=0$，端口间压降为零，等效为一根导线。",
                "suggestions": list(extra_suggestions or ["那电流源置零为什么是开路？"]),
            }
        if stage == "suggestions":
            return {"suggestions": list(extra_suggestions) if extra_suggestions is not None else ["$R_{eq}$ 会不会出现负值？"]}
        return "OK"

    return handler


def test_suggestions_dedupe_against_questions_already_asked(ai_env):
    _, calls = ai_env
    task_id = new_task()
    task = learn_store.get_task_detail("u_a", task_id)
    node = {
        "id": "ln_fake",
        "question": "为什么独立电压源置零是短路？",
        "messages": [
            {"id": "m1", "role": "user", "content": "为什么是短路？"},
            {"id": "m2", "role": "assistant", "blocks": [{"id": "b1", "text": "端电压恒定为零。"}]},
        ],
    }
    learn_ai.set_mock_handler(
        _explain_handler(calls, ["为什么是短路？", "那电流源置零为什么是开路？", "如果内阻 $R_S$ 不为零还成立吗？"])
    )
    try:
        sugs = learn_ai.refresh_suggestions("u_a", task, node)
    finally:
        learn_ai.set_mock_handler(None)

    assert len(sugs) == 2
    assert "为什么是短路？" not in sugs, "已问过的问题不许换个说法再出现"
    assert sugs[0] == "那电流源置零为什么是开路？"
    assert sugs[1] == "如果内阻 $R_S$ 不为零还成立吗？"
    # 已问清单必须进 Prompt，否则模型无从判断该避开什么
    assert "学生已经问过了" in calls[-1]["messages"][0]["content"]


def test_empty_suggestions_do_not_retry_or_use_templates(ai_env):
    _, calls = ai_env
    task = learn_store.get_task_detail("u_a", new_task())
    node = {"messages": [{"role": "assistant", "content": "$U$ 是端电压，单位为伏特。"}]}
    learn_ai.set_mock_handler(_explain_handler(calls, []))
    try:
        assert learn_ai.refresh_suggestions("u_a", task, node) == []
    finally:
        learn_ai.set_mock_handler(None)
    assert len(calls) == 1
    assert calls[0]["reasoning_effort"] == "high"


@pytest.mark.parametrize("scope", [None, "material", "unverified"])
def test_suggestions_use_available_explanation_with_materials(ai_env, scope):
    _, calls = ai_env
    task = {**learn_store.get_task_detail("u_a", new_task()), "materials": [{"id": "material"}]}
    block = {"id": "b1", "text": "$U$ 是断开负载时测得的端电压。"}
    if scope:
        block["scopeKind"] = scope
    node = {"messages": [{"role": "assistant", "blocks": [
        block, {"id": "b2", "text": "最大功率传输定理。", "scopeKind": "extension"},
    ]}]}
    question = "测量端电压时为什么要断开负载？"

    def handler(stage, payload):
        calls.append(payload)
        return {"suggestions": [{"text": question, "blockId": "b1"}]}

    learn_ai.set_mock_handler(handler)
    try:
        anchors = {}
        assert learn_ai.refresh_suggestions("u_a", task, node, anchors=anchors) == [question]
    finally:
        learn_ai.set_mock_handler(None)
    prompt = calls[-1]["messages"][1]["content"]
    assert block["text"] in prompt
    assert "最大功率传输定理" not in prompt
    assert anchors == {question: "b1"}


@pytest.mark.parametrize(("question", "effort"), [
    ("$R$ 是什么符号？", "low"),
    ("为什么这一项可以消掉？", "medium"),
    ("请从头推导，并分情况核对充分必要条件。", "high"),
])
def test_node_ask_routes_directly_to_selected_effort(ai_env, question, effort):
    _, calls = ai_env
    task = learn_store.get_task_detail("u_a", new_task())
    node = {"id": "ln_x", "question": "怎么求等效内阻？", "messages": []}
    learn_ai.set_mock_handler(_explain_handler(calls))
    try:
        result = learn_ai.answer_node_question("u_a", task, node, user_message=question)
    finally:
        learn_ai.set_mock_handler(None)
    assert len(calls) == 1
    assert calls[0]["reasoning_effort"] == effort
    assert result["assistantMessage"]["suggestionsPending"] is True


def test_effort_parameters_only_go_to_supported_endpoints():
    assert learn_ai._reasoning_options("api.openai.com", "gpt-5-mini", "medium") == {"reasoning_effort": "medium"}
    assert learn_ai._reasoning_options("openrouter.ai", "google/gemini-2.5-flash", "high") == {"reasoning": {"effort": "high"}}
    assert learn_ai._reasoning_options("api.deepseek.com", "deepseek-flash", "medium")["reasoning_effort"] == "low"
    assert learn_ai._reasoning_options("api.deepseek.com", "deepseek-flash", "low") == {"thinking": {"type": "disabled"}}
    assert learn_ai._reasoning_options("custom.example", "gpt-5-mini", "high") == {}
    assert learn_ai._reasoning_options("api.deepseek.com", "deepseek-chat", "high") == {}


def test_refresh_suggestions_excludes_previous_batch(ai_env):
    _, calls = ai_env
    task_id = new_task()
    task = learn_store.get_task_detail("u_a", task_id)
    node = {
        "id": "ln_x",
        "question": "怎么求等效内阻？",
        "messages": [
            {
                "id": "m1",
                "role": "assistant",
                "blocks": [{"id": "b1", "text": "先把独立源置零：电压源短路、电流源开路，再求端口电阻 $R_{eq}$。"}],
                "suggestions": ["为什么电压源要短路？", "受控源怎么办？", "$R_{eq}$ 能直接量吗？"],
            }
        ],
    }

    def handler(stage, payload):
        calls.append({"stage": stage, **payload})
        if stage != "suggestions":
            return "OK"
        return {
            "suggestions": [
                "为什么电压源要短路？",  # 上一批已有，必须换掉
                "只留受控源时 $R_{eq}$ 还能这样求吗？",
                "$R_{eq}$ 会不会出现负值？",
                "测量 $R_{eq}$ 时外加电源取多大？",
            ]
        }

    learn_ai.set_mock_handler(handler)
    try:
        sugs = learn_ai.refresh_suggestions("u_a", task, node)
    finally:
        learn_ai.set_mock_handler(None)

    prompt = calls[-1]["messages"][0]["content"]
    assert "上一批已经给过这几条" in prompt
    assert "为什么电压源要短路？" in prompt
    assert len(sugs) == 3
    assert "为什么电压源要短路？" not in sugs
    assert sugs[0] == "只留受控源时 $R_{eq}$ 还能这样求吗？"
    assert calls[-1]["stage"] == "suggestions"


def test_refresh_suggestions_requires_prior_explanation():
    task, _ = _bare_task_node()
    node = {"id": "ln_empty", "question": "为什么？", "messages": []}
    with pytest.raises(LearnError) as err:
        learn_ai.refresh_suggestions("u_a", task, node)
    assert err.value.status == 400
    assert "还没有讲解内容" in str(err.value)


def test_set_last_suggestions_replaces_in_place(ai_env):
    _, _calls = ai_env
    task_id = new_task()
    nodes = learn_store.replace_or_append_nodes(
        "u_a", task_id, [{"question": "什么叫两个电路等效？", "whyHere": ""}]
    )
    node_id = nodes[0]["id"]
    learn_store.append_node_messages(
        "u_a",
        task_id,
        node_id,
        [
            {"id": "m1", "role": "user", "content": "开讲吧", "at": 1},
            {
                "id": "m2",
                "role": "assistant",
                "blocks": [{"id": "b1", "text": "等效指端口外特性一致。"}],
                "suggestions": ["旧问题一", "旧问题二"],
                "at": 2,
            },
        ],
    )
    updated = learn_store.set_last_suggestions(
        "u_a", task_id, node_id, ["新问题一", "新问题二", "新问题三"]
    )
    assert len(updated["messages"]) == 2, "换一批只替换字段，不新增消息"
    assert updated["messages"][1]["suggestions"] == ["新问题一", "新问题二", "新问题三"]
    assert updated["messages"][1]["blocks"][0]["text"] == "等效指端口外特性一致。"
    assert updated["messages"][0]["content"] == "开讲吧"
    learn_store.append_node_messages("u_a", task_id, node_id, [{"id": "m3", "role": "assistant", "suggestionsPending": True}])
    with pytest.raises(LearnError) as stale:
        learn_store.set_last_suggestions("u_a", task_id, node_id, ["过期推荐"], expected_message_id="m2")
    assert stale.value.status == 409
    updated = learn_store.set_last_suggestions("u_a", task_id, node_id, [], expected_message_id="m3", automatic=True)
    assert updated["messages"][-1]["suggestions"] == []
    assert "suggestionsPending" not in updated["messages"][-1]


def test_set_last_suggestions_rejects_node_without_explanation(ai_env):
    _, _calls = ai_env
    task_id = new_task()
    nodes = learn_store.replace_or_append_nodes(
        "u_a", task_id, [{"question": "什么叫两个电路等效？", "whyHere": ""}]
    )
    with pytest.raises(LearnError) as err:
        learn_store.set_last_suggestions("u_a", task_id, nodes[0]["id"], ["随便"])
    assert err.value.status == 400


# --------------------------------------------------------------------------
# 视觉模型独立凭据：主模型走 A 家、看图走 B 家
# --------------------------------------------------------------------------
class _FakeResp:
    status = 200

    def read(self, _n: int) -> bytes:
        return b'{"choices":[{"message":{"content":"OK"}}]}'


def _install_fake_transport(monkeypatch, seen: dict):
    class FakeConn:
        def __init__(self, host, port=None, **kwargs):
            seen["host"] = host
            seen["port"] = port

        def request(self, method, path, body=None, headers=None):
            seen["path"] = path
            seen["headers"] = dict(headers or {})
            seen["payload"] = json.loads((body or b"{}").decode("utf-8"))

        def getresponse(self):
            return _FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(learn_ai, "_SafeHTTPSConnection", FakeConn)


def test_vision_uses_its_own_endpoint_key_and_model(monkeypatch, ai_env):
    learn_store.save_ai_settings(
        "u_a",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-main-key-123456",
        chat_model="deepseek-chat",
        vision_model="qwen-vl-plus",
        vision_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        vision_api_key="sk-vision-key-abcdef",
        vision_separate=True,
    )
    creds = learn_store.resolve_ai_credentials("u_a")
    assert creds["baseUrl"] == "https://api.deepseek.com/v1"
    assert creds["visionBaseUrl"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert creds["visionApiKey"] == "sk-vision-key-abcdef"

    seen: dict = {}
    _install_fake_transport(monkeypatch, seen)
    learn_ai.set_mock_handler(None)

    learn_ai.call_llm("u_a", [{"role": "user", "content": "hi"}], stage="probe")
    assert seen["host"] == "api.deepseek.com"
    assert seen["headers"]["Authorization"] == "Bearer sk-main-key-123456"
    assert seen["payload"]["model"] == "deepseek-chat"

    learn_ai.call_llm("u_a", [{"role": "user", "content": "看图"}], stage="probe", use_vision=True)
    assert seen["host"] == "dashscope.aliyuncs.com"
    assert seen["path"].startswith("/compatible-mode/v1/chat/completions")
    assert seen["headers"]["Authorization"] == "Bearer sk-vision-key-abcdef"
    assert seen["payload"]["model"] == "qwen-vl-plus"


def test_vision_falls_back_to_main_credentials_when_not_separate(ai_env):
    learn_store.save_ai_settings(
        "u_a",
        provider="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-main-key-123456",
        chat_model="qwen-plus",
        vision_model="qwen-vl-plus",
    )
    creds = learn_store.resolve_ai_credentials("u_a")
    assert creds["visionBaseUrl"] == ""
    assert creds["visionApiKey"] == ""
    public = learn_store.get_ai_settings_public("u_a")
    assert public["visionBaseUrl"] == ""
    assert public["visionApiKeyHint"] == ""

    # 先开独立配置，再关掉：专用地址与密钥必须一起清空，不能留残渣
    learn_store.save_ai_settings(
        "u_a",
        provider="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-main-key-123456",
        chat_model="qwen-plus",
        vision_model="qwen-vl-plus",
        vision_base_url="https://api.openai.com/v1",
        vision_api_key="sk-vision-key-abcdef",
        vision_separate=True,
    )
    assert learn_store.resolve_ai_credentials("u_a")["visionApiKey"] == "sk-vision-key-abcdef"

    learn_store.save_ai_settings(
        "u_a",
        provider="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="",
        chat_model="qwen-plus",
        vision_model="qwen-vl-plus",
        vision_separate=False,
    )
    creds = learn_store.resolve_ai_credentials("u_a")
    assert creds["visionBaseUrl"] == "" and creds["visionApiKey"] == ""
    assert creds["apiKey"] == "sk-main-key-123456", "关掉独立配置不该动主 Key"


def test_vision_base_url_is_validated(ai_env):
    with pytest.raises(LearnError) as err:
        learn_store.save_ai_settings(
            "u_a",
            provider="deepseek",
            base_url="https://api.deepseek.com/v1",
            api_key="sk-main-key-123456",
            chat_model="deepseek-chat",
            vision_base_url="ftp://bad",
            vision_separate=True,
        )
    assert "视觉模型地址" in str(err.value)


def test_vision_ping_sends_real_image(monkeypatch, ai_env):
    learn_store.save_ai_settings(
        "u_a",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-main-key-123456",
        chat_model="deepseek-chat",
        vision_model="qwen-vl-plus",
        vision_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        vision_api_key="sk-vision-key-abcdef",
        vision_separate=True,
    )
    seen: dict = {}
    _install_fake_transport(monkeypatch, seen)
    learn_ai.set_mock_handler(None)

    res = learn_ai.test_connectivity("u_a", vision=True)
    assert res["ok"] is True
    assert res["visionKeySeparate"] is True
    assert res["visionBaseUrl"].endswith("/compatible-mode/v1")
    assert seen["host"] == "dashscope.aliyuncs.com"
    parts = seen["payload"]["messages"][-1]["content"]
    assert any(p.get("type") == "image_url" for p in parts), "视觉自检必须真的带图"


def test_fallback_suggestions_shorten_long_topic_at_punctuation():
    long_topic = "从负载两端看进去，什么叫两个电路等效？"
    short = learn_ai._short_topic(long_topic)
    assert short == "从负载两端看进去", "长标题要在标点处断开，不能硬截成半句"
    sugs = learn_ai._fallback_suggestions(long_topic)
    assert all(long_topic not in s for s in sugs), "兜底文案不该整句复述问题标题"
    assert all(short in s for s in sugs)
    # 短标题原样使用，去掉尾部问号
    assert learn_ai._short_topic("为什么是短路？") == "为什么是短路"


# --------------------------------------------------------------------------
# 推理模型把 token 预算吃光：content 为空但 reasoning_content 有内容
# 这是线上"一直返回空内容"的真实根因（deepseek-flash 讲一道定理要 4000+ 推理 token）
# --------------------------------------------------------------------------
def _install_reasoning_transport(monkeypatch, replies: list[dict], seen: dict):
    """按顺序返回预设响应，并记录每次请求的 max_tokens。"""

    class Resp:
        status = 200

        def __init__(self, body: dict):
            self._body = body

        def read(self, _n: int) -> bytes:
            return json.dumps(self._body, ensure_ascii=False).encode("utf-8")

    class Conn:
        def __init__(self, host, port=None, **kwargs):
            self.idx = len(seen.setdefault("budgets", []))

        def request(self, method, path, body=None, headers=None):
            payload = json.loads((body or b"{}").decode("utf-8"))
            seen["budgets"].append(payload.get("max_tokens") or payload.get("max_completion_tokens"))
            seen["payload"] = payload

        def getresponse(self):
            i = len(seen["budgets"]) - 1
            return Resp(replies[min(i, len(replies) - 1)])

        def close(self):
            pass

    monkeypatch.setattr(learn_ai, "_SafeHTTPSConnection", Conn)


def _reasoning_only(reasoning: str = "先想清楚再写……" * 20) -> dict:
    return {
        "choices": [
            {"finish_reason": "length", "message": {"content": "", "reasoning_content": reasoning}}
        ],
        "usage": {"completion_tokens": 1600},
    }


def _full_reply(text: str = "戴维南定理：开路电压串联等效电阻。") -> dict:
    return {"choices": [{"finish_reason": "stop", "message": {"content": text}}], "usage": {}}


def _save_deepseek(owner: str = "u_a", model: str = "deepseek-flash") -> None:
    learn_store.save_ai_settings(
        owner,
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-main-key-123456",
        chat_model=model,
    )


def test_reasoning_model_empty_content_retries_with_bigger_budget(monkeypatch, ai_env):
    _save_deepseek()
    learn_ai.set_mock_handler(None)
    seen: dict = {}
    _install_reasoning_transport(monkeypatch, [_reasoning_only(), _full_reply()], seen)

    text = learn_ai.call_llm("u_a", [{"role": "user", "content": "讲讲戴维南定理"}], stage="node_explain", max_tokens=1600)

    assert text.startswith("戴维南定理")
    assert len(seen["budgets"]) == 2, "推理吃光预算时必须自动再试一次"
    assert seen["budgets"][0] == 1600
    assert seen["budgets"][1] >= 4000, "第二次必须把预算升上去，否则重试也没意义"


def test_reasoning_model_retry_is_capped_and_still_fails_loudly(monkeypatch, ai_env):
    _save_deepseek()
    learn_ai.set_mock_handler(None)
    seen: dict = {}
    _install_reasoning_transport(monkeypatch, [_reasoning_only(), _reasoning_only()], seen)

    with pytest.raises(LearnError) as err:
        learn_ai.call_llm("u_a", [{"role": "user", "content": "讲讲戴维南定理"}], stage="node_explain", max_tokens=1600)

    msg = str(err.value)
    assert "推理模型" in msg, "错误必须点名原因，不能只说『返回了空内容』"
    assert "deepseek-chat" in msg, "要给出可操作的替换建议"
    assert seen["budgets"][-1] <= 8000, "预算不能无限放大"


def test_plain_model_empty_content_does_not_retry(monkeypatch, ai_env):
    """非推理模型返回空（比如被安全策略拦了）不该白白再发一次大请求。"""
    _save_deepseek(model="deepseek-chat")
    learn_ai.set_mock_handler(None)
    seen: dict = {}
    _install_reasoning_transport(monkeypatch, [{"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}], seen)

    with pytest.raises(LearnError) as err:
        learn_ai.call_llm("u_a", [{"role": "user", "content": "hi"}], stage="node_explain", max_tokens=1600)
    assert "空内容" in str(err.value)
    assert len(seen["budgets"]) == 1


def test_ping_budget_is_enough_for_reasoning_models(monkeypatch, ai_env):
    """连通性自检原来只给 20 token，推理模型必然回空，把"通的"误判成"空的"。"""
    _save_deepseek()
    learn_ai.set_mock_handler(None)
    seen: dict = {}
    _install_reasoning_transport(monkeypatch, [_full_reply("OK")], seen)

    res = learn_ai.test_connectivity("u_a")
    assert res["ok"] is True
    assert seen["budgets"][0] >= 512, f"自检预算太小：{seen['budgets'][0]}"
    assert res["reasoningModel"] is True, "deepseek-flash 应被识别为推理模型"


# --------------------------------------------------------------------------
# 输出截断：JSON 断在半路时既不能报"空白"，也不能用同一预算重问
# --------------------------------------------------------------------------
def _truncated_example(reasoning: str = "先理清译码器输入输出关系……" * 12) -> dict:
    """真实抓到的截断样本：demo 意图只写了 857 字符就撞顶，JSON 缺右括号。"""
    partial = (
        '{"title":"用74LS138判断地址011时的输出","variantReason":"","stem":"已知74LS138译码器",'
        '"steps":[{"id":"step_1","title":"先判断使能","hint":"看使能端","content":"三个使能端均有效",'
        '"conceptLink":"译码器基本功能"},{"id":"step_2","title":"由地址码定位输出","hint":"101对应5",'
        '"content":"地址码 \\(A_2A_1A_0=011\\) 选中 \\(\\overline{Y_3}\\)。又因为74LS138输出低电平有效，'
    )
    return {
        "choices": [
            {"finish_reason": "length", "message": {"content": partial, "reasoning_content": reasoning}}
        ],
        "usage": {"completion_tokens": 2200},
    }


def _truncated_before_steps() -> dict:
    """更极端的截断：连 `steps` 字段都没写到，补括号也救不回来。"""
    partial = '{"title":"74LS138 判断输出","variantReason":"","stem":"已知三个使能端均有效，地址码 011，求输出'
    return {
        "choices": [
            {"finish_reason": "length", "message": {"content": partial, "reasoning_content": "想一想……" * 30}}
        ],
        "usage": {"completion_tokens": 3600},
    }


def _full_example() -> dict:
    obj = {
        "title": "74LS138 使能与输出判断",
        "variantReason": "",
        "stem": "已知 74LS138 三个使能端均有效，地址码为 011，求输出。",
        "steps": [
            {"id": "step_1", "title": "判断使能", "hint": "看三个使能端", "content": "均有效，可以译码。", "conceptLink": "使能条件"},
            {"id": "step_2", "title": "定位输出", "hint": "011 是 3", "content": "选中 Y3，为低电平。", "conceptLink": "最小项"},
        ],
    }
    return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(obj, ensure_ascii=False)}}], "usage": {}}


def test_truncated_json_is_repaired_instead_of_reported_blank():
    """截断的 JSON 只差最后一两个括号，补上就能用——不该让用户看到"空白例题"。"""
    obj = learn_ai._repair_truncated_json(
        '{"title":"判断输出","stem":"已知 011",'
        '"steps":[{"id":"step_1","title":"判断使能","content":"三个使能端均有效"},'
        '{"id":"step_2","title":"定位输出","content":"地址码 011 选中 \\\\(\\\\overline{Y_3}\\\\)'
    )
    assert obj["title"] == "判断输出", "已写好的字段必须保住"
    assert isinstance(obj["steps"], list) and len(obj["steps"]) == 2
    assert obj["steps"][0]["content"] == "三个使能端均有效"


def test_repair_keeps_partial_tail_step():
    """断在最后一句中间时，把引号补上、这一步就还能读——优先保住内容，而不是整条丢掉。"""
    obj = learn_ai._repair_truncated_json(
        '{"steps":[{"title":"一","content":"甲"},{"title":"二","content":"乙"},{"title":"三","content":"丙'
    )
    assert [s["title"] for s in obj["steps"]] == ["一", "二", "三"]
    assert obj["steps"][2]["content"] == "丙", "补引号后残句也要留下，不要变成空字符串"


def test_repair_drops_tail_when_truncated_mid_key():
    """断在键名中间（`"cont`）时补引号也拼不出合法对象，这时才砍掉尾巴。"""
    obj = learn_ai._repair_truncated_json('{"steps":[{"title":"一","content":"甲"},{"title":"二","cont')
    assert [s["title"] for s in obj["steps"]] == ["一"]


def test_repair_returns_empty_for_non_json():
    assert learn_ai._repair_truncated_json("这是一段散文，不是 JSON。") == {}


def test_truncated_reply_is_salvaged_not_blank(monkeypatch, ai_env):
    """真实回归：demo 意图写了 857 字符撞顶，修复后必须能出例题，而不是报"连续两次为空"。"""
    _save_deepseek()
    learn_ai.set_mock_handler(None)
    seen: dict = {}
    _install_reasoning_transport(monkeypatch, [_truncated_example(), _full_example()], seen)

    obj, _raw = learn_ai.call_llm_json(
        "u_a",
        [{"role": "system", "content": "出题"}, {"role": "user", "content": "参考资料：无"}],
        stage="example_gen",
        required_key="steps",
        label="例题",
        max_tokens=3600,
    )
    assert len(obj["steps"]) >= 1, "截断也要救出已经写好的步骤"
    assert seen["budgets"][0] == 3600
    assert max(seen["budgets"]) <= 8000, "抬预算必须有上限"


def test_truncated_twice_fails_with_truncation_reason(monkeypatch, ai_env):
    """连 steps 都没写到就截断时，错误必须说清是"长度截断"，而不是误导用户去查模型是否可用。"""
    _save_deepseek()
    learn_ai.set_mock_handler(None)
    seen: dict = {}
    _install_reasoning_transport(monkeypatch, [_truncated_before_steps(), _truncated_before_steps()], seen)

    with pytest.raises(LearnError) as err:
        learn_ai.call_llm_json(
            "u_a",
            [{"role": "system", "content": "出题"}, {"role": "user", "content": "参考资料：无"}],
            stage="example_gen",
            required_key="steps",
            label="例题",
            max_tokens=3600,
        )
    msg = str(err.value)
    assert "截断" in msg
    assert "推理模型" in msg
    assert "连续两次为空" not in msg, "截断不该被描述成「为空」"
    assert seen["budgets"][0] == 3600
    assert max(seen["budgets"]) <= 8000, "抬预算必须有上限"


def test_example_gen_budget_leaves_room_for_reasoning(monkeypatch, ai_env):
    """例题要写 4~5 步带公式的推导，预算给 2200 会被推理模型的思考吃光。"""
    import inspect

    src = inspect.getsource(learn_ai.generate_example_problem)
    assert "max_tokens=3600" in src, "例题预算至少 3600：思考 + 四步推导都要装得下"


def test_json_tolerates_unescaped_latex_backslash_and_key_alias(ai_env):
    """模型在 JSON 字符串里漏双写 LaTeX 反斜杠（如 \\overline）或把 explanation 写成 content 时，不该误判为空内容。"""
    # 故意传单反斜杠 \overline 和 \parallel（标准 json.loads 会直接抛 Invalid \escape）
    raw_bad_escape = '{"content": "戴维南开路电压为 $\\overline{U}_{oc}$，内阻 $\\parallel$ 并联求法。", "suggestions": ["为什么？"]}'
    raw_single_bs = raw_bad_escape.replace("\\\\", "\\")

    learn_ai.set_mock_handler(lambda stage, payload: raw_single_bs)
    try:
        obj, _ = learn_ai.call_llm_json(
            "u_a",
            [{"role": "user", "content": "讲解"}],
            stage="node_ask",
            required_key="explanation",
        )
        assert "overline" in obj["explanation"]
        assert "parallel" in obj["explanation"]
    finally:
        learn_ai.set_mock_handler(None)


def test_json_preserves_bfnrtu_latex_commands_and_block_splitting():
    """单反斜杠 \\frac / \\bar / \\neq / \\text / \\right / \\underline 不能被 json.loads 吞成控制字符或报错。"""
    raw = (
        '{"explanation": "第一段说明。\\n\\n第二段：$\\frac{n-1}{n} \\neq 0$，'
        '且 $\\bar{X}$、$\\beta$、$\\text{Var}(X)$、$\\times$、$\\theta \\to 0$、'
        '$\\nabla f$、$\\left( \\underline{x} \\right) \\rightarrow 1$，\\u4e2d\\u6587正常。", '
        '"examplePitch": "要不要算一遍 $\\frac{n-1}{n}$？"}'
    )
    parsed = learn_ai._extract_json_obj(raw)
    exp = parsed["explanation"]
    assert "第一段说明。\n\n第二段：" in exp
    for token in (
        r"\frac{n-1}{n}",
        r"\neq 0",
        r"\bar{X}",
        r"\beta",
        r"\text{Var}(X)",
        r"\times",
        r"\theta \to 0",
        r"\nabla f",
        r"\underline{x}",
        r"\right)",
        r"\rightarrow 1",
        "中文正常",
    ):
        assert token in exp, f"missing {token} in {exp!r}"
    assert r"\frac{n-1}{n}" in parsed["examplePitch"]

    # split_into_blocks 不能把含空行的 \[...\] 或 \begin{aligned}...\end{aligned} 切成两半
    md = "推导如下：\n\n\\[\n\\begin{aligned}\na &= b + c \\\\\n\nd &= e + f\n\\end{aligned}\n\\]\n\n结论成立。"
    blocks = learn_ai.split_into_blocks(md)
    assert len(blocks) == 3
    assert blocks[1]["text"].startswith(r"\[") and blocks[1]["text"].endswith(r"\]")
