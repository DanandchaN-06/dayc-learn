"""Account-scoped question banks, grading, progress, and Agent credentials."""
import hashlib
import json
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timedelta, timezone

HERE = Path(__file__).resolve().parent
DEMOS = {item["id"]: item for item in json.loads((HERE / "practice_demo.json").read_text(encoding="utf-8"))}
KINDS = ("single", "multiple", "boolean", "fill", "short")
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}", re.ASCII)
SCHEMA = """
CREATE TABLE IF NOT EXISTS exercise_groups (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, source_key TEXT NOT NULL,
 title TEXT NOT NULL, description TEXT NOT NULL, subject TEXT NOT NULL,
 archived INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL,
 UNIQUE(owner, source_key)
);
CREATE TABLE IF NOT EXISTS exercise_group_parent (
 group_id TEXT PRIMARY KEY REFERENCES exercise_groups(id),
 parent_id TEXT NOT NULL REFERENCES exercise_groups(id)
);
CREATE INDEX IF NOT EXISTS exercise_groups_by_parent ON exercise_group_parent(parent_id);
CREATE TABLE IF NOT EXISTS exercise_questions (
 seq INTEGER PRIMARY KEY, group_id TEXT NOT NULL REFERENCES exercise_groups(id),
 source_key TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(group_id, source_key)
);
CREATE TABLE IF NOT EXISTS exercise_lessons (
 group_id TEXT NOT NULL REFERENCES exercise_groups(id),
 source_key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(group_id, source_key)
);
CREATE TABLE IF NOT EXISTS exercise_attempts (
 seq INTEGER PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
 group_id TEXT NOT NULL, question_id TEXT NOT NULL, response TEXT NOT NULL,
 verdict TEXT NOT NULL, created INTEGER NOT NULL, UNIQUE(owner, request_id)
);
CREATE INDEX IF NOT EXISTS exercise_attempts_by_question
 ON exercise_attempts(owner, group_id, question_id, seq);
CREATE INDEX IF NOT EXISTS exercise_attempts_by_owner
 ON exercise_attempts(owner, seq);
CREATE TABLE IF NOT EXISTS exercise_tokens (
 owner TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS exercise_token_value (
 owner TEXT PRIMARY KEY REFERENCES exercise_tokens(owner) ON DELETE CASCADE,
 ciphertext BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS exercise_ai (
 owner TEXT PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
 ciphertext BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS exercise_ai_endpoint (
 owner TEXT PRIMARY KEY REFERENCES exercise_ai(owner) ON DELETE CASCADE,
 base_url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exercise_ai_quota (
 owner TEXT PRIMARY KEY, slot INTEGER NOT NULL, requests INTEGER NOT NULL
);
"""


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def string(value, name, max_chars, optional=False):
    if not isinstance(value, str) or len(value) > max_chars:
        raise Problem(f"{name}须为最多 {max_chars} 字的文本。")
    value = value.strip()
    if not optional and not value:
        raise Problem(f"{name}不能为空。")
    return value


def key(value, name="标识"):
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise Problem(f"{name}须为 1–80 位字母、数字或 . _ : -，以字母或数字开头。")
    return value


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def choice(value, n, exactly_one):
    if (not isinstance(value, list) or not value or len(value) > n
            or any(type(i) is not int or not 0 <= i < n for i in value)
            or len(value) != len(set(value)) or (exactly_one and len(value) != 1)):
        raise Problem("选项答案无效。")
    return sorted(value)


