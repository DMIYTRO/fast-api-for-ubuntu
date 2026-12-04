<script setup>
import { computed, ref } from "vue";
import PreviewImage from "./PreviewImage.vue";
import FoldEditor from "./FoldEditor.vue";
import { fullPreviewUrl, previewSides, thumbnailUrl } from "./previewSides.js";

// order/runId нужны кнопке «Сгиб…» (fold_layout заказа) и перезагрузке превью после правки сгиба.
const props = defineProps({ files: Array, openKitPreview: Function, hasProductionPdf: { type: Boolean, default: false }, order: { type: Object, default: null }, runId: { type: String, default: "" } });
// fold-saved(order) — сервер сохранил раскладку сгиба и вернул обновлённый заказ.
const emit = defineEmits(["retry-layered-tiff", "fold-saved"]);
const zoomed = ref(null);
const rotation = ref({});
const foldEditorOpen = ref(false);

const foldLayout = computed(() => {
  const layout = props.order?.fold_layout;
  return layout && typeof layout === "object" ? layout : null;
});
const foldOrderId = computed(() => String(props.order?.aggregate_id ?? props.order?.order_id ?? props.order?.id ?? ""));
const foldEditable = computed(() => Boolean(foldLayout.value) && foldLayout.value.editable !== false && Boolean(props.runId) && Boolean(foldOrderId.value));
const foldButtonTitle = computed(() => {
  if (!foldLayout.value) return "";
  if (foldLayout.value.editable === false) return foldLayout.value.edit_blocked_reason || "Правка сгиба недоступна";
  if (foldLayout.value.needs_confirmation) return "Тип сгиба не распознан: выберите тип и проверьте линии";
  return "Изменить ось, тип и положение линий сгиба";
});
// Версия раскладки в URL превью: после сохранения перерисованные превью загружаются заново.
const foldVersion = computed(() => {
  const version = foldLayout.value?.version;
  return version != null && version !== "" ? String(version) : "";
});
function openFoldEditor() { if (foldEditable.value) foldEditorOpen.value = true; }
function onFoldSaved(order) { if (order) emit("fold-saved", order); }

const bySide = computed(() => previewSides(props.files || [], foldVersion.value));
const previewUrl = (file) => thumbnailUrl(file, foldVersion.value);
const zoomUrl = (file) => fullPreviewUrl(file, foldVersion.value);

function openPreview(event, side, file) {
  if (props.openKitPreview) {
    props.openKitPreview(props.order, { side, filename: file.filename, src: zoomUrl(file) }, event.currentTarget);
    return;
  }
  zoomed.value = file;
}

// У битого файла размеров нет: пустой лист A4 на месте превью.
const brokenSheet = { aspectRatio: "210 / 297", height: "100%", width: "auto" };

function rotate(file) { rotation.value[file.id] = ((rotation.value[file.id] || 0) + 90) % 360; }
function imageTransform(file) {
  const angle = rotation.value[file.id] || 0;
  const scale = angle % 180 ? 0.55 : 1;
  return `rotate(${angle}deg) scale(${scale})`;
}


</script>

<template>
  <div class="preview-pair" :class="{ single: bySide.length === 1 }">
    <div v-for="({ side, file, missing, aspect }, index) in bySide" :key="`${side}:${file?.id || 'none'}`" class="preview-cell" :class="{ 'preview-cell-missing': missing }">
      <div class="preview-label">
        <b>{{ side === "face" ? "Face" : "Back" }}</b>
        <span class="preview-label-actions">
          <button
            v-if="index === 0 && foldLayout"
            type="button"
            class="preview-fold-button"
            :class="{ attention: foldLayout.needs_confirmation }"
            :disabled="!foldEditable"
            :title="foldButtonTitle"
            @click.stop="openFoldEditor"
          >Сгиб…</button>
          <button v-if="file" title="Повернуть" @click="rotate(file)">↻</button>
        </span>
      </div>
      <div v-if="file && previewUrl(file)" class="preview-image" role="button" tabindex="0" :aria-label="`Открыть подробное превью: ${file.filename}`" @click="openPreview($event, side, file)" @keydown.enter.self.prevent="openPreview($event, side, file)" @keydown.space.self.prevent="openPreview($event, side, file)">
        <PreviewImage
          :key="`${file.id}:${previewUrl(file)}:${file.preview_paths?.join(',') || ''}`"
          :src="previewUrl(file)"
          :alt="`${side}: ${file.filename}`"
          :style="{ transform: imageTransform(file) }"
          :process-on-retry="Boolean(file.layered_tiff_export_url)"
          :processing="Boolean(file.layered_tiff_export_processing)"
          :retry-label="file.layered_tiff_export_error ? 'Повторить создание PDF' : 'Повторить загрузку'"
          @retry="emit('retry-layered-tiff', file)"
        />
      </div>
      <small v-if="file?.layered_tiff_export_error" class="preview-export-error" role="alert">{{ file.layered_tiff_export_error }}</small>
      <a v-if="file?.layered_tiff_export_pdf_url" class="preview-export-pdf-link" :href="file.layered_tiff_export_pdf_url" target="_blank">Открыть сгенерированный PDF ↗</a>
      <div v-if="file?.broken" class="preview-image preview-missing preview-broken" role="img" :aria-label="`Битый файл — превью нет: ${file.filename}`">
        <div class="preview-missing-sheet" :style="brokenSheet"><span>Битый файл — превью нет</span></div>
      </div>
      <div v-else-if="missing" class="preview-image preview-missing" role="img" :aria-label="`Нет файла ${side}`">
        <div class="preview-missing-sheet" :style="aspect"><span>Нет файла {{ side }}</span></div>
      </div>
      <div v-else-if="!file && !props.hasProductionPdf" class="preview-empty">Нет файла</div>
      <div v-else-if="file && !previewUrl(file) && !props.hasProductionPdf" class="preview-empty">Превью создается...</div>
      <div v-if="file" class="preview-filename" :title="file.filename">{{ file.filename }}</div>
    </div>
  </div>
  <Teleport to="body">
    <div v-if="zoomed" class="lightbox" @click.self="zoomed = null">
      <button class="icon-button" @click="zoomed = null">✕</button>
      <PreviewImage :src="zoomUrl(zoomed)" :alt="zoomed.filename" :eager="true" />
    </div>
  </Teleport>
  <FoldEditor
    v-if="foldEditorOpen && foldLayout"
    :run-id="runId"
    :order-id="foldOrderId"
    :layout="foldLayout"
    :title="`заказ № ${order?.order_id ?? order?.id ?? ''}`"
    @saved="onFoldSaved"
    @close="foldEditorOpen = false"
  />
</template>

<style>
.preview-label-actions{display:inline-flex;align-items:center;gap:6px}
.preview-label .preview-fold-button{padding:2px 7px;font-size:10px;font-weight:800;letter-spacing:.04em;color:var(--ink)}
.preview-label .preview-fold-button.attention{background:var(--amber-bg);color:var(--amber-ink)}
.preview-label .preview-fold-button:disabled{opacity:.55;cursor:not-allowed}
</style>
