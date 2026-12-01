/* 网页笔记块编辑器
 *
 * 为什么不再用「一个大 textarea + 预览 tab」：
 *   · 写公式要先在心里编译一遍，写完还得切 tab 才知道对不对——学习笔记里公式密度很高，这个来回最伤；
 *   · 想加粗一句话得先记住 `**` 该放哪，注意力从「我在记什么」被拽到「语法怎么写」；
 *   · 整篇一起排版，AI 顺手就把没选中的段落也改了，而用户往往只想理顺刚写乱的那三行。
 *
 * 所以：一块一行（块 = 段落/标题/列表项/引用/代码/公式…），每块自己就是一个 contenteditable，
 * 边打边渲染。块结构是权威数据（存后端 blocks 列），Markdown 只是派生出来的视图，给搜索、摘要和 AI 用。
 *
 * 几个刻意的取舍：
 *   · 行内格式（加粗/斜体/下划线/删除线/标色/行内代码）全部自己包 DOM，不用 execCommand。
 *     原因不是「它已废弃」——所有浏览器都还在用——而是 **Chrome 在 input/keydown 的处理中途
 *     会把编辑命令当成 no-op**：返回 true，DOM 一点没变。行内即时编译正好发生在 input 里，
 *     用 execCommand 就会表现为「打完 `**粗**` 没变粗，字还少了两个」。
 *     自己包节点不依赖浏览器的编辑流水线，任何时机都可靠。
 *   · 公式/行内代码/强调在**闭合标记打出来的那一刻**就地编译。此时光标在标记之后，
 *     替换掉标记文本不会动到光标，不需要回填位置这种容易出错的活。
 *   · 块内文字以 DOM 为准，每次 input 同步回 `x`；只有换块类型、拆分、排版这类
 *     「结构变了」的操作才重绘那一块。重绘必然丢光标，所以能不动就不动。
 *   · 浮条（选中文字弹出的格式条）改完格式也必须同步回 `x`——它不在 input 流程里，
 *     漏了这一步，一次重绘就把刚加的粗体抹掉。
 */
