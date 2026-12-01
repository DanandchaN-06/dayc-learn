import { attachChat, chatMarkup } from "./chat.js";
import { main } from "./ui.js";

const { group, lesson, question } = main.dataset;
const context = { groupId: group, lessonId: lesson };
if (question) context.questionId = question;
main.insertAdjacentHTML("beforeend", chatMarkup("本页讲解和对话会发送给你设置的服务商。"));
attachChat(main.querySelector(".chat-dialog"), main.querySelector("#lesson-ai"),
  { turns: [], busy: false, status: "", draft: "" }, context);
