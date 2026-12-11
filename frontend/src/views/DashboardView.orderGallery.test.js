import { afterEach, expect, it, vi } from "vitest";
import { createApp, nextTick } from "vue";
import { createPinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import DashboardView from "./DashboardView.vue";
import { api } from "../services/api.js";
import { orderFetchApi } from "../services/orderFetch.js";

const single = (n, extra = {}) => ({
  aggregate_id: `36056:${n}`, customer_id: "36056", order_id: String(n), status: "passed",
  files: [{ id: `f${n}`, side: "face", filename: `(36056-${n})_face.pdf`, thumbnail_url: `/api/files/f${n}/preview?size=thumbnail` }],
  ...extra,
});
const ORDERS = [single(7), single(8, { files: [] }), single(9)];
let app;
let host;

afterEach(() => {
  app?.unmount();
  host?.remove();
  document.querySelectorAll(".action-bar, .confirm-backdrop, .kit-preview-lightbox").forEach((node) => node.remove());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("opens one gallery for single orders: the wheel crosses to the next order and skips orders without previews", async () => {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: "/", component: DashboardView }, { path: "/history", component: { template: "<div />" } }] });
  await router.push("/");
  localStorage.setItem("im-filter", "all");
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, blob: async () => new Blob() })));
  vi.stubGlobal("URL", { ...URL, createObjectURL: () => "blob:x", revokeObjectURL: vi.fn() });
  vi.spyOn(orderFetchApi, "status").mockResolvedValue({ state: "idle" });
  vi.spyOn(api, "config").mockResolvedValue({ default_input_path: "/work/Input", return_reasons: [] });
  vi.spyOn(api, "runs").mockResolvedValue([{ id: "run-1", status: "completed" }]);
  vi.spyOn(api, "run").mockResolvedValue({ id: "run-1", status: "completed" });
  vi.spyOn(api, "orders").mockResolvedValue({ items: ORDERS, total: 3, total_pages: 1, counts: { all: 3 } });
  vi.spyOn(api, "runKits").mockResolvedValue({ kits: {} });
  vi.spyOn(api, "kitGroups").mockResolvedValue({ kits: [], grouped_order_ids: [] });
  host = document.createElement("div");
  document.body.append(host);
  app = createApp(DashboardView);
  app.use(createPinia()).use(router).mount(host);
  await vi.waitFor(() => expect(host.querySelectorAll(".order-card").length).toBe(3));

  host.querySelector(".order-card .preview-image").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(document.querySelector(".kit-preview-lightbox")?.textContent).toContain("Макет 1 из 1"));
  const gallery = document.querySelector(".kit-preview-lightbox");
  expect(gallery.getAttribute("aria-label")).toBe("Превью заказа");
  expect(gallery.textContent).toContain("№ 7 · Лицо");
  expect(gallery.textContent).toContain("Заказ (1/3)");
  expect(gallery.textContent).not.toContain("Поз.");

  gallery.dispatchEvent(new WheelEvent("wheel", { deltaY: 100, bubbles: true, cancelable: true }));
  await vi.waitFor(() => expect(gallery.textContent).toContain("№ 9 · Лицо"));
  expect(gallery.textContent).toContain("Заказ (3/3)");

  gallery.querySelector('[aria-label="Закрыть просмотр"]').click();
  await nextTick();
  expect(document.querySelector(".kit-preview-lightbox")).toBeNull();
});
