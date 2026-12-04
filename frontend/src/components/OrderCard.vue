<script setup>
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { api } from "../services/api.js";
import PreviewViewer from "./PreviewViewer.vue";
import PreviewImage from "./PreviewImage.vue";
import FileParameters from "./FileParameters.vue";
import BrokenFileNotice from "./BrokenFileNotice.vue";
import CorrectionDecision from "./CorrectionDecision.vue";
import ReturnReasons from "./ReturnReasons.vue";
import PitStopReport from "./PitStopReport.vue";
import OrderActions from "./OrderActions.vue";
import CallasFixControl from "./CallasFixControl.vue";
import LowResPreview from "./LowResPreview.vue";
import { orderIssueGroups } from "./issueGroups.js";
import { actionResultView } from "./actionResult.js";
import { sourceTypes } from "./sourceTypes.js";

// Колонка «Норма» в таблице параметров пока скрыта; вернуть — поставить true.
const SHOW_NORM = false;
import InkCoverage from "./InkCoverage.vue";
import { availableFixes, checkPolicyBadge, disabledFixes, dpiDownsampleBadge, fontLabel, fontsInfo, iccOff, isOverprintGroup, recommendedFixes, sizeFixBadge, visiblePrepressNotices } from "./prepress.js";
import { inkCoverageFlagLabel, inkCoverageMainFlag, inkCoverageTitle } from "./inkCoverage.js";
import { AXIS_LABELS, FOLD_TYPE_LABELS, FOLD_TYPE_VALUES, SOURCE_LABELS } from "./foldLayout.js";

const props = defineProps({ openKitPreview: Function, order: Object, runId: String, selected: Boolean, reasons: Array, paidDesign: { type: Boolean, default: true }, designCost: { type: String, default: "0" } });
// order-updated(order) — сервер вернул обновлённый заказ (правка сгиба): стор заменяет карточку.
const emit = defineEmits(["toggle", "decide", "return-comment", "return-design", "return-cost", "fix-applied", "order-updated"]);
const expanded = ref(false);
const busy = ref(false);
const uploadInput = ref(null);
const uploadError = ref("");
const uploadingPreview = ref(false);
const layeredTiffExports = ref({});
const layeredTiffPolls = new Map();
const id = computed(() => props.order.order_id ?? props.order.id);
const actionId = computed(() => props.order.aggregate_id ?? id.value);
const actionResult = computed(() => actionResultView(props.order.action_result));
// Полный комментарий заказчика из АК: текст как есть (переносы строк сохраняются стилем).
const customerComment = computed(() => {
  const text = props.order.customer_comment;
  return typeof text === "string" && text.trim() ? text : "";
});
const files = computed(() => (props.order.files || props.order.file_results || []).map((file) => {
  const result = layeredTiffExports.value[file.id];
  if (!result) return file;
  return {
    ...file,
    ...(result.preview_url ? { preview_url: result.preview_url, thumbnail_url: result.preview_url, full_preview_url: result.preview_url } : {}),
    layered_tiff_export_pdf_url: result.pdf_url || "",
    layered_tiff_export_processing: result.status === "processing",
    layered_tiff_export_error: result.status === "failed" ? result.error : "",
  };
}));
// Заказ без итогового PDF (например, ошибка размера): исправлять можно его исходные PDF.
const sourceFixFiles = computed(() => (props.order.pdf_path || props.order.pdf_url ? [] : files.value.filter((file) => file.callas_fixable && file.callas_fix_file_id)));
const face = computed(() => files.value.find((file) => String(file.side || file.parsed?.side).toLowerCase() === "face") || files.value[0]);
const back = computed(() => files.value.find((file) => String(file.side || file.parsed?.side).toLowerCase() === "back"));
// Скачивание исходных файлов клиента: один файл — прямая ссылка; несколько файлов (лицо/оборот)
// или заказ комплекта — один ZIP (комплект — с именем главного заказа, все файлы в одной папке).
const sourceDownloads = computed(() => files.value
  .filter((file) => file.id || file.source_url)
  .map((file) => {
    const base = file.source_url || `/api/files/${file.id}/source`;
    return {
      key: file.id || file.filename || file.name,
      name: file.filename || file.name || "файл",
      href: `${base}${base.includes("?") ? "&" : "?"}download=1`,
    };
  }));