def validate_question(raw):
    if not isinstance(raw, dict):
        raise Problem("每道题须为一个对象。")
    qid = key(raw.get("key"), "题目标识")
    kind = raw.get("type")
    if kind not in KINDS:
        raise Problem(f"题目 {qid} 的题型无效。")
    prompt = string(raw.get("prompt"), "题干", 4000)
    explanation = string(raw.get("explanation", ""), "解析", 4000, optional=True)
    level = raw.get("level", "基础")
    if level not in ("基础", "进阶", "挑战"):
        raise Problem("难度须为基础、进阶或挑战。")
    answer = raw.get("answer")
    options = []
    blanks = 0
    if kind in ("single", "multiple"):
        options = raw.get("options")
        if not isinstance(options, list) or not 2 <= len(options) <= 8:
            raise Problem("选择题须有 2–8 个选项。")
        options = [string(option, "选项", 800) for option in options]
        if len({normalize(option) for option in options}) != len(options):
            raise Problem("选项不能重复。")
        answer = choice(answer, len(options), kind == "single")
    elif kind == "boolean":
        if type(answer) is not bool:
            raise Problem("判断题答案须为 true 或 false。")
        options = ["正确", "错误"]
        answer = [0 if answer else 1]
    elif kind == "fill":
        if not isinstance(answer, list) or not 1 <= len(answer) <= 8:
            raise Problem("填空题须有 1–8 个空。")
        blanks = len(answer)
        if re.findall(r"\{\{(\d+)\}\}", prompt) != [str(i) for i in range(1, blanks + 1)]:
            raise Problem("题干的 {{1}}、{{2}} 等填空标记须按顺序出现且与答案一一对应。")
        if any(not isinstance(variants, list) or not 1 <= len(variants) <= 10 for variants in answer):
            raise Problem("填空题每空须提供 1–10 个可接受答案。")
        answer = [[string(variant, "可接受答案", 200) for variant in variants] for variants in answer]
    else:
        answer = string(answer, "参考答案", 4000)
    question = dict(id=qid, kind=kind, prompt=prompt, explanation=explanation, level=level,
                    options=options, blanks=blanks, answer=answer)
    if "lessonId" in raw:
        question["lessonId"] = key(raw["lessonId"], "本题知识页标识")
    return question


def text_list(raw, label, maximum, length, minimum=0):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise Problem(f"{label}须包含 {minimum}–{maximum} 项。")
    return [string(item, label, length) for item in raw]


def lesson_table(raw):
    if not isinstance(raw, list) or len(raw) > 12:
        raise Problem("知识页表格最多 12 行。")
    rows = [text_list(row, "表格内容", 6, 240, 1) for row in raw]
    if rows and any(len(row) != len(rows[0]) for row in rows):
        raise Problem("知识页表格的每行列数须一致。")
    return rows


def lesson_diagram(raw):
    if not isinstance(raw, list) or len(raw) > 18:
        raise Problem("知识页树图最多 18 个结点。")
    nodes = []
    for i, item in enumerate(raw):
        if not isinstance(item, list) or len(item) != 4:
            raise Problem("树图结点须提供名称、横坐标、纵坐标和双亲索引。")
        name, x, y, parent = item
        if (type(x) is not int or type(y) is not int or not (0 <= x <= 100 and 0 <= y <= 100)
                or type(parent) is not int or (parent != -1 if i == 0 else not 0 <= parent < i)):
            raise Problem("树图坐标须为 0–100，双亲须出现在孩子之前。")
        nodes.append([string(name, "树图结点", 8), x, y, parent])
    return nodes


def validate_lesson(raw):
    if not isinstance(raw, dict):
        raise Problem("每个知识页须为一个对象。")
    prerequisites = text_list(raw.get("prerequisites", []), "前置页", 8, 80)
    return dict(
        id=key(raw.get("key"), "知识页标识"),
        title=string(raw.get("title"), "知识页标题", 110),
        overview=string(raw.get("overview"), "知识页正文", 1800),
        steps=text_list(raw.get("steps"), "解题步骤", 8, 350, 1),
        example=string(raw.get("example"), "独立例题", 1700),
        pitfall=string(raw.get("pitfall", ""), "易错点", 700, True),
        prerequisites=list(dict.fromkeys(key(item, "前置页标识") for item in prerequisites)),
        sources=text_list(raw.get("sources"), "来源", 8, 240, 1),
        table=lesson_table(raw.get("table", [])),
        diagram=lesson_diagram(raw.get("diagram", [])),
    )


def clean_submission(question, raw):
    kind = question["kind"]
    if kind in ("single", "multiple", "boolean"):
        return choice(raw, len(question["options"]), kind != "multiple")
    if kind == "fill":
        if not isinstance(raw, list) or len(raw) != question["blanks"]:
            raise Problem("请填写所有空。")
        return [string(value, "填空答案", 200) for value in raw]
    return string(raw, "作答内容", 4000)


