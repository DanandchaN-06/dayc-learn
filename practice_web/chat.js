import { api, safe } from "./ui.js";

export function chatMarkup(notice) {
  return '<dialog class="chat-dialog" aria-labelledby="chat-title"><div class="chat-wrap"><header><div><h2 id="chat-title">问 AI</h2>' +
      '<p class="muted">' + safe(notice) + '</p></div><button type="button" class="btn close">关闭</button></header>' +
      '<div class="messages" aria-live="polite"></div><form><label class="field">你的问题<textarea rows="2" maxlength="2000" required></textarea></label>' +
      '<p class="chat-status inline-status" role="status"></p><div class="question-actions"><a class="text-link" href="/practice/#settings" target="_blank" rel="noopener">AI 设置</a>' +
      '<button class="btn primary send" type="submit">发送</button></div></form></div></dialog>';
}

export function attachChat(dialog, button, chat, context) {
  const transcript = chat.turns;
  const form = dialog.querySelector("form");
  const input = form.querySelector("textarea");
  const messages = dialog.querySelector(".messages");
  const status = dialog.querySelector(".chat-status");
  const send = dialog.querySelector(".send");
  dialog.querySelector(".close").onclick = () => dialog.close();
  function draw() {
    send.disabled = chat.busy;
    status.textContent = chat.status;
    messages.replaceChildren();
    if (!transcript.length) {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = context.lessonId ? "可以追问一个步骤，或请 AI 用另一组数据讲解。" :
        "可以问「给我一点提示」，也可以说说你卡在了哪一步。";
      messages.append(p);
      return;
    }
    for (const turn of transcript) {
      const p = document.createElement("p");
      p.className = "message " + turn.role;
      p.textContent = turn.content;
      messages.append(p);
    }
    messages.scrollTop = messages.scrollHeight;
  }
  chat.update = () => {
    if (!dialog.isConnected) return;
    if (chat.draft) input.value = chat.draft;
    draw();
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (chat.busy) return;
    const question = input.value.trim();
    if (!question) return;
    const message = { role: "user", content: question };
    const messagesToSend = [...transcript.slice(-8), message];
    transcript.push(message);
    input.value = "";
    chat.draft = "";
    chat.status = "AI 正在思考…";
    chat.busy = true;
    draw();
    try {
      const data = await api("ai", "POST", { ...context, messages: messagesToSend });
      transcript.push({ role: "assistant", content: data.reply });
      chat.status = "";
    } catch (error) {
      transcript.pop();
      chat.draft = question;
      chat.status = error.message;
    } finally {
      chat.busy = false;
      chat.update();
    }
  };
  button.onclick = () => {
    chat.update();
    dialog.showModal();
    input.focus();
  };
}