const sourceArchive = computed(() => {
  if (!props.runId || !sourceDownloads.value.length) return null;
  const inKit = Number(props.order.kit?.size) > 1 && Boolean(props.order.kit?.main_id);
  if (sourceDownloads.value.length < 2 && !inKit) return null;
  const name = inKit ? props.order.kit.main_id : (props.order.order_id ?? id.value);
  return {
    href: `/api/checks/${encodeURIComponent(props.runId)}/orders/${encodeURIComponent(String(actionId.value))}/sources.zip`,
    name: `${name}.zip`,
    title: inKit
      ? `Скачать архив комплекта ${props.order.kit.main_id} (исходные файлы всех заказов комплекта в запуске)`
      : `Скачать архив исходных файлов (${sourceDownloads.value.length})`,
  };
});
const parsed = computed(() => face.value?.parsed || {});
// Иконки типов исходников (CorelDRAW / PDF / TIFF / JPEG / PNG) в шапке карточки.
const sourceTypeIcons = computed(() => sourceTypes(files.value));
const flattenedTiffs = computed(() => files.value.filter((file) => file.tiff_flattened));
// Несведённая прозрачность TIFF сведена на белый фон при сборке PDF.
const transparencyFlattened = computed(() => files.value.filter((file) => file.transparency_flattened));
const transparencyTitle = computed(() => `Прозрачность сведена на белый фон (ImageMagick): ${transparencyFlattened.value.map((file) => file.name || file.filename).join(", ")}. Проверьте превью.`);
// Сторона повёрнута на ±90° для совмещения лица и оборота (side_alignment): заказ красный.
const formatTurn = (degrees) => `${degrees > 0 ? "+" : "−"}${Math.abs(degrees)}°`;
const sideRotation = computed(() => {
  const alignment = props.order.side_alignment;
  if (!alignment?.side || !Number(alignment.degrees)) return null;
  const degrees = Number(alignment.degrees);
  const page = alignment.page ? `, стр. ${alignment.page}` : "";
  return {
    label: `Повёрнут на ${formatTurn(degrees)}`,
    title: `Сторона ${alignment.side} (${alignment.file || "файл"}${page}) автоматически повёрнута на ${formatTurn(degrees)} ${degrees > 0 ? "по часовой стрелке" : "против часовой стрелки"}, чтобы совпасть по ориентации с другой стороной. Проверьте по превью ориентацию и совмещение лица и оборота.`,
  };
});
const tiffFlattenTitle = computed(() => flattenedTiffs.value.map((file) => `${file.name || file.filename || "TIFF"}: сведён сохранённый видимый композит; видимых слоёв ${file.tiff_visible_layer_count ?? "—"}, скрытых ${file.tiff_hidden_layer_count ?? "—"}`).join("; "));
const colorMode = computed(() => parsed.value.front_colors != null ? `${parsed.value.front_colors}-${parsed.value.back_colors ?? 0}` : "—");
const declaredSize = computed(() => parsed.value.width_mm && parsed.value.height_mm ? `${parsed.value.width_mm} × ${parsed.value.height_mm} мм` : "Размер не указан");
const formatNumber = (input, decimals = 1) => {
  const number = Number(input);
  return Number.isFinite(number) ? number.toFixed(decimals) : "—";
};
const formatMm = (input) => formatNumber(input, 1);
// Ожидаемый размер с вылетами считает бэкенд (expected_mm): у (SRA3)/(SRA3P) это эталон
// 314×434 / 324×471 без прибавки вылетов; у старых запусков — формат + 4 мм.
const expectedSize = computed(() => {
  const expected = face.value?.expected_mm;
  if (Array.isArray(expected) && expected.length === 2) return `${formatMm(expected[0])} × ${formatMm(expected[1])} мм`;
  return parsed.value.width_mm && parsed.value.height_mm ? `${formatMm(parsed.value.width_mm + 4)} × ${formatMm(parsed.value.height_mm + 4)} мм` : "—";
});
const issueText = (value) => typeof value === "string" ? value : value?.message || value?.code;
// Локальные проблемы группируются по типу (order.issue_groups с бэкенда, иначе на месте);
// проблемы PitStop показывает PitStopReport.
const rgbConverted = computed(() => props.order.color_conversion?.status === "converted" && props.order.color_conversion?.reason !== "icc");
const policyBadge = computed(() => checkPolicyBadge(props.order));
const rgbConvertedTitle = computed(() => {
  const info = props.order.color_conversion || {};
  const pages = (info.pages || []).join(", ");
  if (info.status !== "converted") return "RGB → CMYK не выполнялся";
  return `Цветовая модель скорректирована: RGB переведён в CMYK${pages ? ` (стр. ${pages})` : ""}${info.profile ? `. Профиль: ${info.profile}` : ""}`;
});
const iccOffTitle = computed(() => iccOff(props.order));
const sizeBadge = computed(() => sizeFixBadge(props.order));
const dpiBadge = computed(() => dpiDownsampleBadge(props.order));
// Комплект Sborka: возврат любого его заказа возвращает весь комплект через главный заказ.
const kit = computed(() => {
  const value = props.order.kit;
  return value && value.main_id ? value : null;
});
const kitTitle = computed(() => kit.value
  ? `Комплект ${kit.value.main_id}: заказ ${kit.value.position} из ${kit.value.size}. `
    + "Возврат любого заказа комплекта возвращает в Sborka весь комплект через главный заказ (один комментарий и превью главного)."
  : "");
