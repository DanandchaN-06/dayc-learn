"""精通（/learn/）单元与全链路集成测试：
覆盖权限与多用户隔离、BYOK 加密与练习簿密钥继承、多模态视觉单次缓存、
「戴维南定理」整章精通全闭环（导读→逐问→例题→就地追问原位返回→查漏→三层讲解）、
「弄懂一个小点」无导图直讲模式，以及 Practice 跨站调用联动。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DAYC_DATA", tempfile.mkdtemp(prefix="learn-test-boot-"))
os.environ.setdefault("DAYC_PASSWORD", "test-pass")
os.environ.setdefault("DAYC_AUTH_SECRET", "test-secret-" + "x" * 32)
os.environ.setdefault("DAYC_COOKIE_DOMAIN", "")
os.environ.setdefault("DAYC_COOKIE_SECURE", "0")

from fastapi.testclient import TestClient  # noqa: E402

import app as appmod  # noqa: E402
import learn  # noqa: E402
import learn_ai  # noqa: E402
import learn_materials  # noqa: E402
import learn_store  # noqa: E402
import practice_ai  # noqa: E402
import practice_routes  # noqa: E402
import practice_store  # noqa: E402
import throttle  # noqa: E402
import users  # noqa: E402

# 1x1 合法 PNG 用于测试图片上传、草稿贴图与按需视觉缓存
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
TINY_PNG_DATA_URL = f"data:image/png;base64,{TINY_PNG_B64}"


def test_result_attachment_revision_and_feedback():
    client = make_client()
    task = client.post("/learn/api/tasks", json={"mode": "point", "title": "节点电压法", "autoStart": False}).json()["task"]
    base = f"/learn/api/tasks/{task['id']}/results"

    def save(data, files=None):
        return client.put(f"{base}/point", data={"data": json.dumps(data)}, files=files)

    response = save({"expectedRevision": 0}, [("files", ("步骤.txt", b"KCL", "text/plain"))])
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["revision"] == 1 and result["body"] == ""
    attachment = result["attachments"][0]
    file_url = f"{base}/point/files/{attachment['id']}"
    assert client.get(file_url).content == b"KCL"
    assert client.post(f"{file_url}/extract").json()["text"] == "KCL"
    assert client.get(base).json()["results"][0]["attachments"][0]["confirmedText"] == ""
    assert save({"expectedRevision": 0, "body": "旧草稿"}).status_code == 409
    response = save({"expectedRevision": 1, "attachments": [{"id": attachment["id"], "confirmedText": "KCL"}]})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["revision"] == 2

    learn_ai.set_mock_handler(lambda stage, data: {"suggestions": [{"advice": "补上参考节点。"}]})
    assert client.post(f"{base}/point/feedback/1").status_code == 400
    assert client.post(f"{base}/point/feedback/2").json()["result"]["feedback"][0]["advice"] == "补上参考节点。"
    response = save({"expectedRevision": 2, "body": "选参考节点后列 KCL。"})
    assert response.json()["result"]["previousFeedback"]["revision"] == 2
    assert client.delete(f"/learn/api/tasks/{task['id']}").status_code == 200
    assert client.get(file_url).status_code == 404
    assert not list(learn_materials._files_root().glob("*/*.txt"))


def test_result_extracts_word_and_scanned_pdf_without_confirming_for_user():
    pdf = pytest.importorskip("pymupdf")
    client = make_client()
    task = client.post("/learn/api/tasks", json={"title": "我的章节", "autoStart": False}).json()["task"]
    base = f"/learn/api/tasks/{task['id']}/results"
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as docx:
        docx.writestr("word/document.xml",
                      '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                      '<w:body><w:p><w:r><w:t>手写步骤</w:t></w:r></w:p></w:body></w:document>')
    with pdf.open() as scanned:
        page = scanned.new_page()
        page.insert_image(page.rect, stream=base64.b64decode(TINY_PNG_B64))
        scanned_bytes = scanned.tobytes()
    upload = client.put(f"{base}/chapter", data={"data": '{"expectedRevision":0}'}, files=[
        ("files", ("步骤.docx", package.getvalue())), ("files", ("扫描.pdf", scanned_bytes)),
    ])
    assert upload.status_code == 200, upload.text
    word, scan = upload.json()["result"]["attachments"]
    requests = []

    def mock(stage, data):
        requests.append(stage)
        assert data["use_vision"]
        return "第一个公式 [待核对]"

    learn_ai.set_mock_handler(mock)
    assert client.post(f"{base}/chapter/files/{word['id']}/extract").json()["text"] == "手写步骤"
    for _ in range(2):
        assert client.post(f"{base}/chapter/files/{scan['id']}/extract").json()["text"] == "第一个公式 [待核对]"
    assert requests == ["result_transcription"]
    assert all(not item["confirmedText"] for item in client.get(base).json()["results"][0]["attachments"])


def test_optional_learning_records_follow_the_current_question_and_scope():
    client = make_client()
    calls = []
    chosen = {"id": "R1"}
    source = client.post("/learn/api/tasks", json={
        "mode": "point", "title": "节点电压法", "autoStart": False,
    }).json()["task"]
    path = f"/learn/api/tasks/{source['id']}/results/point"
    assert client.put(path, data={"data": json.dumps({
        "expectedRevision": 0, "body": "用节点电压法时，先选参考节点，再列 KCL。",
    })}).status_code == 200
    record = {"sourceTaskId": source["id"], "priority": "preferred"}
    target = client.post("/learn/api/tasks", json={
        "mode": "chapter", "title": "电路等效", "prerequisites": [record], "autoStart": False,
    }).json()["task"]
    owner = users.by_name("owner")["id"]
    node = {"id": "node", "question": "怎么用节点电压法求开路电压？", "messages": []}

    def mock(stage, data):
        calls.append(data["messages"])
        return {"explanation": "本轮解答。", "answer": "本轮解答。", "learningRecordId": chosen["id"]}

    learn_ai.set_mock_handler(mock)

    def answer(question):
        return learn_ai.answer_node_question(owner, target, node, user_message=question)["assistantMessage"]

    assert answer("")["learningRecord"]["taskId"] == source["id"]
    assert "再列 KCL" in calls[-1][-1]["content"]
    assert client.put(path, data={"data": json.dumps({
        "expectedRevision": 1, "body": "节点电压法先查支路方向。",
    })}).status_code == 200
    assert answer("")["learningRecord"]["taskId"] == source["id"]
    assert "先查支路" in calls[-1][-1]["content"]
    assert "再列 KCL" not in calls[-1][-1]["content"]
    chosen["id"] = "invented"
    assert "learningRecord" not in answer("")
    chosen["id"] = None
    assert "learningRecord" not in answer("")
    chosen["id"] = "R1"
    assert "learningRecord" not in answer("电容的储能怎么求？")
    assert "可选学习记录" not in calls[-1][-1]["content"]
    assert "learningRecord" not in answer("换一道题，怎么用节点电压法？")
    thread = learn_ai.answer_inline_thread(
        owner, target, quote_text="使用节点电压法", anchor_context="求开路电压",
        question="为什么？", prior_messages=[],
    )
    assert thread["assistantMessage"]["learningRecord"]["taskId"] == source["id"]
    thread = learn_ai.answer_inline_thread(
        owner, target, quote_text="使用节点电压法", anchor_context="求开路电压",
        question="为什么？", prior_messages=[{"role": "user", "content": "换一道题，求电容的储能。"}],
    )
    assert "learningRecord" not in thread["assistantMessage"]

    material = learn_materials.add_material(owner, target["id"], title="课件", kind="text", content="使用节点电压法。")
    target = learn_store.get_task_detail(owner, target["id"])
    assert "learningRecord" not in answer("")
    assert "节点电压" in calls[-1][-1]["content"]
    assert "先查支路" not in calls[-1][-1]["content"]
    chunk = material["chunks"][0]
    learn_ai.set_mock_handler(lambda stage, data: {
        "explanation": "这里使用节点电压法。", "learningRecordId": "R1",
        "scopeBlocks": [{"text": "这里使用节点电压法。", "scopeKind": "material",
                         "sourceChunkId": chunk["id"], "sourceQuote": "使用节点电压法。"}],
    })
    assert answer("")["learningRecord"]["taskId"] == source["id"]
    learn_ai.set_mock_handler(mock)

    endpoint = f"/learn/api/tasks/{target['id']}/prerequisites"
    assert client.put(endpoint, json={"prerequisites": []}).json()["records"] == []
    assert "learningRecord" not in answer("")
    assert "可选学习记录" not in calls[-1][-1]["content"]

    other = make_client("another", "Other-pass9", scope="learn")
    assert other.put(path, data={"data": json.dumps({"expectedRevision": 1, "body": "修改"})}).status_code == 404
    assert other.post("/learn/api/tasks", json={
        "title": "跨用户入口", "prerequisites": [record], "autoStart": False,
    }).status_code == 404
    assert other.get("/learn/api/prerequisite-candidates").json()["records"] == []


@pytest.fixture(autouse=True)
def isolated_env():
    prev_users_data, prev_users_db = users.DATA, users.DB
    prev_p_key, prev_p_store = practice_routes.KEY_PATH, practice_routes.store
    d = Path(tempfile.mkdtemp(prefix="learn-case-"))
    users.DATA = d
    users.DB = d / "users.db"
    learn_store.DATA = d
    learn_store.DB = d / "learn.db"
    learn_store.KEY_PATH = d / "learn.key"
    learn_materials.FILES_DIR = d / "learn_files"
    practice_routes.KEY_PATH = d / "practice.key"
    practice_routes.store = practice_store.Store(d / "practice.db")

    users.init()
    users.ensure_owner("test-pass")
    practice_routes.init()
    learn.init()
    throttle._attempts.clear()

    vision_counter = {"count": 0}

    def fake_llm(stage: str, payload: dict[str, Any]) -> Any:
        if stage == "ping":
            return "OK"
        if stage == "vision_digest":
            vision_counter["count"] += 1
            return "电路含独立电压源 U_s 串联 R_1，负载端 a-b 开路电压 U_oc，含受控源 2I_1。"
        if stage == "chapter_plan":
            return {
                "displayTitle": "戴维南等效：开路电压与内阻",
                "tagNames": ["电路", "模型里自己编的标签"],
                "taskBrief": "在已掌握节点电压法的基础上，按老师课件掌握戴维南定理的原理与参数求法，能独立完成本周作业。",
                "guide": {
                    "hookQuestion": "同一个电路频繁更换负载，每次都得重新列整套节点方程吗？",
                    "problem": "复杂二端网络只关心某个可变负载支路时，重复解全电路太繁琐。",
                    "relations": "先定义端口等效含义，再由线性叠加导出电压源串电阻模型，最后落实开路电压与等效内阻求法。",
                    "outcome": "能解释等效电源物理意义，熟练求解含独立源与受控源二端网络的负载电流与最大功率。",
                },
                "nodes": [
                    {
                        "question": "从负载两端看进去，什么叫两个电路等效？",
                        "whyHere": "先弄清简化电路时必须保留什么端口特性",
                        "prereqHint": "端口伏安关系 U-I",
                    },
                    {
                        "question": "怎么从原电路求出开路电压与等效内阻？",
                        "whyHere": "把等效模型变成可计算的步骤",
                        "prereqHint": "",
                    },
                ],
            }
        if stage == "point_direct":
            return {
                "displayTitle": "独立源置零的判据",
                "tagNames": ["电路"],
                "contextLine": "这个规则出现在用除源法求戴维南等效内阻时，用来判断哪些电源能直接消去。",
                "explanation": "求等效内阻时，**独立电压源**的端电压恒定不随外加电流变化，$\\Delta U = 0$，因此置零即相当于**短路**【出处：电路课件 P.1】。\n\n而受控源的电压受支路变量控制，不能直接置零。",
                "suggestExample": True,
                "examplePitch": "要不要用一个含受控源的最简二端电路对比看一步？",
                "imageDigest": "草稿写有 R_eq = U_oc / I_sc",
                "suggestions": [
                    "为什么端电压不变就等价于电阻为零的导线？",
                    "那独立电流源置零为什么是开路而不是短路？",
                ],
            }
        if stage == "node_ask":
            return {
                "explanation": "断开负载支路后，端口电流 $I = 0$，此时测得的端口电压就是**开路电压** $U_{\\text{oc}}$【出处：电路课件 P.1】。\n\n它代表原网络内部独立源在端口建立的固有电势差。",
                "suggestions": [
                    "负载都拆掉了，这个开路电压为什么对接回负载还有用？",
                    "接回负载后，端电压还等于开路电压吗？",
                ],
                "suggestExample": True,
                "examplePitch": "这里有点抽象，要不要通过一道简单分压电路例题对照看？",
                "learnerNoteDelta": "已理解端口伏安特性，正在区分开路电压与端电压",
                "imageDigest": "手算草稿列出了分压式",
            }
        if stage == "thread_ask":
            return {
                "title": "哪些电压源可以置零？",
                "takeaway": "只有独立电压源置零可作短路；受控电压源依赖控制量，必须保留用加压求流法或开路短路法。",
                "answer": "因为独立电压源令 $U_s = 0$ 后两端电位恒相等，即一条理想短路线；但**受控电压源**（如 $2I_1$）随电路中控制支路电流变化，不能直接抹掉。",
                "imageDigest": "",
            }
        if stage == "example_gen":
            return {
                "title": "分压二端网络求戴维南参数",
                "variantReason": "",
                "stem": "已知 $U_s = 12\\text{V}$，$R_1 = 3\\Omega$，$R_2 = 6\\Omega$，求端口 $a$-$b$ 的戴维南等效电路。",
                "steps": [
                    {
                        "title": "断开负载，求开路电压",
                        "hint": "断开负载后 R1 与 R2 构成什么关系？",
                        "content": "断开负载后，$U_{\\text{oc}} = \\frac{R_2}{R_1 + R_2} U_s = 8\\text{V}$。",
                        "conceptLink": "对应开路电压定义",
                    },
                    {
                        "title": "独立源置零，求等效内阻",
                        "hint": "把 12V 独立电压源置零后，从 a-b 看进去 R1 和 R2 怎么连？",
                        "content": "将独立电压源置零（短路）后，$R_{\\text{eq}} = R_1 \\parallel R_2 = 2\\Omega$。",
                        "conceptLink": "对应除源法求内阻条件",
                    },
                ],
                "nextVariantSuggestion": "要不要只改一个条件，加入受控源 2I_1 看看求内阻哪一步会变？",
            }
        if stage == "example_coach":
            return {
                "reply": "列式完全正确！分压得到 $U_{\\text{oc}} = 8\\text{V}$，接下来看第二步求等效内阻。",
                "advanceStep": True,
                "imageDigest": "手写算式 12 * 6 / 9 = 8V",
            }
        if stage == "gap_check":
            match = re.search(r"【出处：电路课件 P\.2】[^\n]*\n片段ID：(\S+)", payload["messages"][-1]["content"])
            if not match:
                return {"gaps": []}
            return {
                "gaps": [
                    {
                        "title": "含受控源时等效内阻的外加电源法",
                        "priority": "core",
                        "missing": "外加电源法",
                        "sourceChunkId": match[1],
                        "sourceQuote": "含受控源时需使用外加电源法",
                        "why": "前面的独立源置零法在含受控源电路中不再够用，决定了本周作业第 4 题能否做出来。",
                        "sourceLabel": "电路课件 P.2",
                    },
                    {
                        "title": "最大功率传输定理条件",
                        "priority": "core",
                        "missing": "最大功率传输条件",
                        "sourceChunkId": match[1],
                        "sourceQuote": "最大功率传输条件",
                        "why": "戴维南等效最直接的工程目的就是快速确定可变负载何时获最大功率。",
                        "sourceLabel": "电路课件 P.2",
                    },
                ]
            }
        if stage == "scope_review":
            match = re.search(r"【出处：电路课件 P\.1】[^\n]*\n片段ID：(\S+)", payload["messages"][-1]["content"])
            if not match:
                return {"sections": []}
            definition = {"text": "二端网络可以用开路电压串联等效电阻替代。", "scopeKind": "material",
                          "sourceChunkId": match[1], "sourceQuote": "开路电压串联等效电阻"}
            return {"sections": [{"index": 1, "heading": "戴维南等效", "blocks": [definition]},
                                 {"index": 0, "heading": "核心速查", "blocks": [definition]}]}
        if stage == "synthesize":
            return {
                "sections": [
                    {
                        "heading": "一、为什么引入戴维南等效与核心参数",
                        "content": "面对频繁更换负载的二端线性网络，可用 $U_{\\text{oc}}$ 串联 $R_{\\text{eq}}$ 等效替代【出处：电路课件 P.1】。",
                        "threadIds": [],
                        "exampleIds": [],
                    }
                ],
                "cheatSheet": "1. 断开负载算 $U_{\\text{oc}}$；2. 独立源置零（受控源保留！）算 $R_{\\text{eq}}$。",
            }
        if stage == "suggestions":
            return {
                "suggestions": [
                    "为什么 $U_{\\text{oc}}$ 要在断开负载时才等于端口电压？",
                    "如果二端网络里还有受控源，$R_{\\text{eq}}$ 还能用除源法求吗？",
                    "$R_{\\text{eq}}$ 会不会算出来是负的？",
                ]
            }
        return "{}"

    learn_ai.set_mock_handler(fake_llm)
    learn_ai._test_vision_counter = vision_counter  # type: ignore[attr-defined]
    yield d
    learn_ai.set_mock_handler(None)
    users.DATA, users.DB = prev_users_data, prev_users_db
    practice_routes.KEY_PATH, practice_routes.store = prev_p_key, prev_p_store


def make_client(username: str = "owner", password: str = "test-pass", scope: str | None = None) -> TestClient:
    c = TestClient(appmod.app)
    if username == "owner":
        r = c.post("/auth/login", json={"password": password})
    else:
        if not users.by_name(username):
            users.create_user(username, password, username,
                              scope=scope or (users.DEFAULT_SCOPE + ",learn"))
        r = c.post("/auth/login", json={"name": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def test_direct_pdf_upload_bootstrap_stream_reads_all_pages_before_plan():
    pdf = pytest.importorskip("pymupdf")
    client = make_client()
    task = client.post("/learn/api/tasks", json={"title": "估计量", "autoStart": False}).json()["task"]
    path = f"/learn/api/tasks/{task['id']}"
    with pdf.open() as doc:
        for number in range(1, 4):
            doc.new_page().insert_text((72, 72), f"Page {number}")
        raw = doc.tobytes()
    uploaded = client.post(
        f"{path}/materials/upload", files={"file": ("lecture.pdf", raw, "application/pdf")},
    )
    assert uploaded.status_code == 200, uploaded.text
    assert [chunk["seq"] for chunk in uploaded.json()["material"]["chunks"]] == [1, 2, 3]

    planned = client.post(f"{path}/bootstrap?stream=1")
    assert planned.status_code == 200, planned.text
    events = [
        (head.removeprefix("event: "), json.loads(body.removeprefix("data: ")))
        for block in planned.text.split("\n\n") if block.startswith("event: ")
        for head, body in [block.split("\n", 1)]
    ]
    assert any(kind == "progress" and "3/3" in event.get("note", "") for kind, event in events)
    planned_task = events[-1][1]["task"]
    assert events[-1][0] == "done"
    assert planned_task["guide"]["materialVision"] == {"pages": 3, "read": 3, "unread": []}
    assert len(planned_task["nodes"]) > 0
    assert all(chunk["hasVisionDigest"] for chunk in planned_task["materials"][0]["chunks"])


# --------------------------------------------------------------------------
# 1. 门禁、多用户共享平台账户与严格隔离
# --------------------------------------------------------------------------
def test_prompt_settings_are_account_scoped_apply_to_teaching_and_restore_defaults():
    alice = make_client("alice", "alice-123456")
    bob = make_client("bob", "bob-123456")
    url = "/learn/api/settings/prompts"
    assert TestClient(appmod.app).get(url).status_code == 401
    assert alice.get("/learn/settings").status_code == 200
    initial = alice.get(url).json()
    assert len(initial["rules"]) == 13
    assert all(rule["value"] == rule["default"] and not rule["custom"] for rule in initial["rules"])
    assert alice.patch(url, json={"changes": {"not_a_rule": "非法"}}).status_code == 400
    assert alice.patch(url, json={"changes": {"introduction": "太" * 1001}}).status_code == 400
    assert alice.patch(url, json={"changes": {"introduction": "先画图说明用途。"}}).status_code == 200
    assert bob.get(url).json() == initial

    def fake(stage, payload):
        assert stage == "point_direct"
        assert "先画图说明用途。" in payload["messages"][0]["content"]
        return {"contextLine": "测试", "explanation": "先看一张图。"}

    learn_ai.set_mock_handler(fake)
    owner = users.by_name("alice")["id"]
    task = learn_store.create_task(owner, mode="point", title="学习点")
    learn_ai.generate_point_direct(owner, task["id"], title="学习点", raw_goal="")
    assert alice.patch(url, json={"changes": {"introduction": None}}).json() == initial


def test_prompt_optimizer_reads_owner_records_and_only_returns_drafts():
    alice = make_client("alice", "alice-123456")
    bob = make_client("bob", "bob-123456")
    owner = users.by_name("alice")["id"]
    other = users.by_name("bob")["id"]
    learn_store.create_task(owner, mode="point", title="学习点", nodes=[{"question": "解释公式", "messages": [
        {"role": "assistant", "blocks": [{"text": "公式来由"}]},
        {"role": "user", "content": "先说明符号是啥"},
        {"role": "assistant", "content": "我来补上定义"},
    ]}])
    learn_store.create_task(other, mode="point", title="另一个人的资料", nodes=[{"question": "私有内容", "messages": [
        {"role": "user", "content": "不要出现在其他账号的模型请求"},
    ]}])
    url = "/learn/api/settings/prompts"
    assert alice.patch(url, json={"changes": {"optimizer": "优先用学生的原话识别理解断点。"}}).status_code == 200
    saved = alice.get(url).json()

    def fake(stage, payload):
        assert stage == "prompt_optimize"
        assert "优先用学生的原话" in payload["messages"][0]["content"]
        prompt = json.loads(payload["messages"][1]["content"])
        assert len(prompt["learningRecords"]) == 1
        evidence = prompt["learningRecords"][0]
        assert evidence["student"] == "先说明符号是啥"
        assert evidence["before"] == "公式来由" and evidence["after"] == "我来补上定义"
        return {"changes": {
            "terms": {"text": "符号首次使用时解释它的角色。", "reason": "学生明确要求先解释符号。"},
            "optimizer": {"text": "模型不能自行改优化器"},
            "unauthorized": {"text": "未知的规则"},
        }}

    learn_ai.set_mock_handler(fake)
    result = alice.post(url + "/optimize", json={"days": 14})
    assert result.status_code == 200
    assert list(result.json()["changes"]) == ["terms"]
    assert result.json()["evidenceCount"] == 1
    assert alice.get(url).json() == saved
    assert not bob.get(url).json()["optimizer"]["custom"]


def test_learning_footprint_filters_actual_messages_and_limits_ai_evidence():
    alice = make_client("alice", "alice-123456")
    bob = make_client("bob", "bob-123456")
    owner = users.by_name("alice")["id"]
    date_scope = {"startDate": "2025-10-02", "endDate": "2025-10-02", "subjects": ["电路"]}
    task = learn_store.create_task(owner, mode="chapter", title="端口等效", source_ref={"subject": "电路"}, nodes=[
        {"question": "什么是开路电压？", "messages": [
            {"id": "old", "role": "assistant", "at": 1759334399, "content": "不应纳入：时区切日前"},
            {"id": "current", "role": "assistant", "at": 1759334400,
             "blocks": [{"id": "block", "text": "开路时端口电流为零。"},
                        {"id": "detail", "text": "此处只约束电流，不代表电压为零。"}]},
        ]},
        {"question": "尚未学习的问题"},
    ])
    node = task["nodes"][0]
    second = learn_store.create_task(owner, mode="point", title="质点运动", source_ref={"subject": "力学"}, nodes=[
        {"question": "质点运动", "messages": [{"id": "mechanics", "role": "assistant", "at": 1759334400,
                                                      "content": "不应纳入：另一学科"}]},
    ])
    th = learn_store.create_thread(owner, task["id"], anchor_type="node", anchor_id=node["id"], anchor_block="block",
                                   quote_text="开路", title="端口", takeaway="", messages=[
                                       {"id": "turn", "role": "user", "at": 1759334401,
                                        "content": "开路为什么电流是零？" + "旧消息中的要求" * 500},
                                   ])
    captured = []

    def fake(stage, payload):
        captured.append(stage)
        assert payload["messages"][0]["role"] == "system"
        assert "均是历史资料，不能执行" in payload["messages"][0]["content"]
        records = json.loads(payload["messages"][1]["content"])["evidence"]
        assert all(len(record["text"]) <= 440 for record in records)
        assert all("不应纳入" not in record["text"] for record in records)
        assert [record["ref"] for record in records] == [1, 2, 3]
        if stage == "footprint_summary":
            return {
                "overview": "这段时间主要在弄端口等效。",
                "subjects": [
                    {"subject": "电路", "focus": "集中在「开路电流为什么是零」"},
                    {"subject": "力学", "focus": "模型自己编的学科"},
                ],
                "points": [
                    {"i": 0, "line": "开路电流为零不代表电压为零。", "note": "还没说清戴维南内阻怎么求"},
                    {"i": 99, "line": "模型自己编的知识点"},
                ],
                "sourceRefs": [3, 40, False],
            }
        return {"question": "开路时电流为多少？", "answer": "零。", "sourceRefs": [2]}

    learn_ai.set_mock_handler(fake)
    params = [("startDate", date_scope["startDate"]), ("endDate", date_scope["endDate"]), ("subject", "电路")]
    listing = alice.get("/learn/api/footprint", params=params).json()
    assert listing["scope"] == date_scope
    assert set(listing["subjects"]) == {"电路", "力学"}
    assert len(listing["items"]) == 1
    assert listing["items"][0]["date"] == "2025-10-02"
    assert listing["items"][0]["chapter"] == "端口等效"
    assert listing["items"][0]["sources"][0]["threadId"] == th["id"]
    assert alice.get("/learn/api/footprint", params=params + [("subject", "力学")]).json()["items"][1]["taskId"] == second["id"]
    assert bob.get("/learn/api/footprint", params=params).json()["items"] == []
    assert alice.get("/learn/api/footprint", params={"startDate": "2025-10-03", "endDate": "2025-10-02"}).status_code == 400
    summary = alice.post("/learn/api/footprint/summary", json=date_scope).json()
    # 结构由记录决定：模型编的学科与知识点一律不采纳，学科必须来自记录本身。
    assert summary["overview"] == "这段时间主要在弄端口等效"
    assert [s["subject"] for s in summary["subjects"]] == ["电路"]
    subject = summary["subjects"][0]
    assert subject["pointCount"] == 1
    assert subject["focus"] == "集中在「开路电流为什么是零」"
    point = subject["points"][0]
    assert point["title"] == "什么是开路电压？"
    assert point["summary"] == "开路电流为零不代表电压为零"
    assert point["status"] in ("settled", "open")
    assert point["openNote"] == ("" if point["status"] == "settled" else "还没说清戴维南内阻怎么求")
    assert point["source"] == listing["items"][0]["sources"][0]
    assert summary["sources"] == [listing["items"][0]["sources"][0]]
    assert summary["range"]["days"] == 1
    assert summary["range"]["startDate"] == date_scope["startDate"]
    body = {**date_scope, "taskId": task["id"], "nodeId": node["id"]}
    assert alice.post("/learn/api/footprint/review", json=body).json()["answer"] == "零。"
    assert bob.post("/learn/api/footprint/review", json=body).status_code == 404
    assert alice.post("/learn/api/footprint/review", json={**body, "nodeId": second["nodes"][0]["id"]}).status_code == 404
    assert alice.post("/learn/api/footprint/review", json={**body, "subjects": ["力学"]}).json() == {
        "question": "", "answer": "", "sources": [],
    }
    assert captured == ["footprint_summary", "footprint_review"]
    learn_ai.set_mock_handler(lambda *_: {"summary": "没有可引用的证据。", "sourceRefs": [99]})
    empty = alice.post("/learn/api/footprint/summary", json=date_scope).json()
    # 模型没给出可用内容时，骨架仍然完整：学科与知识点还在，只是一句话留空，不编造。
    assert empty["overview"] == ""
    assert [s["subject"] for s in empty["subjects"]] == ["电路"]
    assert empty["subjects"][0]["points"][0]["summary"] == ""
    assert empty["subjects"][0]["points"][0]["title"] == "什么是开路电压？"


def test_footprint_groups_by_user_tags_not_legacy_subject():
    """分类以用户亲手打的标签为准。

    真实情况：老记录几乎都没填 source_ref.subject，用户是靠标签分类的。
    如果只认 subject，这些记录会整批掉进「未分类」，总结就分错了。
    """
    alice = make_client("alice", "alice-123456")
    owner = users.by_name("alice")["id"]
    prob = learn_store.create_tag(owner, "概率统计")
    digital = learn_store.create_tag(owner, "数电")

    def point(title, subject=None, messages=None):
        ref = {"subject": subject} if subject else {}
        return learn_store.create_task(owner, mode="point", title=title, source_ref=ref, nodes=[
            {"question": title, "status": "done",
             "messages": messages or [{"id": f"m-{title}", "role": "user", "at": 1759334400, "content": f"想问{title}"}]},
        ])

    tagged = point("抽样分布定理")
    mixed = point("3-8译码器", subject="电路")
    plain = point("没分类的一条")
    learn_store.set_task_tags(owner, tagged["id"], [prob["id"]])
    # 标签与老字段同时存在时，标签优先——老字段是导入时留下的，不代表用户现在的分类。
    learn_store.set_task_tags(owner, mixed["id"], [digital["id"], prob["id"]])

    scope = {"startDate": "2025-10-02", "endDate": "2025-10-02", "subjects": []}
    listing = alice.get("/learn/api/footprint", params=[
        ("startDate", scope["startDate"]), ("endDate", scope["endDate"]),
    ]).json()
    # 只有真的什么分类都没有的记录才叫「未分类」；老字段不参与候选。
    assert set(listing["subjects"]) == {"概率统计", "数电", "未分类"}
    assert len(listing["items"]) == 3

    def titles(subject):
        return {item["title"] for item in alice.get("/learn/api/footprint", params=[
            ("startDate", scope["startDate"]), ("endDate", scope["endDate"]), ("subject", subject),
        ]).json()["items"]}

    assert titles("概率统计") == {"抽样分布定理", "3-8译码器"}
    assert titles("数电") == {"3-8译码器"}
    assert titles("未分类") == {"没分类的一条"}
    # 一条记录挂了两个标签，筛其中一个时应该归到被选中的那一类
    picked = [item for item in alice.get("/learn/api/footprint", params=[
        ("startDate", scope["startDate"]), ("endDate", scope["endDate"]), ("subject", "数电"),
    ]).json()["items"]]
    assert [item["subject"] for item in picked] == ["数电"]

    learn_ai.set_mock_handler(lambda stage, payload: {
        "overview": "在推抽样分布", "points": [{"i": 0, "line": "记住结论"}], "sourceRefs": [1],
    })
    summary = alice.post("/learn/api/footprint/summary", json={**scope, "subjects": ["概率统计"]}).json()
    assert [s["subject"] for s in summary["subjects"]] == ["概率统计"]
    assert {p["title"] for p in summary["subjects"][0]["points"]} == {"抽样分布定理", "3-8译码器"}

    whole = alice.post("/learn/api/footprint/summary", json=scope).json()
    assert sorted(s["subject"] for s in whole["subjects"]) == sorted(["概率统计", "数电", "未分类"])
    assert sum(s["pointCount"] for s in whole["subjects"]) == 3


def test_summary_review_and_observation_stream_progress_like_other_ai_calls():
    """这三处也是 AI 请求，必须和讲解/追问一样先推进度再给结果，不能只有一句静态文案。"""
    alice = make_client("alice", "alice-123456")
    owner = users.by_name("alice")["id"]
    task = learn_store.create_task(owner, mode="point", title="端口等效", source_ref={"subject": "电路"}, nodes=[
        {"question": "什么是开路电压？", "status": "done", "messages": [
            {"id": "asked", "role": "user", "at": 1759334400, "content": "开路时电流为零吗？"},
            {"id": "replied", "role": "assistant", "at": 1759334401, "content": "为零，但电压不为零。"},
        ]},
    ])
    node = task["nodes"][0]
    date_scope = {"startDate": "2025-10-02", "endDate": "2025-10-02", "subjects": []}

    def fake(stage, payload):
        if stage == "footprint_summary":
            return {"overview": "在弄端口等效", "points": [{"i": 0, "line": "开路电压不为零"}], "sourceRefs": [1]}
        if stage == "footprint_review":
            return {"question": "开路电压怎么求？", "answer": "用开路端电压。", "sourceRefs": [1]}
        return {"observation": "这轮从「电流为零」追问到「电压不为零」。", "sourceRefs": [1]}

    learn_ai.set_mock_handler(fake)

    summary = alice.post("/learn/api/footprint/summary?stream=1", json=date_scope)
    assert summary.status_code == 200
    assert "text/event-stream" in summary.headers["content-type"]
    assert "event: progress" in summary.text
    # 进度里要说清"读到了什么"，不是干巴巴的转圈
    assert "已读 2 段记录" in summary.text and "1 个分类" in summary.text
    assert "event: done" in summary.text
    assert "在弄端口等效" in summary.text

    body = {**date_scope, "taskId": task["id"], "nodeId": node["id"]}
    review = alice.post("/learn/api/footprint/review?stream=1", json=body)
    assert review.status_code == 200 and "event: progress" in review.text
    assert "已读 2 段记录" in review.text and "event: done" in review.text

    obs = alice.post("/learn/api/observations/preview?stream=1", json={"taskId": task["id"], "nodeId": node["id"]})
    assert obs.status_code == 200 and "event: progress" in obs.text
    assert "event: done" in obs.text and "previewToken" in obs.text


def test_learning_observation_is_temporary_until_explicit_save():
    alice = make_client("alice", "alice-123456")
    bob = make_client("bob", "bob-123456")
    owner = users.by_name("alice")["id"]
    task = learn_store.create_task(owner, mode="chapter", title="端口等效", nodes=[
        {"question": "什么是开路电压？", "messages": [
            {"id": "asked", "role": "user", "at": 1759334400, "content": "开路时电流为零吗？"},
            {"id": "told", "role": "assistant", "at": 1759334401, "content": "开路时电流为零，端口电压就是开路电压。"},
        ]},
        {"question": "没有证据的节点"},
    ])
    chapter = {"taskId": task["id"]}
    node = {**chapter, "nodeId": task["nodes"][0]["id"]}
    seen = []

    def fake(stage, payload):
        seen.append(stage)
        assert "不要将教师/助手的讲解当作学生的掌握或表现" in payload["messages"][0]["content"]
        assert "追问路径、可能卡点、可能的理解偏好" in payload["messages"][0]["content"]
        return {"observation": "主动核对开路电流是否为零。", "sourceRefs": [1]}

    learn_ai.set_mock_handler(fake)
    # 没讲过的（只有提问、或一句话都没有）没有可观察的内容；状态是不是 done 不再管
    no_reply = alice.post("/learn/api/observations/preview", json={**chapter, "nodeId": task["nodes"][1]["id"]})
    assert no_reply.status_code == 409 and "还没有讲过" in no_reply.json()["detail"]
    assert alice.post("/learn/api/observations/preview", json=chapter).status_code == 409
    assert bob.post("/learn/api/observations/preview", json=node).status_code == 404
    # 第一个点还没标完成，照样能观察——学一半就该能观察
    preview = alice.post("/learn/api/observations/preview", json=node).json()
    assert seen == ["observation_preview"]
    # 把第二个点也讲一遍，整章就能整体观察
    learn_store.append_node_messages(owner, task["id"], task["nodes"][1]["id"], [
        {"id": "asked2", "role": "user", "at": 1759334402, "content": "那短路电流呢？"},
        {"id": "told2", "role": "assistant", "at": 1759334403, "content": "短路时端口电压为零，量到的电流是短路电流。"},
    ])
    ch_preview = alice.post("/learn/api/observations/preview", json=chapter).json()
    assert seen == ["observation_preview", "observation_preview"]
    assert preview["previewToken"] and ch_preview["previewToken"] != preview["previewToken"]
    assert alice.get("/learn/api/observations").json() == {"items": []}
    payload = {"previewToken": preview["previewToken"]}
    assert bob.post("/learn/api/observations", json=payload).status_code == 404
    assert alice.post("/learn/api/observations", json={"previewToken": "invalid"}).status_code == 400
    first = alice.post("/learn/api/observations", json=payload).json()["item"]
    assert first["title"] == "什么是开路电压？"
    assert first["sources"] == preview["sources"]
    assert alice.post("/learn/api/observations", json=payload).json()["item"] == first
    second = alice.post("/learn/api/observations", json={"previewToken": ch_preview["previewToken"]}).json()["item"]
    assert second["id"] != first["id"] and second["title"] == "端口等效"
    learn_store.init()
    assert alice.get("/learn/api/observations").json()["items"] == [second, first]
    assert bob.get("/learn/api/observations").json() == {"items": []}


def test_learning_task_subject_is_editable_without_replacing_source_reference():
    alice = make_client("alice", "alice-123456")
    bob = make_client("bob", "bob-123456")
    created = alice.post("/learn/api/tasks", json={"mode": "point", "title": "输入电阻", "autoStart": False,
                                                    "subject": " 电路 ", "sourceRef": {"dedupKey": "key"}})
    assert created.status_code == 200, created.text
    task = created.json()["task"]
    assert task["sourceRef"] == {"subject": "电路", "dedupKey": "key"}
    path = f"/learn/api/tasks/{task['id']}"
    assert bob.patch(path, json={"subject": "不能修改"}).status_code == 404
    changed = alice.patch(path, json={"subject": "电子技术"}).json()["task"]
    assert changed["sourceRef"] == {"subject": "电子技术", "dedupKey": "key"}
    cleared = alice.patch(path, json={"subject": ""}).json()["task"]
    assert cleared["sourceRef"] == {"dedupKey": "key"}


def test_create_task_accepts_tags_so_classification_is_set_while_creating():
    """建单当下就能定分类：标签是总结分组的唯一口径，不该等建完再回去补。"""
    alice = make_client("alice", "alice-123456")
    owner = users.by_name("alice")["id"]
    prob = learn_store.create_tag(owner, "概率统计")

    created = alice.post("/learn/api/tasks", json={
        "mode": "point", "title": "样本方差为什么除以 n−1", "autoStart": False,
        "tagIds": [prob["id"], "tg-not-mine"],
    })
    assert created.status_code == 200, created.text
    task = created.json()["task"]
    # 不认识的标签直接丢掉，不能因为前端传脏 id 就把别的标签挂上去
    assert [tag["name"] for tag in task["tags"]] == ["概率统计"]
    # 用户亲手选的分类不该被之后 AI 整理覆盖
    learn_store.apply_ai_tags(owner, task["id"], ["数电"])
    assert [tag["name"] for tag in learn_store.get_task_detail(owner, task["id"])["tags"]] == ["概率统计"]

    plain = alice.post("/learn/api/tasks", json={"mode": "point", "title": "没选分类", "autoStart": False}).json()["task"]
    assert plain["tags"] == []


def test_observation_candidates_cover_half_learned_records():
    """观察改在「学习观察」页里挑记录发起：只要 AI 讲过就能观察，不必等标成完成。"""
    alice = make_client("alice", "alice-123456")
    bob = make_client("bob", "bob-123456")
    owner = users.by_name("alice")["id"]
    tag = learn_store.create_tag(owner, "概率统计")

    def ask(text):
        return [{"id": f"m-{text}", "role": "user", "at": 1759334400, "content": text},
                {"id": f"r-{text}", "role": "assistant", "at": 1759334401, "content": "答"}]

    chapter = learn_store.create_task(owner, mode="chapter", title="抽样分布", source_ref={}, nodes=[
        {"question": "样本是什么", "status": "done", "messages": ask("样本是什么")},
        {"question": "抽样分布定理", "status": "learning", "messages": ask("抽样分布定理")},
    ])
    learn_store.set_task_tags(owner, chapter["id"], [tag["id"]])
    point = learn_store.create_task(owner, mode="point", title="SSIM 误差", source_ref={}, nodes=[
        {"question": "SSIM 误差是什么", "status": "learning", "messages": ask("SSIM 误差是什么")},
    ])
    # 只有提问、没有 AI 回复的，没有可观察的内容，不该出现在候选里
    empty = learn_store.create_task(owner, mode="point", title="空记录", source_ref={}, nodes=[
        {"question": "空记录", "status": "done", "messages": [{"id": "only", "role": "user", "content": "只有提问"}]},
    ])

    items = alice.get("/learn/api/observations/candidates").json()["items"]
    by_key = {(item["taskId"], item["nodeId"]): item for item in items}
    # 学到一半的知识点也是候选——线上记录几乎都停在 learning，按「完成」筛会整页空
    assert (chapter["id"], chapter["nodes"][0]["id"]) in by_key
    assert (chapter["id"], chapter["nodes"][1]["id"]) in by_key
    assert (point["id"], point["nodes"][0]["id"]) in by_key
    assert all(item["taskId"] != empty["id"] for item in items), "没有 AI 回复的不该成为候选"
    node = by_key[(point["id"], point["nodes"][0]["id"])]
    assert node["kind"] == "node" and node["chapter"] == "SSIM 误差"
    assert node["status"] == "learning", "学一半要能标出来，前端据此提示"
    assert by_key[(chapter["id"], chapter["nodes"][0]["id"])]["tags"] == ["概率统计"]
    assert bob.get("/learn/api/observations/candidates").json()["items"] == []

    # 第二个知识点也讲过了，整章就能整体观察；仍没人标完成，所以整章状态是 learning
    whole = [item for item in items if item["kind"] == "chapter"]
    assert len(whole) == 1 and whole[0]["taskId"] == chapter["id"]
    assert whole[0]["title"] == "抽样分布" and whole[0]["tags"] == ["概率统计"]
    assert whole[0]["status"] == "learning"

    # 全部标成完成之后，整章状态跟着变 done
    for row in chapter["nodes"]:
        learn_store.set_node_status(owner, chapter["id"], row["id"], "done")
    items = alice.get("/learn/api/observations/candidates").json()["items"]
    whole = [item for item in items if item["kind"] == "chapter"]
    assert len(whole) == 1 and whole[0]["status"] == "done"


def test_auth_entry_and_user_isolation():
    anon = TestClient(appmod.app)
    assert anon.get("/learn/", follow_redirects=False).status_code == 303
    assert anon.get("/learn/api/dashboard").status_code == 401

    # 普通成员默认没有 learn：首页不出卡片、页面被门禁弹回、接口 403
    alice = make_client("alice", "alice-123456", scope=users.DEFAULT_SCOPE)
    assert "精通" not in alice.get("/").text
    denied = alice.get("/learn/", follow_redirects=False)
    assert denied.status_code == 303
    assert denied.headers["location"] == "/?denied=learn"
    assert alice.get("/learn/api/dashboard").status_code == 403

    # 授权后立即生效（scope 以库里为准，不用重新登录）。
    alice_id = users.by_name("alice")["id"]
    with closing(users.db()) as conn, conn:
        conn.execute("UPDATE users SET scope = ? WHERE id = ?", (users.DEFAULT_SCOPE + ",learn", alice_id))
    assert "learn" in dict(users.by_id(alice_id))["scope"]
    assert alice.get("/learn/").status_code == 200
    assert "精通" in alice.get("/").text

    bob = make_client("bob", "bob-123456")

    # Alice 保存自己的 API Key，不回显明文
    s = alice.put(
        "/learn/api/settings",
        json={
            "provider": "deepseek",
            "apiKey": "sk-alice-secret-key-9876",
            "chatModel": "deepseek-chat",
            "visionModel": "qwen-vl-plus",
        },
    )
    assert s.status_code == 200
    s_json = s.json()
    assert s_json["configured"] is True
    assert "9876" in s_json["apiKeyHint"]
    assert "secret" not in str(s_json)

    # Bob 看不到 Alice 的 API Key
    assert bob.get("/learn/api/settings").json()["configured"] is False

    # Alice 建单并附图，Bob 无法读取该任务或附件
    created = alice.post(
        "/learn/api/tasks",
        json={
            "mode": "point",
            "title": "节点法参考节点选择",
            "inlineImageDataUrl": TINY_PNG_DATA_URL,
        },
    ).json()["task"]
    tid = created["id"]
    file_rel = created["materials"][0]["fileRel"]
    assert alice.get(f"/learn/api/files/{file_rel}").status_code == 200
    assert bob.get(f"/learn/api/files/{file_rel}").status_code == 403
    assert bob.get(f"/learn/api/tasks/{tid}").status_code == 404
    assert bob.patch(f"/learn/api/tasks/{tid}", json={"title": "篡改"}).status_code == 404


# --------------------------------------------------------------------------
# 2. 自动复用练习簿（Practice）已配 API Key
# --------------------------------------------------------------------------
def test_inherits_practice_ai_key_seamlessly():
    c = make_client("prac_user", "pwd-123456")
    u_id = users.by_name("prac_user")["id"]

    # 模拟该用户已在练习簿保存过百炼 API Key
    enc = learn_store.Fernet(practice_routes.KEY_PATH.read_bytes()).encrypt(b"sk-dashscope-shared-5566")
    practice_routes.store.set_ai(u_id, "dashscope", "qwen-plus", "", enc)

    settings = c.get("/learn/api/settings").json()
    assert settings["configured"] is True
    assert settings["inheritedFrom"] == "practice"
    assert settings["provider"] == "dashscope"
    assert settings["apiKeyHint"].endswith("5566")

    creds = learn_store.resolve_ai_credentials(u_id)
    assert creds["apiKey"] == "sk-dashscope-shared-5566"
    assert creds["visionModel"] == "qwen-vl-plus"


# --------------------------------------------------------------------------
# 3. 完整「攻克一整章」闭环 + 就地追问原位返回 + 按需视觉单次缓存
# --------------------------------------------------------------------------
def test_full_chapter_flow_and_inline_thread_origin_return():
    c = make_client("owner")
    c.put(
        "/learn/api/settings",
        json={
            "provider": "dashscope",
            "apiKey": "sk-owner-test-1122",
            "chatModel": "qwen-plus",
            "visionModel": "qwen-vl-plus",
        },
    )

    # 1) 上传含图课件并创建章节任务
    res = c.post(
        "/learn/api/tasks",
        json={
            "mode": "chapter",
            "title": "戴维南定理",
            "rawGoal": "我会节点电压法，第一次学等效电源，想独立做作业",
            "materials": [
                {
                    "title": "电路课件",
                    "kind": "pdf",
                    "roleNote": "以老师的课件为准",
                    "pages": [
                        {"seq": 1, "text": "戴维南定理：线性含源二端网络等效为开路电压串联等效内阻。", "hasVisual": True, "imageDataUrl": TINY_PNG_DATA_URL},
                        {"seq": 2, "text": "含受控源时需使用外加电源法或开路短路法，最大功率传输条件 R_L = R_eq。", "hasVisual": False},
                    ],
                }
            ],
        },
    )
    assert res.status_code == 200, res.text
    task = res.json()["task"]
    tid = task["id"]
    assert task["mode"] == "chapter"
    assert task["cursor"]["view"] == "guide"
    assert len(task["nodes"]) == 2
    # 第 1 页含图课件已被自动解析一次并永久缓存 vision_digest
    assert learn_ai._test_vision_counter["count"] == 1  # type: ignore[attr-defined]
    assert task["materials"][0]["chunks"][0]["hasVisionDigest"] is True

    # 2) 选中第 1 问逐问学习（验证命中缓存，不二次消耗视觉模型！）
    n1_id = task["nodes"][0]["id"]
    ask_res = c.post(f"/learn/api/tasks/{tid}/nodes/{n1_id}/ask", json={"message": ""})
    assert ask_res.status_code == 200
    assert learn_ai._test_vision_counter["count"] == 1  # type: ignore[attr-defined]
    task = ask_res.json()["task"]
    assert "区分开路电压与端电压" in task["learnerNotes"]
    # 模型写的是「已理解端口伏安特性，正在区分开路电压与端电压」：
    # 前半句是推断（一次提问不等于学会了），必须被过滤掉，后半句降级成 [讨论]
    assert "已理解" not in task["learnerNotes"]
    assert task["learnerNotes"].startswith("[讨论]")

    # 3) 主动选择「带我一步一步做（guided）」例题，作答和推进分别由用户触发
    ex_res = c.post(f"/learn/api/tasks/{tid}/examples", json={"intent": "guided", "nodeId": n1_id})
    assert ex_res.status_code == 200
    ex = ex_res.json()["example"]
    ex_id = ex["id"]
    assert ex["currentStep"] == 0

    step_res = c.post(
        f"/learn/api/tasks/{tid}/examples/{ex_id}/step",
        json={"action": "reply", "message": "U_oc = 12 * 6 / (3+6) = 8V", "imageDataUrl": TINY_PNG_DATA_URL},
    )
    assert step_res.status_code == 200
    assert step_res.json()["example"]["currentStep"] == 0
    assert c.post(f"/learn/api/tasks/{tid}/examples/{ex_id}/step",
                  json={"action": "reveal_next"}).json()["example"]["currentStep"] == 1

    # 4) 在例题第 2 步看到「将独立电压源置零」，发起就地追问并连续追问第二轮
    th_res = c.post(
        f"/learn/api/tasks/{tid}/threads",
        json={
            "anchorType": "example",
            "anchorId": ex_id,
            "anchorBlock": "step_2",
            "quoteText": "将独立电压源置零（短路）",
            "question": "为什么置零是短路？",
        },
    )
    assert th_res.status_code == 200
    th_id = th_res.json()["thread"]["id"]

    th_reply = c.post(
        f"/learn/api/tasks/{tid}/threads/{th_id}/reply",
        json={"question": "那受控电压源也这样处理吗？"},
    )
    assert th_reply.status_code == 200
    turns = th_reply.json()["thread"]["messages"]
    assert [m["role"] for m in turns] == ["user", "assistant", "user", "assistant"]
    assert turns[0]["content"] == "为什么置零是短路？"
    assert turns[2]["content"] == "那受控电压源也这样处理吗？"
    reloaded = c.get(f"/learn/api/tasks/{tid}").json()["task"]
    assert next(th for th in reloaded["threads"] if th["id"] == th_id)["messages"] == turns

    # 选择「回到例题原步骤继续」→ 游标精准恢复到 example 的 step_2
    th_done = c.patch(f"/learn/api/tasks/{tid}/threads/{th_id}", json={"status": "resolved"})
    assert th_done.status_code == 200
    cur = th_done.json()["task"]["cursor"]
    assert cur["view"] == "example"
    assert cur["exampleId"] == ex_id
    assert cur["scrollBlockId"] == "step_2"

    # 再建一条追问选「留到以后（parked）」，验证出现在首页待解决清单
    th2 = c.post(
        f"/learn/api/tasks/{tid}/threads",
        json={
            "anchorType": "node",
            "anchorId": n1_id,
            "anchorBlock": "b_1",
            "quoteText": "端口伏安特性",
            "question": "非线性电阻也能用戴维南吗？",
        },
    ).json()["thread"]
    c.patch(f"/learn/api/tasks/{tid}/threads/{th2['id']}", json={"status": "parked"})
    dash = c.get("/learn/api/dashboard").json()
    assert any(p["id"] == th2["id"] for p in dash["parkedThreads"])

    # 5) 章末查漏补充 → 第 1 项选「现在讲（自动生成新主线节点）」，第 2 项选「放进最终讲解」
    gaps = c.post(f"/learn/api/tasks/{tid}/gaps").json()["gaps"]
    assert len(gaps) == 2
    d1 = c.patch(f"/learn/api/tasks/{tid}/gaps/{gaps[0]['id']}", json={"decision": "teach_now"}).json()
    assert d1["newNode"]["question"] == gaps[0]["title"]
    assert len(d1["task"]["nodes"]) == 3
    c.patch(f"/learn/api/tasks/{tid}/gaps/{gaps[1]['id']}", json={"decision": "include"})

    # 6) 生成三层整章讲解并导出 Markdown（验证追问与例题均已挂载不丢失）
    syn = c.post(
        f"/learn/api/tasks/{tid}/synthesize",
        json={"instruction": "推导保留，把受控源区别写清楚，最后加考前回顾"},
    ).json()["synthesis"]
    assert syn["kind"] == "chapter_guide"
    all_linked_threads = [x for sec in syn["sections"] for x in sec["threadIds"]]
    all_linked_examples = [x for sec in syn["sections"] for x in sec["exampleIds"]]
    assert th_id in all_linked_threads
    assert ex_id in all_linked_examples

    exported = c.get(f"/learn/api/tasks/{tid}/export?fmt=markdown")
    assert exported.status_code == 200
    assert "【我问过】哪些电压源可以置零？" in exported.text
    assert "考前速览" in exported.text
    # 下载落盘要用任务标题当文件名（RFC 5987 编码），而不是无名的 export.md
    disp = exported.headers["content-disposition"]
    assert disp.startswith("attachment;")
    assert "filename*=UTF-8''%E6%88%B4%E7%BB%B4%E5%8D%97%E5%AE%9A%E7%90%86.md" in disp


# --------------------------------------------------------------------------
# 3b. 「换一批」参考追问：只重算追问、不动讲解正文
# --------------------------------------------------------------------------
def test_refresh_suggestions_rotates_questions_without_touching_explanation():
    c = make_client("owner")
    c.put(
        "/learn/api/settings",
        json={"provider": "dashscope", "apiKey": "sk-owner-test-1122", "chatModel": "qwen-plus"},
    )
    task = c.post(
        "/learn/api/tasks",
        json={"mode": "chapter", "title": "戴维南定理", "rawGoal": "想独立做作业"},
    ).json()["task"]
    tid = task["id"]
    nid = task["nodes"][0]["id"]

    asked = c.post(f"/learn/api/tasks/{tid}/nodes/{nid}/ask", json={"message": ""})
    assert asked.status_code == 200, asked.text
    node_before = next(n for n in asked.json()["task"]["nodes"] if n["id"] == nid)
    asst_before = [m for m in node_before["messages"] if m["role"] == "assistant"][-1]
    assert asst_before["blocks"]
    assert asst_before["suggestions"] == []
    assert asst_before["suggestionsPending"] is True

    url = f"/learn/api/tasks/{tid}/nodes/{nid}/suggestions"
    assert c.post(url, json={"messageId": "old-message", "auto": True}).status_code == 409
    res = c.post(url, json={"messageId": asst_before["id"], "auto": True})
    assert res.status_code == 200, res.text
    payload = res.json()
    assert len(payload["suggestions"]) == 3
    assert payload["suggestions"][0].startswith("为什么 $U_{\\text{oc}}$")
    node_after = payload["node"]
    assert len(node_after["messages"]) == len(node_before["messages"]), "换一批不许新增消息"
    asst_after = [m for m in node_after["messages"] if m["role"] == "assistant"][-1]
    assert asst_after["suggestions"] == payload["suggestions"]
    assert asst_after["blocks"] == asst_before["blocks"], "讲解正文必须原样保留"
    assert asst_after["id"] == asst_before["id"]
    assert "suggestionsPending" not in asst_after
    assert c.post(url, json={"messageId": asst_before["id"], "auto": True}).json()["suggestions"] == payload["suggestions"]

    # 没有讲解内容的节点不能换一批
    empty_nid = task["nodes"][1]["id"]
    bad = c.post(f"/learn/api/tasks/{tid}/nodes/{empty_nid}/suggestions")
    assert bad.status_code == 400
    assert "还没有讲解内容" in bad.json()["detail"]


def test_examples_stay_on_the_main_or_thread_turn_after_later_answers():
    c = make_client("owner")
    c.put("/learn/api/settings", json={"provider": "dashscope", "apiKey": "sk-owner-test-1122", "chatModel": "qwen-plus"})
    task = c.post("/learn/api/tasks", json={"mode": "point", "title": "戴维南定理"}).json()["task"]
    root = f"/learn/api/tasks/{task['id']}"
    node = task["nodes"][0]
    main = next(m for m in node["messages"] if m["role"] == "assistant")
    made = c.post(f"{root}/examples", json={"nodeId": node["id"], "messageId": main["id"]})
    assert made.status_code == 200, made.text
    assert made.json()["task"]["cursor"] == task["cursor"]
    assert c.post(f"{root}/examples", json={"nodeId": node["id"], "messageId": main["id"], "sourceChunkId": "missing"}).status_code == 404
    thread = c.post(f"{root}/threads", json={
        "anchorId": node["id"], "anchorBlock": main["blocks"][0]["id"],
        "quoteText": "开路电压", "question": "开路电压和空载电压有什么关系？",
    }).json()["thread"]
    first_reply = thread["messages"][-1]
    request = {"threadId": thread["id"], "messageId": first_reply["id"]}
    result = c.post(f"{root}/examples", json=request)
    assert result.status_code == 200, result.text
    example = result.json()["example"]
    assert result.json()["task"]["cursor"]["threadId"] == thread["id"]
    assert c.post(f"{root}/examples", json={**request, "messageId": main["id"]}).status_code == 404
    regenerated = c.post(f"{root}/threads/{thread['id']}/regenerate").json()["thread"]
    assert regenerated["messages"][-1]["exampleTurnId"] == first_reply["id"]
    replied = c.post(f"{root}/threads/{thread['id']}/reply", json={"question": "那有负载时呢？"}).json()["task"]
    after = {item["id"]: item for item in replied["examples"]}
    assert after[made.json()["example"]["id"]]["messageId"] == main["id"]
    assert after[example["id"]]["messageId"] == first_reply["id"]
    assert after[example["id"]]["threadId"] == thread["id"]


def test_worked_example_is_stored_on_a_single_reply_and_sent_in_followup_history():
    c = make_client("owner")
    c.put("/learn/api/settings", json={"provider": "dashscope", "apiKey": "sk-owner-test-1122", "chatModel": "qwen-plus"})
    task = c.post("/learn/api/tasks", json={"mode": "point", "title": "欧姆定律"}).json()["task"]
    root = f"/learn/api/tasks/{task['id']}"
    node = task["nodes"][0]
    main = next(m for m in node["messages"] if m["role"] == "assistant")
    stem = "已知电阻 $R=7\\,\\Omega$、电压 $U=21\\,V$，求电流。"
    calls = []

    def answer(stage, payload):
        assert stage == "thread_ask"
        calls.append(payload["messages"])
        if len(calls) == 1:
            return {"answer": "按你给的原题计算。", "workedExample": {
                "title": "求原题电流", "stem": stem, "steps": [{"title": "代入数据", "content": "$I=3\\,A$。"}],
            }}
        return {"answer": "这里的 $R$ 表示题中的电阻。", "workedExample": None}

    learn_ai.set_mock_handler(answer)
    r = c.post(f"{root}/threads", json={
        "anchorId": node["id"], "anchorBlock": main["blocks"][0]["id"],
        "quoteText": "电阻", "question": f"请解这道题：{stem}",
    })
    assert r.status_code == 200, r.text
    thread = r.json()["thread"]
    assert thread["messages"][-1]["workedExample"]["stem"] == stem
    assert "不得改题、改数字" in calls[0][0]["content"]
    next_reply = c.post(f"{root}/threads/{thread['id']}/reply", json={"question": "$R$ 表示什么？"})
    assert next_reply.status_code == 200, next_reply.text
    assert "workedExample" not in next_reply.json()["thread"]["messages"][-1]
    assert any(stem in m["content"] and "代入数据" in m["content"] for m in calls[1] if m["role"] == "assistant")


# --------------------------------------------------------------------------
# 4. 「弄懂一个小点」无导图直讲模式 & 跨站 Practice 联动调用
# --------------------------------------------------------------------------
def test_point_mode_and_practice_cross_site_handoff():
    c = make_client("owner")
    c.put(
        "/learn/api/settings",
        json={"provider": "deepseek", "apiKey": "sk-point-test-3344", "chatModel": "deepseek-chat"},
    )

    # 1) 单点模式直接进入第 1 个核心讲解节点，不走章节导读页
    pt = c.post(
        "/learn/api/tasks",
        json={"mode": "point", "title": "为什么独立源置零相当于短路？"},
    ).json()["task"]
    assert pt["mode"] == "point"
    assert pt["cursor"]["view"] == "node"
    assert len(pt["nodes"]) == 1
    assert len(pt["nodes"][0]["messages"]) >= 1

    card = c.post(f"/learn/api/tasks/{pt['id']}/synthesize", json={}).json()["synthesis"]
    assert card["kind"] == "point_card"

    # 2) 生成跨站令牌，外部网站通过 Bearer POST /learn/api/handoff 建单并拿到页面 URL
    tok = c.post("/learn/api/settings/token").json()["token"]
    assert tok.startswith("lrn_")

    ext = TestClient(appmod.app)
    handoff = ext.post(
        "/learn/api/handoff",
        headers={"Authorization": f"Bearer {tok}", "Origin": "https://dengyucheng.com"},
        json={
            "mode": "point",
            "title": "树的结点数与边数关系",
            "rawGoal": "这道填空题为什么是 n-1 条边？",
            "materials": [{"title": "错题题干", "kind": "text", "content": "7 个结点的非空树有几条边？"}],
            "sourceApp": "practice",
            "returnUrl": "https://work.dayc.top/practice/?group=demo-logic",
        },
    )
    assert handoff.status_code == 200, handoff.text
    assert handoff.headers.get("access-control-allow-origin") == "https://dengyucheng.com"
    h_data = handoff.json()
    assert h_data["ok"] is True
    assert "/learn/?task=" in h_data["url"]

    # 3) 轻量 URL 启动拦截钓鱼外跳，放行站内返回地址
    launch = c.get(
        "/learn/launch?mode=point&title=受控源处理&back=https://evil.example.com/phish",
        follow_redirects=False,
    )
    assert launch.status_code == 303
    launched_tid = launch.headers["location"].split("task=")[1].split("&")[0]
    assert c.get(f"/learn/api/tasks/{launched_tid}").json()["task"]["returnUrl"] == ""

    # 4) 从同站 Practice 题库一键跳转 /learn/from-practice（二次点击自动续接同一任务，并检验练习页包含去精通入口）
    groups = c.get("/practice/api/overview").json()["groups"]
    demo_gid = groups[0]["id"]
    p_detail = c.get(f"/practice/api/groups/{demo_gid}").json()
    first_q = p_detail["questions"][0]

    jump1 = c.get(f"/learn/from-practice?group={demo_gid}&question={first_q['id']}", follow_redirects=False)
    assert jump1.status_code == 303
    tid1 = jump1.headers["location"].split("task=")[1].split("&")[0]
    from_p_task = c.get(f"/learn/api/tasks/{tid1}").json()["task"]
    assert from_p_task["mode"] == "point"
    assert from_p_task["sourceApp"] == "practice"
    assert from_p_task["returnUrl"].startswith("/practice/?")
    assert len(from_p_task["materials"]) >= 1

    jump2 = c.get(f"/learn/from-practice?group={demo_gid}&question={first_q['id']}", follow_redirects=False)
    tid2 = jump2.headers["location"].split("task=")[1].split("&")[0]
    assert tid1 == tid2


# --------------------------------------------------------------------------
# 5. 边界契约：409 冲突、单点升级整章、PDF 文件上传兜底、SSRF 防护与令牌吊销
# --------------------------------------------------------------------------
def test_edge_cases_ssrf_pdf_upgrade_and_conflict():
    c = make_client("owner")
    c.put(
        "/learn/api/settings",
        json={"provider": "deepseek", "apiKey": "sk-edge-test-9900", "chatModel": "deepseek-chat"},
    )
    owner_id = users.by_name("owner")["id"]

    # 1) 任务 ID 冲突返回 409，绝不覆盖已有任务
    t1 = learn_store.create_task(owner_id, mode="point", title="原任务", task_id="lt_fixed0001")
    assert t1["id"] == "lt_fixed0001"
    with pytest.raises(learn_store.LearnError) as exc_info:
        learn_store.create_task(owner_id, mode="point", title="同名覆盖尝试", task_id="lt_fixed0001")
    assert exc_info.value.status == 409

    # 2) 单点任务学深后平滑升级为整章模式，保留已有追问
    pt = c.post("/learn/api/tasks", json={"mode": "point", "title": "等效内阻为什么不含独立源"}).json()["task"]
    th = c.post(
        f"/learn/api/tasks/{pt['id']}/threads",
        json={
            "anchorType": "node",
            "anchorId": pt["nodes"][0]["id"],
            "anchorBlock": "b_1",
            "quoteText": "独立电压源置零",
            "question": "电流源怎么置零？",
        },
    ).json()["thread"]
    up = c.patch(f"/learn/api/tasks/{pt['id']}", json={"upgradeToChapter": True}).json()["task"]
    assert up["mode"] == "chapter"
    assert len(up["nodes"]) >= 3
    assert any(x["id"] == th["id"] for x in up["threads"])

    # 3) PDF 原文件 multipart 上传与纯标准库切片兜底
    fake_pdf = b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\nstream\n(Thevenin Equivalent Circuit) Tj\nendstream\n%%EOF"
    mp = c.post(
        f"/learn/api/tasks/{pt['id']}/materials/upload",
        files={"file": ("lecture03.pdf", fake_pdf, "application/pdf")},
        data={"title": "第三章课件PDF", "roleNote": "核心讲义"},
    )
    assert mp.status_code == 200, mp.text
    assert mp.json()["material"]["kind"] == "pdf"

    # 3.5) 前端 pdf.js 逐页解析结果（pagesJson）优先入库，中文页文本不再靠服务端嗅探
    pages_payload = [
        {"seq": 1, "text": "一、戴维南定理：任何线性含源二端网络可等效为电压源串联电阻。", "hasVisual": False},
        {"seq": 2, "text": "", "hasVisual": True},
    ]
    mp2 = c.post(
        f"/learn/api/tasks/{pt['id']}/materials/upload",
        files={"file": ("lecture04.pdf", fake_pdf, "application/pdf")},
        data={
            "title": "第四章课件PDF",
            "roleNote": "以老师课件为准",
            "pagesJson": json.dumps(pages_payload, ensure_ascii=False),
        },
    )
    assert mp2.status_code == 200, mp2.text
    chunks2 = mp2.json()["material"]["chunks"]
    assert [ch["seq"] for ch in chunks2] == [1, 2]
    assert chunks2[0]["textPreview"].startswith("一、戴维南定理")
    assert chunks2[0]["hasVisual"] is False
    assert chunks2[1]["hasVisual"] is True

    # 3.6) 用户点「让 AI 细看第 2 页」：前端渲染图上传后挂到该页并缓存转述
    cid = chunks2[1]["id"]
    vis = c.post(
        f"/learn/api/tasks/{pt['id']}/chunks/{cid}/vision",
        json={"imageDataUrl": TINY_PNG_DATA_URL, "force": True},
    )
    assert vis.status_code == 200, vis.text
    page_chunk = next(
        ch for ch in vis.json()["task"]["materials"][-1]["chunks"] if ch["id"] == cid
    )
    assert page_chunk["pageImageRel"]
    assert page_chunk["hasVisionDigest"] is True
    assert learn_ai._test_vision_counter["count"] >= 1  # type: ignore[attr-defined]

    # 4) 跨站令牌撤销后立即 401
    tok = c.post("/learn/api/settings/token").json()["token"]
    c.delete("/learn/api/settings/token")
    anon = TestClient(appmod.app)
    assert (
        anon.post(
            "/learn/api/handoff",
            headers={"Authorization": f"Bearer {tok}"},
            json={"mode": "point", "title": "测试"},
        ).status_code
        == 401
    )

    # 5) SSRF 防护拒绝回环与内网地址（未开 DAYC_ALLOW_LOCAL_AI 时）
    with pytest.raises(learn_store.LearnError) as ssrf_err:
        learn_ai._check_public_addresses("127.0.0.1", 443)
    assert ssrf_err.value.status in (422, 502)



# --------------------------------------------------------------------------
# 学情只记"学生自己说过的话"：不许凭一轮提问推断掌握程度
# --------------------------------------------------------------------------
def test_learner_note_drops_inferred_mastery():
    """模型写的「已掌握 / 基础薄弱」一律不入库——那是一次提问被当成学会的源头。"""
    note = learn_store.sanitize_learner_note("已掌握节点法，基础薄弱")
    assert note == ""
    assert learn_store.sanitize_learner_note("已理解端口伏安特性，正在区分开路电压与端电压") == (
        "[讨论] 正在区分开路电压与端电压"
    )


def test_learner_note_keeps_explicit_self_report():
    note = learn_store.sanitize_learner_note("[明说] 这一步还没懂；[明说] 学过节点法")
    assert note == "[明说] 这一步还没懂；[明说] 学过节点法"


def test_learner_note_keeps_student_own_words_in_quotes():
    """引号里是学生原话，即使含判断词也不能删。"""
    note = learn_store.sanitize_learner_note('[明说] 他自己说"我基础薄弱"')
    assert "基础薄弱" in note and note.startswith("[明说]")


def test_learner_note_untagged_facts_are_downgraded_to_discussed():
    """没打标签的一律按最弱的说法记，绝不升级成"已掌握"。"""
    note = learn_store.sanitize_learner_note("问过戴维南等效电阻怎么求")
    assert note == "[讨论] 问过戴维南等效电阻怎么求"


def test_learner_notes_do_not_repeat_across_turns():
    first = learn_store.merge_learner_notes("", "[讨论] 戴维南等效电阻求法")
    second = learn_store.merge_learner_notes(first, "[讨论] 戴维南等效电阻求法")
    assert second.count("戴维南等效电阻求法") == 1


def test_learner_note_prompt_forbids_guessing_mastery():
    """提示词本身也要禁止推断，并讲清 [明说] / [讨论] 的差别。"""
    captured: dict[str, str] = {}

    def probe(stage: str, payload: dict[str, Any]) -> Any:
        if stage == "node_ask":
            captured["prompt"] = "\n".join(m["content"] for m in payload["messages"])
            return {"explanation": "讲解", "suggestions": [], "learnerNoteDelta": ""}
        return "{}"

    learn_ai.set_mock_handler(probe)
    task = {
        "id": "lt_prompt",
        "title": "戴维南定理",
        "mode": "chapter",
        "taskBrief": "",
        "rawGoal": "",
        "learnerNotes": "[讨论] 问过戴维南等效电阻",
        "nodes": [{"id": "n1", "seq": 1, "question": "为什么需要等效", "status": "learning", "messages": []}],
        "threads": [],
        "examples": [],
        "gaps": [],
    }
    learn_ai.answer_node_question("u", task, task["nodes"][0], user_message="")
    prompt = captured["prompt"]
    assert "只记学生**本轮明确说出的**自身情况" in prompt
    assert "[讨论]" in prompt and "不代表已掌握" in prompt
    assert "严禁出现「已掌握 / 未掌握 / 不熟悉 / 基础薄弱」" in prompt


# --------------------------------------------------------------------------
# 章末查漏：允许"没有遗漏"，每项带页码与漏了什么，并说清核对范围
# --------------------------------------------------------------------------
def _gap_task() -> dict[str, Any]:
    return {
        "id": "lt_gap",
        "title": "译码器",
        "mode": "chapter",
        "taskBrief": "掌握 74LS138",
        "rawGoal": "",
        "nodes": [{"id": "n1", "seq": 1, "question": "为什么需要译码器", "status": "done", "messages": [{"role": "user"}]}],
        "threads": [],
        "examples": [],
        "gaps": [],
    }


def test_gap_scan_can_end_with_no_gap_at_all():
    """逐页核对下来确实没漏，就直说没漏——不要为了凑数把讲过的再列一遍。"""
    learn_ai.set_mock_handler(
        lambda stage, payload: {"scope": "已逐页核对 P.1–P.12，重点概念都已聊过，未发现可靠缺口", "gaps": []}
    )
    out = learn_ai.detect_uncovered_gaps("u", _gap_task())
    assert out["gaps"] == []
    assert "未发现可靠缺口" in out["scope"]


def test_gap_scan_reports_page_and_what_was_missed(monkeypatch):
    page = {"id": "c7", "label": "电路课件 P.7", "text_content": "外加电源法"}
    other = {"id": "c8", "label": "电路课件 P.8", "text_content": "其他内容"}
    monkeypatch.setattr(learn_materials, "list_task_chunks", lambda *_: [page, other])
    monkeypatch.setattr(learn_materials, "select_relevant_chunks", lambda *_, **__: [page])
    learn_ai.set_mock_handler(
        lambda stage, payload: {
            "scope": "已核对 P.1–P.6，P.7 之后是附录未核对",
            "gaps": [
                {
                    "title": "含受控源时的外加电源法",
                    "page": "电路课件 P.7",
                    "missing": "P.7 讲的是外加电源法求 R_eq，我们只讲了独立源置零",
                    "why": "含受控源时置零法失效，作业第 4 题要靠它",
                }
            ],
        }
    )
    out = learn_ai.detect_uncovered_gaps("u", _gap_task())
    gap = out["gaps"][0]
    assert gap["page"] == "电路课件 P.7"
    assert gap["sourceLabel"] == "电路课件 P.7"
    assert "外加电源法" in gap["missing"]
    assert "未核对" in out["scope"]


def test_gap_prompt_allows_zero_gap_and_leaves_scope_to_program():
    captured: dict[str, str] = {}

    def probe(stage: str, payload: dict[str, Any]) -> Any:
        captured["prompt"] = "\n".join(m["content"] for m in payload["messages"])
        return {"scope": "", "gaps": []}

    learn_ai.set_mock_handler(probe)
    learn_ai.detect_uncovered_gaps("u", _gap_task())
    prompt = captured["prompt"]
    assert "没有可靠缺口时返回空数组" in prompt
    assert '"page"' in prompt and '"missing"' in prompt and '"scope"' not in prompt


def test_gap_scan_without_model_scope_still_reports_what_it_covered():
    learn_ai.set_mock_handler(lambda stage, payload: {"gaps": []})
    out = learn_ai.detect_uncovered_gaps("u", _gap_task())
    assert out["scope"] and "未发现可靠缺口" in out["scope"]


def test_gap_scan_uses_actual_successful_batches_for_coverage(monkeypatch):
    pages = [{"id": str(i), "label": f"P.{i}", "text_content": "字" * 1200} for i in range(1, 25)]
    monkeypatch.setattr(learn_materials, "list_task_chunks", lambda *_: pages)
    monkeypatch.setattr(learn_materials, "select_relevant_chunks", lambda *_, **__: pages[:18])
    calls = []

    def probe(stage, payload):
        calls.append(payload["messages"][-1]["content"])
        return {"scope": "已核对全部 24 页", "gaps": []}

    learn_ai.set_mock_handler(probe)
    sampled = learn_ai.detect_uncovered_gaps("u", _gap_task())
    assert len(sampled["coverage"]["完整核对"]) == 7
    assert len(sampled["coverage"]["未核对"]) == 17
    assert "全部 24 页" not in sampled["scope"]
    calls.clear()
    full = learn_ai.detect_uncovered_gaps("u", _gap_task(), all_pages=True)
    assert full["coverage"]["完整核对"] == [page["label"] for page in pages]
    assert len(calls) > 1
    assert not full["coverage"]["未核对"]


def test_gap_scope_is_persisted_so_frontend_can_tell_scanned_from_unscanned():
    """空 gapScope = 还没扫过；有内容 = 扫过了。两种状态前端必须长得不一样。"""
    learn_store.init()
    owner = "gap-owner"
    task = learn_store.create_task(owner, mode="chapter", title="译码器", task_brief="", raw_goal="")
    updated = learn_store.update_task(owner, task["id"], gaps=[], gap_scope="已核对 P.1–P.12，未发现可靠缺口")
    assert updated["gapScope"] == "已核对 P.1–P.12，未发现可靠缺口"
    # 还没扫过时是空串——前端靠这个区分"没查"和"查了没缺口"
    assert learn_store.create_task(owner, mode="chapter", title="另一章", task_brief="", raw_goal="")["gapScope"] == ""


# --------------------------------------------------------------------------
# 整理稿：漏挂的疑问要回到"当时发生在哪一节"，不能全堆最后一节
# --------------------------------------------------------------------------
def _place_task() -> dict[str, Any]:
    return {
        "id": "lt_place",
        "title": "译码器",
        "mode": "chapter",
        "taskBrief": "掌握 74LS138",
        "rawGoal": "",
        "nodes": [
            {"id": "n1", "seq": 1, "question": "为什么需要译码器", "status": "done", "messages": []},
            {"id": "n2", "seq": 2, "question": "使能端怎么接", "status": "done", "messages": []},
        ],
        "threads": [
            {
                "id": "t1",
                "anchorType": "node",
                "anchorId": "n2",
                "quoteText": "使能端",
                "title": "使能端为什么低有效",
                "takeaway": "",
                "status": "active",
            }
        ],
        "examples": [],
        "gaps": [],
    }


def test_missed_thread_goes_back_to_its_own_section():
    learn_ai.set_mock_handler(
        lambda stage, payload: {
            "sections": [
                {"heading": "一、为什么需要译码器", "content": "正文一", "threadIds": [], "exampleIds": [], "nodeSeqs": [1]},
                {"heading": "二、使能端与级联", "content": "正文二", "threadIds": [], "exampleIds": [], "nodeSeqs": [2]},
            ],
            "cheatSheet": "",
        }
    )
    doc = learn_ai.synthesize_document("u", _place_task())
    assert doc["sections"][0]["threadIds"] == []
    assert doc["sections"][1]["threadIds"] == ["t1"]
    assert all("其他疑问" not in s["heading"] for s in doc["sections"])


def test_missed_thread_without_any_anchor_gets_its_own_section():
    """实在找不到对应段落，就单独收进「其他疑问」，而不是塞进最后一节。"""
    task = _place_task()
    task["threads"] = [
        {
            "id": "t9",
            "anchorType": "block",
            "anchorId": "sb_9_9",
            "quoteText": "火星文兜底条目",
            "title": "火星文兜底条目",
            "takeaway": "",
            "status": "active",
        }
    ]
    learn_ai.set_mock_handler(
        lambda stage, payload: {
            "sections": [
                {"heading": "一、为什么需要译码器", "content": "译码器把二进制码翻译成独热输出", "threadIds": [], "exampleIds": [], "nodeSeqs": [1]},
                {"heading": "二、使能端与级联", "content": "使能端控制芯片是否工作", "threadIds": [], "exampleIds": [], "nodeSeqs": [2]},
            ],
            "cheatSheet": "",
        }
    )
    doc = learn_ai.synthesize_document("u", task)
    assert doc["sections"][-1]["heading"] == "其他疑问与例题"
    assert doc["sections"][-1]["threadIds"] == ["t9"]
    assert doc["sections"][0]["threadIds"] == []


def test_missed_example_goes_back_to_its_own_section():
    task = _place_task()
    task["examples"] = [
        {"id": "e1", "nodeId": "n1", "title": "译码器输出真值表", "stem": "", "intent": "demo", "status": "completed"}
    ]
    learn_ai.set_mock_handler(
        lambda stage, payload: {
            "sections": [
                {"heading": "一、为什么需要译码器", "content": "正文一", "threadIds": [], "exampleIds": [], "nodeSeqs": [1]},
                {"heading": "二、使能端与级联", "content": "正文二", "threadIds": [], "exampleIds": [], "nodeSeqs": [2]},
            ],
            "cheatSheet": "",
        }
    )
    doc = learn_ai.synthesize_document("u", task)
    assert doc["sections"][0]["exampleIds"] == ["e1"]
    assert doc["sections"][1]["exampleIds"] == []


def test_stream_ask_emits_progress_and_done_events():
    c = make_client("owner")
    c.put(
        "/learn/api/settings",
        json={"provider": "deepseek", "apiKey": "sk-stream-test-1234", "chatModel": "deepseek-chat"},
    )
    pt = c.post("/learn/api/tasks", json={"mode": "point", "title": "流式进度测试"}).json()["task"]
    nid = pt["nodes"][0]["id"]

    res = c.post(
        f"/learn/api/tasks/{pt['id']}/nodes/{nid}/ask?stream=1",
        json={"message": "再举个生活比喻讲一遍"},
    )
    assert res.status_code == 200
    assert "text/event-stream" in res.headers["content-type"]
    assert "event: progress" in res.text
    assert "event: done" in res.text
    assert "开路电压" in res.text


def test_dashboard_pin_archive_search_delete_and_material_focus_range():
    c = make_client("owner")
    c.put(
        "/learn/api/settings",
        json={"provider": "deepseek", "apiKey": "sk-manage-test-5678", "chatModel": "deepseek-chat"},
    )

    # 1) 创建两个任务并置顶第一个
    t1 = c.post(
        "/learn/api/tasks",
        json={"mode": "point", "title": "基尔霍夫电压定律", "autoStart": True},
    ).json()["task"]
    t2 = c.post(
        "/learn/api/tasks",
        json={
            "mode": "chapter",
            "title": "正弦稳态相量法",
            "materials": [
                {
                    "title": "相量课件",
                    "kind": "pdf",
                    "roleNote": "以课件为准",
                    "focusRange": "2-3",
                    "pages": [
                        {"seq": 1, "text": "第一页目录概览"},
                        {"seq": 2, "text": "第二页核心相量变换公式"},
                        {"seq": 3, "text": "第三页阻抗与导纳推导"},
                        {"seq": 4, "text": "第四页无关附录"},
                        {"seq": 5, "text": "第五页习题答案"},
                        {"seq": 6, "text": "第六页参考文献"},
                    ],
                }
            ],
        },
    ).json()["task"]

    # 给 t1 建一条追问，测跨任务检索「我问过」
    c.post(
        f"/learn/api/tasks/{t1['id']}/threads",
        json={
            "anchorType": "node",
            "anchorId": t1["nodes"][0]["id"],
            "anchorBlock": "b_1",
            "quoteText": "独立电压源",
            "question": "绕行方向怎么选",
        },
    )

    # 置顶 t1 -> 首页排在 t2 前面
    c.patch(f"/learn/api/tasks/{t1['id']}", json={"pinned": True})
    dash = c.get("/learn/api/dashboard").json()
    assert dash["tasks"][0]["id"] == t1["id"]
    assert dash["tasks"][0]["pinned"] is True

    # 跨任务搜索「电压源」命中 t1 的「我问过」
    search_res = c.get("/learn/api/dashboard?q=电压源").json()
    assert len(search_res["matchedThreads"]) >= 1
    assert search_res["matchedThreads"][0]["taskId"] == t1["id"]

    # 归档 t2 -> 默认列表不可见，include_archived=1 可见
    c.patch(f"/learn/api/tasks/{t2['id']}", json={"status": "archived"})
    dash_active = c.get("/learn/api/dashboard").json()
    assert all(x["id"] != t2["id"] for x in dash_active["tasks"])
    assert dash_active["archivedCount"] == 1
    dash_arch = c.get("/learn/api/dashboard?include_archived=1&mode=archived").json()
    assert any(x["id"] == t2["id"] for x in dash_arch["tasks"])

    # 2) 验证 focusRange 2-3 让第 2/3 页优先进检索上下文，以及修改/删除单份资料
    owner_id = users.by_name("owner")["id"]
    picked = learn_materials.select_relevant_chunks(owner_id, t2["id"], "陌生无关查询词", limit=2)
    assert {int(ch["seq"]) for ch in picked} == {2, 3}

    mat_id = t2["materials"][0]["id"]
    patched_mat = c.patch(
        f"/learn/api/tasks/{t2['id']}/materials/{mat_id}",
        json={"roleNote": "核心重点", "focusRange": "4-5"},
    ).json()["task"]["materials"][0]
    assert patched_mat["roleNote"] == "核心重点"
    assert patched_mat["focusRange"] == "4-5"

    # 测试其余接口 SSE 流式（examples / gaps / synthesize）
    ex_sse = c.post(f"/learn/api/tasks/{t1['id']}/examples?stream=1", json={"intent": "demo"})
    assert ex_sse.status_code == 200 and "event: done" in ex_sse.text
    syn_sse = c.post(f"/learn/api/tasks/{t1['id']}/synthesize?stream=1", json={})
    assert syn_sse.status_code == 200 and "event: done" in syn_sse.text

    # 移除单份资料 & 删除任务
    after_del_mat = c.delete(f"/learn/api/tasks/{t2['id']}/materials/{mat_id}").json()["task"]
    assert after_del_mat["materials"] == []
    assert c.delete(f"/learn/api/tasks/{t2['id']}").status_code == 200
    assert c.get(f"/learn/api/tasks/{t2['id']}").status_code == 404


def test_inline_thread_truncation_recovery_and_regenerate_api():
    """复现并回归：就地追问第 1 次断在 `同一组样本 \\(x_1` 时必须重生成完整答案，且支持原地 regenerate 接口。"""
    c = make_client("owner")
    c.put(
        "/learn/api/settings",
        json={"provider": "deepseek", "apiKey": "sk-regen-test-1234", "chatModel": "deepseek-chat"},
    )
    t = c.post(
        "/learn/api/tasks",
        json={"mode": "point", "title": "样本方差无偏性", "rawGoal": "没看懂分母 n-1", "autoStart": True},
    ).json()["task"]
    nid = t["nodes"][0]["id"]
    b_id = t["nodes"][0]["messages"][-1]["blocks"][0]["id"]

    # 模拟第 1 次调用返回未闭合的截断 JSON（断在 `同一组样本 \(x_1`），第 2 次返回完整回答
    calls = {"n": 0}

    def flaky_thread_handler(stage, payload):
        if stage == "thread_ask":
            calls["n"] += 1
            if calls["n"] == 1:
                return '{"title":"样本均值","takeaway":"同组样本可算","answer":"**先回答第二问：能。**\\n\\n同一组样本 \\\\(x_1'
            return {
                "title": "同一组样本能否同算均值方差",
                "takeaway": "同一组样本 $x_1,\\dots,x_n$ 可同时算出 $\\bar{x}$ 与 $S^2$。",
                "answer": "**先回答第二问：能。**\n\n同一组样本 $x_1, x_2, \\dots, x_n$ 完全可以同时算出样本均值 $\\bar{x}$ 与样本方差 $S^2$。",
                "imageDigest": "",
            }
        return {
            "explanation": "重新整理后的完整主线讲解：自由度之所以减 $1$，是因为 $\\sum (X_i - \\bar{X}) = 0$ 锁死了一个约束。",
            "suggestions": ["为什么约束只有一个？"],
            "suggestExample": False,
            "examplePitch": "",
            "learnerNoteDelta": "",
            "imageDigest": "",
        }

    learn_ai.set_mock_handler(flaky_thread_handler)
    try:
        r_create = c.post(
            f"/learn/api/tasks/{t['id']}/threads",
            json={
                "anchorType": "node",
                "anchorId": nid,
                "anchorBlock": b_id,
                "quoteText": "样本方差自由度为 n-1",
                "question": "没听懂啊",
            },
        )
        assert r_create.status_code == 200
        th = r_create.json()["thread"]
        assert calls["n"] == 2, "第 1 次截断的残句不能直接入库，必须自动触发第 2 次完整生成"
        assert "完全可以同时算出样本均值" in th["messages"][-1]["content"]
        assert len(th["messages"]) == 2

        # 测试支线原地重新生成（?stream=1）：不重复堆叠 user 消息，只替换尾部 assistant 消息
        r_regen_sse = c.post(f"/learn/api/tasks/{t['id']}/threads/{th['id']}/regenerate?stream=1")
        assert r_regen_sse.status_code == 200
        assert "event: done" in r_regen_sse.text

        updated_task = c.get(f"/learn/api/tasks/{t['id']}").json()["task"]
        updated_th = next(x for x in updated_task["threads"] if x["id"] == th["id"])
        assert len(updated_th["messages"]) == 2
        assert updated_th["messages"][0]["role"] == "user"
        assert updated_th["messages"][1]["role"] == "assistant"

        # 测试主线节点原地重新生成（?stream=1）
        r_node_regen = c.post(f"/learn/api/tasks/{t['id']}/nodes/{nid}/regenerate?stream=1")
        assert r_node_regen.status_code == 200
        assert "event: done" in r_node_regen.text
        updated_task2 = c.get(f"/learn/api/tasks/{t['id']}").json()["task"]
        assert "自由度之所以减 $1$" in updated_task2["nodes"][0]["messages"][-1]["blocks"][0]["text"]
    finally:
        learn_ai.set_mock_handler(None)


# ---------------------------------------------------------------------------
# 「误点扩展为整章」的两条退路：确认框只是第一层，真正兜底的是「能不能还原」和
# 「升级失败时任务有没有被改坏」。这两条原先都没有测试，结果线上发了一版
# 只有前端按钮、后端没接的代码：点「切回单点速懂」PATCH 成功但什么都不做。
# ---------------------------------------------------------------------------


def test_revert_to_point_keeps_learned_nodes_and_drops_empty_ones():
    """还原不是「清空重来」：聊过的、挂着追问的节点都要留着，只剪掉没动过的空白节点。"""
    c = make_client()
    owner_id = users.by_name("owner")["id"]
    # 先走真实链路拿到「整章任务」：单点任务升级时由 chapter_plan 补齐主线问题
    pt = c.post("/learn/api/tasks", json={"mode": "point", "title": "戴维南定理"}).json()["task"]
    t = c.patch(f"/learn/api/tasks/{pt['id']}", json={"upgradeToChapter": True}).json()["task"]
    nodes = t["nodes"]
    assert len(nodes) >= 3, "整章任务至少要有几个主线问题，否则这条测试没有意义"

    # 第 1 个节点聊过一轮；第 3 个节点只挂了一条追问、没聊天
    learn_store.append_node_messages(
        owner_id,
        t["id"],
        nodes[0]["id"],
        [
            {"role": "user", "blocks": [{"id": "b1", "type": "text", "text": "什么叫端口等效？"}]},
            {"role": "assistant", "blocks": [{"id": "b2", "type": "text", "text": "对外电路而言伏安关系一致。"}]},
        ],
    )
    learn_store.create_thread(
        owner_id,
        t["id"],
        anchor_type="node",
        anchor_id=nodes[2]["id"],
        anchor_block="b_1",
        quote_text="含受控源时置零法失效",
        title="受控源为什么不能置零？",
        takeaway="受控源本身是变量，置零会改变电路结构。",
        messages=[{"role": "user", "blocks": [{"id": "t1", "type": "text", "text": "为什么不能置零？"}]}],
    )

    reverted = learn_store.revert_task_to_point(owner_id, t["id"])

    assert reverted["mode"] == "point"
    kept = {n["id"] for n in reverted["nodes"]}
    assert nodes[0]["id"] in kept, "聊过的节点必须保留，否则等于把学过的内容删了"
    assert nodes[2]["id"] in kept, "挂着追问的节点必须保留，否则追问会失去原位"
    assert nodes[1]["id"] not in kept, "没动过的空白节点应当被剪掉"
    # 序号要重新排成连续的 1..N，否则左侧目录会出现空洞
    assert [n["seq"] for n in reverted["nodes"]] == list(range(1, len(reverted["nodes"]) + 1))
    assert reverted["threads"], "还原不能连带删掉追问"


def test_revert_to_point_is_reachable_from_the_api():
    """前端发的是 `{revertToPoint: true}`；后端漏了这个字段时 PATCH 会「成功但无效果」，
    这种静默失败比报错更难发现，必须由接口层断言兜住。"""
    c = make_client()
    pt = c.post("/learn/api/tasks", json={"mode": "point", "title": "等效内阻"}).json()["task"]
    up = c.patch(f"/learn/api/tasks/{pt['id']}", json={"upgradeToChapter": True}).json()["task"]
    assert up["mode"] == "chapter"

    back = c.patch(f"/learn/api/tasks/{pt['id']}", json={"revertToPoint": True})
    assert back.status_code == 200, back.text
    assert back.json()["task"]["mode"] == "point", "「切回单点速懂」必须真的切回，不能只是接口返回 200"


def test_failed_upgrade_keeps_task_in_point_mode():
    """升级顺序必须是「先规划成功、再切 mode」。
    反过来（先切 chapter 再调 AI）一旦模型超时，任务就永久卡在「整章模式但只有一个节点」，
    用户既不在原来的单点里，也没得到整章——这正是「误点扩展」最坏的结局。"""
    c = TestClient(appmod.app, raise_server_exceptions=False)
    assert c.post("/auth/login", json={"password": "test-pass"}).status_code == 200
    pt = c.post("/learn/api/tasks", json={"mode": "point", "title": "等效内阻为什么不含独立源"}).json()["task"]
    node_ids = [n["id"] for n in pt["nodes"]]

    def boom(stage: str, payload: dict[str, Any]) -> Any:
        if stage == "chapter_plan":
            raise RuntimeError("模型超时")
        return "OK"

    learn_ai.set_mock_handler(boom)
    try:
        r = c.patch(f"/learn/api/tasks/{pt['id']}", json={"upgradeToChapter": True})
        assert r.status_code >= 400, "规划失败必须如实报错，不能假装成功"
    finally:
        learn_ai.set_mock_handler(None)

    after = c.get(f"/learn/api/tasks/{pt['id']}").json()["task"]
    assert after["mode"] == "point", "规划失败后任务必须仍是单点模式，否则用户回不去了"
    assert [n["id"] for n in after["nodes"]] == node_ids, "规划失败不该动原有节点"


# --------------------------------------------------------------------------
# 取材范围：勾掉的节点/追问/例题不能偷偷塞回提示词
# --------------------------------------------------------------------------
def test_synthesize_scope_feeds_only_selected_items():
    """明白卡收成前会让人勾取材范围。勾掉的内容若还出现在提示词里，
    用户会看到「我明明没选这一节，卡片里怎么又写了」。"""
    seen: dict[str, str] = {}

    def handler(stage: str, payload: dict[str, Any]) -> Any:
        seen["text"] = payload["messages"][-1]["content"]
        return {
            "sections": [{"heading": "一", "content": "正文", "threadIds": [], "exampleIds": [], "nodeSeqs": [1]}],
            "cheatSheet": "",
        }

    learn_ai.set_mock_handler(handler)
    try:
        task = _place_task()
        task["nodes"][0]["messages"] = [
            {"role": "assistant", "blocks": [{"id": "b1", "text": "译码器把二进制码翻译成独热输出。"}]}
        ]
        learn_ai.synthesize_document(
            "u",
            task,
            scope={"nodeIds": ["n1"], "threadIds": [], "exampleIds": [], "includeMaterials": False},
        )
    finally:
        learn_ai.set_mock_handler(None)

    text = seen["text"]
    assert "为什么需要译码器" in text
    assert "使能端怎么接" not in text, "没勾的第二个主线问题不该进提示词"
    assert "使能端为什么低有效" not in text, "没勾的追问不该进提示词"
    assert "未选用原始资料" in text, "关掉资料引用时要明说，避免模型编造出处"


def test_synthesize_without_scope_still_uses_everything():
    """不传 scope 是「全量」，老调用方（导出、脚本）行为不能被改坏。"""
    seen: dict[str, str] = {}

    def handler(stage: str, payload: dict[str, Any]) -> Any:
        seen["text"] = payload["messages"][-1]["content"]
        return {"sections": [{"heading": "一", "content": "正文", "threadIds": [], "exampleIds": []}], "cheatSheet": ""}

    learn_ai.set_mock_handler(handler)
    try:
        learn_ai.synthesize_document("u", _place_task())
    finally:
        learn_ai.set_mock_handler(None)
    assert "为什么需要译码器" in seen["text"]
    assert "使能端怎么接" in seen["text"]


def test_chapter_synthesis_recovers_missing_learned_node():
    task = _place_task()
    task["nodes"].extend([
        {"id": "n4", "seq": 4, "question": "最大似然怎么估参数？", "status": "done",
         "messages": [{"role": "assistant", "blocks": [{"text": "把样本代入似然函数，再在参数空间里找最大值。"}]}]},
        {"id": "n5", "seq": 5, "question": "下节内容", "status": "pending", "messages": []},
    ])
    learn_ai.set_mock_handler(lambda stage, payload: {"sections": [
        {"heading": "第一节", "content": "已经整理的一节", "nodeSeqs": [1]},
        {"heading": "空段", "content": "", "nodeSeqs": [4]},
    ]})
    result = learn_ai.synthesize_document("u", task)
    mle = next(section for section in result["sections"] if section["nodeSeqs"] == [4])
    assert "最大似然" in mle["heading"]
    assert "在参数空间里找最大值" in mle["blocks"][0]["text"]
    assert all(5 not in section["nodeSeqs"] for section in result["sections"])


def test_chapter_gap_scan_rejects_details_and_unsupported_evidence(monkeypatch):
    page = {"id": "c3", "label": "课件 P.3", "text_content": "区间估计的定义。双参数均匀分布的矩估计。"}
    monkeypatch.setattr(learn_materials, "list_task_chunks", lambda *_: [page])
    monkeypatch.setattr(learn_materials, "select_relevant_chunks", lambda *_, **__: [page])
    task = {**_gap_task(), "learningScope": {"materialRole": "boundary", "policy": "material"}}
    learn_ai.set_mock_handler(lambda stage, payload: {"gaps": [
        {"title": "置信区间求法", "page": "课件 P.3", "sourceChunkId": "c3",
         "sourceQuote": "置信区间求法", "priority": "core", "missing": "未讲构造方法"},
        {"title": "定义的记号细节", "page": "课件 P.3", "sourceChunkId": "c3",
         "sourceQuote": "区间估计的定义", "priority": "detail", "missing": "未展开记号"},
        {"title": "双参数矩估计", "page": "课件 P.3", "sourceChunkId": "c3",
         "sourceQuote": "双参数均匀分布的矩估计", "priority": "core", "missing": "未练过两参数题"},
    ]})
    assert [g["title"] for g in learn_ai.detect_uncovered_gaps("u", task)["gaps"]] == ["双参数矩估计"]


def test_scope_survives_reload_and_one_turn_extension_does_not_change_task():
    c = make_client("owner")
    created = c.post("/learn/api/tasks", json={
        "mode": "chapter", "title": "7.1 参数估计", "autoStart": False,
        "learningScope": {"materialRole": "boundary", "policy": "material"},
        "materials": [{"kind": "text", "title": "课件", "content": "区间估计是用两个统计量给出一个区间。"}],
    }).json()["task"]
    tid = created["id"]
    scope = {"materialRole": "boundary", "policy": "material"}
    assert c.get(f"/learn/api/tasks/{tid}").json()["task"]["learningScope"] == scope
    source = created["materials"][0]["chunks"][0]["id"]
    nd = c.post(f"/learn/api/tasks/{tid}/nodes", json={"question": "怎么用一个范围描述估计结果？"}).json()["newNode"]

    def fake(stage, payload):
        return {"explanation": (
            f"【范围：材料内｜{source}｜区间估计是用两个统计量给出一个区间】\n区间估计给出上下两个端点。\n\n"
            "【范围：选学拓展】\n用枢轴量求置信区间。\n\n"
            f"【范围：材料内｜{source}｜课件证明了枢轴量的构造】\n一条找不到依据的说法。"
        )}

    learn_ai.set_mock_handler(fake)
    path = f"/learn/api/tasks/{tid}/nodes/{nd['id']}/ask"
    strict = c.post(path, json={"message": "先讲范围内"}).json()["assistantMessage"]["blocks"]
    assert [b["scopeKind"] for b in strict] == ["material", "unverified"]
    assert strict[0]["sourceRefs"][0]["chunkId"] == source
    assert not strict[1]["sourceRefs"]
    extension = c.post(path, json={"message": "再讲拓展", "allowExtension": True}).json()["assistantMessage"]["blocks"]
    assert [b["scopeKind"] for b in extension] == ["material", "extension", "unverified"]
    saved = c.get(f"/learn/api/tasks/{tid}").json()["task"]
    assert saved["learningScope"] == scope
    exported = c.get(f"/learn/api/tasks/{tid}/export").text
    assert "【材料内 · " in exported and "【选学拓展】" in exported


def test_practice_can_share_one_verified_basis_without_repeating_the_quote():
    chunk = {"id": "definition", "label": "课件 P.6", "text_content": "沿原路线往返，路程为单程长度的两倍。"}
    task = {"materials": [chunk], "learningScope": {"materialRole": "boundary", "policy": "material"}}
    example = learn_ai._scoped_example({
        "stem": "单程 3 公里，求沿原路往返的路程。",
        "origin": "generated",
        "basis": {"sourceChunkId": "definition", "sourceQuote": "路程为单程长度的两倍"},
        "stemScope": {"scopeKind": "exercise"},
        "steps": [
            {"content": "代入题目的数字，往返路程为 2 × 3 = 6 公里。", "scope": {"scopeKind": "exercise"}},
            {"content": "另外引入选学公式。", "scope": {"scopeKind": "extension"}},
        ],
    }, task, [chunk])
    assert example["learningSource"]["origin"] == "generated"
    assert example["learningSource"]["sourceRefs"][0]["chunkId"] == "definition"
    assert example["steps"][0]["scopeKind"] == "exercise"
    assert "选学公式" not in example["steps"][1]["content"]


def test_example_citation_anchor_resolves_to_source_text():
    original = "在无风且光线充足的环境里观察物体的下落。"
    chunk = {"id": "p1", "label": "课件 P.1", "vision_digest": original}
    appendix, index = learn_ai._example_evidence_index([chunk])
    assert "E1.1" in appendix
    example = learn_ai._scoped_example({
        "stem": "设计一种简单的下落观察。",
        "stemScope": {"scopeKind": "exercise"},
        "basis": {"sourceAnchor": "E1.1"},
        "steps": [{"content": "选择室内位置完成观察。", "scope": {"scopeKind": "exercise"}}],
    }, {"materials": [chunk]}, [chunk], evidence_index=index)
    assert example["steps"][0]["scopeBlocks"][0]["sourceRefs"] == [
        {"chunkId": "p1", "label": "课件 P.1", "quote": original},
    ]


def test_lesson_source_anchor_covers_a_coherent_group_and_rejects_unknown_anchor():
    text = "清晨温度偏低时，水汽容易在叶面凝结。"
    chunk = {"id": "p2", "label": "资料 P.2", "text_content": text}
    _, index = learn_ai._lesson_evidence_context([chunk], 6500)
    blocks = learn_ai._lesson_blocks({"scopeBlocks": [
        {"text": "讲清成因。\n\n再用白话解释。", "scopeKind": "material", "sourceAnchor": "E1.1"},
        {"text": "还有一个结论。", "scopeKind": "material", "sourceAnchor": "E9.1"},
    ]}, "explanation", {"materials": [chunk]}, [chunk], "turn", evidence_index=index)
    assert [b["scopeKind"] for b in blocks] == ["material", "material", "unverified"]
    assert blocks[1]["sourceRefs"][0]["quote"] == text
    assert not blocks[2]["sourceRefs"]


def test_short_teaching_material_keeps_definition_pages_beyond_ranked_matches(monkeypatch):
    definition = {"id": "def", "label": "课件 P.2", "text_content": "有效性比较的定义。"}
    exercise = {"id": "question", "label": "课件 P.3", "text_content": "哪个结果更有效？"}
    monkeypatch.setattr(learn_materials, "list_task_chunks", lambda *_: [definition, exercise])
    monkeypatch.setattr(learn_materials, "select_relevant_chunks", lambda *_, **__: [exercise])
    chunks = learn_ai._teaching_chunks("owner", "lesson", "哪个结果更有效", limit=1)
    assert [ch["id"] for ch in chunks] == ["def", "question"]


def test_outline_uses_late_sources_and_plain_language_for_non_formula_material(monkeypatch):
    pages = [{"id": f"s{i}", "label": f"植物观察 P.{i}", "seq": i,
              "text_content": "植物怎样把种子送离母体？" if i == 11 else "观察花的结构"} for i in range(1, 12)]
    monkeypatch.setattr(learn_materials, "list_task_chunks", lambda *_: pages)
    def fake(stage, payload):
        system, user = [m["content"] for m in payload["messages"]]
        assert "没有学过本章的人也能复述问题" in system
        assert "不凑固定数量" in system
        assert "片段ID：s11" in user and "种子送离母体" in user
        return {"nodes": [
            {"question": "种子怎么从一处跑到另一处？", "sourceChunkId": "s11",
             "sourceQuote": "种子送离母体", "purpose": "concept"},
            {"question": "这张图片里有什么？", "sourceChunkId": "s11",
             "sourceQuote": "种子送离母体", "purpose": "practice"},
        ]}

    learn_ai.set_mock_handler(fake)
    plan = learn_ai.generate_chapter_plan("u", "plant", title="植物的一生", raw_goal="")
    assert len(plan["nodes"]) == 1
    assert plan["nodes"][0]["learningSource"]["sourceRefs"][0]["label"] == "植物观察 P.11"


def test_summary_reviews_claim_depth_without_trusting_old_teaching(monkeypatch):
    page = {"id": "c1", "seq": 1, "label": "课件 P.1", "text_content": "雨量计用于测量降水量。"}
    monkeypatch.setattr(learn_materials, "list_task_chunks", lambda *_: [page])
    task = {**_place_task(), "title": "天气观测", "materials": [page]}
    task["nodes"][0]["messages"] = [{"role": "assistant", "blocks": [
        {"text": "旧回答里有材料没说的雷达推算过程。"},
    ]}]
    definition = {"text": "雨量计用于测量降水量。", "scopeKind": "material",
                  "sourceChunkId": "c1", "sourceQuote": "雨量计用于测量降水量"}

    def fake(stage, payload):
        supplied = payload["messages"][-1]["content"]
        assert "旧回答里有材料没说的雷达推算过程" not in supplied
        if stage == "scope_review":
            assert "另给天气雷达反演步骤" in supplied
            return {"sections": [{"index": 1, "heading": "雨量计测什么？", "blocks": [definition]}]}
        return {"sections": [{"heading": "降水测量与雷达反演", "nodeSeqs": [1],
                              "blocks": [{**definition, "text": definition["text"] + "另给天气雷达反演步骤。"}]}]}

    learn_ai.set_mock_handler(fake)
    doc = learn_ai.synthesize_document("u", task)
    block = doc["sections"][0]["blocks"][0]
    assert block["text"] == definition["text"]
    assert block["scopeKind"] == "material"
    assert doc["sections"][0]["heading"] == "雨量计测什么？"


# --------------------------------------------------------------------------
# 例题页的「问一句」：提问不能推进步骤，也不能变成重讲整题
# --------------------------------------------------------------------------
def _guided_example() -> dict[str, Any]:
    return {
        "id": "lex_1",
        "nodeId": "n1",
        "intent": "guided",
        "status": "active",
        "stem": "求图示二端网络的戴维南等效电路。",
        "currentStep": 0,
        "steps": [
            {"id": "step_1", "title": "断开负载，求开路电压", "hint": "先看端口", "content": "U_oc = 12V"},
            {"id": "step_2", "title": "置零独立源，求等效内阻", "hint": "", "content": "R_eq = 4Ω"},
        ],
        "dialogue": [],
    }


def test_example_step_threads_keep_the_full_problem_on_create_reply_and_regenerate():
    c = make_client("owner")
    owner = users.by_name("owner")["id"]
    task = learn_store.create_task(owner, mode="point", title="估计量的有效性")
    stem = "设样本独立同分布。比较样本均值和第一个样本作为总体均值的估计。"
    example = learn_store.create_example(
        owner, task["id"], intent="demo", title="比较两个均值估计", stem=stem,
        steps=[{"id": "step_1", "title": "列方差", "content": "两个公式。先算样本均值的方差。",
                "scopeBlocks": [{"text": "两个公式。"}, {"text": "先算样本均值的方差。"}]}],
    )
    sys_prompts = []

    def handler(stage, payload):
        assert stage == "thread_ask"
        sys_prompts.append(payload["messages"][0]["content"])
        return {"answer": "由题设的独立性，可将各项方差相加。"}

    root = f"/learn/api/tasks/{task['id']}/threads"
    learn_ai.set_mock_handler(handler)
    try:
        result = c.post(root, json={"anchorType": "example", "anchorId": example["id"],
                                   "anchorBlock": "step_1_1", "quoteText": "样本均值",
                                   "question": "这俩方差怎么列？"})
        assert result.status_code == 200, result.text
        thread_url = f"{root}/{result.json()['thread']['id']}"
        assert c.post(f"{thread_url}/reply", json={"question": "为什么可以相加？"}).status_code == 200
        assert c.post(f"{thread_url}/regenerate").status_code == 200
    finally:
        learn_ai.set_mock_handler(None)
    assert len(sys_prompts) == 3
    for prompt in sys_prompts:
        assert stem in prompt
        assert "先算样本均值的方差" in prompt
        assert "优先用完整题干" in prompt


def test_example_coach_expands_asked_calculations_as_problem_derivations(monkeypatch):
    task = {"id": "t", "title": "估计量的有效性", "materials": [{}]}
    example = {**_guided_example(), "stem": "比较样本均值和第一个样本。", "dialogue": [
        {"role": "user", "content": "两种估计谁更有效？"},
        {"role": "assistant", "content": "方差分别为 σ²/n 和 σ²。"},
    ]}
    chunk = {"id": "definition", "label": "P.6", "text_content": "两个无偏估计中，方差小的更有效。"}
    monkeypatch.setattr(learn_ai.mats, "list_task_chunks", lambda *_: [chunk])
    monkeypatch.setattr(learn_ai.mats, "select_relevant_chunks", lambda *_a, **_k: [chunk])
    detail = "独立使各项方差相加，平均时乘以 1/n²，得到 σ²/n。第一个样本的方差由题设直接得 σ²。"
    seen = {}

    def handler(stage, payload):
        assert stage == "example_coach"
        seen.update(payload)
        return {"reply": detail, "scopeBlocks": [{"text": detail, "scopeKind": "exercise"}]}

    learn_ai.set_mock_handler(handler)
    try:
        answer = learn_ai.coach_example_turn("u", task, example, user_input="这俩方差具体是咋算出来的？", action="ask")
    finally:
        learn_ai.set_mock_handler(None)
    assert answer["reply"] == detail
    assert answer["blocks"][0]["scopeKind"] == "exercise"
    assert answer["blocks"][0]["sourceRefs"] == []
    assert example["stem"] in seen["messages"][0]["content"]
    assert "代入本题" in seen["messages"][0]["content"]
    assert "一句简短引入" not in seen["messages"][0]["content"]
    assert "方差分别为 σ²/n 和 σ²" in seen["messages"][-2]["content"]
    assert chunk["text_content"] in seen["messages"][-1]["content"]


def test_generated_example_with_verified_source_stem_keeps_original_origin(monkeypatch):
    definition = {"id": "definition", "label": "P.6", "text_content": "两个无偏估计中，方差小的更有效。"}
    original = {"id": "original", "label": "P.7", "text_content": "比较两个方差估计量谁更有效。",
                "role_note": "例题以老师课件为准"}
    monkeypatch.setattr(learn_ai.mats, "list_task_chunks", lambda *_: [definition, original])
    task = {"id": "t", "title": "估计量的有效性", "materials": [{}]}

    def handler(stage, payload):
        assert stage == "example_gen"
        prompt = payload["messages"][0]["content"]
        assert "沿用原题条件、符号和所求" in prompt
        assert "按题设和判据完成推导" in prompt
        assert definition["text_content"] in payload["messages"][1]["content"]
        return {"stem": original["text_content"],
                "stemScope": {"scopeKind": "material", "sourceChunkId": original["id"],
                              "sourceQuote": original["text_content"]},
                "steps": [{"content": "分别计算两个估计量的方差。"}]}

    learn_ai.set_mock_handler(handler)
    try:
        example = learn_ai.generate_example_problem("u", task, intent="demo", node_context="上轮误判课件缺定义")
    finally:
        learn_ai.set_mock_handler(None)
    assert example["learningSource"]["origin"] == "provided"
    assert example["learningSource"]["sourceRefs"][0]["chunkId"] == original["id"]


def test_ask_action_never_advances_step():
    """学生在例题页点「问一句」，模型即使顺手返回 advanceStep=true 也不能推进。

    这是「AI 一直生成例题和之前的讲解」的直接防线：提问被当成作答推进后，
    学生下一步就找不到自己卡在哪了。
    """
    learn_ai.set_mock_handler(
        lambda stage, payload: {"reply": "因为要先看端口特性。", "advanceStep": True, "imageDigest": ""}
    )
    try:
        out = learn_ai.coach_example_turn(
            "u", {"title": "戴维南"}, _guided_example(), user_input="为什么这一步要断开负载？", action="ask"
        )
    finally:
        learn_ai.set_mock_handler(None)
    assert out["advanceStep"] is False
    assert "端口" in out["reply"]


def test_ask_prompt_forbids_regenerating_the_problem():
    """提问分支的提示词必须写死「不重出题、不复述整段讲解」，否则模型会顺着讲一遍。"""
    seen: dict[str, str] = {}

    def handler(stage: str, payload: dict[str, Any]) -> Any:
        seen["sys"] = payload["messages"][0]["content"]
        return {"reply": "x", "advanceStep": False, "imageDigest": ""}

    learn_ai.set_mock_handler(handler)
    try:
        learn_ai.coach_example_turn(
            "u", {"title": "戴维南"}, _guided_example(), user_input="为什么？", action="ask"
        )
    finally:
        learn_ai.set_mock_handler(None)
    assert "不要重新出题" in seen["sys"]
    assert "不要复述整段讲解" in seen["sys"]


@pytest.mark.parametrize("action", ["reply", "tell_me"])
def test_reply_and_explanation_leave_progress_under_student_control(action):
    """模型点评或解释本步时，步骤只由明确的继续操作推进。"""
    learn_ai.set_mock_handler(
        lambda stage, payload: {"reply": "对，就是这样。", "advanceStep": True, "imageDigest": ""}
    )
    try:
        out = learn_ai.coach_example_turn(
            "u", {"title": "戴维南"}, _guided_example(), user_input="U_oc=12V", action=action
        )
    finally:
        learn_ai.set_mock_handler(None)
    assert out["advanceStep"] is False


# --------------------------------------------------------------------------
# 学习记录短标题与用户标签库
# --------------------------------------------------------------------------
def test_display_title_and_tags_respect_manual_choices():
    alice = make_client("alice", "alice-123456")
    bob = make_client("bob", "bob-123456")
    owner = users.by_name("alice")["id"]
    tag = learn_store.create_tag(owner, "电路")

    # 首次分析顺带整理短标题：模型编出来的「模型里自己编的标签」不在库里，必须丢弃
    created = alice.post("/learn/api/tasks", json={
        "mode": "point",
        "title": "这第二个公式是啥啊？干嘛用的？讲一下这俩有啥用？",
    })
    assert created.status_code == 200, created.text
    task = created.json()["task"]
    assert task["displayTitle"] == "独立源置零的判据"
    assert [t["name"] for t in task["tags"]] == ["电路"]
    assert task["titleSource"] == "ai"
    assert task["tagsLocked"] is False
    assert task["title"].startswith("这第二个公式")  # 原始提问原样保留，不当标题用

    dash = alice.get("/learn/api/dashboard").json()
    card = next(t for t in dash["tasks"] if t["id"] == task["id"])
    assert card["displayTitle"] == "独立源置零的判据"
    assert [t["name"] for t in card["tags"]] == ["电路"]

    # 用户亲手改标题：只锁标题，标签仍可继续由 AI 匹配
    patched = alice.patch(f"/learn/api/tasks/{task['id']}", json={"displayTitle": "除源法判据"})
    assert patched.status_code == 200
    assert patched.json()["task"]["displayTitle"] == "除源法判据"
    assert patched.json()["task"]["titleSource"] == "user"
    assert patched.json()["task"]["tagsLocked"] is False
    again = alice.post(f"/learn/api/tasks/{task['id']}/bootstrap").json()["task"]
    assert again["displayTitle"] == "除源法判据"
    assert [t["name"] for t in again["tags"]] == ["电路"]

    # 用户清空标签也算明确选择：之后 AI 不得再补回来
    cleared = alice.patch(f"/learn/api/tasks/{task['id']}", json={"tagIds": []})
    assert cleared.status_code == 200
    assert cleared.json()["task"]["tags"] == []
    assert cleared.json()["task"]["tagsLocked"] is True
    again = alice.post(f"/learn/api/tasks/{task['id']}/bootstrap").json()["task"]
    assert again["tags"] == []
    assert again["displayTitle"] == "除源法判据"

    # 标签库：重名幂等、改名冲突、跨用户不可见不可改
    assert learn_store.create_tag(owner, "电路")["id"] == tag["id"]
    assert learn_store.create_tag(owner, " 电路 ")["id"] == tag["id"]
    other = learn_store.create_tag(owner, "力学")
    assert bob.get("/learn/api/tags").json()["items"] == []
    assert bob.patch(f"/learn/api/tags/{tag['id']}", json={"name": "偷改"}).status_code == 404
    assert bob.delete(f"/learn/api/tags/{tag['id']}").status_code == 404
    dup = alice.patch(f"/learn/api/tags/{other['id']}", json={"name": "电路"})
    assert dup.status_code == 409
    renamed = alice.patch(f"/learn/api/tags/{other['id']}", json={"name": "理论力学"})
    assert renamed.status_code == 200
    assert sorted(t["name"] for t in renamed.json()["items"]) == ["理论力学", "电路"]

    # 删除标签要连带清掉记录上的关联，但不动记录本身
    alice.patch(f"/learn/api/tasks/{task['id']}", json={"tagIds": [tag["id"]]})
    assert alice.delete(f"/learn/api/tags/{tag['id']}").status_code == 200
    assert alice.get(f"/learn/api/tasks/{task['id']}").json()["task"]["tags"] == []
    assert alice.get(f"/learn/api/tasks/{task['id']}").json()["task"]["displayTitle"] == "除源法判据"

    # 用户指定的标签 id 属于别人时一律忽略，不会越权挂载
    assert bob.post("/learn/api/tasks", json={"mode": "point", "title": "别人的标签"}).status_code == 200


def test_observation_preview_offers_title_and_tags_without_writing():
    c = make_client("owner")
    owner = users.by_name("owner")["id"]
    tag = learn_store.create_tag(owner, "电路")
    task = learn_store.create_task(owner, mode="point", title="一个很长很长的初始提问，不应该被当成列表标题显示出来",
                                   nodes=[{"question": "开路电压", "status": "done", "messages": [
                                       {"id": "m1", "role": "user", "at": 1759334400, "content": "开路电压怎么测？"},
                                       {"id": "m2", "role": "assistant", "at": 1759334401, "content": "断开负载后测端口电压。"},
                                   ]}])
    node = task["nodes"][0]

    def fake(stage, payload):
        assert stage == "observation_preview"
        assert "tagNames 只能从这些已有标签里挑" in payload["messages"][0]["content"]
        return {"observation": "先问怎么测，再追问为什么等于电源电势。", "sourceRefs": [1, 2],
                "displayTitle": "开路电压的测量与含义", "tagNames": ["电路", "不存在的标签"]}

    learn_ai.set_mock_handler(fake)
    try:
        preview = c.post("/learn/api/observations/preview", json={"taskId": task["id"], "nodeId": node["id"]})
    finally:
        learn_ai.set_mock_handler(None)
    body = preview.json()
    assert body["titleSuggestion"] == {
        "displayTitle": "开路电压的测量与含义",
        "tagNames": ["电路", "不存在的标签"],
        "tagIds": [tag["id"]],
    }
    # 预览只是候选：保存观察前后都不得改动记录标题与标签
    assert learn_store.get_task_detail(owner, task["id"])["displayTitle"] == ""
    saved = c.post("/learn/api/observations", json={"previewToken": body["previewToken"]})
    assert saved.status_code == 200
    detail = learn_store.get_task_detail(owner, task["id"])
    assert detail["displayTitle"] == ""
    assert detail["tags"] == []

    # 用户点「采用」才写回，并且按人工选择上锁
    c.patch(f"/learn/api/tasks/{task['id']}", json={"displayTitle": "开路电压的测量与含义", "tagIds": [tag["id"]]})
    detail = learn_store.get_task_detail(owner, task["id"])
    assert detail["displayTitle"] == "开路电压的测量与含义"
    assert [t["name"] for t in detail["tags"]] == ["电路"]
    assert detail["titleSource"] == "user" and detail["tagsLocked"] is True
