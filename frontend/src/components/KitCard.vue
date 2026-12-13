<script setup>
import { computed, nextTick, ref, watch } from "vue";
import { useKitsStore } from "../stores/kits.js";
import { useChecksStore } from "../stores/checks.js";
import { orderIdentity } from "../stores/orderIdentity.js";
import RunOrderCard from "./RunOrderCard.vue";
import KitComment from "./KitComment.vue";
import SourceTypeIcons from "./SourceTypeIcons.vue";
import KitPreviewGallery from "./KitPreviewGallery.vue";
import { fullPreviewUrl, previewSides } from "./previewSides.js";
import { actionResultView } from "./actionResult.js";
import {
  KIT_FILTERS, KIT_PAGE_SIZE, kitFilterCount, kitStatusLabel, mainIssue, orderLabel, orderThumbnails, plural,
} from "./kitCard.js";

// Головная карточка комплекта Sborka: сводка, таблица заказов по 20; щелчок по строке раскрывает
// под ней обычную карточку заказа (превью грузятся только у раскрытой).
const props = defineProps({ summary: { type: Object, required: true }, runId: { type: String, default: "" }, reasons: { type: Array, default: () => [] } });
// kit-action(action, mainId): «print» | «reject» — дашборд выбирает заказы и открывает диалоги ActionBar.
const emit = defineEmits(["kit-action"]);
const kits = useKitsStore();
const checks = useChecksStore();
const showMissing = ref(false);
const commentOpen = ref(false);
const root = ref(null);
const gallery = ref(null);
let galleryTrigger;

const main = computed(() => String(props.summary.main_id));
// Живая сводка из стора (перечитывается по событиям запуска).
const kit = computed(() => kits.summaryOf(main.value) || props.summary);
const view = computed(() => kits.viewOf(main.value));
const page = computed(() => kits.pageOf(main.value));
const items = computed(() => page.value?.items || []);
const totalPages = computed(() => page.value?.total_pages || 1);
const size = computed(() => Number(kit.value.size) || 0);
const active = computed(() => Number(kit.value.active) || 0);
// Фактически в проверке / ожидается по Sborka (sets_array).
const present = computed(() => Number(kit.value.present ?? active.value) || 0);
const indicatorTitle = computed(() => `В проверке ${present.value} из ${size.value} заказов комплекта. `
  + (kit.value.incomplete ? `${missingTitle.value}. Нажмите, чтобы показать список. ` : "")
  + "Печать и возврат главного заказа Sborka применяет ко всему комплекту.");
const missingIds = computed(() => (kit.value.missing_ids || []).map(String));
const missingTitle = computed(() => `Нет в этой проверке: ${missingIds.value.join(", ") || "—"}`);
const counts = computed(() => kit.value.counts || {});
// Заказы комплекта, ещё не обработанные (только во время проверки, kit-groups?settled_only).
const pendingCount = computed(() => Number(kit.value.pending) || 0);
const printTitle = computed(() => (pendingCount.value
  ? `В комплекте ${pendingCount.value} в обработке: комплект уходит в печать только целиком, дождитесь окончания проверки`
  : printableCount.value ? "Отправить в печать зелёные и жёлтые заказы комплекта" : "В комплекте нет заказов, готовых к печати"));
const printableCount = computed(() => ["passed", "completed", "warning"].reduce((sum, key) => sum + (Number(counts.value[key]) || 0), 0));
const handedOff = computed(() => (Number(counts.value.accepted_for_print) || 0) + (Number(counts.value.returned_for_rework) || 0));
const statusClass = computed(() => `status-${kit.value.status || "detected"}`);
const filterChips = computed(() => KIT_FILTERS
  .map(([key, label]) => ({ key, label, count: kitFilterCount(kit.value, key) }))
  .filter((chip) => chip.key === "all" || chip.count > 0 || view.value.filter === chip.key));
