<script setup>
import { computed, onMounted, ref, shallowRef } from "vue";
import { orderIdentity } from "../stores/orderIdentity.js";
import PreviewImage from "./PreviewImage.vue";
import { fullPreviewUrl, previewSides } from "./previewSides.js";

const props = defineProps({ initial: Object, loadOrders: Function, size: Number });
const emit = defineEmits(["close"]);

function slideFor(order, preview) {
  return {
    ...preview,
    key: JSON.stringify([orderIdentity(order), preview.side]),
    orderNumber: order.order_id ?? order.id,
    position: order.kit?.position,
  };
}

const openingSlide = props.initial && slideFor(props.initial.order, props.initial.preview);
const slides = shallowRef(openingSlide ? [openingSlide] : []);
const index = ref(0);
const state = ref("loading");
const warm = ref(false);
const dialog = ref(null);
const closeButton = ref(null);
const current = computed(() => slides.value[index.value]);
const visibleSlides = computed(() => {
  if (!current.value) return [];
  const neighbors = state.value === "ready" && warm.value
    ? [slides.value[index.value + 1], slides.value[index.value - 1]]
    : [];
  return [current.value, ...neighbors.filter(Boolean)];
});

async function loadGallery() {
  closeButton.value.focus();
  state.value = "loading";
  try {
    const orders = await props.loadOrders();
    const entries = orders.flatMap((order) => {
      const version = order.fold_layout?.version;
      const orderSlides = previewSides(order.files || order.file_results || [], version)
        .filter(({ file }) => file && (file.full_preview_url || file.preview_url || file.thumbnail_url || file.preview_path || file.preview_paths?.length))
        .map(({ side, file }) => slideFor(order, { side, filename: file.filename ?? file.name, src: fullPreviewUrl(file, version) }))
        .filter(({ src }) => src);
      if (openingSlide && orderIdentity(order) === orderIdentity(props.initial.order)) {
        // В раскрытом заказе уже может быть свежее локальное превью TIFF.
        const otherSides = orderSlides.filter(({ key }) => key !== openingSlide.key);
        const selected = { ...openingSlide, position: order.kit?.position ?? openingSlide.position };
        return selected.side === "face" ? [selected, ...otherSides] : [...otherSides, selected];
      }
      return orderSlides;
    });
    if (openingSlide) {
      const start = entries.findIndex(({ key }) => key === openingSlide.key);
      if (start < 0) entries.unshift(openingSlide);
      index.value = Math.max(0, start);
    }
    slides.value = entries;
    state.value = "ready";
  } catch {
    state.value = "error";
  }
}

function canStep(delta) {
  const target = index.value + delta;
  return state.value === "ready" && target >= 0 && target < slides.value.length;
}

function step(delta) {
  if (canStep(delta)) index.value += delta;
}

function onTab(event) {
  const buttons = [...dialog.value.querySelectorAll("button:not(:disabled)")].filter((button) => !button.closest("[hidden]"));
  const boundary = event.shiftKey ? buttons[0] : buttons.at(-1);
  if (document.activeElement === boundary || !buttons.includes(document.activeElement)) {
    event.preventDefault();
    (event.shiftKey ? buttons.at(-1) : buttons[0])?.focus();
  }
}

onMounted(loadGallery);
</script>

<template>
  <Teleport to="body">
    <div
      ref="dialog"
      class="lightbox kit-preview-lightbox"
      role="dialog"
      aria-modal="true"
      aria-label="Превью комплекта"
      @click.self="emit('close')"
      @keydown.esc.stop.prevent="emit('close')"
      @keydown.left.stop.prevent="step(-1)"
      @keydown.right.stop.prevent="step(1)"
      @keydown.tab="onTab"
    >
      <header class="kit-preview-bar">
        <div aria-live="polite">
          <strong v-if="current">№ {{ current.orderNumber }} · {{ current.side === "face" ? "Лицо" : "Оборот" }}</strong>
          <strong v-else>Превью комплекта</strong>
          <small v-if="current?.position != null">Позиция {{ current.position }}/{{ size }}</small>
        </div>
        <button ref="closeButton" type="button" class="button secondary small" aria-label="Закрыть просмотр" @click="emit('close')">✕</button>
      </header>
      <div class="kit-preview-stage" @click.self="emit('close')">
        <div v-for="slide in visibleSlides" :key="slide.key" class="kit-preview-slide" :hidden="slide !== current">
          <PreviewImage :src="slide.src" :alt="slide.filename || ''" :eager="true" @load="warm = true" />
        </div>
        <p v-if="!current && state === 'ready'" role="status">У заказов комплекта пока нет превью.</p>
      </div>
      <footer class="kit-preview-bar kit-preview-navigation">
        <button type="button" class="button secondary small" aria-label="Предыдущий макет" :aria-disabled="!canStep(-1)" @click="step(-1)">←</button>
        <span v-if="state === 'loading'" role="status">Загружаем комплект…</span>
        <span v-else-if="state === 'error'" role="alert">
          Не удалось загрузить комплект.
          <button type="button" class="button secondary small" @click="loadGallery">Повторить</button>
        </span>
        <span v-else-if="current" aria-live="polite">Макет {{ index + 1 }} из {{ slides.length }}</span>
        <button type="button" class="button secondary small" aria-label="Следующий макет" :aria-disabled="!canStep(1)" @click="step(1)">→</button>
      </footer>
    </div>
  </Teleport>
</template>

<style scoped>
.kit-preview-lightbox{grid-template-rows:auto minmax(0,1fr) auto;gap:8px;padding:clamp(8px,2vw,24px);color:#fff}
.kit-preview-bar{display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;max-width:94vw;padding:8px 12px;border:1px solid var(--line);border-radius:9px;background:var(--surface);color:var(--ink)}
.kit-preview-bar small{margin-inline-start:10px;color:var(--muted)}
.kit-preview-navigation{justify-content:center;text-align:center}
.kit-preview-navigation .button[aria-disabled=true]{opacity:.45;cursor:default}
.kit-preview-stage,.kit-preview-slide{display:grid;place-items:center;width:100%;height:100%;min-height:0}
.kit-preview-slide[hidden]{display:none}
.kit-preview-slide :deep(.preview-loader){width:100%;height:100%;max-height:100%}
.kit-preview-slide :deep(img){max-height:100%;min-height:0}
</style>
