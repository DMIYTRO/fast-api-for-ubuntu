import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { thumbnailPreloader, useKitsStore } from "./kits.js";
import { useChecksStore } from "./checks.js";
import { clearReturnDrafts, peekReturnDraft } from "./returnDrafts.js";
import { orderIdentity } from "./orderIdentity.js";
import { api } from "../services/api.js";
import { kitMatchesSearch, kitMatchesStatusFilter, mainIssue, orderThumbnails } from "../components/kitCard.js";

const MAIN = "26234881";
const dto = (n, extra = {}) => ({
  aggregate_id: `36056:${n}`, customer_id: "36056", order_id: String(n), status: "passed",
  files: [{ id: `f${n}`, side: "face", filename: `(36056-${n})_face.pdf`, thumbnail_url: `/api/files/f${n}/preview?size=thumbnail` }],
  ...extra,
});
const member = (n, position, extra = {}) => ({ aggregate_id: `36056:${n}`, order_id: String(n), position, status: "passed", ...extra });
const summary = (extra = {}) => ({
  main_id: MAIN, size: 5, present: 4, incomplete: true, missing_ids: ["26234885"], customer_id: "36056", format: "90x50",
  status: "error", counts: { error: 1, warning: 1, passed: 2 }, active: 4, ...extra,
});

// members в порядке сервера: ошибка, предупреждение, затем по позиции.
const MEMBERS = [member(26234883, 3, { status: "error" }), member(26234882, 2, { status: "warning" }), member(26234881, 1), member(26234884, 4)];

/** Фейк ручки страницы комплекта по списку DTO (фильтр all/error/warning). */
function fakeKitOrders(orders, members) {
  return vi.spyOn(api, "kitOrders").mockImplementation(async (_run, _main, { page = 1, page_size = 20, filter = "all" }) => {
    const filtered = orders.filter((order) => filter === "all"
      || (filter === "error" && order.status === "error")
      || (filter === "warning" && order.status === "warning"));
    const start = (page - 1) * page_size;
    return {
      items: filtered.slice(start, start + page_size).map((order) => ({ ...order })),
      page, page_size, total: filtered.length, total_pages: Math.max(1, Math.ceil(filtered.length / page_size)),
      members: members.map((item) => ({ ...item })),
    };
  });
}

async function setupRun(kitList = [summary()], grouped = MEMBERS.map((item) => item.aggregate_id)) {
  const kits = useKitsStore();
  const checks = useChecksStore();
  checks.activeRun = { id: "run-1", status: "completed" };
  vi.spyOn(api, "kitGroups").mockResolvedValue({ kits: kitList, grouped_order_ids: grouped });
  kits.ensureRun("run-1");
  await vi.waitFor(() => expect(kits.loaded).toBe(true));
  return { kits, checks };
}

beforeEach(() => {
  setActivePinia(createPinia());
  localStorage.clear();
  clearReturnDrafts();
  vi.restoreAllMocks();
});
afterEach(() => vi.useRealTimers());