const iccTitle = computed(() => iccOffTitle.value || "ICC-профиль не снимался");
const fontsOutlinedTitle = computed(() => fonts.value?.converted ? "Шрифты переведены в кривые" : "Шрифты в кривые не переводились");
const fonts = computed(() => fontsInfo(props.order));
const fontsList = computed(() => (fonts.value?.fonts || []).map(fontLabel).join("; "));
const prepressNotes = computed(() => visiblePrepressNotices(props.order));
const prepressHasError = computed(() => prepressNotes.value.some((note) => note.level === "error"));
const prepressHasWarning = computed(() => prepressNotes.value.some((note) => note.level === "warning" || note.level === "error"));
const prepressNotesClass = computed(() => prepressHasError.value ? "errors" : prepressHasWarning.value ? "warnings" : "info-notes");
const fixButtons = computed(() => availableFixes(props.order));
const recommendedButtons = computed(() => recommendedFixes(props.order));
const disabledButtons = computed(() => disabledFixes(props.order));
// Overprint показывается строкой допечатного блока (prepressNotes), здесь не дублируется.
const localIssueGroups = computed(() => orderIssueGroups({ ...props.order, files: files.value }).filter((group) => group.source !== "pitstop" && !isOverprintGroup(group)));
const groupedErrors = computed(() => localIssueGroups.value.filter((group) => group.severity === "error"));
const groupedWarnings = computed(() => localIssueGroups.value.filter((group) => group.severity === "warning"));
const issueGroupHasDetails = (group) => group.count > 1 || (group.files || []).length > 0 || (group.pages || []).length > 0;
const statusLabel = { cancelled: "Отменён", detected: "Обнаружен", passed: "Прошёл", completed: "Прошёл", warning: "Требует доработки", error: "Ошибка PDF", failed: "Ошибка", technical_error: "Сбой проверки", pitstop_checking: "PitStop проверяет", waiting_confirmation: "Нужно решение", processing: "Проверяется" };
const successful = computed(() => {
  if (!["passed", "completed"].includes(props.order.status)) return false;
  if (!props.order.pitstop) return true;
  const execution = String(props.order.pitstop.execution_status || "").toLowerCase();
  const verdict = String(props.order.pitstop.verdict || "").toLowerCase();
  return execution === "completed" && ["passed", "ok", "success"].includes(verdict);
});
const value = (input, suffix = "") => input != null && input !== "" ? `${input}${suffix}` : "—";
// Растр без разрешения в файле: мм и DPI неизвестны (72 — заглушка), показываем пиксели.
const size = (file) => {
  if (!file) return "—";
  if (file.broken) return "битый файл";
  if (file.resolution_specified === false) {
    // Разрешения в файле нет: пересчёт пикселей при assumed_dpi (как в программах оператора).
    const [w, h] = file.assumed_size_mm || [];
    return w && h
      ? `≈${formatMm(w)} × ${formatMm(h)} мм (при ${Math.round(file.assumed_dpi)} DPI)`
      : `${value(file.width_px)} × ${value(file.height_px)} px`;
  }
  return `${formatMm(file.width_mm ?? file.actual_width_mm)} × ${formatMm(file.height_mm ?? file.actual_height_mm)} мм`;
};
const dpi = (file) => {
  if (!file) return "—";
  if (file.broken) return "битый файл";
  if (file.resolution_specified === false) return "Не указано в файле";
  if (file.pdf_content_type === "vector") return "Вектор";
  const x = file.dpi_x ?? file.pdf_min_dpi ?? file.dpi;
  const y = file.dpi_y ?? file.pdf_min_dpi ?? file.dpi;
  return x != null || y != null
    ? `${formatNumber(x)} × ${formatNumber(y)} DPI`
    : "Не определяется";
};
const color = (file) => file?.colorspace || file?.color_space || "—";
const format = (file) => file?.format || file?.actual_format || "—";
const rotation = (file) => file ? `${file.rotation_degrees || 0}°` : "—";
// Заказ отменён клиентом в Сборке: не проверялся, исходники удалены (старые запуски —
// перенесены в Cancelled); в списке заказов такая карточка не показывается.
const sborkaCancelled = computed(() => props.order?.sborka_cancelled || null);
// Сгиб: раскладка fold_layout (ось, источник, правка оператором), у старых прогонов — postpress.fold.
const foldLayout = computed(() => {
  const layout = props.order?.fold_layout;
  return layout && typeof layout === "object" ? layout : null;
});
const fold = computed(() => foldLayout.value || props.order?.postpress?.fold || null);
const foldCount = computed(() => {
  const count = Number(fold.value?.count);
  return Number.isFinite(count) && count > 0 ? count : "?";
});
const foldLabel = computed(() => {
  if (!fold.value) return "";
  const operation = fold.value.operation || props.order?.postpress?.fold?.operation || "Сгиб";
  const typeLabel = FOLD_TYPE_LABELS[fold.value.type];
  if (!foldLayout.value) return fold.value.label || `${operation}: ${typeLabel || "схема"} · ${foldCount.value}`;
  // Подпись раскладки от сервера (для биговки — «Биговка · 3», без «Биг: биговка»).
  const base = foldLayout.value.label || (typeLabel ? `${operation}: ${typeLabel} · ${foldCount.value}` : `${operation}: схема · ${foldCount.value}`);
  const axis = AXIS_LABELS[foldLayout.value.axis || foldLayout.value.sides?.face?.axis];
  const source = SOURCE_LABELS[foldLayout.value.source];
  return [base, typeLabel ? axis : "", source].filter(Boolean).join(" · ");
});
const foldSupported = computed(() => {
  if (!fold.value) return false;
  if (foldLayout.value) return !foldLayout.value.needs_confirmation && foldLayout.value.drawable !== false && FOLD_TYPE_VALUES.includes(foldLayout.value.type);
  if (typeof fold.value.supported === "boolean") return fold.value.supported;
  return FOLD_TYPE_VALUES.includes(fold.value.type);
});
const foldTitle = computed(() => {
  if (!foldSupported.value) return `${foldLabel.value}. Схема фальцовки требует настройки: выберите тип в «Сгиб…»`;
  const changed = foldLayout.value?.source === "operator" && foldLayout.value.changed_by ? `. Изменил: ${foldLayout.value.changed_by}` : "";
  return `${foldLabel.value}${changed}`;
});
const postpressIcons = {
  lamination: "M3 6h14v9H3zM5 4h14v9",
  rounding: "M3 17V8a5 5 0 0 1 5-5h9M7 17v-6a4 4 0 0 1 4-4h6",
  drilling: "M10 3v4m0 6v4M3 10h4m6 0h4M10 13a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z",
  cutting: "M6 4a2 2 0 1 0 0 4 2 2 0 0 0 0-4Zm0 8a2 2 0 1 0 0 4 2 2 0 0 0 0-4Zm1.6-6.6L17 15M7.6 14.6 17 5",
  perforation: "M3 10h2m3 0h2m3 0h2m3 0h1M4 4h12v12H4z",
  grommet: "M10 15a5 5 0 1 0 0-10 5 5 0 0 0 0 10Zm0-2.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Z",
  default: "M4 4h12v12H4zM7 10h6M10 7v6",
};
const postpressOps = computed(() => (props.order?.postpress?.operations || []).map((op, index) => {
  const count = Number.isInteger(op.count) && op.count > 0 ? op.count : null;
  const countText = count == null ? "" : op.kind === "rounding"
    ? `${count} ${count === 1 ? "угол" : count < 5 ? "угла" : "углов"}`
    : op.kind === "drilling" ? `${count} отв.` : `× ${count}`;
  const diameterText = op.diameter_mm > 0 ? `Ø ${String(Number(op.diameter_mm)).replace(".", ",")} мм` : "";
  const detail = op.kind === "lamination" ? op.detail || "" : "";
  const title = [op.label, op.detail, countText, diameterText].filter(Boolean).join(" · ") + (op.text ? `\nSborka: ${op.text}` : "");
  return {
    key: `${index}-${op.kind}`,
    kind: op.kind || "other",
    label: detail ? `${op.label}: ${detail}` : op.label,
    countText,
    diameterText,
    title,
    icon: postpressIcons[op.kind] || postpressIcons.default,
  };
}));

