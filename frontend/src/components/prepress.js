// Допечатные проверки callas на карточке заказа (order.prepress, order.color_conversion).
// Данные считает бэкенд (services/callas/prepress.py); здесь только отображение.

import { visibleIssueGroups } from "./pitstopBaseline.js";

export const FIX_BUTTONS = {
  fonts_to_outlines: {
    label: "Перевести шрифты в кривые",
    title: "Callas: Fixup «Convert fonts to outlines». Встроенные шрифты станут контурами; исходный PDF сохраняется, результат нужно принять или отклонить. После кривых текст нельзя скопировать или найти поиском. Невстроенные шрифты (Helvetica, Courier) профиль не переводит.",
  },
  black_to_rich: {
    label: "Перевести плашку в составной чёрный",
    title: "Callas: Fixup «Map colors» K100 → C60 M40 Y40 K100. Профиль меняет ВСЕ объекты с чистым K100, не только плашку: мелкий текст и штрихкоды рискуют потерять резкость (совмещение красок). Проверьте наложение перед принятием.",
  },
  remove_clipping: {
    label: "Удалить обтравку",
    title: "Callas: Fixup «RemoveClipPathes» удалит все обтравки, в том числе служебную обтравку по странице (замечание «Clipping objects found» создаёт Enfocus PitStop, ActionID 2079). Снятие масок может проявить скрытое содержимое: сравните «до» и «после».",
  },
  downsample_images: {
    label: "Уменьшить разрешение до 300 ppi",
    title: "Callas: Fixup «Downsample image resolution to specified value»: уменьшит до 300 ppi все изображения выше 300 ppi; штриховые 1-бит проверьте по превью. Исходный PDF сохраняется, результат нужно принять или отклонить.",
  },
  reduce_tac: {
    label: "Снизить покрытие до 300%",
    title: "Callas: Fixup «TAC 300 - CMYK and ICC CMYK - preserve spots» (DeviceLink ISO Coated v2 TAC 300) пересчитает объекты CMYK и ICC-CMYK так, чтобы сумма красок не превышала 300% (замечание «Total ink coverage» создаёт Enfocus PitStop, ActionID 1153). Плашечные цвета и RGB не меняются. Пересчитываются ВСЕ CMYK-цвета: тёмные и насыщенные места, составной чёрный и тёмные фото немного изменятся. Исходный PDF сохраняется, сравните «до» и «после» перед принятием.",
  },
};

export const CLIPPING_CODE = "action:2079";
// «Total ink coverage of an object is more than 310%» (Enfocus PitStop).
export const INK_COVERAGE_CODE = "action:1153";
// «Low resolution image» (Enfocus PitStop, ниже 275 ppi): подсвечивает кнопку «Показать разрешение».
export const LOW_RESOLUTION_CODE = "action:1150";

const ok = (block) => block && block.status === "ok";

// Значок «Поля Callas»: исходный файл заказа заменён принятым исправлением Callas
// (file.callas_source_fix.status === "accepted"). Это пометка, а не предупреждение.
export function callasSourceFixTitle(order) {
  const files = order?.files || order?.file_results || [];
  const parts = files
    .filter((file) => file?.callas_source_fix?.status === "accepted")
    .map((file) => {
      const fix = file.callas_source_fix;
      const name = file.name || file.filename || String(file.path || "").split("/").pop() || "файл";
      if (fix.plan === "size_correction") {
        return `${name}: ${fix.bleed_only ? "Callas дорисовал поля вылета, макет не изменён" : "размер исправлен Callas, макет изменён"}`;
      }
      return `${name}: исправлено Callas («${fix.plan_title || fix.plan || "исправление"}»)`;
    });
  return parts.join("; ");
}

const SIZE_FIX_LABELS = {
  bleed: "Поля Callas",
  reveal: "Поля открыты",
  stretch: "Растянуто",
  shrink: "Уменьшено",
  fill: "Подогнано",
  // Файл с меткой (SRA3)/(SRA3P)/(BAN) в имени: без масштабирования — белые поля или обрезка.
  canvas: "Поля/обрезка",
  callas: "Исправлено Callas",
};
const SIZE_FIX_MIXED_LABEL = "Размер скорректирован";