describe("kitCard logic", () => {
  it("picks the main issue with a count of the rest", () => {
    expect(mainIssue({ status: "error", errors: ["Разрешение 180 DPI ниже 250", "Не найден файл back"], files: [] }))
      .toMatchObject({ severity: "error", more: 1 });
    expect(mainIssue({ status: "passed", files: [] })).toEqual({ text: "Без замечаний", severity: "ok", more: 0 });
    expect(mainIssue({ status: "processing" }).severity).toBe("pending");
  });

  it("builds thumbnails for a duplex PDF and a missing back", () => {
    const duplex = orderThumbnails({ files: [{ page_count: 2, preview_paths: ["a", "b"], thumbnail_url: "/api/files/x/preview?rev=2&size=thumbnail" }] });
    expect(duplex.map((item) => item.url)).toEqual(["/api/files/x/preview?rev=2&size=thumbnail&page=1", "/api/files/x/preview?rev=2&size=thumbnail&page=2"]);
    const noBack = orderThumbnails({ files: [{ side: "face", preview_url: "/api/files/y/preview", parsed: { back_colors: 4 } }] });
    expect(noBack).toEqual([{ side: "face", url: "/api/files/y/preview?size=thumbnail" }, { side: "back", url: "", missing: true }]);
  });

  it("matches a kit card by status filter and by main or member number", () => {
    expect(kitMatchesStatusFilter(summary(), "error")).toBe(true);
    expect(kitMatchesStatusFilter(summary({ counts: { passed: 4 } }), "warning")).toBe(false);
    expect(kitMatchesStatusFilter(summary(), "passed")).toBe(true);
    expect(kitMatchesSearch(summary(), "4881")).toBe(true);
    expect(kitMatchesSearch(summary(), "26234884", ["26234884"])).toBe(true);
    expect(kitMatchesSearch(summary(), "999")).toBe(false);
  });
});

