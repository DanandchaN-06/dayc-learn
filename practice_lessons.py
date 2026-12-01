"""Render validated lesson data as HTML and build the matching AI context."""
import re
from html import escape
from urllib.parse import quote, urlencode


LIST_ITEM = re.compile(r"^(•|[-*]|\d{1,2}[.)、])\s+(.+)$")


def url(group_id, lesson_id, question_id=None, embedded=False):
    path = f"/practice/learn/{quote(group_id, safe='')}/{quote(lesson_id, safe='')}"
    params = {}
    if question_id:
        params["question"] = question_id
    if embedded:
        params["embed"] = 1
    return path + ("?" + urlencode(params) if params else "")


def split_section(text, introduction, following):
    text = text.removeprefix(f"【{introduction}】")
    parts = re.split(rf"\r?\n[ \t]*【{following}】", text, maxsplit=1)
    return parts[0].strip(), parts[1].strip() if len(parts) == 2 else ""


def inline(text):
    parts = re.split(r"(`[^`]+`)", text)
    return "".join(escape(part) if index % 2 == 0 else f"<code>{escape(part[1:-1])}</code>"
                   for index, part in enumerate(parts))


def prose(text):
    """Render paragraphs and source list markers in the stored plain text."""
    blocks = []
    tag = None
    for line in text.splitlines():
        line = line.strip()
        item = LIST_ITEM.fullmatch(line)
        next_tag = ("ol" if item[1][0].isdigit() else "ul") if item else ("p" if line else None)
        if tag != next_tag:
            if tag:
                blocks.append(f"</{tag}>")
            if next_tag:
                blocks.append(f"<{next_tag}>")
        elif tag == "p":
            blocks.append("<br>")
        tag = next_tag
        if item:
            blocks.append(f"<li>{inline(item[2])}</li>")
        elif line:
            blocks.append(inline(line))
    if tag:
        blocks.append(f"</{tag}>")
    return "".join(blocks)


def render_diagram(nodes):
    if not nodes:
        return ""
    positions = [(round(50 + x * 5.4), round(34 + y * 1.95)) for _, x, y, _ in nodes]
    edges, points, description = [], [], []
    for index, (label, _, _, parent) in enumerate(nodes):
        x, y = positions[index]
        if parent >= 0:
            px, py = positions[parent]
            edges.append(f'<line x1="{px}" y1="{py}" x2="{x}" y2="{y}"/>')
            description.append(f"{nodes[parent][0]}连接{label}")
        points.append(f'<circle cx="{x}" cy="{y}" r="20"/>'
                      f'<text x="{x}" y="{y}" dy=".35em">{escape(label)}</text>')
    x_min = min(x for x, _ in positions) - 38
    x_max = max(x for x, _ in positions) + 38
    y_min = min(y for _, y in positions) - 29
    y_max = max(y for _, y in positions) + 29
    viewbox = f"{x_min} {y_min} {x_max - x_min} {y_max - y_min}"
    return (f'<figure class="lesson-figure"><svg viewBox="{viewbox}" '
            'role="img" aria-labelledby="figure-title figure-description"><title id="figure-title">例题中的树</title>'
            f'<desc id="figure-description">{escape("；".join(description) or nodes[0][0])}</desc>'
            + "".join(edges) + "".join(points) + '</svg><figcaption>例题中的树</figcaption></figure>')


def render_table(rows):
    if not rows:
        return ""
    header = "".join(f'<th scope="col">{inline(cell)}</th>' for cell in rows[0])
    content = "".join("<tr>" + "".join(f"<td>{inline(cell)}</td>" for cell in row) + "</tr>" for row in rows[1:])
    return (f'<div class="lesson-table" tabindex="0" role="region" aria-label="例题表格">'
            f'<table><thead><tr>{header}</tr></thead><tbody>{content}</tbody></table></div>')


def render_example(text, diagram, table):
    if not diagram:
        return f'<div class="lesson-prose">{prose(text)}</div>{table}'
    first_line, _, rest = text.partition("\n")
    lead, working = ("", text) if LIST_ITEM.fullmatch(first_line) else (first_line, rest)
    introduction = f'<div class="lesson-prose lesson-example-intro">{prose(lead)}</div>' if lead else ""
    explanation = f'<div class="lesson-prose lesson-example-working">{prose(working)}</div>' if working.strip() else ""
    return f'<div class="lesson-example-panel">{introduction}{diagram}{explanation}</div>{table}'