function fileName(file) {
  return file.name || file.filename || String(file.path || "").split("/").pop() || "файл";
}

function formatMm(value) {
  const number = Number(value);
  return Number.isFinite(number) ? String(Math.round(number * 100) / 100) : "?";
}

function formatSize(size) {
  return Array.isArray(size) && size.length >= 2 ? `${formatMm(size[0])}×${formatMm(size[1])}` : "";
}

function fileSizeFixPart(file) {
  const fix = file.size_fix;
  const callas = file.callas_source_fix?.status === "accepted"
    ? callasSourceFixTitle({ files: [file] }).replace(`${fileName(file)}: `, "")
    : "";
  if (!fix?.method) return callas ? `${fileName(file)}: ${callas}` : "";
  const sizes = [formatSize(fix.from_mm), formatSize(fix.to_mm)].filter(Boolean);
  const detail = fix.detail || SIZE_FIX_LABELS[fix.method] || "размер скорректирован";
  const range = sizes.length === 2 ? `, ${sizes[0]}→${sizes[1]} мм` : "";
  const mode = fix.auto === false ? "подтверждено" : "автоматически";
  return `${fileName(file)}: ${detail}${range} (${mode})${callas ? `; ${callas}` : ""}`;
}

// Единственный значок размера на заказ: объединяет file.size_fix (лестница коррекции размера)
// и принятое исправление Callas (callas_source_fix). Принятое вручную исправление без size_fix
// по-прежнему даёт «Поля Callas». Возвращает { label, title } или null.
export function sizeFixBadge(order) {
  const files = order?.files || order?.file_results || [];
  const methods = new Set();
  const parts = [];
  for (const file of files) {
    if (!file) continue;
    const accepted = file.callas_source_fix?.status === "accepted" ? file.callas_source_fix : null;
    // Принятое исправление другого плана (не размера) — просто «Callas».
    const method = file.size_fix?.method
      || (accepted ? (accepted.plan === "size_correction" ? "bleed" : "callas") : null);
    if (!method) continue;
    methods.add(method);
    const part = fileSizeFixPart(file);
    if (part) parts.push(part);
  }
  if (!methods.size) return null;
  const label = methods.size === 1 ? (SIZE_FIX_LABELS[[...methods][0]] || SIZE_FIX_MIXED_LABEL) : SIZE_FIX_MIXED_LABEL;
  return { label, title: parts.join("; ") };
}

// Значок «DPI ↓»: высокое разрешение растра автоматически уменьшено при сборке PDF.
// Это не замечание (заказ остаётся зелёным, 26297631), поэтому видно только значком,
// в параметрах файла («Уменьшено с N DPI») и в журнале (auto:dpi_downsample).
export function dpiDownsampleBadge(order) {
  const files = (order?.files || order?.file_results || []).filter((file) => Number(file?.downsampled_from_dpi) > 0);
  if (!files.length) return null;
  const parts = files.map((file) => {
    const action = (file.processing_actions || []).find((item) => item?.kind === "dpi_downsample");
    const target = Number(action?.target_dpi) > 0 ? Math.round(Number(action.target_dpi)) : null;
    return `${fileName(file)}: ${Math.round(Number(file.downsampled_from_dpi))} → ${target ?? "?"} DPI`;
  });
  const targets = new Set(files.map((file) => (file.processing_actions || []).find((item) => item?.kind === "dpi_downsample")?.target_dpi).filter(Boolean).map((value) => Math.round(Number(value))));
  const label = targets.size === 1 ? `DPI ↓${[...targets][0]}` : "DPI ↓";
  return { label, title: `Высокое разрешение уменьшено автоматически при сборке PDF — ${parts.join("; ")}` };
}

