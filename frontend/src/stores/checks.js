import { defineStore } from "pinia";
import { api } from "../services/api.js";
import { connectRunEvents } from "../services/events.js";
import { applyRunFileProgressEvent, createRunFileProgress } from "./runFileProgress.js";
import { orderIdentity, sameOrderIdentity } from "./orderIdentity.js";
import { buildReturnComment, clearReturnDraft, combineReturnComment, defaultReturnComment, peekReturnDraft, preselectedReasons, returnCommentLines, returnDraft } from "./returnDrafts.js";
import { useKitsStore } from "./kits.js";
import { kitIncompletePromptFor } from "./printSummary.js";

const list = (data) => Array.isArray(data) ? data : (data?.items || data?.orders || []);
const running = (status) => ["queued", "running", "waiting_confirmation", "cancelling"].includes(status);
// cancelled: отменён клиентом в Sborka, исходники удалены, карточка не показывается.
const terminalStatuses = ["accepted_for_print", "returned_for_rework", "cancelled"];
const printableStatuses = ["passed", "completed"];
const sendableStatuses = ["passed", "warning", "completed"];
let searchDebounceTimer;
let ordersRequestSequence = 0;
let orderEventRevision = 0;
let orderPageRefreshTimer = null;
// Во время проверки страница заказов перечитывается по событиям SSE не чаще раза в секунду
// (троттлинг: первое событие ставит таймер, следующие в пределах секунды к нему присоединяются).
export const ORDER_PAGE_REFRESH_MS = 1000;
// Заказ ещё в обработке (services/domain.py PENDING_ORDER_STATUSES): во время проверки
// карточкой не показывается, только в счётчике «В обработке: N из M».
export const pendingStatuses = ["detected", "processing", "correction_confirmed", "correction_rejected"];
export const isPendingOrder = (order) => pendingStatuses.includes(order?.status || "detected");
export const runIsActive = (status) => ["queued", "running", "waiting_confirmation", "cancelling"].includes(status);

export const matchesStatusFilter = (order, filter) => {
  const status = order?.status || "detected";
  if (filter === "all") return true;
  if (filter === "passed") return printableStatuses.includes(status);
  if (filter === "warning") return status === "warning";
  if (filter === "error") return ["error", "failed", "technical_error"].includes(status);
  return status === filter;
};

// Вкладки «Все» на странице нет: сохранённое раньше «all» (или пустое значение) открывает «Прошли».
const savedStatusFilter = () => {
  const saved = localStorage.getItem("im-filter");
  return saved && saved !== "all" ? saved : "passed";
};

export const printBlockMessage = (order) => (order?.print_blockers || []).filter((item) => item.kind !== "confirm").map((item) => item.message).join(" ");
// Свежесть PDF: PitStop завершён для текущей ревизии и хэша файла. Вердикт не важен:
// он уже отражён в статусе заказа (зелёный / жёлтый / красный).
const pitstopFinishedForCurrentPdf = (order) => {
  const pitstop = order?.pitstop;
  if (!pitstop) return !order?.pitstop_required && (!order?.pitstop_status || order.pitstop_status === "not_checked");
  if (String(pitstop.execution_status || "").toLowerCase() !== "completed") return false;
  if (order.current_pdf_revision != null && pitstop.checked_revision !== order.current_pdf_revision) return false;
  if (order.current_pdf_sha256 && pitstop.input_sha256 && pitstop.input_sha256 !== order.current_pdf_sha256) return false;
  return true;
};
// Зелёный и жёлтый заказ уходят в печать без дополнительных вопросов.
export const isOrderPrintable = (order) => {
  if ((order?.print_blockers || []).length) return false;
  if (!sendableStatuses.includes(order?.status)) return false;
  return pitstopFinishedForCurrentPdf(order);
};
// Красный заказ с одним лишь низким разрешением и диагностическим PDF: итоговый PDF
// соберётся и пройдёт PitStop при печати (блокер forced_print_build).
export const needsForcedBuild = (order) => (order?.print_blockers || []).some((item) => item.code === "forced_print_build");
// Красный заказ с готовым итоговым PDF: печать только после явного подтверждения оператора.
export const isOrderForcePrintable = (order) => {
  // Красный заказ, а также жёлтый с диагностическим PDF и ошибками, принимаемыми под ответственность.
  if (!["error", ...sendableStatuses].includes(order?.status) || order?.print_mode !== "forced") return false;
  const blockers = order.print_blockers || [];
  if (!blockers.length || blockers.some((item) => item.kind !== "confirm")) return false;
  // PitStop диагностического PDF не нужен: собранный при печати PDF проверяется заново.
  return needsForcedBuild(order) || pitstopFinishedForCurrentPdf(order);
};
export const isOrderSendable = (order) => isOrderPrintable(order) || isOrderForcePrintable(order);
export const decorateOrder = (order, runId) => {
  if (!order) return order;
  const orderId = String(order.order_id ?? order.id ?? "");
  const fileOrderId = String(order.aggregate_id ?? (order.customer_id != null ? `${order.customer_id}:${orderId}` : orderId));
  const previews = order.preview_paths || [];
  const files = (order.files || order.file_results || []).map((file, index) => {
    const parsed = file.parsed || {};
    const side = file.side || parsed.side;
    const id = String(file.id || `${runId}:${fileOrderId}:${index}`);
    const matchingPreview = file.preview_path || previews.find((path) =>
      side && String(path).toLowerCase().includes(String(side).toLowerCase())
    );
    return {
      ...file,
      id,
      filename: file.filename || file.name,
      side,
      preview_url: file.preview_url || (matchingPreview
        ? `/api/files/${encodeURIComponent(id)}/preview`
        : ""),
    };
  });
  return { ...order, files };
};
const decorateOrders = (data, runId) => list(data).map((order) => decorateOrder(order, runId));

