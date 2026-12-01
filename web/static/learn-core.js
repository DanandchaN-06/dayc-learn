/* 精通（/learn/）基础核心层：API 请求、图片等比省流压缩、零外网依赖的 Markdown + LaTeX 公式与出处渲染器 */
(function () {
  "use strict";

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  let toastTimer = null;
  function toast(msg, ms = 2800) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.hidden = true;
    }, ms);
  }

  async function api(path, options = {}) {
    const opts = {
      method: options.method || "GET",
      credentials: "same-origin",
      headers: Object.assign({}, options.headers || {}),
    };
    if (options.body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(options.body);
    }
    const res = await fetch("/learn" + path, opts);
    if (res.status === 401) {
      const target = encodeURIComponent(location.pathname + location.search);
      location.href = "/login?target=" + target;
      throw new Error("请先登录");
    }
    const ctype = res.headers.get("content-type") || "";
    const payload = ctype.includes("application/json") ? await res.json() : await res.text();
    if (!res.ok) {
      const detail = payload && typeof payload === "object" ? payload.detail : String(payload || "请求失败");
      const err = new Error(detail || `请求失败 (${res.status})`);
      err.status = res.status;
      throw err;
    }
    return payload;
  }

  async function streamPost(path, body, onProgress, options = {}) {
    const sep = path.includes("?") ? "&" : "?";
    const fetchOpts = {
      method: (options && options.method) || "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };

    // 空闲超时：只看"多久没收到任何字节"，不看总时长。
    // 推理模型本来就慢（30~60s 正常），按总时长卡会误杀；但服务重启、反代挂住时
    // 连接可能半开不报错，界面就一直转圈——那才是真正需要兜的情况。
    const idleMs = Number(options.idleTimeoutMs || 0);
    let idleTimer = null;
    let idleFired = false;
    const ctrl = new AbortController();
    if (options && options.signal) {
      if (options.signal.aborted) ctrl.abort();
      else options.signal.addEventListener("abort", () => ctrl.abort(), { once: true });
    }
    fetchOpts.signal = ctrl.signal;
    const armIdle = () => {
      if (!idleMs) return;
      if (idleTimer) clearTimeout(idleTimer);
      idleTimer = setTimeout(() => {
        idleFired = true;
        ctrl.abort();
      }, idleMs);
    };
    const clearIdle = () => {
      if (idleTimer) clearTimeout(idleTimer);
      idleTimer = null;
    };
    const timeoutError = () => {
      const err = new Error(
        `等待超时：${Math.max(1, Math.round(idleMs / 1000))} 秒没有收到任何响应，连接可能已中断（常见于服务重启或网络切换）。请点重试；已生成的内容不会丢。`
      );
      err.status = 504;
      err.idleTimeout = true;
      return err;
    };

    let lastPreview = "";
    const handleRawBlock = (rawBlock) => {
      let evType = "message";
      let dataLine = "";
      for (const line of rawBlock.split(/\r?\n/)) {
        if (line.startsWith("event:")) evType = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLine += line.slice(5).trim();
      }
      if (!dataLine) return null;
      let parsed = null;
      try {
        parsed = JSON.parse(dataLine);
      } catch (_e) {
        return null;
      }
      if (evType === "progress") {
        if (parsed && parsed.preview) lastPreview = String(parsed.preview);
        if (onProgress) onProgress(parsed);
        return null;
      }
      if (evType === "error") {
        const err = new Error(parsed.detail || "请求失败");
        err.status = parsed.status || 500;
        err.partialPreview = lastPreview;
        throw err;
      }
      if (evType === "done") {
        return parsed;
      }
      return null;
    };

    let res;
    armIdle();
    try {
      res = await fetch("/learn" + path + sep + "stream=1", fetchOpts);
    } catch (netErr) {
      clearIdle();
      if (idleFired) throw timeoutError();
      if (options && options.signal && options.signal.aborted) {
        const ab = new Error("已停止生成");
        ab.aborted = true;
        ab.partialPreview = lastPreview;
        throw ab;
      }
      const err = new Error(netErr && netErr.message ? `网络请求中断：${netErr.message}` : "网络请求中断，请重试");
      err.networkInterrupted = true;
      throw err;
    }

    if (res.status === 401) {
      location.href = "/login?target=" + encodeURIComponent(location.pathname + location.search);
      throw new Error("请先登录");
    }
    const ctype = (res.headers.get("content-type") || "").toLowerCase();
    if (!ctype.includes("text/event-stream")) {
      clearIdle();
      const payload = ctype.includes("application/json") ? await res.json() : await res.text();
      if (!res.ok) {
        const detail = payload && typeof payload === "object" ? payload.detail : String(payload || "请求失败");
        const err = new Error(detail || `请求失败 (${res.status})`);
        err.status = res.status;
        throw err;
      }
      return payload;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    let donePayload = null;
    try {
      while (true) {
        const { value, done } = await reader.read();
        armIdle();
        if (done) {
          buf += decoder.decode();
          break;
        }
        buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
        let idx;
        while ((idx = buf.indexOf("\n\n")) !== -1) {
          const rawBlock = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          const got = handleRawBlock(rawBlock);
          if (got) donePayload = got;
        }
      }
      if (!donePayload && buf.trim()) {
        for (const blk of buf.replace(/\r\n/g, "\n").split("\n\n")) {
          if (!blk.trim()) continue;
          const got = handleRawBlock(blk);
          if (got) donePayload = got;
        }
      }
    } catch (readErr) {
      clearIdle();
      if (idleFired) throw timeoutError();
      if (options && options.signal && options.signal.aborted) {
        const ab = new Error("已停止生成");
        ab.aborted = true;
        ab.partialPreview = lastPreview;
        throw ab;
      }
      if (!readErr.partialPreview && lastPreview) readErr.partialPreview = lastPreview;
      if (!readErr.status) readErr.networkInterrupted = true;
      throw readErr;
    }
    clearIdle();
    if (!donePayload) {
      const err = new Error("连接提前中断，请点击重试");
      err.networkInterrupted = true;
      err.partialPreview = lastPreview;
      throw err;
    }
    return donePayload;
  }

  async function uploadForm(path, formData, method = "POST") {
    const res = await fetch("/learn" + path, {
      method,
      credentials: "same-origin",
      body: formData,
    });
    if (res.status === 401) {
      location.href = "/login?target=" + encodeURIComponent(location.pathname + location.search);
      throw new Error("请先登录");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.detail || `上传失败 (${res.status})`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function readFileAsDataUrl(file) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ""));
      fr.onerror = () => reject(new Error("读取文件失败"));
      fr.readAsDataURL(file);
    });
  }

  function readFileAsText(file) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ""));
      fr.onerror = () => reject(new Error("读取文本失败"));
      fr.readAsText(file, "utf-8");
    });
  }

  async function compressImageFile(file, maxSide = 1440, quality = 0.84) {
    const rawUrl = await readFileAsDataUrl(file);
    if (file.size <= 90 * 1024 && /^data:image\/(webp|png|jpeg);base64,/.test(rawUrl)) {
      return rawUrl;
    }
    return new Promise((resolve) => {
      const img = new Image();
      img.onload = () => {
        try {
          let w = img.naturalWidth || img.width;
          let h = img.naturalHeight || img.height;
          if (!w || !h) {
            resolve(rawUrl);
            return;
          }
          if (w > maxSide || h > maxSide) {
            const ratio = Math.min(maxSide / w, maxSide / h);
            w = Math.max(1, Math.round(w * ratio));
            h = Math.max(1, Math.round(h * ratio));
          }
          const canvas = document.createElement("canvas");
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext("2d");
          ctx.drawImage(img, 0, 0, w, h);
          let out = canvas.toDataURL("image/webp", quality);
          if (!out.startsWith("data:image/webp")) {
            out = canvas.toDataURL("image/jpeg", quality);
          }
          resolve(out.length < rawUrl.length ? out : rawUrl);
        } catch (_e) {
          resolve(rawUrl);
        }
      };
      img.onerror = () => resolve(rawUrl);
      img.src = rawUrl;
    });
  }

  // -------------------- 本地 PDF 逐页解析（pdf.js 自托管，零海外 CDN 依赖） --------------------
  // 只在上传 PDF 或点「细看某页」时才加载，避免首页多背 1.4MB。
  const PDFJS_BASE = "/hub/static/vendor/pdfjs/";
  let pdfjsPromise = null;

  function loadPdfJs() {
    if (window.pdfjsLib) return Promise.resolve(window.pdfjsLib);
    if (pdfjsPromise) return pdfjsPromise;
    pdfjsPromise = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = PDFJS_BASE + "pdf.min.js";
      s.async = true;
      s.onload = () => {
        const lib = window.pdfjsLib;
        if (!lib) {
          reject(new Error("PDF 解析组件初始化失败"));
          return;
        }
        // 中文字体/CMap 一并本地托管，扫描件与内嵌字库的课件也能正确取字
        lib.GlobalWorkerOptions.workerSrc = PDFJS_BASE + "pdf.worker.min.js";
        resolve(lib);
      };
      s.onerror = () => {
        pdfjsPromise = null;
        reject(new Error("PDF 解析组件加载失败，请刷新后重试"));
      };
      document.head.appendChild(s);
    });
    return pdfjsPromise;
  }

  async function openPdfDoc(source) {
    const lib = await loadPdfJs();
    const opts = {
      cMapUrl: PDFJS_BASE + "cmaps/",
      cMapPacked: true,
      standardFontDataUrl: PDFJS_BASE + "standard_fonts/",
    };
    if (typeof source === "string") {
      return lib.getDocument(Object.assign({ url: source }, opts)).promise;
    }
    const buf = await source.arrayBuffer();
    return lib.getDocument(Object.assign({ data: new Uint8Array(buf) }, opts)).promise;
  }

  const IMAGE_OPS = ["paintImageXObject", "paintJpegXObject", "paintInlineImageXObject", "paintImageMaskXObject", "paintImageXObjectRepeat"];

  async function pageHasImage(lib, page) {
    try {
      const ops = await page.getOperatorList();
      const wanted = IMAGE_OPS.map((k) => lib.OPS && lib.OPS[k]).filter((v) => v !== undefined);
      return ops.fnArray.some((fn) => wanted.indexOf(fn) !== -1);
    } catch (_e) {
      return false;
    }
  }

  /** 逐页抽取文本并标记含图页；返回可直接 POST 给服务端的 pages[]。 */
  async function extractPdfPages(file, onProgress) {
    const doc = await openPdfDoc(file);
    const lib = window.pdfjsLib;
    const total = Math.min(doc.numPages, 150);
    const pages = [];
    try {
      for (let i = 1; i <= total; i += 1) {
        const page = await doc.getPage(i);
        let text = "";
        try {
          const tc = await page.getTextContent();
          text = (tc.items || [])
            .map((it) => (it.str || "") + (it.hasEOL ? "\n" : ""))
            .join("")
            .replace(/[ \t]+\n/g, "\n")
            .replace(/\n{3,}/g, "\n\n")
            .trim();
        } catch (_e) {
          text = "";
        }
        // 文字很短的页大概率是电路图/表格/扫描页；长文本页才额外跑算子表确认
        let hasVisual = text.length < 45;
        if (!hasVisual && text.length < 600) hasVisual = await pageHasImage(lib, page);
        pages.push({ seq: i, text, hasVisual });
        if (onProgress) onProgress(i, total);
        page.cleanup();
      }
    } finally {
      await doc.destroy();
    }
    return pages;
  }

  /** 把某一页渲染成压缩图（长边 ≤ maxSide，优先 WebP），供「让 AI 细看此页」上传。 */
  async function renderPdfPage(source, pageNum, maxSide = 1280, quality = 0.8) {
    const doc = await openPdfDoc(source);
    try {
      const page = await doc.getPage(pageNum);
      const base = page.getViewport({ scale: 1 });
      const scale = Math.min(2.4, maxSide / Math.max(base.width || 1, base.height || 1));
      const vp = page.getViewport({ scale });
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.floor(vp.width));
      canvas.height = Math.max(1, Math.floor(vp.height));
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      await page.render({ canvasContext: ctx, viewport: vp }).promise;
      let out = canvas.toDataURL("image/webp", quality);
      if (!out.startsWith("data:image/webp")) out = canvas.toDataURL("image/jpeg", quality);
      return out;
    } finally {
      await doc.destroy();
    }
  }

  // -------------------- 零依赖 LaTeX 数学排版 + Markdown + 资料出处徽章 --------------------
  const LATEX_SYMBOLS = {
    "\\alpha": "α", "\\beta": "β", "\\gamma": "γ", "\\delta": "δ", "\\epsilon": "ε", "\\varepsilon": "ε",
    "\\zeta": "ζ", "\\eta": "η", "\\theta": "θ", "\\iota": "ι", "\\kappa": "κ", "\\lambda": "λ",
    "\\mu": "μ", "\\nu": "ν", "\\xi": "ξ", "\\pi": "π", "\\rho": "ρ", "\\sigma": "σ",
    "\\tau": "τ", "\\phi": "φ", "\\varphi": "φ", "\\chi": "χ", "\\psi": "ψ", "\\omega": "ω",
    "\\Gamma": "Γ", "\\Delta": "Δ", "\\Theta": "Θ", "\\Lambda": "Λ", "\\Xi": "Ξ", "\\Pi": "Π",
    "\\Sigma": "Σ", "\\Phi": "Φ", "\\Psi": "Ψ", "\\Omega": "Ω",
    "\\infty": "∞", "\\partial": "∂", "\\nabla": "∇", "\\sum": "∑", "\\prod": "∏", "\\int": "∫",
    "\\pm": "±", "\\mp": "∓", "\\times": "×", "\\div": "÷", "\\cdot": "·", "\\ast": "∗",
    "\\leq": "≤", "\\le": "≤", "\\geq": "≥", "\\ge": "≥", "\\neq": "≠", "\\ne": "≠",
    "\\approx": "≈", "\\equiv": "≡", "\\sim": "∼", "\\propto": "∝",
    "\\rightarrow": "→", "\\to": "→", "\\leftarrow": "←", "\\Rightarrow": "⇒", "\\Leftarrow": "⇐",
    "\\leftrightarrow": "↔", "\\Leftrightarrow": "⇔", "\\iff": "⇔",
    "\\in": "∈", "\\notin": "∉", "\\subset": "⊂", "\\subseteq": "⊆", "\\cup": "∪", "\\cap": "∩",
    "\\emptyset": "∅", "\\forall": "∀", "\\exists": "∃", "\\parallel": "∥", "\\perp": "⊥",
    "\\angle": "∠", "\\circ": "°", "\\dots": "…", "\\cdots": "⋯", "\\ldots": "…",
    // 数电/模电/信号里高频、但原先会退化成英文单词的几个：
    // 少了它们，\oplus 会渲染成"oplus"、\because 会渲染成"because"，
    // 看起来就像公式编译失败。
    "\\oplus": "⊕", "\\ominus": "⊖", "\\otimes": "⊗", "\\odot": "⊙", "\\oslash": "⊘",
    "\\because": "∵", "\\therefore": "∴", "\\triangleq": "≜", "\\defeq": "≝",
    "\\ll": "≪", "\\gg": "≫", "\\lll": "⋘", "\\ggg": "⋙",
    "\\langle": "⟨", "\\rangle": "⟩", "\\lceil": "⌈", "\\rceil": "⌉", "\\lfloor": "⌊", "\\rfloor": "⌋",
    "\\uparrow": "↑", "\\downarrow": "↓", "\\updownarrow": "↕", "\\nearrow": "↗", "\\searrow": "↘",
    "\\gets": "←", "\\mapsto": "↦", "\\implies": "⟹", "\\impliedby": "⟸",
    "\\mid": "|", "\\vert": "|", "\\Vert": "‖", "\\prime": "′", "\\backslash": "\\",
    "\\star": "⋆", "\\bullet": "•", "\\square": "□", "\\blacksquare": "■",
    "\\neg": "¬", "\\land": "∧", "\\lor": "∨", "\\wedge": "∧", "\\vee": "∨",
    "\\ni": "∋", "\\supset": "⊃", "\\supseteq": "⊇", "\\setminus": "\\",
    "\\Re": "ℜ", "\\Im": "ℑ", "\\aleph": "ℵ", "\\hbar": "ℏ", "\\ell": "ℓ",
    "\\left": "", "\\right": "", "\\,": " ", "\\;": " ", "\\:": " ", "\\!": "", "\\quad": "  ", "\\qquad": "    ",
  };

  // 直立函数名（不斜体）
  const LATEX_UPRIGHT = {
    sin: "sin", cos: "cos", tan: "tan", cot: "cot", sec: "sec", csc: "csc",
    arcsin: "arcsin", arccos: "arccos", arctan: "arctan",
    sinh: "sinh", cosh: "cosh", tanh: "tanh",
    log: "log", ln: "ln", lg: "lg", exp: "exp",
    lim: "lim", max: "max", min: "min", sup: "sup", inf: "inf",
    det: "det", dim: "dim", gcd: "gcd", mod: "mod", arg: "arg", deg: "deg",
    Var: "Var", Cov: "Cov", Corr: "Corr", Pr: "Pr", rank: "rank", tr: "tr", diag: "diag",
  };

  const LATEX_BIGOPS = { sum: "∑", prod: "∏", int: "∫", iint: "∬", iiint: "∭", oint: "∮" };

  const LATEX_ACCENTS = {
    vec: "vec", overrightarrow: "vec",
    hat: "hat", widehat: "hat",
    bar: "bar", overline: "overline",
    dot: "dot", ddot: "ddot",
    tilde: "tilde", widetilde: "tilde",
    underline: "underline",
  };

  const KATEX_MACROS = {
    "\\defeq": "\\stackrel{\\text{def}}{=}",
    "\\Var": "\\operatorname{Var}",
    "\\Cov": "\\operatorname{Cov}",
    "\\Corr": "\\operatorname{Corr}",
    "\\E": "\\mathbb{E}",
    "\\P": "\\mathbb{P}",
    "\\R": "\\mathbb{R}",
    "\\N": "\\mathbb{N}",
    "\\Z": "\\mathbb{Z}",
    "\\Q": "\\mathbb{Q}",
    "\\C": "\\mathbb{C}",
  };

  // 修复历史 JSON 单反斜杠被吞成的控制字符（如 \frac -> \x0crac, \bar -> \x08ar）
  function repairControlEscapes(raw) {
    return String(raw == null ? "" : raw)
      .replace(/\x0c(?=[A-Za-z])/g, "\\f")
      .replace(/\x08(?=[A-Za-z])/g, "\\b")
      .replace(/\x09(?=(?:ext|frac|imes|heta|au|ilde|o\b|op\b|riangle|herefore|anh|an\b))/g, "\\t");
  }

  function normalizeTexExpr(expr) {
    return repairControlEscapes(expr)
      .replace(/\r\n/g, "\n")
      .replace(/\r(?=(?:ight|ho\b|angle|ceil|floor|brace|Vert|vert|ule))/g, "\\r")
      .replace(/([A-Za-z0-9α-ωΑ-Ω])[\u0304\u0305\u02c9\u00af]/g, "\\bar{$1}")
      .replace(/([A-Za-z0-9α-ωΑ-Ω])\u0302/g, "\\hat{$1}")
      .replace(/([A-Za-z0-9α-ωΑ-Ω])\u0303/g, "\\tilde{$1}")
      .replace(/([A-Za-z0-9α-ωΑ-Ω])\u0307/g, "\\dot{$1}")
      .replace(/([A-Za-z0-9α-ωΑ-Ω])\u0308/g, "\\ddot{$1}")
      .replace(/([A-Za-z0-9α-ωΑ-Ω])\u20d7/g, "\\vec{$1}")
      .trim();
  }

  // 从 pos（指向 '{'）取出成对花括号内容，返回 {body, pos(在 '}' 之后)}
  function latexReadGroup(src, pos) {
    if (src[pos] !== "{") return { body: "", pos };
    let depth = 0;
    for (let i = pos; i < src.length; i++) {
      if (src[i] === "\\") { i++; continue; }
      if (src[i] === "{") depth++;
      else if (src[i] === "}") {
        depth--;
        if (depth === 0) return { body: src.slice(pos + 1, i), pos: i + 1 };
      }
    }
    return { body: src.slice(pos + 1), pos: src.length };
  }

  function latexSkipSpace(src, pos) {
    while (pos < src.length && /\s/.test(src[pos])) pos++;
    return pos;
  }

  // 一个原子的渲染：主体 + 可选上下标
  function latexRenderAtom(a) {
    if (!a) return "";
    return (a.html || "") + (a.sub ? `<sub>${a.sub}</sub>` : "") + (a.sup ? `<sup>${a.sup}</sup>` : "");
  }

  // 把结尾处的 <sub>/<sup> 从 HTML 里剥出来。
  // 重音符号（\bar / \overline / \vec …）必须只盖住字母本体：
  // 模型很爱写 \overline{U_{oc}}，如果连角标一起包进 accent 的 span，
  // text-decoration 会顺着行内盒一路画过去，看起来就是"横线压到角标上"。
  function splitTrailingScripts(html) {
    let base = String(html || "");
    let scripts = "";
    const re = /<(sub|sup)>[\s\S]*?<\/\1>$/;
    let m = re.exec(base);
    while (m) {
      scripts = m[0] + scripts;
      base = base.slice(0, m.index);
      m = re.exec(base);
    }
    return { base, scripts };
  }

  function latexRenderSeq(atoms) {
    return (atoms || []).map(latexRenderAtom).join("");
  }

  function latexParse(src) {
    const st = { src: String(src == null ? "" : src), i: 0 };
    return latexRenderSeq(latexSeq(st, false));
  }

  // 顺序解析：直到结尾或遇到 '}'（inGroup 时）
  function latexSeq(st, inGroup) {
    const atoms = [];
    while (st.i < st.src.length) {
      const ch = st.src[st.i];
      if (ch === "}") {
        st.i++;
        if (inGroup) return atoms;
        continue; // 多余的右括号直接吞掉，不让它漏进正文
      }
      if (ch === "^" || ch === "_") {
        st.i++;
        const arg = latexAtom(st);
        if (!atoms.length) atoms.push({ html: "" });
        const target = atoms[atoms.length - 1];
        const html = latexRenderAtom(arg);
        if (ch === "^") target.sup = (target.sup || "") + html;
        else target.sub = (target.sub || "") + html;
        continue;
      }
      if (ch === "&") {
        st.i++;
        atoms.push({ html: '<span class="math-align"></span>' });
        continue;
      }
      const a = latexAtom(st);
      if (a) atoms.push(a);
    }
    return atoms;
  }

  function latexAtom(st) {
    st.i = latexSkipSpace(st.src, st.i);
    if (st.i >= st.src.length) return { html: "" };
    const ch = st.src[st.i];
    if (ch === "{") {
      const g = latexReadGroup(st.src, st.i);
      st.i = g.pos;
      return { html: latexParse(g.body) };
    }
    if (ch === "\\") return latexCommand(st);
    st.i++;
    if (ch === "~") return { html: "&nbsp;" };
    return { html: esc(ch) };
  }

  function latexCommand(st) {
    const src = st.src;
    let i = st.i + 1;
    if (i >= src.length) { st.i = i; return { html: "\\" }; }
    // 换行
    if (src[i] === "\\") { st.i = i + 1; return { html: "<br>" }; }
    if (!/[A-Za-z]/.test(src[i])) {
      const c = src[i];
      st.i = i + 1;
      if (c === "," || c === ";" || c === ":" || c === " ") return { html: " " };
      if (c === "!") return { html: "" };
      return { html: esc(c) };
    }
    let j = i;
    while (j < src.length && /[A-Za-z]/.test(src[j])) j++;
    const name = src.slice(i, j);
    st.i = j;
    return latexNamed(name, st);
  }

  function latexNamed(name, st) {
    switch (name) {
      case "frac":
      case "dfrac":
      case "tfrac": {
        const a = latexAtom(st);
        const b = latexAtom(st);
        return {
          html: `<span class="math-frac"><span class="num">${latexRenderAtom(a)}</span><span class="den">${latexRenderAtom(b)}</span></span>`,
        };
      }
      case "sqrt": {
        let idx = "";
        st.i = latexSkipSpace(st.src, st.i);
        if (st.src[st.i] === "[") {
          const close = st.src.indexOf("]", st.i);
          if (close > -1) { idx = st.src.slice(st.i + 1, close); st.i = close + 1; }
        }
        const a = latexAtom(st);
        const root = idx ? `<span class="math-root-idx">${latexParse(idx)}</span>` : "";
        return {
          html: `<span class="math-sqrt">${root}√<span class="math-radicand">${latexRenderAtom(a)}</span></span>`,
        };
      }
      case "text":
      case "textrm":
      case "mathrm":
      case "operatorname":
      case "mbox":
      case "textbf": {
        st.i = latexSkipSpace(st.src, st.i);
        const g = latexReadGroup(st.src, st.i);
        st.i = g.pos;
        return { html: `<span class="math-text">${esc(g.body)}</span>` };
      }
      case "mathbf":
      case "boldsymbol":
      case "bm": {
        const a = latexAtom(st);
        return { html: `<strong class="math-text">${latexRenderAtom(a)}</strong>` };
      }
      case "mathbb":
      case "mathcal":
      case "mathscr":
      case "mathfrak": {
        const a = latexAtom(st);
        return { html: `<span class="math-text">${latexRenderAtom(a)}</span>` };
      }
      case "binom": {
        const a = latexAtom(st);
        const b = latexAtom(st);
        return {
          html: `<span class="math-matrix"><span class="math-mdelim is-paren is-left"></span><span class="math-mgrid"><span class="math-mrow"><span class="math-mcell">${latexRenderAtom(a)}</span></span><span class="math-mrow"><span class="math-mcell">${latexRenderAtom(b)}</span></span></span><span class="math-mdelim is-paren is-right"></span></span>`,
        };
      }
      case "mathit":
      case "textit": {
        st.i = latexSkipSpace(st.src, st.i);
        const g = latexReadGroup(st.src, st.i);
        st.i = g.pos;
        return { html: `<em class="math-text">${esc(g.body)}</em>` };
      }
      case "left":
      case "right": {
        st.i = latexSkipSpace(st.src, st.i);
        const c = st.src[st.i] || "";
        if (c === ".") { st.i += 1; return { html: "" }; }
        if (c === "\\") {
          const nxt = st.src[st.i + 1] || "";
          if (nxt === "{" || nxt === "}") { st.i += 2; return { html: nxt }; }
          if (nxt === "|") { st.i += 2; return { html: "‖" }; }
          st.i += 2;
          return { html: esc(nxt) };
        }
        st.i += c ? 1 : 0;
        return { html: esc(c) };
      }
      case "begin": {
        st.i = latexSkipSpace(st.src, st.i);
        const g = latexReadGroup(st.src, st.i);
        st.i = g.pos;
        const env = g.body.trim();
        const endTag = `\\end{${env}}`;
        const endIdx = st.src.indexOf(endTag, st.i);
        const body = endIdx >= 0 ? st.src.slice(st.i, endIdx) : st.src.slice(st.i);
        st.i = endIdx >= 0 ? endIdx + endTag.length : st.src.length;
        return { html: latexEnvironment(env, body) };
      }
      case "end": {
        // 理论上 begin 已经整段吃掉；这里兜底吞掉残留的 {env}
        st.i = latexSkipSpace(st.src, st.i);
        const g = latexReadGroup(st.src, st.i);
        st.i = g.pos;
        return { html: "" };
      }
      default:
        break;
    }
    if (name in LATEX_ACCENTS) {
      const a = latexAtom(st);
      // 角标/上标挂到 accent 外面：横线只盖字母本体，别顺着行内盒画到角标上。
      const parts = splitTrailingScripts(latexRenderAtom(a));
      return { html: `<span class="math-${LATEX_ACCENTS[name]}">${parts.base}</span>${parts.scripts}` };
    }
    if (name in LATEX_BIGOPS) {
      return { html: `<span class="math-bigop">${LATEX_BIGOPS[name]}</span>` };
    }
    if (name in LATEX_UPRIGHT) {
      return { html: `<span class="math-op">${LATEX_UPRIGHT[name]}</span>` };
    }
    const sym = LATEX_SYMBOLS["\\" + name];
    if (sym !== undefined) return { html: esc(sym) };
    // 未知命令：退化成直立文字，绝不把反斜杠/命令名当正文漏出去
    return { html: `<span class="math-text">${esc(name)}</span>` };
  }

  // 按 \\ 切行（跳过花括号内与 \ 转义）
  function latexSplitRows(body) {
    const rows = [];
    let depth = 0;
    let cur = "";
    for (let i = 0; i < body.length; i++) {
      const ch = body[i];
      if (ch === "\\") {
        if (body[i + 1] === "\\" && depth === 0) { rows.push(cur); cur = ""; i++; continue; }
        cur += ch;
        if (i + 1 < body.length) cur += body[++i];
        continue;
      }
      if (ch === "{") depth++;
      else if (ch === "}") depth = Math.max(0, depth - 1);
      cur += ch;
    }
    rows.push(cur);
    return rows.map((r) => r.trim()).filter((r) => r.length > 0);
  }

  function latexEnvironment(env, body) {
    const rows = latexSplitRows(body);
    const cells = rows.map((r) => r.split("&").map((c) => latexParse(c)));
    if (/matrix|array/i.test(env)) {
      const grid = cells
        .map((cs) => `<span class="math-mrow">${cs.map((c) => `<span class="math-mcell">${c}</span>`).join("")}</span>`)
        .join("");
      // 括号用 CSS 画：字符版 "(" "[" 拉高后字形会断，跨浏览器不一致
      const kind = /pmatrix/.test(env) ? "is-paren" : /bmatrix/.test(env) ? "is-bracket" : /vmatrix/.test(env) ? "is-bar" : "";
      const left = kind ? `<span class="math-mdelim ${kind} is-left"></span>` : "";
      const right = kind ? `<span class="math-mdelim ${kind} is-right"></span>` : "";
      return `<span class="math-matrix">${left}<span class="math-mgrid">${grid}</span>${right}</span>`;
    }
    if (/cases/i.test(env)) {
      const lines = cells
        .map(
          (cs) =>
            `<span class="math-case-row"><span class="math-case-expr">${cs[0] || ""}</span>` +
            (cs.length > 1 ? `<span class="math-case-cond">${cs.slice(1).join("")}</span>` : "") +
            `</span>`
        )
        .join("");
      return `<span class="math-cases"><span class="math-cases-brace">{</span><span class="math-cases-body">${lines}</span></span>`;
    }
    // aligned / align / gathered / split / equation：按行堆叠
    return `<span class="math-lines">${cells.map((cs) => `<span class="math-line">${cs.join("")}</span>`).join("")}</span>`;
  }


  function renderTex(expr, displayMode, output = "html", { showError = false } = {}) {
    const cleaned = normalizeTexExpr(expr);
    if (!cleaned) return "";
    if (window.katex && typeof window.katex.renderToString === "function") {
      const options = {
        displayMode: Boolean(displayMode),
        output,
        strict: false,
        trust: false,
        macros: Object.assign({}, KATEX_MACROS),
      };
      try {
        return window.katex.renderToString(cleaned, { ...options, throwOnError: true });
      } catch (_err) {
        if (showError) return `<span class="ne-math-error" title="点击编辑公式源码">公式有误</span>`;
          if (String(_err?.message || "").includes("Undefined control sequence")) return latexParse(cleaned);
        // 半截或不规范的 LaTeX：让 katex 自己标出问题处，但排版仍是公式。
        try {
          return window.katex.renderToString(cleaned, { ...options, throwOnError: false, errorColor: "inherit" });
        } catch (_err2) {
          return `<code class="math-raw">${esc(cleaned)}</code>`;
        }
      }
    }
    return latexParse(cleaned);
  }

  // 行内 $...$ 很容易误伤（「花了 $5 到 $10」），先做一次像不像公式的判断
  function looksLikeMath(expr) {
    const t = String(expr == null ? "" : expr).trim();
    if (!t) return false;
    if (/^\d+(?:[.,]\d+)?\s+[\u4e00-\u9fa5]/.test(t)) return false;
    if (/\\[A-Za-z]+/.test(t)) return true;
    if (/[\^_{}=<>+\-*/±×÷≤≥≠≈∑∏∫√∞∂|\[\]!%∼∝∈∉⊂⊆∪∩⊕⊗∵∴]/.test(t)) return true;
    if (/[\u4e00-\u9fa5]/.test(t)) return false;
    return /^[A-Za-z0-9α-ωΑ-Ω\s.,':;()\[\]|/\\+-]+$/.test(t);
  }

  function formatInline(raw, stash, mathOutput = "html") {
    const bucket = Array.isArray(stash) ? stash : [];
    let s = repairControlEscapes(String(raw == null ? "" : raw))
      .replace(/\r\n/g, "\n")
      .replace(/\r(?=(?:ight|ho\b|angle|ceil|floor|brace|Vert|vert|ule))/g, "\\r");

    const put = (html) => {
      const key = `\u0000S${bucket.length}\u0000`;
      bucket.push(html);
      return key;
    };

    // 1. 先保护行内代码 `...`，避免代码块中的 $5 或反斜杠被误判为公式
    s = s.replace(/`([^`\n]+)`/g, (_m, c) => put(`<code>${esc(c)}</code>`));

    // 2. 提取显式公式定界符：$$...$$、\[...\]、\(...\)、$...$
    s = s.replace(
      /\$\$([\s\S]{1,2400}?)\$\$|\\\[([\s\S]{1,2400}?)\\\]|\\\(([\s\S]{1,1600}?)\\\)|\$([^$\n]{1,1000}?)\$/g,
      (_m, d1, d2, i1, i2) => {
        if (d1 != null || d2 != null) {
          const expr = (d1 != null ? d1 : d2).trim();
          if (!expr) return _m;
          // $$...$$ 与 \[...\] 是块级公式：必须 displayMode，否则积分上下限会被挤成右肩标。
          return put(`<span class="math-display">${renderTex(expr, true, mathOutput)}</span>`);
        }
        const expr = i1 != null ? i1 : i2;
        if (!expr || !expr.trim()) return _m;
        if (i1 != null && /\n\s*\n/.test(expr)) return _m;
        if (i2 != null && !looksLikeMath(expr)) return _m;
        return put(`<span class="math-inline">${renderTex(expr, false, mathOutput)}</span>`);
      }
    );

    // 3. 兜底渲染模型漏写 $ 定界符的裸 LaTeX 结构命令（如裸 \frac{n-1}{n}、\overline{X}、\sqrt{x}）
    s = s.replace(
      /\\(?:d?t?frac)\s*\{[^{}\n]{1,120}\}\s*\{[^{}\n]{1,120}\}|\\(?:overline|underline|sqrt|hat|widehat|bar|vec|tilde|widetilde)\s*\{[^{}\n]{1,120}\}/g,
      (m) => put(`<span class="math-inline">${renderTex(m, false, mathOutput)}</span>`)
    );

    // 4. 修复模型直接输出的 Unicode 组合上划线/重音符号（如 X̄、x̂、p̂、X̃、F⃗），消除中文字体横线右偏错位
    s = s.replace(
      /([A-Za-z0-9α-ωΑ-Ω])([\u0304\u0305\u02c9\u00af\u0302\u0303\u0307\u0308\u20d7])((?:[\u00b2\u00b3\u00b9\u2070-\u2079\u2080-\u2089])*)/g,
      (_m, base, mark, scripts) => {
        const cmdMap = {
          "\u0304": "bar",
          "\u0305": "overline",
          "\u02c9": "bar",
          "\u00af": "bar",
          "\u0302": "hat",
          "\u0303": "tilde",
          "\u0307": "dot",
          "\u0308": "ddot",
          "\u20d7": "vec",
        };
        const supMap = {
          "²": "^2", "³": "^3", "¹": "^1", "⁰": "^0", "⁴": "^4",
          "⁵": "^5", "⁶": "^6", "⁷": "^7", "⁸": "^8", "⁹": "^9",
          "₀": "_0", "₁": "_1", "₂": "_2", "₃": "_3", "₄": "_4",
          "₅": "_5", "₆": "_6", "₇": "_7", "₈": "_8", "₉": "_9",
        };
        const cmd = cmdMap[mark] || "bar";
        const tail = String(scripts || "").replace(/./g, (ch) => supMap[ch] || ch);
        return put(`<span class="math-inline">${renderTex(`\\${cmd}{${base}}${tail}`, false, mathOutput)}</span>`);
      }
    );

    s = esc(s);
    // 出处标签 【出处：XXX】
    s = s.replace(/【出处：([^】]{1,80})】/g, (_m, label) =>
      mathOutput === "mathml" ? put(`<small class="export-citation">出处：${label}</small>`)
        : put(`<button type="button" class="cite-badge" data-cite="${label}">📄 ${label}</button>`)
    );
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    s = s.replace(/\n/g, "<br>");
    s = s.replace(/\u0000S(\d+)\u0000/g, (_m, idx) => bucket[Number(idx)] || "");
    return s;
  }

  function splitTableRow(row) {
    const trimmed = String(row || "").trim().replace(/^\||\|$/g, "");
    const cells = [];
    let cur = "";
    let inCode = false;
    let inDollar = false;
    let parenMath = 0;
    let bracketMath = 0;
    for (let i = 0; i < trimmed.length; i++) {
      const ch = trimmed[i];
      const nxt = trimmed[i + 1] || "";
      if (ch === "\\" && nxt) {
        if (nxt === "(") parenMath++;
        else if (nxt === ")" && parenMath > 0) parenMath--;
        else if (nxt === "[") bracketMath++;
        else if (nxt === "]" && bracketMath > 0) bracketMath--;
        cur += ch + nxt;
        i++;
        continue;
      }
      if (ch === "`") {
        inCode = !inCode;
        cur += ch;
        continue;
      }
      if (!inCode && ch === "$") {
        if (nxt === "$") {
          cur += "$$";
          i++;
          continue;
        }
        inDollar = !inDollar;
        cur += ch;
        continue;
      }
      if (ch === "|" && !inCode && !inDollar && parenMath === 0 && bracketMath === 0) {
        cells.push(cur.trim());
        cur = "";
        continue;
      }
      cur += ch;
    }
    cells.push(cur.trim());
    return cells;
  }

  function truncateSafeMath(raw, maxLen = 46) {
    const s = repairControlEscapes(String(raw == null ? "" : raw)).replace(/\s+/g, " ").trim();
    if (!s || s.length <= maxLen) return s;
    const tokenRe = /\$\$[\s\S]{1,800}?\$\$|\\\[[\s\S]{1,800}?\\\]|\\\([\s\S]{1,600}?\\\)|\$[^$\n]{1,300}?\$|`[^`\n]+`/g;
    let out = "";
    let lastIdx = 0;
    let m;
    while ((m = tokenRe.exec(s)) !== null) {
      if (m.index > lastIdx) {
        const plain = s.slice(lastIdx, m.index);
        if (out.length + plain.length >= maxLen) {
          out += plain.slice(0, Math.max(0, maxLen - out.length));
          return out.replace(/\\\(|\\\[|[\s\\$]+$/, "") + "…";
        }
        out += plain;
      }
      const tok = m[0];
      if (out.length + tok.length > maxLen + 24 && out.length > 0) {
        return out.trimEnd() + "…";
      }
      out += tok;
      lastIdx = m.index + tok.length;
      if (out.length >= maxLen) {
        return lastIdx < s.length ? out + "…" : out;
      }
    }
    if (lastIdx < s.length) {
      const rest = s.slice(lastIdx);
      if (out.length + rest.length > maxLen) {
        out += rest.slice(0, Math.max(0, maxLen - out.length)).replace(/\\\(|\\\[|[\s\\$]+$/, "");
        return out + "…";
      }
      out += rest;
    }
    return out;
  }

  function renderMarkdown(md, { mathOutput = "html" } = {}) {
    const inline = (text) => formatInline(text, [], mathOutput);
    const src = repairControlEscapes(String(md || ""))
      .replace(/\r\n/g, "\n")
      .replace(/\r(?=(?:ight|ho\b|angle|ceil|floor|brace|Vert|vert|ule))/g, "\\r")
      .trim();
    if (!src) return "";

    const blockStash = [];
    let working = src;

    // 1. 保护代码块
    working = working.replace(/```([A-Za-z0-9_-]*)\n([\s\S]*?)```/g, (_m, _lang, code) => {
      const idx = blockStash.length;
      blockStash.push(`<pre><code>${esc(code.replace(/\n$/, ""))}</code></pre>`);
      return `\n\u0000B${idx}\u0000\n`;
    });

    // 2. 保护独立公式块 $$...$$ 与 \[...\]（兼容引用块 > 前缀）
    working = working.replace(
      /(^[ \t]*>[ \t]?)?\$\$([\s\S]*?)\$\$|(^[ \t]*>[ \t]?)?\\\[([\s\S]*?)\\\]/gm,
      (_m, q1, m1, q2, m2) => {
        const quotePrefix = q1 || q2 || "";
        let expr = m1 != null ? m1 : m2 || "";
        if (quotePrefix) {
          expr = expr.replace(/^[ \t]*>[ \t]?/gm, "");
        }
        const idx = blockStash.length;
        blockStash.push(`<div class="math-display">${renderTex(expr, true, mathOutput)}</div>`);
        return quotePrefix ? `\n> \u0000B${idx}\u0000\n` : `\n\u0000B${idx}\u0000\n`;
      }
    );

    const lines = working.split("\n");
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) {
        i++;
        continue;
      }
      const bMatch = trimmed.match(/^\u0000B(\d+)\u0000$/);
      if (bMatch) {
        out.push(blockStash[Number(bMatch[1])]);
        i++;
        continue;
      }

      // 标题
      const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        const level = Math.min(4, hMatch[1].length + 1);
        out.push(`<h${level}>${inline(hMatch[2])}</h${level}>`);
        i++;
        continue;
      }

      // Markdown 表格（支持单元格内 $P(A|B)$、$|x|$ 等含竖线公式）
      if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const parseRow = (r) => splitTableRow(r).map(inline);
        const headers = parseRow(trimmed);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
          rows.push(parseRow(lines[i]));
          i++;
        }
        const thead = "<tr>" + headers.map((h) => `<th>${h}</th>`).join("") + "</tr>";
        const tbody = rows.map((r) => "<tr>" + r.map((c) => `<td>${c}</td>`).join("") + "</tr>").join("");
        out.push(`<div class="prose-table-wrap"><table><thead>${thead}</thead><tbody>${tbody}</tbody></table></div>`);
        continue;
      }

      // 引用块
      if (trimmed.startsWith(">")) {
        const qLines = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          qLines.push(lines[i].trim().replace(/^>\s?/, ""));
          i++;
        }
        const qParts = qLines.map((l) => {
          const bm = l.trim().match(/^\u0000B(\d+)\u0000$/);
          return bm ? blockStash[Number(bm[1])] : inline(l);
        });
        out.push(`<blockquote>${qParts.join("<br>")}</blockquote>`);
        continue;
      }

      // 列表
      const listMatch = trimmed.match(/^([-*•]|(\d+)[.)、])\s+/);
      if (listMatch) {
        const isOrdered = Boolean(listMatch[2]);
        const startNum = isOrdered ? Number(listMatch[2]) : 1;
        const tag = isOrdered ? (startNum > 1 ? `ol start="${startNum}"` : "ol") : "ul";
        const closeTag = isOrdered ? "ol" : "ul";
        const items = [];
        while (i < lines.length && /^([-*•]|\d+[.)、])\s+/.test(lines[i].trim())) {
          items.push(`<li>${inline(lines[i].trim().replace(/^([-*•]|\d+[.)、])\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<${tag}>${items.join("")}</${closeTag}>`);
        continue;
      }

      // 普通段落（整段合并后再 formatInline，避免软换行切断 \(...\) 公式）
      const pLines = [];
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !/^\u0000B\d+\u0000$/.test(lines[i].trim()) &&
        !/^(#{1,4}\s+|>\s?|[-*•]\s+|\d+[.)、]\s+)/.test(lines[i].trim())
      ) {
        pLines.push(lines[i].trim());
        i++;
      }
      out.push(`<p>${inline(pLines.join("\n"))}</p>`);
    }

    return out.join("");
  }

  // 纯前端公式与 Markdown 规范化重排器：零网络请求、不调用 AI，毫秒级修复定界符破损、裸公式与换行粘连
  function polishMathText(raw, { mathOnly = false } = {}) {
    const orig = String(raw == null ? "" : raw);
    if (!orig.trim()) return { text: orig, changed: false };

    const vault = [];
    const keep = (chunk) => {
      const k = `\u0000P${vault.length}\u0000`;
      vault.push(chunk);
      return k;
    };

    let s = orig;

    // 1. 保护围栏代码块、行内代码、链接与出处徽章
    s = s.replace(/```[\s\S]*?```/g, (m) => keep(m));
    s = s.replace(/`[^`\n]+`/g, (m) => keep(m));
    s = s.replace(/https?:\/\/[^\s)）】>]+/g, (m) => keep(m));
    s = s.replace(/【出处：[^】]{1,80}】/g, (m) => keep(m));
    s = repairControlEscapes(s).replace(/\r\n/g, "\n");

    // 2. 修复字面双转义换行 \\n（排除 \neq / \nu / \nabla / \notin / \neg 等 LaTeX 命令）与紧贴标题
    if (!mathOnly) {
      s = s.replace(
        /\\n(?!(?:eq|e|u|abla|otin|i|eg|less|gtr|leq|geq|atural|ewcommand|olimits|ormalsize)(?![A-Za-z]))/g,
        "\n"
      );
      s = s.replace(/^(#{1,4})([^\s#])/gm, "$1 $2");
    }

    // 3. 修复全角美元符、误转义 \$...\$、首尾多余空格 $ expr $ 与混搭定界符 \(...$ / $...\)
    s = s.replace(/＄([^＄\n]{1,400}?)＄/g, (m, inner) => !mathOnly || looksLikeMath(inner) ? `$${inner.trim()}$` : m);
    s = s.replace(/\\\$([^$\n]{1,300}?)\\\$/g, (m, inner) => (looksLikeMath(inner) ? `$${inner.trim()}$` : m));
    s = s.replace(/\\\(([^$()\n]{1,240}?)\$(?!\$)/g, (_m, inner) => `\\(${inner}\\)`);
    s = s.replace(/(?<!\$)\$([^$()\n]{1,240}?)\\\)/g, (_m, inner) => `\\(${inner}\\)`);
    s = s.replace(/(?<!\$)\$\s+([^$\n]{1,300}?)\s+\$(?!\$)/g, (m, inner) => (looksLikeMath(inner) ? `$${inner.trim()}$` : m));

    // 4. 自动补齐行末因截断遗留的半截未闭合定界符（如 `同一组样本 \(x_1` -> `同一组样本 \(x_1\)`）
    s = s
      .split("\n")
      .map((line) => {
        let ln = line;
        const openP = (ln.match(/\\\(/g) || []).length;
        const closeP = (ln.match(/\\\)/g) || []).length;
        if (openP > closeP) {
          const lastOpen = ln.lastIndexOf("\\(");
          const tail = ln.slice(lastOpen + 2);
          if (tail.trim() && !/[\u4e00-\u9fa5]{2,}/.test(tail)) {
            ln = ln + "\\)";
          }
        }
        const openB = (ln.match(/\\\[/g) || []).length;
        const closeB = (ln.match(/\\\]/g) || []).length;
        if (openB > closeB && !mathOnly) {
          const lastOpen = ln.lastIndexOf("\\[");
          const tail = ln.slice(lastOpen + 2);
          if (tail.trim()) ln = ln + "\\]";
        }
        return ln;
      })
      .join("\n");

    // 5. 暂存所有已闭合的合法公式块，避免二次包裹
    s = s.replace(/\$\$[\s\S]{1,2400}?\$\$|\\\[[\s\S]{1,2400}?\\\]|\\\([\s\S]{1,1600}?\\\)|\$([^$\n]{1,1000}?)\$/g, (m, i2) => {
      if (i2 != null && !looksLikeMath(i2)) return m;
      return keep(m);
    });

    // 6. 自动包裹漏写 $ 的裸 LaTeX 命令表达式（如 \sum_{i=1}^n X_i、\operatorname{Var}(X)、\sigma^2）
    s = s.replace(
      /\\(?:d?t?frac|sum|prod|int|iint|oint|lim|sqrt|overline|underline|bar|hat|widehat|tilde|widetilde|vec|operatorname|mathrm|mathbf|mathbb|mathcal|alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|theta|vartheta|kappa|lambda|mu|nu|xi|pi|rho|sigma|tau|phi|varphi|chi|psi|omega|Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Phi|Psi|Omega|infty|partial|nabla|pm|mp|times|div|cdot|leq|le|geq|ge|neq|ne|approx|equiv|sim|propto|in|notin|subset|subseteq|cup|cap|to|rightarrow|Rightarrow|Leftrightarrow|because|therefore|oplus|otimes|dots|cdots|ldots)(?![A-Za-z])(?:\s*\{[^{}\n]{0,80}\}|\s*\[[^\]\n]{0,40}\]|[_^](?:\{[^{}\n]{1,40}\}|[A-Za-z0-9+-])|\s+[A-Za-z0-9])*/g,
      (m) => keep(`$${m.trim()}$`)
    );

    // 7. 自动包裹漏写 $ 的裸上下标数学变量（如 X_1, x_i, S_n^2, U_{oc}，严格避开 snake_case 标识符）
    s = s.replace(
      /(?<![A-Za-z0-9_\\])([A-Za-z](?:_(?:\{[^{}\n]{1,32}\}|[0-9]|[ijkmnxyr](?![A-Za-z0-9_]))|\^(?:\{[^{}\n]{1,32}\}|[0-9+-]+))+)(?![A-Za-z0-9_])/g,
      (m) => keep(`$${m}$`)
    );

    // 8. 还原所有保护片段
    let guard = 0;
    while (s.includes("\u0000P") && guard < 6) {
      s = s.replace(/\u0000P(\d+)\u0000/g, (_m, idx) => vault[Number(idx)] || "");
      guard++;
    }

    return { text: s, changed: s !== orig };
  }

  function formatRelTime(ts) {
    if (!ts) return "";
    const diff = Math.max(0, Math.floor(Date.now() / 1000) - Number(ts));
    if (diff < 60) return "刚刚";
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    return `${Math.floor(diff / 86400)} 天前`;
  }

  // 所有 AI 请求共用的等待回显：打字点 + 已用时 + 阶段说明。
  // 讲解、追问、总结、回想、观察都走这一个实现，别各自写一套静态文案。
  function showPendingBubble(container, label, onCancel, { scroll = true } = {}) {
    if (!container) {
      const noop = () => {};
      noop.update = () => {};
      return noop;
    }
    const prevErr = container.querySelector(".stream-error-card");
    if (prevErr) prevErr.remove();
    const el = document.createElement("div");
    el.className = "block pending-block";
    const stopBtnHtml = onCancel
      ? '<button type="button" class="link-btn pending-stop-btn" title="停止当前等待">⏹ 停止</button>'
      : "";
    el.innerHTML =
      '<div class="pending-head"><span class="typing-dots"><i></i><i></i><i></i></span>' +
      `<span class="pending-label">${esc(label)}</span>${stopBtnHtml}</div>` +
      '<div class="pending-preview" hidden></div>';
    container.appendChild(el);
    const stopBtn = el.querySelector(".pending-stop-btn");
    if (stopBtn && onCancel) {
      stopBtn.onclick = () => {
        stopBtn.disabled = true;
        stopBtn.textContent = "正在停止…";
        onCancel();
      };
    }
    const labelEl = el.querySelector(".pending-label");
    const previewEl = el.querySelector(".pending-preview");
    const t0 = Date.now();
    let statusPrefix = label;
    const renderTimerText = () => {
      if (labelEl) labelEl.textContent = `${statusPrefix}（${Math.round((Date.now() - t0) / 1000)}s）`;
    };
    const timer = setInterval(renderTimerText, 1000);
    if (scroll) {
      try {
        el.scrollIntoView({ block: "end", behavior: "smooth" });
      } catch (_e) {}
    }
    const cleanup = () => {
      clearInterval(timer);
      el.remove();
    };
    // 让调用方能把气泡插到指定位置（比如插在按钮上方）
    cleanup.el = el;
    cleanup.update = (ev) => {
      if (!ev) return;
      if (ev.note) {
        // 结构化任务自己知道进行到哪一步（读了几条记录、正在写哪个分类）
        statusPrefix = `${label} · ${ev.note}`;
      } else if (ev.phase === "thinking") {
        statusPrefix = ev.reasoningChars
          ? `${label} · 深度思考中（已推演 ${ev.reasoningChars} 字）`
          : `${label} · 正在思考`;
      } else if (ev.phase === "writing") {
        statusPrefix = `${label} · 正在撰写（已写 ${ev.chars || 0} 字）`;
      }
      renderTimerText();
      if (previewEl && ev.preview) {
        previewEl.hidden = false;
        previewEl.textContent = ev.preview;
        previewEl.scrollTop = previewEl.scrollHeight;
      }
    };
    return cleanup;
  }

  function noteShelves(tree) {
    return (tree?.libraries || []).flatMap((library) => (library.shelves || []).map((shelf) => ({
      ...shelf,
      libraryName: library.name,
      label: `${library.name} / ${shelf.name}`,
    })));
  }

  function noteKindLabel(kind) {
    return kind === "notebook" ? "笔记本" : "便签";
  }

  function noteDraftShelf(shelves, draft) {
    return shelves.find((shelf) => shelf.id === draft.shelfId ||
      (!draft.shelfId && shelf.books?.some((book) => book.id === draft.bookId)))?.id;
  }

  function noteMatchExcerpt(content, query) {
    if (!query) return "";
    const text = String(content || "");
    const index = text.toLowerCase().indexOf(query.toLowerCase());
    if (index < 0) return "";
    const start = Math.max(0, index - 24);
    const end = index + query.length + 54;
    return ((start ? "…" : "") + text.slice(start, end) + (end < text.length ? "…" : "")).replace(/\s+/g, " ");
  }

  function bindNoteResults(search, list, selector) {
    function navigate(event) {
      if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return;
      const fromSearch = event.target === search;
      const results = Array.from(list.querySelectorAll(selector));
      const index = results.indexOf(event.target);
      if (!results.length || (!fromSearch && index < 0)) return;
      if (fromSearch && event.key === "Enter") results[0].click();
      else if (event.key === "ArrowDown") results[Math.min(index + 1, results.length - 1)].focus();
      else if (!fromSearch && event.key === "ArrowUp") (results[index - 1] || search).focus();
      else return;
      event.preventDefault();
    }
    search.addEventListener("keydown", navigate);
    list.addEventListener("keydown", navigate);
  }

  window.LearnCore = {
    noteMediaBase: "/learn/api/files/",
    noteDraftNamespace: "learn",
    bindNoteResults,
    noteMatchExcerpt,
    esc,
    toast,
    api,
    streamPost,
    uploadForm,
    readFileAsText,
    compressImageFile,
    loadPdfJs,
    extractPdfPages,
    renderPdfPage,
    renderMarkdown,
    renderTex,
    normalizeTexExpr,
    polishMathText,
    // 行内渲染（公式 / 强调 / 行内代码）单独暴露：推荐追问、按钮标签这类
    // 只有一行文本的地方也要能正确显示 $U_{oc}$ 这类符号。
    formatInline,
    truncateSafeMath,
    formatRelTime,
    noteShelves,
    noteKindLabel,
    noteDraftShelf,
    showPendingBubble,
  };
})();