// CMYK-растр: ICC-тег снимается при сборке PDF (IMAGE_MAGIC_STRIP_ICC_CMYK), это пишется в
// processing_actions файла (kind "strip_icc") и в журнал (auto:strip_icc), а не в color_conversion.
function rasterIccOff(order) {
  const files = (order?.files || order?.file_results || []).filter((file) => (file?.processing_actions || []).some((item) => item?.kind === "strip_icc"));
  if (!files.length) return null;
  return `ICC-профиль растра CMYK снят при сборке PDF без пересчёта значений: ${files.map(fileName).join("; ")}. Проверьте цвета по превью.`;
}

// Значок «ICC off»: бэкенд ставит icc_removed только если ICC/выходной профиль был и из результата
// исчез. Неудавшаяся конвертация оставляет PDF как был, поэтому для неё значка нет.
export function iccOff(order) {
  const info = order?.color_conversion;
  if (!info || info.status === "failed" || info.icc_removed !== true) return rasterIccOff(order);
  const iccPages = info.icc_pages || [];
  const remaining = new Set(info.icc_remaining_pages || []);
  const removedPages = iccPages.filter((page) => !remaining.has(page)).join(", ");
  const parts = [];
  if (removedPages || !info.output_intent_removed) {
    parts.push(`ICC-профиль снят, цвет переведён в DeviceCMYK${removedPages ? ` (стр. ${removedPages})` : ""}`);
  }
  if (info.output_intent_removed) parts.push("выходной профиль (OutputIntent) удалён");
  if (remaining.size) parts.push(`ICC остался на стр. ${[...remaining].join(", ")}`);
  return `${parts.join("; ")}. Исходный ICC/Lab больше не действует: проверьте цвета по превью.`;
}

// Политика проверки заказа (order.check_policy: { key, label, reason }); у старых запусков её нет.
export function checkPolicyBadge(order) {
  const policy = order?.check_policy;
  if (!policy || typeof policy !== "object" || !policy.label) return null;
  const basic = policy.key === "basic";
  const title = basic
    ? "Файлы из папки Input: замечания PitStop вроде прозрачности и обтравки записаны как информация и не влияют на статус"
    : "Полная проверка: все замечания PitStop влияют на статус";
  return { key: basic ? "basic" : "full", label: policy.label, title };
}

// Автоматическая коррекция цвета (order.color_conversion): модель RGB → CMYK и/или снятие ICC.
// reason отсутствует у старых записей: это RGB. Возвращает строки допечатных замечаний.
export function colorConversionNotes(order) {
  const info = order?.color_conversion;
  if (!info || typeof info !== "object") return [];
  const iccReason = info.reason === "icc";
  const pages = (info.pages || []).join(", ");
  const where = pages ? ` (стр. ${pages})` : "";
  if (info.status === "converted") {
    if (iccReason) {
      return [{ key: "color_icc", level: "info", text: `Цветовой профиль: ICC снят (CMYK без пересчёта)${where}` }];
    }
    const notes = [{ key: "color_rgb", level: "info", text: `Цветовая модель: RGB → CMYK скорректирована${where}` }];
    if (info.icc_removed === true) notes.push({ key: "color_icc", level: "info", text: "Цветовой профиль: ICC снят" });
    return notes;
  }
  if (info.status === "failed") {
    const reason = info.error ? `: ${info.error}` : "";
    return [iccReason
      ? { key: "color_icc_failed", level: "warning", text: `Не удалось снять ICC-профиль${reason}` }
      : { key: "color_rgb_failed", level: "warning", text: `Не удалось перевести RGB в CMYK${reason}` }];
  }
  if (info.status === "skipped" && info.skip_message) {
    return [{ key: "color_skipped", level: "info", text: `Цветовой профиль: ${info.skip_message}` }];
  }
  return [];
}

export function fontsInfo(order) {
  const block = order?.prepress?.fonts;
  if (!ok(block)) return null;
  return {
    count: block.count || 0,
    fonts: block.fonts || [],
    notEmbedded: block.not_embedded || 0,
    converted: Boolean(block.converted) && !block.count,
  };
}

