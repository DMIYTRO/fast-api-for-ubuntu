// «Получить заказ»: перенос файлов заказов из сетевых папок во входную папку (services/order_fetch.py).
import { request } from "./api.js";

export const orderFetchApi = {
  start: () => request("/api/order-fetch", { method: "POST" }),
  status: () => request("/api/order-fetch"),
  // Таймер «Получить заказ» (services/auto_fetch.py): состояние и включение/выключение.
  autoStatus: () => request("/api/order-fetch/auto"),
  autoSwitch: (enabled, options) =>
    request("/api/order-fetch/auto", { method: "PUT", body: JSON.stringify(enabled ? { enabled, options } : { enabled }) }),
  autoInterval: (seconds) =>
    request("/api/order-fetch/auto/interval", { method: "PUT", body: JSON.stringify({ interval_seconds: seconds }) }),
};


export const FETCH_RUNNING_STATES = ["scanning", "copying"];
export const isFetchRunning = (snapshot) => FETCH_RUNNING_STATES.includes(snapshot?.state);
// Задача закончилась сразу: сетевая папка (источник или назначение) не ответила.
export const SOURCE_UNAVAILABLE_STATE = "source_unavailable";
export const FETCH_FINISHED_STATES = ["done", "failed", "cancelled", SOURCE_UNAVAILABLE_STATE];
export const SOURCE_UNAVAILABLE_FALLBACK = "Сетевая папка недоступна: нет ответа от сервера. Проверьте, что сервер включён и в сети; заказы не получены.";

// Текст красного баннера: сейчас недоступно (кэш пробы на сервере) или так закончилась последняя задача.
export function sourceUnavailableMessage(...snapshots) {
  for (const snapshot of snapshots) {
    if (snapshot?.source_message) return snapshot.source_message;
  }
  for (const snapshot of snapshots) {
    if (snapshot?.state === SOURCE_UNAVAILABLE_STATE) return snapshot.message || SOURCE_UNAVAILABLE_FALLBACK;
  }
  return "";
}

const MB = 1024 * 1024;
const count = (value) => {
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? number : 0;
};
// 0,4 МБ · 12,5 МБ · 345 МБ — одна дробная цифра до сотни, дальше целые.
export function formatMb(bytes) {
  const value = count(bytes) / MB;
  return (value >= 100 ? value.toFixed(0) : value.toFixed(1)).replace(".", ",");
}

export function fetchProgressLabel(snapshot) {
  if (!snapshot || snapshot.state === "scanning") return "Поиск файлов в сетевых папках…";
  const done = count(snapshot.done_files);
  const total = count(snapshot.total_files);
  const speed = formatMb(snapshot.bytes_per_second);
  return `Копирование: ${done} из ${total} файлов · ${formatMb(snapshot.done_bytes)} из ${formatMb(snapshot.total_bytes)} МБ · ${speed} МБ/с`;
}

const SKIP_LABELS = {
  zero_size: "пустые",
  still_writing: "ещё записываются",
  subfolder: "подпапки",
  already_present: "уже в рабочей папке",
  source_vanished: "исчезли из источника",
};
// Неизвестный код пропуска группируется по reason, поэтому новый код бэкенда не теряется.

// 0,4 с · 12 с · 2 мин 5 с
export function formatDuration(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "";
  if (value < 10) return `${value.toFixed(1).replace(".", ",")} с`;
  const total = Math.round(value);
  if (total < 60) return `${total} с`;
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  return rest ? `${minutes} мин ${rest} с` : `${minutes} мин`;
}
const items = (value) => (Array.isArray(value) ? value : []);
const line = (item) => `${item?.name || item?.source || "файл"} — ${item?.reason || item?.code || "причина не указана"}`;

