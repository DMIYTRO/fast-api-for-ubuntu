// Чистая логика головной карточки комплекта (KitCard.vue, stores/kits.js).
import { orderIssueGroups } from "./issueGroups.js";

export const KIT_PAGE_SIZE = 20;
export const KIT_FILTERS = [
  ["all", "Все"],
  ["error", "Ошибки"],
  ["warning", "Предупреждения"],
  ["unreviewed", "Не просмотрены"],
];
const ERROR_STATUSES = ["error", "failed", "technical_error"];
const PROCESSING_STATUSES = ["detected", "processing", "pitstop_checking"];

export const isErrorStatus = (status) => ERROR_STATUSES.includes(status);
export const isProcessingStatus = (status) => PROCESSING_STATUSES.includes(status || "detected");

/** Заказ (DTO или лёгкий member) попадает под фильтр таблицы комплекта. */
export function matchesKitFilter(order, filter, reviewed) {
  const status = order?.status || "detected";
  if (filter === "error") return isErrorStatus(status);
  if (filter === "warning") return status === "warning";
  if (filter === "unreviewed") return !reviewed;
  return true;
}

/** Число заказов комплекта под фильтром по сводке (counts / active / reviewed). */
export function kitFilterCount(summary, filter) {
  const counts = summary?.counts || {};
  if (filter === "error") return ERROR_STATUSES.reduce((sum, key) => sum + (Number(counts[key]) || 0), 0);
  if (filter === "warning") return Number(counts.warning) || 0;
  if (filter === "unreviewed") return Math.max(0, (Number(summary?.active) || 0) - (Number(summary?.reviewed) || 0));
  return Number(summary?.active) || 0;
}

/** Карточка комплекта видна под общим фильтром, если хоть один активный заказ ему соответствует. */
export function kitMatchesStatusFilter(summary, filter) {
  const counts = summary?.counts || {};
  const count = (...keys) => keys.reduce((sum, key) => sum + (Number(counts[key]) || 0), 0);
  if (!filter || filter === "all") return (Number(summary?.active) || 0) > 0;
  if (filter === "passed") return count("passed", "completed") > 0;
  if (filter === "warning") return count("warning") > 0;
  if (filter === "error") return count(...ERROR_STATUSES) > 0;
  return count(filter) > 0;
}

/**
 * Поиск по номеру главного заказа, клиенту или номеру любого заказа комплекта.
 * memberIds — номера заказов комплекта, известные фронтенду (GET …/kits, загруженные members).
 */
export function kitMatchesSearch(summary, query, memberIds = []) {
  const value = String(query || "").trim().toLowerCase();
  if (!value) return true;
  const haystack = [summary?.main_id, summary?.customer_id, ...memberIds].filter((item) => item != null).map((item) => String(item).toLowerCase());
  return haystack.some((item) => item.includes(value));
}

const STATUS_LABELS = {
  error: "Есть ошибки", failed: "Есть ошибки", technical_error: "Сбой проверки",
  waiting_confirmation: "Нужно решение", warning: "Есть предупреждения",
  processing: "Проверяется", detected: "Проверяется", pitstop_checking: "PitStop проверяет",
  passed: "Без ошибок", completed: "Без ошибок",
};
export const kitStatusLabel = (status) => STATUS_LABELS[status] || status || "—";

/** Главное замечание строки и число остальных (ошибки, затем предупреждения). */
export function mainIssue(order) {
  if (!order) return { text: "", severity: "", more: 0 };
  if (isProcessingStatus(order.status)) return { text: "Проверяется…", severity: "pending", more: 0 };
  const groups = orderIssueGroups(order).filter((group) => group.severity === "error" || group.severity === "warning");
  if (!groups.length) {
    if (isErrorStatus(order.status)) return { text: "Ошибка проверки", severity: "error", more: 0 };
    if (order.status === "warning") return { text: "Требует внимания", severity: "warning", more: 0 };
    if (order.status === "waiting_confirmation") return { text: "Нужно решение по коррекции", severity: "warning", more: 0 };
    return { text: "Без замечаний", severity: "ok", more: 0 };
  }
  return { text: groups[0].message, severity: groups[0].severity, more: groups.length - 1 };
}

