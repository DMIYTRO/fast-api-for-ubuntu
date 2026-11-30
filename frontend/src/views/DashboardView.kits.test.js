import { afterEach, expect, it, vi } from "vitest";
import { createApp, nextTick } from "vue";
import { createPinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import DashboardView from "./DashboardView.vue";
import { api } from "../services/api.js";
import { orderFetchApi } from "../services/orderFetch.js";

const MAIN = "26234881";
const kitOrder = (n, position, extra = {}) => ({
  aggregate_id: `36056:${n}`, customer_id: "36056", order_id: String(n), status: "passed", review: null, files: [], kit: { main_id: MAIN, position, size: 3 }, ...extra,
});
const MEMBERS = [kitOrder(26234881, 1), kitOrder(26234882, 2, { status: "warning" }), kitOrder(26234883, 3, { status: "error" })];
let app;
let host;

afterEach(() => {
  app?.unmount();
  host?.remove();
  document.querySelectorAll(".action-bar, .confirm-backdrop").forEach((node) => node.remove());
  vi.restoreAllMocks();
});

async function mountDashboard() {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: "/", component: DashboardView }, { path: "/history", component: { template: "<div />" } }] });
  await router.push("/");
  localStorage.setItem("im-filter", "all");
  vi.spyOn(orderFetchApi, "status").mockResolvedValue({ state: "idle" });
  vi.spyOn(api, "config").mockResolvedValue({ default_input_path: "/work/Input", return_reasons: [] });
  vi.spyOn(api, "runs").mockResolvedValue([{ id: "run-1", status: "completed" }]);
  vi.spyOn(api, "run").mockResolvedValue({ id: "run-1", status: "completed" });
  vi.spyOn(api, "orders").mockResolvedValue({ items: [{ aggregate_id: "36056:7", customer_id: "36056", order_id: "7", status: "passed", files: [] }], total: 1, total_pages: 1, counts: { all: 4 } });
  vi.spyOn(api, "runKits").mockResolvedValue({ kits: {} });
  vi.spyOn(api, "kitGroups").mockResolvedValue({
    kits: [{ main_id: MAIN, size: 3, present: 3, incomplete: false, missing_ids: [], customer_id: "36056", format: "90x50", status: "error", counts: { error: 1, warning: 1, passed: 1 }, active: 3, reviewed: 0 }],
    grouped_order_ids: MEMBERS.map((order) => order.aggregate_id),
  });
  vi.spyOn(api, "kitOrders").mockImplementation(async (_run, _main, { page = 1, page_size = 20 }) => ({
    items: MEMBERS, page, page_size, total: 3, total_pages: 1,
    members: MEMBERS.map((order) => ({ aggregate_id: order.aggregate_id, order_id: order.order_id, position: order.kit.position, status: order.status, reviewed: false })),
  }));
  host = document.createElement("div");
  document.body.append(host);
  app = createApp(DashboardView);
  app.use(createPinia()).use(router).mount(host);
  await vi.waitFor(() => expect(host.querySelector(".kit-card")).not.toBeNull());
  await nextTick();
}

it("renders kit cards before single orders and requests singles without kit orders", async () => {
  await mountDashboard();
  expect(api.orders).toHaveBeenCalledWith("run-1", expect.objectContaining({ exclude_kits: true }));
  const cards = [...host.querySelectorAll(".order-card")];
  expect(cards[0].classList.contains("kit-card")).toBe(true);
  expect(cards[1].textContent).toContain("№ 7");
});

it("«Вернуть комплект» selects every active member and opens the usual return dialog", async () => {
  await mountDashboard();
  [...host.querySelectorAll(".kit-card button")].find((item) => item.textContent.includes("Вернуть комплект")).click();
  await vi.waitFor(() => expect(document.querySelector(".kit-return-warning")).not.toBeNull());
  expect(api.kitOrders).toHaveBeenCalledWith("run-1", MAIN, { page: 1, page_size: 100, filter: "all" });
  expect(document.querySelector(".action-bar").textContent).toContain("Выбрано: 3");
  expect(document.querySelector(".kit-return-warning").textContent).toContain(`Комплект ${MAIN}`);
});

it("«В печать» selects only printable members and asks about unreviewed ones first", async () => {
  await mountDashboard();
  const print = vi.spyOn(api, "preparePrint").mockResolvedValue([]);
  [...host.querySelectorAll(".kit-card button")].find((item) => item.textContent.includes("В печать")).click();
  await vi.waitFor(() => expect(document.body.textContent).toContain("из них не просмотрено оператором"));
  expect(document.querySelector(".action-bar").textContent).toContain("Выбрано: 2");
  [...document.querySelectorAll(".confirm-card button")].find((item) => item.textContent === "Продолжить").click();
  await vi.waitFor(() => expect(print).toHaveBeenCalled());
  expect(print.mock.calls[0][0].order_ids).toEqual(["36056:26234881", "36056:26234882"]);
});

