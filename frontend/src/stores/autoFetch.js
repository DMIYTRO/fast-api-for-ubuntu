import { defineStore } from "pinia";
import { orderFetchApi } from "../services/orderFetch.js";

export const AUTO_FETCH_POLL_MS = 3000;
let pollTimer = null;
let polling = false;

// Таймер «Получить заказ» живёт на сервере (services/auto_fetch.py): здесь только кнопка,
// состояние и опрос. После рестарта сервера он выключен. Новый запуск проверки, который
// стартовал таймер, объявляется через newRunId — дашборд переключается на него.
export const useAutoFetchStore = defineStore("autoFetch", {
  state: () => ({
    snapshot: null,
    receivedAt: 0,
    available: true,
    switching: false,
    error: "",
    knownRunId: undefined, // undefined — первый снимок ещё не получен
    newRunId: null,
  }),
  getters: {
    enabled: (state) => Boolean(state.snapshot?.enabled),
    intervalSeconds: (state) => Number(state.snapshot?.interval_seconds) || null,
  },
  actions: {
    apply(snapshot) {
      this.snapshot = snapshot;
      this.receivedAt = Date.now();
      const runId = snapshot?.last_cycle?.run_id || null;
      if (this.knownRunId === undefined) this.knownRunId = runId;
      else if (runId && runId !== this.knownRunId) {
        this.knownRunId = runId;
        this.newRunId = runId;
      }
    },
    async initialize() {
      await this.refresh();
      this.schedule();
    },
    async refresh() {
      try {
        this.apply(await orderFetchApi.autoStatus());
        this.available = true;
      } catch (error) {
        if (error?.status === 404) { this.available = false; this.stop(); }
        else if (error?.status === 401) this.stop();
        // Сетевая ошибка: прежний снимок остаётся, следующий опрос повторит запрос.
      }
    },
    async toggle(options) {
      if (this.switching) return;
      this.switching = true;
      this.error = "";
      try {
        this.apply(await orderFetchApi.autoSwitch(!this.enabled, options));
      } catch (error) {
        this.error = error?.message || "Не удалось переключить таймер";
      } finally {
        this.switching = false;
      }
    },
    async setInterval(seconds) {
      this.error = "";
      try {
        this.apply(await orderFetchApi.autoInterval(seconds));
      } catch (error) {
        this.error = error?.message || "Не удалось изменить интервал таймера";
      }
    },
    schedule() {
      if (pollTimer || !this.available) return;
      polling = true;
      const timer = setTimeout(async () => {
        await this.refresh();
        if (pollTimer !== timer) return;
        pollTimer = null;
        if (polling) this.schedule();
      }, AUTO_FETCH_POLL_MS);
      pollTimer = timer;
    },
    stop() {
      polling = false;
      if (pollTimer) clearTimeout(pollTimer);
      pollTimer = null;
    },
  },
});
