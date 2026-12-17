<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { useAuthStore } from "../stores/auth.js";
import { useChecksStore } from "../stores/checks.js";
import { useOrderFetchStore } from "../stores/orderFetch.js";
import { useAutoFetchStore } from "../stores/autoFetch.js";
import { useKitsStore } from "../stores/kits.js";
import { orderIdentity } from "../stores/orderIdentity.js";
import AppHeader from "../components/AppHeader.vue";
import StartCheckPanel from "../components/StartCheckPanel.vue";
import ActiveRun from "../components/ActiveRun.vue";
import OrderFetch from "../components/OrderFetch.vue";
import RunHistory from "../components/RunHistory.vue";
import OrderFilters from "../components/OrderFilters.vue";
import RunOrderCard from "../components/RunOrderCard.vue";
import KitCard from "../components/KitCard.vue";
import KitPreviewGallery from "../components/KitPreviewGallery.vue";
import ActionBar from "../components/ActionBar.vue";
import { actionToast } from "../components/actionResult.js";
import { printSummaryView } from "../stores/printSummary.js";
import { autoFetchLabel, isFetchRunning, sourceUnavailableMessage, summarizeFetch } from "../services/orderFetch.js";

const auth = useAuthStore(); const checks = useChecksStore(); const kits = useKitsStore(); const orderFetch = useOrderFetchStore(); const autoFetch = useAutoFetchStore(); const router = useRouter();
const actionBusy = ref(false); const toast = ref("");
// Итог «В печать» с проблемой (не все отправленные PDF в Print, часть не отправлена):
// не исчезает сам, пока оператор его не закроет.
const printNotice = ref(null);
const showBackToTop = ref(false);
const checkPanel = ref(null);
const actionBar = ref(null);
// Карточки комплектов — над одиночными заказами, только на первой странице списка.
// Выбранные комплекты с данными о неполноте (из сводок комплектов) для подтверждения возврата.
const returnKits = computed(() => checks.selectedKits.map((kit) => {
  const summary = kits.summaryOf(kit.main_id);
  return { ...kit, incomplete: Boolean(summary?.incomplete), present: summary?.present ?? null, missing_ids: summary?.missing_ids || [] };
}));
// Галерея превью одиночных заказов: колесо листает макеты, на краю — соседний заказ страницы.
const orderGallery = ref(null);
const galleryOrders = computed(() => checks.filteredOrders.map((order) => ({ main_id: orderIdentity(order), size: 1 })));
function openOrderPreview(order, preview, trigger) {
  orderGallery.value = { initial: { order, preview }, trigger, mainId: orderIdentity(order) };
}
function loadGalleryOrders(id) {
  const found = checks.filteredOrders.find((order) => orderIdentity(order) === id);
  return found ? [found] : (orderGallery.value && orderGallery.value.mainId === id ? [orderGallery.value.initial.order] : []);
}
watch(() => checks.activeRun?.id, () => { orderGallery.value = null; });
async function closeOrderPreview() {
  const trigger = orderGallery.value?.trigger;
  orderGallery.value = null;
  await nextTick();
  if (trigger?.isConnected) trigger.focus({ preventScroll: true });
}
const visibleKits = computed(() => (checks.page === 1 ? kits.visibleSummaries : []));
function flash(message) {
  toast.value = message;
  window.setTimeout(() => toast.value = "", 5000);
}
// «В печать · N» / «Вернуть комплект»: выбрать активные заказы комплекта и открыть те же
// диалоги ActionBar, что и для обычного выбора (подтверждения и правила не меняются).
async function kitAction(action, mainId) {
  actionBusy.value = true;
  try {
    const result = await kits.selectForAction(mainId, action);
    if (!result.selected) {
      flash(action === "print" ? "В комплекте нет заказов, готовых к печати." : "В комплекте нет активных заказов.");
      return;
    }
    const view = kits.views[String(mainId)];
    if (action === "print" && result.skipped && view) {
      view.note = { kind: "bad", text: `Не уйдут в печать ${result.skipped}: ошибки, нужна коррекция или проверка не завершена — их можно вернуть или открыть карточку заказа в таблице комплекта.` };
    }
    actionBar.value?.prepare(action);
  } catch (error) {
    flash(error.message);
  } finally {
    actionBusy.value = false;
  }
}
const fetchJobToCheck = ref(null);
async function fetchOrders() {
  const job = await orderFetch.start();
  fetchJobToCheck.value = job?.job_id ?? null;
}
watch([fetchJobToCheck, () => orderFetch.snapshot, () => checks.loading], async ([jobId, snapshot, loading]) => {
  if (!jobId || isFetchRunning(snapshot) || loading) return;
  fetchJobToCheck.value = null;
  if (snapshot?.job_id !== jobId || snapshot.state !== "done") return;
  const summary = summarizeFetch(snapshot);
  if (!summary.ok || !(summary.moved || summary.copied)) return;

  const inputPath = checks.config?.default_input_path;
  if (!inputPath) {
    orderFetch.notice = "Не удалось определить рабочую папку. Запустите проверку вручную.";
    return;
  }
  try {
    await checks.start(checkPanel.value.checkOptions(inputPath));
  } catch (error) {
    orderFetch.notice = `Не удалось автоматически запустить проверку: ${error.message}`;
  }
});
// Таймер «Получить заказ»: серверный, параметры проверки берутся из панели «Новая проверка».
const clockTick = ref(Date.now());
let clockTimer = null;
const autoLabel = computed(() => {
  const snapshot = autoFetch.snapshot;
  const elapsed = (clockTick.value - autoFetch.receivedAt) / 1000;
  const left = snapshot?.next_due_in == null ? null : Math.max(0, snapshot.next_due_in - elapsed);
  return autoFetch.error || autoFetchLabel(snapshot, left);
});
async function toggleAutoFetch() {
  if (autoFetch.enabled) { await autoFetch.toggle(); return; }
  const inputPath = checks.config?.default_input_path;
  if (!inputPath) { orderFetch.notice = "Не удалось определить рабочую папку. Таймер не включён."; orderFetch.visible = true; return; }
  await autoFetch.toggle(checkPanel.value.checkOptions(inputPath));
  if (autoFetch.error) { orderFetch.error = autoFetch.error; orderFetch.visible = true; }
}
// Проверку запустил таймер на сервере: показываем её, как после ручного «Получить заказ».
watch(() => autoFetch.newRunId, async (runId) => {
  if (!runId) return;
  autoFetch.newRunId = null;
  try { await checks.selectRun(runId); await checks.refreshRuns(); } catch (error) { flash(error.message); }
});
async function logout() { await auth.logout(); router.replace("/login"); }
async function act(action, comment, confirmFailed = false, options = {}) {
  actionBusy.value = true;
  // Сборка итогового PDF и PitStop идут в этом же запросе: показываем, что работа идёт.
  if (action === "print" && confirmFailed && checks.printNeedsBuild) toast.value = "Собираем итоговый PDF и проверяем его в PitStop…";
  try {
    const result = await checks.act(action, comment, "replace", confirmFailed, options);
    const summary = action === "print" ? printSummaryView(checks.lastPrintSummary) : null;
    if (summary?.tone === "error") printNotice.value = summary;
    else if (summary && action === "print") printNotice.value = null;
    toast.value = checks.kitIncompletePrompt
      ? "Комплект неполный: в печать не отправлен."
      : summary?.text || actionToast(result, action);
  }
  catch (error) { toast.value = error.message; }
  finally { actionBusy.value = false; window.setTimeout(() => toast.value = "", 5000); }
}
async function resolveConflict(strategy) {
  const prompt = checks.conflictPrompt;
  if (!prompt) return;
  actionBusy.value = true;
  try {
    await checks.act(prompt.action, prompt.comment, strategy, Boolean(prompt.confirmFailed));
    checks.conflictPrompt = null;
    toast.value = strategy === "replace" ? "Существующий файл заменён" : "Файл сохранён под новым именем";
  } catch (error) {
    toast.value = error.message;
  } finally {
    actionBusy.value = false;
    window.setTimeout(() => toast.value = "", 5000);
  }
}
function expired() { auth.authenticated = false; router.replace("/login"); }
function updateBackToTop() { showBackToTop.value = window.scrollY > 600; }
function backToTop() { window.scrollTo({ top: 0, behavior: "smooth" }); }
onMounted(() => {
  window.addEventListener("auth:expired", expired);
  window.addEventListener("scroll", updateBackToTop, { passive: true });
  updateBackToTop();
  checks.initialize();
  orderFetch.initialize();
  autoFetch.initialize();
  clockTimer = window.setInterval(() => { clockTick.value = Date.now(); }, 1000);
});
onBeforeUnmount(() => {
  window.removeEventListener("auth:expired", expired);
  window.removeEventListener("scroll", updateBackToTop);
  checks.stopListening();
  orderFetch.stop();
  autoFetch.stop();
  window.clearInterval(clockTimer);
});
</script>

