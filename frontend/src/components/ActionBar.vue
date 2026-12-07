<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { orderIdentity } from "../stores/orderIdentity.js";
import { combineReturnComment, returnCommentLines } from "../stores/returnDrafts.js";
const props = defineProps({ kits: { type: Array, default: () => [] }, orders: { type: Array, default: () => [] }, count: Number, selectedIds: Array, comments: Object, canPrint: Boolean, needsPrintConfirmation: Boolean, printNeedsBuild: Boolean, confirmMessages: { type: Array, default: () => [] }, blockReason: String, busy: Boolean, reasons: Array });
const emit = defineEmits(["clear", "action"]);
// Большой справочник показывается свёрнутым по категориям (как в «Причинах возврата» карточки).
const COLLAPSE_ABOVE = 60;
const mode = ref("");
const comment = ref("");
const selectedReasons = ref([]);
const reasonSearch = ref("");
const searchInput = ref(null);
const expanded = ref(new Set());
const selectedSet = computed(() => new Set(selectedReasons.value));
const query = computed(() => reasonSearch.value.trim().toLowerCase());
const filteredReasons = computed(() => (props.reasons || []).filter((item) =>
  `${item.category} ${item.text}`.toLowerCase().includes(query.value)
));
const groups = computed(() => {
  const byCategory = new Map();
  for (const item of filteredReasons.value) {
    const category = item.category || "Прочее";
    if (!byCategory.has(category)) byCategory.set(category, []);
    byCategory.get(category).push(item);
  }
  return [...byCategory].map(([category, items]) => ({
    category,
    items,
    selected: items.filter((item) => selectedSet.value.has(item.text)).length,
  }));
});
const collapsible = computed(() => !query.value && (props.reasons || []).length > COLLAPSE_ABOVE);
const groupOpen = (category) => !collapsible.value || expanded.value.has(category);
const allExpanded = computed(() => groups.value.every((group) => expanded.value.has(group.category)));
const commonLines = computed(() => returnCommentLines(selectedReasons.value, comment.value));

const commentFor = (order) => props.comments?.[orderIdentity(order)] || props.comments?.[String(order.order_id ?? order.id)] || "";
// Что уйдёт по каждому выбранному заказу — в том же порядке, что и запросы
// (заказы комплекта подряд, первым тот, через который комплект уходит в Sborka).
const preview = computed(() => {
  const orders = props.orders?.length
    ? props.orders
    : (props.selectedIds || []).map((id) => ({ id, order_id: id }));
  const groupsByKey = new Map();
  orders.forEach((order, index) => {
    const key = order.kit?.main_id ? `kit:${order.kit.main_id}` : `order:${index}`;
    if (!groupsByKey.has(key)) groupsByKey.set(key, []);
    groupsByKey.get(key).push(order);
  });
  return [...groupsByKey.values()].flatMap((group) => {
    const sorted = [...group].sort((a, b) => (a.kit?.position ?? 0) - (b.kit?.position ?? 0));
    const headId = String(sorted[0].order_id ?? sorted[0].id);
    return sorted.map((order, index) => {
      const own = commentFor(order);
      const text = combineReturnComment(own, selectedReasons.value, comment.value);
      return {
        key: orderIdentity(order) || String(order.order_id ?? order.id),
        id: String(order.order_id ?? order.id),
        status: order.status || "",
        kitMain: order.kit?.main_id ? String(order.kit.main_id) : "",
        viaKit: order.kit?.main_id && index > 0 ? headId : "",
        own: Boolean(own),
        lines: text ? text.split("\n") : [],
      };
    });
  });
});
const preparedCount = computed(() => preview.value.filter((item) => item.own).length);
const emptyCount = computed(() => preview.value.filter((item) => !item.viaKit && !item.lines.length).length);