// Сводка завершённой задачи для оператора: счётчики, пропуски по причинам, ошибки списком.
export function summarizeFetch(snapshot) {
  const result = snapshot?.result || {};
  const moved = items(result.moved);
  const copied = items(result.copied);
  const diverted = items(result.diverted);
  const skipped = items(result.skipped);
  const failed = items(result.failed);
  // severity "warning" (например, папки-источника нет на сервере) — неброское предупреждение,
  // "error" (не смонтировано, нет доступа) — сбой; без severity считаем ошибкой.
  // Одна и та же причина у нескольких папок (например, «не смонтировано» у всех четырёх
  // источников одной шары) показывается одной строкой.
  const seenIssues = new Set();
  const sourceIssues = items(result.source_errors)
    .map((error) => ({
      text: error?.message || (error?.source ? `Ошибка папки ${error.source}` : "Ошибка папки-источника"),
      source: error?.source || "",
      code: error?.code || "",
      severity: error?.severity === "warning" ? "warning" : "error",
    }))
    .filter((issue) => {
      const key = `${issue.severity}\u0000${issue.text}`;
      if (seenIssues.has(key)) return false;
      seenIssues.add(key);
      return true;
    });
  const sourceErrors = sourceIssues.filter((issue) => issue.severity === "error");
  const sourceWarnings = sourceIssues.filter((issue) => issue.severity === "warning");

  const skipCounts = new Map();
  for (const item of skipped) {
    const label = SKIP_LABELS[item?.code] || item?.reason || "прочее";
    skipCounts.set(label, (skipCounts.get(label) || 0) + 1);
  }
  const skipBreakdown = [...skipCounts].map(([label, number]) => `${label} ${number}`).join(", ");

  // Скопирован, но исходник не удалён (delete_failed) — копия на месте, причину стоит показать.
  const copiedWithIssue = copied.filter((item) => item?.reason);
  const divertedWithReason = diverted.filter((item) => item?.reason);
  const parts = [`Перенесено ${moved.length}`];
  if (copied.length) parts.push(`скопировано без удаления исходника ${copied.length}`);
  if (diverted.length) parts.push(`Перенесено в Other ${diverted.length}`);
  parts.push(skipped.length ? `пропущено ${skipped.length} (${skipBreakdown})` : "пропущено 0");
  parts.push(`ошибки ${failed.length}`);
  // Время и средняя скорость — только если что-то действительно передано.
  const duration = formatDuration(result.duration_seconds);
  if ((moved.length || copied.length) && duration) {
    parts.push(`за ${duration}`);
    if (result.bytes_per_second != null) parts.push(`${formatMb(result.bytes_per_second)} МБ/с`);
  }

  const unavailable = snapshot?.state === SOURCE_UNAVAILABLE_STATE;
  const failedState = snapshot?.state === "failed" || unavailable;
  const cancelled = snapshot?.state === "cancelled";
  const empty = !moved.length && !copied.length && !diverted.length && !skipped.length && !failed.length;
  let headline = parts.join(" · ");
  if (unavailable) {
    headline = "Заказы не получены: сетевая папка недоступна";
  } else if (failedState) {
    const reason = snapshot?.error || snapshot?.message || result.error || "";
    headline = `Получение заказов завершилось с ошибкой${reason ? `: ${reason}` : ""}`;
  } else if (cancelled) {
    headline = `Получение прервано · ${headline}`;
  } else if (empty && !sourceErrors.length) {
    headline = "Новых файлов нет";
  }

  return {
    headline,
    unavailable,
    ok: !failedState && !cancelled && !failed.length && !sourceErrors.length && !copiedWithIssue.length,
    moved: moved.length,
    copied: copied.length,
    diverted: diverted.length,
    divertedReasons: divertedWithReason.map(line),
    skipped: skipped.length,
    failed: failed.length,
    problems: [...failed.map(line), ...copiedWithIssue.map(line)],
    sourceErrors,
    sourceWarnings,
  };
}

// m:ss до следующего срабатывания таймера.
export function formatCountdown(seconds) {
  const total = Math.max(0, Math.ceil(Number(seconds) || 0));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

const plural = (n, one, few, many) => {
  const mod10 = n % 10, mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
};

// Почему таймер стоит на нуле: без причины «0:00» выглядело как «не сработал».
export function autoFetchBlockerText(snapshot) {
  if (snapshot?.state === "fetching") return "получение…";
  if (snapshot?.state === "starting_check") return "запуск проверки…";
  if (snapshot?.state !== "blocked") return "";
  switch (snapshot.blocker) {
    case "run": return "ждёт: проверка не закрыта";
    case "files": {
      const n = Number(snapshot.pending_files) || 0;
      return n ? `ждёт: в папке ${n} ${plural(n, "файл", "файла", "файлов")}` : "ждёт: в папке файлы";
    }
    case "manual_fetch": return "ждёт: идёт получение";
    case "folder_unreadable": return "папка недоступна";
    case "source_unavailable": return "сетевая папка недоступна";
    default: return "ждёт";
  }
}

// Подпись таймера: отсчёт в паузе между пустыми попытками, иначе — 0:00 и причина ожидания.
export function autoFetchLabel(snapshot, secondsLeft = snapshot?.next_due_in) {
  if (!snapshot?.enabled && !["fetching", "starting_check"].includes(snapshot?.state)) return "";
  if (snapshot.state === "waiting_interval") return formatCountdown(secondsLeft);
  const reason = autoFetchBlockerText(snapshot);
  return reason ? `0:00 · ${reason}` : formatCountdown(0);
}
