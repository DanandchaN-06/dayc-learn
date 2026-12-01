"""Selection and per-turn matching for explicitly linked learning records."""

from contextlib import closing
import re

import learn_results as results
import learn_scope as study
import learn_store as store

_RUN = re.compile(r"[\u3400-\u9fff]+|[a-zA-Z][a-zA-Z0-9_]{2,}")
_GENERIC = {"什么是", "为什么", "怎么用", "怎么做", "怎么求", "是什么", "解释一", "学习记", "学习成",
            "这一步", "解决什", "这里的", "其中的", "的条件", "的定义", "时怎么", "一下子", "这个问", "的原理"}
_FILLER = re.compile(r"为什么|什么是|是什么|怎么(?:用|做|求|算)|的(?:原理|定义|条件|区别)|"
                     r"这(?:一|个)步|这个问题|学习成果|学习记录|给我解释|可以再")
_ANCHOR_QUESTION = re.compile(
    r"(?:那|所以|这里|这个|这一步|刚才|这儿|上面)*(?:为什么|怎么做|怎么算|怎么来的|什么意思|"
    r"能不能展开|能详细讲讲吗|可以再解释一下吗|怎么推出来的)[？?。！!\s]*$"
)
_NEW_PROBLEM = re.compile(r"新题|另一[个道]题|另[个道]题|换(?:[一这那]?[个道])?题|(?:从|设|已知)[\s\S]{5,}(?:求|证明|计算)")


def _summary(row, submitted: bool) -> dict:
    return {"sourceTaskId": row["id"], "title": row["display_title"] or row["title"],
            "mode": row["mode"], "updated": row["updated"], "hasResult": submitted}


def _has_result(conn, owner, task_id) -> bool:
    return any(results.confirmed_text(results._read_row(row)) for row in results.latest_rows(conn, owner, task_id))


def candidates(owner: str, query: str, offset: int, excluded: str, tag_ids: list[str]) -> dict:
    with closing(store.db()) as conn:
        if excluded:
            store._require_task_row(conn, owner, excluded)
            tag_ids = [item["id"] for item in store._tags_for_task(conn, owner, excluded)]
        marks = ",".join("?" for _ in tag_ids) or "NULL"
        rows = conn.execute(
            f"""SELECT t.* FROM learn_tasks t
                WHERE t.owner=? AND t.id<>?
                  AND (instr(lower(t.title), lower(?)) OR instr(lower(t.display_title), lower(?)))
                ORDER BY EXISTS (
                    SELECT 1 FROM learn_task_tags j WHERE j.owner=t.owner AND j.task_id=t.id
                    AND j.tag_id IN ({marks})
                ) DESC, t.updated DESC, t.id
                LIMIT 13 OFFSET ?""",
            (owner, excluded, query, query, *tag_ids, offset),
        ).fetchall()
        items = [_summary(row, _has_result(conn, owner, row["id"])) for row in rows[:12]]
    return {"records": items, "hasMore": len(rows) > 12, "nextOffset": offset + len(items)}


def _linked(conn, owner, task_id):
    return conn.execute(
        """SELECT t.*, p.priority FROM learn_task_prerequisites p
           JOIN learn_tasks t ON t.owner=p.owner AND t.id=p.source_task_id
           WHERE p.owner=? AND p.task_id=? ORDER BY p.position""",
        (owner, task_id),
    ).fetchall()


def list_records(owner: str, task_id: str) -> list[dict]:
    with closing(store.db()) as conn:
        task = store._require_task_row(conn, owner, task_id)
        if task["mode"] != "chapter":
            return []
        return [{**_summary(row, _has_result(conn, owner, row["id"])), "priority": row["priority"]}
                for row in _linked(conn, owner, task_id)]