// Схема постпечати, которую заказчик приложил в Сборке (сверление, скругление…).
const customerPreview = computed(() => {
  const value = props.order?.customer_preview;
  return value && typeof value.url === "string" && value.url ? value : null;
});
const customerPreviewDate = computed(() => {
  const raw = customerPreview.value?.last_modified;
  if (!raw) return "";
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
});
const customerPreviewSource = computed(() => {
  const url = customerPreview.value?.source_url;
  return typeof url === "string" && /^https?:\/\//i.test(url) ? url : "";
});
const customerPreviewOps = computed(() => [
  ...(fold.value ? [foldLabel.value] : []),
  ...postpressOps.value.map((op) => [op.label, op.countText, op.diameterText].filter(Boolean).join(", ")),
].filter(Boolean).join(" · "));
const customerPreviewOpen = ref(false);
function onCustomerPreviewKey(event) {
  if (event.key === "Escape") customerPreviewOpen.value = false;
}
watch(customerPreviewOpen, (open) => {
  if (typeof window === "undefined") return;
  if (open) window.addEventListener("keydown", onCustomerPreviewKey);
  else window.removeEventListener("keydown", onCustomerPreviewKey);
});
watch(customerPreview, (value) => { if (!value) customerPreviewOpen.value = false; });
onBeforeUnmount(() => { if (typeof window !== "undefined") window.removeEventListener("keydown", onCustomerPreviewKey); });

async function decide(value) {
  busy.value = true;
  try { await emit("decide", value); } finally { busy.value = false; }
}
async function uploadPreview(file) {
  uploadError.value = "";
  if (!file) return;
  if (!["image/jpeg", "image/png"].includes(file.type)) {
    uploadError.value = "Можно загрузить только JPEG или PNG.";
    return;
  }
  if (file.size > 1024 * 1024) {
    uploadError.value = "Размер превью не должен превышать 1 МБ.";
    return;
  }
  uploadingPreview.value = true;
  try {
    const result = await api.uploadReturnPreview(props.runId, actionId.value, file);
    props.order.custom_preview_url = result.url;
  } catch (error) { uploadError.value = error.message; }
  finally { uploadingPreview.value = false; }
}
function onLowResAttached(url) { if (url) props.order.custom_preview_url = url; }
function onDrop(event) { uploadPreview(event.dataTransfer?.files?.[0]); }
function choosePreview() { uploadInput.value?.click(); }
function withLayeredTiffPreview(file, result) {
  if (result?.status === "completed" && result.pdf_url && !result.preview_url && file.layered_tiff_export_url) {
    return { ...result, preview_url: `${file.layered_tiff_export_url}/preview` };
  }
  return result;
}
function pollLayeredTiffExport(file) {
  clearTimeout(layeredTiffPolls.get(file.id));
  layeredTiffPolls.set(file.id, setTimeout(async () => {
    try {
      const result = await api.layeredTiffPreview(file.layered_tiff_export_url);
      layeredTiffExports.value[file.id] = withLayeredTiffPreview(file, result);
      if (result.status === "processing") pollLayeredTiffExport(file);
    } catch (error) {
      layeredTiffExports.value[file.id] = { status: "failed", error: error.message };
    }
  }, 900));
}
async function refreshLayeredTiffExport(file) {
  if (!file?.layered_tiff_export_url) return;
  try {
    const result = withLayeredTiffPreview(
      file,
      await api.layeredTiffPreview(file.layered_tiff_export_url),
    );
    layeredTiffExports.value[file.id] = result;
    if (result.status === "processing") pollLayeredTiffExport(file);
  } catch (error) {
    layeredTiffExports.value[file.id] = { status: "failed", error: error.message };
  }
}
async function retryLayeredTiffPreview(file) {
  if (!file.layered_tiff_export_url || layeredTiffExports.value[file.id]?.status === "processing") return;
  layeredTiffExports.value[file.id] = { status: "processing" };
  try {
    layeredTiffExports.value[file.id] = withLayeredTiffPreview(
      file,
      await api.layeredTiffPreview(file.layered_tiff_export_url, "POST"),
    );
    if (layeredTiffExports.value[file.id].status === "processing") pollLayeredTiffExport(file);
  } catch (error) {
    layeredTiffExports.value[file.id] = { status: "failed", error: error.message || "Не удалось создать PDF из TIFF." };
  }
}
watch(
  () => (props.order.action_result?.generated_layered_file_ids || []).join("|"),
  (generatedIds) => {
    if (!generatedIds) return;
    const ids = new Set(generatedIds.split("|"));
    (props.order.files || props.order.file_results || [])
      .filter((file) => [file.id, file.file_result_id, file.filename, file.name]
        .filter(Boolean)
        .some((identity) => ids.has(String(identity))))
      .forEach(refreshLayeredTiffExport);
  },
  { immediate: true },
);
onBeforeUnmount(() => layeredTiffPolls.forEach(clearTimeout));
</script>