def render(data, embedded=False):
    group, page, question = data["group"], data["page"], data["question"]
    group_id = group["id"]
    question_id = question["id"] if question else None
    back = "/practice/?" + urlencode({"group": group_id, **({"question": question_id} if question_id else {})})
    title = escape(page["title"])
    lead, concept = split_section(page["overview"], "导读", "讲解")
    example, takeaway = split_section(page["example"], "例题精讲", "本节总结")
    example_content = render_example(example, render_diagram(page["diagram"]), render_table(page["table"]))
    steps = "".join(f"<li>{inline(step)}</li>" for step in page["steps"])
    sources = "".join(f"<li>{escape(source)}</li>" for source in page["sources"])
    prerequisites = "".join(
        f'<li><a href="{escape(url(group_id, item["id"], question_id, embedded))}">'
        f'{escape(item["title"])}<span aria-hidden="true">↗</span></a></li>'
        for item in data["prerequisites"]
    )
    back_label = "返回做题" if question_id else "返回题组"
    previous = (f'<a class="text-link lesson-back" href="{escape(back)}">← {back_label}</a>' if not embedded else "")
    focus_link = ""
    if question and question.get("lessonId") and question["lessonId"] != page["id"]:
        focus_link = (f'<a class="text-link lesson-back" '
                      f'href="{escape(url(group_id, question["lessonId"], question_id, embedded))}">'
                      "← 返回本题讲解</a>")
    sections = [("example", "先看例子", example_content)]
    if concept:
        sections.append(("concept", "理解原理", f'<div class="lesson-prose">{prose(concept)}</div>'))
    if steps:
        sections.append(("steps", "解题步骤", f'<ol class="lesson-steps-list">{steps}</ol>'))
    if takeaway:
        sections.append(("takeaway", "记住这点", f'<div class="lesson-prose">{prose(takeaway)}</div>'))
    if page["pitfall"]:
        sections.append(("pitfall", "易错点", f'<div class="lesson-prose">{prose(page["pitfall"])}</div>'))
    outline = "".join(f'<li><a href="#lesson-{key}">{label}</a></li>' for key, label, _ in sections)
    content = "".join(
        f'<section class="lesson-section lesson-{key}" id="lesson-{key}" tabindex="-1" '
        f'aria-labelledby="lesson-{key}-title"><h2 id="lesson-{key}-title">{label}</h2>{body}</section>'
        for key, label, body in sections
    )
    prereq = (f'<nav class="lesson-prereq" aria-labelledby="prereq-title">'
              f'<h2 id="prereq-title">前置知识</h2><ul>{prerequisites}</ul></nav>' if prerequisites else "")
    references = (f'<details class="lesson-sources"><summary>资料来源</summary><ul>{sources}</ul></details>'
                  if sources else "")
    deep_learn_url = "/learn/from-practice?" + urlencode({
        "group": group_id,
        "lesson": page["id"],
        **({"question": question_id} if question_id else {}),
    })
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · 练习簿</title><link rel="stylesheet" href="/practice/assets/style.css">
<link rel="stylesheet" href="/practice/assets/lesson.css">
<script src="/practice/assets/lesson.js" type="module"></script></head>
<body class="lesson-page"><main class="lesson-reading" data-group="{escape(group_id)}"
data-lesson="{escape(page["id"])}" data-question="{escape(question_id or '')}">
<div class="lesson-toolbar"><div class="lesson-path"><span>{escape(group["title"])}</span>{focus_link}{previous}</div>
<div class="question-tools"><a class="btn" href="{escape(deep_learn_url)}" target="_top">去精通深入</a><button type="button" class="btn primary" id="lesson-ai" aria-label="就本页内容问 AI">问 AI</button></div></div>
<header class="lesson-header"><h1>{title}</h1><div class="lesson-lead lesson-prose">{prose(lead)}</div></header>
<div class="lesson-layout">
<aside class="lesson-guide"><nav class="lesson-index" aria-labelledby="outline-title">
<h2 id="outline-title">本页内容</h2><ul>{outline}</ul></nav>{prereq}</aside>
<article class="lesson-article" aria-label="知识讲解">{content}{references}</article></div>
</main></body></html>"""


def ai_context(data):
    page = data["page"]
    context = {"知识页": {
        "标题": page["title"], "概念": page["overview"], "步骤": page["steps"],
        "例子": page["example"], "易错点": page["pitfall"], "图": page["diagram"], "表": page["table"],
    }}
    if data["question"]:
        context["关联题目"] = data["question"]
    return context
