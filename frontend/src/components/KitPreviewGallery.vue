<script setup>
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from "vue";
import { orderIdentity } from "../stores/orderIdentity.js";
import PreviewImage from "./PreviewImage.vue";
import { fullPreviewUrl, previewSides } from "./previewSides.js";

// kitList — комплекты в порядке дашборда ([{ main_id, size }]): по ним колесо мыши переходит
// от последнего макета комплекта к следующему и обратно. mainId — комплект, из которого открыли.
// unit="order": та же галерея для одиночных заказов — «комплект» списка тогда один заказ
// (kitList — заказы страницы, loadOrders(id) отдаёт [заказ]), «Поз.» не показывается.
const props = defineProps({
  initial: Object, loadOrders: Function, size: Number, mainId: [String, Number],
  kitList: { type: Array, default: () => [] },
  unit: { type: String, default: "kit" },
});
const singleOrder = computed(() => props.unit === "order");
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
// Колесо: шаг на каждые WHEEL_STEP_DELTA прокрутки, не чаще раза в WHEEL_LOCK_MS; на краю комплекта
// переход к соседнему — только после паузы в прокрутке (иначе один жест или инерция трекпада
// перелистнули бы сразу несколько комплектов).
const WHEEL_STEP_DELTA = 40;
const WHEEL_LOCK_MS = 150;
const KIT_EDGE_PAUSE_MS = 350;

const slides = shallowRef(openingSlide ? [openingSlide] : []);
const index = ref(0);
const kitMain = ref(String(props.mainId ?? ""));
const switching = ref(false);
const notice = ref("");
const state = ref("loading");
const warm = ref(false);
const dialog = ref(null);
const closeButton = ref(null);
const current = computed(() => slides.value[index.value]);
const kitPosition = computed(() => props.kitList.findIndex((kit) => String(kit.main_id) === kitMain.value));
const kitSize = computed(() => Number(props.kitList[kitPosition.value]?.size ?? props.size) || 0);
const visibleSlides = computed(() => {
  if (!current.value) return [];
  const neighbors = state.value === "ready" && warm.value
    ? [slides.value[index.value + 1], slides.value[index.value - 1]]
    : [];
  return [current.value, ...neighbors.filter(Boolean)];
});

function buildSlides(orders, withOpening) {
  return orders.flatMap((order) => {
    const version = order.fold_layout?.version;
    const orderSlides = previewSides(order.files || order.file_results || [], version)
      .filter(({ file }) => file && (file.full_preview_url || file.preview_url || file.thumbnail_url || file.preview_path || file.preview_paths?.length))
      .map(({ side, file }) => slideFor(order, { side, filename: file.filename ?? file.name, src: fullPreviewUrl(file, version) }))
      .filter(({ src }) => src);
    if (withOpening && orderIdentity(order) === orderIdentity(props.initial.order)) {
      // В раскрытом заказе уже может быть свежее локальное превью TIFF.
      const otherSides = orderSlides.filter(({ key }) => key !== openingSlide.key);
      const selected = { ...openingSlide, position: order.kit?.position ?? openingSlide.position };
      return selected.side === "face" ? [selected, ...otherSides] : [...otherSides, selected];
    }
    return orderSlides;
  });
}

