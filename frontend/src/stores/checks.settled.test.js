import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useChecksStore, ORDER_PAGE_REFRESH_MS } from "./checks.js";
import { useKitsStore } from "./kits.js";
import { api } from "../services/api.js";
import * as events from "../services/events.js";

const page = (extra = {}) => ({ items: [], total: 0, total_pages: 1, counts: { all: 0 }, ...extra });

describe("settled-only order list during an active run", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    localStorage.clear();
    vi.restoreAllMocks();
    vi.spyOn(events, "connectRunEvents").mockReturnValue(vi.fn());
    vi.spyOn(api, "runKits").mockResolvedValue({ kits: {} });
    vi.spyOn(api, "kitGroups").mockResolvedValue({ kits: [], grouped_order_ids: [] });
  });
  afterEach(() => vi.useRealTimers());

  it("asks only for settled orders while running and shows the counter", async () => {
    vi.spyOn(api, "run").mockResolvedValue({ id: "r1", status: "running" });
    const orders = vi.spyOn(api, "orders").mockResolvedValue(page({
      items: [{ order_id: "1", aggregate_id: "a1", status: "passed" }],
      total: 1, counts: { all: 1, passed: 1 }, pending_count: 12, orders_total: 13,
    }));
    const store = useChecksStore();
    await store.selectRun("r1");
    expect(orders.mock.calls[0][1]).toMatchObject({ settled_only: true, exclude_kits: true });
    expect(store.pendingCounter.label).toBe("В обработке: 12 из 13");
    expect(api.kitGroups).toHaveBeenCalledWith("r1", { active_only: true, settled_only: true });
    const kitOrders = vi.spyOn(api, "kitOrders").mockResolvedValue({ items: [], members: [], total: 0, total_pages: 1 });
    await useKitsStore().loadPage("100", 1).catch(() => {});
    expect(kitOrders.mock.calls[0][2]).toMatchObject({ settled_only: true });
  });

  it("does not use the filter for a finished run", async () => {
    vi.spyOn(api, "run").mockResolvedValue({ id: "r1", status: "completed" });
    const orders = vi.spyOn(api, "orders").mockResolvedValue(page({ pending_count: 3, orders_total: 3 }));
    const store = useChecksStore();
    await store.selectRun("r1");
    expect(orders.mock.calls[0][1].settled_only).toBeUndefined();
    expect(store.pendingCounter).toBeNull();
    expect(api.kitGroups).toHaveBeenCalledWith("r1", { active_only: true });
  });

  it("keeps pending orders from SSE out of the cards and refetches at most once per second", async () => {
    vi.spyOn(api, "run").mockResolvedValue({ id: "r1", status: "running" });
    const orders = vi.spyOn(api, "orders").mockResolvedValue(page({ pending_count: 2, orders_total: 2 }));
    const store = useChecksStore();
    store.filter = "all"; // нужны заказы любого статуса
    await store.selectRun("r1");
    useKitsStore().loaded = true;
    vi.useFakeTimers();
    orders.mockClear();
    store.applyEvent({ type: "order.detected", run_id: "r1", order: { order_id: "1", aggregate_id: "a1", status: "detected" } });
    store.applyEvent({ type: "order.checked", run_id: "r1", order: { order_id: "2", aggregate_id: "a2", status: "processing" } });
    expect(store.filteredOrders).toHaveLength(0);
    for (let index = 0; index < 20; index += 1) {
      store.applyEvent({ type: "preview.created", run_id: "r1", order: { order_id: "2", aggregate_id: "a2", status: "processing" } });
      vi.advanceTimersByTime(100);
    }
    // 2 s of continuous events → 2 refetches, not 0 (old trailing debounce) or 22.
    expect(orders.mock.calls.length).toBe(2);
    store.applyEvent({ type: "order.completed", run_id: "r1", order: { order_id: "1", aggregate_id: "a1", status: "warning" } });
    expect(store.filteredOrders.map((order) => order.order_id)).toEqual(["1"]);
    vi.advanceTimersByTime(ORDER_PAGE_REFRESH_MS);
    expect(orders.mock.calls.length).toBe(3);
  });

  it.each([[null, "passed"], ["all", "passed"], ["error", "error"]])("opens the tab for a saved filter %s", (saved, expected) => {
    if (saved) localStorage.setItem("im-filter", saved);
    expect(useChecksStore().filter).toBe(expected);
  });
});
