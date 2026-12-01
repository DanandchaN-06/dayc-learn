"""精通 · 笔记本（/learn/notes）测试：
目录迁移、笔记本与便签同级、多用户隔离、
移动便签后的归属与计数、删除目录的连带删除，以及「AI 排版只重排、不新增、不自动入库」。

这几条守的是笔记功能最容易悄悄坏掉的地方：
  · 计数与归属——树上的数字错了，用户会以为笔记丢了；
  · 越权——笔记是私人内容，比学习进度更不能串；
  · 排版越界——模型顺手补两句，学生下次复习会以为是自己的原话。
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import wave
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DAYC_DATA", tempfile.mkdtemp(prefix="notes-test-boot-"))
os.environ.setdefault("DAYC_PASSWORD", "test-pass")
os.environ.setdefault("DAYC_AUTH_SECRET", "test-secret-" + "x" * 32)
os.environ.setdefault("DAYC_COOKIE_DOMAIN", "")
os.environ.setdefault("DAYC_COOKIE_SECURE", "0")

from fastapi.testclient import TestClient  # noqa: E402

import app as appmod  # noqa: E402
import learn  # noqa: E402
import learn_ai  # noqa: E402
import learn_store  # noqa: E402
import throttle  # noqa: E402
import users  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_env():
    prev_users_data, prev_users_db = users.DATA, users.DB
    prev_learn_data, prev_learn_db = learn_store.DATA, learn_store.DB
    d = Path(tempfile.mkdtemp(prefix="notes-case-"))
    users.DATA = d
    users.DB = d / "users.db"
    learn_store.DATA = d
    learn_store.DB = d / "learn.db"
    learn_store.KEY_PATH = d / "learn.key"

    users.init()
    users.ensure_owner("test-pass")
    learn.init()
    throttle._attempts.clear()
    try:
        yield d
    finally:
        users.DATA, users.DB = prev_users_data, prev_users_db
        learn_store.DATA, learn_store.DB = prev_learn_data, prev_learn_db
        learn_ai.set_mock_handler(None)


def make_client(username: str = "owner", password: str = "test-pass", scope: str | None = None) -> TestClient:
    c = TestClient(appmod.app)
    if username == "owner":
        r = c.post("/auth/login", json={"password": password})
    else:
        if not users.by_name(username):
            users.create_user(username, password, username, scope=scope or (users.DEFAULT_SCOPE + ",learn"))
        r = c.post("/auth/login", json={"name": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def owner_id() -> str:
    return users.by_name("owner")["id"]


def build_path(c: TestClient, lib: str, shelf: str, book: str) -> dict[str, str]:
    """按四级结构铺一条完整路径，返回三个 id。"""
    r1 = c.post("/learn/api/notes/folders", json={"level": "library", "parentId": "", "name": lib})
    assert r1.status_code == 200, r1.text
    lid = r1.json()["folder"]["id"]
    return add_shelf(c, lid, shelf, book)


def add_book(c: TestClient, shelf_id: str, name: str) -> str:
    """在已有子笔记库里再加一个笔记本（同一层级的兄弟本子）。"""
    r = c.post("/learn/api/notes/folders", json={"level": "book", "parentId": shelf_id, "name": name})
    assert r.status_code == 200, r.text
    return r.json()["folder"]["id"]


def add_shelf(c: TestClient, library_id: str, shelf: str, book: str) -> dict[str, str]:
    """在已有笔记库下补一条「子笔记库 → 笔记本」。"""
    r2 = c.post("/learn/api/notes/folders", json={"level": "shelf", "parentId": library_id, "name": shelf})
    assert r2.status_code == 200, r2.text
    sid = r2.json()["folder"]["id"]
    r3 = c.post("/learn/api/notes/folders", json={"level": "book", "parentId": sid, "name": book})
    assert r3.status_code == 200, r3.text
    return {"libraryId": library_id, "shelfId": sid, "bookId": r3.json()["folder"]["id"]}


def find_book(tree: dict[str, Any], book_id: str) -> dict[str, Any]:
    for lib in tree["libraries"]:
        for sh in lib["shelves"]:
            for bk in sh["books"]:
                if bk["id"] == book_id:
                    return bk
    raise AssertionError("树里找不到这个笔记本")


def test_migration_keeps_legacy_notes_and_turns_each_book_into_a_document():
    owner = make_client()
    ids = build_path(owner, "课程", "第一章", "旧笔记本")
    note = owner.post("/learn/api/notes", json={
        "bookId": ids["bookId"], "title": "原便签", "blocks": '[{"t":"p","x":"原正文"}]',
    }).json()["note"]
    detail = f"/learn/api/notes/{note['id']}"
    updated = owner.patch(detail, json={"expectedRevision": 1, "content": "新正文"}).json()["note"]
    with closing(learn_store.db()) as conn, conn:
        conn.execute("ALTER TABLE learn_notes DROP COLUMN kind")

    learn_store.init()
    learn_store.init()
    listed = owner.get("/learn/api/notes", params={"shelfId": ids["shelfId"]}).json()["notes"]
    assert sorted((item["kind"], item["title"]) for item in listed) == [("notebook", "旧笔记本"), ("sticky", "原便签")]
    assert owner.get(detail).json()["note"] == updated
    history = owner.get("/learn/api/notes/recovery", params={"noteId": note["id"]}).json()["versions"]
    assert history[0]["note"]["blocks"] == note["blocks"]
    notebook_id = next(item["id"] for item in listed if item["kind"] == "notebook")
    book = owner.get(f"/learn/api/notes/{notebook_id}").json()["note"]
    assert (book["title"], book["content"], book["shelfId"]) == ("旧笔记本", "", ids["shelfId"])


def test_notebook_and_sticky_share_a_shelf_and_can_be_edited_independently():
    owner = make_client()
    ids = build_path(owner, "课程", "第一章", "兼容位置")
    shelf_id = ids["shelfId"]
    documents = {}
    for kind, title in [("notebook", "课堂长文"), ("sticky", "速记")]:
        response = owner.post("/learn/api/notes", json={"shelfId": shelf_id, "kind": kind, "title": title})
        assert response.status_code == 200, response.text
        note = response.json()["note"]
        assert note["shelfId"] == shelf_id
        detail = f"/learn/api/notes/{note['id']}"
        updated = owner.patch(detail, json={"expectedRevision": 1, "content": "共同搜索词"})
        assert updated.status_code == 200, updated.text
        assert owner.get(detail).json()["note"]["kind"] == kind
        documents[kind] = note["id"]
    listed = owner.get("/learn/api/notes", params={"shelfId": shelf_id, "q": "共同搜索词"}).json()["notes"]
    assert {item["kind"]: item["id"] for item in listed} == documents

    foreign = make_client("course-guest", "course-guest-123456")
    assert not foreign.get("/learn/api/notes", params={"shelfId": shelf_id}).json()["notes"]
    assert foreign.post("/learn/api/notes", json={"title": "越权", "shelfId": shelf_id}).status_code == 404

    notebook = f"/learn/api/notes/{documents['notebook']}"
    assert owner.delete(notebook, params={"expectedRevision": 2}).status_code == 200
    remaining = owner.get("/learn/api/notes", params={"shelfId": shelf_id}).json()["notes"]
    assert [item["id"] for item in remaining] == [documents["sticky"]]
    deleted = owner.get("/learn/api/notes/recovery").json()["versions"][0]
    restored = owner.post(f"/learn/api/notes/recovery/{deleted['id']}/restore", json={"expectedRevision": 0})
    assert restored.json()["note"]["kind"] == "notebook"


# ---------------------------------------------------------------------------
# 1. 默认路径：第一次写笔记不该先逼用户建目录
# ---------------------------------------------------------------------------


def test_first_note_lands_in_auto_created_default_notebook():
    """只发一句正文、不指定任何目录，也必须能存进去。

    这是「随手记」的底线：如果第一次写笔记要先建库、建子库、建笔记本，
    绝大多数人会在第二步放弃。默认三层由后端自动补齐。
    """
    c = make_client()
    r = c.post("/learn/api/notes", json={"content": "受控源不能置零，置零等于改了控制关系。"})
    assert r.status_code == 200, r.text
    note = r.json()["note"]
    assert note["bookId"], "不指定目录时必须自动落到默认笔记本，而不是报错"
    assert note["title"], "没写标题时应当用正文首句兜一个，否则列表里全是（无标题）"

    tree = r.json()["tree"]
    assert len(tree["libraries"]) == 1
    lib = tree["libraries"][0]
    assert lib["name"] == learn_store.DEFAULT_NOTE_LIBRARY
    assert [s["name"] for s in lib["shelves"]] == [learn_store.DEFAULT_NOTE_SHELF]
    assert [b["name"] for b in lib["shelves"][0]["books"]] == [learn_store.DEFAULT_NOTE_BOOK]
    assert lib["noteCount"] == 1, "笔记库的计数应当是底下所有笔记本之和"


def test_reading_the_tree_never_creates_folders():
    """读接口不该有副作用。

    早先 `note_tree` 会顺手补默认目录，结果是用户刚建好自己的「电路原理」，
    紧接着的响应里就被塞进「默认分区 / 随手记」——读一次多一层垃圾。
    这里盯死：空用户读树返回空，连读三次也不会长出任何东西。
    """
    c = make_client()
    for _ in range(3):
        tree = c.get("/learn/api/notes/tree").json()
        assert tree["libraries"] == [], f"读树不该创建目录：{tree}"
        assert tree["total"] == 0


def test_quick_note_without_book_uses_existing_notebook():
    """已有自己的目录时，不指定笔记本写笔记要落进已有结构，而不是再建一个「我的笔记库」。"""
    c = make_client()
    ids = build_path(c, "电路原理", "第三章", "戴维南定理")

    r = c.post("/learn/api/notes", json={"content": "随手记一句，不选目录。"})
    assert r.status_code == 200, r.text
    assert r.json()["note"]["bookId"] == ids["bookId"], "应当落进用户已有的笔记本，而不是新建默认库"

    names = [lib["name"] for lib in r.json()["tree"]["libraries"]]
    assert names == ["电路原理"], f"不该多出默认笔记库：{names}"


def test_quick_note_into_a_library_that_has_no_book_yet():
    """用户只建到「笔记库 → 子笔记库」就跑去记笔记，也要能存下。

    精通侧栏里没有「建笔记本」的入口，这时候报「请先选择一个笔记本」等于把他卡死；
    正确做法是在他已有的子笔记库里补一个「随手记」，让他先记下来、之后再归类。
    """
    c = make_client()
    lib = c.post("/learn/api/notes/folders", json={"level": "library", "parentId": "", "name": "电路原理"}).json()
    lid = lib["folder"]["id"]
    sh = c.post("/learn/api/notes/folders", json={"level": "shelf", "parentId": lid, "name": "第三章"}).json()
    sid = sh["folder"]["id"]

    r = c.post("/learn/api/notes", json={"content": "先记一句，本子还没建。"})
    assert r.status_code == 200, r.text
    note = r.json()["note"]
    assert note["bookId"], "没有笔记本时应当自动补一个，而不是报错"
    shelf = r.json()["tree"]["libraries"][0]["shelves"][0]
    assert shelf["id"] == sid
    assert [b["name"] for b in shelf["books"]] == [learn_store.DEFAULT_NOTE_BOOK]
    assert shelf["books"][0]["id"] == note["bookId"]


# ---------------------------------------------------------------------------
# 2. 四级结构与计数
# ---------------------------------------------------------------------------


def test_four_level_tree_counts_and_breadcrumb():
    """树上每一层的数字、以及便签列表里的面包屑，都必须是真实归属。"""
    c = make_client()
    ids = build_path(c, "电路原理", "第三章 网络定理", "戴维南定理")
    other = {"bookId": add_book(c, ids["shelfId"], "叠加定理")}
    c.post("/learn/api/notes", json={"bookId": ids["bookId"], "content": "受控源不能置零。"})
    c.post("/learn/api/notes", json={"bookId": ids["bookId"], "content": "除源法只对独立源成立。"})
    c.post("/learn/api/notes", json={"bookId": other["bookId"], "content": "功率不能叠加。"})

    tree = c.get("/learn/api/notes/tree").json()
    assert tree["total"] == 3
    lib = tree["libraries"][0]
    assert lib["noteCount"] == 3, "笔记库计数应等于其下所有便签"
    shelf = lib["shelves"][0]
    assert len(shelf["books"]) == 2
    counts = {b["name"]: b["noteCount"] for b in shelf["books"]}
    assert counts == {"戴维南定理": 2, "叠加定理": 1}, counts

    listed = c.get("/learn/api/notes", params={"bookId": ids["bookId"]}).json()
    assert listed["count"] == 2
    item = listed["notes"][0]
    assert (item["libraryName"], item["shelfName"], item["bookName"]) == ("电路原理", "第三章 网络定理", "戴维南定理"), (
        "列表必须带出三级名字，否则用户看到便签却不知道它在哪一层"
    )


def test_search_spans_all_notebooks():
    """搜索要跨全部笔记本：用户搜东西时并不想先切目录。"""
    c = make_client()
    a = build_path(c, "电路原理", "第三章", "戴维南定理")
    b = {"bookId": add_book(c, a["shelfId"], "叠加定理")}
    c.post("/learn/api/notes", json={"bookId": a["bookId"], "content": "置零法只对独立源成立。"})
    c.post("/learn/api/notes", json={"bookId": b["bookId"], "content": "功率不能叠加，因为它是二次量。"})

    hit = c.get("/learn/api/notes", params={"q": "置零"}).json()
    assert hit["count"] == 1
    assert hit["notes"][0]["bookName"] == "戴维南定理"
    assert c.get("/learn/api/notes", params={"q": "不存在的词"}).json()["count"] == 0


# ---------------------------------------------------------------------------
# 3. 隔离与越权
# ---------------------------------------------------------------------------


def test_notes_and_folders_are_owner_scoped():
    """笔记是私人内容：别人的便签既读不到、也改不了、更不能挪进自己的目录。"""
    owner = make_client()
    ids = build_path(owner, "电路原理", "第三章", "戴维南定理")
    note = owner.post("/learn/api/notes", json={"bookId": ids["bookId"], "content": "自己的笔记"}).json()["note"]

    alice = make_client("alice", "alice-123456")
    alice_ids = build_path(alice, "alice 的库", "分区", "本子")

    assert alice.get(f"/learn/api/notes/{note['id']}").status_code == 404
    assert alice.patch(f"/learn/api/notes/{note['id']}", json={"content": "篡改"}).status_code == 404
    assert alice.delete(f"/learn/api/notes/{note['id']}").status_code == 404
    assert alice.patch(
        f"/learn/api/notes/folders/book/{ids['bookId']}", json={"name": "改名"}
    ).status_code == 404, "别人的笔记本不能被改名"

    # 把别人的便签挪进自己的本子同样要拦住，否则等于「先偷再看」
    assert alice.patch(
        f"/learn/api/notes/{note['id']}", json={"bookId": alice_ids["bookId"]}
    ).status_code == 404

    # 反向确认：本人一切正常
    assert owner.get(f"/learn/api/notes/{note['id']}").json()["note"]["content"] == "自己的笔记"
    assert alice.get("/learn/api/notes/tree").json()["total"] == 0, "alice 的树里不该出现别人的笔记"


def test_notes_page_requires_learn_scope():
    """笔记页跟精通同一道门禁：没有 learn 权限的成员连页面都打不开。"""
    anon = TestClient(appmod.app)
    assert anon.get("/learn/notes", follow_redirects=False).status_code == 303
    deep_link = anon.get("/learn/notes?note=note_example", follow_redirects=False)
    assert deep_link.headers["location"] == "/login?target=%2Flearn%2Fnotes%3Fnote%3Dnote_example"
    assert anon.get("/learn/api/notes/tree").status_code == 401

    plain = make_client("bob", "bob-123456", scope=users.DEFAULT_SCOPE)
    denied = plain.get("/learn/notes", follow_redirects=False)
    assert denied.status_code == 303
    assert plain.get("/learn/api/notes/tree").status_code == 403

    page = make_client().get("/learn/notes")
    assert page.status_code == 200
    assert "笔记库" in page.text
    assert "learn-notes.css" in page.text, "样式表没被引用的话页面会裸奔"
    assert "learn-notes.js" in page.text


# ---------------------------------------------------------------------------
# 4. 移动与删除
# ---------------------------------------------------------------------------


def test_moving_a_note_between_books_updates_both_counts():
    """挪一条便签，两边笔记本的数字都得跟着变——只改归属不改计数，用户会以为笔记丢了。"""
    c = make_client()
    a = build_path(c, "电路原理", "第三章", "戴维南定理")
    b = {"bookId": add_book(c, a["shelfId"], "叠加定理")}
    note = c.post("/learn/api/notes", json={"bookId": a["bookId"], "content": "先记在戴维南下面"}).json()["note"]

    moved = c.patch(f"/learn/api/notes/{note['id']}", json={"bookId": b["bookId"], "expectedRevision": note["revision"]})
    assert moved.status_code == 200, moved.text
    assert moved.json()["note"]["bookId"] == b["bookId"]
    assert moved.json()["note"]["content"] == "先记在戴维南下面", "挪目录不该动内容"

    tree = moved.json()["tree"]
    assert find_book(tree, a["bookId"])["noteCount"] == 0
    assert find_book(tree, b["bookId"])["noteCount"] == 1


def test_deleting_a_library_cascades_and_reports_how_many_notes_went_with_it():
    """删库要连带删便签，并且如实告诉用户删掉了几条。

    默默连坐删除是最容易让人失去信任的行为——数字必须回到前端。
    """
    c = make_client()
    ids = build_path(c, "电路原理", "第三章", "戴维南定理")
    c.post("/learn/api/notes", json={"bookId": ids["bookId"], "content": "一"})
    c.post("/learn/api/notes", json={"bookId": ids["bookId"], "content": "二"})

    r = c.delete(f"/learn/api/notes/folders/library/{ids['libraryId']}")
    assert r.status_code == 200, r.text
    assert r.json()["deletedNotes"] == 2
    assert r.json()["tree"]["total"] == 0
    # 删空之后下次写入会重新长出默认三层，用户不会卡在「一条笔记都存不进去」
    again = c.post("/learn/api/notes", json={"content": "重新开始记"})
    assert again.status_code == 200, again.text


def test_deleting_a_shelf_leaves_sibling_shelves_alone():
    """删子笔记库只该动它自己那一支。"""
    c = make_client()
    keep = build_path(c, "电路原理", "第三章", "戴维南定理")
    drop = add_shelf(c, keep["libraryId"], "第四章", "谐振")
    c.post("/learn/api/notes", json={"bookId": keep["bookId"], "content": "要留着的"})
    c.post("/learn/api/notes", json={"bookId": drop["bookId"], "content": "要删掉的"})

    r = c.delete(f"/learn/api/notes/folders/shelf/{drop['shelfId']}")
    assert r.status_code == 200, r.text
    assert r.json()["deletedNotes"] == 1
    tree = r.json()["tree"]
    names = [s["name"] for s in tree["libraries"][0]["shelves"]]
    assert names == ["第三章"], names
    assert tree["total"] == 1


# ---------------------------------------------------------------------------
# 5. AI 排版：只重排、不新增、不自动入库
# ---------------------------------------------------------------------------


def test_polish_returns_draft_without_touching_the_library():
    """排版结果只回填编辑器，绝不自动落库。

    笔记是学生自己的东西，模型不该有直接改写的权力：
    如果排版直接存了，用户点「取消」也回不到原文。
    """
    c = make_client()
    seen: dict[str, str] = {}

    def fake(stage: str, payload: dict[str, Any]) -> Any:
        if stage == "note_polish":
            seen["system"] = payload["messages"][0]["content"]
            seen["user"] = payload["messages"][1]["content"]
            return "> **一句话**：受控源不能置零。\n\n- 置零等于改了控制关系"
        return "OK"

    learn_ai.set_mock_handler(fake)
    r = c.post(
        "/learn/api/notes/polish",
        json={"title": "", "content": "受控源不能置零 因为置零等于改了控制关系"},
    )
    assert r.status_code == 200, r.text
    draft = r.json()["draft"]
    assert "受控源不能置零" in draft["content"]
    assert draft["title"], "原标题为空时应当从整理结果里取一个"

    # 草稿必须真的进了提示词，而且提示词明确禁止新增
    assert "受控源不能置零" in seen["user"]
    assert "只重排，不新增" in seen["system"], "提示词必须写明不许补内容，否则模型会顺手编"

    assert c.get("/learn/api/notes/tree").json()["total"] == 0, "排版不该产生任何便签"


def test_polish_keeps_the_users_own_title():
    """用户自己起的名永远优先，不该被模型改掉。"""
    c = make_client()
    learn_ai.set_mock_handler(lambda stage, payload: "# 模型想改的标题\n\n正文整理")
    r = c.post("/learn/api/notes/polish", json={"title": "我的叫法：置零法", "content": "置零法的适用范围"})
    assert r.status_code == 200, r.text
    assert r.json()["draft"]["title"] == "我的叫法：置零法"


def test_polish_refuses_empty_or_tiny_drafts():
    """还没写东西就点排版，应当直接说清楚，而不是让模型编一段出来。"""
    c = make_client()
    learn_ai.set_mock_handler(lambda stage, payload: "不该被调用")
    empty = c.post("/learn/api/notes/polish", json={"content": "   "})
    assert empty.status_code == 400
    assert "先写点东西" in empty.json()["detail"]

    tiny = c.post("/learn/api/notes/polish", json={"content": "嗯"})
    assert tiny.status_code == 400
    assert "太短" in tiny.json()["detail"]


def test_note_saved_from_a_lesson_keeps_its_source():
    """从某段讲解记下的笔记要留住来源，以后才追得回原处。"""
    c = make_client()
    ids = build_path(c, "电路原理", "第三章", "戴维南定理")
    note = c.post(
        "/learn/api/notes",
        json={
            "bookId": ids["bookId"],
            "content": "这段话要回看",
            "taskId": "task-x",
            "nodeId": "node-y",
            "sourceLabel": "第 3 问 · 含受控源时置零法失效",
        },
    ).json()["note"]
    assert note["sourceLabel"] == "第 3 问 · 含受控源时置零法失效"
    assert note["taskId"] == "task-x"
    assert note["nodeId"] == "node-y"

    listed = c.get("/learn/api/notes", params={"bookId": ids["bookId"]}).json()["notes"][0]
    assert listed["sourceLabel"] == "第 3 问 · 含受控源时置零法失效", "列表也要能显示来源"


# ---------------------------------------------------------------------------
# 6. 自动标题
# ---------------------------------------------------------------------------


def test_auto_title_strips_markdown_markers():
    """正文以 `> **一句话**：…` 开头时，自动标题不能带着星号和引用符进列表。

    列表里一行「一句话**：受控源不能置零。」既难看又难扫，
    而用户通常不会为了标题好看去手动改一遍。
    """
    c = make_client()
    note = c.post(
        "/learn/api/notes",
        json={"content": "> **一句话**：受控源不能置零。\n\n- 置零等于改了控制关系"},
    ).json()["note"]
    assert note["title"] == "一句话：受控源不能置零。", note["title"]
    assert "*" not in note["title"] and ">" not in note["title"]


def test_polish_derives_a_clean_title_when_original_is_empty():
    """排版后补的标题同样要清标记——模型给的整理稿基本都以 `> **一句话**` 开头。"""
    c = make_client()
    learn_ai.set_mock_handler(lambda stage, payload: "> **一句话**：受控源不能置零。\n\n- 置零等于改了控制关系")
    r = c.post("/learn/api/notes/polish", json={"title": "", "content": "受控源不能置零 因为改了控制关系"})
    assert r.status_code == 200, r.text
    assert r.json()["draft"]["title"] == "一句话：受控源不能置零。", r.json()["draft"]["title"]


# ---------------------------------------------------------------------------
# 7. 块结构（块编辑器）
# ---------------------------------------------------------------------------


def test_blocks_are_authoritative_and_content_is_derived():
    """给了块结构就以块为准派生正文。

    块是块编辑器的权威数据，Markdown 只是给搜索/摘要/AI 用的视图。
    两份各写各的迟早对不上，所以这条盯死：发块时 `content` 由后端算，
    前端拼的那份即使不一致也不该被采用。
    """
    c = make_client()
    blocks = [
        {"t": "h1", "x": "受控源"},
        {"t": "p", "x": "独立源**不能**置零"},
        {"t": "bullet", "x": "电压源置零 = 短路"},
        {"t": "bullet", "x": "电流源置零 = 开路", "ind": 1},
        {"t": "todo", "x": "复习叠加定理", "on": True},
        {"t": "code", "x": "print(1)", "lang": "python"},
        {"t": "math", "x": "U_{oc} = \\frac{U}{2}"},
        {"t": "divider", "x": ""},
    ]
    note = c.post(
        "/learn/api/notes",
        json={"blocks": json.dumps(blocks, ensure_ascii=False), "content": "前端自己拼的假正文"},
    ).json()["note"]
    assert "# 受控源" in note["content"]
    assert "独立源**不能**置零" in note["content"]
    assert "- 电压源置零 = 短路" in note["content"]
    assert "  - 电流源置零 = 开路" in note["content"], "缩进要跟着块走"
    assert "- [x] 复习叠加定理" in note["content"]
    assert "```python" in note["content"]
    assert "$$\nU_{oc} = \\frac{U}{2}\n$$" in note["content"]
    assert "---" in note["content"]
    assert "假正文" not in note["content"], "块是权威数据，content 必须由块派生"


def test_patch_with_blocks_rewrites_content_and_keeps_blocks():
    """改块结构要同时改写正文，并且块本身原样存下来（不是只剩一份 Markdown）。"""
    c = make_client()
    note = c.post("/learn/api/notes", json={"content": "老便签"}).json()["note"]
    assert note["blocks"] == "", "从侧栏随手记进来的只有 Markdown"

    blocks = [{"t": "h2", "x": "叠加定理"}, {"t": "quote", "x": "只对线性电路成立"}]
    r = c.patch(f"/learn/api/notes/{note['id']}", json={"blocks": json.dumps(blocks, ensure_ascii=False), "expectedRevision": note["revision"]})
    assert r.status_code == 200, r.text

    got = c.get(f"/learn/api/notes/{note['id']}").json()["note"]
    assert json.loads(got["blocks"]) == blocks
    assert got["content"] == "## 叠加定理\n\n> 只对线性电路成立"


def test_patch_content_only_clears_stale_blocks():
    """只发 Markdown 时必须把旧块清掉。

    否则下次在块编辑器里打开会看到一份过期的块结构——正文和显示对不上，
    是最容易让人不再信任这个编辑器的一类 bug。
    """
    c = make_client()
    note = c.post("/learn/api/notes", json={"blocks": json.dumps([{"t": "h1", "x": "标题"}])}).json()["note"]
    assert note["blocks"]

    c.patch(f"/learn/api/notes/{note['id']}", json={"content": "换成了纯文本", "expectedRevision": note["revision"]})
    got = c.get(f"/learn/api/notes/{note['id']}").json()["note"]
    assert got["content"] == "换成了纯文本"
    assert got["blocks"] == "", "只给 Markdown 时旧块必须清空"


def test_list_notes_does_not_ship_blocks():
    """列表不回传块结构：一条便签的块可能比正文大好几倍，一屏 300 条只为两行摘要不值。"""
    c = make_client()
    blocks = [{"t": "p", "x": "很长的正文" * 200}]
    c.post("/learn/api/notes", json={"blocks": json.dumps(blocks, ensure_ascii=False)})
    listed = c.get("/learn/api/notes").json()["notes"][0]
    assert "blocks" not in listed
    assert listed["content"]


def test_blocks_are_owner_scoped():
    """块也是私人内容：别人改不动、看不到。"""
    owner = make_client()
    note = owner.post("/learn/api/notes", json={"blocks": json.dumps([{"t": "p", "x": "我的"}])}).json()["note"]

    other = make_client("alice", "alice-pass")
    r = other.patch(f"/learn/api/notes/{note['id']}", json={"blocks": json.dumps([{"t": "p", "x": "改成我的"}])})
    assert r.status_code in (403, 404), r.text
    assert other.get("/learn/api/notes").json()["notes"] == []


def test_malformed_blocks_are_rejected():
    """块结构坏了要报错，不能悄悄存成一条空笔记把内容吞掉。"""
    c = make_client()
    r = c.post("/learn/api/notes", json={"blocks": "{不是数组}", "content": "有正文"})
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# 多选合并：生成新便签，原笔记一条都不动
# ---------------------------------------------------------------------------


def _mk_note(c: TestClient, content: str, title: str = "", book_id: str = "") -> dict[str, Any]:
    r = c.post("/learn/api/notes", json={"content": content, "title": title, "bookId": book_id})
    assert r.status_code == 200, r.text
    return r.json()["note"]


def test_merge_notes_creates_new_note_and_keeps_originals():
    """合并是「复制出一篇」，不是「把几条吃掉」。

    用户合并后往往还想保留原始碎片（原话更可信），删掉就再也拼不回去。
    """
    c = make_client()
    a = _mk_note(c, "受控源不能置零，置零等于改了控制关系。", title="受控源")
    b = _mk_note(c, "戴维南等效只对外电路等效。", title="戴维南")
    r = c.post("/learn/api/notes/merge", json={"noteIds": [a["id"], b["id"]]})
    assert r.status_code == 200, r.text
    merged = r.json()["note"]
    assert merged["kind"] == "sticky"
    assert merged["id"] not in (a["id"], b["id"])
    assert "受控源" in merged["content"] and "戴维南" in merged["content"]

    ids = {n["id"] for n in c.get("/learn/api/notes").json()["notes"]}
    assert {a["id"], b["id"], merged["id"]} <= ids, "原笔记必须都还在"


def test_merge_requires_at_least_two_notes():
    c = make_client()
    a = _mk_note(c, "只有一条。")
    r = c.post("/learn/api/notes/merge", json={"noteIds": [a["id"]]})
    assert r.status_code == 400


def test_merge_follows_requested_order():
    """顺序按传入先后，不按更新时间：用户选的顺序就是他要的章节顺序。"""
    c = make_client()
    a = _mk_note(c, "AAA", title="甲")
    b = _mk_note(c, "BBB", title="乙")
    r = c.post("/learn/api/notes/merge", json={"noteIds": [b["id"], a["id"]]})
    assert r.status_code == 200, r.text
    content = r.json()["note"]["content"]
    assert content.index("乙") < content.index("甲")


def test_merge_skips_foreign_note_ids():
    """混进别人的 id 时跳过，既不能让整批失败，也绝不能把别人的内容合进来。"""
    owner = make_client()
    other = make_client("bob")
    a = _mk_note(owner, "我的。", title="我的")
    b = _mk_note(owner, "我的第二条。", title="我的二")
    secret = _mk_note(other, "别人的秘密。", title="秘密")
    r = owner.post("/learn/api/notes/merge", json={"noteIds": [a["id"], b["id"], secret["id"]]})
    assert r.status_code == 200, r.text
    assert "秘密" not in r.json()["note"]["content"]


# ---------------------------------------------------------------------------
# 明白卡 → 笔记：明白卡是收尾快照，笔记是长期资产
# ---------------------------------------------------------------------------


def test_card_to_note_saves_markdown_and_source():
    c = make_client()
    task = learn_store.create_task(
        owner_id(), mode="point", title="戴维南等效", raw_goal="", task_brief="掌握等效电源模型"
    )
    learn_store.save_synthesis(
        owner_id(),
        task["id"],
        kind="point_card",
        instruction="",
        sections=[
            {"heading": "一句话本质", "blocks": [{"id": "b1", "text": "只对外电路等效。"}]},
            {"heading": "成立条件与易错边界", "blocks": [{"id": "b2", "text": "受控源不能置零。"}]},
        ],
        cheat_sheet="先断开负载求开路电压，再置零独立源求内阻。",
    )
    location = build_path(c, "电路", "等效电路", "兼容位置")
    r = c.post(f"/learn/api/tasks/{task['id']}/card-to-note", json={"shelfId": location["shelfId"]})
    assert r.status_code == 200, r.text
    note = r.json()["note"]
    assert note["kind"] == "sticky"
    assert note["shelfId"] == location["shelfId"]
    assert "只对外电路等效" in note["content"]
    assert "受控源不能置零" in note["content"]
    assert "先断开负载" in note["content"], "速查口诀也要一起带走"
    assert note["taskId"] == task["id"], "来源要能追回原任务"
    assert "明白卡" in note["sourceLabel"]


def test_card_to_note_without_synthesis_is_rejected():
    """没有 AI 整理稿时不该存出一份空笔记。"""
    c = make_client()
    task = learn_store.create_task(owner_id(), mode="point", title="还没生成", raw_goal="")
    r = c.post(f"/learn/api/tasks/{task['id']}/card-to-note", json={})
    assert r.status_code == 400
    assert "明白卡" in r.json()["detail"]


def test_restoring_an_older_deleted_version_invalidates_every_stale_revision():
    client = make_client()
    first = _mk_note(client, "最初的正文", title="版本恢复")
    path = f"/learn/api/notes/{first['id']}"
    edited = client.patch(path, json={"expectedRevision": first["revision"], "content": "更新后的正文"}).json()["note"]
    versions = client.get("/learn/api/notes/recovery", params={"noteId": first["id"]}).json()["versions"]
    assert client.delete(path, params={"expectedRevision": edited["revision"]}).status_code == 200

    restored = client.post(f"/learn/api/notes/recovery/{versions[0]['id']}/restore", json={"expectedRevision": 0})
    assert restored.status_code == 200, restored.text
    note = restored.json()["note"]
    assert note["content"] == first["content"]
    assert note["revision"] > edited["revision"]
    stale = client.patch(path, json={"expectedRevision": edited["revision"], "content": "旧页面刚写的字"})
    assert stale.status_code == 409
    assert client.get(path).json()["note"]["content"] == first["content"]


def test_conflicting_note_writes_are_rejected_and_original_is_kept():
    c = make_client()
    first = _mk_note(c, "original", title="conflict")
    path = f"/learn/api/notes/{first['id']}"
    updated = c.patch(path, json={"expectedRevision": first["revision"], "content": "new version"})
    assert updated.status_code == 200
    stale = c.patch(path, json={"expectedRevision": first["revision"], "content": "stale version"})
    assert stale.status_code == 409
    assert c.get(path).json()["note"]["content"] == "new version"
    versions = c.get("/learn/api/notes/recovery", params={"noteId": first["id"]}).json()["versions"]
    assert len(versions) == 1 and versions[0]["note"]["content"] == "original"


def test_retrying_first_save_reuses_the_original_note_without_overwriting_edits():
    client = make_client()
    endpoint = "/learn/api/notes"
    request_id = "1" * 32
    original = {"requestId": request_id, "title": "断线时的标题", "content": "第一次提交"}
    first = client.post(endpoint, json=original).json()["note"]
    updated = client.patch(
        f"{endpoint}/{first['id']}", json={"expectedRevision": first["revision"], "content": "另一标签页已更新"}
    ).json()["note"]
    retry = client.post(endpoint, json={**original, "content": "重试不能覆盖已保存的新版本"})
    assert retry.status_code == 200
    assert retry.json()["note"] == updated
    assert client.get(endpoint).json()["total"] == 1

    other = make_client("idempotent-other")
    other_note = other.post(endpoint, json=original).json()["note"]
    assert other_note["id"] != first["id"]
    assert other.get(endpoint).json()["total"] == 1
    assert client.delete(f"{endpoint}/{first['id']}", params={"expectedRevision": updated["revision"]}).status_code == 200
    assert client.post(endpoint, json=original).status_code == 409
    assert client.get(endpoint).json()["total"] == 0


def test_fetching_the_next_note_page_rejects_a_changed_sort_order():
    client = make_client()
    path = "/learn/api/notes"
    for index in range(4):
        _mk_note(client, f"snapshot body {index}", title=f"snapshot {index}")
    page = client.get(path, params={"q": "snapshot", "limit": 2}).json()
    tail = client.get(path, params={"q": "snapshot", "limit": 2, "offset": page["nextOffset"], "snapshot": page.get("snapshot", "")}).json()
    target = tail["notes"][-1]
    assert client.patch(f"{path}/{target['id']}", json={"expectedRevision": target["revision"], "pinned": True}).status_code == 200
    stale = client.get(path, params={"q": "snapshot", "limit": 2, "offset": page["nextOffset"], "snapshot": page.get("snapshot", "")})
    assert stale.status_code == 409
    refreshed = client.get(path, params={"q": "snapshot", "limit": 4}).json()
    assert refreshed["notes"][0]["id"] == target["id"]
    assert len({item["id"] for item in refreshed["notes"]}) == 4


def test_note_search_treats_formula_and_percentage_punctuation_as_literal_text():
    client = make_client()
    literal = _mk_note(client, r"$x_1$ 的准确率是 100%", title="带公式的笔记")
    _mk_note(client, "$xa1$ 得分 1000", title="相似笔记")
    for query in ("x_1", "100%"):
        notes = client.get("/learn/api/notes", params={"q": query}).json()["notes"]
        assert [note["id"] for note in notes] == [literal["id"]]


def test_note_media_is_validated_and_requires_its_owner(isolated_env):
    owner = make_client()
    other = make_client("note-media-other")
    image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jZioAAAAASUVORK5CYII=")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        clip.writeframes(b"\0\0" * 128)
    for kind, name, mime, data in (
        ("image", "photo.png", "image/png", image),
        ("audio", "note.wav", "audio/wav", buffer.getvalue()),
    ):
        response = owner.post("/learn/api/notes/media", data={"kind": kind}, files={"file": (name, data, mime)})
        assert response.status_code == 200, response.text
        rel = response.json()["fileRel"]
        path = f"/learn/api/files/{rel}"
        read = owner.get(path)
        assert read.content == data and read.headers["Content-Type"] == mime
        assert read.headers["Cache-Control"] == "private, no-store"
        assert other.get(path).status_code == 403
        if kind == "audio":
            partial = owner.get(path, headers={"Range": "bytes=0-3"})
            assert partial.status_code == 206 and partial.content == b"RIFF"
    bad = owner.post("/learn/api/notes/media", data={"kind": "image"}, files={"file": ("fake.png", b"plain text", "image/png")})
    assert bad.status_code == 415


def test_note_rich_blocks_keep_their_native_data_and_private_comments():
    client = make_client()
    blocks = [
        {"t": "callout", "x": "经过验证", "comments": [{"text": "这条仅是评论", "created": 1234}]},
        {"t": "table", "x": "", "cells": [["A|B", "C"], ["1", "2"]], "header": False, "tableStyle": "striped"},
        {"t": "html", "x": "<strong>示范</strong>"},
        {"t": "image", "x": "图示", "fileRel": "test_owner/100.png", "width": 55},
    ]
    response = client.post("/learn/api/notes", json={"blocks": json.dumps(blocks)})
    assert response.status_code == 200, response.text
    note = response.json()["note"]
    assert json.loads(client.get(f"/learn/api/notes/{note['id']}").json()["note"]["blocks"]) == blocks
    assert note["content"].startswith("> [!NOTE]\n> 经过验证")
    assert r"A\|B" in note["content"] and "<strong>示范</strong>" in note["content"]
    assert "这条仅是评论" not in note["content"]
    comment_only = client.post("/learn/api/notes", json={"blocks": json.dumps([{"t": "p", "x": "", "comments": [{"text": "空块的评论"}]}])})
    assert comment_only.status_code == 200 and comment_only.json()["note"]["title"] == "未命名笔记"


def test_recycle_restore_keeps_native_blocks_and_enforces_owner():
    c = make_client()
    blocks = [{"t": "toggle", "x": "Topic", "lvl": 1, "open": False}, {"t": "p", "x": '<u>Important</u>'}]
    note = c.post("/learn/api/notes", json={"blocks": json.dumps(blocks)}).json()["note"]
    path = f"/learn/api/notes/{note['id']}"
    assert c.delete(path, params={"expectedRevision": note["revision"]}).status_code == 200
    assert c.get(path).status_code == 404
    version = c.get("/learn/api/notes/recovery").json()["versions"][0]
    other = make_client("recover-other")
    assert other.get("/learn/api/notes/recovery").json()["versions"] == []
    assert other.post(f"/learn/api/notes/recovery/{version['id']}/restore", json={"expectedRevision": 0}).status_code == 404
    restored = c.post(f"/learn/api/notes/recovery/{version['id']}/restore", json={"expectedRevision": 0})
    assert restored.status_code == 200
    assert json.loads(restored.json()["note"]["blocks"]) == blocks
    assert c.get("/learn/api/notes/recovery").json()["versions"] == []


def test_folder_delete_preserves_notes_for_recovery():
    c = make_client()
    ids = build_path(c, "library", "section", "book")
    note = _mk_note(c, "recover after deleting parent", book_id=ids["bookId"])
    assert c.delete(f"/learn/api/notes/folders/library/{ids['libraryId']}").status_code == 200
    version = c.get("/learn/api/notes/recovery").json()["versions"][0]
    restored = c.post(f"/learn/api/notes/recovery/{version['id']}/restore", json={"expectedRevision": 0})
    assert restored.status_code == 200
    assert restored.json()["note"]["content"] == note["content"]
    assert restored.json()["note"]["bookId"] != ids["bookId"]


def test_note_pages_expose_all_301_notes_without_duplicates():
    c = make_client()
    first = _mk_note(c, "match-me", title="match-me")
    for index in range(300):
        learn_store.create_note(owner_id(), book_id=first["bookId"], title=f"page-{index}", content="match-me")
    seen = []
    offset = 0
    while True:
        data = c.get("/learn/api/notes", params={"q": "match-me", "offset": offset}).json()
        assert data["total"] == 301
        seen.extend(n["id"] for n in data["notes"])
        if not data["hasMore"]: break
        assert data["nextOffset"] > offset
        offset = data["nextOffset"]
    assert len(seen) == len(set(seen)) == 301


def test_native_merge_keeps_fold_state_and_rich_text():
    c = make_client()
    blocks = [{"t": "toggle", "x": "Fold", "lvl": 1, "open": False}, {"t": "p", "x": '<span data-hl="red">text</span><u>line</u>'}]
    a = c.post("/learn/api/notes", json={"blocks": json.dumps(blocks)}).json()["note"]
    b = _mk_note(c, "other note")
    merged = c.post("/learn/api/notes/merge", json={"noteIds": [a["id"], b["id"]]}).json()["note"]
    got = json.loads(merged["blocks"])
    assert got[2:4] == blocks
    assert json.loads(c.get(f"/learn/api/notes/{a['id']}").json()["note"]["blocks"]) == blocks


def test_repeated_ai_truncation_never_returns_a_replacement(monkeypatch):
    c = make_client()
    monkeypatch.setattr(learn_ai, "call_llm", lambda *a, **kw: ("partial text", {"finish": "length"}))
    r = c.post("/learn/api/notes/polish", json={"content": "original complete long note"})
    assert r.status_code == 400
    assert "上限" in r.json()["detail"]


def test_polish_blocks_preserves_structure_and_protected_formats():
    c = make_client()
    blocks = [{"t": "toggle", "x": "Fold", "lvl": 2, "open": False}, {"t": "p", "x": '<u>important</u>'}, {"t": "p", "x": "rewrite this paragraph", "ind": 2}, {"t": "math", "x": "x=1"}]
    def mock(stage, payload):
        assert stage == "note_polish_blocks"
        return json.dumps({"items": [{"index": 2, "text": "This paragraph is clearer."}]})
    learn_ai.set_mock_handler(mock)
    r = c.post("/learn/api/notes/polish", json={"blocks": json.dumps(blocks)})
    assert r.status_code == 200, r.text
    got = r.json()["draft"]["blocks"]
    assert got[0] == blocks[0] and got[1] == blocks[1] and got[3] == blocks[3]
    assert got[2]["ind"] == 2 and got[2]["x"] == "This paragraph is clearer."
    assert c.get("/learn/api/notes").json()["total"] == 0


def test_polish_blocks_rejects_missing_blocks_without_touching_notes():
    c = make_client()
    blocks = [{"t": "p", "x": "first paragraph"}, {"t": "p", "x": "second paragraph"}]
    learn_ai.set_mock_handler(lambda *a: json.dumps({"items": [{"index": 0, "text": "first paragraph"}]}))
    r = c.post("/learn/api/notes/polish", json={"blocks": json.dumps(blocks)})
    assert r.status_code == 400
    assert c.get("/learn/api/notes").json()["total"] == 0


def test_http_mutations_require_revision_even_for_legacy_clients():
    c = make_client()
    note = _mk_note(c, "unchanged")
    path = f"/learn/api/notes/{note['id']}"
    assert c.patch(path, json={"content": "unguarded write"}).status_code == 428
    assert c.delete(path).status_code == 428
    assert c.get(path).json()["note"]["content"] == "unchanged"
