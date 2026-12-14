<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import AppHeader from "../components/AppHeader.vue";
import SourceTypeIcons from "../components/SourceTypeIcons.vue";
import PreviewViewer from "../components/PreviewViewer.vue";
import KitPreviewGallery from "../components/KitPreviewGallery.vue";
import VizListSettings from "../components/vizlist/VizListSettings.vue";
import VizListConfirm from "../components/vizlist/VizListConfirm.vue";
import { useAuthStore } from "../stores/auth.js";
import { useVizList, selectable, needsReview } from "../stores/vizlist.js";
import { previewFiles } from "../services/vizlist.js";

const auth = useAuthStore();
const router = useRouter();
const store = useVizList();
const tab = ref("queue");
const query = ref("");
const source = ref("");
const filter = ref("all");
const frame = ref(true);
const review = ref([]);
const gallery = ref(null);
const statusLabels = { ready: "Готово", size: "Размер не совпадает", pending: "Обработка", waiting: "Ожидание", error: "Ошибка" };
const filters = {
  all: ["Все", () => true],
  ready: ["Готово", item => item.status === "ready" && !needsReview(item)],
  review: ["Внимание", item => item.status === "ready" && needsReview(item)],
  error: ["Ошибки", item => ["size", "error"].includes(item.status)],
  waiting: ["Ожидание", item => item.status === "waiting"],
  pending: ["Обработка", item => item.status === "pending"],
  post: ["Постработы", item => Boolean(item.postpress)],
};
const matches = computed(() => store.state.items.filter(item =>
  (!source.value || item.source === source.value) &&
  [item.order_id, item.customer_id, item.filename].some(field => String(field || "").toLowerCase().includes(query.value.toLowerCase()))
));
const orders = computed(() => matches.value.filter(filters[filter.value][1]).map(item => ({
  ...item, aggregate_id: item.id, files: previewFiles(item, frame.value),
  copies: item.filename?.match(/_T(\d+)(?:_|\.)/i)?.[1],
})));
function cardStatus(order) {
  if (order.status === "ready") return needsReview(order) ? "warning" : "passed";
  if (order.status === "size") return "error";
  return order.status === "waiting" ? "waiting_confirmation" : order.status;
}
const available = computed(() => orders.value.filter(selectable));
const chosen = computed(() => available.value.filter(item => store.selected.has(item.id)));
const sources = computed(() => [...new Set(store.state.items.map(item => item.source).filter(Boolean))]);
const galleryOrders = computed(() => orders.value.filter(order => order.files.length).map(order => ({ main_id: order.id, size: 1 })));
function toggleAll(event) {
  for (const item of available.value) {
    if (event.target.checked) store.selected.add(item.id);
    else store.selected.delete(item.id);
  }
}
function openGallery(order, preview, trigger) { gallery.value = { initial: { order, preview }, trigger }; }
function closeGallery() {
  const trigger = gallery.value.trigger;
  gallery.value = null;
  nextTick(() => trigger?.focus({ preventScroll: true }));
}
function sendSelected() {
  const items = chosen.value;
  if (items.some(item => item.status === "size")) review.value = items;
  else store.publish(items);
}
function confirmPrint(items) {
  const replace = Boolean(store.conflicts.length);
  review.value = [];
  store.publish(items, replace);
}
async function save(settings) {
  if (await store.save(settings)) {
    source.value = "";
    tab.value = "queue";
  }
}
async function logout() { await auth.logout(); router.replace("/login"); }
let timer;
onMounted(() => {
  store.load();
  timer = setInterval(() => {
    if (!document.hidden && !review.value.length && !store.conflicts.length) store.load();
  }, 3000);
});
onBeforeUnmount(() => {
  clearInterval(timer);
  store.selected.clear();
  store.conflicts = [];
});
</script>

