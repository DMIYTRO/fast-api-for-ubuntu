import { defineStore } from "pinia";
import { api } from "../services/api.js";
import { orderIdentity } from "./orderIdentity.js";
import { buildReturnComment, returnDraft } from "./returnDrafts.js";
import { decorateOrder, isOrderPrintable, runIsActive, useChecksStore } from "./checks.js";
import { actionResultView } from "../components/actionResult.js";
import {
  KIT_PAGE_SIZE, kitMatchesSearch, kitMatchesStatusFilter, orderThumbnails,
} from "../components/kitCard.js";

// Головные карточки комплектов Sborka (GET /api/checks/{id}/kit-groups и …/kit-groups/{main}/orders).
// Свёрнутая карточка живёт на сводке; страница из 20 строк загружается при раскрытии, следующая —
// заранее (данные и миниатюры). Строка раскрывается полной карточкой заказа (OrderCard).

const MEMBER_PAGE_SIZE = 100;
const REFRESH_DELAY_MS = 800;
let refreshTimer;
let refreshDueAt = 0;
const REFRESH_MAX_WAIT_MS = 5000;
let summariesSequence = 0;
const pageSequences = new Map();

const pageKey = (mainId, filter, page) => `${mainId}|${filter}|${page}`;
const idOf = (order) => String(order?.aggregate_id ?? order?.order_id ?? order?.id ?? "");
const newView = () => ({ open: false, filter: "all", page: 1, shownKey: "", expandedId: null, loading: false, error: "", note: null });

/** Прогрев кэша браузера миниатюрами следующей страницы. Подменяется в тестах. */
export const thumbnailPreloader = {
  preload(url) {
    if (!url || typeof Image === "undefined") return;
    const image = new Image();
    image.decoding = "async";
    image.src = url;
  },
};

