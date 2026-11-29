<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { api } from "../services/api.js";
import FoldOverlay from "./FoldOverlay.vue";
import PreviewImage from "./PreviewImage.vue";
import {
  FOLD_MAX_COUNT, FOLD_TYPES, FOLD_TYPE_VALUES, backLinesFromFace, fixedFoldCount, toTrimLines,
} from "./foldLayout.js";

// Редактор сгиба: ось, тип, число сгибов, положение линий лица и зеркало оборота.
// Смена оси/типа/числа/зеркала пересчитывает раскладку на сервере (POST …/fold/preview) и сбрасывает
// ручные линии; перетаскивание линий считается локально. «Сохранить» — PUT …/fold, «Сбросить» — DELETE.
const props = defineProps({
  runId: { type: String, required: true },
  orderId: { type: [String, Number], required: true },
  layout: { type: Object, required: true },
  title: { type: String, default: "" },
});
// saved(order) — сервер сохранил раскладку и вернул обновлённый заказ; close — окно закрыто.
const emit = defineEmits(["saved", "close"]);

const PREVIEW_DEBOUNCE_MS = 250;
const SIDES = [["face", "Лицо"], ["back", "Оборот"]];
const AXES = [
  { value: null, label: "Авто", title: "Линии делят длинную сторону обрезного формата" },
  { value: "width", label: "⇆ Вертикально", title: "Вертикальные линии делят ширину" },
  { value: "height", label: "⇅ Горизонтально", title: "Горизонтальные линии делят высоту" },
];
const COUNTS = Array.from({ length: FOLD_MAX_COUNT }, (_, index) => index + 1);

const knownType = (type) => FOLD_TYPE_VALUES.includes(type);
const initialAxis = (layout) => {
  if (layout && Object.prototype.hasOwnProperty.call(layout, "axis_override")) return layout.axis_override || null;
  return layout?.source === "operator" && ["width", "height"].includes(layout.axis) ? layout.axis : null;
};

const current = ref(props.layout);
const needsType = Boolean(props.layout?.needs_confirmation) || !knownType(props.layout?.type);
const form = reactive({
  type: needsType ? "" : props.layout.type,
  count: fixedFoldCount(props.layout?.type) || Math.min(FOLD_MAX_COUNT, Math.max(1, Number(props.layout?.count) || 1)),
  axis: initialAxis(props.layout),
  back_mirrored: props.layout?.back_mirrored !== false,
});
const faceLines = ref(null);
const previewing = ref(false);
const saving = ref(false);
const error = ref("");
let previewTimer;
let previewSequence = 0;
let previewController;

const countFixed = computed(() => fixedFoldCount(form.type) != null);
const sides = computed(() => SIDES
  .map(([key, label]) => ({ key, label, side: current.value?.sides?.[key] || null }))
  .filter((item) => item.side));
const faceSide = computed(() => current.value?.sides?.face || null);
const backSide = computed(() => current.value?.sides?.back || null);
const showLines = computed(() => Boolean(form.type) && !current.value?.needs_confirmation && current.value?.drawable !== false);
const backLines = computed(() => (faceLines.value && faceSide.value && backSide.value
  ? backLinesFromFace(faceLines.value, faceSide.value, backSide.value, form.back_mirrored)
  : null));
const linesFor = (key) => (key === "face" ? faceLines.value : key === "back" ? backLines.value : null);
const busy = computed(() => saving.value);
const editBlocked = computed(() => props.layout?.editable === false);
const canSave = computed(() => Boolean(form.type) && !busy.value && !editBlocked.value);
const aspect = (side) => {
  const [width, height] = side?.sheet_mm || [];
  return Number(width) > 0 && Number(height) > 0 ? { aspectRatio: `${width} / ${height}` } : {};
};

function errorText(e, fallback) {
  const detail = e?.details?.detail;
  if (Array.isArray(detail) && detail.length) {
    return `Неверные параметры сгиба: ${detail.map((item) => item?.msg || String(item)).join("; ")}`;
  }
  const message = e?.message;
  return typeof message === "string" && message && message !== "[object Object]" ? message : fallback;
}

function requestBody(lines = null) {
  return {
    type: form.type,
    count: Number(form.count),
    axis: form.axis,
    lines_mm: lines,
    back_mirrored: Boolean(form.back_mirrored),
  };
}

// Отменяет отложенный и текущий расчёт: устаревший ответ не заменит раскладку.
function cancelPreview() {
  clearTimeout(previewTimer);
  previewSequence += 1;
  previewController?.abort?.();
  previewController = undefined;
  previewing.value = false;
}

