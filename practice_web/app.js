import { api, empty, groupCard, heading, icon, main, recordMarkup, safe, showError } from "./ui.js";
import { showPractice } from "./practice.js";
import { showAgent, showSettings } from "./settings.js";

let renderNumber = 0;
const titles = { home: "练习概览", groups: "我的题组", history: "做题记录", agent: "Agent 管理", settings: "设置" };
for (const link of document.querySelectorAll("[data-nav]")) {
  link.prepend(document.createRange().createContextualFragment(icon(link.dataset.nav)));
}
document.querySelector(".work-link").prepend(document.createRange().createContextualFragment(icon("external")));

function groupsMarkup(groups, title, link = "") {
  const custom = groups.filter(group => !group.demo && !group.parentId);
  const demos = groups.filter(group => group.demo);
  return '<section class="section"><header class="section-head"><h2>' + title + '</h2>' + link + '</header>' +
    (custom.length ? '<div class="groups-grid">' + custom.map(groupCard).join("") + '</div>' :
      '<div class="surface group-empty"><span class="group-icon mint">' + icon("agent") + '</span><div>' +
      '<strong>你的题组由 Agent 管理</strong><p>连接 Agent 后，可以把笔记、错题或练习材料整理成题组。</p>' +
      '</div><a class="btn" href="#agent">连接 Agent</a></div>') +
    '<header class="section-head subhead"><h2>体验题组</h2></header><div class="groups-grid">' +
    demos.map(groupCard).join("") + '</div></section>';
}

function overviewMarkup(data) {
  const ready = data.groups.find(g => g.total && g.answered < g.total);
  const action = ready ? '<a class="btn primary" href="#group/' + encodeURIComponent(ready.id) + '">' +
    (ready.answered ? "继续练习" : "开始练习") + '</a>' : '<a class="btn primary" href="#groups">查看题组</a>';
  const percent = data.stats.graded ? Math.round(data.stats.correct * 100 / data.stats.graded) + "%" : "—";
  const stats = [
    ["check", data.stats.answered, "累计作答"],
    ["target", percent, "客观题正确率"],
    ["calendar", data.stats.today, "今天已做"],
  ];
  return '<section class="hero"><div class="hero-copy"><h1>练习概览</h1><p>选一个题组，逐题练习、即时看解析。碰到卡住的题，可以随时问 AI。</p>' +
    action + '</div><div class="hero-art" aria-hidden="true"><div class="paper back-paper"></div><div class="paper front-paper">' +
    '<span class="paper-check">' + icon("check") + '</span><i></i><i></i><i></i></div><span class="art-spark">' +
    icon("spark") + '</span></div></section><section aria-label="练习统计" class="stats">' +
    stats.map(([symbol, number, label]) => '<article class="surface stat"><span class="stat-icon">' + icon(symbol) +
      '</span><div><strong>' + number + '</strong><span>' + label + '</span></div></article>').join("") +
    '</section>' + groupsMarkup(data.groups, "我的题组", '<a class="text-link" href="#groups">查看全部</a>') +
    '<section class="section"><header class="section-head"><h2>最近作答</h2><a class="text-link" href="#history">全部记录</a></header>' +
    (data.recent.length ? '<div class="surface record-list">' + recordMarkup(data.recent) + '</div>' :
      '<div class="surface understated">提交第一道题后，这里会显示作答和解析。</div>') + '</section>';
}

async function showHistory(isCurrent) {
  main.innerHTML = heading("做题记录", "翻看每一次作答、参考答案和解析。") +
    '<div class="filters"><label for="record-filter">作答结果</label><select id="record-filter"><option value="">全部</option>' +
    '<option value="correct">答对</option><option value="incorrect">答错</option><option value="review">自评题</option>' +
    '</select></div><div id="history-data"></div><div id="history-footer"></div>';
  const select = main.querySelector("select");
  const container = main.querySelector("#history-data");
  const footer = main.querySelector("#history-footer");
  let version = 0;
  async function load(before) {
    const requestNumber = ++version;
    const query = new URLSearchParams();
    if (before) query.set("before", before);
    if (select.value) query.set("verdict", select.value);
    if (!before) container.innerHTML = '<p role="status">正在载入记录…</p>';
    footer.replaceChildren();
    try {
      const data = await api("history?" + query);
      if (!isCurrent() || requestNumber !== version) return;
      if (!before) {
        container.innerHTML = data.items.length ? '<div class="surface record-list"></div>' :
          empty("暂无匹配记录", "练习提交后，作答会自动保存在这里。");
      }
      if (data.items.length) container.querySelector(".record-list").insertAdjacentHTML("beforeend", recordMarkup(data.items));
      if (data.next) {
        footer.innerHTML = '<button type="button" class="btn">加载更多</button>';
        footer.querySelector("button").onclick = () => load(data.next);
      }
    } catch (error) {
      if (!isCurrent() || requestNumber !== version) return;
      if (!before) container.replaceChildren();
      const line = document.createElement("p");
      line.setAttribute("role", "alert");
      line.textContent = error.message;
      footer.append(line);
      const retry = document.createElement("button");
      retry.className = "btn";
      retry.textContent = "重试";
      retry.onclick = () => load(before);
      footer.append(retry);
    }
  }
  select.onchange = () => load(null);
  await load(null);
}

async function render(focus = false) {
  const number = ++renderNumber;
  const current = () => number === renderNumber;
  const params = new URLSearchParams(location.search);
  const requested = location.hash.slice(1) || (params.has("group") ?
    "group/" + encodeURIComponent(params.get("group")) : params.get("view") || "home");
  if (requested === "main") return;
  const view = requested.startsWith("group/") ? "group" : Object.hasOwn(titles, requested) ? requested : "home";
  for (const link of document.querySelectorAll("[data-nav]")) {
    if (link.dataset.nav === (view === "group" ? "groups" : view)) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  document.title = (titles[view] || "题组练习") + " · 练习簿";
  main.setAttribute("aria-busy", "true");
  main.innerHTML = '<p class="surface loading" role="status">正在载入…</p>';
  try {
    if (view === "group") {
      const id = decodeURIComponent(requested.slice(6));
      const data = await api("groups/" + encodeURIComponent(id));
      if (current()) showPractice(data, params.get("group") === id ? params.get("question") : null);
    } else if (view === "history") {
      await showHistory(current);
    } else if (view === "agent" || view === "settings") {
      const settings = await api("settings");
      if (current()) (view === "agent" ? showAgent : showSettings)(settings);
    } else {
      const data = await api("overview");
      if (current()) {
        document.querySelector("#account").textContent = data.name;
        main.innerHTML = view === "home" ? overviewMarkup(data) :
          heading("我的题组", "打开一个题组继续练习。") + groupsMarkup(data.groups, "个人题组");
      }
    }
  } catch (error) {
    if (current()) {
      showError(error);
      main.querySelector("#retry-view").onclick = () => render(true);
    }
  } finally {
    if (current()) {
      main.setAttribute("aria-busy", "false");
      if (focus) main.focus({ preventScroll: true });
    }
  }
}

document.querySelector(".skip").onclick = (event) => {
  event.preventDefault();
  main.focus();
};
window.addEventListener("hashchange", () => {
  window.scrollTo(0, 0);
  render(true);
});
render();