const rangeText = computed(() => {
  const total = page.value?.total || 0;
  if (!total) return "";
  const start = (view.value.page - 1) * KIT_PAGE_SIZE + 1;
  return `${start}–${start + items.value.length - 1} из ${total}`;
});
const pageNumbers = computed(() => {
  const count = totalPages.value;
  const current = view.value.page;
  if (count <= 9) return Array.from({ length: count }, (_, index) => index + 1);
  const numbers = new Set([1, count, current - 1, current, current + 1].filter((value) => value >= 1 && value <= count));
  return [...numbers].sort((a, b) => a - b);
});
const allPageSelected = computed(() => items.value.length > 0 && items.value.every((item) => checks.selected.includes(orderIdentity(item))));

const idOf = (item) => String(item.aggregate_id ?? item.order_id ?? item.id);
const positionOf = (item) => item.kit?.position ?? (kits.members[main.value] || []).find((member) => String(member.aggregate_id) === idOf(item))?.position;
const isMain = (item) => String(item.order_id ?? item.id) === main.value;
const rowClass = (item) => {
  const issue = mainIssue(item);
  return [`row-${issue.severity || "ok"}`, { open: view.value.expandedId === idOf(item) }];
};
const actionOutcome = computed(() => kits.actionOutcome(main.value));
// Неудачный итог «В печать» / «Вернуть» заказа в строке таблицы.
const failedResult = (item) => {
  const view = actionResultView(checks.actionResults[orderIdentity(item)]);
  return view && (view.tone === "error" || view.tone === "attention") ? view : null;
};
// Раскрытый заказ для OrderCard: итог действия комплекта хранится в checks.actionResults,
// а заказы комплекта не входят в checks.orders — подставляем его, как у одиночной карточки.
const openOrder = computed(() => {
  const item = items.value.find((entry) => idOf(entry) === view.value.expandedId);
  if (!item) return null;
  const result = checks.actionResults[orderIdentity(item)];
  return result ? { ...item, action_result: result } : item;
});

// Раскрытый заказ появляется под своей строкой, часто ниже видимой области: подводим строку
// к верху экрана (под липкую шапку, см. scroll-margin-top у .kit-row) и переносим фокус на карточку.
watch(() => view.value.expandedId, async (id) => {
  if (!id) return;
  await nextTick();
  const card = root.value?.querySelector(".kit-full");
  const row = [...(root.value?.querySelectorAll(".kit-row[data-order]") || [])].find((node) => node.dataset.order === id);
  if (!card || !row) return;
  const calm = typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (typeof row.scrollIntoView === "function") row.scrollIntoView({ block: "start", behavior: calm ? "auto" : "smooth" });
  card.focus({ preventScroll: true });
});

function openKitPreview(order, preview, trigger) {
  galleryTrigger = trigger;
  gallery.value = { initial: order ? { order, preview } : null };
}

function openThumbnail(order, side, trigger) {
  const version = order.fold_layout?.version;
  const file = previewSides(order.files || order.file_results || [], version).find((entry) => entry.side === side)?.file;
  if (file) openKitPreview(order, { side, filename: file.filename, src: fullPreviewUrl(file, version) }, trigger);
}

async function closeGallery() {
  gallery.value = null;
  const trigger = galleryTrigger;
  galleryTrigger = null;
  await nextTick();
  (trigger?.isConnected ? trigger : root.value?.querySelector(".kit-preview-open"))?.focus({ preventScroll: true });
}

watch(() => [props.runId, main.value], () => {
  if (gallery.value) closeGallery();
});

function onRowClick(event, item) {
  if (event.target.closest("button, input, a, label")) return;
  kits.expand(main.value, idOf(item));
}
// Главный заказ тянет за собой весь комплект (все страницы), остальные переключаются по одному.
// Тот же выбор и у чекбокса раскрытой карточки заказа (RunOrderCard): 26320214 (03.12)
// ушёл в печать один, потому что чекбокс карточки выбирал только главный заказ.
function toggleOrderSelection(item) {
  return toggleRowSelection(item, { target: { checked: !checks.selected.includes(orderIdentity(item)) } });
}
async function toggleRowSelection(item, event) {
  if (!isMain(item)) return checks.toggle(item);
  const select = event.target.checked;
  if (select !== checks.selected.includes(orderIdentity(item))) checks.toggle(item);
  try {
    await kits.setKitSelection(main.value, select);
  } catch {
    view.value.note = { kind: "bad", text: "Не удалось выбрать весь комплект. Попробуйте ещё раз." };
  }
}
function togglePageSelection() {
  const select = !allPageSelected.value;
  for (const item of items.value) {
    if (checks.selected.includes(orderIdentity(item)) !== select) checks.toggle(item);
  }
}
</script>