/** Все замечания заказа (ошибки и предупреждения) для раскрытой строки. */
export const orderIssues = (order) => orderIssueGroups(order || {}).filter((group) => group.severity === "error" || group.severity === "warning");

const withQuery = (url, key, value) => {
  const [path, query = ""] = String(url).split("?");
  const params = new URLSearchParams(query);
  params.set(key, value);
  return `${path}?${params.toString()}`;
};
const thumbnailOf = (file) => {
  if (!file) return "";
  if (file.thumbnail_url) return file.thumbnail_url;
  if (file.preview_url) return withQuery(file.preview_url, "size", "thumbnail");
  return "";
};
const sideOf = (file) => String(file?.side || file?.parsed?.side || "").toLowerCase();

/**
 * Миниатюры лица и оборота строки (как в PreviewViewer): двухстраничный PDF — страницы 1 и 2;
 * у двустороннего заказа без одной стороны — { missing: true } на её месте.
 */
export function orderThumbnails(order) {
  const files = order?.files || [];
  const duplexPdf = files.find((file) => Number(file.page_count) === 2 && Array.isArray(file.preview_paths) && file.preview_paths.length >= 2);
  if (duplexPdf) {
    const url = thumbnailOf(duplexPdf);
    return [
      { side: "face", url: url ? withQuery(url, "page", 1) : "" },
      { side: "back", url: url ? withQuery(url, "page", 2) : "" },
    ];
  }
  const face = files.find((file) => sideOf(file) === "face");
  const back = files.find((file) => sideOf(file) === "back");
  const duplex = files.some((file) => Number(file.parsed?.back_colors) > 0);
  if (!face && !back) return [{ side: "face", url: thumbnailOf(files[0]) }];
  return [
    face ? { side: "face", url: thumbnailOf(face) } : { side: "face", url: "", missing: true },
    ...(back ? [{ side: "back", url: thumbnailOf(back) }] : duplex ? [{ side: "back", url: "", missing: true }] : []),
  ];
}

/** Короткое имя строки: имя файла лица без расширения. */
export function orderLabel(order) {
  const files = order?.files || [];
  const face = files.find((file) => sideOf(file) === "face") || files[0];
  const name = face?.filename || face?.name || "";
  return String(name).replace(/\.[^.]+$/, "");
}

/**
 * Следующий непросмотренный заказ после `currentId` в списке members (порядок сервера),
 * с учётом фильтра; `isReviewed(member)` — текущее состояние просмотра.
 */
export function nextUnreviewed(members, currentId, filter, isReviewed) {
  const list = members || [];
  const index = list.findIndex((member) => String(member.aggregate_id) === String(currentId));
  // После текущего, затем с начала списка (пропущенные выше).
  const ordered = index >= 0 ? [...list.slice(index + 1), ...list.slice(0, index)] : list;
  return ordered.find((member) => !isReviewed(member) && !isProcessingStatus(member.status) && matchesKitFilter(member, filter, isReviewed(member))) || null;
}

/** Страница (с 1) заказа в отфильтрованном списке members. */
export function pageOfMember(members, id, filter, isReviewed, pageSize = KIT_PAGE_SIZE) {
  const filtered = (members || []).filter((member) => matchesKitFilter(member, filter, isReviewed(member)));
  const index = filtered.findIndex((member) => String(member.aggregate_id) === String(id));
  return index < 0 ? null : Math.floor(index / pageSize) + 1;
}

export const plural = (count, one, few, many) => {
  const rem10 = count % 10;
  const rem100 = count % 100;
  if (rem10 === 1 && rem100 !== 11) return one;
  if (rem10 >= 2 && rem10 <= 4 && (rem100 < 12 || rem100 > 14)) return few;
  return many;
};
