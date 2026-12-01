import { api, empty, feedbackMarkup, groupCard, heading, icon, kindLabel, main, presentPrompt, safe } from "./ui.js";
import { attachChat, chatMarkup } from "./chat.js";

function answerFields(q) {
  if (q.kind === "fill") {
    return Array.from({ length: q.blanks }, (_, i) =>
      '<label class="field">空 ' + (i + 1) + '<input type="text" maxlength="200" required autocomplete="off" /></label>'
    ).join("");
  }
  if (q.kind === "short") {
    return '<label class="field">你的作答<textarea maxlength="4000" rows="5" required></textarea></label>';
  }
  const type = q.kind === "multiple" ? "checkbox" : "radio";
  return '<fieldset><legend class="sr-only">作答选项</legend>' +
    q.options.map((option, i) =>
      '<label class="option"><input type="' + type + '" name="choice" value="' + i + '"' +
      (type === "radio" ? " required" : "") + '><span class="option-key">' + String.fromCharCode(65 + i) +
      '</span><span>' + safe(option) + '</span></label>'
    ).join("") + '</fieldset>';
}

function answerValue(form, kind) {
  if (kind === "fill") return Array.from(form.querySelectorAll("input"), (input) => input.value);
  if (kind === "short") return form.querySelector("textarea").value;
  return Array.from(form.querySelectorAll("input:checked"), (input) => Number(input.value));
}