// Группы для возврата: заказы одного комплекта Sborka — вместе, главный (position 1) первым;
// заказ вне комплекта — отдельная группа. Группы идут параллельно, заказы группы — по очереди.
export const rejectGroups = (orders) => {
  const groups = new Map();
  orders.forEach((order, index) => {
    const main = order.kit?.main_id;
    const key = main ? `kit:${main}` : `order:${index}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(order);
  });
  return [...groups.values()].map((group) => [...group].sort((a, b) => (a.kit?.position ?? 0) - (b.kit?.position ?? 0)));
};

export const useChecksStore = defineStore("checks", {
  state: () => ({
    runs: [], activeRun: null, fileProgress: createRunFileProgress(), orders: [], config: null, loading: false, error: "",
    connection: "closed", selected: [], selectedOrderSnapshots: {}, selectionEpoch: 0, filter: savedStatusFilter(),
    search: "", page: 1, pageSize: 10, pageInfo: { total: 0, total_pages: 1, counts: {}, pending: 0, ordersTotal: 0, settledOnly: false },
    runSelectionSequence: 0, runResyncSequence: 0,
    runKits: {}, runKitsLoadedAt: {},
    events: [], drawerOpen: false, stopEvents: null, actionResults: {}, returnComments: {}, returnDesign: {}, conflictPrompt: null,
    // «В печать» неполного комплекта отклонён: { kits, orders, confirmFailed } для диалога.
    kitIncompletePrompt: null,
    // Сводка последнего «В печать»: запрошено, отправлено, в папке Print, не отправлено.
    lastPrintSummary: null,
  }),
  getters: {
    // Идёт проверка: грузятся и показываются только обработанные заказы.
    settledOnly: (state) => runIsActive(state.activeRun?.status),
    // «В обработке: N из M» — null, когда проверка не идёт или всё обработано.
    pendingCounter(state) {
      if (!runIsActive(state.activeRun?.status) || !state.pageInfo.settledOnly) return null;
      const pending = Number(state.pageInfo.pending || 0);
      if (!pending) return null;
      return { pending, total: Number(state.pageInfo.ordersTotal || 0), label: `В обработке: ${pending} из ${Number(state.pageInfo.ordersTotal || 0)}` };
    },
    filteredOrders(state) {
      const query = state.search.trim().toLowerCase();
      // Заказы карточек комплектов: сервер может не исключить их, пока состав комплекта
      // ещё не узнан без Sborka (exclude_kits работает по кэшу).
      const grouped = useKitsStore().groupedSet;
      const settledOnly = runIsActive(state.activeRun?.status);
      return state.orders.filter((order) => {
        const status = order.status || "detected";
        if (terminalStatuses.includes(status)) return false;
        if (settledOnly && isPendingOrder(order)) return false;
        if (order.aggregate_id != null && grouped.has(String(order.aggregate_id))) return false;
        const filterOk = matchesStatusFilter(order, state.filter);
        const text = [order.order_id, order.id, order.customer_id, ...(order.files || []).map((file) => file.filename)].join(" ").toLowerCase();
        return filterOk && (!query || text.includes(query));
      });
    },
    // Комплекты Sborka среди выбранных заказов: [{ main_id, size, selected }].
    // head — заказ, который пойдёт в Sborka первым (как в act: rejectGroups), comment — его комментарий.
    selectedKits() {
      const kits = new Map();
      for (const order of this.selectedOrders) {
        const kit = order.kit;
        if (!kit?.main_id) continue;
        const entry = kits.get(kit.main_id) || { main_id: kit.main_id, size: kit.size, selected: 0, head: null };
        entry.selected += 1;
        if (!entry.head || (kit.position ?? 0) < (entry.head.kit?.position ?? 0)) entry.head = order;
        kits.set(kit.main_id, entry);
      }
      return [...kits.values()].map(({ head, ...entry }) => ({
        ...entry,
        head_id: head ? String(head.order_id ?? head.id) : "",
        comment: head ? this.returnCommentFor(head) : "",
      }));
    },
    selectedOrders: (state) => state.selected.map((id) => state.selectedOrderSnapshots[id] || state.orders.find((order) => orderIdentity(order) === String(id) || String(order.order_id ?? order.id) === String(id))).filter(Boolean),
    // Комментарии возврата выбранных заказов, включая предложения проверки для
    // заказов, чьи карточки сейчас не на экране.
    selectedReturnComments() {
      const comments = {};
      for (const order of this.selectedOrders) {
        const value = this.returnCommentFor(order);
        if (value) comments[orderIdentity(order)] = value;
      }
      return comments;
    },
    // Причины из карточки по каждому выбранному заказу — для диалога возврата.
    selectedReturnLines() {
      const lines = {};
      for (const order of this.selectedOrders) lines[orderIdentity(order)] = this.returnLinesFor(order);
      return lines;
    },
    printBlockReason() { return this.selectedOrders.filter((order) => !isOrderSendable(order)).map(printBlockMessage).filter(Boolean).join(" ") || "В печать можно отправить только зелёные и жёлтые заказы, а заказы с ошибками — при наличии готового PDF и с подтверждением"; },
    canPrint() { return this.selectedOrders.length > 0 && this.selectedOrders.every(isOrderSendable); },
    // Среди выбранных есть красные заказы: перед отправкой нужен диалог подтверждения.
    printNeedsConfirmation() { return this.selectedOrders.some(isOrderForcePrintable); },
    // Среди выбранных есть заказы, для которых итоговый PDF соберётся при печати: красный
    // с подтверждением (forced_print_build) или жёлтый с диагностическим PDF (print_build).
    printNeedsBuild() { return this.selectedOrders.some((order) => (isOrderForcePrintable(order) && needsForcedBuild(order)) || (isOrderPrintable(order) && order.print_build === true)); },
    // Тексты подтверждения (низкое разрешение, overprint) для диалога печати.
    printConfirmMessages() {
      return [...new Set(this.selectedOrders.filter(isOrderForcePrintable)
        .flatMap((order) => (order.print_blockers || []).filter((item) => item.kind === "confirm").map((item) => (this.selectedOrders.length > 1 ? `${order.order_id ?? order.id}: ` : "") + item.message)))];
    },
  },
  actions: {
    setFilter(value) {
      // Выбор действует только в пределах вкладки: иначе на другой остаются лишние или неполные отметки.
      if (value !== this.filter) {
        this.clearSelection();
        this.selectionEpoch += 1;
      }
      this.filter = value; this.page = 1; localStorage.setItem("im-filter", value);
      return this.loadOrders(1);
    },
    setSearch(value) {
      this.search = value; this.page = 1;
      clearTimeout(searchDebounceTimer);
      searchDebounceTimer = setTimeout(() => this.loadOrders(1).catch(() => {}), 250);
    },
    async setPage(page) { return this.loadOrders(page); },
    async setPageSize(size) {
      if (![10, 50, 100].includes(Number(size))) return;
      this.pageSize = Number(size); this.page = 1;
      return this.loadOrders(1);
    },
    async loadOrders(page = this.page) {
      if (!this.activeRun?.id) return;
      const runId = this.activeRun.id;
      const selectionSequence = this.runSelectionSequence;
      const requestSequence = ++ordersRequestSequence;
      const eventRevision = orderEventRevision;
      const settledOnly = runIsActive(this.activeRun.status);
      const params = {
        page, page_size: this.pageSize, status: this.filter,
        search: this.search.trim(), active_only: true,
        // Заказы комплектов (≥ 2 в запуске) показываются головными карточками KitCard.
        exclude_kits: true,
      };
      // Идёт проверка: заказы в обработке не грузятся, сервер отдаёт только их число.
      if (settledOnly) params.settled_only = true;
      const result = await api.orders(runId, params);
      if (selectionSequence !== this.runSelectionSequence || requestSequence !== ordersRequestSequence || eventRevision !== orderEventRevision || String(this.activeRun?.id) !== String(runId)) return;
      const totalPages = result.total_pages || 1;
      if (page > totalPages) return this.loadOrders(totalPages);
      this.page = result.page || page;
      this.orders = decorateOrders(result, runId);
      this._applyKits(runId);
      this.loadKits(runId).catch(() => {});
      this.pageInfo = {
        total: result.total || 0, total_pages: result.total_pages || 1, counts: result.counts || {},
        pending: settledOnly ? Number(result.pending_count || 0) : 0,
        ordersTotal: Number(result.orders_total ?? result.counts?.all ?? 0),
        settledOnly,
      };
      useKitsStore().ensureRun(runId);
      for (const order of this.orders) {
        const id = orderIdentity(order);
        if (this.selected.includes(id)) this.selectedOrderSnapshots[id] = order;
      }
    },
    async initialize() {
      this.loading = true; this.error = "";
      const selectionSequence = this.runSelectionSequence;
      try {
        const [config, runs] = await Promise.all([api.config(), api.runs()]);
        if (selectionSequence !== this.runSelectionSequence) return;
        this.config = config;
        this.runs = list(runs);
        // Prefer work that is still running, otherwise restore the latest
        // saved run so its results and previews remain available after F5.
        const candidate = this.runs.find((item) => running(item.status)) || this.runs[0];
        if (candidate) await this.selectRun(candidate.id);
        else {
          this.stopListening();
          this.activeRun = null;
          this.orders = [];
          this.selected = []; this.selectedOrderSnapshots = {};
          this.page = 1; this.pageInfo = { total: 0, total_pages: 1, counts: {} };
        }
      } catch (error) { this.error = error.message; }
      finally { this.loading = false; }
    },
    async selectRun(id) {
      const selectionSequence = ++this.runSelectionSequence;
      const run = await api.run(id, { include_orders: false });
      if (selectionSequence !== this.runSelectionSequence) return;
      this.stopEvents?.();
      this.runResyncSequence += 1;
      this.activeRun = run;
      this.fileProgress = createRunFileProgress(run.id);
      this.events = [];
      this.orders = [];
      this.page = 1; this.pageInfo = { total: 0, total_pages: 1, counts: {} };
      this.selected = []; this.selectedOrderSnapshots = {};
      await this.loadOrders(1);
      if (selectionSequence === this.runSelectionSequence && running(run.status)) this.listen(id);
    },
    stopListening() {
      this.runSelectionSequence += 1;
      this.stopEvents?.();
    },
    listen(id) {
      this.stopEvents?.();
      let disconnect;
      const stop = () => {
        if (this.stopEvents !== stop) return;
        this.stopEvents = null;
        this.connection = "closed";
        disconnect?.();
      };
      const ownsConnection = () => this.stopEvents === stop && String(this.activeRun?.id) === String(id);
      this.stopEvents = stop;
      disconnect = connectRunEvents(id, {
        onState: async (state) => {
          if (!ownsConnection()) return;
          this.connection = state;
          if (state === "reconnecting") await this.resync(id).catch(() => {});
        },
        onEvent: (event) => {
          if (ownsConnection()) this.applyEvent(event);
        },
      });
    },
    async resync(id = this.activeRun?.id) {
      if (!id || String(this.activeRun?.id) !== String(id)) return;
      const selectionSequence = this.runSelectionSequence;
      const resyncSequence = ++this.runResyncSequence;
      const run = await api.run(id, { include_orders: false });
      if (selectionSequence !== this.runSelectionSequence || resyncSequence !== this.runResyncSequence || String(this.activeRun?.id) !== String(id)) return;
      this.activeRun = run;
      await this.loadOrders(this.page);
      // Проверка завершилась: комплекты, скрытые как «в обработке», показываются.
      if (!runIsActive(run.status)) useKitsStore().scheduleRefresh(0);
    },
    // Комплекты Sborka запуска (GET /api/checks/{id}/kits): значок и предупреждение при
    // возврате, в том числе для старых проверок и проверок без главного заказа.
    async loadKits(runId, { force = false } = {}) {
      if (!runId) return;
      const now = Date.now();
      if (!force && now - (this.runKitsLoadedAt[runId] || 0) < 20000) return;
      this.runKitsLoadedAt[runId] = now;
      const result = await api.runKits(runId);
      this.runKits[runId] = result?.kits || {};
      if (String(this.activeRun?.id) === String(runId)) this._applyKits(runId);
    },
    _applyKits(runId) {
      const kits = this.runKits[runId];
      if (!kits) return;
      const apply = (order) => {
        const kit = kits[String(order.order_id ?? order.id)];
        if (kit && !order.kit) order.kit = kit;
      };
      this.orders.forEach(apply);
      Object.values(this.selectedOrderSnapshots).forEach(apply);
    },
    async refreshOrders(id = this.activeRun?.id) {
      if (!id) return;
      await this.loadOrders(this.page);
    },
    // Принятое исправление Callas меняет заказ (новая ревизия PDF, статус, замечания, превью). Прогон к
    // этому моменту обычно завершён и поток событий закрыт, поэтому перечитываем и прогон, и страницу заказов.
    async refreshAfterFix(id = this.activeRun?.id) {
      if (!id || String(this.activeRun?.id) !== String(id)) return;
      const selectionSequence = this.runSelectionSequence;
      try {
        const run = await api.run(id, { include_orders: false });
        if (selectionSequence === this.runSelectionSequence && String(this.activeRun?.id) === String(id)) this.activeRun = run;
      } catch { /* счётчики обновятся при следующей загрузке */ }
      if (selectionSequence === this.runSelectionSequence && String(this.activeRun?.id) === String(id)) {
        await this.loadOrders(this.page).catch(() => {});
        useKitsStore().scheduleRefresh();
      }
    },
    // Заказ из ответа действия ({order: <DTO>}, например PUT/DELETE …/fold): заменить карточку без
    // перечитывания страницы. Прогон к этому моменту обычно завершён и поток событий закрыт.
    applyOrderUpdate(order) {
      if (!order || typeof order !== "object") return;
      const orderData = decorateOrder(order, this.activeRun?.id);
      orderEventRevision += 1;
      useKitsStore().applyOrderUpdate(orderData);
      const index = this.orders.findIndex((item) => sameOrderIdentity(item, orderData));
      if (index >= 0) {
        const previous = this.orders[index];
        const updated = { ...previous, ...orderData };
        this.orders.splice(index, 1, updated);
        const id = orderIdentity(updated);
        if (this.selected.includes(id)) this.selectedOrderSnapshots[id] = updated;
        this._dropSelectionWhenPrintBecomesBlocked(id, previous, updated);
        return;
      }
      const key = Object.keys(this.selectedOrderSnapshots).find((item) => sameOrderIdentity(this.selectedOrderSnapshots[item], orderData));
      if (key) {
        const previous = this.selectedOrderSnapshots[key];
        const updated = { ...previous, ...orderData };
        this.selectedOrderSnapshots[key] = updated;
        this._dropSelectionWhenPrintBecomesBlocked(key, previous, updated);
      }
    },
    applyEvent(event) {
      this.events.unshift(event);
      this.events = this.events.slice(0, 100);
      if (event.run_id && this.activeRun && String(event.run_id) !== String(this.activeRun.id)) return;
      applyRunFileProgressEvent(this.fileProgress, event);
      const kits = useKitsStore();
      kits.onRunEvent(event);
      if (event.processed != null && event.total) this.activeRun.progress = Math.round(event.processed / event.total * 100);
      Object.assign(this.activeRun || {}, event.run || {});
      const orderData = event.order ? decorateOrder(event.order, this.activeRun?.id) : null;
      if (orderData && !orderData.kit) {
        const kit = this.runKits[this.activeRun?.id]?.[String(orderData.order_id ?? orderData.id)];
        if (kit) orderData.kit = kit;
      }
      if (orderData || event.order_id != null) orderEventRevision += 1;
      if (orderData) {
        const id = orderIdentity(orderData);
        let index = this.orders.findIndex((item) => sameOrderIdentity(item, orderData));
        if (index < 0 && !orderData.aggregate_id && orderData.customer_id == null) {
          const matches = this.orders.map((item, itemIndex) => ({ item, itemIndex }))
            .filter(({ item }) => String(item.order_id ?? item.id) === String(orderData.order_id ?? orderData.id));
          if (matches.length === 1) index = matches[0].itemIndex;
        }
        const resolvedId = index >= 0 ? orderIdentity(this.orders[index]) : id;
        if (index < 0) {
          const selectedKey = Object.keys(this.selectedOrderSnapshots).find((key) => sameOrderIdentity(this.selectedOrderSnapshots[key], orderData));
          const selectedSnapshot = this.selectedOrderSnapshots[selectedKey || id];
          if (selectedSnapshot) {
            const updatedSelection = { ...selectedSnapshot, ...orderData };
            const snapshotId = selectedKey || id;
            this.selectedOrderSnapshots[snapshotId] = updatedSelection;
            this._dropSelectionWhenPrintBecomesBlocked(snapshotId, selectedSnapshot, updatedSelection);
          }
          const status = orderData.status || "detected";
          const terminal = terminalStatuses.includes(status);
          const query = this.search.trim().toLowerCase();
          const text = [orderData.order_id, orderData.id, orderData.customer_id, ...(orderData.files || []).map((file) => file.filename)].join(" ").toLowerCase();
          // Во время проверки заказ в обработке карточкой не появляется (только счётчик).
          const hidden = terminal || (runIsActive(this.activeRun?.status) && isPendingOrder(orderData));
          const matchesPage = !hidden && matchesStatusFilter(orderData, this.filter) && (!query || text.includes(query));
          // Заказ комплекта живёт в карточке комплекта, а не в общем списке.
          const inKit = orderData.aggregate_id != null && kits.groupedSet.has(String(orderData.aggregate_id));
          if (matchesPage && this.page === 1 && !inKit) {
            // New SSE orders append in discovery order; unshift would replace
            // the first visible card on every completed order. The next API
            // refresh supplies the canonical page in the same stable order.
            if (this.orders.length < this.pageSize) this.orders.push(orderData);
          }
        } else {
          const previous = this.orders[index];
          const updated = { ...previous, ...orderData };
          this.orders.splice(index, 1, updated);
          if (this.selected.includes(resolvedId)) this.selectedOrderSnapshots[resolvedId] = updated;
          this._dropSelectionWhenPrintBecomesBlocked(resolvedId, previous, updated);
        }
      } else if (event.order_id != null) {
        const eventOrder = { aggregate_id: event.aggregate_id, customer_id: event.customer_id, order_id: event.order_id, id: event.id };
        const id = orderIdentity(eventOrder);
        let index = this.orders.findIndex((item) => sameOrderIdentity(item, eventOrder));
        if (index < 0 && event.aggregate_id == null && event.customer_id == null) {
          const matches = this.orders.map((item, itemIndex) => ({ item, itemIndex }))
            .filter(({ item }) => String(item.order_id ?? item.id) === String(event.order_id));
          if (matches.length === 1) index = matches[0].itemIndex;
        }
        if (event.status) {
          const selectedKey = Object.keys(this.selectedOrderSnapshots).find((key) => sameOrderIdentity(this.selectedOrderSnapshots[key], eventOrder));
          const snapshotId = selectedKey || id;
          const previous = (index >= 0 ? this.orders[index] : null) || this.selectedOrderSnapshots[snapshotId];
          if (previous) {
            const updated = { ...previous, status: event.status };
            if (index >= 0) this.orders.splice(index, 1, updated);
            const resolvedId = index >= 0 ? orderIdentity(this.orders[index]) : snapshotId;
            if (this.selected.includes(resolvedId)) this.selectedOrderSnapshots[resolvedId] = updated;
            this._dropSelectionWhenPrintBecomesBlocked(resolvedId, previous, updated);
          }
        }
      }
      if (event.order || event.status) {
        this.scheduleOrdersRefresh();
      }
      if (["run.completed", "run.failed", "run.cancelled"].includes(event.type)) {
        this.stopEvents?.();
        this.connection = "closed";
        this.resync().catch(() => {});
      }
    },
    // Не чаще раза в ORDER_PAGE_REFRESH_MS, и не позже чем через него после события
    // (прежний дебаунс 600 мс при непрерывном потоке событий откладывал перечитывание).
    scheduleOrdersRefresh() {
      if (orderPageRefreshTimer) return;
      orderPageRefreshTimer = setTimeout(() => {
        orderPageRefreshTimer = null;
        this.loadOrders(this.page).catch(() => {});
      }, ORDER_PAGE_REFRESH_MS);
    },
    async start(options) {
      this.loading = true;
      const selectionSequence = this.runSelectionSequence;
      try {
        const run = await api.start(options);
        if (selectionSequence !== this.runSelectionSequence) return;
        this.drawerOpen = false;
        await this.selectRun(run.id);
        await this.refreshRuns();
      } finally {
        this.loading = false;
      }
    },
    async refreshRuns() { this.runs = list(await api.runs()); },
    async cancel() { if (this.activeRun) { await api.cancel(this.activeRun.id); await this.resync(); } },
    toggle(order) {
      const id = orderIdentity(order);
      if (this.selected.includes(id)) {
        this.selected = this.selected.filter((item) => item !== id);
        delete this.selectedOrderSnapshots[id];
      } else {
        this.selected = [...this.selected, id];
        this.selectedOrderSnapshots[id] = order;
      }
    },
    toggleAllFiltered() {
      const ids = this.filteredOrders.map((order) => orderIdentity(order));
      const allSelected = ids.length > 0 && ids.every((id) => this.selected.includes(id));
      if (allSelected) {
        this.selected = this.selected.filter((id) => !ids.includes(id));
        ids.forEach((id) => delete this.selectedOrderSnapshots[id]);
      } else {
        this.selected = [...new Set([...this.selected, ...ids])];
        this.filteredOrders.forEach((order) => {
          const id = orderIdentity(order);
          this.selectedOrderSnapshots[id] = order;
        });
      }
    },
    clearSelection() { this.selected = []; this.selectedOrderSnapshots = {}; },
    returnDesignEnabled(order) {
      const id = orderIdentity(order);
      return this.returnDesign[id]?.design !== false;
    },
    returnDesignCost(order) {
      const id = orderIdentity(order);
      return this.returnDesign[id]?.design_cost ?? "0";
    },
    setReturnDesign(order, design) {
      const id = orderIdentity(order);
      const designCost = this.returnDesign[id]?.design_cost ?? "0";
      this.returnDesign[id] = { design, design_cost: designCost };
    },
    setReturnDesignCost(order, designCost) {
      const id = orderIdentity(order);
      this.returnDesign[id] = {
        design: this.returnDesign[id]?.design !== false,
        design_cost: designCost || "0",
      };
    },
    // Заказ из карточки комплекта (снимок с подсказками комплекта) важнее строки списка.
    returnSourceFor(order) {
      const id = orderIdentity(order);
      return Array.isArray(order?.kit_return_suggestions) ? order : this.orders.find((value) => orderIdentity(value) === id) || order;
    },
    returnCommentFor(order) {
      const id = orderIdentity(order);
      return this.returnComments[id] ?? this.returnComments[String(order.order_id ?? order.id)]
        ?? defaultReturnComment(this.returnSourceFor(order), id);
    },
    /**
     * Причины возврата заказа, назначенные в карточке, построчно ({ source, custom, text }),
     * чтобы диалог возврата мог убрать любую из них. Если комментарий не совпадает
     * с черновиком (назначен иначе), строки текста считаются своим комментарием.
     */
    returnLinesFor(order) {
      const text = this.returnCommentFor(order);
      if (!text) return [];
      const draft = peekReturnDraft(orderIdentity(order));
      if (draft && buildReturnComment(draft.selected, draft.custom) === text) return returnCommentLines(draft.selected, draft.custom);
      const preselected = preselectedReasons(this.returnSourceFor(order));
      if (!draft?.touched && buildReturnComment(preselected) === text) return returnCommentLines(preselected);
      return text.split("\n").map((line) => line.trim()).filter(Boolean).map((line) => ({ source: line, custom: true, text: line }));
    },
    // Заменить причины заказа (как если бы оператор изменил их в карточке).
    setReturnLines(order, lines) {
      const draft = returnDraft(orderIdentity(order));
      draft.selected = lines.filter((line) => !line.custom).map((line) => line.source);
      draft.custom = lines.filter((line) => line.custom).map((line) => line.source).join("\n");
      draft.touched = true;
      draft.reviewed = true;
      delete this.returnComments[String(order.order_id ?? order.id)];
      this.setReturnComment(order, buildReturnComment(draft.selected, draft.custom));
    },
    removeReturnLine(order, line) {
      this.setReturnLines(order, this.returnLinesFor(order).filter((item) => !(item.source === line.source && item.custom === line.custom)));
    },
    clearReturnLines(order) {
      this.setReturnLines(order, []);
    },
    setReturnComment(order, comment) {
      const id = orderIdentity(order);
      if (comment) this.returnComments[id] = comment;
      else delete this.returnComments[id];
    },
    async decide(order, decision) {
      await api.correction(this.activeRun.id, order.aggregate_id ?? order.order_id ?? order.id, { decision });
      await this.resync();
      // Заказ комплекта показан в карточке комплекта: перечитать её страницу.
      useKitsStore().scheduleRefresh();
    },
    // options.orders — повторная отправка уже снятых с выбора заказов.
    async act(action, comment, conflictStrategy = "replace", confirmFailed = false, options = {}) {
      const retry = Array.isArray(options.orders);
      const selectedOrders = retry ? options.orders : this.selectedOrders;
      if (!retry && (action === "force-print" || (action === "print" && !this.canPrint))) {
        throw new Error((this.selectedOrders.some((order) => (order.print_blockers || []).length) && this.printBlockReason) || "В печать можно отправить только заказы, прошедшие все обязательные проверки.");
      }
      const forcedSelected = action === "print" && (retry ? Boolean(confirmFailed) : this.printNeedsConfirmation);
      if (forcedSelected && !confirmFailed) {
        throw new Error("Заказ с ошибками: отправка в печать требует подтверждения оператора.");
      }
      const order_ids = selectedOrders.map((order) => order.aggregate_id ?? order.order_id ?? order.id);
      const run_id = this.activeRun?.id;
      const isPrint = action === "print";
      const responses = isPrint
        ? [await api.preparePrint({
          order_ids,
          run_id,
          conflict_strategy: conflictStrategy,
          confirm_failed_processing: forcedSelected,
        })]
        : (await Promise.all(rejectGroups(selectedOrders).map(async (group) => {
          // Заказы одного комплекта — по очереди, главный первым: Sborka возвращает
          // весь комплект через главный заказ, остальные бэкенд догоняет локально.
          const groupResponses = [];
          for (const order of group) {
            const identity = orderIdentity(order);
            const orderId = order.aggregate_id ?? order.order_id ?? order.id;
            groupResponses.push(await api.prepareReject({
              order_ids: [orderId],
              run_id,
              // Диалог возврата передаёт общие причины объектом { selected, custom }.
              comment: comment && typeof comment === "object"
                ? combineReturnComment(this.returnCommentFor(order), comment.selected, comment.custom)
                : [this.returnCommentFor(order), comment].filter(Boolean).join("\n"),
              ...(this.returnDesign[identity] || this.returnDesign[String(order.order_id ?? order.id)] || { design: true, design_cost: "0" }),
              conflict_strategy: conflictStrategy,
            }));
          }
          return groupResponses;
        }))).flat();
      const result = responses.flatMap((response) => list(response));
      if (isPrint) this.lastPrintSummary = responses[0]?.print_summary || null;
      const resultIdentity = (item) => {
        const direct = orderIdentity(item);
        if (direct && !direct.startsWith("legacy:")) return direct;
        const matches = selectedOrders.filter((order) =>
          String(order.order_id ?? order.id) === String(item.order_id ?? item.id)
          || String(order.aggregate_id ?? "") === String(item.order_id ?? item.id)
        );
        return matches.length === 1 ? orderIdentity(matches[0]) : direct || String(item.order_id);
      };
      for (const item of result) {
        const identity = resultIdentity(item);
        this.actionResults[identity] = item;
        const order = this.orders.find((value) => orderIdentity(value) === identity);
        if (order) order.action_result = item;
      }
      const conflict = result.find((item) => item.status === "conflict");
      if (conflict) {
        this.conflictPrompt = {
          action,
          comment,
          orderId: resultIdentity(conflict),
          confirmFailed: forcedSelected,
          conflict: conflict.conflict,
        };
        return result;
      }
      this.conflictPrompt = null;
      this.kitIncompletePrompt = isPrint ? kitIncompletePromptFor(result, selectedOrders, resultIdentity, forcedSelected) : null;
      const completedIds = new Set(result
        .filter((item) => item.status === "prepared")
        .map(resultIdentity));
      const terminalStatus = this._terminalStatusForAction(action);
      // The API response confirms that the files have already been moved.
      // Update the active queue immediately instead of waiting for a second
      // orders request, which can briefly return a stale run snapshot.
      this._markOrdersTerminal(completedIds, terminalStatus);
      if (action === "reject") {
        completedIds.forEach((id) => {
          delete this.returnComments[id];
          delete this.returnDesign[id];
          clearReturnDraft(id);
        });
        this.selected = this.selected.filter((id) => !completedIds.has(String(id)));
        completedIds.forEach((id) => delete this.selectedOrderSnapshots[id]);
      } else {
        this.clearSelection();
      }
      // Print/reject preparation changes order actions only. Keep the active
      // run object intact so its verification progress cannot jump or reset.
      await this.refreshOrders(run_id);
      useKitsStore().scheduleRefresh(300);
      // Do not let a cached/stale orders response put a completed order back
      // into the active work queue.
      this._markOrdersTerminal(completedIds, terminalStatus);
      return result;
    },
    _markOrdersTerminal(orderIds, status) {
      orderIds.forEach((id) => {
        const index = this.orders.findIndex(
          (order) => orderIdentity(order) === id
        );
        if (index >= 0) {
          this.orders.splice(index, 1, { ...this.orders[index], status });
        }
      });
    },
    _terminalStatusForAction(action) {
      return action === "print" ? "accepted_for_print" : "returned_for_rework";
    },
    _dropSelectionWhenPrintBecomesBlocked(id, previous, updated) {
      if (isOrderSendable(previous) && !isOrderSendable(updated)) {
        this.selected = this.selected.filter((selectedId) => String(selectedId) !== String(id));
        delete this.selectedOrderSnapshots[id];
      }
    },
  },
});
