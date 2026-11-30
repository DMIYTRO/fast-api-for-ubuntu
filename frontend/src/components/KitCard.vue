<script setup>
import { computed, ref } from "vue";
import { useKitsStore } from "../stores/kits.js";
import { useChecksStore } from "../stores/checks.js";
import { orderIdentity } from "../stores/orderIdentity.js";
import OrderCard from "./OrderCard.vue";
import PreviewViewer from "./PreviewViewer.vue";
import KitComment from "./KitComment.vue";
import { actionResultView } from "./actionResult.js";
import {
  KIT_FILTERS, KIT_PAGE_SIZE, isProcessingStatus, kitFilterCount, kitStatusLabel, mainIssue, orderIssues, orderLabel, orderThumbnails, plural,
} from "./kitCard.js";

// Головная карточка комплекта Sborka: сводка, таблица заказов по 20, раскрытие строки на месте.
const props = defineProps({ summary: { type: Object, required: true }, runId: { type: String, default: "" }, reasons: { type: Array, default: () => [] } });
// kit-action(action, mainId): «print» | «reject» — дашборд выбирает заказы и открывает диалоги ActionBar.
const emit = defineEmits(["kit-action"]);
const kits = useKitsStore();
const checks = useChecksStore();
const showMissing = ref(false);
const commentOpen = ref(false);

const main = computed(() => String(props.summary.main_id));
// Живая сводка из стора: отметки просмотра меняют её на месте.
const kit = computed(() => kits.summaryOf(main.value) || props.summary);
const view = computed(() => kits.viewOf(main.value));
const page = computed(() => kits.pageOf(main.value));
const items = computed(() => page.value?.items || []);
const totalPages = computed(() => page.value?.total_pages || 1);
const size = computed(() => Number(kit.value.size) || 0);
const active = computed(() => Number(kit.value.active) || 0);
const reviewed = computed(() => Number(kit.value.reviewed) || 0);
const progress = computed(() => (active.value ? Math.round(reviewed.value / active.value * 100) : 0));
const missingIds = computed(() => (kit.value.missing_ids || []).map(String));
const missingTitle = computed(() => `Нет в этой проверке: ${missingIds.value.join(", ") || "—"}`);
const counts = computed(() => kit.value.counts || {});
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
const unreviewedOnPage = computed(() => items.value.filter((item) => !kits.isReviewed(item) && !isProcessingStatus(item.status)).length);
const selectedOnPage = computed(() => items.value.filter((item) => checks.selected.includes(orderIdentity(item))));
const allPageSelected = computed(() => items.value.length > 0 && selectedOnPage.value.length === items.value.length);

const idOf = (item) => String(item.aggregate_id ?? item.order_id ?? item.id);
const positionOf = (item) => item.kit?.position ?? (kits.members[main.value] || []).find((member) => String(member.aggregate_id) === idOf(item))?.position;
const isMain = (item) => String(item.order_id ?? item.id) === main.value;
const rowClass = (item) => {
  const issue = mainIssue(item);
  return [`row-${issue.severity || "ok"}`, { open: view.value.expandedId === idOf(item) }];
};
const actionOutcome = computed(() => kits.actionOutcome(main.value));
// Неудачный итог «В печать» / «Вернуть» заказа (строка и раскрытая строка).
const failedResult = (item) => {
  const view = actionResultView(checks.actionResults[orderIdentity(item)]);
  return view && (view.tone === "error" || view.tone === "attention") ? view : null;
};
const hasPdf = (item) => Boolean(item.pdf_path || item.pdf_url);
const customerComment = (item) => (typeof item.customer_comment === "string" && item.customer_comment.trim() ? item.customer_comment : "");

function onRowClick(event, item) {
  if (event.target.closest("button, input, a, label")) return;
  kits.expand(main.value, idOf(item));
}
function togglePageSelection() {
  const select = !allPageSelected.value;
  for (const item of items.value) {
    if (checks.selected.includes(orderIdentity(item)) !== select) checks.toggle(item);
  }
}
function reviewSelected() {
  return kits.markReviewed(main.value, selectedOnPage.value.map(idOf), true);
}
</script>