<template>
  <AppHeader path="Визлист" :status="store.connectionError ? 'failed' : store.loaded ? 'completed' : 'queued'" @new-check="router.push('/')" @logout="logout" />
  <main class="dashboard viz">
    <header class="run-panel run-compact surface row">
      <div class="run-identity">
        <p class="eyebrow">Визлист</p>
        <div><strong>Офсетная печать</strong><span v-if="store.state.interval" class="muted">Обновление каждые {{ store.state.interval }} с</span></div>
      </div>
      <nav class="tabs" aria-label="Разделы Визлиста">
        <button :class="{ active: tab === 'queue' }" @click="tab = 'queue'">Заказы <span>{{ store.state.items.length }}</span></button>
        <button :class="{ active: tab === 'history' }" @click="tab = 'history'">История передач</button>
        <button v-if="store.state.admin" :class="{ active: tab === 'settings' }" @click="tab = 'settings'">Настройки</button>
      </nav>
      <div class="row push">
        <RouterLink class="button ghost small" to="/">← К проверке</RouterLink>
      </div>
      <button class="button secondary small" :disabled="store.busy" @click="store.refresh">Обновить</button>
    </header>
    <div v-if="store.connectionError" class="problem" role="alert">{{ store.connectionError }}</div>
    <div v-for="message in [...store.state.errors, ...store.failures]" :key="message" class="problem" role="alert">{{ message }}</div>
    <div v-if="store.notice" class="row notice" role="status">{{ store.notice }}<button class="button small ghost push" @click="store.notice = ''">Закрыть</button></div>
    <p v-if="!store.loaded" class="muted">Загрузка заказов…</p>
    <VizListSettings v-else-if="tab === 'settings' && store.state.admin" :state="store.state" :busy="store.busy" @save="save" @cancel="tab = 'queue'" />
    <section v-else-if="tab === 'history'" class="surface history">
      <h2>История передач</h2>
      <p v-if="!store.state.history.length" class="muted">Пока нет переданных заказов.</p>
      <div v-for="(item,index) in store.state.history" :key="index" class="row entry">
        <b>№ {{ item.order_id }}</b><span>{{ item.filename }}</span>
        <span class="muted push">{{ item.operator }} · {{ new Date(item.sent_at).toLocaleString("ru-RU") }}</span>
      </div>
    </section>
    <template v-else>
      <div class="filter-bar">
        <label class="select-all">
          <input type="checkbox" :checked="chosen.length > 0 && chosen.length === available.length"
            :indeterminate="chosen.length > 0 && chosen.length < available.length"
            :disabled="!available.length || store.busy" @change="toggleAll">
          <span>Выбрать все</span><small v-if="chosen.length">{{ chosen.length }} / {{ available.length }}</small>
        </label>
        <div class="tabs">
          <button v-for="([label, predicate], key) in filters" :key="key"
            :class="{ active: filter === key }" :aria-pressed="filter === key" @click="filter = key">
            {{ label }} <span>{{ matches.filter(predicate).length }}</span>
          </button>
        </div>
        <label class="search"><span>⌕</span><input v-model.trim="query" type="search" aria-label="Поиск заказа" placeholder="Заказ, клиент или файл"></label>
      </div>
      <div class="row options">
        <select v-model="source" aria-label="Источник">
          <option value="">Все источники</option>
          <option v-for="name in sources" :key="name">{{ name }}</option>
          <option v-if="source && !sources.includes(source)">{{ source }}</option>
        </select>
        <label class="row push"><input v-model="frame" type="checkbox"> Рамка и сгибы</label>
      </div>
      <section v-if="!orders.length" class="surface empty-state">
        <h2>{{ store.state.items.length ? "Нет совпадений" : "В очереди нет заказов" }}</h2>
        <p>{{ store.state.items.length ? "Измените условия поиска." : "Новые файлы появятся здесь автоматически." }}</p>
      </section>
      <section v-else class="order-grid">
        <article v-for="order in orders" :key="order.id" class="order-card order-card-wide"
          :class="[order.status, 'order-' + cardStatus(order), { selected: store.selected.has(order.id) }]">
          <header class="order-head">
            <label class="select-order">
              <input v-model="store.selected" type="checkbox" :aria-label="'Выбрать заказ ' + order.order_id"
                :disabled="!selectable(order) || store.busy" :value="order.id"><span></span>
            </label>
            <div>
              <p class="eyebrow">Заказ</p>
              <div class="order-title-line">
                <h3>{{ order.order_id ? '№ ' + order.order_id : 'Без номера' }}</h3>
                <SourceTypeIcons :files="[order]" />
              </div>
              <small v-if="order.customer_id" class="customer-line">Клиент {{ order.customer_id }}</small>
            </div>
            <div class="order-meta">
              <span v-if="order.colors">Красочность <b>{{ order.colors }}</b></span>
              <span v-if="order.width_mm">Макет <b>{{ order.width_mm }} × {{ order.height_mm }} мм</b></span>
              <span v-if="order.copies">Тираж <b>{{ order.copies }}</b></span>
            </div>
            <div class="order-head-actions">
              <span class="source-folder-chip">{{ order.source }}</span>
              <span class="order-status" :class="'status-' + cardStatus(order)">
                {{ cardStatus(order) === 'warning' ? 'Внимание' : statusLabels[order.status] }}
              </span>
            </div>
          </header>
          <div class="order-body">
            <section class="preview-column">
              <p class="section-title">Превью макетов</p>
              <PreviewViewer v-if="order.files.length" :order="order" :files="order.files" :open-kit-preview="openGallery" />
              <p v-else class="muted">{{ order.status === 'pending' ? 'Подготовка превью…' : 'Превью недоступно' }}</p>
              <div v-if="frame && order.files.length" class="frame-legend">
                <template v-if="order.fold_guides">
                  <span><i class="legend-green"></i>Зелёный — безопасные зоны</span>
                  <span><i class="legend-fold"></i>Пурпурный — линия сгиба</span>
                </template>
                <template v-else>
                  <span><i class="legend-green"></i>Зелёный — край реза</span>
                  <span><i class="legend-red"></i>Красный — безопасная зона</span>
                </template>
              </div>
            </section>
            <section class="inspection-column">
              <p class="section-title">Параметры проверки</p>
              <div class="specs-scroll">
                <table class="specs-table">
                  <thead><tr><th>Параметр</th><th v-if="!order.files.length">Значение</th><th v-for="file in order.files" :key="file.id">{{ file.side === 'face' ? 'Лицо' : 'Оборот' }}</th></tr></thead>
                  <tbody>
                    <tr v-if="order.files.length"><th>Размер PDF</th><td v-for="file in order.files" :key="file.id">{{ file.filename }}</td></tr>
                    <tr v-if="order.width_mm"><th>Макет</th><td :colspan="order.files.length || 1">{{ order.width_mm }} × {{ order.height_mm }} мм</td></tr>
                    <tr v-if="order.colors"><th>Красочность</th><td :colspan="order.files.length || 1">{{ order.colors }}</td></tr>
                    <tr v-if="order.copies"><th>Тираж</th><td :colspan="order.files.length || 1">{{ order.copies }}</td></tr>
                    <tr v-if="order.filename"><th>Файл</th><td class="filename" :colspan="order.files.length || 1">{{ order.filename }}</td></tr>
                  </tbody>
                </table>
              </div>
              <div v-if="order.postpress" class="issue-list info-notes"><strong>Постработы</strong><ul><li>{{ order.postpress }}</li></ul></div>
              <div v-if="order.api_warning" class="issue-list warnings">Постработы не получены</div>
              <div v-if="order.rotated && !order.message" class="issue-list warnings">Сторона повёрнута автоматически. Проверьте ориентацию.</div>
              <div v-if="order.message" class="issue-list" :class="cardStatus(order) === 'error' ? 'errors' : 'warnings'">{{ order.message }}</div>
            </section>
          </div>
        </article>
      </section>
      <footer v-if="store.selected.size" class="action-bar">
        <strong>Выбрано заказов: {{ chosen.length }}</strong>
        <button class="button ghost" :disabled="store.busy" @click="store.selected.clear()">Снять выделение</button>
        <span v-if="store.selected.size > chosen.length">Скрыто фильтром и не будет передано — {{ store.selected.size - chosen.length }}</span>
        <span v-if="store.failures.length" role="alert">Ошибки передачи — {{ store.failures.length }}. Подробности вверху страницы.</span>
        <div class="action-spacer"></div>
        <button class="button success" :disabled="!chosen.length || !store.canPrint" @click="sendSelected">
          {{ store.busy ? "Обработка…" : 'Отправить VIZ_LIST (' + chosen.length + ')' }}
        </button>
      </footer>
      <KitPreviewGallery v-if="gallery" unit="order" :initial="gallery.initial" :main-id="gallery.initial.order.id"
        :kit-list="galleryOrders" :load-orders="id => orders.filter(order => order.id === id)" @close="closeGallery" />
    </template>
    <VizListConfirm v-if="review.length" :items="review" :disabled="!store.canPrint" @cancel="review = []" @confirm="confirmPrint" />
    <VizListConfirm v-else-if="store.conflicts.length" replace :items="store.conflicts" :disabled="!store.canPrint" @cancel="store.conflicts = []" @confirm="confirmPrint" />
  </main>