export function fontLabel(font) {
  const flags = [font.type];
  if (font.embedded === false) flags.push("не встроен");
  else if (font.embedded === true) flags.push("встроен");
  if (font.invisible_only) flags.push("невидимый");
  return `${font.name} (${flags.join(", ")})`;
}

function visibleGroup(order, code, plan) {
  const groups = visibleIssueGroups(Array.isArray(order?.issue_groups) ? order.issue_groups : [], order?.pitstop);
  return groups.find((group) => group.code === code || (plan && group.fix_plan === plan)) || null;
}

export function clippingGroup(order) {
  return visibleGroup(order, CLIPPING_CODE, "remove_clipping");
}

// Группа PitStop о суммарном покрытии; скрытые сравнением с исходником находки не считаются.
export function inkCoverageGroup(order) {
  return visibleGroup(order, INK_COVERAGE_CODE, "reduce_tac");
}

// Группа PitStop о низком разрешении; находки, скрытые сравнением с исходником, не считаются.
export function lowResolutionGroup(order) {
  return visibleGroup(order, LOW_RESOLUTION_CODE);
}

// Справочные строки (уровень info: понижённая обтравка, «RGB → CMYK скорректирована», «ICC снят»…)
// в карточке пока не показываются: серый блок «Допечатная обработка» дублирует отчёт PitStop,
// а исправления цвета видны по значкам RGB→CMYK / ICC off. Вернуть — showInfoNotes: true.
export const prepressDisplay = { showInfoNotes: false };

// Строки блока допечатных замечаний в карточке: без справочных, пока они скрыты.
// Справка с pinned: true (overprint только на технических красках) видна всегда:
// она не повторяет отчёт PitStop и объясняет, почему overprint не сделал заказ красным.
export function visiblePrepressNotices(order) {
  const notices = prepressNotices(order);
  return prepressDisplay.showInfoNotes ? notices : notices.filter((note) => note.level !== "info" || note.pinned);
}

// Коды групп overprint (services/overprint.py): в карточке они показываются строкой
// допечатного блока, а не повтором в «Ошибки» / «Предупреждения».
export const OVERPRINT_CODE = "prepress:overprint";
export const isOverprintGroup = (group) => String(group?.code || "").startsWith(OVERPRINT_CODE);

// Overprint итогового PDF (order.prepress.overprint). Не только технические краски — предупреждение
// (заказ жёлтый в любой политике), только технические — справка, сбой проверки — предупреждение. Чёрный 100 % — предупреждение
// без влияния на статус.
export function overprintNotices(order) {
  const block = order?.prepress?.overprint;
  if (!block || typeof block !== "object") return [];
  if (block.status === "failed") {
    return [{ key: "overprint_failed", level: "warning", text: `Проверка overprint не выполнена: ${block.error || "неизвестная ошибка"}` }];
  }
  if (!ok(block)) return [];
  const notices = [];
  if (block.blocking_count > 0 && block.message) notices.push({ key: "overprint", level: "warning", text: block.message });
  if (block.black_count > 0 && block.black_message) {
    notices.push({ key: "overprint_black", level: "warning", text: block.black_message });
  }
  if (block.technical_count > 0 && block.technical_message) {
    notices.push({ key: "overprint_technical", level: "info", text: block.technical_message, pinned: true });
  }
  return notices;
}

// Сгруппированные допечатные замечания (по одному на тип) и доступные исправления.
export function prepressNotices(order) {
  const prepress = order?.prepress || {};
  const notices = [...overprintNotices(order)];
  const ppi = prepress.high_ppi;
  if (ok(ppi) && ppi.message) notices.push({ key: "high_ppi", level: "warning", text: ppi.message });
  if (ok(ppi) && ppi.one_bit_message) notices.push({ key: "one_bit_ppi", level: "info", text: ppi.one_bit_message });
  const black = prepress.black_solid;
  if (ok(black) && black.message) {
    const key = black.detected ? "black_solid" : black.fix_available ? "black_solid_minor" : "black_manual";
    notices.push({ key, level: black.detected ? "warning" : "info", text: black.message });
  }
  const clip = clippingGroup(order);
  if (clip) {
    // Понижено политикой облегчённой проверки: информация, статус заказа не меняется.
    const demoted = clip.policy_demoted === true;
    notices.push({
      key: "clipping",
      level: demoted ? "info" : "warning",
      text: `${clip.message}. Источник: Enfocus PitStop.${demoted ? " Не влияет на статус (облегчённая проверка)." : ""} Снятие обтравки может проявить скрытое содержимое.`,
    });
  }
  notices.push(...colorConversionNotes(order));
  const fonts = fontsInfo(order);
  if (fonts && fonts.count > 0 && fonts.notEmbedded > 0) {
    notices.push({ key: "fonts_not_embedded", level: "warning", text: "Шрифты не встроены, перевод в кривые невозможен, нужна проверка." });
  }
  return notices;
}