function schedulePreview() {
  cancelPreview();
  if (!form.type) return;
  const sequence = previewSequence;
  previewing.value = true;
  previewTimer = setTimeout(async () => {
    const controller = typeof AbortController === "undefined" ? undefined : new AbortController();
    previewController = controller;
    try {
      const result = await api.foldPreview(props.runId, props.orderId, requestBody(null), { signal: controller?.signal });
      if (sequence !== previewSequence) return;
      const layout = result?.fold_layout || result;
      if (layout && typeof layout === "object") current.value = layout;
      error.value = "";
    } catch (e) {
      if (sequence !== previewSequence || e?.name === "AbortError") return;
      error.value = errorText(e, "Не удалось рассчитать раскладку сгиба.");
    } finally {
      if (sequence === previewSequence) {
        previewing.value = false;
        previewController = undefined;
      }
    }
  }, PREVIEW_DEBOUNCE_MS);
}

function onParametersChanged() {
  // Договорённость: при смене оси/типа/числа/зеркала ручные позиции сбрасываются на расчётные.
  faceLines.value = null;
  schedulePreview();
}

watch(() => form.type, (type) => {
  const fixed = fixedFoldCount(type);
  if (fixed != null) form.count = fixed;
});
watch(() => [form.type, form.count, form.axis, form.back_mirrored], onParametersChanged);

function onFaceLines(lines) {
  faceLines.value = lines;
}

async function save() {
  if (!canSave.value) return;
  cancelPreview();
  saving.value = true;
  error.value = "";
  try {
    const lines = faceLines.value && faceSide.value ? toTrimLines(faceLines.value, faceSide.value) : null;
    const result = await api.saveFold(props.runId, props.orderId, requestBody(lines));
    emit("saved", result?.order || null);
    emit("close");
  } catch (e) {
    error.value = errorText(e, "Не удалось сохранить сгиб.");
  } finally {
    saving.value = false;
  }
}

async function reset() {
  if (busy.value || editBlocked.value) return;
  cancelPreview();
  saving.value = true;
  error.value = "";
  try {
    const result = await api.resetFold(props.runId, props.orderId);
    emit("saved", result?.order || null);
    emit("close");
  } catch (e) {
    error.value = errorText(e, "Не удалось вернуть автоматический сгиб.");
  } finally {
    saving.value = false;
  }
}

function close() {
  if (saving.value) return;
  cancelPreview();
  emit("close");
}
function onKey(event) {
  if (event.key === "Escape") close();
}
onMounted(() => window.addEventListener("keydown", onKey));
onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKey);
  cancelPreview();
});
</script>

<template>
  <Teleport to="body">
    <div class="fold-editor-backdrop" @click.self="close">
      <section class="fold-editor" role="dialog" aria-modal="true" aria-labelledby="fold-editor-title">
        <header class="fold-editor-head">
          <h2 id="fold-editor-title">Сгиб{{ title ? ` · ${title}` : "" }}</h2>
          <button type="button" class="icon-button" title="Закрыть" aria-label="Закрыть" :disabled="saving" @click="close">✕</button>
        </header>

        <div class="fold-editor-controls">
          <div class="fold-editor-axis" role="group" aria-label="Ось сгиба">
            <button
              v-for="option in AXES"
              :key="String(option.value)"
              type="button"
              class="fold-axis-button"
              :class="{ active: form.axis === option.value }"
              :data-axis="option.value || 'auto'"
              :aria-pressed="form.axis === option.value"
              :title="option.title"
              @click="form.axis = option.value"
            >{{ option.label }}</button>
          </div>
          <label class="fold-editor-field">
            <span>Тип</span>
            <select v-model="form.type" class="fold-type-select">
              <option v-if="!form.type" value="" disabled>— выберите тип —</option>
              <option v-for="option in FOLD_TYPES" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
          </label>
          <label class="fold-editor-field">
            <span>Сгибов</span>
            <select v-model.number="form.count" class="fold-count-select" :disabled="countFixed">
              <option v-for="count in COUNTS" :key="count" :value="count">{{ count }}</option>
            </select>
          </label>
          <label class="fold-editor-check">
            <input v-model="form.back_mirrored" type="checkbox" class="fold-mirror-input">
            <span>Зеркально на обороте</span>
          </label>
          <span v-if="previewing" class="fold-editor-status" aria-live="polite">Пересчёт…</span>
        </div>

        <p v-if="!form.type" class="fold-editor-prompt" role="status">
          Тип сгиба из Sborka не распознан{{ layout.label ? ` («${layout.label}»)` : "" }}. Выберите тип и число сгибов — после этого появятся линии.
        </p>
        <p v-else class="fold-editor-hint">
          Линии лица можно перетаскивать мышью или пальцем, а у выбранной линии — двигать стрелками (шаг 0,5 мм, панель не меньше 5 мм). Оборот пересчитывается сам.
        </p>
        <p v-if="editBlocked" class="fold-editor-error" role="alert">{{ layout.edit_blocked_reason || "Правка сгиба недоступна." }}</p>

        <div class="fold-editor-sides" :class="{ single: sides.length === 1 }">
          <figure v-for="item in sides" :key="item.key" class="fold-editor-side" :data-side="item.key">
            <figcaption>{{ item.label }}<small v-if="item.key === 'back' && faceLines"> · пересчитан по лицу</small></figcaption>
            <div class="fold-editor-stage" :style="aspect(item.side)">
              <PreviewImage v-if="item.side.base_url" :src="item.side.base_url" :alt="`${item.label}: база превью`" :eager="true" />
              <FoldOverlay
                v-if="showLines"
                :side="item.side"
                :lines="linesFor(item.key)"
                :editable="item.key === 'face' && !editBlocked"
                :label="`Разметка сгиба: ${item.label.toLowerCase()}`"
                @update:lines="onFaceLines"
              />
            </div>
          </figure>
          <p v-if="!sides.length" class="fold-editor-prompt">Нет базовых превью сторон: перепроверьте заказ.</p>
        </div>

        <p v-if="error" class="fold-editor-error" role="alert">{{ error }}</p>

        <footer class="fold-editor-actions">
          <button type="button" class="ghost fold-reset" :disabled="busy || editBlocked" title="Вернуть ось, тип и линии, рассчитанные автоматически" @click="reset">Сбросить (авто)</button>
          <span class="fold-editor-spacer"></span>
          <button type="button" class="ghost fold-cancel" :disabled="saving" @click="close">Отмена</button>
          <button type="button" class="primary fold-save" :disabled="!canSave" @click="save">{{ saving ? "Сохранение…" : "Сохранить" }}</button>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style>