<template>
  <article ref="root" class="order-card kit-card" :class="`order-${kit.status || 'detected'}`" :data-kit="main">
    <header class="order-head kit-head">
      <div>
        <p class="eyebrow">Комплект · {{ size }} {{ plural(size, "заказ", "заказа", "заказов") }}</p>
        <h3>№ {{ main }}</h3>
        <small>Клиент {{ kit.customer_id || "—" }} · главный заказ {{ main }}</small>
      </div>
      <div class="order-meta kit-meta">
        <button v-if="kit.incomplete" type="button" class="kit-indicator kit-indicator-short" :title="indicatorTitle" :aria-label="indicatorTitle" :aria-expanded="showMissing" @click="showMissing = !showMissing">Комплект {{ present }}/{{ size }}</button>
        <span v-else class="kit-indicator" :title="indicatorTitle" :aria-label="indicatorTitle">Комплект {{ present }}/{{ size }}</span>
        <span v-if="pendingCount" class="kit-indicator kit-pending" role="status" :title="`Заказов комплекта ещё в обработке: ${pendingCount}`">в обработке {{ pendingCount }}</span>
        <span v-if="kit.format">Формат <b>{{ kit.format }}</b></span>
        <span>В проверке <b>{{ kit.present ?? active }}</b></span>
        <span v-if="handedOff">Решено <b>{{ handedOff }}</b></span>
      </div>
      <div class="order-head-actions">
        <button type="button" class="button danger small" @click="emit('kit-action', 'reject', main)">Вернуть комплект</button>
        <button type="button" class="button success small" :disabled="!printableCount || pendingCount > 0" :title="printTitle" @click="emit('kit-action', 'print', main)">В печать · {{ printableCount }}</button>
        <span class="order-status" :class="statusClass">{{ kitStatusLabel(kit.status) }}</span>
      </div>
    </header>
    <div v-if="showMissing && kit.incomplete" class="kit-missing" role="note">
      <b>Нет в этой проверке ({{ missingIds.length }}):</b> {{ missingIds.join(", ") }}
    </div>

    <div class="kit-summary">
      <div class="kit-chips" role="group" aria-label="Фильтр заказов комплекта">
        <button v-for="chip in filterChips" :key="chip.key" type="button" class="kit-chip" :class="`chip-${chip.key}`" :aria-pressed="view.open && view.filter === chip.key" @click="kits.setFilter(main, chip.key)">{{ chip.label }}<b>{{ chip.count }}</b></button>
      </div>
      <button v-if="active" type="button" class="button secondary small kit-preview-open" @click="openKitPreview(null, null, $event.currentTarget)">Превью комплекта</button>
      <button type="button" class="kit-link kit-comment-toggle" :aria-expanded="commentOpen" @click="commentOpen = !commentOpen">Комментарий для комплекта</button>
      <button type="button" class="kit-toggle" :class="{ open: view.open }" :aria-expanded="view.open" @click="kits.toggleOpen(main)">
        <svg class="kit-toggle-icon" viewBox="0 0 20 20" aria-hidden="true"><path d="M5.5 8 10 12.5 14.5 8" /></svg>
        <span>{{ view.open ? "Свернуть заказы" : "Показать заказы" }}</span>
        <b v-if="!view.open">{{ kit.present ?? active }}</b>
      </button>
    </div>
    <KitComment v-if="commentOpen" :main-id="main" :reasons="reasons" :total="active" />
    <div v-if="actionOutcome" class="kit-note kit-action-outcome" :class="actionOutcome.tone === 'ok' ? 'note-ok' : 'note-bad'" :role="actionOutcome.tone === 'ok' ? 'status' : 'alert'">
      <span class="kit-outcome-lines"><span v-for="line in actionOutcome.lines" :key="line">{{ line }}</span></span>
      <button type="button" class="kit-link" aria-label="Скрыть итог" @click="kits.dismissActionOutcome(main)">×</button>
    </div>
    <div v-if="view.note" class="kit-note" :class="`note-${view.note.kind}`" role="status">{{ view.note.text }} <button type="button" class="kit-link" @click="view.note = null">×</button></div>

    <template v-if="view.open">
      <div v-if="view.error" class="kit-note note-bad" role="alert">{{ view.error }} <button type="button" class="kit-link" @click="kits.loadPage(main, view.page, { force: true })">Повторить</button></div>
      <div class="kit-table">
        <div class="kit-row kit-row-head">
          <input type="checkbox" :checked="allPageSelected" :disabled="!items.length" aria-label="Выбрать страницу" @change="togglePageSelection">
          <span class="kit-pos">Поз.</span><span>Лицо / оборот</span><span class="kit-who">Заказ</span><span>Главное замечание</span>
        </div>
        <template v-for="item in items" :key="idOf(item)">
          <div class="kit-row" :class="rowClass(item)" :data-order="idOf(item)" :aria-expanded="view.expandedId === idOf(item)" @click="onRowClick($event, item)">
            <input type="checkbox" :checked="checks.selected.includes(orderIdentity(item))" :aria-label="`Выбрать заказ ${item.order_id}`" @change="toggleRowSelection(item, $event)">
            <span class="kit-pos"><i class="kit-dot" aria-hidden="true"></i>{{ positionOf(item) ?? "—" }}/{{ size }}</span>
            <span class="kit-thumbs">
              <template v-for="thumb in orderThumbnails(item)" :key="thumb.side">
                <button v-if="thumb.url" type="button" class="kit-thumb" :aria-label="`Открыть превью заказа № ${item.order_id} · ${thumb.side === 'face' ? 'Лицо' : 'Оборот'}`" @click.stop="openThumbnail(item, thumb.side, $event.currentTarget)">
                  <img :src="thumb.url" :alt="`${thumb.side}: ${item.order_id}`" loading="lazy" decoding="async">
                </button>
                <span v-else class="kit-thumb" :class="{ missing: thumb.missing }"><span v-if="thumb.missing">нет {{ thumb.side }}</span></span>
              </template>
            </span>
            <span class="kit-who"><span class="kit-who-line"><b>№{{ item.order_id }}</b><SourceTypeIcons :files="item.files || item.file_results || []" /><em v-if="isMain(item)" class="kit-main-tag">главный</em></span><small>{{ orderLabel(item) }}</small></span>
            <span class="kit-issue" :class="`issue-${mainIssue(item).severity}`">{{ mainIssue(item).text }}<span v-if="mainIssue(item).more" class="kit-more">+{{ mainIssue(item).more }}</span><small v-if="failedResult(item)" class="kit-row-result" :title="failedResult(item).text">{{ failedResult(item).text }}</small></span>
          </div>
          <div v-if="openOrder && view.expandedId === idOf(item)" class="kit-full" tabindex="-1">
            <button type="button" class="kit-link kit-full-close" :aria-label="`Свернуть заказ ${item.order_id}`" @click="kits.expand(main, idOf(item))"><svg class="kit-toggle-icon flipped" viewBox="0 0 20 20" aria-hidden="true"><path d="M5.5 8 10 12.5 14.5 8" /></svg>Свернуть заказ</button>
            <RunOrderCard :order="openOrder" :run-id="runId" :reasons="reasons" :open-kit-preview="openKitPreview" :toggle-selection="toggleOrderSelection" />
          </div>
        </template>
        <div v-if="!items.length && !view.loading" class="kit-empty">Под фильтр ничего не попадает.</div>
        <div v-if="!items.length && view.loading" class="kit-empty"><span class="spinner"></span> Загружаем заказы комплекта…</div>
      </div>
      <footer class="kit-footer">
        <span class="kit-pager">
          <button type="button" class="button secondary small" :disabled="view.page <= 1" aria-label="Предыдущая страница" @click="kits.setPage(main, view.page - 1)">‹</button>
          <button v-for="number in pageNumbers" :key="number" type="button" class="button secondary small" :aria-current="number === view.page" @click="kits.setPage(main, number)">{{ number }}</button>
          <button type="button" class="button secondary small" :disabled="view.page >= totalPages" aria-label="Следующая страница" @click="kits.setPage(main, view.page + 1)">›</button>
        </span>
        <span class="muted">{{ rangeText }}</span>
        <span v-if="view.loading" class="kit-loading"><span class="spinner"></span> загрузка…</span>
      </footer>
    </template>
    <KitPreviewGallery
      v-if="gallery"
      :initial="gallery.initial"
      :load-orders="(id) => kits.loadAllMembers(id)"
      :main-id="main"
      :kit-list="kits.visibleSummaries"
      :size="size"
      @close="closeGallery"
    />
  </article>