def feedback(question, response):
    expected = question["answer"]
    kind = question["kind"]
    verdict = "review"
    if kind in ("single", "multiple", "boolean"):
        verdict = "correct" if expected == response else "incorrect"
        options = question["options"]
        expected = "、".join(options[i] for i in expected)
        response = "、".join(options[i] for i in response)
    elif kind == "fill":
        correct = all(normalize(value) in {normalize(variant) for variant in variants}
                      for value, variants in zip(response, expected))
        verdict = "correct" if correct else "incorrect"
        expected = "；".join(f"第 {i} 空：{' / '.join(variants)}" for i, variants in enumerate(expected, 1))
        response = "；".join(f"第 {i} 空：{value}" for i, value in enumerate(response, 1))
    return dict(verdict=verdict, expected=expected, response=response, explanation=question["explanation"])


def public_question(question):
    return {k: question[k] for k in ("id", "kind", "prompt", "options", "blanks", "level", "lessonId") if k in question}


def token_hash(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class Store:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def writing(self, current=None):
        if current is not None:
            yield current
            return
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def create(self, owner, raw, connection=None):
        source = key(raw.get("key"), "题组标识")
        title = string(raw.get("title"), "题组名称", 100)
        description = string(raw.get("description", ""), "简介", 500, True)
        subject = string(raw.get("subject", ""), "分类", 40, True)
        parent_id = key(raw["parentId"], "父题组 ID") if raw.get("parentId") is not None else None
        with self.writing(connection) as conn:
            if parent_id:
                parent = self.group(conn, owner, parent_id)
                if parent["demo"] or parent["archived"]:
                    raise Problem("请选择未归档的个人父题组。", 409)
            result = conn.execute(
                """INSERT INTO exercise_groups(id, owner, source_key, title, description, subject, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(owner, source_key) DO NOTHING""",
                ("g-" + uuid.uuid4().hex, owner, source, title, description, subject, int(time.time())),
            )
            row = conn.execute("SELECT * FROM exercise_groups WHERE owner=? AND source_key=?",
                               (owner, source)).fetchone()
            if (row["title"], row["description"], row["subject"]) != (title, description, subject):
                raise Problem("题组标识已存在且资料不同，请先列出题组获取 ID 后更新，或换一个标识。", 409)
            if result.rowcount and parent_id:
                conn.execute("INSERT INTO exercise_group_parent(group_id, parent_id) VALUES (?, ?)",
                             (row["id"], parent_id))
            elif not result.rowcount:
                relationship = conn.execute("SELECT parent_id FROM exercise_group_parent WHERE group_id=?",
                                            (row["id"],)).fetchone()
                if parent_id != (relationship[0] if relationship else None):
                    raise Problem("此题组标识已归属于其他位置。", 409)
            return dict(id=row["id"], created=bool(result.rowcount))

    def group(self, conn, owner, group_id):
        if group_id in DEMOS:
            return {k: v for k, v in DEMOS[group_id].items() if k != "questions"}
        row = conn.execute(
            """SELECT g.*, relation.parent_id FROM exercise_groups g
               LEFT JOIN exercise_group_parent relation ON relation.group_id=g.id
               WHERE g.id=? AND g.owner=?""", (group_id, owner),
        ).fetchone()
        if row is None:
            raise Problem("找不到题组。", 404)
        return self.group_data(row)

    @staticmethod
    def group_data(row):
        return dict(id=row["id"], title=row["title"], description=row["description"], subject=row["subject"],
                    archived=bool(row["archived"]), demo=False, theme="blue", key=row["source_key"],
                    parentId=row["parent_id"])

    def groups(self, owner, include_archived=False, include_demo=True, parent_id=None):
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT g.*, relation.parent_id,
                     (SELECT COUNT(*) FROM exercise_questions q WHERE q.group_id=g.id) AS total,
                     (SELECT COUNT(*) FROM exercise_group_parent child
                      JOIN exercise_groups sub ON sub.id=child.group_id
                      WHERE child.parent_id=g.id AND sub.archived=0) AS children
                   FROM exercise_groups g LEFT JOIN exercise_group_parent relation ON relation.group_id=g.id
                   WHERE g.owner=? AND (g.archived=0 OR ?) AND (? IS NULL OR relation.parent_id=?)
                   ORDER BY g.created DESC, g.id""", (owner, include_archived, parent_id, parent_id),
            ).fetchall()
            progress = dict(conn.execute(
                """SELECT group_id, COUNT(DISTINCT question_id) FROM exercise_attempts
                   WHERE owner=? GROUP BY group_id""", (owner,),
            ).fetchall())
        result = [dict(self.group_data(row), total=row["total"], children=row["children"],
                       answered=progress.get(row["id"], 0))
                  for row in rows]
        if include_demo:
            result.extend(dict((k, v) for k, v in item.items() if k != "questions") |
                          dict(total=len(item["questions"]), answered=progress.get(item["id"], 0))
                          for item in DEMOS.values())
        return result

    def change(self, owner, group_id, raw):
        fields = {}
        for name, label, limit in (("title", "题组名称", 100), ("description", "简介", 500),
                                   ("subject", "分类", 40)):
            if name in raw:
                fields[name] = string(raw[name], label, limit, name != "title")
        if "archived" in raw:
            if type(raw["archived"]) is not bool:
                raise Problem("archived 须为 true 或 false。")
            fields["archived"] = raw["archived"]
        if not fields:
            raise Problem("没有可更新的字段。")
        with self.connect() as conn:
            result = conn.execute(
                "UPDATE exercise_groups SET " + ", ".join(f"{name}=?" for name in fields) +
                " WHERE id=? AND owner=?", (*fields.values(), group_id, owner),
            )
            if not result.rowcount:
                raise Problem("找不到可管理的题组。", 404)
            return self.group(conn, owner, group_id)

    def add(self, owner, group_id, items, lesson_items=None, connection=None):
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            raise Problem("每批须有 1–50 道题。")
        questions = [validate_question(item) for item in items]
        ids = [question["id"] for question in questions]
        if len(set(ids)) != len(ids):
            raise Problem("同一批次的题目标识不能重复。")
        if lesson_items is None:
            lesson_items = []
        if not isinstance(lesson_items, list) or len(lesson_items) > 60:
            raise Problem("每批最多附 60 个知识页。")
        lessons = [validate_lesson(item) for item in lesson_items]
        pages = {lesson["id"]: lesson for lesson in lessons}
        if len(pages) != len(lessons):
            raise Problem("同一批次的知识页标识不能重复。")
        with self.writing(connection) as conn:
            group = self.group(conn, owner, group_id)
            if group["demo"] or group["archived"]:
                raise Problem("请选择未归档的个人题组。", 409)
            if pages or any("lessonId" in question for question in questions):
                self.add_lessons(conn, group_id, pages, questions)
            added = 0
            for question in questions:
                payload = dump(question)
                result = conn.execute(
                    """INSERT INTO exercise_questions(group_id, source_key, payload) VALUES (?, ?, ?)
                       ON CONFLICT(group_id, source_key) DO NOTHING""",
                    (group_id, question["id"], payload),
                )
                if result.rowcount:
                    added += 1
                    continue
                previous = conn.execute(
                    "SELECT payload FROM exercise_questions WHERE group_id=? AND source_key=?",
                    (group_id, question["id"]),
                ).fetchone()[0]
                if previous != payload:
                    raise Problem(f"题目标识 {question['id']} 已存在且内容不同，本批未写入。", 409)
            return dict(added=added, unchanged=len(questions) - added)

    def add_lessons(self, conn, group_id, pages, questions):
        existing = dict(conn.execute("SELECT source_key, payload FROM exercise_lessons WHERE group_id=?",
                                     (group_id,)).fetchall())
        for lesson_id, page in pages.items():
            if lesson_id in existing and existing[lesson_id] != dump(page):
                raise Problem(f"知识页 {lesson_id} 已存在且内容不同，本批未写入。", 409)
        ready = set(existing)
        pending = set(pages) - ready
        while pending:
            resolved = {item for item in pending if set(pages[item]["prerequisites"]) <= ready}
            if not resolved:
                raise Problem("前置知识页缺失或存在循环引用。", 409)
            ready.update(resolved)
            pending.difference_update(resolved)
        for question in questions:
            if "lessonId" in question and question["lessonId"] not in ready:
                raise Problem(f"题目 {question['id']} 引用了不存在的知识页。", 409)
        conn.executemany("INSERT INTO exercise_lessons(group_id, source_key, payload) VALUES (?, ?, ?)",
                         [(group_id, item, dump(page)) for item, page in pages.items() if item not in existing])

    @staticmethod
    def find_lesson(conn, group_id, lesson_id):
        row = conn.execute("SELECT payload FROM exercise_lessons WHERE group_id=? AND source_key=?",
                           (group_id, lesson_id)).fetchone()
        return json.loads(row[0]) if row else None

    def lesson(self, owner, group_id, lesson_id, question_id=None):
        with self.connect() as conn:
            group = self.group(conn, owner, group_id)
            page = self.find_lesson(conn, group_id, lesson_id)
            if page is None:
                raise Problem("找不到知识页。", 404)
            question = self.find_question(conn, group_id, question_id) if question_id else None
            prerequisites = [self.find_lesson(conn, group_id, item) for item in page["prerequisites"]]
        return dict(group=group, page=page, prerequisites=prerequisites,
                    question=public_question(question) if question else None)

    @staticmethod
    def find_question(conn, group_id, question_id):
        if group_id in DEMOS:
            return next((q for q in DEMOS[group_id]["questions"] if q["id"] == question_id), None)
        row = conn.execute("SELECT payload FROM exercise_questions WHERE group_id=? AND source_key=?",
                           (group_id, question_id)).fetchone()
        return json.loads(row[0]) if row else None

    def practice(self, owner, group_id):
        with self.connect() as conn:
            group = self.group(conn, owner, group_id)
            if group_id in DEMOS:
                questions = DEMOS[group_id]["questions"]
            else:
                questions = [json.loads(row[0]) for row in conn.execute(
                    "SELECT payload FROM exercise_questions WHERE group_id=? ORDER BY seq", (group_id,))]
            completed = [row[0] for row in conn.execute(
                "SELECT DISTINCT question_id FROM exercise_attempts WHERE owner=? AND group_id=?",
                (owner, group_id),
            )]
        children = self.groups(owner, include_demo=False, parent_id=group_id) if not group["demo"] else []
        return dict(group=group, questions=[public_question(q) for q in questions], completed=completed,
                    children=children)

    def submit(self, owner, group_id, question_id, raw, request_id):
        key(request_id, "提交标识")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            group = self.group(conn, owner, group_id)
            question = self.find_question(conn, group_id, question_id)
            if question is None:
                raise Problem("找不到题目。", 404)
            response = clean_submission(question, raw)
            result = feedback(question, response)
            payload = dump(response)
            previous = conn.execute(
                "SELECT group_id, question_id, response FROM exercise_attempts WHERE owner=? AND request_id=?",
                (owner, request_id),
            ).fetchone()
            if previous:
                if tuple(previous) != (group_id, question_id, payload):
                    raise Problem("提交标识已被其他作答使用。", 409)
                return result
            if group["archived"]:
                raise Problem("该题组已归档。", 409)
            conn.execute(
                """INSERT INTO exercise_attempts(owner, request_id, group_id, question_id, response, verdict, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (owner, request_id, group_id, question_id, payload, result["verdict"], int(time.time())),
            )
        return result

    def history(self, owner, before=None, limit=30, verdict=None):
        params = [owner]
        filters = "owner=?"
        if before is not None:
            filters += " AND seq<?"
            params.append(before)
        if verdict:
            filters += " AND verdict=?"
            params.append(verdict)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM exercise_attempts WHERE " + filters + " ORDER BY seq DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
            result = []
            for row in rows[:limit]:
                group = self.group(conn, owner, row["group_id"])
                question = self.find_question(conn, group["id"], row["question_id"])
                result.append(dict(id=row["seq"], groupId=group["id"], questionId=question["id"],
                                   title=group["title"], prompt=question["prompt"], kind=question["kind"],
                                   time=row["created"], feedback=feedback(question, json.loads(row["response"]))))
            return dict(items=result, next=rows[limit - 1]["seq"] if len(rows) > limit else None)

    def stats(self, owner):
        china = timezone(timedelta(hours=8))
        today = datetime.now(china).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS answered, COUNT(CASE WHEN verdict='correct' THEN 1 END) AS correct,
                   COUNT(CASE WHEN verdict!='review' THEN 1 END) AS graded,
                   COUNT(CASE WHEN created >= ? THEN 1 END) AS today
                   FROM exercise_attempts WHERE owner=?""", (int(today.timestamp()), owner),
            ).fetchone()
        return dict(row)

    def issue_token(self, owner, cipher):
        token = "wpr_" + secrets.token_urlsafe(32)
        created = int(time.time())
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO exercise_tokens VALUES (?, ?, ?) ON CONFLICT(owner) DO UPDATE
                   SET digest=excluded.digest, created=excluded.created""", (owner, token_hash(token), created),
            )
            conn.execute(
                """INSERT INTO exercise_token_value(owner, ciphertext) VALUES (?, ?)
                   ON CONFLICT(owner) DO UPDATE SET ciphertext=excluded.ciphertext""",
                (owner, cipher.encrypt(token.encode("ascii"))),
            )
        return {"token": token, "created": created}

    def revoke_token(self, owner):
        with self.connect() as conn:
            conn.execute("DELETE FROM exercise_tokens WHERE owner=?", (owner,))

    def token_status(self, owner):
        with self.connect() as conn:
            row = conn.execute("SELECT created FROM exercise_tokens WHERE owner=?", (owner,)).fetchone()
        return row[0] if row else None

    def stored_token(self, owner):
        with self.connect() as conn:
            return conn.execute(
                """SELECT t.created, t.digest, v.ciphertext FROM exercise_tokens AS t
                   LEFT JOIN exercise_token_value AS v ON t.owner=v.owner WHERE t.owner=?""",
                (owner,),
            ).fetchone()

    def token_owner(self, token):
        if not re.fullmatch(r"wpr_[A-Za-z0-9_-]{43}", token):
            return None
        with self.connect() as conn:
            row = conn.execute("SELECT owner FROM exercise_tokens WHERE digest=?", (token_hash(token),)).fetchone()
        return row[0] if row else None

    def ai_settings(self, owner):
        with self.connect() as conn:
            return conn.execute(
                """SELECT a.provider, a.model, a.ciphertext, COALESCE(e.base_url, '') AS base_url
                   FROM exercise_ai AS a LEFT JOIN exercise_ai_endpoint AS e
                   ON a.owner=e.owner AND a.provider='custom' WHERE a.owner=?""",
                (owner,),
            ).fetchone()

    def set_ai(self, owner, provider, model, base_url, ciphertext):
        with self.connect() as conn:
            if ciphertext is None:
                result = conn.execute(
                    """UPDATE exercise_ai SET model=? WHERE owner=? AND provider=?
                       AND (? != 'custom' OR EXISTS (
                           SELECT 1 FROM exercise_ai_endpoint WHERE owner=? AND base_url=?
                       ))""",
                    (model, owner, provider, provider, owner, base_url),
                )
                if not result.rowcount:
                    raise Problem("首次设置或更改服务商、API 地址时，请输入对应的 API Key。")
                return
            conn.execute(
                """INSERT INTO exercise_ai(owner, provider, model, ciphertext) VALUES (?, ?, ?, ?)
                   ON CONFLICT(owner) DO UPDATE
                   SET provider=excluded.provider, model=excluded.model, ciphertext=excluded.ciphertext""",
                (owner, provider, model, ciphertext),
            )
            if base_url:
                conn.execute(
                    """INSERT INTO exercise_ai_endpoint(owner, base_url) VALUES (?, ?)
                       ON CONFLICT(owner) DO UPDATE SET base_url=excluded.base_url""",
                    (owner, base_url),
                )
            else:
                conn.execute("DELETE FROM exercise_ai_endpoint WHERE owner=?", (owner,))

    def delete_ai(self, owner):
        with self.connect() as conn:
            conn.execute("DELETE FROM exercise_ai WHERE owner=?", (owner,))

    def ai_context(self, owner, group_id, question_id):
        with self.connect() as conn:
            group = self.group(conn, owner, group_id)
            question = self.find_question(conn, group_id, question_id)
            if not question:
                raise Problem("找不到题目。", 404)
            row = conn.execute(
                """SELECT response FROM exercise_attempts WHERE owner=? AND group_id=? AND question_id=?
                   ORDER BY seq DESC LIMIT 1""", (owner, group_id, question_id),
            ).fetchone()
        data = {"题组": group["title"], "题目": public_question(question)}
        if row:
            data["已提交作答、参考答案和解析"] = feedback(question, json.loads(row["response"]))
        return data, row is not None

    def consume_ai_quota(self, owner):
        slot = int(time.time()) // 60
        with self.connect() as conn:
            result = conn.execute(
                """INSERT INTO exercise_ai_quota VALUES (?, ?, 1) ON CONFLICT(owner) DO UPDATE
                   SET slot=excluded.slot, requests=CASE WHEN slot=excluded.slot THEN requests+1 ELSE 1 END
                   WHERE slot!=excluded.slot OR requests<10""", (owner, slot),
            )
            if not result.rowcount:
                raise Problem("提问太频繁，请稍后重试。", 429)
