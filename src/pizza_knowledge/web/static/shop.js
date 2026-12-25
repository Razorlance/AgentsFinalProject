"use strict";

const transcript = document.getElementById("transcript");
const greeting = transcript.firstElementChild.cloneNode(true);
const receipt = document.getElementById("receipt");
const notice = document.getElementById("notice");
const email = document.getElementById("email");
const draft = document.getElementById("message");
const counter = document.querySelector(".counter");
const csrfTag = document.querySelector('meta[name="csrf-token"]');
const reset = document.getElementById("reset");
const price = new Intl.NumberFormat("ru-RU");
let busy = false;

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function sourceLink(source) {
  const match = /^(rules\.md|courses\.md)#(.+)$/.exec(source.id);
  if (!match) return node("span", source.title);
  const link = node("a", source.title);
  link.href = `/sources/${match[1]}?${new URLSearchParams({section: match[2]})}`;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function addMessage(text, user = false, sources = [], phrase = "") {
  const message = node("div", undefined, user ? "message message-user" : "message");
  const body = node("p");
  if (phrase) {
    const accent = node("strong", phrase, "cashier-phrase");
    accent.lang = "it";
    body.append(accent, " ");
  }
  body.append(text);
  message.append(node("span", user ? "Вы" : "Шеф Джино", "message-by"), body);
  if (sources.length) {
    const references = node("ul");
    references.setAttribute("aria-label", "Источники ответа");
    for (const source of sources) {
      const item = node("li");
      item.append(sourceLink(source));
      references.append(item);
    }
    message.append(references);
  }
  transcript.append(message);
  while (transcript.children.length > 61) transcript.firstElementChild.remove();
  transcript.scrollTop = transcript.scrollHeight;
}

function setNotice(text = "", error = false) {
  notice.textContent = text;
  notice.classList.toggle("notice-error", error);
  notice.hidden = !text;
}

function setBusy(value) {
  busy = value;
  for (const control of counter.querySelectorAll("button, input, textarea")) control.disabled = busy;
}

function clearReceipt() {
  receipt.hidden = true;
  receipt.replaceChildren();
}

function clearConversation() {
  transcript.replaceChildren(greeting.cloneNode(true));
  draft.value = "";
  clearReceipt();
}

function renderReceipt(pending) {
  const title = {refund: "Возврат оплаты", certificate: "Выдача сертификата"}[pending.kind];
  if (typeof title !== "string" || typeof pending.id !== "string") return;
  const confirm = node("button", "Подтвердить", "button button-primary");
  const reject = node("button", "Отказаться", "button button-outline");
  for (const [button, decision] of [[confirm, "confirm"], [reject, "reject"]]) {
    button.type = "button";
    button.disabled = busy;
    button.addEventListener("click", () => send(
      `/approvals/${encodeURIComponent(pending.id)}`, {decision},
      decision === "confirm" ? "Проверяем и выполняем действие…" : "Отклоняем действие…",
      (result) => {
        clearReceipt();
        showResult(result);
      },
    ));
  }
  const actions = node("div", undefined, "form-row");
  actions.append(confirm, reject);
  receipt.replaceChildren(node("h3", `Чек · ${title}`), node("p", `Заказ ${pending.order_id} · ${pending.course}`));
  if (pending.kind === "refund" && pending.amount != null) {
    const amount = typeof pending.amount === "number" ? price.format(pending.amount) : pending.amount;
    receipt.append(node("p", `Сумма возврата: ${amount} ₽`));
  }
  receipt.append(node("p", "Действие не выполнено. Нужен отдельный выбор."), actions);
  receipt.hidden = false;
}

const cashierLines = {
  answered: ["Mamma mia!", "Вот что откопал между рецептами!"],
  casual_answered: ["Ma certo!", ""],
  identified: ["Perfettissimo!", "Записал! И нет, не кетчупом."],
  order_found: ["Eccolo!", "Поймал заказ за корочку!"],
  orders_found: ["Eccoli tutti!", "Целый противень заказов!"],
  pending_approval: ["Un momento!", "Шеф убрал руки от кнопки. Дальше решаете вы!"],
  needs_confirmation: ["Un momento!", ""],
  success: ["È fatta!", "Звените в кухонный колокольчик!"],
  rejected: ["Va bene, va bene!", "Руки убрал, чек отложил."],
  needs_email: ["Aspetta!", "У нас тут касса, а не гадание на оливках!"],
  not_found: ["Ma dov’è?!", "Я даже под противнем посмотрел."],
  denied: ["Mi dispiace!", "Даже двойная моцарелла правила не переплавит."],
  refund_eligible: ["Ecco, ecco!", "Условия проверены, тесто не подкупало кассу."],
  certificate_eligible: ["Che meraviglia!", "Сертификат почти у самой печи."],
  certificate_issued: ["Ah, eccolo!", "Второй не печём, первый уже готов."],
  backend_error: ["Mamma mia!", "Касса сейчас барахлит."],
  limit_reached: ["Accidenti!", "Запутался, как сыр на вилке."],
};

function showResult(result) {
  const [phrase, aside] = Object.hasOwn(cashierLines, result.status)
    ? cashierLines[result.status]
    : ["Un attimo!", "Шеф проверил, вот что получилось."];
  addMessage(aside ? `${aside}\n${result.text}` : result.text, false, result.sources, phrase);
  if (result.status === "pending_approval" && result.pending) renderReceipt(result.pending);
}

async function send(path, payload, waiting, handle) {
  if (busy) return;
  setBusy(true);
  setNotice(waiting);
  try {
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrfTag.content},
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok) {
      if (response.status === 403) {
        clearConversation();
        email.value = "";
      }
      setNotice(result.text || "Не удалось выполнить запрос.", true);
      return;
    }
    if (result.session_changed) {
      csrfTag.content = result.csrf;
      clearConversation();
    }
    setNotice();
    handle(result);
  } catch {
    setNotice("Не удалось получить ответ сервиса. Если вы подтверждали действие, проверьте статус заказа перед повтором.", true);
  } finally {
    setBusy(false);
  }
}

document.getElementById("identity-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const value = email.value.trim();
  if (!value || busy) return;
  send("/session/identify", {email: value}, "Указываем покупателя…", showResult);
});

reset.addEventListener("click", async () => {
  await send("/session/reset", {}, "Сбрасываем сессию…", (result) => {
    email.value = "";
    setNotice(result.text);
  });
  if (!busy) email.focus();
});

document.getElementById("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = draft.value.trim();
  if (!text || busy) return;
  addMessage(text, true);
  draft.value = "";
  await send("/chat", {text}, "Un momento! Джино роется в рецептах…", showResult);
  draft.focus();
});

for (const button of document.querySelectorAll("[data-course]")) {
  button.addEventListener("click", () => {
    if (busy) return;
    draft.value = `Расскажите о курсе «${button.dataset.course}».`;
    draft.focus();
  });
}