<template>
  <AppHeader :path="checks.activeRun?.input_path || checks.config?.default_input_path" :status="checks.activeRun?.status" :connection="checks.connection" show-fetch :fetch-busy="orderFetch.busy || !!fetchJobToCheck || checks.loading" :fetch-warning="orderFetch.running ? '' : sourceUnavailableMessage(orderFetch.snapshot, autoFetch.snapshot)" :show-auto-fetch="autoFetch.available" :auto-fetch-on="autoFetch.enabled" :auto-fetch-busy="autoFetch.switching" :auto-fetch-label="autoLabel" :auto-fetch-interval="autoFetch.intervalSeconds" @auto-fetch-interval="autoFetch.setInterval($event)" @new-check="checks.drawerOpen = true" @fetch-orders="fetchOrders" @toggle-auto-fetch="toggleAutoFetch" @logout="logout" />
  <main class="dashboard">
    <div v-if="checks.error" class="page-error" role="alert">{{ checks.error }} <button @click="checks.initialize()">Повторить</button></div>
    <OrderFetch />
    <template v-if="checks.activeRun">
      <ActiveRun :run="checks.activeRun" :events="checks.events" :connection="checks.connection" :file-progress="checks.fileProgress" @cancel="checks.cancel" />
      <RunHistory :runs="checks.runs" :active-id="checks.activeRun.id" @select="checks.selectRun" />
      <OrderFilters :model-value="checks.filter" :search="checks.search" :orders="checks.orders" :visible-orders="checks.selectAllOrders" :selected="checks.selected" :counts="checks.pageInfo.counts" @toggle-all="checks.toggleAllFiltered()" @update:model-value="checks.setFilter" @update:search="checks.setSearch" />
      <p v-if="checks.pendingCounter" class="pending-counter" role="status" aria-live="polite">{{ checks.pendingCounter.label }}<span> — карточки появятся по мере готовности</span></p>
      <div v-if="kits.error && checks.page === 1" class="page-error" role="alert">Не удалось загрузить комплекты: {{ kits.error }} <button @click="kits.loadSummaries()">Повторить</button></div>
      <section v-if="visibleKits.length" class="order-grid kit-grid" aria-label="Комплекты">
        <KitCard v-for="summary in visibleKits" :key="summary.main_id" :summary="summary" :run-id="checks.activeRun.id" :reasons="checks.config?.return_reasons || []" @kit-action="kitAction" />
      </section>
      <section v-if="checks.filteredOrders.length" class="order-grid">
        <RunOrderCard v-for="order in checks.filteredOrders" :key="orderIdentity(order)" :order="order" :run-id="checks.activeRun.id" :reasons="checks.config?.return_reasons || []" :open-kit-preview="openOrderPreview" />
      </section>
      <section v-else-if="!visibleKits.length" class="empty-state surface"><div>⌁</div><h2>{{ checks.pageInfo.counts.all ? "Ничего не найдено" : "Заказы появятся здесь" }}</h2><p>{{ checks.pageInfo.counts.all ? "Измените фильтр или поисковый запрос." : "Первые карточки появятся ещё до завершения проверки." }}</p></section>
      <nav v-if="checks.pageInfo.total" class="orders-pagination" aria-label="Страницы заказов">
        <label>Карточек на странице
          <select :value="checks.pageSize" @change="checks.setPageSize(Number($event.target.value))">
            <option :value="10">10</option><option :value="50">50</option><option :value="100">100</option>
          </select>
        </label>
        <span>Показаны {{ (checks.page - 1) * checks.pageSize + 1 }}–{{ Math.min(checks.page * checks.pageSize, checks.pageInfo.total) }} из {{ checks.pageInfo.total }}</span>
        <div class="orders-page-buttons">
          <button class="button secondary" :disabled="checks.page <= 1" @click="checks.setPage(checks.page - 1)">← Назад</button>
          <span>Страница {{ checks.page }} из {{ checks.pageInfo.total_pages }}</span>
          <button class="button secondary" :disabled="checks.page >= checks.pageInfo.total_pages" @click="checks.setPage(checks.page + 1)">Вперёд →</button>
        </div>
      </nav>
    </template>
    <section v-else-if="!checks.loading" class="first-run surface"><div class="first-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="square" stroke-linejoin="miter"><path d="M6 9V3h12v6" /><path d="M6 18H4V10h16v8h-2" /><path d="M6 14h12v7H6z" /><path d="M17 12h.01" /></svg></div><p class="eyebrow">Можно начинать</p><h1>Проверьте первую папку с макетами</h1><p>Выберите папку и профиль печати. Имя файла должно содержать клиента и заказ, например <code>(12690-25506185)_offset-face.jpg</code>.</p><button class="button primary" @click="checks.drawerOpen = true">Начать первую проверку</button></section>
    <div v-else class="loading-page"><span class="spinner"></span> Загружаем рабочий пульт…</div>
  </main>
  <KitPreviewGallery
    v-if="orderGallery"
    unit="order"
    :initial="orderGallery.initial"
    :main-id="orderGallery.mainId"
    :kit-list="galleryOrders"
    :load-orders="loadGalleryOrders"
    @close="closeOrderPreview"
  />
  <StartCheckPanel ref="checkPanel" :open="checks.drawerOpen" :config="checks.config" :busy="checks.loading" @close="checks.drawerOpen = false" @start="checks.start" />
  <ActionBar ref="actionBar" :kits="returnKits" :orders="checks.selectedReturnOrders" :count="checks.selected.length" :selected-ids="checks.selected" :comments="checks.selectedReturnComments" :return-lines="checks.selectedReturnLines" :can-print="checks.canPrint" :needs-print-confirmation="checks.printNeedsConfirmation" :print-needs-build="checks.printNeedsBuild" :confirm-messages="checks.printConfirmMessages" :block-reason="checks.printBlockReason" :busy="actionBusy" :reasons="checks.config?.return_reasons || []" @clear="checks.clearSelection" @action="act" @remove-return-line="checks.removeReturnLine" @clear-return="checks.clearReturnLines" />
  <div v-if="checks.conflictPrompt" class="confirm-backdrop">
    <section class="confirm-card">
      <h3>Файл уже существует</h3>
      <p>Найден конфликт для <strong>{{ checks.conflictPrompt.conflict?.destination_path }}</strong>. Можно заменить существующий файл новым или сохранить новый под другим именем.</p>
      <p v-if="checks.conflictPrompt.conflict?.source_path" class="muted">Источник: {{ checks.conflictPrompt.conflict.source_path }}</p>
      <p v-if="checks.conflictPrompt.conflict?.suggested_name" class="muted">Новый вариант имени: {{ checks.conflictPrompt.conflict.suggested_name }}</p>
      <div>
        <button class="button secondary" :disabled="actionBusy" @click="checks.conflictPrompt = null">Отмена</button>
        <button class="button danger" :disabled="actionBusy" @click="resolveConflict('replace')">Заменить существующий</button>
        <button class="button primary" :disabled="actionBusy" @click="resolveConflict('rename')">Сохранить под новым именем</button>
      </div>
    </section>
  </div>
  <div v-if="checks.kitIncompletePrompt" class="confirm-backdrop">
    <section class="confirm-card" role="dialog" aria-modal="true">
      <h3>Неполный комплект — в печать не отправлен</h3>
      <div v-for="kit in checks.kitIncompletePrompt.kits" :key="kit.main_id" class="kit-return-warning" role="alert">
        <strong>Комплект {{ kit.main_id }}: ожидается {{ kit.size }}, в проверке {{ kit.present }}</strong>
        <span v-if="kit.missing_ids.length">Нет файлов заказов: {{ kit.missing_ids.join(", ") }} — найдите их, положите во входную папку и проверьте вместе с комплектом.</span>
        <span v-if="kit.unselected_ids.length">Не выбраны заказы: {{ kit.unselected_ids.join(", ") }} — отметьте главный заказ (выберется весь комплект) или нажмите «В печать» в карточке комплекта.</span>
      </div>
      <p>При печати главного заказа Sborka отмечает проведённым весь комплект, а PDF заказов, не отправленных вместе с ним, в папку Print не попадут. Поэтому комплект уходит в печать только целиком.</p>
      <div>
        <button class="button primary" @click="checks.kitIncompletePrompt = null">Понятно</button>
      </div>
    </section>
  </div>
  <div v-if="printNotice" class="print-notice" role="alert">
    <span>{{ printNotice.text }}</span>
    <button type="button" class="button secondary" @click="printNotice = null">Закрыть</button>
  </div>
  <button v-if="showBackToTop" type="button" class="back-to-top" title="В начало страницы" aria-label="В начало страницы" @click="backToTop">↑</button>
  <div v-if="toast" class="toast">{{ toast }}</div>
</template>