<template>
  <article class="order-card kit-card" :class="`order-${kit.status || 'detected'}`" :data-kit="main">
    <header class="order-head kit-head">
      <div>
        <p class="eyebrow">Комплект · {{ size }} {{ plural(size, "заказ", "заказа", "заказов") }}</p>
        <h3>№ {{ main }}</h3>
        <small>Клиент {{ kit.customer_id || "—" }} · главный заказ {{ main }}</small>
      </div>
      <div class="order-meta kit-meta">
        <span class="kit-indicator" title="Возврат любого заказа комплекта возвращает в Sborka весь комплект через главный заказ">Комплект {{ size }}</span>
        <span v-if="kit.format">Формат <b>{{ kit.format }}</b></span>
        <span>В проверке <b>{{ kit.present ?? active }}</b></span>
        <span>Просмотрено <b>{{ reviewed }}/{{ active }}</b></span>
        <span v-if="handedOff">Решено <b>{{ handedOff }}</b></span>
        <button v-if="kit.incomplete" type="button" class="kit-incomplete" :title="missingTitle" :aria-expanded="showMissing" @click="showMissing = !showMissing">Неполный: {{ kit.present }}/{{ size }}</button>
      </div>
      <div class="order-head-actions">
        <button type="button" class="button danger small" @click="emit('kit-action', 'reject', main)">Вернуть комплект</button>
        <button type="button" class="button success small" :disabled="!printableCount" :title="printableCount ? 'Отправить в печать зелёные и жёлтые заказы комплекта' : 'В комплекте нет заказов, готовых к печати'" @click="emit('kit-action', 'print', main)">В печать · {{ printableCount }}</button>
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
      <div class="kit-progress" :title="`Просмотрено ${reviewed} из ${active}`"><span class="kit-progress-bar"><i :style="{ width: `${progress}%` }"></i></span>{{ progress }}%</div>
      <button type="button" class="kit-link" :aria-expanded="commentOpen" @click="commentOpen = !commentOpen">Комментарий для комплекта</button>
      <button type="button" class="kit-link kit-toggle" :aria-expanded="view.open" @click="kits.toggleOpen(main)">{{ view.open ? "Свернуть ▴" : "Показать заказы ▾" }}</button>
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
          <span class="kit-pos">Поз.</span><span>Лицо / оборот</span><span class="kit-who">Заказ</span><span>Главное замечание</span><span>Просмотр</span>
        </div>
        <template v-for="item in items" :key="idOf(item)">
          <div class="kit-row" :class="rowClass(item)" :data-order="idOf(item)" @click="onRowClick($event, item)">
            <input type="checkbox" :checked="checks.selected.includes(orderIdentity(item))" :aria-label="`Выбрать заказ ${item.order_id}`" @change="checks.toggle(item)">
            <span class="kit-pos">{{ positionOf(item) ?? "—" }}/{{ size }}</span>
            <span class="kit-thumbs">
              <span v-for="thumb in orderThumbnails(item)" :key="thumb.side" class="kit-thumb" :class="{ missing: thumb.missing }">
                <img v-if="thumb.url" :src="thumb.url" :alt="`${thumb.side}: ${item.order_id}`" loading="lazy" decoding="async">
                <span v-else-if="thumb.missing">нет {{ thumb.side }}</span>
              </span>
            </span>
            <span class="kit-who"><b>№{{ item.order_id }}</b><em v-if="isMain(item)" class="kit-main-tag">главный</em><small>{{ orderLabel(item) }}</small></span>
            <span class="kit-issue" :class="`issue-${mainIssue(item).severity}`">{{ mainIssue(item).text }}<span v-if="mainIssue(item).more" class="kit-more">+{{ mainIssue(item).more }}</span><small v-if="failedResult(item)" class="kit-row-result" :title="failedResult(item).text">{{ failedResult(item).text }}</small></span>
            <span class="kit-review-cell">
              <button type="button" class="kit-review" :aria-pressed="kits.isReviewed(item)" :disabled="isProcessingStatus(item.status)" @click="kits.toggleReviewed(main, item)">{{ kits.isReviewed(item) ? "✓ просмотрен" : "просмотреть" }}</button>
            </span>
          </div>
          <div v-if="view.expandedId === idOf(item)" class="kit-detail">
            <PreviewViewer :files="item.files || []" :has-production-pdf="hasPdf(item)" :order="item" :run-id="runId" @fold-saved="checks.applyOrderUpdate($event)" />
            <div class="kit-detail-info">
              <h4>№{{ item.order_id }} · позиция {{ positionOf(item) ?? "—" }} из {{ size }}</h4>
              <div class="kit-issues">
                <div v-for="issue in orderIssues(item)" :key="`${issue.severity}:${issue.code}:${issue.message}`" class="kit-issue-item" :class="`issue-${issue.severity}`">{{ issue.message }}</div>
                <div v-if="!orderIssues(item).length" class="kit-issue-item">{{ isProcessingStatus(item.status) ? "Заказ ещё проверяется" : "Замечаний нет" }}</div>
              </div>
              <div v-if="failedResult(item)" class="kit-detail-result" role="alert">{{ failedResult(item).text }}</div>
              <div v-if="customerComment(item)" class="kit-customer-comment" title="Комментарий заказчика">{{ customerComment(item) }}</div>
              <div class="kit-detail-actions">
                <button type="button" class="button small" :class="kits.isReviewed(item) ? 'secondary' : 'primary'" data-action="review-next" @click="kits.reviewAndNext(main, item)">{{ kits.isReviewed(item) ? "✓ Просмотрен → следующий" : "Просмотрен → следующий" }}</button>
                <button type="button" class="button secondary small" data-action="full" @click="kits.toggleFull(main, idOf(item))">{{ view.fullId === idOf(item) ? "Скрыть полную карточку" : "Полная карточка" }}</button>
              </div>
            </div>
          </div>
          <div v-if="view.expandedId === idOf(item) && view.fullId === idOf(item)" class="kit-full">
            <OrderCard :order="item" :run-id="runId" :reasons="reasons" :selected="checks.selected.includes(orderIdentity(item))" :paid-design="checks.returnDesignEnabled(item)" :design-cost="checks.returnDesignCost(item)" @toggle="checks.toggle(item)" @decide="checks.decide(item, $event)" @return-comment="checks.setReturnComment(item, $event)" @return-design="checks.setReturnDesign(item, $event)" @return-cost="checks.setReturnDesignCost(item, $event)" @fix-applied="checks.refreshAfterFix()" @order-updated="checks.applyOrderUpdate($event)" />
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
        <button type="button" class="button secondary small" data-action="review-page" :disabled="!unreviewedOnPage" @click="kits.reviewPage(main)">Страница просмотрена ({{ unreviewedOnPage }})</button>
        <button v-if="selectedOnPage.length" type="button" class="button secondary small" @click="reviewSelected">Отметить выбранные ({{ selectedOnPage.length }})</button>
        <span v-if="view.loading" class="kit-loading"><span class="spinner"></span> загрузка…</span>
      </footer>
    </template>
  </article>
