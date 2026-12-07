import { reactive, toRaw } from "vue";

// Черновики причин возврата по заказу (ключ — orderIdentity). Живут вне карточки,
// чтобы перемонтирование (страница, фильтр) не теряло выбор и не возвращало
// снятые оператором предложения.
// Предложения проверки отмечаются автоматически только у заказов, которые
// возвращают: красных и жёлтых.
export const PRESELECT_STATUSES = ["error", "warning"];

export const CONFIDENCE_LABELS = { high: "точно", medium: "возможно", low: "на усмотрение" };

// Заказ комплекта, через который возврат уходит в Sborka (обычно главный), несёт
// `kit_return_suggestions` — подсказки всех активных заказов комплекта (сводка
// GET …/kit-groups): Sborka получит один комментарий на весь комплект.
const isKitReturnHead = (order) => Array.isArray(order?.kit_return_suggestions);

export const returnSuggestions = (order) =>
  (isKitReturnHead(order) ? order.kit_return_suggestions : Array.isArray(order?.return_suggestions) ? order.return_suggestions : [])
    .filter((item) => item && typeof item.text === "string" && item.text.trim());

export const preselectedReasons = (order) => {
  // У подсказок комплекта preselect уже учитывает статусы его заказов (сервер), а
  // главный заказ сам может быть зелёным.
  if (!isKitReturnHead(order) && !PRESELECT_STATUSES.includes(order?.status)) return [];
  return [...new Set(returnSuggestions(order).filter((item) => item.preselect === true).map((item) => item.text))];
};

/**
 * Строки комментария клиенту в том виде, в котором они уйдут: каждая с исходной
 * причиной (`source`) и признаком своего комментария (`custom`). Одна причина —
 * без номера, несколько — нумерованный список.
 */
export function returnCommentLines(selected, custom = "") {
  const customText = String(custom || "").trim();
  const parts = [
    ...(selected || []).filter(Boolean).map((source) => ({ source, custom: false })),
    ...(customText ? [{ source: customText, custom: true }] : []),
  ];
  return parts.map((part, index) => {
    const body = part.source.replace(/[.;\s]+$/, "");
    const text = parts.length === 1
      ? `${body}.`
      : `${index + 1}) ${body}${index === parts.length - 1 ? "." : ";"}`;
    return { ...part, text };
  });
}

export function buildReturnComment(selected, custom = "") {
  return returnCommentLines(selected, custom).map((line) => line.text).join("\n");
}

const newDraft = () => reactive({ selected: [], custom: "", touched: false, seededKey: "", reviewed: false });
const drafts = reactive({});

/** Черновик заказа; создаётся при первом обращении без лишних реактивных триггеров. */
export function returnDraft(id) {
  if (!id) return newDraft();
  const raw = toRaw(drafts);
  if (!raw[id]) raw[id] = newDraft();
  return raw[id];
}

export const peekReturnDraft = (id) => (id ? toRaw(drafts)[id] : undefined);

export function clearReturnDraft(id) {
  if (id) delete drafts[id];
}

export function clearReturnDrafts() {
  Object.keys(toRaw(drafts)).forEach((id) => delete drafts[id]);
}

/**
 * Комментарий по умолчанию для заказа, карточка которого не смонтирована
 * (другая страница): предложения проверки, если оператор не менял выбор.
 */
export function defaultReturnComment(order, id) {
  const draft = peekReturnDraft(id);
  if (draft?.touched) return "";
  return buildReturnComment(preselectedReasons(order));
}

const NUMBERED_LINE = /^\d+\)\s*/;

/**
 * Комментарий, который уйдёт в Sborka при массовом возврате: свои причины заказа
 * (из его карточки) плюс общие причины и общий комментарий диалога возврата.
 * Если комментарий заказа — одна строка или нумерованный список, общие причины
 * продолжают ту же нумерацию; свободный многострочный текст остаётся как есть.
 */
export function combineReturnComment(orderComment, selected = [], custom = "") {
  const own = String(orderComment || "").trim();
  const common = buildReturnComment(selected, custom);
  if (!own) return common;
  if (!common) return own;
  const lines = own.split("\n").map((line) => line.trim()).filter(Boolean);
  const listLike = lines.length === 1 || lines.every((line) => NUMBERED_LINE.test(line));
  if (!listLike) return `${own}\n${common}`;
  const items = lines.map((line) => line.replace(NUMBERED_LINE, ""));
  return buildReturnComment([...items, ...(selected || [])], custom);
}
