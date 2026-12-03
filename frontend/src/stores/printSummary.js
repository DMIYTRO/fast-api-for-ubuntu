// «В печать»: отказ по неполному комплекту и сводка «отправлено → в папке Print».
//
// Сервер отклоняет заказы неполного комплекта с code «kit_incomplete» (Sborka при печати
// главного заказа засчитывает весь комплект, а PDF недостающих заказов в Print не попадут,
// комплект 26297802, 30.11) и отдаёт print_summary — по ней оператор видит, что каждый
// отправленный заказ действительно лежит в PDF/Print.

import { orderIdentity } from "./orderIdentity.js";

// { kits: [{ main_id, size, present, missing_ids, unselected_ids }], orders, confirmFailed } или null.
export function kitIncompletePromptFor(items, selectedOrders, resultIdentity, confirmFailed = false) {
  const rejected = (items || []).filter((item) => item?.code === "kit_incomplete");
  if (!rejected.length) return null;
  const kits = new Map();
  const identities = new Set();
  for (const item of rejected) {
    identities.add(resultIdentity(item));
    const info = item.kit_incomplete || {};
    const mainId = String(info.main_id ?? "");
    if (!kits.has(mainId)) {
      const missing = (info.missing_ids || []).map(String);
      const unselected = (info.unselected_ids || []).map(String);
      const size = Number(info.size) || 0;
      const present = info.present == null ? Math.max(size - missing.length, 0) : Number(info.present);
      kits.set(mainId, { main_id: mainId, size, present, missing_ids: missing, unselected_ids: unselected });
    }
  }
  const orders = (selectedOrders || []).filter((order) => identities.has(orderIdentity(order)));
  if (!orders.length) return null;
  return { kits: [...kits.values()], orders, confirmFailed: Boolean(confirmFailed) };
}

// Текст и тон уведомления по сводке; null — сводки нет (старый сервер).
export function printSummaryView(summary) {
  if (!summary) return null;
  const missing = summary.missing || [];
  if (missing.length) {
    return {
      tone: "error",
      text: `ВНИМАНИЕ: отправлено ${summary.sent}, а в папке Print только ${summary.in_print}. Нет PDF заказов: ${missing.join(", ")}.`,
    };
  }
  const notSent = (summary.not_sent || []).filter((item) => item.code !== "kit_incomplete");
  const parts = [`В печать отправлено ${summary.sent} из ${summary.requested}, в папке Print — ${summary.in_print}`];
  if ((summary.already_sent || []).length) parts.push(`уже были отправлены раньше: ${summary.already_sent.length}`);
  if (notSent.length) {
    const first = notSent[0];
    parts.push(`не отправлено ${notSent.length}: ${first.order_id}${first.message ? ` — ${first.message}` : ""}`);
  }
  return { tone: notSent.length ? "error" : "ok", text: parts.join("; ") + "." };
}