async function loadGallery() {
  closeButton.value.focus();
  state.value = "loading";
  try {
    const orders = await props.loadOrders(kitMain.value);
    const entries = buildSlides(orders, Boolean(openingSlide));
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

// Переход к соседнему комплекту: комплекты без превью пропускаются; текущий остаётся на экране,
// пока грузится следующий. Вперёд открывается первый макет, назад — последний.
async function switchKit(direction) {
  if (switching.value || state.value !== "ready" || kitPosition.value < 0) return;
  switching.value = true;
  notice.value = "";
  try {
    for (let at = kitPosition.value + direction; at >= 0 && at < props.kitList.length; at += direction) {
      const id = String(props.kitList[at].main_id);
      const entries = buildSlides(await props.loadOrders(id), false);
      if (!entries.length) continue;
      kitMain.value = id;
      slides.value = entries;
      index.value = direction > 0 ? 0 : entries.length - 1;
      warm.value = false;
      return;
    }
  } catch {
    notice.value = singleOrder.value ? "Не удалось загрузить соседний заказ." : "Не удалось загрузить соседний комплект.";
  } finally {
    switching.value = false;
  }
}

function canStep(delta) {
  const target = index.value + delta;
  return state.value === "ready" && target >= 0 && target < slides.value.length;
}

function step(delta) {
  if (canStep(delta)) {
    index.value += delta;
    notice.value = "";
  }
}

let wheelAccum = 0;
let wheelAt = 0;
let wheelStepAt = 0;
function onWheel(event) {
  if (event.ctrlKey || event.metaKey) return;
  event.preventDefault();
  const now = performance.now();
  const pause = now - wheelAt;
  wheelAt = now;
  if (state.value !== "ready" || switching.value || !event.deltaY) return;
  if (pause > 200) wheelAccum = 0;
  if (now - wheelStepAt < WHEEL_LOCK_MS) return;
  wheelAccum += event.deltaY * (event.deltaMode === 1 ? 33 : event.deltaMode === 2 ? 400 : 1);
  if (Math.abs(wheelAccum) < WHEEL_STEP_DELTA) return;
  const direction = wheelAccum > 0 ? 1 : -1;
  wheelAccum = 0;
  if (canStep(direction)) {
    wheelStepAt = now;
    step(direction);
  } else if (pause >= KIT_EDGE_PAUSE_MS) {
    wheelStepAt = now;
    // После перехода инерция прокрутки не должна сразу листать уже новый комплект.
    switchKit(direction).then(() => { wheelStepAt = performance.now() + 300; });
  }
}

function onTab(event) {
  const buttons = [...dialog.value.querySelectorAll("button:not(:disabled)")].filter((button) => !button.closest("[hidden]"));
  const boundary = event.shiftKey ? buttons[0] : buttons.at(-1);
  if (document.activeElement === boundary || !buttons.includes(document.activeElement)) {
    event.preventDefault();
    (event.shiftKey ? buttons.at(-1) : buttons[0])?.focus();
  }
}

function onKeydown(event) {
  if (!["Escape", "ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  event.stopPropagation();
  if (event.key === "Escape") emit("close");
  else step(event.key === "ArrowLeft" ? -1 : 1);
}

onMounted(() => {
  window.addEventListener("keydown", onKeydown, true);
  loadGallery();
});
onBeforeUnmount(() => window.removeEventListener("keydown", onKeydown, true));
</script>

<template>
  <Teleport to="body">
    <div
      ref="dialog"
      class="lightbox kit-preview-lightbox"
      role="dialog"
      aria-modal="true"
      :aria-label="singleOrder ? 'Превью заказа' : 'Превью комплекта'"
      @click.self="emit('close')"
      @keydown.tab="onTab"
      @wheel="onWheel"
    >
      <div class="kit-preview-stage" @click.self="emit('close')">
        <div v-for="slide in visibleSlides" :key="slide.key" class="kit-preview-slide" :hidden="slide !== current">
          <PreviewImage :src="slide.src" :alt="slide.filename || ''" :eager="true" @load="warm = true" />
        </div>
        <p v-if="!current && state === 'ready'" role="status">У заказов комплекта пока нет превью.</p>
      </div>
      <footer class="kit-preview-toolbar">
        <button type="button" class="button secondary small" aria-label="Предыдущий макет" :aria-disabled="!canStep(-1)" @click="step(-1)">←</button>
        <div v-if="current || state !== 'ready'" class="kit-preview-caption" aria-live="polite">
          <strong v-if="current">№ {{ current.orderNumber }} · {{ current.side === "face" ? "Лицо" : "Оборот" }}</strong>
          <small v-if="state === 'loading' || switching" role="status">{{ singleOrder ? "Загружаем заказ…" : "Загружаем комплект…" }}</small>
          <small v-else-if="state === 'error'" role="alert">
            {{ singleOrder ? "Не удалось загрузить заказ." : "Не удалось загрузить комплект." }}
            <button type="button" class="button secondary small" @click="loadGallery">Повторить</button>
          </small>
          <small v-else-if="current">
            <template v-if="kitList.length > 1 && kitPosition >= 0">{{ singleOrder ? "Заказ" : `Комплект ${kitMain}` }} ({{ kitPosition + 1 }}/{{ kitList.length }}) · </template>Макет {{ index + 1 }} из {{ slides.length }}<template v-if="!singleOrder && current.position != null"> · Поз. {{ current.position }}/{{ kitSize }}</template>
          </small>
          <small v-if="notice" role="alert">{{ notice }}</small>
        </div>
        <button type="button" class="button secondary small" aria-label="Следующий макет" :aria-disabled="!canStep(1)" @click="step(1)">→</button>
        <button ref="closeButton" type="button" class="button secondary small" aria-label="Закрыть просмотр" @click="emit('close')">✕</button>
      </footer>
    </div>
  </Teleport>
</template>

<style scoped>
.kit-preview-lightbox {
  grid-template-rows: minmax(0, 1fr) auto;
  grid-template-columns: minmax(0, 1fr);
  gap: 8px;
  padding: clamp(8px, 1.5vw, 18px);
  color: #fff;
}
.kit-preview-stage {
  position: relative;
  display: grid;
  place-items: center;
  align-self: stretch;
  justify-self: stretch;
  overflow: hidden;
}
.kit-preview-slide { position: absolute; inset: 0; pointer-events: none; }
.kit-preview-slide :deep(.preview-loader) {
  width: 100%;
  height: 100%;
  max-width: none;
  max-height: none;
  grid-template: minmax(0, 1fr) / minmax(0, 1fr);
}
.kit-preview-slide :deep(.preview-loader img) {
  width: auto;
  height: auto;
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
  pointer-events: auto;
}
.kit-preview-slide :deep(.preview-load-retry) { pointer-events: auto; }
.kit-preview-toolbar {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: 9px;
  background: var(--surface);
  color: var(--ink);
}
.kit-preview-caption {
  display: grid;
  min-width: 0;
  padding-inline: 4px;
  text-align: center;
  font-size: 12px;
  overflow-wrap: anywhere;
}
.kit-preview-caption small { color: var(--muted); }
.kit-preview-toolbar > .button { flex: none; min-width: 32px; }
.kit-preview-toolbar .button[aria-disabled=true] { opacity: .45; cursor: default; }
</style>