</template>

<style scoped>
/* Без цветных полос слева (как у карточки заказа): статус комплекта — в плашке заголовка,
   статус строки — точкой у позиции; полосы карточки, строк и раскрытого заказа накладывались. */
.kit-meta{align-items:center}
.kit-row{scroll-margin-top:84px}
.kit-full:focus{outline:none}
button.kit-indicator{font:inherit;font-size:11px;font-weight:800;line-height:1;cursor:pointer}
.kit-missing{padding:8px 18px;border-bottom:1px solid var(--line);background:var(--amber-bg);color:var(--amber-ink);font-size:12px;overflow-wrap:anywhere}
.kit-summary{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;padding:9px 18px;background:var(--surface-2)}
.kit-chips{display:flex;flex-wrap:wrap;gap:4px}
.kit-chip{border:1px solid var(--line);border-radius:99px;background:var(--surface);color:var(--ink-2);padding:3px 10px;font:inherit;font-size:12px;font-weight:700;cursor:pointer}
.kit-chip b{margin-left:5px;font-weight:850}
.kit-chip.chip-error b{color:var(--red-ink)}.kit-chip.chip-warning b{color:var(--amber-ink)}
.kit-chip[aria-pressed=true]{border-color:var(--blue-line);background:var(--blue-bg);color:var(--brand-ink)}
.kit-comment-toggle{margin-left:auto}
.kit-toggle{display:inline-flex;align-items:center;gap:6px;min-height:32px;padding:5px 12px 5px 8px;border:1px solid var(--blue-line);border-radius:9px;background:var(--blue-bg);color:var(--brand-ink);font:inherit;font-size:12.5px;font-weight:800;cursor:pointer;transition:background .15s,border-color .15s}
.kit-toggle:hover{border-color:var(--brand-ink)}
.kit-toggle:focus-visible{outline:2px solid var(--brand);outline-offset:2px}
.kit-toggle b{min-width:20px;padding:1px 6px;border-radius:99px;background:var(--surface);font-size:11px;font-weight:850;text-align:center}
.kit-toggle.open{border-color:var(--line-strong);background:var(--surface);color:var(--ink-2)}
.kit-toggle-icon{flex:none;width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round;transition:transform .15s}
.kit-toggle.open .kit-toggle-icon,.kit-toggle-icon.flipped{transform:rotate(180deg)}
.kit-full-close{display:inline-flex;align-items:center;gap:3px}
.kit-full-close .kit-toggle-icon{width:15px;height:15px}
.kit-link{border:0;background:none;color:var(--brand-ink);font:inherit;font-size:12px;font-weight:750;padding:3px 4px;cursor:pointer}
.kit-note{display:flex;align-items:center;gap:8px;padding:7px 18px;border-top:1px solid var(--line);font-size:12px}
.kit-note.note-ok{background:var(--green-bg);color:var(--green-ink)}.kit-note.note-bad{background:var(--red-bg);color:var(--red-ink)}
.kit-outcome-lines{display:grid;gap:2px;flex:1}
.kit-row-result{display:block;overflow:hidden;color:var(--red-ink);font-size:11px;font-weight:650;text-overflow:ellipsis;white-space:nowrap}
/* --kit-thumb: сторона квадратной миниатюры; лицо и оборот рядом, макет любой ориентации виден целиком. */
.kit-table{--kit-thumb:80px;border-top:1px solid var(--line)}
.kit-row{display:grid;grid-template-columns:22px 46px calc(var(--kit-thumb) * 2 + 4px) minmax(130px,1fr) minmax(160px,1.6fr);gap:10px;align-items:center;padding:5px 18px;border-bottom:1px solid var(--line);cursor:pointer;font-size:12px}
.kit-row:hover{background:var(--surface-2)}
.kit-dot{display:inline-block;width:8px;height:8px;margin-right:6px;border-radius:50%;background:var(--green);vertical-align:1px}
.kit-row.row-error .kit-dot{background:var(--red)}.kit-row.row-warning .kit-dot{background:var(--amber)}.kit-row.row-pending .kit-dot{background:var(--line-strong)}
.kit-row.open{background:var(--blue-bg)}
.kit-row-head{cursor:default;background:var(--surface-2);color:var(--muted);font-size:10.5px;font-weight:750;letter-spacing:.04em;text-transform:uppercase}
.kit-row-head:hover{background:var(--surface-2)}
.kit-row input{width:15px;height:15px;margin:0;accent-color:var(--brand)}
.kit-pos{color:var(--muted);font:600 11px ui-monospace,monospace;white-space:nowrap}
.kit-thumbs{display:flex;gap:4px}
.kit-thumb{display:grid;place-items:center;flex:none;width:var(--kit-thumb);height:var(--kit-thumb);overflow:hidden;border-radius:5px;background:var(--surface-3)}
button.kit-thumb{padding:0;border:0;cursor:zoom-in}
button.kit-thumb:focus-visible{outline:2px solid var(--brand);outline-offset:2px}
.kit-thumb img{display:block;width:var(--kit-thumb);height:var(--kit-thumb);max-width:100%;max-height:100%;object-fit:contain}
.kit-thumb.missing{border:1px dashed var(--red);background:var(--surface);color:var(--red-ink);font-size:9px;font-weight:700;text-align:center;line-height:1.05}
.kit-who{min-width:0}.kit-who b{font-weight:750}
.kit-who-line{display:flex;align-items:center;gap:4px}
.kit-who-line :deep(.source-type-icon){width:18px;height:22px}
.kit-who small{display:block;overflow:hidden;color:var(--muted);font-size:11px;text-overflow:ellipsis;white-space:nowrap}
.kit-main-tag{margin-left:5px;padding:0 6px;border-radius:99px;background:var(--violet-bg);color:var(--violet-ink);font-size:10px;font-style:normal;font-weight:750}
.kit-issue{min-width:0;overflow:hidden;text-overflow:ellipsis}
.issue-error{color:var(--red-ink);font-weight:650}.issue-warning{color:var(--amber-ink);font-weight:650}.issue-ok{color:var(--green-ink)}.issue-pending{color:var(--muted)}
.kit-more{margin-left:5px;color:var(--muted);font-size:11px;font-weight:600}
.kit-full{display:grid;gap:6px;padding:8px 18px 12px;border-bottom:1px solid var(--line);background:var(--surface-2)}
.kit-full>*{min-width:0}
.kit-full-close{justify-self:end}
.kit-empty{padding:10px 18px;color:var(--muted);font-size:12px}
.kit-footer{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:8px 18px;font-size:12px}
.kit-pager{display:flex;align-items:center;gap:4px}
.kit-pager .button{min-width:28px;padding:4px 8px}
.kit-pager .button[aria-current=true]{background:var(--blue-bg);color:var(--brand-ink)}
.kit-loading{margin-left:auto;color:var(--muted);font-size:11.5px}
@media (max-width:820px){
  .kit-row{grid-template-columns:22px calc(var(--kit-thumb) * 2 + 4px) minmax(0,1fr);gap:8px}
  .kit-row .kit-pos,.kit-row .kit-who{display:none}
  .kit-comment-toggle{margin-left:0}
  .kit-full{padding:8px 6px 10px}
}
@media (max-width:480px){
  .kit-table{--kit-thumb:64px}
  .kit-row{padding:5px 10px}
}
</style>