describe("kits store", () => {
  it("loads summaries once per run and filters them with the dashboard filter and search", async () => {
    const { kits, checks } = await setupRun([summary(), summary({ main_id: "500", status: "passed", counts: { passed: 2 }, active: 2 })]);
    expect(api.kitGroups).toHaveBeenCalledExactlyOnceWith("run-1", { active_only: true });
    expect(kits.groupedSet.has("36056:26234883")).toBe(true);
    kits.ensureRun("run-1");
    expect(api.kitGroups).toHaveBeenCalledTimes(1);

    checks.filter = "error";
    expect(kits.visibleSummaries.map((item) => item.main_id)).toEqual([MAIN]);
    checks.filter = "all";
    checks.runKits = { "run-1": { 26234884: { main_id: MAIN, position: 4, size: 5, member_ids: [] } } };
    checks.search = "26234884";
    expect(kits.visibleSummaries.map((item) => item.main_id)).toEqual([MAIN]);
    checks.search = "500";
    expect(kits.visibleSummaries.map((item) => item.main_id)).toEqual(["500"]);
  });

  it("loads a page of 20 and prefetches the next page with its thumbnails", async () => {
    const { kits } = await setupRun([summary({ active: 30, size: 30 })]);
    const orders = Array.from({ length: 30 }, (_, index) => dto(26234881 + index));
    const members = orders.map((order, index) => member(Number(order.order_id), index + 1));
    const kitOrders = fakeKitOrders(orders, members);
    const preload = vi.spyOn(thumbnailPreloader, "preload").mockImplementation(() => {});

    await kits.toggleOpen(MAIN);
    expect(kitOrders).toHaveBeenCalledWith("run-1", MAIN, { page: 1, page_size: 20, filter: "all" });
    expect(kits.pageOf(MAIN).items).toHaveLength(20);
    await vi.waitFor(() => expect(kits.pages[`${MAIN}|all|2`]).toBeTruthy());
    expect(kitOrders).toHaveBeenCalledWith("run-1", MAIN, { page: 2, page_size: 20, filter: "all" });
    expect(preload).toHaveBeenCalledWith("/api/files/f26234901/preview?size=thumbnail");

    kitOrders.mockClear();
    await kits.setPage(MAIN, 2);
    expect(kitOrders).not.toHaveBeenCalledWith("run-1", MAIN, expect.objectContaining({ page: 2 }));
    expect(kits.pageOf(MAIN).items).toHaveLength(10);
  });

  it("opens one order of the kit at a time and collapses it on a filter or page change", async () => {
    const { kits } = await setupRun([summary({ active: 25, size: 25 })]);
    const orders = Array.from({ length: 25 }, (_, index) => dto(100 + index, index === 0 ? { status: "error" } : {}));
    fakeKitOrders(orders, orders.map((order, index) => member(Number(order.order_id), index + 1, { status: order.status })));
    await kits.toggleOpen(MAIN);

    kits.expand(MAIN, "36056:100");
    expect(kits.viewOf(MAIN).expandedId).toBe("36056:100");
    kits.expand(MAIN, "36056:101");
    expect(kits.viewOf(MAIN).expandedId).toBe("36056:101");
    kits.expand(MAIN, "36056:101");
    expect(kits.viewOf(MAIN).expandedId).toBeNull();

    kits.expand(MAIN, "36056:101");
    await kits.setPage(MAIN, 2);
    expect(kits.viewOf(MAIN).expandedId).toBeNull();
    kits.expand(MAIN, "36056:120");
    await kits.setFilter(MAIN, "error");
    expect(kits.viewOf(MAIN).expandedId).toBeNull();
    expect(kits.pageOf(MAIN).items.map((item) => item.order_id)).toEqual(["100"]);
    expect(kits.viewOf(MAIN)).not.toHaveProperty("fullId");
  });

  it("assigns one kit comment only to the main order and clears it", async () => {
    const { kits, checks } = await setupRun();
    fakeKitOrders(MEMBERS.map((item) => dto(item.order_id, { status: item.status })), MEMBERS);

    await kits.assignKitComment(MAIN, { reasons: ["Низкое разрешение изображений"], custom: "Проверьте фамилии" });
    expect(api.kitOrders).toHaveBeenCalledWith("run-1", MAIN, { page: 1, page_size: 1, filter: "all" });
    const expected = "Низкое разрешение изображений.\nПроверьте фамилии.";
    for (const item of MEMBERS) expect(checks.returnCommentFor(item)).toBe(item.order_id === MAIN ? expected : "");
    expect(peekReturnDraft(orderIdentity(MEMBERS[2]))).toMatchObject({ touched: true });
    expect(peekReturnDraft(orderIdentity(MEMBERS[3]))).toBeUndefined();
    await kits.clearKitComment(MAIN);
    for (const item of MEMBERS) expect(checks.returnCommentFor(item)).toBe("");
  });

  it("selects printable kit members across pages of 100 for print", async () => {
    const { kits, checks } = await setupRun([summary({ active: 130, size: 130 })]);
    const orders = Array.from({ length: 130 }, (_, index) => dto(1000 + index, index < 5 ? { status: "error" } : {}));
    const members = orders.map((order, index) => member(Number(order.order_id), index + 1, { status: order.status }));
    const kitOrders = fakeKitOrders(orders, members);

    const result = await kits.selectForAction(MAIN, "print");
    expect(kitOrders).toHaveBeenCalledWith("run-1", MAIN, { page: 1, page_size: 100, filter: "all" });
    expect(kitOrders).toHaveBeenCalledWith("run-1", MAIN, { page: 2, page_size: 100, filter: "all" });
    expect(result).toEqual({ total: 130, selected: 125, skipped: 5 });
    expect(checks.selected).toHaveLength(125);
    expect(checks.canPrint).toBe(true);
    expect(checks.selectedKits).toEqual([{ main_id: MAIN, size: 130, selected: 125, head_id: "1000", comment: "" }]);
  });

  it("selects the whole kit across pages when the main order is ticked, and clears it when unticked", async () => {
    const { kits, checks } = await setupRun([summary({ active: 130, size: 130 })]);
    const orders = Array.from({ length: 130 }, (_, index) => dto(1000 + index));
    const members = orders.map((order, index) => member(Number(order.order_id), index + 1));
    const kitOrders = fakeKitOrders(orders, members);
    const other = dto(777);
    checks.toggle(other);

    expect(await kits.setKitSelection(MAIN, true)).toBe(130);
    expect(kitOrders).toHaveBeenCalledWith("run-1", MAIN, { page: 2, page_size: 100, filter: "all" });
    expect(checks.selected).toHaveLength(131);
    expect(checks.selectedOrders).toHaveLength(131);

    expect(await kits.setKitSelection(MAIN, false)).toBe(130);
    expect(checks.selected).toEqual([orderIdentity(other)]);
    expect(Object.keys(checks.selectedOrderSnapshots)).toEqual([orderIdentity(other)]);
  });

  it("returns the whole kit through checks.act with the main order first", async () => {
    const { kits, checks } = await setupRun();
    fakeKitOrders(MEMBERS.map((item) => dto(item.order_id, { status: item.status })), MEMBERS);
    vi.spyOn(api, "orders").mockResolvedValue({ items: [], total: 0 });
    const reject = vi.spyOn(api, "prepareReject").mockImplementation(async () => MEMBERS.map(item => ({ ...item, status: "prepared" })));
    await kits.assignKitComment(MAIN, { reasons: [], custom: "Комментарий комплекта" });

    const result = await kits.selectForAction(MAIN, "reject");
    expect(result.selected).toBe(4);
    await checks.act("reject", "");
    expect(reject.mock.calls.map(([body]) => body.order_ids[0])).toEqual(["36056:26234881"]);
    expect(reject.mock.calls[0][0].comment).toBe("Комментарий комплекта.");
    expect(checks.selected).toEqual([]);
  });

  it("gives the main order the kit's suggested return reasons, like a single order", async () => {
    const size = { text: "Розмір макета з урахуванням доливок повинен бути 104х74мм", category: "Общие", confidence: "high", preselect: true, evidence: "№ 26234883: размер 109x152 мм", order_ids: ["26234883"] };
    const maybe = { text: "Перевірте шрифти", category: "Общие", confidence: "medium", preselect: false, order_ids: ["26234882"] };
    const { kits, checks } = await setupRun([summary({ return_suggestions: [size, maybe], return_head_id: `36056:${MAIN}` })]);
    // Главный заказ зелёный и без своих подсказок; ошибка — у другого заказа комплекта.
    fakeKitOrders(MEMBERS.map((item) => dto(item.order_id, {
      status: item.status,
      return_suggestions: item.order_id === "26234883" ? [{ ...size, order_ids: undefined }] : [],
    })), MEMBERS);
    vi.spyOn(api, "orders").mockResolvedValue({ items: [], total: 0 });
    const reject = vi.spyOn(api, "prepareReject").mockImplementation(async () => MEMBERS.map(item => ({ ...item, status: "prepared" })));

    await kits.selectForAction(MAIN, "reject");
    const main = checks.selectedOrders.find((order) => order.order_id === MAIN);
    expect(main.kit_return_suggestions).toEqual([size, maybe]);
    expect(checks.selectedReturnOrders.map(item => item.order_id)).toEqual([MAIN]);
    expect(Object.keys(checks.selectedReturnComments)).toEqual([orderIdentity(main)]);
    expect(checks.selectedOrders.filter((order) => order.kit_return_suggestions)).toHaveLength(1);
    expect(checks.selectedKits).toEqual([{ main_id: MAIN, size: 5, selected: 4, head_id: MAIN, comment: `${size.text}.` }]);

    await checks.act("reject", "");
    const comments = Object.fromEntries(reject.mock.calls.map(([body]) => [body.order_ids[0], body.comment]));
    expect(comments[`36056:${MAIN}`]).toBe(`${size.text}.`);
    expect(reject).toHaveBeenCalledTimes(1);
  });

  it("keeps the operator's own reasons for the main order over the kit suggestions", async () => {
    const size = { text: "Розмір макета", category: "Общие", confidence: "high", preselect: true, order_ids: ["26234883"] };
    const { kits, checks } = await setupRun([summary({ return_suggestions: [size], return_head_id: `36056:${MAIN}` })]);
    fakeKitOrders(MEMBERS.map((item) => dto(item.order_id, { status: item.status })), MEMBERS);
    await kits.selectForAction(MAIN, "reject");
    const main = checks.selectedOrders.find((order) => order.order_id === MAIN);
    checks.setReturnComment(main, "Свой текст.");
    expect(checks.selectedKits[0].comment).toBe("Свой текст.");
  });

  it("uses the main comment even when only a suborder was selected", async () => {
    const { kits, checks } = await setupRun([summary({ return_head_id: `36056:${MAIN}`, return_suggestions: [{ text: "Размер", preselect: true }] })]);
    fakeKitOrders(MEMBERS.map(item => dto(item.order_id)), MEMBERS);
    await kits.selectForAction(MAIN, "reject");
    checks.selected = [orderIdentity(MEMBERS[0])];
    expect(checks.selectedReturnOrders[0].order_id).toBe(MAIN);
    expect(checks.selectedReturnComments[orderIdentity(MEMBERS[2])]).toBe("Размер.");
  });

  it("refreshes summaries after order events (debounced)", async () => {
    const { kits } = await setupRun();
    fakeKitOrders(MEMBERS.map((item) => dto(item.order_id, { status: item.status })), MEMBERS);
    await kits.toggleOpen(MAIN);

    vi.useFakeTimers();
    api.kitGroups.mockClear();
    kits.onRunEvent({ type: "order.completed", run_id: "run-1", order: { aggregate_id: "36056:1" } });
    kits.onRunEvent({ type: "order.completed", run_id: "run-1", order: { aggregate_id: "36056:2" } });
    await vi.advanceTimersByTimeAsync(900);
    expect(api.kitGroups).toHaveBeenCalledTimes(1);
  });
});