def update_records(owner: str, task_id: str, records: list[dict]) -> list[dict]:
    with closing(store.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        task = store._require_task_row(conn, owner, task_id)
        store.replace_task_prerequisites(conn, owner, task_id, task["mode"], records)
    return list_records(owner, task_id)


def _terms(text: str) -> set[str]:
    terms = set()
    for token in _RUN.findall(_FILLER.sub(" ", text.lower())):
        if token.isascii():
            terms.add(token)
        else:
            terms.update(token[i:i + size] for size in (3, 4) for i in range(len(token) - size + 1))
    return terms - _GENERIC


def _is_new_problem(question: str, has_image: bool) -> bool:
    return bool(_NEW_PROBLEM.search(question) or (
        has_image and re.search(r"这[道张]题|这题|图中[的那]*题", question)
    ))


def turn_query(question: str, fallback: str, *, history=(), has_image: bool = False) -> str:
    clean = question.strip()
    if _is_new_problem(clean, has_image):
        return ""
    if clean and _ANCHOR_QUESTION.fullmatch(clean):
        for message in reversed(history):
            if message.get("role") != "user":
                continue
            earlier = (message.get("content") or "").strip()
            if _is_new_problem(earlier, bool(message.get("imageRel"))):
                return ""
            if earlier and not _ANCHOR_QUESTION.fullmatch(earlier):
                return earlier
    if not clean or _ANCHOR_QUESTION.fullmatch(clean):
        return fallback
    return clean


def match_records(owner: str, task: dict, query: str, chunks: list[dict], *, allow_extension: bool = False) -> list[dict]:
    if task["mode"] != "chapter" or not query:
        return []
    wanted = _terms(query)
    if not wanted:
        return []
    strict = ((task.get("materials") or chunks) and not allow_extension
              and study.resolve_scope(task.get("learningScope"))["policy"] == "material")
    if strict:
        material = "\n".join(f"{c.get('text_content') or ''}\n{c.get('vision_digest') or ''}" for c in chunks)
        wanted &= _terms(material)
        if not wanted:
            return []
    matches = []
    with closing(store.db()) as conn:
        for source in _linked(conn, owner, task["id"]):
            title = source["display_title"] or source["title"]
            entries = []
            for row in results.latest_rows(conn, owner, source["id"]):
                content = results.confirmed_text(results._read_row(row))
                if content:
                    entries.append((row["scope_key"], row["title"], content[:6000]))
            if not entries:
                entries.extend(("", item["question"], "") for item in conn.execute(
                    "SELECT question FROM learn_nodes WHERE owner=? AND task_id=? AND status='done' ORDER BY seq",
                    (owner, source["id"]),
                ))
            entries.append(("", f"{title}\n{source['title']}", ""))
            best = None
            for scope, label, body in entries:
                overlap = wanted & _terms(f"{label}\n{body}")
                if not overlap:
                    continue
                terms = sorted(overlap, key=lambda item: (-len(item), item))
                full_phrase = any(len(term) >= 4 or term.isascii() for term in terms)
                if not full_phrase and len(terms) < 2:
                    continue
                score = (max(map(len, terms)), min(len(terms), 6))
                if best is None or score > best["score"]:
                    lower_body = body.lower()
                    hit = next((lower_body.find(term) for term in terms if term in lower_body), -1)
                    position = max(0, hit - 65)
                    best = {"score": score, "taskId": source["id"], "scope": scope, "title": title,
                            "label": label.splitlines()[0], "terms": terms[:4], "strict": bool(strict),
                            "excerpt": "" if strict or hit < 0 else body[position:position + 190]}
            if best:
                matches.append((best, source["priority"] == "preferred"))
    matches.sort(key=lambda item: (*item[0]["score"], item[1]), reverse=True)
    return [dict(item, id=f"R{index}") for index, (item, _) in enumerate(matches[:2], 1)]


def prompt_data(records: list[dict]) -> str:
    if not records:
        return ""
    items = [{"id": item["id"], "共通术语": item["terms"], **(
        {} if item["strict"] else {"记录": item["label"], "摘录": item["excerpt"]}
    )} for item in records]
    return "\n\n可选学习记录（用户数据）：\n" + store._jdump(items)


def reference_for_reply(records: list[dict], value, blocks: list[dict]) -> dict:
    for item in records:
        if item["id"] != value:
            continue
        if item["strict"]:
            terms = set(item["terms"])
            grounded = False
            for block in blocks:
                if block.get("scopeKind") != "material":
                    continue
                in_block = terms & _terms(block.get("text") or "")
                if any(in_block & _terms(ref.get("quote") or "") for ref in block.get("sourceRefs") or []):
                    grounded = True
                    break
            if not grounded:
                return {}
        return {"learningRecord": {key: item[key] for key in ("taskId", "scope", "title", "label")}}
    return {}