</template>

<style scoped>
.viz {overflow-wrap:anywhere}
.row {display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.push {margin-left:auto}
.run-panel {margin-bottom:14px;gap:14px}
.run-panel a {text-decoration:none}
.filter-bar {flex-wrap:wrap}
.filter-bar .tabs {max-width:100%}
.options {margin-bottom:14px;font-size:12px;color:var(--ink-2)}
.options select {width:min(260px,100%);padding:7px 10px;font-size:12px}
.options input {width:auto;accent-color:var(--brand)}
.order-title-line {display:flex;align-items:center;gap:8px}
.select-order input:disabled+span {opacity:.45;background:var(--surface-3)}
.select-order input:focus-visible+span {outline:2px solid var(--brand)}
.specs-table {table-layout:fixed}
.specs-table td,.specs-table th {white-space:normal;line-height:1.4}
.specs-table .filename {color:var(--muted)}
.issue-list {line-height:1.5}
.frame-legend .legend-fold {background:#ff00ff}
.history {padding:16px}
.problem,.notice {margin-bottom:8px;padding:9px 12px;border-radius:8px;font-weight:650}
.problem {background:var(--red-bg);color:var(--red-ink)}
.notice {background:var(--green-bg);color:var(--green-ink)}
.entry {padding:12px 0;border-top:1px solid var(--line)}
.entry span {min-width:0}
@media(max-width:720px){.viz{margin-bottom:180px}.options select{flex:1;min-width:0}.run-panel .tabs{width:100%}}
</style>