function prepare(action) {
  if (action === "print" && props.needsPrintConfirmation) mode.value = "force-print";
  else if (action === "print") emit("action", action, "");
  else openReject();
}
async function openReject() {
  mode.value = "reject";
  await nextTick();
  searchInput.value?.focus({ preventScroll: true });
}
function reset() {
  mode.value = ""; comment.value = ""; selectedReasons.value = []; reasonSearch.value = "";
}
function submit() {
  // Общие причины передаются отдельно: стор добавит их к своим причинам каждого заказа.
  emit("action", "reject", selectedReasons.value.length || comment.value
    ? { selected: [...selectedReasons.value], custom: comment.value }
    : "");
  reset();
}
function toggleReason(text) {
  selectedReasons.value = selectedSet.value.has(text)
    ? selectedReasons.value.filter((item) => item !== text)
    : [...selectedReasons.value, text];
}
function removeCommon(line) {
  if (line.custom) comment.value = "";
  else selectedReasons.value = selectedReasons.value.filter((item) => item !== line.source);
}
function toggleGroup(category) {
  const next = new Set(expanded.value);
  if (next.has(category)) next.delete(category);
  else next.add(category);
  expanded.value = next;
}
function toggleAllGroups() {
  expanded.value = allExpanded.value ? new Set() : new Set(groups.value.map((group) => group.category));
}
function confirmForcedPrint() {
  mode.value = "";
  emit("action", "print", "", true);
}
function onKeydown(event) {
  if (event.key === "Escape" && mode.value === "reject") mode.value = "";
}
watch(mode, (value) => {
  if (value === "reject") window.addEventListener("keydown", onKeydown);
  else window.removeEventListener("keydown", onKeydown);
});
onBeforeUnmount(() => window.removeEventListener("keydown", onKeydown));
// Карточка комплекта выбирает его заказы и открывает те же диалоги печати/возврата.
defineExpose({ prepare });
</script>
<template>
  <Teleport to="body"><section v-if="count" class="action-bar" aria-live="polite">
    <strong>Выбрано: {{ count }}</strong>
    <button class="button ghost" @click="$emit('clear')">Снять выделение</button>
    <div class="action-spacer"></div>
    <button class="button danger" @click="prepare('reject')">Вернуть на доработку</button>
    <button class="button success" :disabled="!canPrint || busy" :title="!canPrint ? (blockReason || 'В печать можно отправить только прошедшие заказы') : ''" @click="prepare('print')">{{ busy && printNeedsBuild ? "Сборка итогового PDF…" : "Провести в печать" }}</button>
  </section>
  <div v-if="mode === 'force-print'" class="confirm-backdrop"><section class="confirm-card" role="dialog" aria-modal="true"><h3>Заказ с ошибками</h3><p>Заказ с ошибками. Отправить в печать под вашу ответственность?</p><ul v-if="confirmMessages.length" class="forced-print-reasons" role="alert"><li v-for="message in confirmMessages" :key="message">{{ message }}</li></ul><p v-if="printNeedsBuild" class="muted">Итоговый PDF будет собран заново и проверен PitStop — это может занять до минуты. Если PitStop не завершит проверку, заказ в печать не уйдёт. Решение будет записано в журнал заказа.</p><p v-else class="muted">Будет отправлен готовый итоговый PDF текущей версии. Решение будет записано в журнал заказа.</p><div><button class="button secondary" :disabled="busy" @click="mode = ''">Отмена</button><button class="button danger" :disabled="busy" @click="confirmForcedPrint">{{ printNeedsBuild ? "Собрать и отправить под мою ответственность" : "Отправить под мою ответственность" }}</button></div></section></div>
  <div v-if="mode === 'reject'" class="confirm-backdrop return-backdrop" @click.self="mode = ''">
    <form class="return-dialog bulk-return-dialog" role="dialog" aria-modal="true" aria-label="Вернуть на доработку" @submit.prevent="submit">
      <header class="return-dialog-head">
        <div>
          <p class="eyebrow">Выбрано заказов: {{ count }}</p>
          <h3>Вернуть на доработку</h3>
          <span>Для каждого заказа будет создан отдельный запрос в Sborka с его номером, комментарием и превью. Справа — точный текст, который получит клиент.</span>
        </div>
        <button type="button" class="icon-button" aria-label="Закрыть" @click="mode = ''">×</button>
      </header>

      <div class="return-body">
        <div class="return-choose">
          <div v-for="kit in kits" :key="kit.main_id" class="kit-return-warning" role="alert"><strong>Комплект {{ kit.main_id }} ({{ kit.size }} заказов, выбрано {{ kit.selected }})</strong><span>Sborka вернёт клиенту весь комплект одним возвратом через главный заказ {{ kit.main_id }}: один комментарий и одно превью. Все заказы комплекта в этой проверке тоже будут возвращены; заказы, которые ещё проверяются, — после окончания проверки.</span></div>
          <template v-if="reasons?.length">
            <p class="return-suggestions-title bulk-return-title">Общие причины — добавятся ко всем выбранным заказам</p>
            <div class="return-search">
              <input ref="searchInput" v-model="reasonSearch" type="search" placeholder="Поиск по тексту и категории…" aria-label="Поиск причины">
              <button v-if="collapsible && groups.length" type="button" class="return-expand-all" @click="toggleAllGroups">{{ allExpanded ? "Свернуть все" : "Развернуть все" }}</button>
              <span v-else-if="query" class="return-found">Найдено: {{ filteredReasons.length }}</span>
            </div>
            <div class="return-options">
              <section v-for="group in groups" :key="group.category" class="return-group" :class="{ open: groupOpen(group.category) }">
                <button type="button" class="return-group-head" :aria-expanded="groupOpen(group.category)" :disabled="!collapsible" @click="toggleGroup(group.category)">
                  <span v-if="collapsible" class="return-group-caret" aria-hidden="true">▸</span>
                  <span class="return-group-name">{{ group.category }}</span>
                  <span class="return-group-count">{{ group.items.length }}</span>
                  <span v-if="group.selected" class="return-group-selected">выбрано {{ group.selected }}</span>
                </button>
                <div v-show="groupOpen(group.category)" class="return-group-items">
                  <label v-for="item in group.items" :key="`${item.category}:${item.text}`" class="return-option check" :class="{ 'is-selected': selectedSet.has(item.text) }">
                    <input type="checkbox" :checked="selectedSet.has(item.text)" @change="toggleReason(item.text)">
                    <span>{{ item.text }}</span>
                  </label>
                </div>
              </section>
              <p v-if="!filteredReasons.length" class="muted return-empty">Причины не найдены.</p>
            </div>
          </template>
          <label class="return-custom">
            <span>Общий дополнительный комментарий</span>
            <textarea v-model.trim="comment" rows="3" placeholder="Необязательно — добавится последней строкой к каждому заказу"></textarea>
          </label>
        </div>

        <aside class="return-selected" aria-label="Будет отправлено клиенту">
          <div class="return-selected-head">
            <p class="return-selected-title">Будет отправлено клиенту</p>
            <span class="return-found">{{ preparedCount }} из {{ preview.length }} со своими причинами</span>
          </div>
          <div v-if="commonLines.length" class="bulk-return-common">
            <small>Общие для всех:</small>
            <ol class="return-lines">
              <li v-for="line in commonLines" :key="`${line.custom ? 'custom' : 'reason'}:${line.source}`" class="return-line" :class="{ custom: line.custom }">
                <span class="return-line-text">{{ line.source }}</span>
                <button type="button" class="return-line-remove" :title="line.custom ? 'Удалить общий комментарий' : 'Убрать причину'" :aria-label="`Убрать: ${line.source}`" @click="removeCommon(line)">×</button>
              </li>
            </ol>
          </div>
          <p v-if="emptyCount" class="bulk-return-empty-warning" role="alert">Без комментария: {{ emptyCount }} {{ emptyCount === 1 ? "заказ" : "заказов" }}. Отметьте общие причины или выберите причины в карточке заказа (💬).</p>
          <ul class="bulk-return-orders">
            <li v-for="item in preview" :key="item.key" class="bulk-return-order" :class="[item.status && `status-${item.status}`, { 'via-kit': item.viaKit, empty: !item.viaKit && !item.lines.length }]">
              <div class="bulk-return-order-head">
                <strong>№ {{ item.id }}</strong>
                <span v-if="item.kitMain && !item.viaKit" class="bulk-return-tag kit">комплект {{ item.kitMain }} · в Sborka</span>
                <span v-else-if="item.viaKit" class="bulk-return-tag kit">комплект {{ item.kitMain }}</span>
                <span v-if="item.own" class="bulk-return-tag own">свои причины</span>
              </div>
              <p v-if="item.viaKit" class="bulk-return-note">Вернётся вместе с комплектом через заказ № {{ item.viaKit }} — отдельного комментария клиент не получит.</p>
              <ol v-else-if="item.lines.length" class="bulk-return-lines">
                <li v-for="(line, index) in item.lines" :key="index">{{ line }}</li>
              </ol>
              <p v-else class="bulk-return-note">Комментарий не выбран — Sborka получит пустой комментарий.</p>
            </li>
          </ul>
        </aside>
      </div>

      <footer>
        <span>{{ commonLines.length ? `Общих причин: ${commonLines.length}` : "Общие причины не выбраны" }}</span>
        <button class="button secondary" type="button" @click="mode = ''">Отмена</button>
        <button class="button danger" :disabled="busy">Подтвердить возврат</button>
      </footer>
    </form>
  </div></Teleport>
</template>
