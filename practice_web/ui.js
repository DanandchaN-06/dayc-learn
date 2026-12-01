export const main = document.querySelector("main");
export const kindLabel = { single: "单选题", multiple: "多选题", boolean: "判断题", fill: "填空题", short: "简答题" };
export const verdictLabel = { correct: "答对", incorrect: "答错", review: "自评题" };

const paths = {
  home: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  groups: '<path d="M4 19V5a2 2 0 0 1 2-2h13v18H6a2 2 0 0 1 0-4h13M8 7h7M8 11h5"/>',
  history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5m4-1v5l3 2"/>',
  agent: '<rect x="4" y="7" width="16" height="13" rx="3"/><path d="M12 7V3m-3 10h.01m6 0h.01M9 16h6M2 12v4m20-4v4"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="m9 3-.5 2.1-2 1.2-2.1-.6-1.8 3.1 1.5 1.6v2.3l-1.5 1.6 1.8 3.1 2.1-.6 2 1.2L9 21h4l.5-2.1 2-1.2 2.1.6 1.8-3.1-1.5-1.6v-2.3l1.5-1.6-1.8-3.1-2.1.6-2-1.2L13 3Z" transform="translate(1 0)"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
  calendar: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 10h18m-12 5 2 2 4-4"/>',
  spark: '<path d="M12 2l2.4 7.6L22 12l-7.6 2.4L12 22l-2.4-7.6L2 12l7.6-2.4Z"/>',
  download: '<path d="M12 3v12m-4-4 4 4 4-4M5 17v4h14v-4"/>',
  external: '<path d="M13 4h7v7m0-7-9 9m8 0v7H4V5h7"/>',
  list: '<path d="M9 5h12M9 12h12M9 19h12M3 5h.01M3 12h.01M3 19h.01"/>',
};
export function icon(name) {
  return '<svg aria-hidden="true" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">' + paths[name] + '</svg>';
}

export function safe(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

export function presentPrompt(value) {
  return safe(value).replace(/\{\{(\d+)\}\}/g, "〔空 $1〕");
}

export async function api(path, method = "GET", body) {
  const response = await fetch("/practice/api/" + path, {
    method, headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  const message = response.status === 401 ? "登录已过期，请重新登录 Work。" : "请求失败，请稍后重试。";
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : message);
  return data;
}

export function dateTime(epoch) {
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(epoch * 1000));
}

export function heading(title, description = "") {
  return '<header class="view-heading"><h1>' + safe(title) + '</h1>' +
    (description ? '<p>' + safe(description) + '</p>' : '') + '</header>';
}

export function empty(title, description, action = "") {
  return '<section class="empty surface">' + icon("groups") + '<h2>' + safe(title) + '</h2><p>' +
    safe(description) + '</p>' + action + '</section>';
}

export function showError(error) {
  main.innerHTML = heading("加载失败", error.message) + '<button type="button" class="btn primary" id="retry-view">重试</button>';
}

export function feedbackMarkup(f) {
  return '<div class="feedback ' + (verdictLabel[f.verdict] ? f.verdict : "review") + '">' +
    '<strong>' + safe(verdictLabel[f.verdict]) + '</strong>' +
    '<dl><dt>你的作答</dt><dd>' + safe(f.response) + '</dd><dt>参考答案</dt><dd>' + safe(f.expected) + '</dd>' +
    (f.explanation ? '<dt>解析</dt><dd>' + safe(f.explanation) + '</dd>' : '') +
    '</dl></div>';
}

export function recordMarkup(items) {
  return items.map((item) =>
    '<details class="record"><summary><span><strong>' + presentPrompt(item.prompt) + '</strong>' +
    '<small>' + safe(item.title) + ' · ' + safe(kindLabel[item.kind]) + ' · ' + safe(dateTime(item.time)) + '</small></span>' +
    '<span class="pill ' + (verdictLabel[item.feedback.verdict] ? item.feedback.verdict : "review") + '">' +
    safe(verdictLabel[item.feedback.verdict]) + '</span></summary>' + feedbackMarkup(item.feedback) +
    '</details>').join("");
}

export function groupCard(group) {
  const color = ["violet", "mint", "amber", "blue"].includes(group.theme) ? group.theme : "blue";
  const exact = group.total > 0 && group.answered >= group.total;
  const status = group.children ? group.children + " 个子题组" :
    !group.total ? "等待导入" : exact ? "已完成" : group.answered ? "进行中" : "未开始";
  const action = exact ? "重新练习" : group.answered ? "继续练习" : group.total ? "开始练习" : "查看题组";
  return '<article class="group-card surface"><div class="card-top"><span class="group-icon ' + color + '">' +
    icon(group.demo ? "groups" : "list") + '</span><span class="pill">' + (group.demo ? "体验题组" : safe(status)) +
    '</span></div><h3>' + safe(group.title) + '</h3><p>' + safe(group.description || "题组练习") +
    '</p>' + (group.total ? '<div class="progress-label"><span>' + safe(group.subject || "未分类") + '</span><span>' + group.answered +
    ' / ' + group.total + ' 题</span></div><progress max="' + Math.max(group.total, 1) + '" value="' + group.answered +
    '" aria-label="题组进度"></progress>' : '') + '<a class="btn card-btn" href="#group/' + encodeURIComponent(group.id) + '">' +
    action + '<span class="sr-only"> ' + safe(group.title) + '</span></a></article>';
}