<template>
  <article class="order-card order-card-wide" :class="[`order-${order.status}`, { selected }]">
    <header class="order-head">
      <label class="select-order"><input type="checkbox" :checked="selected" @change="$emit('toggle')"><span></span></label>
      <div>
        <p class="eyebrow">Заказ</p>
        <div class="order-title-line">
          <h3>№ {{ id }}</h3>
          <span v-for="type in sourceTypeIcons" :key="type.key" class="source-type-icon" :class="`source-type-${type.key}`" :data-testid="`source-type-${type.key}`" :title="type.title" :aria-label="type.title" role="img">
            <svg viewBox="0 0 24 28" aria-hidden="true"><path class="sheet" d="M3 1.5h12l6 6v19H3z" /><path class="fold" d="M15 1.5v6h6" /><rect class="tag" x="0.5" y="13" width="19" height="9" rx="1.5" /><text x="10" y="20" text-anchor="middle">{{ type.label }}</text></svg>
          </span>
        </div>
        <small class="customer-line">
          <span>Клиент {{ order.customer_id || "—" }}</span>
          <span v-if="fold" class="fold-indicator" :class="{ unsupported: !foldSupported }" :title="foldTitle" :aria-label="foldTitle">
            <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 3v14m14-14v14M3 5h14M3 15h14M10 3v14M7.5 8.5 10 11l2.5-2.5" /></svg>
            <b>{{ foldLabel }}</b>
            <i v-if="!foldSupported" aria-hidden="true">!</i>
          </span>
          <span v-for="op in postpressOps" :key="op.key" class="postpress-indicator" :class="`postpress-${op.kind}`" :title="op.title" :aria-label="op.title">
            <svg viewBox="0 0 20 20" aria-hidden="true"><path :d="op.icon" /></svg>
            <b>{{ op.label }}</b>
            <em v-if="op.countText" class="postpress-count">{{ op.countText }}</em>
            <em v-if="op.diameterText" class="postpress-diameter">{{ op.diameterText }}</em>
          </span>
          <button v-if="customerPreview" type="button" class="customer-preview-mark" data-testid="customer-preview-mark" title="Заказчик приложил схему постпечати — сверьте с макетом" aria-label="Заказчик приложил схему постпечати — сверьте с макетом" @click.stop="customerPreviewOpen = true">схема</button>
        </small>
      </div>
      <div class="order-meta">
        <span class="rgb-cmyk-indicator" :class="{ inactive: !rgbConverted }" :title="rgbConvertedTitle" :aria-label="rgbConvertedTitle" role="img"><b class="c-r">R</b><b class="c-g">G</b><b class="c-b">B</b></span>
        <span class="icc-off-indicator" :class="{ inactive: !iccOffTitle }" :title="iccTitle" :aria-label="iccTitle" role="img">ICC off</span>
        <span class="fonts-outlined-indicator" :class="{ inactive: !fonts?.converted }" :title="fontsOutlinedTitle" :aria-label="fontsOutlinedTitle" role="img"><svg viewBox="0 0 20 20" aria-hidden="true"><path d="M4 16 9 4h2l5 12M6.5 11.5h7" /></svg></span>
        <span v-if="policyBadge" class="check-policy-indicator" :class="`policy-${policyBadge.key}`" :title="policyBadge.title" :aria-label="policyBadge.title">{{ policyBadge.label }}</span>
        <span v-if="kit" class="kit-indicator" :title="kitTitle" :aria-label="kitTitle">Комплект {{ kit.position }}/{{ kit.size }}<template v-if="kit.position !== 1"> · {{ kit.main_id }}</template></span>
        <span v-if="sizeBadge" class="callas-source-fix-indicator size-fix-indicator" :title="sizeBadge.title" :aria-label="sizeBadge.title">{{ sizeBadge.label }}</span>
        <span v-if="dpiBadge" class="callas-source-fix-indicator size-fix-indicator dpi-downsample-indicator" data-testid="dpi-downsample-indicator" :title="dpiBadge.title" :aria-label="dpiBadge.title">{{ dpiBadge.label }}</span>
        <span v-if="sideRotation" class="tiff-flatten-indicator side-rotation-indicator" data-testid="side-rotation-indicator" :title="sideRotation.title" :aria-label="sideRotation.title">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" aria-hidden="true"><path d="M20 12a8 8 0 1 1-2.34-5.66M20 4v4h-4" /></svg>
          {{ sideRotation.label }}
        </span>
        <span v-if="flattenedTiffs.length" class="tiff-flatten-indicator" :title="tiffFlattenTitle" :aria-label="tiffFlattenTitle">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" aria-hidden="true"><path d="m3 7 9-4 9 4-9 4-9-4Zm0 5 9 4 9-4M3 17l9 4 9-4" /></svg>
          TIFF сведён
        </span>
        <span v-if="transparencyFlattened.length" class="tiff-flatten-indicator transparency-flatten-indicator" :title="transparencyTitle" :aria-label="transparencyTitle">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" aria-hidden="true"><path d="M4 4h16v16H4zM4 12h16M12 4v16" /></svg>
          Прозрачность сведена
        </span>
        <span>Красочность <b>{{ colorMode }}</b><span v-if="inkCoverageMainFlag(order.ink_coverage)" class="ink-indicator" :class="inkCoverageMainFlag(order.ink_coverage).kind" :title="inkCoverageTitle(order.ink_coverage)" :aria-label="inkCoverageTitle(order.ink_coverage)"><svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 2.5c-3 4-5.5 7-5.5 10a5.5 5.5 0 0 0 11 0c0-3-2.5-6-5.5-10Z" /><path v-if="inkCoverageMainFlag(order.ink_coverage).kind === 'overflow'" d="M6 13.5c1.5 1 2.5 1.5 4 1.5s2.5-.5 4-1.5" /><path v-else d="M7 12.5h6" /></svg><b>{{ inkCoverageFlagLabel(inkCoverageMainFlag(order.ink_coverage)) }}</b></span></span>
        <span>Макет <b>{{ declaredSize }}</b></span>
        <span>Файлов <b>{{ files.length }}</b></span>
      </div>
      <div class="order-head-actions">
        <ReturnReasons v-if="!sborkaCancelled" :order="order" :reasons="reasons" @change="$emit('return-comment', $event)" />
        <button v-if="!sborkaCancelled" type="button" class="paid-design" :class="{ active: paidDesign }" :aria-pressed="paidDesign" title="Предложить клиенту платную доработку" @click.stop="$emit('return-design', !paidDesign)">
          Платная доработка
        </button>
        <label v-if="paidDesign" class="design-cost">
          <span>Стоимость</span>
          <input :value="designCost" type="number" min="0" step="0.01" inputmode="decimal" aria-label="Стоимость платной доработки" @input="$emit('return-cost', $event.target.value)">
        </label>
        <span class="order-status" :class="`status-${order.status}`">{{ sborkaCancelled ? "Отменён клиентом" : statusLabel[order.status] || order.status }}</span>
      </div>
    </header>

    <div v-if="sborkaCancelled" class="sborka-cancelled" role="note">
      <b>Заказ отменён клиентом в Сборке.</b>
      <span>Проверка не выполнялась, в Сборку ничего не отправлено.</span>
      <span v-if="sborkaCancelled.delete_error" class="sborka-cancelled-error">Исходники удалить не удалось: {{ sborkaCancelled.delete_error }}</span>
      <span v-else-if="sborkaCancelled.move_error" class="sborka-cancelled-error">Исходники перенести не удалось: {{ sborkaCancelled.move_error }}</span>
      <span v-else-if="sborkaCancelled.deleted_files">Исходники удалены.</span>
      <span v-else-if="sborkaCancelled.moved_to">Исходники перенесены в <code>{{ sborkaCancelled.moved_to }}</code>.</span>
      <span v-else>Исходники удаляются…</span>
    </div>
    <div v-else class="order-body">
      <section class="preview-column">
        <BrokenFileNotice :order="order" />
        <p class="section-title">Превью макетов</p>
        <div v-if="customerComment" class="customer-comment" data-testid="customer-comment">
          <span class="customer-comment-label">Комментарий заказчика</span>
          <span class="customer-comment-text">{{ customerComment }}</span>
        </div>
        <div v-if="customerPreview" class="customer-preview" data-testid="customer-preview">
          <div class="customer-preview-thumb" role="button" tabindex="0" aria-label="Открыть схему заказчика крупно" @click="customerPreviewOpen = true" @keydown.enter.prevent="customerPreviewOpen = true" @keydown.space.prevent="customerPreviewOpen = true">
            <PreviewImage :src="customerPreview.url" alt="Схема заказчика" />
          </div>
          <div class="customer-preview-caption">
            <span class="customer-comment-label">Схема заказчика</span>
            <span v-if="customerPreviewOps" class="customer-preview-ops">{{ customerPreviewOps }}</span>
            <span v-if="customerPreviewDate" class="customer-preview-date">загружена {{ customerPreviewDate }}</span>
            <span class="customer-preview-hint">клик — открыть крупно</span>
            <a v-if="customerPreviewSource" class="customer-preview-source" :href="customerPreviewSource" target="_blank" rel="noopener noreferrer">на sborka.ua ↗</a>
          </div>
        </div>
        <Teleport to="body">
          <div v-if="customerPreview && customerPreviewOpen" class="lightbox customer-preview-lightbox" data-testid="customer-preview-lightbox" @click.self="customerPreviewOpen = false">
            <button type="button" class="icon-button" aria-label="Закрыть схему" @click="customerPreviewOpen = false">✕</button>
            <PreviewImage :src="customerPreview.url" alt="Схема заказчика" :eager="true" />
          </div>
        </Teleport>
        <PreviewViewer :files="files" :open-kit-preview="openKitPreview" :has-production-pdf="Boolean(order.pdf_path || order.pdf_url)" :order="order" :run-id="runId || ''" @retry-layered-tiff="retryLayeredTiffPreview" @fold-saved="emit('order-updated', $event)" />
        <div class="custom-preview" @dragover.prevent @drop.prevent="onDrop">
          <input ref="uploadInput" type="file" accept="image/jpeg,image/png" hidden @change="uploadPreview($event.target.files?.[0])">
          <button type="button" class="button secondary small" :disabled="uploadingPreview" @click="choosePreview">{{ uploadingPreview ? "Загрузка…" : "Загрузить превью для возврата" }}</button>
          <span>JPEG или PNG, до 1 МБ. Можно перетащить файл сюда.</span>
          <a v-if="order.custom_preview_url" :href="order.custom_preview_url" target="_blank">Пользовательское превью выбрано для FTP ↗</a>
          <small v-if="uploadError" class="form-error">{{ uploadError }}</small>
        </div>
        <div class="frame-legend">
          <span><i class="legend-green"></i>Зелёный — край реза</span>
          <span><i class="legend-red"></i>Красный — безопасная зона</span>
        </div>
      </section>

      <section class="inspection-column">
        <p class="section-title">Параметры проверки</p>
        <div class="specs-scroll">
          <table class="specs-table">
            <thead><tr><th>Параметр</th><th>Face</th><th v-if="back">Back</th><th v-if="SHOW_NORM">Норма</th></tr></thead>
            <tbody>
              <tr><th>Размер с вылетами</th><td>{{ size(face) }}</td><td v-if="back">{{ size(back) }}</td><td v-if="SHOW_NORM">{{ expectedSize }}</td></tr>
              <tr><th>Разрешение</th><td>{{ dpi(face) }}</td><td v-if="back">{{ dpi(back) }}</td><td v-if="SHOW_NORM">≥ 250 DPI</td></tr>
              <tr><th>Цветовая модель</th><td>{{ color(face) }}</td><td v-if="back">{{ color(back) }}</td><td v-if="SHOW_NORM">CMYK</td></tr>
              <tr><th>Формат файла</th><td>{{ format(face) }}</td><td v-if="back">{{ format(back) }}</td><td v-if="SHOW_NORM">JPG / JPEG / TIFF / PDF</td></tr>
              <tr v-if="fonts && fonts.count > 0" class="fonts-row"><th>Шрифты</th><td :colspan="back ? 2 : 1"><b>{{ fonts.count }}</b>: {{ fontsList }}</td><td v-if="SHOW_NORM">Кривые</td></tr>
              <tr><th>Автоповорот</th><td>{{ rotation(face) }}</td><td v-if="back">{{ rotation(back) }}</td><td v-if="SHOW_NORM">Минимальный</td></tr>
            </tbody>
          </table>
        </div>

        <div v-if="groupedErrors.length" class="issue-list errors">
          <strong>Ошибки проверки</strong>
          <ul>
            <li v-for="(item, index) in groupedErrors" :key="`group-${index}`" class="issue-group">
              <details v-if="issueGroupHasDetails(item)">
                <summary>{{ item.message }}<span v-if="item.count > 1" class="issue-group-count">×{{ item.count }}</span></summary>
                <div class="issue-group-details">
                  <p v-if="item.pages?.length">Страницы: {{ item.pages.join(", ") }}</p>
                  <p v-if="item.files?.length">Файлы: {{ item.files.join(", ") }}</p>
                  <ul v-if="item.samples?.length"><li v-for="(sample, sampleIndex) in item.samples" :key="`sample-${sampleIndex}`">{{ sample }}</li></ul>
                </div>
              </details>
              <template v-else>{{ item.message }}</template>
            </li>
          </ul>
        </div>
        <div v-if="order.status === 'error' && !order.pitstop && order.pitstop_status === 'not_checked'" class="pitstop-skipped">
          <strong>PitStop не проверял этот заказ</strong>
          <span v-if="order.pitstop_skipped_reason">{{ order.pitstop_skipped_reason }}</span>
          <span v-else>Причины обработки указаны выше. Отчёт PitStop появится после успешного создания итогового PDF.</span>
        </div>
        <div v-if="groupedWarnings.length" class="issue-list warnings">
          <strong>Предупреждения</strong>
          <ul>
            <li v-for="(item, index) in groupedWarnings" :key="`group-${index}`" class="issue-group">
              <details v-if="issueGroupHasDetails(item)">
                <summary>{{ item.message }}<span v-if="item.count > 1" class="issue-group-count">×{{ item.count }}</span></summary>
                <div class="issue-group-details">
                  <p v-if="item.pages?.length">Страницы: {{ item.pages.join(", ") }}</p>
                  <p v-if="item.files?.length">Файлы: {{ item.files.join(", ") }}</p>
                  <ul v-if="item.samples?.length"><li v-for="(sample, sampleIndex) in item.samples" :key="`sample-${sampleIndex}`">{{ sample }}</li></ul>
                </div>
              </details>
              <template v-else>{{ item.message }}</template>
            </li>
          </ul>
        </div>
        <div v-if="prepressNotes.length" class="issue-list prepress-notes" :class="prepressNotesClass">
          <strong>{{ prepressHasWarning ? "Допечатные замечания" : "Допечатная обработка" }}</strong>
          <ul><li v-for="note in prepressNotes" :key="note.key" class="issue-group" :class="`note-${note.level}`" :data-note="note.key">{{ note.text }}</li></ul>
        </div>
        <div v-if="successful && !groupedErrors.length && !groupedWarnings.length" class="issue-list success-note"><strong>Заказ соответствует требованиям допечатной подготовки.</strong></div>
        <PitStopReport v-if="order.pitstop" :pitstop="order.pitstop" section-title="Проверка PDF из первоначальной обработки" />
        <PitStopReport v-if="order.action_result?.pitstop" :pitstop="order.action_result.pitstop" section-title="Повторная проверка печатного PDF из просмотренных TIFF" />
        <CallasFixControl v-if="order.pdf_path || order.pdf_url || order.callas_fix?.comparison" :run-id="runId" :order-id="actionId" :initial="order.callas_fix" :can-start="Boolean(order.pdf_path || order.pdf_url)" :fixes="fixButtons" :recommended="recommendedButtons" :disabled-fixes="disabledButtons" @applied="emit('fix-applied')" />
        <LowResPreview v-if="runId && (order.pdf_path || order.pdf_url)" :run-id="runId" :order-id="String(actionId)" :order="order" @attached="onLowResAttached" />
        <CallasFixControl
          v-for="file in sourceFixFiles"
          :key="`fix-${file.callas_fix_file_id}`"
          :run-id="runId"
          :order-id="actionId"
          :initial="file.callas_fix"
          :file-id="file.callas_fix_file_id"
          :file-label="sourceFixFiles.length > 1 ? file.filename : ''"
          @applied="emit('fix-applied')"
        />
        <CorrectionDecision :order="order" :busy="busy" @decide="decide" />
        <p v-if="actionResult" class="action-result" :class="`status-${actionResult.tone}`" :data-status="actionResult.status">{{ actionResult.text }}</p>
      </section>
    </div>

    <button v-if="files.length" class="details-toggle" @click="expanded = !expanded">{{ expanded ? "Скрыть исходные файлы" : "Исходные файлы и подробности" }} <span>{{ expanded ? "⌃" : "⌄" }}</span></button>
    <div v-if="expanded" class="parameters-list"><FileParameters v-for="file in files" :key="file.id || file.filename" :file="file" /><InkCoverage v-if="order.ink_coverage" :data="order.ink_coverage" /></div>
    <OrderActions v-if="runId" :run-id="runId" :order-id="String(actionId)" />
    <footer class="order-footer">
      <span class="muted">Причины возврата настраиваются кнопкой 💬 в заголовке</span>
      <nav v-if="order.pdf_url || order.pdf_path || sourceDownloads.length" class="export-links">
        <a
          v-if="order.pdf_url || order.pdf_path"
          class="order-pdf-link"
          :href="order.pdf_url || `/api/orders/${id}/pdf`"
          target="_blank"
          rel="noopener"
          aria-label="Открыть PDF заказа"
          title="Открыть PDF заказа"
        >
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M4 2h10l6 6v14H4zM14 2v6h6" />
            <path d="M7 17v-5h1.5a1.25 1.25 0 0 1 0 2.5H7M11 17v-5h.5a2.5 2.5 0 0 1 0 5H11M15.5 17v-5H18m-2.5 2.5h2" />
          </svg>
        </a>
        <a
          v-if="sourceArchive"
          class="order-pdf-link order-source-link"
          :href="sourceArchive.href"
          :download="sourceArchive.name"
          aria-label="Скачать архив исходных файлов"
          :title="sourceArchive.title"
        >
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M4 2h10l6 6v14H4zM14 2v6h6" />
            <path d="M12 11v7m-3-3 3 3 3-3" />
          </svg>
        </a>
        <a
          v-else-if="sourceDownloads.length === 1"
          class="order-pdf-link order-source-link"
          :href="sourceDownloads[0].href"
          :download="sourceDownloads[0].name"
          aria-label="Скачать исходный файл"
          :title="`Скачать исходный файл: ${sourceDownloads[0].name}`"
        >
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M4 2h10l6 6v14H4zM14 2v6h6" />
            <path d="M12 11v7m-3-3 3 3 3-3" />
          </svg>
        </a>
      </nav>
    </footer>
  </article>