</template>

<style scoped>
.kit-card{border-left:4px solid var(--line-strong)}
.kit-card.order-error,.kit-card.order-failed,.kit-card.order-technical_error{border-left-color:var(--red)}
.kit-card.order-warning,.kit-card.order-waiting_confirmation{border-left-color:var(--amber)}
.kit-card.order-passed,.kit-card.order-completed{border-left-color:var(--green)}
.kit-meta{align-items:center}
.kit-incomplete{border:1px solid var(--amber-line);border-radius:99px;background:var(--amber-bg);color:var(--amber-ink);padding:2px 8px;font:inherit;font-size:11px;font-weight:800;cursor:pointer}
.kit-missing{padding:8px 18px;border-bottom:1px solid var(--line);background:var(--amber-bg);color:var(--amber-ink);font-size:12px;overflow-wrap:anywhere}
.kit-summary{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;padding:9px 18px;background:var(--surface-2)}
.kit-chips{display:flex;flex-wrap:wrap;gap:4px}
.kit-chip{border:1px solid var(--line);border-radius:99px;background:var(--surface);color:var(--ink-2);padding:3px 10px;font:inherit;font-size:12px;font-weight:700;cursor:pointer}
.kit-chip b{margin-left:5px;font-weight:850}
.kit-chip.chip-error b{color:var(--red-ink)}.kit-chip.chip-warning b{color:var(--amber-ink)}
.kit-chip[aria-pressed=true]{border-color:var(--blue-line);background:var(--blue-bg);color:var(--brand-ink)}
.kit-progress{display:flex;align-items:center;gap:7px;margin-left:auto;color:var(--muted);font-size:12px}
.kit-progress-bar{width:120px;height:7px;overflow:hidden;border-radius:99px;background:var(--surface-4)}
.kit-progress-bar i{display:block;height:100%;background:var(--brand)}
.kit-link{border:0;background:none;color:var(--brand-ink);font:inherit;font-size:12px;font-weight:750;padding:3px 4px;cursor:pointer}
.kit-note{display:flex;align-items:center;gap:8px;padding:7px 18px;border-top:1px solid var(--line);font-size:12px}
.kit-note.note-ok{background:var(--green-bg);color:var(--green-ink)}.kit-note.note-bad{background:var(--red-bg);color:var(--red-ink)}
.kit-outcome-lines{display:grid;gap:2px;flex:1}
.kit-row-result{display:block;overflow:hidden;color:var(--red-ink);font-size:11px;font-weight:650;text-overflow:ellipsis;white-space:nowrap}
.kit-detail-result{margin-bottom:10px;padding:6px 9px;border:1px solid var(--red-line);border-radius:8px;background:var(--red-bg);color:var(--red-ink);font-size:12px}
.kit-table{border-top:1px solid var(--line)}
.kit-row{display:grid;grid-template-columns:22px 46px 100px minmax(130px,1fr) minmax(160px,1.6fr) 116px;gap:10px;align-items:center;padding:5px 18px;border-bottom:1px solid var(--line);border-left:3px solid transparent;cursor:pointer;font-size:12px}
.kit-row:hover{background:var(--surface-2)}
.kit-row.row-error{border-left-color:var(--red)}.kit-row.row-warning{border-left-color:var(--amber)}
.kit-row.open{background:var(--blue-bg)}
.kit-row-head{cursor:default;background:var(--surface-2);color:var(--muted);font-size:10.5px;font-weight:750;letter-spacing:.04em;text-transform:uppercase}
.kit-row-head:hover{background:var(--surface-2)}
.kit-row input{width:15px;height:15px;margin:0;accent-color:var(--brand)}
.kit-pos{color:var(--muted);font:600 11px ui-monospace,monospace}
.kit-thumbs{display:flex;gap:3px}
.kit-thumb{display:grid;place-items:center;width:46px;height:32px;overflow:hidden;border-radius:4px;background:var(--surface-3)}
.kit-thumb img{max-width:100%;max-height:100%;object-fit:contain}
.kit-thumb.missing{border:1px dashed var(--red);background:var(--surface);color:var(--red-ink);font-size:9px;font-weight:700;text-align:center;line-height:1.05}
.kit-who{min-width:0}.kit-who b{font-weight:750}
.kit-who small{display:block;overflow:hidden;color:var(--muted);font-size:11px;text-overflow:ellipsis;white-space:nowrap}
.kit-main-tag{margin-left:5px;padding:0 6px;border-radius:99px;background:var(--violet-bg);color:var(--violet-ink);font-size:10px;font-style:normal;font-weight:750}
.kit-issue{min-width:0;overflow:hidden;text-overflow:ellipsis}
.issue-error{color:var(--red-ink);font-weight:650}.issue-warning{color:var(--amber-ink);font-weight:650}.issue-ok{color:var(--green-ink)}.issue-pending{color:var(--muted)}
.kit-more{margin-left:5px;color:var(--muted);font-size:11px;font-weight:600}
.kit-review{border:1px solid var(--line);border-radius:99px;background:var(--surface);color:var(--muted);padding:3px 9px;font:inherit;font-size:11.5px;font-weight:750;cursor:pointer}
.kit-review[aria-pressed=true]{border-color:var(--green-line);background:var(--green-bg);color:var(--green-ink)}
.kit-review:disabled{opacity:.5;cursor:default}
.kit-detail{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(220px,1fr);gap:14px;padding:12px 18px 14px 21px;border-bottom:1px solid var(--line);border-left:3px solid var(--brand);background:var(--surface-2)}
.kit-detail h4{margin:0 0 6px;font-size:14px}
.kit-issues{display:grid;gap:5px;margin-bottom:10px}
.kit-issue-item{padding:6px 9px;border:1px solid var(--line);border-radius:8px;background:var(--surface);font-size:12px}
.kit-issue-item.issue-error{border-color:var(--red-line);background:var(--red-bg)}
.kit-issue-item.issue-warning{border-color:var(--amber-line);background:var(--amber-bg)}
.kit-customer-comment{margin-bottom:10px;padding:6px 9px;border-left:3px solid var(--brand);border-radius:0 8px 8px 0;background:var(--surface);font-size:12px;white-space:pre-line}
.kit-detail-actions{display:flex;flex-wrap:wrap;gap:6px}
.kit-full{padding:10px 18px;border-bottom:1px solid var(--line);background:var(--surface-2)}
.kit-empty{padding:10px 18px;color:var(--muted);font-size:12px}
.kit-footer{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:8px 18px;font-size:12px}
.kit-pager{display:flex;align-items:center;gap:4px}
.kit-pager .button{min-width:28px;padding:4px 8px}
.kit-pager .button[aria-current=true]{background:var(--blue-bg);color:var(--brand-ink)}
.kit-loading{margin-left:auto;color:var(--muted);font-size:11.5px}
@media (max-width:820px){
  .kit-row{grid-template-columns:22px 100px minmax(0,1fr) auto;gap:8px}
  .kit-row .kit-pos,.kit-row .kit-who{display:none}
  .kit-detail{grid-template-columns:1fr}
  .kit-progress{margin-left:0}
}
</style>
