"use strict";

const banner = document.querySelector("#response");
const planForm = document.querySelector("#plan-form");
const planner = document.querySelector("#planner");
const candidate = document.querySelector("#candidate");
const offset = document.querySelector("#candidate-offset");
const offsetLabel = document.querySelector("#offset-label");
const planEffect = document.querySelector("#plan-effect");
const refresh = document.querySelector("#refresh-preview");
const planButton = planForm?.querySelector("button[type=submit]");
const storageKey = "tender:" + location.pathname + location.search;

function readStored(suffix) {
  try {
    const key = storageKey + suffix;
    const value = sessionStorage.getItem(key);
    sessionStorage.removeItem(key);
    return value;
  } catch {
    return null;
  }
}

function saveStored(key, value) {
  try { sessionStorage.setItem(key, value); } catch { /* The operation has already completed. */ }
}

function feedback(message, error = false, focus = false) {
  if (!banner) return;
  banner.replaceChildren(document.createTextNode(message));
  banner.classList.toggle("error", error);
  banner.hidden = false;
  if (focus) banner.focus();
}

function selectedMoment() {
  return candidate.value && candidate.value + (offsetLabel.hidden ? "" : offset.value);
}

function showEffect(message, state) {
  planEffect.textContent = message;
  planEffect.className = "plan-effect " + state;
  candidate.setAttribute("aria-invalid", state === "invalid" ? "true" : "false");
}

function reloadWithDraft(form) {
  saveStored(storageKey + ":draft", JSON.stringify({
    action: form.action,
    fields: [...new FormData(form)].filter(([name]) =>
      ["candidate", "amount", "valid_through", "questions_deadline", "reason"].includes(name)),
    offset: offset?.value,
  }));
  location.reload();
}

function stale(form, message) {
  feedback(message, true);
  if (form === planForm) {
    refresh.hidden = false;
    planButton.disabled = true;
    showEffect("Требуется свежий расчёт.", "invalid");
  } else {
    const reload = document.createElement("button");
    reload.textContent = "Обновить карточку";
    reload.className = "button secondary";
    reload.type = "button";
    reload.addEventListener("click", () => reloadWithDraft(form));
    banner.append(" ", reload);
  }
  banner.focus();
}

let activePreview;
let lastCandidate;
async function calculate() {
  activePreview?.abort();
  const controller = new AbortController();
  activePreview = controller;
  const value = selectedMoment();
  lastCandidate = null;
  planButton.disabled = true;
  if (!value) {
    showEffect("Выберите дату для расчёта.", "");
    return;
  }
  showEffect("Рассчитываем последствия…", "");
  try {
    const url = new URL(planner.dataset.previewUrl, location.href);
    url.searchParams.set("candidate", value);
    url.searchParams.set("actor", planForm.elements.actor.value);
    const response = await fetch(url, { signal: controller.signal, headers: { Accept: "application/json" } });
    const data = await response.json();
    if (controller.signal.aborted) return;
    if (!response.ok) {
      offsetLabel.hidden = data.code !== "ambiguous" && offsetLabel.hidden;
      showEffect(data.error, "invalid");
      return;
    }
    if (String(data.conditions_version) !== planForm.elements.conditions_version.value ||
        String(data.work_version) !== planForm.elements.work_version.value) {
      stale(planForm, "Карточка изменилась в другой вкладке. Обновите расчёт и проверьте условия.");
      return;
    }
    refresh.hidden = true;
    if (data.current === data.candidate) {
      showEffect("Дата совпадает с текущей. Можно оставить план.", "");
      return;
    }
    const price = data.price ? " " + data.price.amount.replace(".", ",") + " " + data.price.currency + "." : "";
    const zone = data.candidate.match(/UTC[+-][0-9:]+$/)?.[0] ?? "";
    showEffect((zone ? zone + " · " : "") + data.effect.message + (data.effect.code === "review" ? price : ""),
      !data.effect.allowed ? "invalid" : data.effect.code);
    if (data.effect.allowed) {
      lastCandidate = value;
      planButton.disabled = false;
    }
  } catch (error) {
    if (error.name !== "AbortError") showEffect("Расчёт недоступен. Измените дату или обновите страницу.", "invalid");
  }
}

for (const form of document.querySelectorAll("form[data-action]")) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.dataset.busy) return;
    if (form === planForm && selectedMoment() !== lastCandidate) {
      await calculate();
      return;
    }
    const button = event.submitter || form.querySelector("button[type=submit]");
    const buttonText = button.innerHTML;
    const body = Object.fromEntries(new FormData(form));
    const csrf = body.csrfmiddlewaretoken;
    delete body.csrfmiddlewaretoken;
    if (form === planForm) body.candidate = lastCandidate;
    form.querySelectorAll("[aria-invalid=true]").forEach((input) => {
      input.removeAttribute("aria-invalid");
      if (input.getAttribute("aria-errormessage") === "response") input.removeAttribute("aria-errormessage");
    });
    let leaving = false;
    let staleForm = false;
    form.dataset.busy = "true";
    form.setAttribute("aria-busy", "true");
    button.disabled = true;
    button.textContent = "Подождите…";
    try {
      const response = await fetch(form.action, {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify(body),
      });
      const data = await response.json();
      if (!response.ok) {
        if (data.code === "stale") {
          staleForm = true;
          stale(form, data.error);
        } else {
          const field = data.field ? form.elements.namedItem(data.field) : null;
          feedback(data.error, true, !field);
          if (field) {
            field.setAttribute("aria-invalid", "true");
            field.setAttribute("aria-errormessage", "response");
            field.focus();
          }
        }
        return;
      }
      if (data.message) {
        const destination = new URL(data.url, location.href);
        saveStored("tender:" + destination.pathname + destination.search + ":message", data.message);
      }
      leaving = true;
      location.assign(data.url);
    } catch {
      feedback("Ответ не получен. Повторите действие с теми же данными.", true, true);
    } finally {
      if (!leaving) {
        delete form.dataset.busy;
        form.removeAttribute("aria-busy");
        button.disabled = staleForm;
        button.innerHTML = buttonText;
      }
    }
  });
}

const preserved = readStored(":draft");
if (preserved) {
  const draft = JSON.parse(preserved);
  const form = [...document.querySelectorAll("form[data-action]")].find((item) => item.action === draft.action
    && draft.fields.every(([name]) => item.elements.namedItem(name)));
  if (form) {
    for (const [name, value] of draft.fields) form.elements.namedItem(name).value = value;
    if (form === planForm && draft.offset) {
      offsetLabel.hidden = false;
      offset.value = draft.offset;
    }
    const details = form.closest("details");
    if (details) details.open = true;
  } else {
    feedback("Дата из черновика больше недоступна для согласования. Проверьте текущие условия.", true);
  }
}

const message = readStored(":message");
if (message) feedback(message, false, true);

if (planForm) {
  candidate.addEventListener("input", () => {
    offset.value = "";
    offsetLabel.hidden = true;
    calculate();
  });
  offset.addEventListener("change", calculate);
  refresh.addEventListener("click", () => reloadWithDraft(planForm));
  if (candidate.value) calculate();
}

for (const select of document.querySelectorAll("[data-role]")) {
  select.addEventListener("change", () => select.form.submit());
}

document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href='#task-price']");
  if (link) requestAnimationFrame(() => document.getElementById("task-price")?.focus({ preventScroll: true }));
});