// Кнопки исправлений Callas показываются всегда (при наличии PDF). Проверка подсвечивает
// «рекомендованные» — те, где она нашла что исправлять; заведомо бесполезные отключает (disabledFixes).
// Если исправлять нечего, профиль сам сообщит об этом (fixups_applied == 0) и ничего не изменит.
export const ALL_FIXES = ["fonts_to_outlines", "black_to_rich", "remove_clipping", "downsample_images", "reduce_tac"];
export const NOT_DETECTED_NOTE = "Проверка не нашла, что исправлять: профиль можно запустить, лишнего он не изменит";

export function blackFixAvailable(black) {
  if (!black || typeof black !== "object") return false;
  if (ok(black)) return Boolean(black.detected || black.fix_available);
  return false;
}

export function recommendedFixes(order) {
  const fixes = [];
  const fonts = fontsInfo(order);
  if (fonts && fonts.count > fonts.notEmbedded) fixes.push("fonts_to_outlines");
  if (blackFixAvailable(order?.prepress?.black_solid)) fixes.push("black_to_rich");
  if (clippingGroup(order)) fixes.push("remove_clipping");
  const ppi = order?.prepress?.high_ppi;
  if (ok(ppi) && ppi.count > 0) fixes.push("downsample_images");
  if (inkCoverageGroup(order)) fixes.push("reduce_tac");
  return fixes;
}

const RASTER_EXT = /\.(tiff?|jpe?g|png)$/i;
const rasterFileName = (file) => String(file?.filename || file?.name || file?.path || "");
const fileMaxDpi = (file) => Math.max(Number(file?.dpi_x ?? file?.dpi) || 0, Number(file?.dpi_y ?? file?.dpi) || 0);
// Растр, который в собранном PDF не выше 300 dpi: уменьшен при сборке (выше IMAGE_MAGIC_MAX_DPI)
// или изначально не выше 300 dpi без коррекции размера.
const rasterAtMost300 = (file) => RASTER_EXT.test(rasterFileName(file))
  && (Number(file?.downsampled_from_dpi) > 0 || (fileMaxDpi(file) > 0 && fileMaxDpi(file) <= 300 && !file?.needs_resample));

export const DOWNSAMPLED_AT_BUILD_NOTE = "Уже уменьшено до 300 dpi при сборке PDF: менять нечего";
export const RASTER_AT_MOST_300_NOTE = "Разрешение растров не выше 300 dpi: менять нечего";

// Кнопки, которые запускать бессмысленно: { key: причина }. «Уменьшить разрешение» отключается,
// только если проверка callas не нашла изображений выше порога и все файлы заказа — растры,
// которые в PDF уже не выше 300 dpi (PDF клиента может содержать 300–500 ppi — его не трогаем).
export function disabledFixes(order) {
  const disabled = {};
  const ppi = order?.prepress?.high_ppi;
  const files = order?.files || [];
  if (ok(ppi) && !ppi.count && files.length && files.every(rasterAtMost300)) {
    disabled.downsample_images = files.some((file) => Number(file?.downsampled_from_dpi) > 0)
      ? DOWNSAMPLED_AT_BUILD_NOTE
      : RASTER_AT_MOST_300_NOTE;
  }
  return disabled;
}

export function availableFixes() {
  return [...ALL_FIXES];
}