export const useKitsStore = defineStore("kits", {
  state: () => ({
    runId: null,
    summaries: [],
    groupedIds: [],
    loaded: false,
    error: "",
    views: {},
    pages: {},
    members: {},
    kitComments: {},
    // Последнее действие карточки комплекта: { action, ids: [orderIdentity], orderIds: {identity: № заказа} }.
    kitActions: {},
  }),
  getters: {
    groupedSet: (state) => new Set(state.groupedIds.map(String)),
    summaryOf: (state) => (mainId) => state.summaries.find((kit) => String(kit.main_id) === String(mainId)) || null,
    viewOf: (state) => (mainId) => state.views[mainId] || newView(),
    /** Текущая страница таблицы комплекта: последняя загруженная (без мигания при подгрузке). */
    pageOf: (state) => (mainId) => state.pages[state.views[mainId]?.shownKey] || null,
    // Комплекты под общим фильтром и поиском дашборда.
    visibleSummaries() {
      const checks = useChecksStore();
      const runKits = checks.runKits?.[this.runId] || {};
      return this.summaries.filter((summary) => {
        if (!kitMatchesStatusFilter(summary, checks.filter)) return false;
        const query = checks.search.trim();
        if (!query) return true;
        const main = String(summary.main_id);
        const ids = new Set((this.members[main] || []).map((member) => String(member.order_id)));
        for (const [orderId, kit] of Object.entries(runKits)) {
          if (String(kit?.main_id) !== main) continue;
          ids.add(orderId);
          (kit.member_ids || []).forEach((id) => ids.add(String(id)));
        }
        return kitMatchesSearch(summary, query, [...ids]);
      });
    },
  },
  actions: {
    reset(runId = null) {
      clearTimeout(refreshTimer);
      refreshDueAt = 0;
      summariesSequence += 1;
      pageSequences.clear();
      this.runId = runId;
      this.summaries = []; this.groupedIds = []; this.loaded = false; this.error = "";
      this.views = {}; this.pages = {}; this.members = {}; this.kitComments = {}; this.kitActions = {};
    },
    /** Вызывается после загрузки списка заказов: новый запуск — сброс и загрузка сводок. */
    ensureRun(runId) {
      if (!runId) return;
      if (String(this.runId) === String(runId)) return;
      this.reset(runId);
      this.loadSummaries().catch(() => {});
    },
    async loadSummaries() {
      const runId = this.runId;
      if (!runId) return;
      const sequence = ++summariesSequence;
      try {
        // Идёт проверка: комплект с заказами в обработке головной карточкой не показывается.
        const active = runIsActive(useChecksStore().activeRun?.status);
        const result = await api.kitGroups(runId, active ? { active_only: true, settled_only: true } : { active_only: true });
        if (sequence !== summariesSequence || String(this.runId) !== String(runId)) return;
        this.summaries = Array.isArray(result?.kits) ? result.kits : [];
        const groupedIds = (result?.grouped_order_ids || []).map(String);
        const newlyGrouped = groupedIds.some((id) => !this.groupedSet.has(id));
        this.groupedIds = groupedIds;
        this.error = "";
        // Список одиночных заказов исключает комплекты по кэшу состава: если комплект
        // узнали только сейчас, перечитать страницу, чтобы её не заполняли пустоты.
        if (newlyGrouped && this.loaded) useChecksStore().loadOrders().catch(() => {});
        const present = new Set(this.summaries.map((kit) => String(kit.main_id)));
        for (const main of present) if (!this.views[main]) this.views[main] = newView();
        for (const main of Object.keys(this.views)) if (!present.has(main)) delete this.views[main];
      } catch (error) {
        if (sequence !== summariesSequence) return;
        this.error = error.message || "Не удалось загрузить комплекты";
      } finally {
        if (sequence === summariesSequence) this.loaded = true;
      }
    },
    /** Дебаунс: сводки и открытые страницы перечитываются после пачки событий. */
    scheduleRefresh(delay = REFRESH_DELAY_MS) {
      if (!this.runId) return;
      // Дебаунс с пределом: при непрерывном потоке событий сводки обновляются не реже раза в 5 с.
      const now = Date.now();
      if (!refreshDueAt) refreshDueAt = now + REFRESH_MAX_WAIT_MS;
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => {
        refreshDueAt = 0;
        this.refresh().catch(() => {});
      }, Math.max(0, Math.min(delay, refreshDueAt - now)));
    },
    async refresh() {
      if (!this.runId) return;
      await this.loadSummaries();
      const shown = new Set(Object.values(this.views).map((view) => view.shownKey).filter(Boolean));
      for (const key of Object.keys(this.pages)) if (!shown.has(key)) delete this.pages[key];
      await Promise.all(Object.entries(this.views)
        .filter(([, view]) => view.open && view.shownKey)
        .map(([main, view]) => this.loadPage(main, view.page, { force: true }).catch(() => {})));
    },
    _decorate(items, mainId) {
      const summary = this.summaryOf(mainId);
      const positions = new Map((this.members[mainId] || []).map((member) => [String(member.aggregate_id), member.position]));
      return (items || []).map((item) => {
        const order = decorateOrder(item, this.runId);
        // Возврат комплекта уходит в Sborka через один заказ: ему — подсказки всего комплекта.
        if (summary?.return_head_id && String(summary.return_head_id) === idOf(order)) {
          order.kit_return_suggestions = Array.isArray(summary.return_suggestions) ? summary.return_suggestions : [];
        }
        if (!order.kit?.main_id) {
          order.kit = {
            main_id: String(mainId),
            position: order.kit?.position ?? positions.get(idOf(order)) ?? null,
            size: summary?.size ?? null,
          };
        }
        return order;
      });
    },
    async _fetchPage(mainId, filter, page, pageSize = KIT_PAGE_SIZE) {
      const runId = this.runId;
      // Идёт проверка: заказы комплекта в обработке не грузятся (значок «в обработке N»).
      const params = { page, page_size: pageSize, filter };
      if (runIsActive(useChecksStore().activeRun?.status)) params.settled_only = true;
      const result = await api.kitOrders(runId, mainId, params);
      if (runId === this.runId && Array.isArray(result?.members)) this.members[mainId] = result.members;
      return {
        items: this._decorate(result?.items, mainId),
        page: result?.page || page,
        total: result?.total || 0,
        total_pages: Math.max(1, result?.total_pages || 1),
      };
    },
    async loadPage(mainId, page = 1, { force = false } = {}) {
      const main = String(mainId);
      if (!this.views[main]) this.views[main] = newView();
      const view = this.views[main];
      const runId = this.runId;
      const filter = view.filter;
      const key = pageKey(main, filter, page);
      view.page = page;
      if (!force && this.pages[key]) {
        view.shownKey = key;
        this._prefetch(main, filter, page + 1, this.pages[key].total_pages);
        return this.pages[key];
      }
      const sequence = (pageSequences.get(main) || 0) + 1;
      pageSequences.set(main, sequence);
      view.loading = true;
      try {
        const data = await this._fetchPage(main, filter, page);
        if (pageSequences.get(main) !== sequence || String(this.runId) !== String(runId)) return null;
        if (page > data.total_pages) return this.loadPage(main, data.total_pages, { force: true });
        this.pages[key] = data;
        view.shownKey = key;
        view.error = "";
        this._prefetch(main, filter, page + 1, data.total_pages);
        return data;
      } catch (error) {
        if (pageSequences.get(main) === sequence) {
          view.error = error?.status === 404 ? "Комплекта больше нет в этой проверке." : error.message || "Не удалось загрузить заказы комплекта";
          if (error?.status === 404) this.scheduleRefresh(0);
        }
        return null;
      } finally {
        if (pageSequences.get(main) === sequence) view.loading = false;
      }
    },
    _prefetch(mainId, filter, page, totalPages) {
      if (page > totalPages) return;
      const key = pageKey(mainId, filter, page);
      const warm = (data) => data?.items?.forEach((order) => orderThumbnails(order).forEach((thumb) => thumbnailPreloader.preload(thumb.url)));
      if (this.pages[key]) return;
      const runId = this.runId;
      this._fetchPage(mainId, filter, page).then((data) => {
        if (String(this.runId) !== String(runId) || this.pages[key]) return;
        this.pages[key] = data;
        warm(data);
      }).catch(() => {});
    },
    toggleOpen(mainId) {
      const main = String(mainId);
      if (!this.views[main]) this.views[main] = newView();
      const view = this.views[main];
      view.open = !view.open;
      if (view.open && !view.shownKey) {
        const globalFilter = useChecksStore().filter;
        const summary = this.summaryOf(main);
        if (["error", "warning"].includes(globalFilter) && kitMatchesStatusFilter(summary, globalFilter)) view.filter = globalFilter;
        return this.loadPage(main, 1);
      }
      return null;
    },
    setFilter(mainId, filter) {
      const main = String(mainId);
      if (!this.views[main]) this.views[main] = newView();
      const view = this.views[main];
      view.open = true;
      view.filter = filter;
      view.expandedId = null;
      return this.loadPage(main, 1);
    },
    setPage(mainId, page) {
      const view = this.views[String(mainId)];
      if (!view) return null;
      view.expandedId = null;
      return this.loadPage(mainId, page);
    },
    expand(mainId, id) {
      const view = this.views[String(mainId)];
      if (!view) return;
      view.expandedId = String(view.expandedId) === String(id) ? null : String(id);
    },
    /** Лёгкий список всех активных заказов комплекта (для комментария комплекта). */
    async ensureMembers(mainId) {
      const main = String(mainId);
      if (!this.members[main]) await this._fetchPage(main, "all", 1, 1);
      return this.members[main] || [];
    },
    /** Полные DTO всех активных заказов комплекта: page_size 100, по страницам. */
    async loadAllMembers(mainId) {
      const main = String(mainId);
      const runId = this.runId;
      const first = await this._fetchPage(main, "all", 1, MEMBER_PAGE_SIZE);
      if (runId !== this.runId) return [];
      const orders = [...first.items];
      for (let page = 2; page <= first.total_pages; page += 1) {
        const next = await this._fetchPage(main, "all", page, MEMBER_PAGE_SIZE);
        if (runId !== this.runId) return [];
        orders.push(...next.items);
      }
      const seen = new Set();
      return orders.filter((order) => {
        const id = orderIdentity(order);
        if (seen.has(id)) return false;
        seen.add(id);
        return true;
      });
    },
    /**
     * Чекбокс главного заказа выбирает (или снимает) весь комплект, а не только строки открытой
     * страницы: печать и возврат главного в Sborka всё равно затрагивают весь комплект.
     * Выбор главного ставится сразу, остальные заказы подгружаются по страницам (page_size 100).
     */
    async setKitSelection(mainId, select) {
      const checks = useChecksStore();
      const main = String(mainId);
      const runId = this.runId;
      const epoch = checks.selectionEpoch;
      if (!select) {
        const members = await this.ensureMembers(main);
        if (runId !== this.runId) return 0;
        const ids = new Set(members.map(orderIdentity));
        checks.selected = checks.selected.filter((id) => !ids.has(id));
        for (const id of ids) delete checks.selectedOrderSnapshots[id];
        return ids.size;
      }
      const orders = await this.loadAllMembers(main);
      // Пока комплект подгружался, оператор мог переключить вкладку — выбор уже сброшен.
      if (runId !== this.runId || epoch !== checks.selectionEpoch) return 0;
      const chosen = [];
      for (const order of orders) {
        const id = orderIdentity(order);
        chosen.push(id);
        checks.selectedOrderSnapshots[id] = order;
      }
      checks.selected = [...new Set([...checks.selected, ...chosen])];
      return chosen.length;
    },
    /**
     * Выбрать заказы комплекта для печати/возврата через общий ActionBar (checks.act):
     * печать — только готовые к печати (зелёные и жёлтые), возврат — все активные.
     */
    async selectForAction(mainId, action) {
      const checks = useChecksStore();
      const orders = await this.loadAllMembers(mainId);
      const chosen = action === "print" ? orders.filter(isOrderPrintable) : orders;
      // Итоги прошлого действия по комплекту больше не показываются.
      for (const order of orders) delete checks.actionResults[orderIdentity(order)];
      this.kitActions[String(mainId)] = {
        action,
        ids: chosen.map(orderIdentity),
        orderIds: Object.fromEntries(chosen.map((order) => [orderIdentity(order), String(order.order_id ?? order.id)])),
      };
      checks.clearSelection();
      const ids = [];
      for (const order of chosen) {
        const id = orderIdentity(order);
        ids.push(id);
        checks.selectedOrderSnapshots[id] = order;
      }
      checks.selected = ids;
      return {
        total: orders.length,
        selected: chosen.length,
        skipped: orders.length - chosen.length,
      };
    },
    /**
     * Итог последнего действия карточки комплекта по checks.actionResults его заказов:
     * { tone: "ok" | "error", lines } или null, пока ответа нет (или диалог отменён).
     */
    actionOutcome(mainId) {
      const entry = this.kitActions[String(mainId)];
      if (!entry) return null;
      const checks = useChecksStore();
      const results = entry.ids.map((id) => [id, checks.actionResults[id]]).filter(([, result]) => result);
      if (!results.length) return null;
      const print = entry.action === "print";
      const number = (id, result) => String(entry.orderIds[id] ?? result.order_id ?? id);
      const failed = results.filter(([, result]) => !["prepared", "pending"].includes(result.status));
      const prepared = results.filter(([, result]) => result.status === "prepared").length;
      const lines = [];
      if (failed.length) {
        const byMessage = new Map();
        for (const [id, result] of failed) {
          const text = actionResultView(result).text;
          if (!byMessage.has(text)) byMessage.set(text, []);
          byMessage.get(text).push(number(id, result));
        }
        const title = print ? "В печать не отправлено" : "Возврат комплекта не выполнен";
        const numbers = (ids) => `№ ${ids.join(", ")}`;
        if (byMessage.size === 1) {
          const [[text, ids]] = [...byMessage];
          lines.push(`${title}: ${text}${failed.length < results.length ? ` — ${numbers(ids)}` : ""}`);
        } else {
          lines.push(`${title}:`);
          for (const [text, ids] of byMessage) lines.push(`${text} — ${numbers(ids)}`);
        }
      }
      if (prepared) lines.push(`${print ? "Отправлено в печать" : "Возвращено"} ${prepared}`);
      return { tone: failed.length ? "error" : "ok", lines };
    },
    dismissActionOutcome(mainId) {
      delete this.kitActions[String(mainId)];
    },
    commentOf(mainId) {
      return this.kitComments[String(mainId)] || { comment: "", reasons: [], custom: "" };
    },
    /** Сколько заказов комплекта имеют назначенный комментарий комплекта. */
    assignedCount(mainId) {
      const checks = useChecksStore();
      const comment = this.kitComments[String(mainId)]?.comment;
      if (!comment) return 0;
      return (this.members[String(mainId)] || []).filter((member) => checks.returnCommentFor(member) === comment).length;
    },
    /** «Назначить всем»: один комментарий возврата каждому активному заказу комплекта. */
    async assignKitComment(mainId, { reasons = [], custom = "" } = {}) {
      const main = String(mainId);
      const checks = useChecksStore();
      const text = String(custom || "").trim();
      const comment = buildReturnComment(reasons, text);
      if (!comment) return 0;
      const members = await this.ensureMembers(main);
      for (const member of members) {
        checks.setReturnComment(member, comment);
        // Черновик причин заказа: карточка (ReturnReasons) покажет тот же выбор и не перезапишет его.
        const draft = returnDraft(orderIdentity(member));
        draft.selected = [...reasons];
        draft.custom = text;
        draft.touched = true;
        draft.reviewed = true;
      }
      this.kitComments[main] = { comment, reasons: [...reasons], custom: text };
      return members.length;
    },
    /** «Снять со всех»: убрать комментарий возврата у всех заказов комплекта. */
    async clearKitComment(mainId) {
      const main = String(mainId);
      const checks = useChecksStore();
      const members = await this.ensureMembers(main);
      for (const member of members) {
        checks.setReturnComment(member, "");
        const draft = returnDraft(orderIdentity(member));
        draft.selected = [];
        draft.custom = "";
        draft.touched = true;
      }
      delete this.kitComments[main];
      return members.length;
    },
    /** Заказ из ответа действия (правка сгиба и т. п.) — заменить строку на месте. */
    applyOrderUpdate(order) {
      if (!order) return;
      const id = idOf(order);
      for (const [key, data] of Object.entries(this.pages)) {
        const index = data.items.findIndex((item) => idOf(item) === id);
        if (index < 0) continue;
        const main = key.split("|")[0];
        const [updated] = this._decorate([{ ...data.items[index], ...order }], main);
        data.items.splice(index, 1, updated);
      }
    },
    /** События запуска: изменения заказов — перечитать сводки и открытые страницы. */
    onRunEvent(event) {
      if (!event || !this.runId) return;
      if (event.run_id != null && String(event.run_id) !== String(this.runId)) return;
      if (event.order || event.status || event.order_id != null || ["run.completed", "run.failed", "run.cancelled"].includes(event.type)) {
        this.scheduleRefresh();
      }
    },
  },
});