</template>

<style scoped>
.order-pdf-link {
  display: inline-grid;
  width: 28px;
  height: 28px;
  place-items: center;
  border-radius: 5px;
}

.order-pdf-link:hover,
.order-pdf-link:focus-visible {
  background: var(--surface-2);
}
.order-title-line {
  display: flex;
  align-items: center;
  gap: 4px;
}

.order-title-line h3 {
  margin-right: 4px;
}

.source-type-icon {
  display: inline-grid;
  width: 22px;
  height: 26px;
  cursor: help;
  --source-type-color: var(--muted);
}

.source-type-icon svg {
  width: 100%;
  height: 100%;
  overflow: visible;
}

.source-type-icon .sheet {
  fill: var(--surface);
  stroke: var(--line-strong);
  stroke-width: 1.3;
  stroke-linejoin: round;
}

.source-type-icon .fold {
  fill: none;
  stroke: var(--line-strong);
  stroke-width: 1.3;
  stroke-linejoin: round;
}

.source-type-icon .tag {
  fill: var(--source-type-color);
}

.source-type-icon text {
  fill: #fff;
  font-size: 6.6px;
  font-weight: 900;
  letter-spacing: -0.2px;
  font-family: inherit;
}

.source-type-cdr { --source-type-color: #2e9e3e; }
.source-type-pdf { --source-type-color: #d93025; }
.source-type-tiff { --source-type-color: #6a4fc9; }
.source-type-jpeg { --source-type-color: #e07b00; }
.source-type-png { --source-type-color: #1a73e8; }
</style>