(function () {
  "use strict";

  const { esc, renderTex, normalizeTexExpr, polishMathText, toast, uploadForm,
    noteMediaBase = "attachments/" } = window.LearnCore;

  const LIST_TYPES = new Set(["bullet", "num", "todo", "toggleItem"]);
  const HEADING_TYPES = new Set(["h1", "h2", "h3"]);
  const isFold = (block) => block.t === "toggle" || block.t === "toggleItem";
  const HL_COLORS = ["red", "orange", "yellow", "green", "blue", "purple", "gray"];
  const HL_LABEL = { red: "红", orange: "橙", yellow: "黄", green: "绿", blue: "蓝", purple: "紫", gray: "灰" };
  const LANG_CHOICES = ["", "python", "javascript", "java", "c", "cpp", "go", "rust", "sql", "bash", "json", "html", "css"];
  const INLINE_MARKERS = { strong: "**", em: "*", s: "~~" };
  const MEDIA_PATH = /^[A-Za-z0-9_-]{1,64}\/[A-Za-z0-9_.-]{1,96}$/;
  const TABLE_ROWS = 40, TABLE_COLUMNS = 10;
  const TABLE_STYLES = ["grid", "striped", "minimal"];
  const AUDIO_LIMIT = 16 * 1024 * 1024;

  let uidSeq = 0;
  function nid() {
    uidSeq += 1;
    return "b" + uidSeq.toString(36) + Math.random().toString(36).slice(2, 6);
  }

  function tableCells(value) {
    const rows = Array.isArray(value) ? value.filter(Array.isArray).slice(0, TABLE_ROWS) : [];
    const width = Math.min(TABLE_COLUMNS, Math.max(1, ...rows.map((row) => row.length)));
    return rows.length ? rows.map((row) => Array.from({ length: width }, (_, i) =>
      String(row[i] ?? "").replace(/[\r\n]/g, " ").slice(0, 500))) : [["", ""], ["", ""]];
  }

  function cleanComments(value) {
    if (!Array.isArray(value)) return [];
    return value.filter((item) => typeof item?.text === "string" && item.text.trim())
      .map(({ text, created }) => ({ text: text.slice(0, 2000), created: Number(created) || 0 }));
  }

  const localMedia = Boolean(window.NotesStorage);

  function mediaUrl(path) {
    return typeof path === "string" && MEDIA_PATH.test(path) ? noteMediaBase + path : "";
  }

  function imageWidth(value) {
    return Math.max(20, Math.min(100, Math.round(Number(value) || 100)));
  }

  function htmlPreviewDocument(source) {
    const template = document.createElement("template");
    template.innerHTML = source;
    const root = template.content;
    root.querySelectorAll("script, iframe, frame, object, embed, link, meta, base, form, template, audio, video, foreignObject")
      .forEach((element) => element.remove());
    for (const element of root.querySelectorAll("*")) {
      for (const attr of [...element.attributes]) {
        if (/^on/i.test(attr.name) || /^(?:href|xlink:href|srcset|srcdoc|poster|background|ping|action|formaction)$/i.test(attr.name)) {
          element.removeAttribute(attr.name);
        }
        if (attr.name === "src" && !(element.tagName === "IMG" && /^data:image\/(?:png|jpeg|webp|gif);base64,/i.test(attr.value))) {
          element.removeAttribute(attr.name);
        }
      }
    }
    return `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">
      <style>html{color-scheme:light dark}body{margin:12px;font:15px/1.5 system-ui;overflow-wrap:anywhere}img{max-width:100%}</style>${template.innerHTML}`;
  }

  // ---------------------------------------------------------------- 行内

  // 行内 $...$ 很容易误伤（「花了 $5 到 $10」），先判断一下像不像公式。
  // 判据必须与 learn-core 的 formatInline 完全一致：同一句话在笔记里和在讲解里
  // 长得不一样，是最容易被当成「编辑器坏了」的那种 bug。
  function looksLikeMath(expr) {
    const t = String(expr == null ? "" : expr).trim();
    if (!t) return false;
    if (/^\d+(?:[.,]\d+)?\s+[\u4e00-\u9fa5]/.test(t)) return false;
    if (/\\[A-Za-z]+/.test(t)) return true;
    if (/[\^_{}=<>+\-*/±×÷≤≥≠≈∑∏∫√∞∂|\[\]!%∼∝∈∉⊂⊆∪∩⊕⊗∵∴]/.test(t)) return true;
    if (/[\u4e00-\u9fa5]/.test(t)) return false;
    return /^[A-Za-z0-9α-ωΑ-Ω\s.,':;()\[\]|/\\+-]+$/.test(t);
  }

  function mathChip(tex) {
    const src = String(tex == null ? "" : tex).trim();
    const html = renderTex(src, false, "html", { showError: true }) || `<span class="ne-math-error">公式有误</span>`;
    // data-tex 存原始 TeX：KaTeX 的 DOM 里没有可靠的原文，点开编辑时只能靠它还原
    return `<span class="ne-chip" data-tex="${esc(src)}" contenteditable="false">${html}</span>`;
  }

  function mathSource(tex) {
    return looksLikeMath(tex) ? `$${tex}$` : `\\(${tex}\\)`;
  }

  function inlineToHtml(src) {
    const bucket = [];
    const put = (html) => {
      bucket.push(html);
      return `\u0000${bucket.length - 1}\u0000`;
    };
    let s = String(src == null ? "" : src).replace(/\u00a0/g, " ");

    // 1) 行内代码先挖走：里面的 $ 和 * 都是字面量
    s = s.replace(/`([^`\n]+)`/g, (_m, c) => put(`<code>${esc(c)}</code>`));
    // 2) 行内公式。两种写法都要认：
    //    · `$...$` —— 手打时最省事；
    //    · `\(...\)` —— 讲解正文（learn-core 的 formatInline）与 AI 生成的内容都用它，
    //      只认 `$` 的话，从明白卡存进来的公式会原样露出反斜杠和括号，看着就像"没编译"。
    s = s.replace(/(?<![\\$])\$([^$\n]{1,800}?)\$(?!\$)/g, (_m, tex) => {
      if (!looksLikeMath(tex)) return _m;
      return put(mathChip(tex));
    });
    s = s.replace(/\\\(([^\n]{1,800}?)\\\)/g, (_m, tex) => {
      // 显式定界符就是作者在说「这是公式」，不再走 looksLikeMath 猜。
      // learn-core 的 formatInline 对 \(...\) 也是无条件渲染的，两边必须一致，
      // 否则同一句话在讲解里是公式、在笔记里是反斜杠。
      const src = String(tex || "").trim();
      if (!src) return _m;
      return put(mathChip(src));
    });
    const render = (text) => esc(text)
      .replace(/\*\*\*([^*\n]+)\*\*\*/g, "<strong><em>$1</em></strong>")
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
      .replace(/~~([^~\n]+)~~/g, "<s>$1</s>")
      .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>")
      .replace(/\n/g, "<br>")
      .replace(/\u0000(\d+)\u0000/g, (match, index) => bucket[Number(index)] ?? match);

    // Keep a shared placeholder table so formulas and code survive inside formatting.
    const allowed = /<(\/?)(strong|em|s|u)>|<span data-hl="([a-z]+)">|<\/span>/g;
    const frames = [{ text: "" }];
    let offset = 0;
    for (const match of s.matchAll(allowed)) {
      const [, closing, tag = "span", color] = match;
      const current = frames.at(-1);
      current.text += s.slice(offset, match.index);
      offset = match.index + match[0].length;
      if (closing || match[0] === "</span>") {
        if (current.tag !== tag) current.text += match[0];
        else {
          frames.pop();
          frames.at(-1).text += put(`${current.open}${render(current.text)}</${tag}>`);
        }
      } else {
        const tone = HL_COLORS.includes(color) ? color : "yellow";
        const open = tag === "span" ? `<span class="ne-hl ne-hl-${tone}" data-hl="${tone}">` : match[0];
        frames.push({ tag, open, raw: match[0], text: "" });
      }
    }
    frames.at(-1).text += s.slice(offset);
    while (frames.length > 1) {
      const item = frames.pop();
      frames.at(-1).text += item.raw + item.text;
    }
    return render(frames[0].text);
  }

  function fragToHtml(frag) {
    const div = document.createElement("div");
    div.appendChild(frag);
    return div.innerHTML;
  }

  // DOM → 行内 Markdown。与 inlineToHtml 成对，保证「渲染 → 再序列化」不丢格式。
  function htmlToInline(root) {
    let out = "";
    for (const node of root.childNodes) {
      if (node.nodeType === 3) {
        // 顺手剥掉零宽空格：那是编译完用来「接住」光标的位置标记，不该进正文
        out += node.nodeValue.replace(/\u00a0/g, " ").replace(/\u200b/g, "");
        continue;
      }
      if (node.nodeType !== 1) continue;
      const el = node;
      const tag = el.tagName.toLowerCase();
      if (el.classList && el.classList.contains("ne-chip")) {
        const tex = el.getAttribute("data-tex") || "";
        out += out.endsWith("$") ? `\\(${tex}\\)` : mathSource(tex);
        continue;
      }
      if (el.classList && el.classList.contains("ne-hl")) {
        out += `<span data-hl="${el.getAttribute("data-hl") || "yellow"}">${htmlToInline(el)}</span>`;
        continue;
      }
      if (tag === "br") {
        out += "\n";
        continue;
      }
      const inner = htmlToInline(el);
      // 空的格式元素不该派生出一对裸标记：`<strong></strong>` 是 ""，不是 "****"。
      // 不加这条，回车拆分时切出来的空壳会变成正文里的 `****`，而且越删越多。
      if (!inner) continue;
      const styleTag = ({ b: "strong", i: "em", del: "s", strike: "s" })[tag] || tag;
      if (INLINE_MARKERS[styleTag]) out += `<${styleTag}>${inner}</${styleTag}>`;
      else if (tag === "u") out += `<u>${inner}</u>`;
      else if (tag === "code") out += "`" + inner + "`";
      else if (tag === "div" || tag === "p") out += (out && !out.endsWith("\n") ? "\n" : "") + inner;
      else out += inner;
    }
    return out;
  }

  // 代码块里只认纯文本：`**` 在代码里就是两个星号，不该被当成加粗
  function codeText(root) {
    let out = "";
    for (const node of root.childNodes) {
      if (node.nodeType === 3) {
        // 顺手剥掉零宽空格：那是编译完用来「接住」光标的位置标记，不该进正文
        out += node.nodeValue.replace(/\u00a0/g, " ").replace(/\u200b/g, "");
        continue;
      }
      if (node.nodeType !== 1) continue;
      const tag = node.tagName.toLowerCase();
      if (tag === "br") out += "\n";
      else if (tag === "div" || tag === "p") out += (out && !out.endsWith("\n") ? "\n" : "") + codeText(node);
      else out += codeText(node);
    }
    return out;
  }

  // ---------------------------------------------------------------- Markdown ⇄ 块

  function displayMath(text) {
    const match = String(text || "").trim().match(/^\$\$([\s\S]+?)\$\$$|^\\\[([\s\S]+?)\\\]$/);
    if (!match) return null;
    const tex = (match[1] ?? match[2]).trim();
    return tex && !/\$\$|\\\[|\\\]/.test(tex) ? tex : null;
  }

  function unwrapMathSource(text) {
    let tex = String(text || "").trim();
    for (;;) {
      const inner = displayMath(tex) || tex.match(/^\$(?!\$)([\s\S]+?)(?<![\\$])\$$|^\\\(([\s\S]+?)\\\)$/)?.slice(1).find(Boolean);
      if (!inner) return tex;
      tex = inner.trim();
    }
  }

  function mdToBlocks(md) {
    const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let i = 0;
    const push = (t, x, extra) => out.push(Object.assign({ t, x: x == null ? "" : x }, extra || {}));

    while (i < lines.length) {
      const raw = lines[i];
      const line = raw.trim();
      if (!line) {
        i += 1;
        continue;
      }
      // 围栏代码块
      const fence = line.match(/^```([A-Za-z0-9_+#.-]*)\s*$/);
      if (fence) {
        const buf = [];
        i += 1;
        while (i < lines.length && !/^```\s*$/.test(lines[i].trim())) {
          buf.push(lines[i]);
          i += 1;
        }
        i += 1;
        push("code", buf.join("\n"), { lang: fence[1] || "" });
        continue;
      }
      // 独占一行的 $ 也可作围栏，兼容从讲义复制来的公式。
      if (line === "$$" || line === "\\[" || line === "$") {
        const closer = line === "\\[" ? "\\]" : line;
        const end = lines.findIndex((next, j) => j > i && next.trim() === closer);
        if (end > i) {
          push("math", unwrapMathSource(lines.slice(i + 1, end).join("\n")));
          i = end + 1;
          continue;
        }
      }
      const displayed = displayMath(line);
      if (displayed) {
        push("math", displayed);
        i += 1;
        continue;
      }
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) {
        push("divider", "");
        i += 1;
        continue;
      }
      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        const lvl = Math.min(3, heading[1].length);
        push("h" + lvl, heading[2].trim());
        i += 1;
        continue;
      }
      const todo = raw.match(/^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$/);
      if (todo) {
        push("todo", todo[3].trim(), { ind: Math.min(6, Math.floor(todo[1].length / 2)), on: todo[2].toLowerCase() === "x" });
        i += 1;
        continue;
      }
      const bullet = raw.match(/^(\s*)[-*+]\s+(.*)$/);
      if (bullet) {
        push("bullet", bullet[2].trim(), { ind: Math.min(6, Math.floor(bullet[1].length / 2)) });
        i += 1;
        continue;
      }
      const ordered = raw.match(/^(\s*)\d+[.)]\s+(.*)$/);
      if (ordered) {
        push("num", ordered[2].trim(), { ind: Math.min(6, Math.floor(ordered[1].length / 2)) });
        i += 1;
        continue;
      }
      if (/^>\s?/.test(line)) {
        // 连续的引用行合成一块：它们本来就是一个引用段落
        const buf = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
          buf.push(lines[i].trim().replace(/^>\s?/, ""));
          i += 1;
        }
        if (buf[0].trim().toUpperCase() === "[!NOTE]") push("callout", buf.slice(1).join("\n"));
        else push("quote", buf.join("\n"));
        continue;
      }
      // 普通段落：连续的非特殊行并成一块（AI 常常硬折行，拆成多块会很碎）
      const buf = [line];
      i += 1;
      while (i < lines.length) {
        const nxt = lines[i].trim();
        if (
          !nxt ||
          /^```/.test(nxt) ||
          nxt === "$$" ||
          nxt === "$" ||
          nxt === "\\[" ||
          displayMath(nxt) ||
          /^#{1,6}\s/.test(nxt) ||
          /^[-*+]\s/.test(nxt) ||
          /^\d+[.)]\s/.test(nxt) ||
          /^>\s?/.test(nxt) ||
          /^(-{3,}|\*{3,}|_{3,})$/.test(nxt)
        ) {
          break;
        }
        buf.push(nxt);
        i += 1;
      }
      push("p", buf.join("\n"));
    }
    return out;
  }

  function blocksToMarkdown(blocks) {
    // 标色/下划线是编辑器独有的富文本，Markdown 没有对应语法：派生时只留文字。
    // 搜索、摘要、喂给 AI 的都该是一句干净的话，不该冒出标签。
    const clean = (s) => String(s ?? "").replace(
      /(\x60[^\x60\n]+\x60|\$(?!\$)[^$\n]+\$|\\\([^\n]+?\\\))|<span data-hl="[a-z]+">|<\/span>|<\/?u>|<\/?(strong|em|s)>/g,
      (_match, literal, tag) => literal || INLINE_MARKERS[tag] || ""
    );
    const chunks = [];
    let prevType = "";
    const one = (b) => {
      const ind = "  ".repeat(Math.max(0, Math.min(Number(b.ind) || 0, 6)));
      const x = b.t === "code" || b.t === "math" ? String(b.x ?? "") : clean(b.x);
      if (b.t === "table") {
        const rows = tableCells(b.cells);
        const row = (cells) => "| " + cells.map((value) => value.replaceAll("\\", "\\\\").replaceAll("|", "\\|")).join(" | ") + " |";
        return [row(rows[0]), row(rows[0].map(() => "---")), ...rows.slice(1).map(row)].join("\n");
      }
      if (b.t === "image" || b.t === "audio") {
        const url = mediaUrl(b.fileRel);
        const label = x.replace(/[\[\]\r\n]/g, "").trim() || (b.t === "image" ? "图片" : "音频");
        return url ? `${b.t === "image" ? "!" : ""}[${label}](${url})` : "";
      }
      if (b.t === "html") {
        const source = String(b.x || "");
        const fence = "`".repeat(Math.max(3, ...(source.match(/`+/g) || []).map((part) => part.length + 1)));
        return source.trim() ? `${fence}html\n${source}\n${fence}` : "";
      }
      if (!x.trim()) {
        if (b.t === "divider") return "---";
        return "";
      }
      if (b.t === "h1") return "# " + x;
      if (b.t === "h2") return "## " + x;
      if (b.t === "h3") return "### " + x;
      if (b.t === "toggle") return "#".repeat(headingLevel(b)) + " " + x;
      if (b.t === "bullet" || b.t === "toggleItem") return ind + "- " + x;
      if (b.t === "num") return ind + "1. " + x;
      if (b.t === "todo") return ind + (b.on ? "- [x] " : "- [ ] ") + x;
      if (b.t === "quote") return x.split("\n").map((ln) => (ln ? "> " + ln : ">")).join("\n");
      if (b.t === "callout") return "> [!NOTE]\n" + x.split("\n").map((ln) => (ln ? "> " + ln : ">")).join("\n");
      if (b.t === "code") return "```" + (b.lang || "") + "\n" + x + "\n```";
      if (b.t === "math") return "$$\n" + x + "\n$$";
      if (b.t === "divider") return "---";
      return x;
    };
    for (const b of blocks) {
      const md = one(b);
      if (!md.trim()) continue;
      if (chunks.length && !(LIST_TYPES.has(b.t) && LIST_TYPES.has(prevType))) chunks.push("");
      chunks.push(md);
      prevType = b.t;
    }
    return chunks.join("\n").trim();
  }

  // ---------------------------------------------------------------- 块渲染

  function headingLevel(b) {
    if (b.t === "toggle") return Math.max(1, Math.min(Number(b.lvl) || 3, 3));
    if (HEADING_TYPES.has(b.t)) return Number(b.t[1]);
    return 9;
  }

  function markerFor(b, numIndex) {
    if (b.t === "bullet") return `<span class="ne-marker">•</span>`;
    if (b.t === "num") return `<span class="ne-marker">${numIndex}.</span>`;
    if (b.t === "todo") {
      return `<button type="button" class="ne-check ${b.on ? "is-on" : ""}" data-check="1" aria-label="完成待办" aria-pressed="${Boolean(b.on)}">${
        b.on ? "✓" : ""
      }</button>`;
    }
    if (isFold(b)) {
      return `<button type="button" class="ne-caret ${b.open === false ? "is-closed" : ""}" data-collapse="1" aria-label="展开/收起">▸</button>`;
    }
    return "";
  }

  function mathPreview(tex) {
    return renderTex(unwrapMathSource(tex), true, "html", { showError: true }) || `<span class="ne-math-hint">点击编写公式</span>`;
  }

  function setMathEditing(math, editing) {
    math.querySelector(".ne-math-src").hidden = !editing;
    math.querySelector(".ne-math-preview").setAttribute("aria-expanded", String(editing));
  }

  function tableHtml(block) {
    const rows = tableCells(block.cells);
    const style = TABLE_STYLES.includes(block.tableStyle) ? block.tableStyle : "grid";
    const header = block.header !== false;
    const lines = rows.map((row, i) => `<tr>${row.map((value, j) => {
      const tag = i === 0 && header ? "th" : "td";
      return `<${tag}${tag === "th" ? ' scope="col"' : ""}><input type="text" maxlength="500" aria-label="第 ${i + 1} 行第 ${j + 1} 列" data-cell="${i}:${j}" value="${esc(value)}"></${tag}>`;
    }).join("")}</tr>`);
    return `<div class="ne-embedded ne-table" data-style="${style}">
      <div class="ne-table-scroll"><table aria-label="表格" style="--ne-columns:${rows[0].length}">${header ? `<thead>${lines[0]}</thead>` : ""}
        <tbody>${(header ? lines.slice(1) : lines).join("")}</tbody></table></div>
      <div class="ne-embedded-actions">
        <button type="button" data-embedded="row" title="在选中行下方添加"${rows.length >= TABLE_ROWS ? " disabled" : ""}>＋ 行</button>
        <button type="button" data-embedded="column" title="在选中列右侧添加"${rows[0].length >= TABLE_COLUMNS ? " disabled" : ""}>＋ 列</button>
        <button type="button" data-embedded="remove-row" title="删除选中行"${rows.length <= 1 ? " disabled" : ""}>删行</button>
        <button type="button" data-embedded="remove-column" title="删除选中列"${rows[0].length <= 1 ? " disabled" : ""}>删列</button>
        <button type="button" data-embedded="table-header" aria-pressed="${header}">表头</button>
        <select data-table-style aria-label="表格样式">${TABLE_STYLES.map((type, i) =>
          `<option value="${type}"${type === style ? " selected" : ""}>${["网格", "条纹", "简洁"][i]}</option>`).join("")}</select>
      </div></div>`;
  }

  function mediaHtml(block) {
    const image = block.t === "image";
    const url = mediaUrl(block.fileRel);
    const label = image ? "图片" : "音频";
    const accept = image ? "image/png,image/jpeg,image/webp,image/gif" : "audio/*,.webm,.ogg,.m4a";
    const width = imageWidth(block.width);
    const source = localMedia ? `data-note-attachment="${block.fileRel}"` : `src="${esc(url)}"`;
    const preview = !url ? "" : image
      ? `<div class="ne-image-preview" style="--ne-image-width:${width}%">
        <img ${source} alt="${esc(block.x || "笔记图片")}" loading="lazy" decoding="async">
        <button type="button" data-image-resize role="slider" aria-label="调整图片宽度" aria-valuemin="20"
          aria-valuemax="100" aria-valuenow="${width}" aria-valuetext="${width}%" title="拖动调整图片宽度，或按方向键">↔</button></div>`
      : `<audio ${source} controls preload="none" aria-label="${esc(block.x || "笔记录音")}"></audio>`;
    return `<div class="ne-embedded ne-media">${preview}
      ${url ? `<input type="text" class="ne-media-caption" data-caption aria-label="${label}说明" maxlength="200" placeholder="添加${label}说明…" value="${esc(block.x || "")}">` : ""}
      <div class="ne-embedded-actions">
        <button type="button" data-embedded="upload">${url ? "更换" : "上传"}${label}</button>
        ${image ? "" : '<button type="button" data-embedded="record">录音</button>'}
        <input type="file" data-note-media accept="${accept}" hidden>
      </div><span class="ne-embedded-status" role="status" hidden></span></div>`;
  }

  function renderHtmlPreview(container, source) {
    const frame = container.querySelector("iframe");
    frame.hidden = !source.trim();
    if (source.trim()) frame.srcdoc = htmlPreviewDocument(source);
    else frame.removeAttribute("srcdoc");
    container.querySelector("[data-html-label]").textContent = source.trim() ? "编辑 HTML" : "点击编写 HTML";
  }

  function blockHtml(b, numIndex) {
    const ind = Math.max(0, Math.min(Number(b.ind) || 0, 6));
    const t = b.t || "p";
    const marker = markerFor(b, numIndex);
    const pad = ind ? ` style="margin-left:${ind * 1.35}em"` : "";
    // 折叠标题和 h1/h2/h3 一样有三档：级别要落到 DOM 上，CSS 才能把字号分开。
    // 只写在数据里、渲染时不带出来的话，三个级别的折叠标题会一样大，用户根本看不出自己选了哪档。
    const lvl = t === "toggle" ? ` data-lvl="${headingLevel(b)}"` : "";

    let inner;
    if (t === "divider") {
      inner = `<hr class="ne-hr">`;
    } else if (t === "code") {
      const opts = LANG_CHOICES.map(
        (l) => `<option value="${esc(l)}"${(b.lang || "") === l ? " selected" : ""}>${esc(l || "纯文本")}</option>`
      ).join("");
      inner = `<div class="ne-code-wrap"><select class="ne-lang" data-lang="1" aria-label="代码语言">${opts}</select>
        <div class="ne-code" contenteditable="true" spellcheck="false">${esc(b.x || "")}</div></div>`;
    } else if (t === "math") {
      const tex = String(b.x || "");
      inner = `<div class="ne-math">
        <div class="ne-body ne-math-src" contenteditable="true" spellcheck="false" role="textbox" aria-multiline="true" aria-label="公式源码" hidden>${esc(tex)}</div>
        <button type="button" class="ne-math-preview" aria-label="编辑公式" aria-expanded="false" title="点击编辑公式">${mathPreview(tex)}</button>
      </div>`;
    } else if (t === "table") {
      inner = tableHtml(b);
    } else if (t === "image" || t === "audio") {
      inner = mediaHtml(b);
    } else if (t === "html") {
      inner = `<div class="ne-embedded ne-html">
        <div class="ne-html-read">
          <iframe title="HTML 渲染预览" sandbox="" tabindex="-1" referrerpolicy="no-referrer" ${(b.x || "").trim() ? `srcdoc="${esc(htmlPreviewDocument(b.x))}"` : "hidden"}></iframe>
          <button type="button" data-embedded="edit-html" data-html-label>${(b.x || "").trim() ? "编辑 HTML" : "点击编写 HTML"}</button>
        </div>
        <textarea data-html-source aria-label="HTML 源码" spellcheck="false" maxlength="50000" rows="7" hidden>${esc(b.x || "")}</textarea>
        <button type="button" class="ne-html-done" data-embedded="show-html" hidden>完成 · 显示预览</button>
      </div>`;
    } else {
      const cls = [
        "ne-body",
        t === "quote" ? "ne-quote" : "",
        t === "callout" ? "ne-callout-text" : "",
        t === "toggle" ? "ne-toggle-head" : "",
        HEADING_TYPES.has(t) ? "ne-head" : "",
      ]
        .filter(Boolean)
        .join(" ");
      const body = `<div class="${cls}" contenteditable="true" role="textbox" aria-multiline="true" aria-label="编辑内容">${inlineToHtml(b.x || "")}</div>`;
      inner = t === "callout" ? `<div class="ne-callout"><span aria-hidden="true">✦</span>${body}</div>` : marker + body;
    }

    const comments = b.comments?.length || 0;
    return `<div class="ne-blk" data-id="${esc(b.id)}" data-t="${esc(t)}" data-ind="${ind}"${lvl}${pad}>
      <div class="ne-rail">
        <button type="button" class="ne-add" data-add-block="1" aria-label="添加块" aria-expanded="false" title="添加块">+</button>
        <button type="button" class="ne-handle" data-handle="1" aria-label="选中块并打开操作" aria-haspopup="menu" aria-expanded="false" aria-pressed="false" title="点击选块 · Delete 删除 · 拖动排序">⠿</button>
      </div>
      <div class="ne-main">${inner}${comments ? `<button type="button" class="ne-comment-count" data-block-comments aria-label="查看 ${comments} 条块评论">${comments}</button>` : ""}</div>
    </div>`;
  }

  // ---------------------------------------------------------------- 编辑器

  function addWritingSpace(host) {
    const scrollport = host.parentElement;
    const saveBar = scrollport.querySelector(".ne-save-bar");
    const space = document.createElement("div");
    space.className = "ne-writing-space";
    space.setAttribute("aria-hidden", "true");
    host.classList.add("has-writing-space");
    host.after(space);
    let frame = 0;
    const update = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const lastRow = Array.from(host.children).findLast((row) => !row.hidden);
        if (!scrollport.clientHeight || !lastRow) return;
        const style = getComputedStyle(scrollport);
        const height = style.overflowY === "visible" ? window.innerHeight : scrollport.clientHeight;
        const blankInside = Math.max(0, host.getBoundingClientRect().bottom - lastRow.getBoundingClientRect().bottom);
        const bottom = (parseFloat(style.paddingBottom) || 0) + (parseFloat(style.rowGap) || 0) + blankInside;
        // Leave the last written line just under the sticky save bar at the end of the scroll.
        const tail = Math.max(0, Math.ceil(height - bottom - (saveBar?.offsetHeight || 0) - 36));
        space.style.height = `${tail}px`;
      });
    };
    const observer = new ResizeObserver(update);
    observer.observe(scrollport);
    observer.observe(host);
    if (saveBar) observer.observe(saveBar);
    window.addEventListener("resize", update);
    window.visualViewport?.addEventListener("resize", update);
    update();
    return update;
  }

  function create(host, opts) {
    const options = opts || {};
    const refreshWritingSpace = options.writingSpace ? addWritingSpace(host) : null;
    const outline = options.outline;
    const outlineList = outline?.querySelector(".ne-outline-list");
    const state = {
      blocks: [],
      undo: [],
      redo: [],
      checkpoint: [],
      nextEdit: null,
      typing: null,
      restoring: false,
      formatting: false,
      rendering: false,
      selectedBlock: null,
      revealed: new Set(),
      onChange: options.onChange || function () {},
      bubble: null,
      menu: null,
      dismissedSlash: null,
      drag: null,
      textDrag: null,
      skipTextClick: false,
      uploads: new Set(),
      tableFocus: null,
    };

    const byId = (id) => state.blocks.find((b) => b.id === id) || null;
    const indexOf = (b) => state.blocks.indexOf(b);
    const elOf = (b) => host.querySelector(`.ne-blk[data-id="${CSS.escape(b.id)}"]`);
    const bodyOf = (b) => {
      const el = elOf(b);
      return el ? el.querySelector(".ne-body, .ne-code") : null;
    };
    const adjacentBlock = (b, direction, editable = false) => {
      for (let i = indexOf(b) + direction; i >= 0 && i < state.blocks.length; i += direction) {
        const candidate = state.blocks[i];
        if (!elOf(candidate).hidden && (!editable || bodyOf(candidate))) return candidate;
      }
      return null;
    };

    function explicitFoldEnd(b) {
      // New folds own a contiguous set of children. A peer ends this section,
      // regardless of its heading level or list indentation.
      let i = indexOf(b) + 1;
      const parents = [b.foldId];
      for (; i < state.blocks.length; i++) {
        const next = state.blocks[i];
        const parent = parents.lastIndexOf(next.foldParent);
        if (parent < 0) break;
        parents.length = parent + 1;
        if (next.foldId) parents.push(next.foldId);
      }
      return i;
    }

    function foldOwner(b) {
      if (!b.foldParent) return null;
      const index = indexOf(b);
      for (let i = index - 1; i >= 0; i--) {
        const candidate = state.blocks[i];
        if (candidate.foldId === b.foldParent && explicitFoldEnd(candidate) > index) return candidate;
      }
      return null;
    }

    function groupEnd(b) {
      if (b.foldId) return explicitFoldEnd(b);
      let i = indexOf(b) + 1;
      if (b.t !== "toggle" && !LIST_TYPES.has(b.t)) return i;
      const parent = foldOwner(b);
      const limit = parent ? explicitFoldEnd(parent) : state.blocks.length;
      if (b.t === "toggle") {
        const level = headingLevel(b);
        while (i < limit && headingLevel(state.blocks[i]) > level) {
          i = state.blocks[i].foldId ? explicitFoldEnd(state.blocks[i]) : i + 1;
        }
      } else {
        const indent = Number(b.ind) || 0;
        while (i < limit && (Number(state.blocks[i].ind) || 0) > indent) {
          i = state.blocks[i].foldId ? explicitFoldEnd(state.blocks[i]) : i + 1;
        }
      }
      return i;
    }

    function setFoldParent(block, parentId) {
      if (parentId) block.foldParent = parentId;
      else delete block.foldParent;
    }

    function containingFold(block) {
      const index = indexOf(block);
      for (let i = index - 1; i >= 0; i--) {
        const candidate = state.blocks[i];
        if (isFold(candidate) && groupEnd(candidate) > index) return candidate;
      }
      return null;
    }

    function ownFoldChildren(fold) {
      if (fold.foldId) return fold.foldId;
      const end = groupEnd(fold);
      const foldId = fold.foldId = nid();
      // Preserve the current section when an edit needs membership independent of heading levels or indentation.
      for (let i = indexOf(fold) + 1; i < end;) {
        const child = state.blocks[i];
        setFoldParent(child, foldId);
        i = child.foldId ? explicitFoldEnd(child) : i + 1;
      }
      return foldId;
    }

    function releaseFold(block) {
      if (!block.foldId) return;
      const end = explicitFoldEnd(block);
      for (let i = indexOf(block) + 1; i < end; i++) {
        const child = state.blocks[i];
        if (child.foldParent === block.foldId) setFoldParent(child, block.foldParent);
      }
      delete block.foldId;
    }

    function ensureIds(blocks) {
      const used = new Set();
      return blocks.map((b) => {
        let id = typeof b.id === "string" && !/[\0\r]/.test(b.id) ? b.id : "";
        while (!id || used.has(id)) id = nid();
        used.add(id);
        const x = typeof b.x === "string" ? b.x : String(b.x ?? "");
        const copy = { ...b, x: b.t === "math" ? unwrapMathSource(x) : x, id };
        if (!isFold(b) || typeof b.foldId !== "string" || !b.foldId) delete copy.foldId;
        if (typeof b.foldParent !== "string" || !b.foldParent) delete copy.foldParent;
        if (b.t === "table") copy.cells = tableCells(b.cells);
        if (b.comments) copy.comments = cleanComments(b.comments);
        return copy;
      });
    }

    function renderAll() {
      closeMenu();
      state.selectedBlock = null;
      if (!state.blocks.length) state.blocks = [{ id: nid(), t: "p", x: "" }];
      replaceEditorDom(() => {
        host.innerHTML = state.blocks.map((b, i) => blockHtml(b, numIndexAt(i))).join("");
      });
      renumber();
      applyCollapse();
    }

    function replaceEditorDom(replace) {
      // Chromium can fire blur before the old node is disconnected.
      state.rendering = true;
      try {
        replace();
      } finally {
        state.rendering = false;
      }
    }

    // 有序列表的序号：同一个缩进层级里连续计数，遇到别的块类型就重来
    function numIndexAt(i) {
      const b = state.blocks[i];
      if (!b || b.t !== "num") return 0;
      let n = 0;
      for (let k = i; k >= 0; k -= 1) {
        const cur = state.blocks[k];
        if (cur.t !== "num") break;
        if ((Number(cur.ind) || 0) !== (Number(b.ind) || 0)) break;
        n += 1;
      }
      return n;
    }

    function renumber() {
      state.blocks.forEach((b, i) => {
        if (b.t !== "num") return;
        const el = elOf(b);
        const mk = el && el.querySelector(".ne-marker");
        if (mk) mk.textContent = `${numIndexAt(i)}.`;
      });
    }

    function applyCollapse() {
      let hiddenUntil = 0;
      const parents = [];
      state.blocks.forEach((b, i) => {
        const parent = parents.lastIndexOf(b.foldParent);
        parents.length = parent + 1;
        const el = elOf(b);
        if (el) {
          el.hidden = i < hiddenUntil;
          el.toggleAttribute("data-fold-child", parents.length > 0);
          el.style.setProperty("--ne-fold-depth", parents.length);
        }
        if (b.foldId) parents.push(b.foldId);
        if (isFold(b)) {
          const caret = el && el.querySelector(".ne-caret");
          const closed = b.open === false && !state.revealed.has(b.id);
          if (closed && i >= hiddenUntil) hiddenUntil = groupEnd(b);
          if (caret) {
            caret.classList.toggle("is-closed", closed);
            caret.setAttribute("aria-expanded", String(!closed));
          }
        }
      });
      refreshWritingSpace?.();
    }

    function renderOne(b) {
      const el = elOf(b);
      if (!el) return;
      const tmp = document.createElement("div");
      tmp.innerHTML = blockHtml(b, numIndexAt(indexOf(b)));
      replaceEditorDom(() => el.replaceWith(tmp.firstElementChild));
      renumber();
      applyCollapse();
    }

    function focusBlock(b, where, editMath = false) {
      const body = bodyOf(b);
      if (!body) return;
      if (b.t === "math" && body.hidden) {
        const math = body.closest(".ne-math");
        if (!editMath) {
          math.querySelector(".ne-math-preview").focus();
          return;
        }
        setMathEditing(math, true);
      }
      body.focus();
      const r = document.createRange();
      r.selectNodeContents(body);
      r.collapse(where !== "end");
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(r);
    }

    function captureCaret() {
      const range = window.getSelection()?.rangeCount ? window.getSelection().getRangeAt(0) : null;
      const row = range && blockEl(range.startContainer);
      const block = row && byId(row.dataset.id);
      const body = block && bodyOf(block);
      if (!body?.contains(range.startContainer)) return null;
      return { id: block.id, offset: caretOffset(body), math: block.t === "math" };
    }

    function notifyChange() {
      refreshWritingSpace?.();
      renderOutline();
      state.onChange();
    }

    function snapshotBlocks() {
      return state.blocks.map((block, index) => {
        const old = state.checkpoint[index];
        return old && Object.keys(old).length === Object.keys(block).length &&
          Object.keys(block).every((key) => old[key] === block[key]) ? old : { ...block };
      });
    }

    function markChanged(label = "编辑", caret, inputType) {
      if (state.restoring) return;
      const next = snapshotBlocks();
      const pending = state.nextEdit;
      state.nextEdit = null;
      if (next.length === state.checkpoint.length && next.every((block, index) => block === state.checkpoint[index])) return;
      const before = caret || pending?.caret;
      const after = captureCaret();
      const now = Date.now();
      const continuous = before && after && before.id === after.id && /^(insertText|deleteContentBackward|deleteContentForward)$/.test(inputType || "");
      const previous = state.typing;
      if (!continuous || previous?.id !== before.id || previous.offset !== before.offset ||
          previous.inputType !== inputType || now - previous.at > 750) {
        state.undo.push({ blocks: state.checkpoint, caret: before, label: pending?.label || label });
        if (state.undo.length > 80) state.undo.shift();
      }
      state.typing = continuous ? { ...after, inputType, at: now } : null;
      state.checkpoint = next;
      state.redo.length = 0;
      notifyChange();
    }

    function restoreHistory(source, destination) {
      const entry = source.pop();
      if (!entry) return "";
      destination.push({ blocks: state.checkpoint, caret: captureCaret(), label: entry.label });
      state.restoring = true;
      try {
        closeMenu();
        state.dismissedSlash = null;
        hideBubble();
        paintSelection();
        state.nextEdit = null;
        state.typing = null;
        state.revealed.clear();
        state.checkpoint = entry.blocks;
        state.blocks = entry.blocks.map((block) => ({ ...block }));
        renderAll();
        const block = entry.caret && byId(entry.caret.id);
        if (block && !elOf(block).hidden && !host.closest("[hidden]")) {
          const body = bodyOf(block);
          if (body) {
            focusBlock(block, "start", entry.caret.math);
            if (!body.hidden) placeCaret(body, entry.caret.offset);
          } else elOf(block).querySelector("[data-handle]").focus();
        } else if (!host.closest("[hidden]")) api.focusEnd();
      } finally {
        state.restoring = false;
      }
      notifyChange();
      return entry.label;
    }

    function renderOutline() {
      if (!outline?.open) return;
      const headings = state.blocks.filter((b) => headingLevel(b) <= 3 && b.x?.trim());
      outlineList.innerHTML = headings.length ? headings.map((b) =>
        `<button type="button" data-heading="${esc(b.id)}" data-level="${headingLevel(b)}">${esc(b.x.trim())}</button>`
      ).join("") : '<p>添加标题后可从这里跳转。</p>';
    }

    outline?.addEventListener("toggle", renderOutline);
    outline?.addEventListener("keydown", (event) => {
      if (!outline.open || event.key !== "Escape") return;
      event.stopPropagation();
      event.preventDefault();
      outline.open = false;
      outline.querySelector("summary").focus();
    });
    outlineList?.addEventListener("click", (event) => {
      const id = event.target.closest("[data-heading]")?.dataset.heading;
      const b = id && byId(id);
      if (!b) return;
      const position = indexOf(b);
      for (let i = 0; elOf(b).hidden && i < position; i++) {
        const parent = state.blocks[i];
        if (!elOf(parent).hidden && parent.open === false && !state.revealed.has(parent.id) &&
            groupEnd(parent) > position) {
          state.revealed.add(parent.id);
          applyCollapse();
        }
      }
      outline.open = false;
      focusBlock(b, "start");
      elOf(b).scrollIntoView({ block: "nearest" });
    });

    // 把光标放进 node 后面的一个文本节点里。
    // 直接 setStartAfter(node) 在 Chrome 里常常等价于「停在 node 末尾内侧」：
    // `**强调**` 编译完接着打字，字就落进那个 <strong> 里，人会觉得「怎么一直还是粗体」。
    //
    // 这里刻意放一个零宽空格（ZWSP）而不是空文本节点：**Chrome 会在下一次编辑时
    // 把空文本节点合并掉，然后照样把字塞进前面的 <strong>**（实测确认）。ZWSP 是真实字符，
    // 能扛住这次合并；序列化（htmlToInline / codeText）时再把它剥掉，所以正文里看不到它。
    const ZWSP = "\u200b";

    function caretAfter(node) {
      const parent = node && node.parentNode;
      if (!parent) return;
      const pad = document.createTextNode(ZWSP);
      parent.insertBefore(pad, node.nextSibling);
      const r = document.createRange();
      r.setStart(pad, 1);
      r.collapse(true);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(r);
    }

    // 代码块里回车是换行，不是新块。
    // 末尾那个 <br> 后面必须跟一个字符，否则 Chrome 不渲染这一行、光标也没地方落。
    function insertLineBreak() {
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) return;
      const r = sel.getRangeAt(0);
      r.deleteContents();
      const br = document.createElement("br");
      r.insertNode(br);
      caretAfter(br);
    }

    function insertText(text) {
      // 不用 document.execCommand("insertText")：Chrome 在 input/keydown 的处理中途
      // 会把编辑命令当成 no-op（返回 true 但什么都没发生），表现为「打出来的字被吞掉」。
      // 纯 Range 手术不依赖浏览器的编辑流水线，任何时机都可靠。
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) return;
      const r = sel.getRangeAt(0);
      r.deleteContents();
      const tn = document.createTextNode(text);
      r.insertNode(tn);
      caretAfter(tn);
    }

    function replaceRangeWithHtml(range, html) {
      const sel = window.getSelection();
      range.deleteContents();
      const tmp = document.createElement("div");
      tmp.innerHTML = html;
      const frag = document.createDocumentFragment();
      while (tmp.firstChild) frag.appendChild(tmp.firstChild);
      const last = frag.lastChild;
      range.insertNode(frag);
      if (last) {
        caretAfter(last);
        return;
      }
      const after = document.createRange();
      after.setStart(range.startContainer, range.startOffset);
      after.collapse(true);
      sel.removeAllRanges();
      sel.addRange(after);
    }

    // ---- 块内文字偏移：重绘之后把光标放回原处
    // 公式按它的 TeX 源码算长度（不是 KaTeX 渲染出来的字形数），
    // 这样「取偏移」和「放光标」用的是同一把尺子，重绘前后对得上。
    function plainLen(node) {
      if (node.nodeType === 3) return node.nodeValue.replace(/\u200b/g, "").length;
      if (node.nodeType !== 1) return 0;
      if (node.tagName === "BR") return 1;
      if (node.classList && node.classList.contains("ne-chip")) {
        return (node.getAttribute("data-tex") || "").length + 2;
      }
      let n = 0;
      for (const c of node.childNodes) n += plainLen(c);
      return n;
    }

    function caretOffset(body) {
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) return -1;
      const r = sel.getRangeAt(0);
      if (!body.contains(r.startContainer)) return -1;
      const pre = document.createRange();
      pre.setStart(body, 0);
      pre.setEnd(r.startContainer, r.startOffset);
      const box = document.createElement("div");
      box.appendChild(pre.cloneContents());
      return plainLen(box);
    }

    function placeCaret(body, offset) {
      let left = Math.max(0, Number(offset) || 0);
      const sel = window.getSelection();
      const put = (node, at) => {
        const r = document.createRange();
        r.setStart(node, at);
        r.collapse(true);
        sel.removeAllRanges();
        sel.addRange(r);
      };
      const walk = (node) => {
        if (node.nodeType === 3) {
          const length = plainLen(node);
          if (left <= length) {
            let offset = 0;
            while (left && offset < node.length) {
              if (node.data[offset] !== ZWSP) left--;
              offset++;
            }
            while (node.data[offset] === ZWSP) offset++;
            put(node, offset);
            return true;
          }
          left -= length;
          return false;
        }
        if (node.nodeType !== 1) return false;
        if (node.tagName === "BR" || node.classList.contains("ne-chip")) {
          const length = plainLen(node);
          if (left <= length) {
            const index = Array.prototype.indexOf.call(node.parentNode.childNodes, node);
            put(node.parentNode, index + Number(left > 0));
            return true;
          }
          left -= length;
          return false;
        }
        for (const c of Array.from(node.childNodes)) if (walk(c)) return true;
        return false;
      };
      if (walk(body)) return;
      // 越界（内容变短了）就落到末尾
      const r = document.createRange();
      r.selectNodeContents(body);
      r.collapse(false);
      sel.removeAllRanges();
      sel.addRange(r);
    }

    // 把这一块里残留的 `$x$` / `**x**` / 反引号一起编译掉，光标留在原处。
    // 粘贴和失焦都走这里：一次 input 事件里塞进来一整句时，
    // 「闭合标记一打出来就编译」那条路没有机会触发，只能补一次整块编译。
    function compileBlock(b, body, preserveCaret = true) {
      const at = preserveCaret ? caretOffset(body) : -1;
      const html = body.innerHTML;
      const next = inlineToHtml(htmlToInline(body));
      if (next !== html) body.innerHTML = next;
      b.x = htmlToInline(body);
      if (at >= 0 && next !== html) placeCaret(body, at);
      return next !== html;
    }

    // ---- 光标位置：只要「是否在开头/结尾」，用 Range.toString 就够，不必数偏移
    function caretInfo(body) {
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) return null;
      const r = sel.getRangeAt(0);
      if (!body.contains(r.startContainer) || !body.contains(r.endContainer)) return null;
      const before = document.createRange();
      before.setStart(body, 0);
      before.setEnd(r.startContainer, r.startOffset);
      const after = document.createRange();
      after.setStart(r.endContainer, r.endOffset);
      after.setEnd(body, body.childNodes.length);
      // 零宽空格不算内容，否则「编译完的空块」会被当成有字，退格合并就失效了
      const strip = (s) => s.replace(/\u200b/g, "");
      return { atStart: strip(before.toString()) === "", atEnd: strip(after.toString()) === "" };
    }

    function splitAtCaret(body) {
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) return { left: htmlToInline(body), right: "" };
      const r = sel.getRangeAt(0);
      if (!body.contains(r.startContainer)) return { left: htmlToInline(body), right: "" };
      const marker = document.createElement("span");
      marker.setAttribute("data-split", "1");
      const at = r.cloneRange();
      at.collapse(true);
      at.insertNode(marker);
      const r1 = document.createRange();
      r1.setStart(body, 0);
      r1.setEndBefore(marker);
      const r2 = document.createRange();
      r2.setStartAfter(marker);
      r2.setEnd(body, body.childNodes.length);
      const left = htmlToInline(htmlToDom(fragToHtml(r1.cloneContents())));
      const right = htmlToInline(htmlToDom(fragToHtml(r2.cloneContents())));
      marker.remove();
      return { left, right };
    }

    function htmlToDom(html) {
      const div = document.createElement("div");
      div.innerHTML = html || "";
      return div;
    }

    // ---- 输入规则：`# ` 变成标题、`- ` 变成列表……
    const BLOCK_RULES = [
      [/^---\s$/, () => ({ t: "divider" })],
      [/^\$\$\s$/, () => ({ t: "math" })],
      [/^```([A-Za-z0-9_+#.-]*)\s$/, (m) => ({ t: "code", lang: m[1] || "" })],
      [/^(#{1,3})\s$/, (m) => ({ t: "h" + m[1].length })],
      [/^[-*+]\s$/, () => ({ t: "bullet" })],
      [/^1\.\s$/, () => ({ t: "num" })],
      [/^\[ ?\]\s$/, () => ({ t: "todo" })],
      [/^>\s$/, () => ({ t: "quote" })],
    ];

    function applyBlockRule(b, body) {
      if (b.t !== "p") return false;
      const md = htmlToInline(body);
      for (const [re, make] of BLOCK_RULES) {
        const m = md.match(re);
        if (!m) continue;
        const patch = make(m);
        b.t = patch.t;
        b.x = "";
        if (patch.lang != null) b.lang = patch.lang;
        if (b.t === "divider") {
          renderOne(b);
          const nb = { id: nid(), t: "p", x: "" };
          setFoldParent(nb, b.foldParent);
          state.blocks.splice(indexOf(b) + 1, 0, nb);
          renderAll();
          focusBlock(nb, "start");
        } else {
          renderOne(b);
          focusBlock(b, "start", b.t === "math");
        }
        markChanged();
        return true;
      }
      return false;
    }

    // ---- 行内即时编译：闭合标记一打出来就换掉，光标正好在它后面，不用回填
    const INLINE_RULES = [
      { re: /\$([^$\n]{1,800})\$$/, html: (m) => (looksLikeMath(m[1]) ? mathChip(m[1]) : null) },
      // `\(...\)`：讲解正文、明白卡、AI 排版结果都用这种写法。
      // 显式定界符不用 looksLikeMath 猜，和 learn-core 的 formatInline 保持一致。
      {
        re: /\\\(([^\n]{1,800}?)\\\)$/,
        html: (m) => {
          const tex = String(m[1] || "").trim();
          return tex ? mathChip(tex) : null;
        },
      },
      { re: /`([^`\n]{1,300})`$/, html: (m) => `<code>${esc(m[1])}</code>` },
      { re: /\*\*([^*\n]{1,300})\*\*$/, html: (m) => `<strong>${esc(m[1])}</strong>` },
      { re: /~~([^~\n]{1,300})~~$/, html: (m) => `<s>${esc(m[1])}</s>` },
      { re: /(^|[^*])\*([^*\n]{1,300})\*$/, html: (m) => `${m[1]}<em>${esc(m[2])}</em>` },
    ];

    function applyInlineRules(body) {
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) return false;
      const r = sel.getRangeAt(0);
      if (!r.collapsed) return false;
      const node = r.startContainer;
      if (node.nodeType !== 3) return false;
      const before = node.nodeValue.slice(0, r.startOffset);
      for (const rule of INLINE_RULES) {
        const m = before.match(rule.re);
        if (!m) continue;
        const html = rule.html(m);
        if (!html) continue;
        const start = r.startOffset - m[0].length;
        if (start < 0) continue;
        const range = document.createRange();
        range.setStart(node, start);
        range.setEnd(node, r.startOffset);
        sel.removeAllRanges();
        sel.addRange(range);
        // 不走 execCommand：它在 input 事件处理中途会被 Chrome 当成 no-op
        replaceRangeWithHtml(range, html);
        return true;
      }
      return false;
    }

    // ---- 块操作
    function insertBlocks(i, blocks) {
      const next = state.blocks[i];
      for (const block of blocks) block.id ||= nid();
      state.blocks.splice(i, 0, ...blocks);
      const html = blocks.map((block, offset) => blockHtml(block, numIndexAt(i + offset))).join("");
      if (next) elOf(next).insertAdjacentHTML("beforebegin", html);
      else host.insertAdjacentHTML("beforeend", html);
      renumber();
      applyCollapse();
    }

    function insertBlock(i, block) {
      insertBlocks(i, [block]);
    }

    function insertAfter(b, nb) {
      setFoldParent(nb, b.foldParent);
      insertBlock(indexOf(b) + 1, nb);
    }

    function revealBlock(b) {
      const i = indexOf(b);
      if (!elOf(b).hidden) return;
      for (const parent of state.blocks.slice(0, i)) {
        if ((parent.t === "toggle" || parent.t === "toggleItem") && parent.open === false && groupEnd(parent) > i) {
          parent.open = true;
        }
      }
      applyCollapse();
    }

    function moveBlockRange(start, end, target, after) {
      const destination = after ? groupEnd(target) : indexOf(target);
      if (destination >= start && destination <= end) return false;
      const next = state.blocks[destination];
      api.pushUndo("移动块", { id: state.blocks[start].id, offset: 0 });
      const moved = state.blocks.splice(start, end - start);
      const foldIds = new Set(moved.filter(item => item.foldId).map(item => item.foldId));
      for (const item of moved) {
        if (!foldIds.has(item.foldParent)) setFoldParent(item, target.foldParent);
      }
      state.blocks.splice(destination > start ? destination - moved.length : destination, 0, ...moved);
      replaceEditorDom(() => {
        const fragment = document.createDocumentFragment();
        for (const item of moved) fragment.append(elOf(item));
        host.insertBefore(fragment, next ? elOf(next) : null);
      });
      renumber();
      applyCollapse();
      revealBlock(moved[0]);
      markChanged("移动块");
      return true;
    }

    function moveBlocks(block, target, after) {
      return moveBlockRange(indexOf(block), groupEnd(block), target, after);
    }

    function moveTarget(b, direction) {
      if (!LIST_TYPES.has(b.t)) return adjacentBlock(direction > 0 ? state.blocks[groupEnd(b) - 1] : b, direction);
      const indent = Number(b.ind) || 0;
      let i = direction > 0 ? groupEnd(b) : indexOf(b) - 1;
      while (direction < 0 && i >= 0 && (Number(state.blocks[i].ind) || 0) > indent) i--;
      const target = state.blocks[i];
      if (target && (Number(target.ind) || 0) === indent && !elOf(target).hidden) return target;
      return null;
    }

    function removeBlock(b) {
      const i = indexOf(b);
      if (i < 0) return;
      releaseFold(b);
      state.blocks.splice(i, 1);
      if (!state.blocks.length) state.blocks.push({ id: nid(), t: "p", x: "" });
      renderAll();
    }

    function selectBlock(block) {
      const previous = state.selectedBlock && byId(state.selectedBlock);
      const previousRow = previous && elOf(previous);
      previousRow?.classList.remove("is-block-selected");
      previousRow?.querySelector("[data-handle]").setAttribute("aria-pressed", "false");
      state.selectedBlock = block?.id || null;
      if (!block) return;
      window.getSelection()?.removeAllRanges();
      paintSelection();
      hideBubble();
      const row = elOf(block);
      row.classList.add("is-block-selected");
      row.querySelector("[data-handle]").setAttribute("aria-pressed", "true");
    }

    function deleteBlock(block) {
      const next = adjacentBlock(block, 1, true) || adjacentBlock(block, -1, true);
      api.pushUndo("删除块", captureCaret() || { id: block.id, offset: 0 });
      closeMenu();
      removeBlock(block);
      if (next) focusBlock(next, "start");
      else api.focusEnd();
      markChanged();
    }

    function leaveFold(block, owner = containingFold(block)) {
      if (!owner) return false;
      const indent = !owner.foldId && owner.t === "toggleItem"
        ? Math.max(0, (Number(block.ind) || 0) - (Number(owner.ind) || 0)) : 0;
      const outer = containingFold(owner);
      if (outer) ownFoldChildren(outer);
      const ownerId = ownFoldChildren(owner);
      if (isFold(block)) ownFoldChildren(block);
      const destination = groupEnd(owner);
      const start = indexOf(block);
      const moved = state.blocks.splice(start, groupEnd(block) - start);
      for (const item of moved) {
        if (item.foldParent !== ownerId) continue;
        setFoldParent(item, owner.foldParent);
        if (indent) item.ind = Math.max(0, (Number(item.ind) || 0) - indent);
      }
      state.blocks.splice(destination - moved.length, 0, ...moved);
      renderAll();
      focusBlock(block, "start");
      markChanged("移出折叠区");
      return true;
    }

    function splitBlock(b, body) {
      if (b.foldId) {
        const parts = splitAtCaret(body);
        b.x = parts.left;
        b.open = true;
        renderOne(b);
        const child = state.blocks[indexOf(b) + 1];
        if (!parts.right && child?.foldParent === b.foldId && child.t === "p" && !child.x.trim()) {
          focusBlock(child, "start");
        } else {
          const paragraph = { t: "p", x: parts.right, foldParent: b.foldId };
          insertBlock(indexOf(b) + 1, paragraph);
          focusBlock(paragraph, "start");
        }
        markChanged();
        return;
      }
      const md = b.t === "code" ? codeText(body) : htmlToInline(body);
      const owner = b.t === "p" && !md.trim() && !b.comments?.length && foldOwner(b);
      if (owner && leaveFold(b, owner)) return;
      // 空的列表项/引用按回车，是想退出这个格式，而不是再起一个空条目
      if ((LIST_TYPES.has(b.t) || b.t === "quote") && !md.trim()) {
        b.t = "p";
        b.ind = 0;
        b.x = "";
        renderOne(b);
        focusBlock(b, "start");
        markChanged();
        return;
      }
      const parts = splitAtCaret(body);
      b.x = parts.left;
      renderOne(b);
      const nb = {
        id: nid(),
        t: LIST_TYPES.has(b.t) || b.t === "quote" ? b.t : "p",
        x: parts.right,
        ind: Number(b.ind) || 0,
      };
      if (HEADING_TYPES.has(b.t) || b.t === "toggle") {
        nb.t = "p";
        nb.ind = 0;
      }
      if (nb.t === "todo") nb.on = false;
      insertAfter(b, nb);
      focusBlock(nb, "start");
      markChanged();
    }

    function backspaceAtStart(b, body) {
      const info = caretInfo(body);
      if (!info || !info.atStart) return false;
      // 格式里的第一次退格：先退出格式（用户是在「撤销这个列表」，不是在删字）
      if (b.t !== "p") {
        releaseFold(b);
        delete b.open;
        b.t = "p";
        b.ind = 0;
        renderOne(b);
        focusBlock(b, "start");
        markChanged();
        return true;
      }
      const i = indexOf(b);
      if (i <= 0) return false;
      const prev = state.blocks[i - 1];
      if (prev.foldParent !== b.foldParent) return false;
      if (elOf(prev).hidden || prev.t === "code" || prev.t === "math" || prev.t === "divider") return false;
      prev.x = (prev.x || "") + (b.x || "");
      if (b.comments?.length) prev.comments = [...(prev.comments || []), ...b.comments];
      state.blocks.splice(i, 1);
      renderAll();
      focusBlock(prev, "end");
      markChanged();
      return true;
    }

    function shiftIndent(b, delta) {
      const group = state.blocks.slice(indexOf(b), b.foldId ? indexOf(b) + 1 : groupEnd(b));
      const indents = group.map((block) => (Number(block.ind) || 0) + delta);
      if (indents.some((indent) => indent < 0 || indent > 6)) return false;
      for (const [i, block] of group.entries()) {
        const indent = block.ind = indents[i];
        const el = elOf(block);
        el.dataset.ind = String(indent);
        el.style.marginLeft = indent ? `${indent * 1.35}em` : "";
      }
      renumber();
      applyCollapse();
      markChanged(delta > 0 ? "增加缩进" : "减少缩进");
      return true;
    }

    // ---- 选中文本的格式化
    // 全部走 DOM，不用 execCommand：它在 input/keydown 处理中途会被 Chrome 当成 no-op
    // （返回 true 但 DOM 一点没变），而这些命令又只在点击浮条时触发——两种时机混在一起，
    // 最容易出现「点了没反应，再点还是没反应」。
    const WRAP_TAG = { bold: "strong", italic: "em", underline: "u", strikeThrough: "s" };

    // 块内文字以 DOM 为准：浮条改完格式必须把结果同步回 b.x，
    // 否则 getBlocks()/自动保存拿到的还是改之前的文字，一次重绘就把格式抹掉了。
    function syncBlockFromDom(b) {
      if (!b) return;
      const el = elOf(b);
      if (!el) return;
      const body = el.querySelector(".ne-body, .ne-code");
      if (!body) return;
      b.x = b.t === "code" || b.t === "math" ? codeText(body) : htmlToInline(body);
    }

    function unwrapEl(el) {
      const parent = el.parentNode;
      if (!parent) return;
      while (el.firstChild) parent.insertBefore(el.firstChild, el);
      parent.removeChild(el);
    }

    const INLINE_FORMAT = "strong, b, em, i, u, s, del, strike, code, [data-hl]";
    const STYLE_SELECTORS = { bold: "strong, b", italic: "em, i", underline: "u", strikeThrough: "s", code: "code", hl: "[data-hl]" };

    // cloneContents omits ancestors shared by both endpoints. Restore those
    // wrappers so cutting a few characters from a bold phrase keeps its style.
    function cloneInlinePart(range, body) {
      let fragment = range.cloneContents();
      let parent = range.commonAncestorContainer;
      if (parent.nodeType !== 1) parent = parent.parentElement;
      while (parent && parent !== body) {
        const wrapper = parent.cloneNode(false);
        wrapper.append(fragment);
        fragment = document.createDocumentFragment();
        fragment.append(wrapper);
        parent = parent.parentElement;
      }
      return fragment;
    }

    function inlineSelection() {
      const selection = window.getSelection();
      if (!selection?.rangeCount || selection.isCollapsed) return [];
      const range = selection.getRangeAt(0).cloneRange();
      const first = blockEl(range.startContainer);
      const last = blockEl(range.endContainer);
      if (!host.contains(first) || !host.contains(last)) return [];
      for (const edge of ["start", "end"]) {
        const node = range[edge + "Container"];
        const chip = (node.nodeType === 1 ? node : node.parentElement)?.closest(".ne-chip");
        if (chip && edge === "start") range.setStartBefore(chip);
        if (chip && edge === "end") range.setEndAfter(chip);
      }
      const from = indexOf(byId(first.dataset.id));
      const to = indexOf(byId(last.dataset.id));
      return state.blocks.slice(from, to + 1).flatMap((block) => {
        const row = elOf(block);
        const body = row.querySelector(".ne-body:not(.ne-math-src)");
        if (row.hidden || !body) return [];
        const part = document.createRange();
        part.selectNodeContents(body);
        if (row === first && body.contains(range.startContainer)) part.setStart(range.startContainer, range.startOffset);
        if (row === last && body.contains(range.endContainer)) part.setEnd(range.endContainer, range.endOffset);
        return part.collapsed || !part.toString().replace(/\u200b/g, "") ? [] : [{ block, body, part }];
      });
    }

    function formatSelection(kind, color) {
      state.formatting = true;
      try {
        return applySelectionStyle(kind, color);
      } finally {
        state.formatting = false;
      }
    }

    function applySelectionStyle(kind, color) {
      const pieces = inlineSelection();
      if (!pieces.length) return false;
      const selector = STYLE_SELECTORS[kind];
      const updates = pieces.map(({ block, body, part }) => {
        const before = document.createRange();
        before.selectNodeContents(body);
        before.setEnd(part.startContainer, part.startOffset);
        const after = document.createRange();
        after.selectNodeContents(body);
        after.setStart(part.endContainer, part.endOffset);
        const selected = document.createElement("div");
        selected.append(cloneInlinePart(part, body));
        return { block, body, before: before.cloneContents(), selected, after: after.cloneContents() };
      });
      const tokens = (container) => {
        const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
          acceptNode(node) {
            if (node.nodeType === 1) return node.matches(".ne-chip") ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
            if (node.parentElement.closest(".ne-chip") || !node.data.replace(/\u200b/g, "").trim()) return NodeFilter.FILTER_SKIP;
            return NodeFilter.FILTER_ACCEPT;
          },
        });
        const found = [];
        while (walker.nextNode()) found.push(walker.currentNode);
        return found;
      };
      const allTokens = updates.flatMap(({ selected }) => tokens(selected)).filter((node) => kind !== "code" || node.nodeType === 3);
      const remove = selector && allTokens.length && allTokens.every((node) => {
        const mark = (node.nodeType === 1 ? node : node.parentElement).closest(selector);
        return mark && (kind !== "hl" || mark.dataset.hl === color);
      });
      if (kind === "code" && !allTokens.length) return false;
      const removeMarks = kind === "clear" || kind === "code" && !remove ? INLINE_FORMAT : selector;
      const original = captureCaret();
      let firstSelected, lastSelected;
      for (const { block, body, before, selected, after } of updates) {
        selected.querySelectorAll(removeMarks).forEach((mark) => {
          if (!mark.closest(".ne-chip")) unwrapEl(mark);
        });
        selected.normalize();
        if (kind === "code" && !remove) {
          for (const node of tokens(selected).filter((node) => node.nodeType === 3)) {
            const code = document.createElement("code");
            node.replaceWith(code);
            code.append(node);
          }
        } else if (kind !== "clear" && !remove && kind !== "code") {
          const wrapper = document.createElement(kind === "hl" ? "span" : WRAP_TAG[kind]);
          if (kind === "hl") {
            wrapper.className = "ne-hl ne-hl-" + color;
            wrapper.dataset.hl = color;
          }
          wrapper.append(...selected.childNodes);
          selected.append(wrapper);
        }
        firstSelected ||= selected.firstChild;
        lastSelected = selected.lastChild;
        body.replaceChildren(before, ...selected.childNodes, after);
        syncBlockFromDom(block);
      }
      if (firstSelected && lastSelected) {
        const next = document.createRange();
        next.setStartBefore(firstSelected);
        next.setEndAfter(lastSelected);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(next);
      }
      markChanged("文本格式", original);
      return true;
    }



    function blockEl(node) {
      let el = node?.nodeType === 1 ? node : node?.parentElement;
      while (el && el !== host) {
        if (el.classList && el.classList.contains("ne-blk")) return el;
        el = el.parentElement;
      }
      return null;
    }

    // ---- 块类型菜单 / 斜杠菜单
    const TYPE_GROUPS = [
      { label: "正文与标题", types: [
        ["p", "正文", "普通段落", "p zw paragraph text"],
        ["h1", "标题 1", "大标题", "1 h1 heading"],
        ["h2", "标题 2", "小节标题", "2 h2 heading"],
        ["h3", "标题 3", "小标题", "3 h3 heading"],
        ["toggle:1", "折叠标题 1", "可收起的大标题", "zd toggle heading h1"],
        ["toggle:2", "折叠标题 2", "可收起的小节标题", "zd toggle heading h2"],
        ["toggle:3", "折叠标题 3", "可收起的小标题", "zd toggle heading h3"],
      ] },
      { label: "列表", types: [
        ["bullet", "无序列表", "• 条目", "wx bullet list"],
        ["num", "有序列表", "1. 条目", "yx 编号 ordered numbered list"],
        ["todo", "待办", "可勾选", "db todo task checklist"],
        ["toggleItem", "折叠列表", "可收起的条目", "zd toggle list"],
      ] },
      { label: "引用、代码与公式", types: [
        ["quote", "引用", "引文或摘录", "yy quote"],
        ["callout", "标注", "突出显示重要内容", "bz callout note"],
        ["code", "代码块", "保留缩进", "dm code"],
        ["math", "公式块", "LaTeX", "gs math latex equation"],
        ["divider", "分割线", "分隔内容", "fg divider horizontal rule"],
      ] },
    ];
    const INSERT_TYPES = { label: "表格与附件", types: [
      ["table", "表格", "编辑行和列", "bg table"],
      ["image", "图片", "上传截图或照片", "tp image picture"],
      ["audio", "音频", "上传或录音", "ly audio record"],
      ["html", "HTML", "点击预览可编辑源码", "html preview"],
    ] };
    const blockGlyphs = {
      p: "¶", h1: "H1", h2: "H2", h3: "H3", "toggle:1": "▸1", "toggle:2": "▸2", "toggle:3": "▸3",
      bullet: "•", num: "1.", todo: "☑", toggleItem: "▸", quote: "❝", callout: "✦", code: "&lt;/&gt;",
      math: "∑", divider: "—", table: "▦", image: "▧", audio: "♫", html: "&lt; &gt;",
    };
    const isApple = /Mac|iPad|iPhone/.test(navigator.platform);
    const shortcut = (letter) => isApple ? "⌘" + letter : "Ctrl+" + letter;

    function activeType(block) {
      return block.t === "toggle" ? "toggle:" + headingLevel(block) : block.t;
    }

    function menuContains(target) {
      const menu = state.menu;
      return target instanceof Node && (menu?.el.contains(target) || menu?.sub?.el.contains(target));
    }

    function closeMenu(restoreFocus = false) {
      const menu = state.menu;
      if (!menu) return;
      closeConversion(menu);
      state.menu = null;
      menu.el.remove();
      menu.trigger?.setAttribute("aria-expanded", "false");
      menu.trigger?.removeAttribute("aria-controls");
      if (menu.mode === "slash") {
        for (const attr of ["aria-controls", "aria-activedescendant", "aria-autocomplete"]) {
          menu.source.removeAttribute(attr);
        }
      }
      if (restoreFocus && menu.trigger?.isConnected) menu.trigger.focus({ preventScroll: true });
    }

    function viewportBounds() {
      const visual = window.visualViewport;
      const x = visual?.offsetLeft || 0;
      const y = visual?.offsetTop || 0;
      return { left: x + 8, top: y + 8, right: x + (visual?.width || window.innerWidth) - 8,
        bottom: y + (visual?.height || window.innerHeight) - 8 };
    }

    function visibleInEditor(rect, viewport) {
      if (rect.bottom <= viewport.top || rect.top >= viewport.bottom ||
          rect.right <= viewport.left || rect.left >= viewport.right) return false;
      const port = options.writingSpace ? host.parentElement : null;
      if (!port || getComputedStyle(port).overflowY === "visible") return true;
      const bounds = port.getBoundingClientRect();
      return rect.bottom > bounds.top && rect.top < bounds.bottom;
    }

    function positionMenu(menu) {
      const { el, anchor, results } = menu;
      const bounds = viewportBounds();
      const { left, top, right, bottom } = bounds;
      const rect = anchor.getBoundingClientRect();
      if (!anchor.isConnected || !rect.height || !visibleInEditor(rect, bounds)) return closeMenu();
      el.style.width = `${Math.min(menu.mode === "actions" ? 244 : 280, right - left)}px`;
      const naturalHeight = Math.min(350, results.scrollHeight + el.offsetHeight - results.offsetHeight);
      const below = bottom - rect.bottom - 6;
      const above = rect.top - top - 6;
      const recommended = below < naturalHeight && above > below ? "above" : "below";
      const minimum = Math.min(110, naturalHeight);
      let placement = menu.placement || recommended;
      const [currentSide, otherSide] = placement === "above" ? [above, below] : [below, above];
      if (currentSide < minimum && otherSide > currentSide) placement = recommended;
      menu.placement = placement;
      el.dataset.placement = placement;
      const opensUp = placement === "above";
      const height = Math.min(naturalHeight, Math.max(opensUp ? above : below, minimum), bottom - top);
      el.style.maxHeight = `${height}px`;
      el.style.left = `${Math.max(left, Math.min(rect.left, right - el.offsetWidth))}px`;
      el.style.top = `${Math.max(top, Math.min(opensUp ? rect.top - 6 - el.offsetHeight : rect.bottom + 6, bottom - el.offsetHeight))}px`;
      if (menu.sub) positionConversion(menu);
    }

    function setMenuActive(menu, item, focus = false) {
      for (const button of menu.items) {
        const active = button === item;
        button.classList.toggle("is-active", active);
        if (menu.mode === "add" || menu.mode === "slash") button.setAttribute("aria-selected", String(active));
      }
      menu.active = item;
      if (menu.source) {
        if (item) menu.source.setAttribute("aria-activedescendant", item.id);
        else menu.source.removeAttribute("aria-activedescendant");
      }
      if (!item) return;
      if (focus) item.focus({ preventScroll: true });
      const bounds = menu.results.getBoundingClientRect();
      const rect = item.getBoundingClientRect();
      if (rect.top < bounds.top) menu.results.scrollTop += rect.top - bounds.top;
      else if (rect.bottom > bounds.bottom) menu.results.scrollTop += rect.bottom - bounds.bottom;
    }

    function matchMenuQuery(value, query) {
      const terms = query.normalize("NFKC").trim().toLowerCase().split(/\s+/).filter(Boolean);
      const text = value.toLowerCase();
      return terms.every((term) => text.includes(term));
    }

    function matchingTypes(groups, query) {
      return groups.map(({ label, types }) => ({
        label, types: types.filter(([, name, hint, keys]) => matchMenuQuery(`${name} ${hint} ${keys}`, query)),
      })).filter((group) => group.types.length);
    }

    function typeMenuMarkup(menu, groups) {
      const converting = menu.mode === "convert";
      return groups.map(({ label, types }) => `<div class="ne-menu-group" role="group" aria-label="${label}">
        <div class="ne-menu-head" aria-hidden="true">${label}</div>${types.map(([type, name, hint]) => {
          const selected = converting && activeType(menu.block) === type;
          const role = converting ? "menuitemradio" : "option";
          return `<button type="button" tabindex="-1" class="ne-menu-item${selected ? " is-current-type" : ""}"
            id="${menu.id}-${type.replace(":", "-")}" role="${role}"${converting ? ` aria-checked="${selected}"` : ""} data-pick="${type}" title="${hint}">
            <span class="ne-menu-glyph" aria-hidden="true">${blockGlyphs[type]}</span>
            <span class="ne-menu-label">${name}</span>${converting ? selected ? '<span class="ne-menu-check" aria-hidden="true">✓</span>' : "" :
              `<span class="ne-menu-hint">${hint}</span>`}</button>`;
        }).join("")}</div>`).join("");
    }

    function actionMenuMarkup(menu, query) {
      const groups = [...TYPE_GROUPS, INSERT_TYPES];
      const label = groups.flatMap((group) => group.types).find(([type]) => type === activeType(menu.block))?.[1] || "块";
      const actions = [
        [["convert", "转换成", "⇄", "", "转换 格式 类型 turn into"]],
        [["dup", "创建副本", "⧉", shortcut("D"), "复制 duplicate"],
         ["del", "删除", "×", "Del", "移除 delete"]],
        [["comment", "评论", "▤", shortcut(isApple ? "⇧M" : "Shift+M"), "comment"]],
      ];
      const typeMatch = matchingTypes(TYPE_GROUPS, query).length > 0;
      const markup = actions.map((group) => {
        const items = group.filter(([action, name, , , keys]) => matchMenuQuery(`${name} ${keys}`, query)
          || (action === "convert" && typeMatch)).map(([action, name, glyph, key]) =>
          `<button type="button" tabindex="-1" class="ne-menu-item${action === "del" ? " ne-menu-delete" : ""}"
            id="${menu.id}-${action}" role="menuitem" data-act="${action}"${action === "convert" ? ' aria-haspopup="menu" aria-expanded="false"' : ""}>
            <span class="ne-menu-glyph" aria-hidden="true">${glyph}</span><span class="ne-menu-label">${name}</span>
            ${action === "convert" ? '<span class="ne-menu-chevron" aria-hidden="true">›</span>' : `<kbd>${key}</kbd>`}</button>`).join("");
        return items ? `<div class="ne-menu-group" role="group">${items}</div>` : "";
      }).join("");
      return markup ? `<div class="ne-menu-current"><span>${label}</span></div>${markup}` : "";
    }

    function updateMenu(menu, query) {
      if (menu.query === query) return;
      if (menu.mode === "actions") closeConversion(menu);
      menu.query = query;
      const groups = menu.mode === "add" ? [...TYPE_GROUPS, INSERT_TYPES] : TYPE_GROUPS;
      const markup = menu.mode === "actions" ? actionMenuMarkup(menu, query) : typeMenuMarkup(menu, matchingTypes(groups, query));
      menu.results.innerHTML = markup;
      menu.empty.hidden = Boolean(markup);
      menu.items = [...menu.results.querySelectorAll(".ne-menu-item:not(:disabled)")];
      menu.results.scrollTop = 0;
      positionMenu(menu);
      setMenuActive(menu, menu.items[0]);
    }

    function positionConversion(menu) {
      const panel = menu.sub;
      const { left, top, right, bottom } = viewportBounds();
      const root = menu.el.getBoundingClientRect(), anchor = panel.trigger.getBoundingClientRect();
      const width = Math.min(242, right - left);
      const toRight = right - root.right >= width + 5;
      const toLeft = root.left - left >= width + 5;
      const stacked = !toRight && !toLeft;
      if (stacked && !panel.pinned) return closeConversion(menu);
      panel.el.dataset.stacked = String(stacked);
      menu.el.classList.toggle("is-obscured", stacked);
      panel.el.style.width = `${width}px`;
      panel.el.style.maxHeight = `${Math.min(440, bottom - top)}px`;
      panel.el.style.left = `${toRight ? root.right + 5 : toLeft ? root.left - width - 5 : Math.min(root.left, right - width)}px`;
      panel.el.style.top = `${Math.max(top, Math.min(stacked ? root.top : anchor.top, bottom - panel.el.offsetHeight))}px`;
    }

    function closeConversion(menu, restoreFocus = false) {
      clearTimeout(menu.subTimer);
      const panel = menu.sub;
      if (!panel) return;
      menu.sub = null;
      panel.el.remove();
      menu.el.classList.remove("is-obscured");
      panel.trigger.setAttribute("aria-expanded", "false");
      panel.trigger.removeAttribute("aria-controls");
      if (restoreFocus && panel.trigger.isConnected) panel.trigger.focus({ preventScroll: true });
    }

    function scheduleConversionClose(menu) {
      clearTimeout(menu.subTimer);
      if (menu.sub?.pinned) return;
      menu.subTimer = setTimeout(() => closeConversion(menu), 170);
    }

    function openConversion(menu, trigger, pinned = false, focus = false) {
      clearTimeout(menu.subTimer);
      if (menu.sub) {
        if (pinned) menu.sub.pinned = true;
        if (focus) setMenuActive(menu.sub, menu.sub.active, true);
        return;
      }
      const id = menu.id + "-convert";
      const el = document.createElement("div");
      el.className = "ne-menu ne-convert-menu";
      el.innerHTML = `<div class="ne-convert-heading"><button type="button" class="ne-menu-back" aria-label="返回块操作">‹</button>
        <span>转换成</span></div><div class="ne-menu-results" id="${id}" role="menu" aria-label="转换块类型"></div>`;
      const panel = menu.sub = { el, id, trigger, block: menu.block, mode: "convert", pinned, results: el.querySelector(".ne-menu-results") };
      let groups = matchingTypes(TYPE_GROUPS, menu.query);
      if (!groups.length) groups = TYPE_GROUPS;
      panel.results.innerHTML = typeMenuMarkup(panel, groups);
      panel.items = [...panel.results.querySelectorAll("[data-pick]")];
      trigger.setAttribute("aria-expanded", "true");
      trigger.setAttribute("aria-controls", id);
      document.body.append(el);
      positionConversion(menu);
      if (menu.sub !== panel) return;
      const selected = panel.items.find((item) => item.classList.contains("is-current-type")) || panel.items[0];
      setMenuActive(panel, selected, focus || el.dataset.stacked === "true");
      el.addEventListener("pointerenter", () => clearTimeout(menu.subTimer));
      el.addEventListener("pointerleave", () => scheduleConversionClose(menu));
      el.addEventListener("mousedown", (e) => { if (e.target.closest("button")) e.preventDefault(); });
      el.addEventListener("keydown", menuKeydown);
      el.addEventListener("click", (e) => {
        if (e.target.closest(".ne-menu-back")) closeConversion(menu, true);
        const item = e.target.closest("[data-pick]");
        if (item) chooseBlockType(menu, item.dataset.pick);
      });
    }

    function chooseBlockType(menu, type) {
      const b = menu.block, mode = menu.mode;
      api.pushUndo(mode === "add" ? "添加块" : "更改块类型");
      selectBlock(null);
      closeMenu();
      let target = b;
      const adding = mode === "add";
      const insertDivider = mode === "actions" && type === "divider" && b.t !== "divider";
      const firstChild = indexOf(b) + 1;
      const emptyParagraph = (block) => block?.t === "p" && !block.x.trim() && !block.comments?.length;
      if (adding && isFold(b) && (b.open !== false || state.revealed.has(b.id))) {
        const foldId = ownFoldChildren(b);
        const child = state.blocks[firstChild];
        if (child?.foldParent === foldId && emptyParagraph(child)) {
          target = child;
        } else {
          target = { t: "p", x: "", foldParent: foldId };
          insertBlock(firstChild, target);
        }
      } else {
        const owner = adding && containingFold(b);
        if (owner) ownFoldChildren(owner);
        if (insertDivider || (adding && !emptyParagraph(b))) {
          target = { t: "p", x: "", ind: Number(b.ind) || 0 };
          setFoldParent(target, b.foldParent);
          insertBlock(insertDivider || isFold(b) || LIST_TYPES.has(b.t) ? groupEnd(b) : firstChild, target);
          revealBlock(target);
        }
      }
      if (mode === "slash") {
        target.x = "";
        state.dismissedSlash = null;
      } else if (mode === "actions" && target === b && ["table", "image", "audio"].includes(b.t)) {
        target.x = blocksToMarkdown([b]);
      }
      applyType(target, type);
    }

    function duplicateBlock(b) {
      const end = groupEnd(b);
      api.pushUndo("创建块副本", { id: b.id, offset: 0 });
      const copies = state.blocks.slice(indexOf(b), end).map(({ comments, ...block }) => ({ ...block, id: nid() }));
      const foldIds = new Map(copies.filter(block => block.foldId).map(block => [block.foldId, nid()]));
      for (const block of copies) {
        if (block.foldId) block.foldId = foldIds.get(block.foldId);
        if (foldIds.has(block.foldParent)) block.foldParent = foldIds.get(block.foldParent);
      }
      insertBlocks(end, copies);
      selectBlock(copies[0]);
      elOf(copies[0]).querySelector("[data-handle]").focus();
      markChanged();
    }

    function openMenu(b, mode, anchor, { focusSearch = true } = {}) {
      closeMenu();
      hideBubble();
      const id = "ne-menu-" + nid();
      const el = document.createElement("div");
      const actions = mode === "actions";
      const trigger = mode === "slash" ? null : anchor;
      el.className = actions ? "ne-menu ne-action-menu" : "ne-menu";
      const searchLabel = actions ? "搜索操作" : "搜索块类型";
      el.innerHTML = (mode !== "slash" ? `<input type="search" class="ne-menu-search" aria-label="${searchLabel}"
        aria-controls="${id}"${actions ? "" : ' role="combobox" aria-autocomplete="list" aria-expanded="true"'}
        placeholder="${searchLabel}…" maxlength="60" autocomplete="off">` : "") +
        `<div id="${id}" class="ne-menu-results" role="${actions ? "menu" : "listbox"}" aria-label="${actions ? "块操作" : "块类型"}"></div>
         <div class="ne-menu-empty" role="status" hidden>${actions ? "没有匹配的操作" : "没有匹配的块类型"}</div>`;
      document.body.append(el);
      const source = mode === "slash" ? anchor : el.querySelector(".ne-menu-search");
      const menu = state.menu = {
        id, el, mode, block: b, anchor, trigger, source,
        results: el.querySelector(".ne-menu-results"), empty: el.querySelector(".ne-menu-empty"),
      };
      trigger?.setAttribute("aria-controls", id);
      trigger?.setAttribute("aria-expanded", "true");
      if (mode === "slash") {
        source.setAttribute("aria-controls", id);
        source.setAttribute("aria-autocomplete", "list");
      }
      updateMenu(menu, "");
      if (mode !== "slash" && state.menu === menu) {
        if (focusSearch) source.focus({ preventScroll: true });
        const filter = (e) => { if (!e.isComposing) updateMenu(menu, source.value); };
        source.addEventListener("input", filter);
        source.addEventListener("compositionend", filter);
      }
      el.addEventListener("mousedown", (e) => {
        if (e.target.closest("button")) e.preventDefault();
      });
      if (actions) {
        el.addEventListener("pointerover", (e) => {
          const trigger = e.target.closest('[data-act="convert"]');
          if (trigger && e.pointerType !== "touch" && !trigger.contains(e.relatedTarget)) openConversion(menu, trigger);
        });
        el.addEventListener("pointerout", (e) => {
          const trigger = e.target.closest('[data-act="convert"]');
          if (trigger && !trigger.contains(e.relatedTarget)) scheduleConversionClose(menu);
        });
      }
      el.addEventListener("keydown", menuKeydown);
      el.addEventListener("click", (e) => {
        const pick = e.target.closest("[data-pick]");
        const act = e.target.closest("[data-act]");
        if (pick) chooseBlockType(menu, pick.dataset.pick);
        else if (act?.dataset.act === "convert") {
          if (menu.sub?.pinned) closeConversion(menu, true);
          else openConversion(menu, act, true, e.detail === 0);
        } else if (act?.dataset.act === "dup") {
          closeMenu(true);
          duplicateBlock(b);
        } else if (act?.dataset.act === "del") deleteBlock(b);
        else if (act?.dataset.act === "comment") openComments(b);
      });
    }

    function blockShortcuts(e) {
      const block = state.selectedBlock && byId(state.selectedBlock);
      if (!block || e.isComposing || e.defaultPrevented) return false;
      const mod = e.ctrlKey || e.metaKey;
      const key = e.key.toLowerCase();
      if (mod && key === "d" && !e.shiftKey && !e.altKey) {
        closeMenu();
        duplicateBlock(block);
      } else if (mod && e.shiftKey && key === "m" && !e.altKey) openComments(block);
      else if (e.altKey && !mod && (key === "arrowup" || key === "arrowdown") &&
               !e.target.closest("input, textarea")) {
        const down = key === "arrowdown", target = moveTarget(block, down ? 1 : -1);
        if (!target) return false;
        closeMenu();
        moveBlocks(block, target, down);
        elOf(block).querySelector("[data-handle]").focus({ preventScroll: true });
      } else return false;
      e.preventDefault();
      return true;
    }

    function menuKeydown(e) {
      const menu = state.menu;
      if (!menu || e.isComposing || e.keyCode === 229 || e.defaultPrevented) return false;
      const panel = menu.sub?.el.contains(e.target) ? menu.sub : menu;
      const { items } = panel;
      const active = items.includes(document.activeElement) ? document.activeElement : panel.active;
      if (blockShortcuts(e)) return true;
      if ((e.key === "Escape" && menu.sub) || (e.key === "ArrowLeft" && panel === menu.sub)) {
        closeConversion(menu, true);
        e.stopPropagation();
      } else if (e.key === "Escape") {
        if (menu.mode === "slash") state.dismissedSlash = menu.block.id;
        closeMenu(true);
        e.stopPropagation();
      } else if (e.key === "Tab") {
        closeMenu(true);
        return true;
      } else if (e.altKey || e.ctrlKey || e.metaKey) {
        return historyKeydown(e);
      } else if (e.key === "ArrowRight" && active?.dataset.act === "convert") {
        openConversion(menu, active, true, true);
      } else if (e.key === "ArrowDown" || e.key === "ArrowUp" ||
                 (panel === menu.sub && (e.key === "Home" || e.key === "End"))) {
        if (items.length) {
          const i = items.indexOf(active);
          let next = (i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
          if (e.key === "Home") next = 0;
          if (e.key === "End") next = items.length - 1;
          setMenuActive(panel, items[next], panel === menu.sub || !panel.source || document.activeElement !== panel.source);
        }
      } else if ((e.key === "Enter" || (e.key === " " && document.activeElement === active)) && !e.shiftKey && active) {
        active.click();
      } else return false;
      e.preventDefault();
      return true;
    }

    function applyType(b, t, editMath = true) {
      // `toggle:2` 这种写法带级别：同一个折叠标题换档时不必先换成正文再换回来
      let lvl = 0;
      const m = /^toggle:([123])$/.exec(String(t || ""));
      if (m) {
        t = "toggle";
        lvl = Number(m[1]);
      }
      const previousLevel = headingLevel(b);
      const folding = t === "toggle" || t === "toggleItem";
      const converting = t === "toggle" && HEADING_TYPES.has(b.t) || t === "toggleItem" && LIST_TYPES.has(b.t);
      const newFold = folding && !b.foldId && b.t !== t && !converting;
      if (!folding) {
        releaseFold(b);
        delete b.open;
      }
      b.t = t;
      if (t === "todo") b.on = Boolean(b.on);
      if (t === "table") b.cells = tableCells(b.cells);
      if (t === "toggle") b.lvl = lvl || (previousLevel <= 3 ? previousLevel : 3);
      if (t !== "toggle") delete b.lvl;
      if (!LIST_TYPES.has(t) && t !== "quote") b.ind = 0;
      if (newFold) {
        b.foldId = nid();
        b.open = true;
        insertBlock(indexOf(b) + 1, { t: "p", x: "", foldParent: b.foldId });
      }
      if (t === "divider") {
        b.x = "";
        renderOne(b);
        const nb = { id: nid(), t: "p", x: "" };
        setFoldParent(nb, b.foldParent);
        state.blocks.splice(indexOf(b) + 1, 0, nb);
        renderAll();
        focusBlock(nb, "start");
      } else {
        renderOne(b);
        if (t === "table") elOf(b).querySelector("[data-cell]").focus();
        else if (t === "html" || t === "image" || t === "audio") elOf(b).querySelector("[data-embedded]").focus();
        else focusBlock(b, "end", editMath);
      }
      markChanged();
    }

    // ---- 选中文本浮条
    function buildBubble() {
      const el = document.createElement("div");
      el.className = "ne-bubble";
      el.hidden = true;
      el.innerHTML = `
        <button type="button" class="ne-b-btn" data-cmd="bold" title="加粗 Ctrl+B"><b>B</b></button>
        <button type="button" class="ne-b-btn" data-cmd="italic" title="斜体 Ctrl+I"><i>I</i></button>
        <button type="button" class="ne-b-btn" data-cmd="underline" title="下划线 Ctrl+U"><u>U</u></button>
        <button type="button" class="ne-b-btn" data-cmd="strikeThrough" title="删除线"><s>S</s></button>
        <span class="ne-b-sep"></span>
        ${HL_COLORS.map(
          (c) => `<button type="button" class="ne-b-dot ne-hl-${c}" data-color="${c}" title="标色：${HL_LABEL[c]}"></button>`
        ).join("")}
        <span class="ne-b-sep"></span>
        <button type="button" class="ne-b-btn" data-code="1" title="行内代码"><code>&lt;/&gt;</code></button>
        <button type="button" class="ne-b-btn" data-clear="1" title="清除格式">⌫</button>
        <span class="ne-b-sep"></span>
        <button type="button" class="ne-b-ai ne-b-copy" data-copy-selection="1">复制选区</button>
        ${options.onPolishSelection ? '<button type="button" class="ne-b-ai" data-ai="1">✨ 排版选中</button>' : ""}`;
      document.body.appendChild(el);
      el.addEventListener("mousedown", (e) => e.preventDefault());
      el.addEventListener("click", async (e) => {
        const cmd = e.target.closest("[data-cmd]");
        const color = e.target.closest("[data-color]");
        const code = e.target.closest("[data-code]");
        const clear = e.target.closest("[data-clear]");
        const ai = e.target.closest("[data-ai]");
        if (e.target.closest("[data-copy-selection]")) {
          const text = api.getSelection()?.md;
          if (!text) return;
          try {
            await navigator.clipboard.writeText(text);
            options.toast?.("已复制选区");
            hideBubble();
          } catch (_err) {
            options.toast?.("请用 Ctrl/Cmd+C 复制选区");
          }
          return;
        }
        if (cmd) formatSelection(cmd.dataset.cmd);
        else if (color) formatSelection("hl", color.dataset.color);
        else if (code) formatSelection("code");
        else if (clear) formatSelection("clear");
        else if (ai && options.onPolishSelection) {
          const range = api.getSelection();
          if (range) options.onPolishSelection(range);
        }
        if (cmd || color || code || clear) updateBubble();
        else hideBubble();
      });
      return el;
    }

    function hideBubble() {
      if (state.bubble) state.bubble.hidden = true;
    }

    function updateBubble() {
      if (!state.bubble) return;
      if (state.menu || state.drag?.active || state.textDrag) return hideBubble();
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount || sel.isCollapsed) {
        paintSelection();
        hideBubble();
        return;
      }
      const r = sel.getRangeAt(0);
      if (!host.contains(r.startContainer) || !host.contains(r.endContainer)) {
        paintSelection();
        hideBubble();
        return;
      }
      state.bubble.classList.toggle("is-multi", blockEl(r.startContainer) !== blockEl(r.endContainer));
      const canFormat = inlineSelection().length > 0;
      state.bubble.querySelectorAll("[data-cmd], [data-color], [data-code], [data-clear]").forEach((button) => {
        button.disabled = !canFormat;
      });
      paintSelection(r);
      const rect = r.getBoundingClientRect();
      const bounds = viewportBounds();
      const { left: minX, top: minY, right: maxX, bottom: maxY } = bounds;
      if ((!rect.width && !rect.height) || !visibleInEditor(rect, bounds)) {
        hideBubble();
        return;
      }
      state.bubble.hidden = false;
      state.bubble.style.maxWidth = `${maxX - minX}px`;
      const box = state.bubble.getBoundingClientRect();
      const above = rect.top - box.height - 8;
      const below = rect.bottom + 8;
      const left = Math.max(minX, Math.min(rect.left + rect.width / 2 - box.width / 2, maxX - box.width));
      const top = above >= minY ? above : Math.max(minY, Math.min(below, maxY - box.height));
      state.bubble.style.left = `${left}px`;
      state.bubble.style.top = `${top}px`;
    }

    // ---- 事件
    function openComments(block) {
      closeMenu();
      selectBlock(null);
      const dialog = document.createElement("dialog");
      dialog.className = "learn-modal ne-comment-dialog";
      dialog.setAttribute("aria-label", "块评论");
      dialog.innerHTML = `<div class="ne-dialog-heading"><h2>评论</h2>
        <button type="button" class="btn" data-close-dialog aria-label="关闭评论">关闭</button></div>
        <p class="ne-comment-context"></p><ol class="ne-comment-list" aria-label="已有评论"></ol>
        <form class="ne-comment-form"><textarea aria-label="写评论" placeholder="写一条评论…" rows="3" maxlength="2000" required></textarea>
          <button type="submit" class="btn primary">添加评论</button></form>`;
      const list = dialog.querySelector("ol"), entry = dialog.querySelector("textarea");
      dialog.querySelector(".ne-comment-context").textContent = String(block.x || "").replace(/\s+/g, " ").slice(0, 90) || "当前块";
      const render = () => {
        const comments = block.comments || [];
        list.innerHTML = comments.map((comment, i) => `<li>
          <div><time>${comment.created ? esc(new Date(comment.created).toLocaleString("zh-CN")) : ""}</time>
          <button type="button" class="link-btn" data-remove-comment="${i}" aria-label="删除第 ${i + 1} 条评论">删除</button></div>
          <p>${esc(comment.text)}</p></li>`).join("");
        list.hidden = !comments.length;
      };
      const update = (comments, label) => {
        api.pushUndo(label, { id: block.id, offset: 0 });
        block.comments = comments;
        renderOne(block);
        markChanged();
        render();
      };
      dialog.querySelector("form").onsubmit = (e) => {
        e.preventDefault();
        const value = entry.value.trim();
        if (!value || !state.blocks.includes(block)) return;
        update([...(block.comments || []), { text: value, created: Date.now() }], "添加评论");
        entry.value = "";
        entry.focus();
      };
      list.onclick = (e) => {
        const button = e.target.closest("[data-remove-comment]");
        if (!button || !state.blocks.includes(block)) return;
        update(block.comments.filter((_, i) => i !== Number(button.dataset.removeComment)), "删除评论");
        entry.focus();
      };
      dialog.querySelector("[data-close-dialog]").onclick = () => dialog.close();
      dialog.addEventListener("close", () => {
        dialog.remove();
        elOf(block)?.querySelector("[data-block-comments], [data-handle]")?.focus({ preventScroll: true });
      }, { once: true });
      document.body.append(dialog);
      render();
      dialog.showModal();
      entry.focus();
    }

    function uploadNoteMedia(block, file, status) {
      const task = saveNoteMedia(block, file, status);
      state.uploads.add(task);
      const remove = () => state.uploads.delete(task);
      task.then(remove, remove);
      notifyChange();
      return task;
    }

    async function saveNoteMedia(block, file, status) {
      const limit = block.t === "image" ? 6 * 1024 * 1024 : AUDIO_LIMIT;
      status.hidden = false;
      if (!file.size || file.size > limit) {
        status.textContent = `请选择非空文件，最大 ${limit / 1024 / 1024} MB。`;
        return false;
      }
      const form = new FormData();
      form.append("kind", block.t);
      form.append("file", file);
      status.textContent = "正在上传…";
      try {
        const { fileRel } = await uploadForm("/api/notes/media", form);
        if (!mediaUrl(fileRel)) throw new Error("未收到有效的附件地址。");
        if (!state.blocks.includes(block)) throw new Error("原附件块已关闭，未写入当前笔记。");
        api.pushUndo("添加笔记附件", { id: block.id, offset: 0 });
        block.fileRel = fileRel;
        if (!block.x.trim()) block.x = file.name.slice(0, 200);
        renderOne(block);
        markChanged();
        return true;
      } catch (error) {
        status.textContent = error.message || "上传失败，请重试。";
        return false;
      }
    }

    function pasteImageBlocks(block, files) {
      if (!block) return;
      if (state.menu) closeMenu();
      api.pushUndo("粘贴图片", captureCaret() || { id: block.id, offset: 0 });
      const reuse = (block.t === "p" && !block.x.trim() && !block.comments?.length) ||
        (block.t === "image" && !mediaUrl(block.fileRel));
      const inserts = files.map(() => ({ t: "image", x: "", id: nid() }));
      if (reuse) {
        block.t = "image";
        renderOne(block);
        inserts[0] = block;
      }
      const additions = reuse ? inserts.slice(1) : inserts;
      for (const addition of additions) setFoldParent(addition, block.foldParent);
      if (additions.length) insertBlocks(reuse ? indexOf(block) + 1 : groupEnd(block), additions);
      if (reuse) elOf(block).querySelector('[data-embedded="upload"]').focus({ preventScroll: true });
      markChanged();
      files.forEach((file, i) => uploadNoteMedia(inserts[i], file, elOf(inserts[i]).querySelector(".ne-embedded-status")));
    }

    function showImageWidth(button, width) {
      button.setAttribute("aria-valuenow", String(width));
      button.setAttribute("aria-valuetext", width + "%");
      button.closest(".ne-image-preview").style.setProperty("--ne-image-width", width + "%");
    }

    function commitImageWidth(block, width, button) {
      if (width === imageWidth(block.width)) return;
      api.pushUndo("调整图片宽度", { id: block.id, offset: 0 });
      block.width = width;
      showImageWidth(button, width);
      markChanged();
    }

    function beginImageResize(event, button) {
      const preview = button.closest(".ne-image-preview"), block = byId(preview.closest(".ne-blk").dataset.id);
      const size = preview.parentElement.clientWidth;
      if (!size || !block) return;
      event.preventDefault();
      const startX = event.clientX, start = imageWidth(block.width), pointer = event.pointerId;
      const widthAt = (x) => imageWidth(start + 100 * (x - startX) / size);
      const update = (e) => { if (e.pointerId === pointer) showImageWidth(button, widthAt(e.clientX)); };
      const finish = (e) => {
        if (e.pointerId !== pointer) return;
        button.removeEventListener("pointermove", update);
        button.removeEventListener("pointerup", finish);
        button.removeEventListener("pointercancel", finish);
        button.removeEventListener("lostpointercapture", finish);
        if (e.type === "pointerup" && state.blocks.includes(block)) {
          const next = widthAt(e.clientX);
          showImageWidth(button, next);
          commitImageWidth(block, next, button);
        } else showImageWidth(button, start);
      };
      button.setPointerCapture(pointer);
      button.addEventListener("pointermove", update);
      button.addEventListener("pointerup", finish);
      button.addEventListener("pointercancel", finish);
      button.addEventListener("lostpointercapture", finish);
    }

    function openRecorder(block) {
      if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
        toast("当前浏览器无法录音，可以上传已有音频。");
        return;
      }
      const dialog = document.createElement("dialog");
      dialog.className = "learn-modal ne-record-dialog";
      dialog.setAttribute("aria-label", "录音");
      dialog.innerHTML = `<div class="ne-dialog-heading"><h2>录音</h2><button type="button" class="btn" data-cancel>关闭</button></div>
        <p role="status">录音会使用麦克风。</p><audio controls hidden></audio>
        <div class="ne-embedded-actions"><button type="button" class="btn primary" data-start>开始录音</button>
        <button type="button" class="btn" data-stop hidden>停止录音</button>
        <button type="button" class="btn primary" data-upload hidden>保存录音</button></div>`;
      const status = dialog.querySelector("[role=status]"), preview = dialog.querySelector("audio");
      const start = dialog.querySelector("[data-start]"), stop = dialog.querySelector("[data-stop]");
      const save = dialog.querySelector("[data-upload]"), cancel = dialog.querySelector("[data-cancel]");
      let stream, recorder, timer, pending, objectUrl;
      const release = () => {
        clearInterval(timer);
        stream?.getTracks().forEach((track) => track.stop());
      };
      const stopRecording = () => { if (recorder?.state === "recording") recorder.stop(); };
      start.onclick = async () => {
        start.disabled = true;
        try {
          stream = await navigator.mediaDevices.getUserMedia({ audio: true });
          if (!dialog.open) return release();
          const mimeType = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"]
            .find((type) => MediaRecorder.isTypeSupported(type));
          recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
          const chunks = [];
          let bytes = 0;
          recorder.ondataavailable = (e) => {
            if (!e.data.size) return;
            chunks.push(e.data);
            bytes += e.data.size;
            if (bytes > AUDIO_LIMIT - 128 * 1024) stopRecording();
          };
          recorder.onerror = () => {
            release();
            status.textContent = "录音中断，请重新开始。";
            start.hidden = false;
            start.disabled = false;
            stop.hidden = true;
          };
          recorder.onstop = () => {
            release();
            if (!dialog.open) return;
            const type = recorder.mimeType || chunks[0]?.type || "audio/webm";
            const ext = type.includes("mp4") ? "m4a" : type.includes("ogg") ? "ogg" : "webm";
            pending = new File(chunks, `录音.${ext}`, { type });
            if (objectUrl) URL.revokeObjectURL(objectUrl);
            preview.src = objectUrl = URL.createObjectURL(pending);
            preview.hidden = !pending.size;
            stop.hidden = true;
            save.hidden = !pending.size;
            start.hidden = Boolean(pending.size);
            start.disabled = false;
            status.textContent = pending.size ? "录音已停止，可以先试听再保存。" : "没有录到音频，请重试。";
            (pending.size ? save : start).focus();
          };
          recorder.start(1000);
          const started = Date.now();
          status.textContent = "正在录音 0:00";
          start.hidden = true;
          stop.hidden = false;
          stop.focus();
          timer = setInterval(() => {
            const seconds = Math.floor((Date.now() - started) / 1000);
            status.textContent = `正在录音 ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
            if (seconds >= 15 * 60) stopRecording();
          }, 1000);
        } catch {
          release();
          start.disabled = false;
          status.textContent = "无法使用麦克风，请检查浏览器权限。";
        }
      };
      stop.onclick = stopRecording;
      save.onclick = async () => {
        if (!pending) return;
        save.disabled = cancel.disabled = true;
        if (await uploadNoteMedia(block, pending, status)) dialog.close();
        else save.disabled = cancel.disabled = false;
      };
      cancel.onclick = () => dialog.close();
      dialog.addEventListener("cancel", (e) => { if (save.disabled) e.preventDefault(); });
      dialog.addEventListener("close", () => {
        stopRecording();
        release();
        if (objectUrl) URL.revokeObjectURL(objectUrl);
        dialog.remove();
        elOf(block)?.querySelector('[data-embedded="record"]')?.focus({ preventScroll: true });
      }, { once: true });
      document.body.append(dialog);
      dialog.showModal();
      start.focus();
    }

    function handleEmbeddedClick(button, block) {
      const action = button.dataset.embedded;
      const row = elOf(block);
      if (action === "upload") row.querySelector("[data-note-media]").click();
      else if (action === "record") openRecorder(block);
      else if (action === "edit-html" || action === "show-html") {
        const editing = action === "edit-html";
        const box = button.closest(".ne-html"), source = box.querySelector("[data-html-source]");
        const viewer = box.querySelector(".ne-html-read"), done = box.querySelector(".ne-html-done");
        viewer.hidden = editing;
        source.hidden = done.hidden = !editing;
        if (editing) source.focus();
        else {
          renderHtmlPreview(box, block.x);
          viewer.querySelector("button").focus();
        }
      } else {
        const cells = tableCells(block.cells);
        const selected = state.tableFocus?.id === block.id ? state.tableFocus : null;
        const i = Math.min(selected?.i ?? cells.length - 1, cells.length - 1);
        const j = Math.min(selected?.j ?? cells[0].length - 1, cells[0].length - 1);
        if (action === "row") cells.splice(i + 1, 0, Array(cells[0].length).fill(""));
        else if (action === "column") cells.forEach((line) => line.splice(j + 1, 0, ""));
        else if (action === "remove-row") cells.splice(i, 1);
        else if (action === "remove-column") cells.forEach((line) => line.splice(j, 1));
        else if (action === "table-header") block.header = block.header === false;
        else return;
        api.pushUndo("调整表格", { id: block.id, offset: 0 });
        block.cells = cells;
        renderOne(block);
        const updated = elOf(block);
        const r = Math.min(i + (action === "row" ? 1 : 0), cells.length - 1);
        const c = Math.min(j + (action === "column" ? 1 : 0), cells[0].length - 1);
        if (action === "table-header") updated.querySelector('[data-embedded="table-header"]').focus();
        else updated.querySelector(`[data-cell="${r}:${c}"]`).focus();
        markChanged();
      }
    }

    function onEmbeddedInput(e) {
      const input = e.target.closest("[data-cell], [data-caption], [data-html-source]");
      if (!input) return false;
      if (e.isComposing) return true;
      const block = byId(input.closest(".ne-blk").dataset.id);
      if (!block) return true;
      if (input.hasAttribute("data-cell")) {
        const [i, j] = input.dataset.cell.split(":").map(Number);
        const cells = tableCells(block.cells);
        cells[i][j] = input.value;
        block.cells = cells;
      } else {
        block.x = input.value;
        if (input.hasAttribute("data-caption")) {
          const image = elOf(block).querySelector("img");
          if (image) image.alt = input.value || "笔记图片";
        }
      }
      markChanged("编辑块", null, e.inputType);
      return true;
    }

    function onInput(e) {
      if (onEmbeddedInput(e)) return;
      const body = e.target.closest(".ne-body, .ne-code");
      if (!body) return;
      // 只认还挂在编辑器里的元素：换块类型时 renderOne 会整个替换掉旧元素，
      // 旧元素在移除瞬间还会派发一次 input/blur，读它等于把旧文字写回 b.x。
      if (!host.contains(body)) return;
      const blkEl = body.closest(".ne-blk");
      const b = byId(blkEl.dataset.id);
      if (!b) return;
      if (e.isComposing) return;

      if (state.menu?.mode === "slash" && state.menu.block !== b) closeMenu();
      if (body.classList.contains("ne-body") && applyBlockRule(b, body)) return;

      const isCode = b.t === "code";
      const isMath = b.t === "math";

      if (!isCode && !isMath && applyInlineRules(body)) {
        b.x = htmlToInline(body);
        if (state.menu?.mode === "slash") closeMenu();
        markChanged("输入", null, e.inputType);
        return;
      }
      b.x = isCode || isMath ? codeText(body) : htmlToInline(body);
      if (isMath) updateMathPreview(b);
      if (!isCode && !isMath) maybeOpenSlash(b, body);
      markChanged("输入", null, e.inputType);
    }

    function maybeOpenSlash(b, body) {
      // 列表项/引用里也要能打 /：正写着条目突然想插一个代码块是很自然的事，
      // 只允许正文块会逼人先退出列表、插完再缩进回来。
      const allowed = b.t === "p" || LIST_TYPES.has(b.t) || b.t === "quote";
      const match = allowed && /^[\/／]([^\n]{0,60})$/.exec(b.x);
      const menu = state.menu?.mode === "slash" ? state.menu : null;
      if (!match) {
        if (menu) closeMenu();
        if (state.dismissedSlash === b.id) state.dismissedSlash = null;
      } else if (menu) {
        updateMenu(menu, match[1]);
      } else if (state.dismissedSlash !== b.id && !match[1]) {
        openMenu(b, "slash", body);
      }
    }

    function historyKeydown(e) {
      if (!(e.ctrlKey || e.metaKey) || e.altKey || e.target.closest("input, textarea, select")) return false;
      const key = e.key.toLowerCase();
      if (key !== "z" && key !== "y") return false;
      e.preventDefault();
      if (key === "y" || e.shiftKey) api.redo();
      else api.undo();
      return true;
    }

    function onKeydown(e) {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || (e.key === "Enter" && (e.ctrlKey || e.metaKey)) || menuKeydown(e)) return;
      if (e.target.matches("[data-cell]") && e.key === "Enter" && !e.altKey) {
        const [i, j] = e.target.dataset.cell.split(":").map(Number);
        e.target.closest(".ne-table").querySelector(`[data-cell="${i + (e.shiftKey ? -1 : 1)}:${j}"]`)?.focus();
        e.preventDefault();
        return;
      }
      if (e.target.matches("[data-html-source]") && e.key === "Escape") {
        e.target.parentElement.querySelector('[data-embedded="show-html"]').click();
        e.stopPropagation();
        e.preventDefault();
        return;
      }
      if (e.target.matches("[data-image-resize]") && ["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) {
        const resize = e.target, block = byId(resize.closest(".ne-blk").dataset.id);
        const next = e.key === "Home" ? 20 : e.key === "End" ? 100 : imageWidth(imageWidth(block.width) + (e.key === "ArrowRight" ? 5 : -5));
        commitImageWidth(block, next, resize);
        e.preventDefault();
        return;
      }
      if (historyKeydown(e)) return;
      if (blockShortcuts(e)) return;
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.target.closest("input, textarea, select")) {
        const key = e.key.toLowerCase();
        const command = { b: "bold", i: "italic", u: "underline" }[key];
        if (command && formatSelection(command)) {
          e.preventDefault();
          return;
        }
      }
      state.nextEdit = { caret: captureCaret() };
      if (e.key === "Escape" && state.drag) finishDrag();
      if (e.key === "Escape" && state.selectedBlock) {
        const block = byId(state.selectedBlock);
        selectBlock(null);
        focusBlock(block, "start");
        e.preventDefault();
        e.stopPropagation();
        return;
      }

      const body = e.target.closest(".ne-body, .ne-code, .ne-math-preview");
      if (!body) return;
      const blkEl = body.closest(".ne-blk");
      const b = byId(blkEl.dataset.id);
      if (!b) return;
      const deleting = e.key === "Delete" || e.key === "Backspace";
      if (deleting && !e.altKey && !e.ctrlKey && !e.metaKey &&
          window.getSelection()?.isCollapsed && !String(b.x || "").trim()) {
        if (!e.shiftKey && leaveFold(b)) {
          e.preventDefault();
          return;
        }
        if (e.key === "Delete") {
          e.preventDefault();
          if (state.blocks.length > 1) deleteBlock(b);
          return;
        }
      }
      const isMathPreview = body.classList.contains("ne-math-preview");
      if (isMathPreview && e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
      if (b.t === "math" && e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        const math = body.closest(".ne-math");
        setMathEditing(math, false);
        math.querySelector(".ne-math-preview").focus();
        return;
      }

      // Ctrl/Cmd+Shift+1/2/3：把当前块设成对应级别的折叠标题。
      // 换档时不想为了「从 3 级升到 1 级」先去菜单里挑一次类型，所以给条直路。
      // 用 e.code 而不是 e.key：Shift+1 在美式键盘上 e.key 是 "!"。
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && /^Digit[123]$/.test(e.code)) {
        e.preventDefault();
        applyType(b, "toggle:" + e.code.slice(-1));
        return;
      }

      if (e.key === "Enter") {
        const selected = editorSelection();
        if (selected && selected.from !== selected.to) {
          e.preventDefault();
          replaceSelection(selected, [], { deleting: true, text: e.shiftKey ? "\n" : "", split: !e.shiftKey });
          return;
        }
        if (b.t === "code" || b.t === "math" || e.shiftKey) {
          e.preventDefault();
          insertLineBreak();
          syncBlockFromDom(b);
          if (b.t === "math") updateMathPreview(b);
          markChanged();
          return;
        }
        e.preventDefault();
        splitBlock(b, body);
        return;
      }
      if (e.key === "Backspace" && !e.ctrlKey && !e.metaKey) {
        if (b.t !== "code" && b.t !== "math" && backspaceAtStart(b, body)) e.preventDefault();
        return;
      }
      if (e.key === "Tab" && !e.ctrlKey && !e.metaKey && (LIST_TYPES.has(b.t) || b.t === "quote")) {
        if (shiftIndent(b, e.shiftKey ? -1 : 1)) e.preventDefault();
        return;
      }
      if (e.key === "ArrowUp" || e.key === "ArrowDown") {
        if (e.shiftKey) return;
        const info = isMathPreview ? { atStart: true, atEnd: true } : caretInfo(body);
        if (!info) return;
        const down = e.key === "ArrowDown";
        if (!down && info.atStart || down && info.atEnd) {
          const next = adjacentBlock(b, down ? 1 : -1, true);
          if (next) {
            e.preventDefault();
            focusBlock(next, down ? "start" : "end");
          } else if (down && (b.t === "code" || b.t === "math")) {
            // 代码/公式块里回车是换行，没有「按回车跳出」这条路；
            // 到最后一行再按下箭头就给他一个新段落，否则人就被困在代码块里了。
            e.preventDefault();
            const nb = { t: "p", x: "" };
            insertBlock(state.blocks.length, nb);
            revealBlock(nb);
            focusBlock(nb, "start");
            markChanged();
          }
        }
        return;
      }
      if (e.key === "/" && b.t === "p") {
        // 斜杠菜单在 input 里开（那时字符已经落进 DOM），这里不动
        return;
      }
    }

    function onPaste(e) {
      const body = e.target.closest(".ne-body, .ne-code");
      const clip = e.clipboardData || window.clipboardData;
      if (!clip) return;
      const row = e.target.closest(".ne-blk");
      const images = Array.from(clip.items || []).filter((item) => item.kind === "file" && item.type.startsWith("image/"))
        .map((item) => item.getAsFile()).filter(Boolean);
      if (!images.length) images.push(...Array.from(clip.files || []).filter((file) => file.type.startsWith("image/")));
      if (images.length && row && !e.target.matches("[data-html-source]")) {
        e.preventDefault();
        pasteImageBlocks(byId(row.dataset.id), images);
        return;
      }
      if (e.target.matches("[data-cell]")) {
        const text = clip.getData("text/plain").replace(/\r\n?/g, "\n");
        if (text.includes("\t") || text.trimEnd().includes("\n")) {
          e.preventDefault();
          pasteTableRange(byId(row.dataset.id), e.target, text);
        }
        return;
      }
      if (!body) return;
      e.preventDefault();
      const text = clip.getData("text/plain").replace(/\r\n?/g, "\n");
      if (!text) return;
      if (state.menu?.mode === "slash") closeMenu();
      const blkEl = body.closest(".ne-blk");
      const b = byId(blkEl.dataset.id);
      if (!b) return;
      const pastedRange = window.getSelection()?.rangeCount ? window.getSelection().getRangeAt(0) : null;
      const crossBlock = pastedRange && blockEl(pastedRange.startContainer) !== blockEl(pastedRange.endContainer);
      const tex = b.t === "p" && !b.x.trim() ? displayMath(text) : null;
      if (tex && !crossBlock) {
        b.x = tex;
        applyType(b, "math", false);
        return;
      }
      if (!crossBlock && (b.t === "code" || b.t === "math" || !text.includes("\n"))) {
        insertText(text);
        // 粘贴进来的常常是「从讲义里复制的一整句」，里面可能带公式：
        // 一次 input 里塞进来一整句时，「闭合标记一打出来就编译」来不及触发，补一次整块编译。
        if (b.t === "math" || b.t === "code") {
          syncBlockFromDom(b);
          if (b.t === "math") updateMathPreview(b);
        } else compileBlock(b, body);
        markChanged();
        return;
      }
      // Replace the selection and split the original paragraph at the actual caret.
      const selection = window.getSelection();
      if (!selection?.rangeCount) return;
      const range = selection.getRangeAt(0);
      const first = blockEl(range.startContainer), last = blockEl(range.endContainer);
      if (!first || !last) return;
      const start = indexOf(byId(first.dataset.id)), end = indexOf(byId(last.dataset.id));
      if (start < 0 || end < start) return;
      const firstBody = first.querySelector(".ne-body, .ne-code"), lastBody = last.querySelector(".ne-body, .ne-code");
      if (!firstBody?.contains(range.startContainer) || !lastBody?.contains(range.endContainer)) return;
      const before = document.createRange(), after = document.createRange();
      before.selectNodeContents(firstBody); before.setEnd(range.startContainer, range.startOffset);
      after.selectNodeContents(lastBody); after.setStart(range.endContainer, range.endOffset);
      const startBlock = state.blocks[start], endBlock = state.blocks[end];
      const readPart = (block, part, element) => ["code", "math"].includes(block.t)
        ? codeText(part.cloneContents()) : htmlToInline(cloneInlinePart(part, element));
      const left = readPart(startBlock, before, firstBody), right = readPart(endBlock, after, lastBody);
      const hidden = state.blocks.slice(start + 1, end).filter((block) => elOf(block).hidden);
      api.pushUndo("粘贴");
      const newBlocks = ensureIds(mdToBlocks(text));
      if (!newBlocks.length) newBlocks.push({ id: nid(), t: "p", x: "" });
      for (const block of newBlocks) setFoldParent(block, startBlock.foldParent);
      if (left && newBlocks[0].t === "p" && !["code", "math"].includes(startBlock.t)) {
        newBlocks[0] = { ...startBlock, id: nid(), x: left + newBlocks[0].x };
      } else if (left) newBlocks.unshift({ ...startBlock, x: left, id: nid() });
      const insertedLast = newBlocks[newBlocks.length - 1];
      const joinTail = right && !hidden.length && insertedLast.t === "p" && !["code", "math"].includes(endBlock.t);
      const tailOffset = joinTail ? plainLen(htmlToDom(inlineToHtml(insertedLast.x || ""))) : 0;
      newBlocks.push(...hidden);
      if (joinTail) insertedLast.x += right;
      else if (right) newBlocks.push({ ...endBlock, x: right, id: nid() });
      state.blocks.splice(start, end - start + 1, ...newBlocks);
      renderAll();
      if (elOf(insertedLast).hidden) {
        const owner = state.blocks.slice(0, indexOf(insertedLast)).findLast((block) => !elOf(block).hidden);
        if (owner) focusBlock(owner, "end");
      } else {
        focusBlock(insertedLast, "end");
        if (joinTail) placeCaret(bodyOf(insertedLast), tailOffset);
      }
      markChanged();
    }

    function pasteTableRange(block, input, text) {
      const [startRow, startColumn] = input.dataset.cell.split(":").map(Number);
      const pasted = text.replace(/\n$/, "").split("\n").map((line) => line.split("\t"));
      const old = tableCells(block.cells);
      const height = Math.max(old.length, startRow + pasted.length);
      const width = Math.max(old[0].length, startColumn + Math.max(...pasted.map((line) => line.length)));
      if (height > TABLE_ROWS || width > TABLE_COLUMNS || pasted.some((line) => line.some((value) => value.length > 500))) {
        toast("粘贴范围超出表格容量，请缩小后重试。");
        return;
      }
      const next = Array.from({ length: height }, (_, i) =>
        Array.from({ length: width }, (_, j) => pasted[i - startRow]?.[j - startColumn] ?? old[i]?.[j] ?? ""));
      api.pushUndo("粘贴表格", { id: block.id, offset: 0 });
      block.cells = next;
      renderOne(block);
      elOf(block).querySelector(`[data-cell="${startRow}:${startColumn}"]`).focus();
      markChanged();
    }

    function onClick(e) {
      if (state.skipTextClick) return;
      const embedded = e.target.closest("[data-embedded], [data-block-comments]");
      if (embedded) {
        if (embedded.disabled) return;
        const block = byId(embedded.closest(".ne-blk").dataset.id);
        if (embedded.hasAttribute("data-block-comments")) openComments(block);
        else handleEmbeddedClick(embedded, block);
        return;
      }
      // 点在块与块之间的空白处 = 「我要在这里接着写」，给一个新段落
      if (e.target === host) {
        const last = state.blocks[state.blocks.length - 1];
        if (last && !(last.x || "").trim() && last.t === "p") {
          focusBlock(last, "start");
        } else {
          const nb = { id: nid(), t: "p", x: "" };
          state.blocks.push(nb);
          renderAll();
          focusBlock(nb, "start");
          markChanged();
        }
        return;
      }
      const control = e.target.closest("[data-handle], [data-add-block]");
      if (control) {
        if (control.dataset.dragged && e.detail > 0) {
          delete control.dataset.dragged;
          return;
        }
        if (state.menu?.trigger === control) {
          closeMenu(true);
          return;
        }
        const blkEl = control.closest(".ne-blk");
        const b = byId(blkEl.dataset.id);
        if (b) {
          const select = control.hasAttribute("data-handle");
          selectBlock(select ? b : null);
          openMenu(b, select ? "actions" : "add", control, { focusSearch: e.pointerType !== "touch" });
        }
        return;
      }
      const collapse = e.target.closest("[data-collapse]");
      if (collapse) {
        const b = byId(collapse.closest(".ne-blk").dataset.id);
        if (b) {
          if (state.revealed.delete(b.id)) {
            applyCollapse();
            return;
          }
          b.open = b.open === false;
          if (b.open && b.foldId && groupEnd(b) === indexOf(b) + 1) {
            insertBlock(indexOf(b) + 1, { t: "p", x: "", foldParent: b.foldId });
          } else applyCollapse();
          markChanged();
        }
        return;
      }
      const check = e.target.closest("[data-check]");
      if (check) {
        const b = byId(check.closest(".ne-blk").dataset.id);
        if (b) {
          b.on = !b.on;
          check.classList.toggle("is-on", b.on);
          check.setAttribute("aria-pressed", String(b.on));
          check.textContent = b.on ? "✓" : "";
          markChanged();
        }
        return;
      }
      const mathPreviewButton = e.target.closest(".ne-math-preview");
      if (mathPreviewButton) {
        const math = mathPreviewButton.closest(".ne-math");
        if (mathPreviewButton.getAttribute("aria-expanded") === "true") {
          setMathEditing(math, false);
          mathPreviewButton.focus();
        } else {
          focusBlock(byId(math.closest(".ne-blk").dataset.id), "end", true);
        }
        return;
      }
      const chip = e.target.closest(".ne-chip");
      if (chip) {
        // 点公式回到源码：不这样的话写错一个下标就只能删掉整块重写
        const tex = chip.getAttribute("data-tex") || "";
        const body = chip.closest(".ne-body");
        const r = document.createRange();
        r.selectNode(chip);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(r);
        // 同样不走 execCommand("insertText")：这条路径由 click 触发，但保持一条路更不容易出错
        insertText(mathSource(tex));
        if (body) syncBlockFromDom(byId(body.closest(".ne-blk").dataset.id));
        markChanged();
        return;
      }
      const hr = e.target.closest(".ne-hr");
      if (hr) {
        const b = byId(hr.closest(".ne-blk").dataset.id);
        const i = indexOf(b);
        if (i === state.blocks.length - 1) {
          const nb = { id: nid(), t: "p", x: "" };
          state.blocks.push(nb);
          renderAll();
          focusBlock(nb, "start");
        } else {
          focusBlock(state.blocks[i + 1], "start");
        }
      }
    }

    function onChangeSelect(e) {
      const tableStyle = e.target.closest("[data-table-style]");
      if (tableStyle && TABLE_STYLES.includes(tableStyle.value)) {
        const block = byId(tableStyle.closest(".ne-blk").dataset.id);
        api.pushUndo("更改表格样式", { id: block.id, offset: 0 });
        block.tableStyle = tableStyle.value;
        tableStyle.closest(".ne-table").dataset.style = tableStyle.value;
        markChanged();
        return;
      }
      const upload = e.target.closest("[data-note-media]");
      if (upload) {
        const file = upload.files?.[0], row = upload.closest(".ne-blk");
        if (file && !upload.disabled) {
          const button = row.querySelector('[data-embedded="upload"]');
          upload.disabled = button.disabled = true;
          uploadNoteMedia(byId(row.dataset.id), file, row.querySelector(".ne-embedded-status")).finally(() => {
            upload.value = "";
            upload.disabled = button.disabled = false;
          });
        }
        return;
      }
      const sel = e.target.closest("[data-lang]");
      if (!sel) return;
      const b = byId(sel.closest(".ne-blk").dataset.id);
      if (!b) return;
      b.lang = sel.value;
      markChanged();
    }

    function onBlur(e) {
      if (state.restoring || state.formatting || state.rendering) return;
      const math = e.target.closest(".ne-math");
      if (math) {
        if (!math.contains(e.relatedTarget)) setMathEditing(math, false);
        return;
      }
      const body = e.target.closest(".ne-body");
      if (!body || state.textDrag?.crossed) return;
      // 换块类型（`# ` → 标题、`- ` → 列表）时 renderOne 把整个元素换掉了，
      // 旧元素在移除的那一瞬还会派发一次 blur。那时它已经不在编辑器里，
      // 读它就会把「- 」这类旧文字写回 b.x——表现为「换成列表后，那个短横还留在正文里」。
      if (!host.contains(body)) return;
      const blkEl = body.closest(".ne-blk");
      const b = blkEl && byId(blkEl.dataset.id);
      if (!b) return;
      // 离开这一块时把残留的 `$x$` / `**x**` 一起编译掉：打字太快时可能漏了即时编译
      if (compileBlock(b, body, false)) markChanged();
    }

    function updateMathPreview(b) {
      const el = elOf(b);
      if (!el) return;
      const box = el.querySelector(".ne-math-preview");
      if (!box) return;
      box.innerHTML = mathPreview(b.x || "");
    }

    function onPointerDown(e) {
      const handle = e.target.closest("[data-handle]");
      if (!e.isPrimary || e.button !== 0) return;
      const resize = e.target.closest("[data-image-resize]");
      if (resize) {
        beginImageResize(e, resize);
        return;
      }
      if (!handle) {
        const body = e.target.closest(".ne-body, .ne-code");
        if (body && e.pointerType === "mouse" && !e.shiftKey) {
          const caret = caretAtPoint(e.clientX, e.clientY);
          if (caret && body.contains(caret.node)) state.textDrag = { body, caret };
        }
        return;
      }
      delete handle.dataset.dragged;
      const row = handle.closest(".ne-blk");
      const blockIndex = indexOf(byId(row.dataset.id));
      if (blockIndex < 0) return;
      const selection = selectedBlockRange();
      const grouped = selection && selection.from < selection.to && blockIndex >= selection.from && blockIndex <= selection.to;
      const start = grouped ? selection.from : blockIndex;
      let end = grouped ? selection.to + 1 : start + 1;
      for (let i = start; i < end; i++) end = Math.max(end, groupEnd(state.blocks[i]));
      const rows = state.blocks.slice(start, end).map(elOf);
      if (grouped) e.preventDefault();
      state.drag = { handle, row, rows, start, end, id: e.pointerId, startY: e.clientY, x: e.clientX, y: e.clientY, frame: 0 };
      // Keep ordinary clicks native. Capture only after the pointer crosses the drag threshold.
    }

    function caretAtPoint(x, y) {
      if (document.caretPositionFromPoint) {
        const point = document.caretPositionFromPoint(x, y);
        return point && { node: point.offsetNode, offset: point.offset };
      }
      const range = document.caretRangeFromPoint(x, y);
      return range && { node: range.startContainer, offset: range.startOffset };
    }

    function paintSelection(range) {
      const first = range && blockEl(range.startContainer);
      const last = range && blockEl(range.endContainer);
      host.querySelector(".is-range-start")?.classList.remove("is-range-start");
      if (first && last && first !== last && host.contains(first) && host.contains(last)) first.classList.add("is-range-start");
      if (!window.CSS?.highlights || !window.Highlight) return;
      if (first && last && first !== last && host.contains(first) && host.contains(last)) {
        CSS.highlights.set("learn-note-selection", new Highlight(range.cloneRange()));
      } else {
        CSS.highlights.delete("learn-note-selection");
      }
    }

    // Chromium keeps native mouse selection in the editable block where it started.
    function extendTextSelection(e) {
      const drag = state.textDrag;
      if (!drag || !(e.buttons & 1) || !host.contains(drag.caret.node)) return;
      const caret = caretAtPoint(e.clientX, e.clientY);
      if (!caret || !host.contains(caret.node)) return;
      const endRow = blockEl(caret.node);
      if (!endRow?.querySelector(".ne-body, .ne-code") ||
          (!drag.crossed && drag.body.contains(caret.node))) return;
      drag.crossed = true;
      drag.end = caret;
      e.preventDefault();
      const selection = window.getSelection();
      selection.setBaseAndExtent(drag.caret.node, drag.caret.offset, caret.node, caret.offset);
      if (selection.rangeCount) paintSelection(selection.getRangeAt(0));
    }

    function selectedBlockRange() {
      const selection = window.getSelection();
      if (!selection?.rangeCount || selection.isCollapsed) return null;
      const range = selection.getRangeAt(0).cloneRange();
      const first = blockEl(range.startContainer);
      const last = blockEl(range.endContainer);
      if (!first || !last || !host.contains(first) || !host.contains(last) || first.hidden || last.hidden) return null;
      const from = indexOf(byId(first.dataset.id));
      const to = indexOf(byId(last.dataset.id));
      if (from < 0 || to < from) return null;
      return { range, first, last, from, to };
    }

    function editorSelection() {
      const selection = selectedBlockRange();
      if (!selection) return null;
      const { range, first, last, from, to } = selection;
      // A rendered inline formula is atomic, even if a mouse selection ends inside a KaTeX span.
      const chipAt = (node) => (node.nodeType === 1 ? node : node.parentElement)?.closest(".ne-chip");
      const startChip = chipAt(range.startContainer);
      const endChip = chipAt(range.endContainer);
      if (startChip) range.setStartBefore(startChip);
      if (endChip) range.setEndAfter(endChip);

      const original = api.getBlocks().slice(from, to + 1);
      const blocks = original.map((block) => ({ ...block }));
      const read = (block, part, body) => {
        return block.t === "math" || block.t === "code"
          ? codeText(part.cloneContents()) : htmlToInline(cloneInlinePart(part, body));
      };
      const edge = (row, node, offset, isFirst) => {
        const block = isFirst ? blocks[0] : blocks.at(-1);
        const body = row.querySelector(".ne-body, .ne-code");
        if (!body || body.hidden || !body.contains(node)) return null;
        const part = document.createRange();
        part.selectNodeContents(body);
        if (isFirst) part.setEnd(node, offset);
        else part.setStart(node, offset);
        const rest = read(block, part, body);
        part.selectNodeContents(body);
        if (isFirst) part.setStart(node, offset);
        else part.setEnd(node, offset);
        if (first === last) {
          if (body.contains(range.startContainer)) part.setStart(range.startContainer, range.startOffset);
          if (body.contains(range.endContainer)) part.setEnd(range.endContainer, range.endOffset);
        }
        block.x = read(block, part, body);
        return rest === "" ? null : { ...block, x: rest };
      };
      const prefix = edge(first, range.startContainer, range.startOffset, true);
      const suffix = edge(last, range.endContainer, range.endOffset, false);
      const visible = [];
      const hidden = [];
      for (let i = 0; i < blocks.length; i++) {
        if (elOf(state.blocks[from + i]).hidden) hidden.push(original[i]);
        else visible.push(blocks[i]);
      }
      const md = blocksToMarkdown(visible);
      const inlineMath = from === to && range.cloneContents().querySelector(".ne-chip");
      const clipboardMarkdown = from !== to ? md : inlineMath && blocksToMarkdown([{ t: "p", x: visible[0].x }]);
      return { from, to, prefix, suffix, hidden, count: visible.length, md, clipboardMarkdown };
    }

    function replaceSelection(range, blocks, { deleting = false, text = "", split = false } = {}) {
      const { from, to, prefix, suffix, hidden } = range;
      const next = deleting ? [] : (Array.isArray(blocks) ? blocks : mdToBlocks(blocks));
      if (!deleting && !next.length) return false;
      const sameBlock = from === to;
      const original = state.blocks[from];
      const canJoin = sameBlock || (prefix?.t === "p" && suffix?.t === "p" && prefix.ind === suffix.ind);
      let replacement;
      let inserted;
      let caretOffsetAfterDelete = 0;
      if (split) {
        const right = suffix || { t: "p", x: "" };
        if (!suffix) setFoldParent(right, original.foldParent);
        right.id = right.id || nid();
        inserted = right;
        replacement = [prefix || { t: "p", x: "" }, ...hidden, right];
      } else if (deleting && canJoin && !hidden.length) {
        const left = (prefix?.x || "") + text;
        replacement = [{ ...original, x: left + (suffix?.x || "") }];
        caretOffsetAfterDelete = original.t === "math" || original.t === "code"
          ? left.length : plainLen(htmlToDom(inlineToHtml(left)));
      } else if (!deleting && sameBlock && next.length === 1 && (prefix || suffix) &&
                 (next[0].t === original.t || (next[0].t === "p" && original.t !== "code" && original.t !== "math"))) {
        replacement = [{ ...original, x: (prefix?.x || "") + next[0].x + (suffix?.x || "") }];
      } else {
        if (text) inserted = { id: nid(), t: "p", x: text };
        if (inserted) setFoldParent(inserted, original.foldParent);
        replacement = [prefix, ...(inserted ? [inserted] : next), ...hidden, suffix].filter(Boolean);
      }
      state.blocks.splice(from, to - from + 1, ...ensureIds(replacement));
      renderAll();
      if (deleting) {
        const block = inserted ? byId(inserted.id) : state.blocks[Math.min(from, state.blocks.length - 1)];
        const body = bodyOf(block);
        focusBlock(block, !split && (prefix || inserted) ? "end" : "start", sameBlock && original.t === "math");
        if (replacement.length === 1 && canJoin && body && !body.hidden) placeCaret(body, caretOffsetAfterDelete);
      }
      markChanged();
      return true;
    }

    function deleteSelectedContent(event) {
      const target = event.target;
      if (target.closest?.("input, textarea, select, [contenteditable]") && !host.contains(target)) return;
      const range = editorSelection();
      if (!range) return;
      event.preventDefault();
      api.pushUndo("删除选区");
      replaceSelection(range, [], { deleting: true });
    }

    function dropTarget(drag) {
      const hostRect = host.getBoundingClientRect();
      if (drag.x < hostRect.left - 12 || drag.x > hostRect.right + 12) return;
      const x = Math.max(hostRect.left + 1, Math.min(drag.x, hostRect.right - 1));
      const hit = document.elementFromPoint(x, drag.y);
      let row = hit && host.contains(hit) ? hit.closest(".ne-blk") : null;
      if (!row) {
        const visible = Array.from(host.children).filter((item) => !item.hidden);
        const last = visible.at(-1);
        const scrollBottom = Math.min(window.innerHeight, drag.scroll === document.scrollingElement
          ? window.innerHeight : drag.scroll.getBoundingClientRect().bottom);
        if (hit && host.contains(hit)) row = visible.find((item) => item.getBoundingClientRect().bottom >= drag.y) || last;
        else if (last && drag.y >= last.getBoundingClientRect().bottom && drag.y < scrollBottom) row = last;
      }
      if (!row) return;
      const rect = row.getBoundingClientRect();
      const after = drag.y > rect.top + rect.height / 2;
      const target = byId(row.dataset.id);
      const destination = after ? groupEnd(target) : indexOf(target);
      if (destination >= drag.start && destination <= drag.end) return;
      return { row, after };
    }

    function markDrop(drag) {
      const { row, after } = dropTarget(drag) || {};
      if (row === drag.target && after === drag.after) return;
      drag.target?.classList.remove("ne-drop-before", "ne-drop-after");
      drag.target = row;
      drag.after = after;
      row?.classList.add(after ? "ne-drop-after" : "ne-drop-before");
    }

    function updateDrag(drag, time) {
      const bounds = drag.scroll === document.scrollingElement
        ? { top: 0, bottom: window.innerHeight }
        : drag.scroll.getBoundingClientRect();
      const top = Math.max(0, bounds.top);
      const bottom = Math.min(window.innerHeight, bounds.bottom);
      const edge = Math.min(48, Math.max(0, (bottom - top) / 2));
      const distance = Math.max(0, top + edge - drag.y) - Math.max(0, drag.y - (bottom - edge));
      const velocity = edge ? -0.68 * Math.max(-1, Math.min(1, distance / edge)) : 0;
      const elapsed = drag.lastFrame == null ? 16 : Math.min(time - drag.lastFrame, 32);
      drag.lastFrame = velocity ? time : null;
      drag.scrollDelta = velocity ? (drag.scrollDelta || 0) + velocity * elapsed : 0;
      const delta = Math.trunc(drag.scrollDelta);
      drag.scrollDelta -= delta;
      const previousTop = drag.scroll.scrollTop;
      if (delta) drag.scroll.scrollTop = previousTop + delta;
      markDrop(drag);
      drag.frame = velocity && (!delta || previousTop !== drag.scroll.scrollTop)
        ? requestAnimationFrame((next) => updateDrag(drag, next)) : 0;
      if (!drag.frame) drag.lastFrame = null;
    }

    function onPointerMove(e) {
      const drag = state.drag;
      if (!drag || e.pointerId !== drag.id) return;
      drag.x = e.clientX;
      drag.y = e.clientY;
      if (!drag.active && Math.abs(drag.y - drag.startY) >= 5) {
        closeMenu();
        hideBubble();
        window.getSelection()?.removeAllRanges();
        paintSelection();
        drag.handle.setPointerCapture(e.pointerId);
        for (const row of drag.rows) row.classList.add("ne-dragging");
        drag.active = true;
        drag.scroll = host;
        while (drag.scroll !== document.documentElement) {
          if (drag.scroll.scrollHeight > drag.scroll.clientHeight && /auto|scroll/.test(getComputedStyle(drag.scroll).overflowY)) break;
          drag.scroll = drag.scroll.parentElement;
        }
        if (drag.scroll === document.documentElement) drag.scroll = document.scrollingElement;
      }
      if (drag.active && !drag.frame) drag.frame = requestAnimationFrame((time) => updateDrag(drag, time));
    }

    function finishDrag(pointer) {
      const drag = state.drag;
      if (!drag) return;
      state.drag = null;
      if (!drag.active) return;
      cancelAnimationFrame(drag.frame);
      for (const row of drag.rows) row.classList.remove("ne-dragging");
      drag.target?.classList.remove("ne-drop-before", "ne-drop-after");
      drag.handle.dataset.dragged = "1";
      if (pointer) {
        drag.x = pointer.clientX;
        drag.y = pointer.clientY;
      }
      const target = pointer && dropTarget(drag);
      if (drag.handle.hasPointerCapture(drag.id)) drag.handle.releasePointerCapture(drag.id);
      if (target && moveBlockRange(drag.start, drag.end, byId(target.row.dataset.id), target.after)) {
        if (!window.matchMedia("(prefers-reduced-motion: reduce)").matches && drag.row.animate) {
          drag.row.animate([{ backgroundColor: "var(--learn-wash)" }, { backgroundColor: "transparent" }],
            { duration: 180, easing: "ease-out" });
        }
        drag.handle.focus({ preventScroll: true });
      }
    }

    host.classList.add("ne-blocks");
    host.addEventListener("input", onInput);
    host.addEventListener("focusin", (e) => {
      if (!e.target.matches("[data-cell]")) return;
      const [i, j] = e.target.dataset.cell.split(":").map(Number);
      state.tableFocus = { id: e.target.closest(".ne-blk").dataset.id, i, j };
    });
    host.addEventListener("compositionend", onInput);
    host.addEventListener("keydown", onKeydown);
    host.addEventListener("paste", onPaste);
    host.addEventListener("click", onClick);
    host.addEventListener("change", onChangeSelect);
    host.addEventListener("blur", onBlur, true);
    host.addEventListener("pointerdown", onPointerDown);
    host.addEventListener("dragstart", (e) => {
      if (state.textDrag) e.preventDefault();
    });
    window.addEventListener("mousemove", extendTextSelection);
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", (e) => {
      if (state.textDrag?.crossed) {
        const { caret, end } = state.textDrag;
        state.skipTextClick = true;
        setTimeout(() => {
          state.skipTextClick = false;
          if (host.contains(caret.node) && host.contains(end.node)) {
            window.getSelection().setBaseAndExtent(caret.node, caret.offset, end.node, end.offset);
          }
        }, 0);
        setTimeout(updateBubble, 10);
      }
      state.textDrag = null;
      if (state.drag?.id === e.pointerId) finishDrag(e);
    });
    window.addEventListener("pointercancel", (e) => {
      state.textDrag = null;
      if (state.drag?.id === e.pointerId) finishDrag();
    });
    host.addEventListener("lostpointercapture", (e) => {
      if (state.drag?.id === e.pointerId) finishDrag();
    });
    host.addEventListener("mouseup", () => setTimeout(updateBubble, 10));
    host.addEventListener("keyup", () => setTimeout(updateBubble, 10));
    document.addEventListener("selectionchange", () => {
      if (!state.bubble) return;
      if (state.textDrag) return;
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) {
        paintSelection();
        return hideBubble();
      }
      setTimeout(updateBubble, 40);
    });
    function transferSelection(e) {
      const target = e.target;
      if (!e.clipboardData || (target.closest?.("input, textarea, select, [contenteditable]") && !host.contains(target))) return;
      const block = state.selectedBlock && byId(state.selectedBlock);
      if (e.type === "copy" && block && !target.closest?.("input, textarea, select, [contenteditable]") &&
          (host.contains(target) || menuContains(target))) {
        const markdown = blocksToMarkdown(state.blocks.slice(indexOf(block), groupEnd(block)));
        if (markdown) {
          e.clipboardData.setData("text/plain", markdown);
          e.preventDefault();
        }
        return;
      }
      const selection = editorSelection();
      if (!selection?.clipboardMarkdown) return;
      e.clipboardData.setData("text/plain", selection.clipboardMarkdown);
      e.preventDefault();
      if (e.type === "cut") {
        api.pushUndo("剪切");
        replaceSelection(selection, [], { deleting: true });
      }
    }
    document.addEventListener("copy", transferSelection);
    document.addEventListener("cut", transferSelection);
    document.addEventListener("keydown", (e) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || (e.key !== "Delete" && e.key !== "Backspace")) return;
      if (e.target.closest?.("input, textarea, select")) return;
      const block = state.selectedBlock && byId(state.selectedBlock);
      if (block && (host.contains(e.target) || menuContains(e.target))) {
        e.preventDefault();
        deleteBlock(block);
      } else deleteSelectedContent(e);
    }, true);
    host.addEventListener("beforeinput", (e) => {
      if (e.isComposing) return;
      if (e.inputType === "historyUndo" || e.inputType === "historyRedo") {
        e.preventDefault();
        if (e.inputType === "historyUndo") api.undo();
        else api.redo();
        return;
      }
      state.nextEdit = { caret: captureCaret() };
      if (e.inputType === "deleteContentBackward" || e.inputType === "deleteContentForward") deleteSelectedContent(e);
      if (e.inputType === "insertText" && e.data && window.getSelection()?.isCollapsed === false) {
        const selection = editorSelection();
        if (selection && selection.from !== selection.to) {
          e.preventDefault();
          replaceSelection(selection, [], { deleting: true, text: e.data });
        }
      }
    });
    document.addEventListener("pointerdown", (e) => {
      if (state.selectedBlock && !menuContains(e.target) && !e.target.closest?.("[data-handle]")) selectBlock(null);
      if (outline?.open && !outline.contains(e.target)) outline.open = false;
      if (state.menu && !menuContains(e.target) && !state.menu.trigger?.contains(e.target)) closeMenu();
      if (state.bubble && !state.bubble.contains(e.target)) {
        // 点在浮条外面就收起来，但别抢走编辑器里的选区
        setTimeout(updateBubble, 60);
      }
    });
    document.addEventListener("focusin", (e) => {
      const menu = state.menu;
      if (menu && !menuContains(e.target) && e.target !== menu.anchor) closeMenu();
    });
    let bubbleFrame = 0;
    const scheduleBubblePosition = () => {
      if (!state.bubble || bubbleFrame || window.getSelection()?.isCollapsed !== false) return;
      bubbleFrame = requestAnimationFrame(() => {
        bubbleFrame = 0;
        updateBubble();
      });
    };
    window.addEventListener("scroll", (e) => {
      scheduleBubblePosition();
      if (state.menu && !menuContains(e.target)) positionMenu(state.menu);
    }, true);
    const repositionMenu = () => {
      scheduleBubblePosition();
      if (state.menu) positionMenu(state.menu);
    };
    window.addEventListener("resize", repositionMenu);
    window.visualViewport?.addEventListener("resize", repositionMenu);
    window.visualViewport?.addEventListener("scroll", repositionMenu);

    // ---- 对外
    const api = {
      setBlocks(blocks, keepUndo) {
        finishDrag();
        closeMenu();
        state.dismissedSlash = null;
        hideBubble();
        state.revealed.clear();
        const list = (blocks || []).filter((b) => b && typeof b === "object");
        state.blocks = ensureIds(list.length ? list : [{ t: "p", x: "" }]);
        renderAll();
        if (keepUndo) markChanged();
        else {
          state.undo.length = 0;
          state.redo.length = 0;
          state.nextEdit = null;
          state.typing = null;
          state.checkpoint = snapshotBlocks();
          renderOutline();
        }
      },
      setMarkdown(md, keepUndo) {
        api.setBlocks(mdToBlocks(md), keepUndo);
      },
      loadNote(note) {
        let blocks;
        if (note.blocks) {
          try {
            blocks = JSON.parse(note.blocks);
          } catch (_err) {
            // Older or malformed block data can still have a readable Markdown body.
          }
        }
        if (Array.isArray(blocks) && blocks.length) {
          api.setBlocks(blocks.flatMap((block) => block?.t === "markdown" ? mdToBlocks(block.x) : [block]));
        }
        else api.setMarkdown(note.content || "");
      },
      getBlocks() {
        return state.blocks.map((b) => {
          const out = { t: b.t || "p", x: b.t === "math" ? unwrapMathSource(b.x) : b.x || "" };
          if (b.ind) out.ind = Number(b.ind);
          if (b.lang) out.lang = b.lang;
          if (b.on) out.on = true;
          if (b.lvl) out.lvl = Number(b.lvl);
          if (b.open === false) out.open = false;
          if (b.foldId) out.foldId = b.foldId;
          if (b.foldParent) out.foldParent = b.foldParent;
          if (b.t === "table") {
            out.cells = tableCells(b.cells);
            if (TABLE_STYLES.includes(b.tableStyle)) out.tableStyle = b.tableStyle;
            if (b.header === false) out.header = false;
          }
          if ((b.t === "image" || b.t === "audio") && mediaUrl(b.fileRel)) out.fileRel = b.fileRel;
          if (b.t === "image" && b.width) out.width = imageWidth(b.width);
          if (b.comments?.length) out.comments = b.comments.map((comment) => ({ ...comment }));
          return out;
        });
      },
      retypeset() {
        const fixes = [];
        for (const b of state.blocks) {
          if (b.t === "code" || b.t === "divider") continue;
          syncBlockFromDom(b);
          const before = b.x || "";
          const repaired = b.t === "math" ? before : polishMathText(before, { mathOnly: true }).text;
          const display = (b.t === "p" || b.t === "math") ? displayMath(repaired) : null;
          const t = display ? "math" : b.t;
          const x = t === "math" ? normalizeTexExpr(unwrapMathSource(display || repaired)) : repaired;
          if (t !== b.t || before !== x) fixes.push({ b, t, x });
        }
        if (fixes.length) api.pushUndo("重新排版");
        for (const { b, t, x } of fixes) Object.assign(b, { t, x });
        renderAll();
        if (fixes.length) markChanged();
        return { fixed: fixes.length, errors: host.querySelectorAll(".ne-math-error").length };
      },
      getMarkdown() {
        return blocksToMarkdown(api.getBlocks());
      },
      isEmpty() {
        return !api.getMarkdown().trim() && !state.blocks.some((block) => block.comments?.length);
      },
      waitForMedia() {
        if (!state.uploads.size) return null;
        return (async () => {
          while (state.uploads.size) await Promise.allSettled([...state.uploads]);
        })();
      },
      focus(where) {
        const b = state.blocks[0];
        if (b) focusBlock(b, where || "end");
      },
      focusEnd() {
        const b = state.blocks.findLast((block) => !elOf(block).hidden && bodyOf(block));
        if (b) focusBlock(b, "end");
      },
      getSelection() {
        const range = editorSelection();
        return range?.md ? range : null;
      },
      replaceSelection,
      polishRequest(title, range) {
        const content = range?.md || api.getMarkdown();
        const structured = state.blocks.some((block) => block.comments?.length || ["table", "image", "audio", "html"].includes(block.t));
        if (range || (!structured && host.querySelector(".ne-math-error"))) {
          return { title, content, instruction: "保留原文的事实和信息，允许把相连的碎片合并成一个段落。保留每个行内公式和同段文字，用单个美元符号或行内定界符，禁止把行内公式移到独立行。有语法问题的 LaTeX 请修复定界符和命令，保留数学原意。保留原有代码。" };
        }
        return { title, content, blocks: JSON.stringify(api.getBlocks()) };
      },
      polishedBlocks(draft, request) {
        if (!draft?.content) throw new Error("这次没有拿到内容，稍后重试即可。");
        const reflowed = request.blocks === undefined;
        const blocks = reflowed ? mdToBlocks(draft.content) : draft.blocks;
        if (!Array.isArray(blocks) || !blocks.length) throw new Error("排版未返回完整内容，已保留原笔记。");
        if (reflowed && blocks.some((block) => {
          if (block.t === "code") return false;
          const html = block.t === "math" ? mathPreview(block.x) : inlineToHtml(block.x);
          return html.includes('class="ne-math-error"');
        })) {
          throw new Error("排版结果中的公式仍无法编译，已保留原笔记。");
        }
        if (reflowed) {
          const inlineFormulas = (items, needsText) => {
            const counts = new Map();
            for (const block of items) {
              if (["code", "math", "divider"].includes(block.t)) continue;
              const body = htmlToDom(inlineToHtml(block.x));
              const chips = [...body.querySelectorAll(".ne-chip")];
              chips.forEach((chip) => chip.remove());
              if (needsText && !body.textContent.trim()) continue;
              for (const chip of chips) {
                if (chip.querySelector(".ne-math-error")) continue;
                const tex = normalizeTexExpr(chip.dataset.tex);
                counts.set(tex, (counts.get(tex) || 0) + 1);
              }
            }
            return counts;
          };
          const originals = mdToBlocks(request.content);
          for (const needsText of [false, true]) {
            const before = inlineFormulas(originals, needsText);
            if (!before.size) continue;
            const after = inlineFormulas(blocks, needsText);
            if ([...before].some(([tex, count]) => (after.get(tex) || 0) < count)) {
              throw new Error("AI 改动了行内公式或将它移到独立行，已保留原笔记。");
            }
          }
        }
        return blocks;
      },
      pushUndo(label, caret = captureCaret()) {
        state.nextEdit = { label, caret };
      },
      undoDepth() {
        return state.undo.length;
      },
      undo() {
        return restoreHistory(state.undo, state.redo);
      },
      redo() {
        return restoreHistory(state.redo, state.undo);
      },
      ensureBubble() {
        if (!state.bubble) state.bubble = buildBubble();
        return state.bubble;
      },
    };

    api.setBlocks([{ t: "p", x: "" }]);
    return api;
  }

  function createAutosave(save, onStatus) {
    let revision = 0;
    let saved = 0;
    let timer;
    let inFlight;
    let conflict = null;

    async function drain() {
      try {
        while (saved !== revision) {
          const current = revision;
          onStatus("saving");
          const result = await save();
          saved = current;
          if (saved === revision) onStatus(result === false ? "idle" : "saved");
        }
        return true;
      } catch (error) {
        if (error?.status === 409 || error?.status === 404) conflict = error;
        onStatus("error", error);
        return false;
      }
    }

    function flush() {
      clearTimeout(timer);
      conflict = null;
      if (!inFlight) inFlight = drain().finally(() => { inFlight = null; });
      return inFlight;
    }

    return {
      flush,
      releaseConflict() {
        if (!conflict || inFlight) return false;
        clearTimeout(timer);
        conflict = null;
        saved = revision;
        return true;
      },
      pending: () => saved !== revision,
      schedule() {
        revision++;
        clearTimeout(timer);
        if (conflict) {
          onStatus("error", conflict);
          return;
        }
        onStatus("pending");
        timer = setTimeout(flush, 800);
      },
    };
  }

  function createNoteSubmitter(send) {
    let attempt = null;
    return {
      pending: () => Boolean(attempt),
      reset() { attempt = null; },
      async save(body, fields) {
        if (!attempt) {
          const requestId = [...crypto.getRandomValues(new Uint8Array(16))]
            .map((byte) => byte.toString(16).padStart(2, "0")).join("");
          attempt = { body: { ...body, requestId }, fields };
        }
        const submitted = attempt.fields;
        try {
          const response = await send(attempt.body);
          attempt = null;
          const changed = new Set([...Object.keys(fields), ...Object.keys(submitted)]);
          return { ...response, submitted, hasNewEdits: [...changed].some((key) => fields[key] !== submitted[key]) };
        } catch (error) {
          // A validation failure did not create a note. Let the user correct the submission.
          if ([400, 404, 413, 422].includes(error?.status)) attempt = null;
          throw error;
        }
      },
    };
  }

  window.NoteEditor = {
    create,
    createAutosave,
    createNoteSubmitter,
    retypesetMessage({ fixed, errors }) {
      const summary = fixed ? `已重新排版 ${fixed} 个块` : "已重新编译公式";
      return errors ? `${summary}，${errors} 处公式仍需检查源码` : summary;
    },
    mdToBlocks,
    blocksToMarkdown,
    inlineToHtml,
    HL_COLORS,
  };
})();