const clickKitButton = (text) => [...host.querySelectorAll(".kit-card button")].find((item) => item.textContent.includes(text)).click();
const confirmReturn = async () => {
  await vi.waitFor(() => expect(document.querySelector(".kit-return-warning")).not.toBeNull());
  document.querySelector(".kit-return-warning").closest("form").querySelector("button.danger").click();
};

it("shows a failed kit return in the kit card and in its rows, and clears it on the next kit action", async () => {
  await mountDashboard();
  vi.spyOn(api, "prepareReject").mockImplementation(async ({ order_ids: [id] }) => [id === "36056:26234881"
    ? { order_id: "26234881", aggregate_id: id, status: "error", message: "Не найдено сформированное превью" }
    : { order_id: id.split(":")[1], aggregate_id: id, status: "rejected", code: "kit_main_failed", message: "Главный заказ комплекта не возвращён" }]);
  clickKitButton("Вернуть комплект");
  await confirmReturn();
  await vi.waitFor(() => expect(host.querySelector(".kit-action-outcome")).not.toBeNull());
  const banner = host.querySelector(".kit-action-outcome").textContent;
  expect(banner).toContain("Возврат комплекта не выполнен:");
  expect(banner).toContain("Не найдено сформированное превью — № 26234881");
  expect(banner).toContain("Главный заказ комплекта не возвращён — № 26234882, 26234883");
  expect(banner).not.toContain("Возвращено");

  clickKitButton("Показать заказы");
  await vi.waitFor(() => expect(host.querySelectorAll(".kit-row-result")).toHaveLength(3));
  host.querySelector(".kit-row[data-order='36056:26234881']").click();
  await nextTick();
  expect(host.querySelector(".kit-detail-result").textContent).toBe("Не найдено сформированное превью");

  // Следующее действие по комплекту убирает прошлый итог.
  clickKitButton("Вернуть комплект");
  await vi.waitFor(() => expect(host.querySelector(".kit-action-outcome")).toBeNull());
  expect(host.querySelectorAll(".kit-row-result")).toHaveLength(0);
});

it("reports a successful kit print in the kit card", async () => {
  await mountDashboard();
  vi.spyOn(api, "preparePrint").mockImplementation(async ({ order_ids }) => order_ids.map((id) => ({ order_id: id.split(":")[1], aggregate_id: id, status: "prepared" })));
  clickKitButton("В печать");
  await vi.waitFor(() => expect(document.body.textContent).toContain("из них не просмотрено оператором"));
  [...document.querySelectorAll(".confirm-card button")].find((item) => item.textContent === "Продолжить").click();
  await vi.waitFor(() => expect(host.querySelector(".kit-action-outcome")?.textContent).toContain("Отправлено в печать 2"));
  expect(host.querySelector(".kit-action-outcome").classList.contains("note-ok")).toBe(true);
});

it("opens the usual conflict prompt for a kit return and retries with the chosen strategy", async () => {
  await mountDashboard();
  let conflicted = false;
  const reject = vi.spyOn(api, "prepareReject").mockImplementation(async ({ order_ids: [id], conflict_strategy }) => {
    if (id === "36056:26234881" && !conflicted) {
      conflicted = true;
      return [{ order_id: "26234881", aggregate_id: id, status: "conflict", conflict: { destination_path: "/Troubles/26234881/a.pdf" } }];
    }
    return [{ order_id: id.split(":")[1], aggregate_id: id, status: "prepared", conflict_strategy }];
  });
  clickKitButton("Вернуть комплект");
  await confirmReturn();
  await vi.waitFor(() => expect(document.body.textContent).toContain("Файл уже существует"));
  expect(document.body.textContent).toContain("/Troubles/26234881/a.pdf");
  expect(host.querySelector(".kit-action-outcome").textContent).toContain("Конфликт файлов");

  [...document.querySelectorAll(".confirm-card button")].find((item) => item.textContent === "Сохранить под новым именем").click();
  await vi.waitFor(() => expect(reject.mock.calls.filter(([body]) => body.conflict_strategy === "rename")).toHaveLength(3));
  const retried = reject.mock.calls.filter(([body]) => body.conflict_strategy === "rename").map(([body]) => body.order_ids[0]);
  expect(retried).toEqual(["36056:26234881", "36056:26234882", "36056:26234883"]);
  await vi.waitFor(() => expect(host.querySelector(".kit-action-outcome .kit-outcome-lines")?.textContent).toBe("Возвращено 3"));
});