.fold-editor-backdrop{position:fixed;z-index:110;inset:0;display:grid;place-items:center;padding:20px;background:rgba(9,14,24,.72)}
.fold-editor{display:grid;gap:10px;width:min(1200px,96vw);max-height:94vh;overflow:auto;padding:16px 18px;border-radius:12px;background:var(--surface);color:var(--ink);box-shadow:var(--shadow)}
.fold-editor-head{display:flex;align-items:center;justify-content:space-between;gap:12px}
.fold-editor-head h2{margin:0;font-size:16px}
.fold-editor-controls{display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px}
.fold-editor-axis{display:inline-flex;border:1px solid var(--line-strong);border-radius:8px;overflow:hidden}
.fold-axis-button{padding:6px 10px;border:0;border-right:1px solid var(--line);background:var(--surface-2);color:var(--ink);font:inherit;font-size:12px;cursor:pointer}
.fold-axis-button:last-child{border-right:0}
.fold-axis-button.active{background:var(--blue-bg);color:var(--brand-ink);font-weight:800}
.fold-editor-field{display:inline-flex;align-items:center;gap:6px;font-size:12px}
.fold-editor-field span{color:var(--muted)}
.fold-editor-check{display:inline-flex;align-items:center;gap:6px;font-size:12px;cursor:pointer}
.fold-editor-status{color:var(--muted);font-size:11px}
.fold-editor-hint,.fold-editor-prompt{margin:0;color:var(--muted);font-size:12px}
.fold-editor-prompt{padding:8px 10px;border-radius:8px;background:var(--amber-bg);color:var(--amber-ink);font-weight:700}
.fold-editor-error{margin:0;padding:8px 10px;border-radius:8px;background:var(--red-bg);color:var(--red-ink);font-size:12px}
.fold-editor-sides{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:14px}
.fold-editor-sides.single{grid-template-columns:minmax(0,1fr)}
.fold-editor-side{min-width:0;margin:0}
.fold-editor-side figcaption{margin-bottom:6px;color:var(--muted);font-size:10px;font-weight:850;letter-spacing:.08em;text-transform:uppercase}
.fold-editor-stage{position:relative;width:100%;max-height:64vh;background:repeating-conic-gradient(var(--surface-4) 0 25%,var(--surface-3) 0 50%) 0/16px 16px;border-radius:6px;overflow:hidden}
.fold-editor-stage .preview-loader{position:absolute;inset:0;width:100%;height:100%}
.fold-editor-stage .preview-loader img{display:block;width:100%;height:100%;object-fit:contain}
.fold-editor-actions{display:flex;align-items:center;gap:10px}
.fold-editor-spacer{flex:1}
@media(max-width:760px){.fold-editor-sides{grid-template-columns:minmax(0,1fr)}}
</style>