describe("kit action outcome", () => {
  it("summarises member results: one shared message, partial failures with numbers, success", async () => {
    const { kits, checks } = await setupRun();
    const ids = MEMBERS.map((item) => item.aggregate_id);
    kits.kitActions[MAIN] = { action: "reject", ids: ids.map((id) => `aggregate:${id}`), orderIds: Object.fromEntries(MEMBERS.map((item) => [`aggregate:${item.aggregate_id}`, item.order_id])) };
    expect(kits.actionOutcome(MAIN)).toBeNull();

    ids.forEach((id) => { checks.actionResults[`aggregate:${id}`] = { order_id: id, status: "rejected", message: "Sborka недоступна" }; });
    expect(kits.actionOutcome(MAIN)).toEqual({ tone: "error", lines: ["Возврат комплекта не выполнен: Sborka недоступна"] });

    checks.actionResults[`aggregate:${ids[0]}`] = { status: "prepared" };
    checks.actionResults[`aggregate:${ids[1]}`] = { status: "prepared" };
    expect(kits.actionOutcome(MAIN)).toEqual({ tone: "error", lines: ["Возврат комплекта не выполнен: Sborka недоступна — № 26234881, 26234884", "Возвращено 2"] });

    ids.forEach((id) => { checks.actionResults[`aggregate:${id}`] = { status: "prepared" }; });
    kits.kitActions[MAIN].action = "print";
    expect(kits.actionOutcome(MAIN)).toEqual({ tone: "ok", lines: ["Отправлено в печать 4"] });
    kits.dismissActionOutcome(MAIN);
    expect(kits.actionOutcome(MAIN)).toBeNull();
  });
});

describe("checks store and kits", () => {
  it("requests singles without kit orders and never adds a kit order from SSE to the single list", async () => {
    const { checks } = await setupRun();
    vi.spyOn(api, "orders").mockResolvedValue({ items: [], total: 0 });
    await checks.loadOrders(1);
    expect(api.orders).toHaveBeenCalledWith("run-1", expect.objectContaining({ exclude_kits: true }));

    checks.filter = "all";
    checks.applyEvent({ type: "order.completed", run_id: "run-1", order: dto(26234884) });
    checks.applyEvent({ type: "order.completed", run_id: "run-1", order: dto(7) });
    expect(checks.orders.map((order) => order.order_id)).toEqual(["7"]);
  });
});