export function showPractice(data, requestedQuestion = null) {
  const { group, questions, children = [] } = data;
  const completed = new Set(data.completed);
  const reviewed = new Map();
  const transcripts = new Map();
  const pending = new Map();
  const requested = questions.findIndex(q => q.id === requestedQuestion);
  let index = requested >= 0 ? requested : Math.max(0, questions.findIndex(q => !completed.has(q.id)));
  let round = new Set();
  const redo = completed.size === questions.length;
  const back = group.parentId ? '<a class="text-link back" href="#group/' + encodeURIComponent(group.parentId) +
    '">返回父题组</a>' : '<a class="text-link back" href="#groups">返回题组</a>';
  const childCards = children.length ? '<section class="section child-groups"><header class="section-head"><h2>子题组</h2></header>' +
    '<div class="groups-grid">' + children.map(groupCard).join("") + '</div></section>' : '';
  if (!questions.length) {
    main.innerHTML = back + heading(group.title, group.description) +
      (childCards || empty("题组还没有题目", "在 Agent 中向这个题组批量导入题目。",
      '<a class="btn" href="#agent">Agent 管理</a>'));
    return;
  }

  function draw() {
    const question = questions[index];
    const chat = transcripts.get(question.id) || { turns: [], busy: false, status: "", draft: "" };
    transcripts.set(question.id, chat);
    const learnButton = question.lessonId ? '<button class="btn lesson-open" id="learn-open" type="button">' +
      icon("groups") + '学知识</button>' : '';
    const deepLearnHref = "/learn/from-practice?group=" + encodeURIComponent(group.id) +
      "&question=" + encodeURIComponent(question.id) +
      (question.lessonId ? "&lesson=" + encodeURIComponent(question.lessonId) : "");
    const deepLearnLink = '<a class="btn" href="' + safe(deepLearnHref) + '">去精通</a>';
    main.innerHTML = back + heading(group.title, group.description) + childCards +
      '<div class="practice-layout"><section class="surface question">' +
      '<header class="question-top"><span class="pill">' + safe(kindLabel[question.kind]) + '</span><span class="muted">' +
      safe(question.level) + '</span><div class="question-tools">' + learnButton + deepLearnLink +
      '<button class="btn ask" id="ask-ai" type="button">' + icon("spark") + '问 AI</button></div></header>' +
      '<h2 class="prompt" tabindex="-1">' + presentPrompt(question.prompt) + '</h2>' +
      (question.kind === "multiple" ? '<p class="muted question-hint">请选择所有正确选项。</p>' : '') +
      (group.archived ? '<p class="muted">题组已归档。可在做题记录中回顾历史作答。</p>' : '') +
      '<form id="answer-form"' + (group.archived ? ' hidden' : '') + '>' +
      '<fieldset id="answer-fields">' + answerFields(question) + '</fieldset>' +
      '<p id="answer-status" class="inline-status" role="status"></p>' +
      '<div class="question-actions"><button type="submit" class="btn primary" id="submit-answer">提交答案</button>' +
      '<button type="button" class="btn" id="try-again" hidden>再答一次</button></div></form>' +
      '<div id="question-feedback" tabindex="-1"></div><div class="question-actions" id="next-action"></div>' +
      '</section><aside class="surface question-map"><h2>题目进度</h2><p>已做 ' + completed.size + ' / ' + questions.length + ' 题</p>' +
      '<progress value="' + completed.size + '" max="' + questions.length + '" aria-label="题组进度"></progress>' +
      '<div class="question-numbers">' + questions.map((item, i) => '<button type="button" data-index="' + i +
        '" class="' + (completed.has(item.id) ? 'done' : '') + '" aria-label="第 ' + (i + 1) + ' 题' +
        (completed.has(item.id) ? '，已做' : '') + '"' + (i === index ? ' aria-current="step"' : '') + '>' +
        (i + 1) + '</button>').join("") + '</div></aside></div>' +
      chatMarkup("题干和对话会发送给你设置的服务商。") +
      (question.lessonId ? '<dialog class="lesson-modal" aria-labelledby="lesson-modal-title">' +
        '<header><h2 id="lesson-modal-title">' + icon("groups") + '知识讲解</h2>' +
        '<button class="btn lesson-return" type="button">返回做题</button></header>' +
        '<iframe title="知识讲解"></iframe></dialog>' : '');
    const form = main.querySelector("#answer-form");
    const submitButton = main.querySelector("#submit-answer");
    const fields = main.querySelector("#answer-fields");
    const status = main.querySelector("#answer-status");
    const retry = main.querySelector("#try-again");
    const output = main.querySelector("#question-feedback");
    const nextAction = main.querySelector("#next-action");
    const focusQuestion = () => main.querySelector(".prompt").focus({ preventScroll: true });
    function open(i) {
      index = i;
      draw();
      focusQuestion();
    }
    function showFeedback(feedback, focus = false) {
      output.innerHTML = feedbackMarkup(feedback);
      fields.disabled = true;
      submitButton.hidden = true;
      retry.hidden = false;
      const outstanding = (q) => redo ? !round.has(q.id) : !completed.has(q.id);
      let next = questions.findIndex((q, i) => i > index && outstanding(q));
      if (next < 0) next = questions.findIndex(outstanding);
      if (next >= 0) {
        nextAction.innerHTML = '<button type="button" class="btn primary">下一题</button>';
        nextAction.querySelector("button").onclick = () => open(next);
      } else {
        nextAction.innerHTML = '<p class="muted">本轮练习已完成。</p><a class="btn primary" href="#history">查看做题记录</a>';
      }
      if (focus) output.focus();
    }
    const prior = reviewed.get(question.id);
    if (prior) showFeedback(prior);
    retry.onclick = () => {
      reviewed.delete(question.id);
      pending.delete(question.id);
      draw();
      focusQuestion();
    };
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (submitButton.disabled) return;
      const answer = answerValue(form, question.kind);
      if ((Array.isArray(answer) && (!answer.length || answer.some(item => typeof item === "string" && !item.trim()))) ||
          (typeof answer === "string" && !answer.trim())) {
        status.textContent = "请先完成作答。";
        return;
      }
      const serialized = JSON.stringify(answer);
      let attempt = pending.get(question.id);
      if (!attempt || attempt.serialized !== serialized) {
        attempt = { requestId: crypto.randomUUID(), serialized };
        pending.set(question.id, attempt);
      }
      submitButton.disabled = true;
      fields.disabled = true;
      status.textContent = "正在提交…";
      try {
        const response = await api("attempts", "POST", {
          groupId: group.id, questionId: question.id, answer, requestId: attempt.requestId,
        });
        completed.add(question.id);
        round.add(question.id);
        reviewed.set(question.id, response);
        pending.delete(question.id);
        if (!form.isConnected) return;
        draw();
        main.querySelector("#question-feedback").focus();
      } catch (error) {
        status.textContent = error.message;
        submitButton.disabled = false;
        fields.disabled = false;
      }
    };
    for (const button of main.querySelectorAll("button[data-index]")) {
      button.onclick = () => open(Number(button.dataset.index));
    }
    attachChat(main.querySelector(".chat-dialog"), main.querySelector("#ask-ai"),
      chat, { groupId: group.id, questionId: question.id });
    if (question.lessonId) {
      const dialog = main.querySelector(".lesson-modal");
      const openLesson = main.querySelector("#learn-open");
      const frame = dialog.querySelector("iframe");
      dialog.querySelector("button").onclick = () => dialog.close();
      openLesson.onclick = () => {
        if (!frame.getAttribute("src")) {
          const params = new URLSearchParams({ question: question.id, embed: "1" });
          frame.src = "/practice/learn/" + encodeURIComponent(group.id) + "/" +
            encodeURIComponent(question.lessonId) + "?" + params;
        }
        dialog.showModal();
      };
    }
  }
  draw();
}
