import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createApp } from "vue";
import { createPinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import VizListView from "./VizListView.vue";
import { previewFiles, vizlist } from "../services/vizlist.js";

const flush = () => new Promise(resolve => setTimeout(resolve, 0));
let app, host, state;
const item = (id, status = "ready") => ({ id, status, order_id: id, filename: id + ".pdf", source: "Офсет" });
const button = selector => host.querySelector(selector);
const confirmSize = async () => {
  await flush();
  button("footer .success").click();
  await flush();
  button("dialog .primary").click();
  await flush();
};

beforeEach(async () => {
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  state = {
    items: [item("101"), item("102","size"), item("103","waiting"), item("104","error")],
    history: [], sources: [], errors: [], archive: "/mnt/work20/WORK/archive", interval: 15, admin: true,
  };
  vi.spyOn(vizlist, "state").mockImplementation(async () => structuredClone(state));
  vi.spyOn(vizlist, "refresh").mockResolvedValue({});
  vi.spyOn(vizlist, "print").mockResolvedValue({ results: [] });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: ["/", "/files", "/history", "/vizlist"].map(path => ({ path, component: VizListView })),
  });
  host = document.createElement("div");
  document.body.append(host);
  app = createApp(VizListView);
  app.use(createPinia()).use(router).mount(host);
  await flush();
});
afterEach(() => {
  app.unmount();
  host.remove();
  vi.restoreAllMocks();
});

it("keeps explicit selection on refresh, never sends an unseen new order or invalid pair", async () => {
  button(".select-all input").click();
  state.items.push(item("105"));
  button("main header > button").click();
  await flush();
  expect(button(".select-all input").indeterminate).toBe(true);
  expect(button("article.waiting input").disabled).toBe(true);
  expect(button("article.error input").disabled).toBe(true);
  button("footer .success").click();
  await flush();
  expect(button("dialog").textContent).toContain("Принудительная передача");
  expect(vizlist.print).not.toHaveBeenCalled();
  button("dialog .secondary").click();
  await flush();
  expect(vizlist.print).not.toHaveBeenCalled();
  await confirmSize();
  expect(vizlist.print).toHaveBeenCalledWith({ ids: ["101","102"], force: ["102"], replace: [] });
});

it("replaces only explicitly checked conflicts and retains size confirmation", async () => {
  vizlist.print.mockResolvedValueOnce({results: ["101","102"].map(id => ({ id, status: "conflict", message: "Заменить PDF?" }))});
  button(".select-all input").click();
  await confirmSize();
  expect(button("dialog").textContent).toContain("102.pdf");
  expect(button("dialog .danger").disabled).toBe(true);
  host.querySelectorAll("dialog input")[1].click();
  await flush();
  button("dialog .danger").click();
  await flush();
  expect(vizlist.print).toHaveBeenLastCalledWith({ ids: ["102"], force: ["102"], replace: ["102"] });
});

it("limits printing to visible orders and allows API warnings", async () => {
  state.items[0].api_warning = true;
  button("main header > button").click();
  await flush();
  expect(host.textContent).toContain("Постработы не получены");
  button(".select-all input").click();
  const field = button("input[type=search]");
  field.value = "101";
  field.dispatchEvent(new Event("input"));
  await flush();
  button("footer .success").click();
  await flush();
  expect(button("dialog")).toBeNull();
  expect(vizlist.print).toHaveBeenCalledWith({ ids: ["101"], force: [], replace: [] });
});

it("uses one-based sides and toggles plain previews without touching PDFs", () => {
  const order = { id: "a/b", pages: [{ width_mm: 94, height_mm: 54 }, { width_mm: 94, height_mm: 54 }] };
  expect(previewFiles(order, true)[0]).toMatchObject({ side: "face", thumbnail_url: "/api/vizlist/preview/a%2Fb/1?plain=false&thumb=true" });
  expect(previewFiles(order, false)[1]).toMatchObject({ side: "back", full_preview_url: "/api/vizlist/preview/a%2Fb/2?plain=true" });
});

it("uses the dashboard card, separate side sizes and selection bar", async () => {
  state.items[0].pages = [{ width_mm: 94, height_mm: 54 }, { width_mm: 95, height_mm: 54 }];
  button("main header > button").click();
  await flush();
  expect(button(".order-grid .order-card .order-head .order-status").textContent).toBe("Готово");
  expect(button(".order-body .preview-column")).toBeTruthy();
  expect(button(".frame-legend").textContent).toContain("Зелёный — край реза");
  expect(button(".frame-legend").textContent).toContain("Красный — безопасная зона");
  const sizes = button(".inspection-column .specs-table tbody tr");
  expect([...sizes.querySelectorAll("td")].map(cell => cell.textContent)).toEqual(["94 × 54 мм", "95 × 54 мм"]);
  expect(button(".action-bar")).toBeNull();
  button(".select-order input").click();
  await flush();
  expect(button(".action-bar .success").textContent).toContain("Отправить VIZ_LIST (1)");
});

it("shows the VIZ_LIST action without a size warning for accepted orders", async () => {
  expect(button('a.viz-link[aria-label="Визлист"] svg')).toBeTruthy();
  button("article.ready .select-order input").click();
  await flush();
  button("footer .success").click();
  await flush();
  expect(button("dialog")).toBeNull();
  expect(vizlist.print).toHaveBeenCalledTimes(1);
  expect(vizlist.print).toHaveBeenCalledWith({ ids: ["101"], force: [], replace: [] });
});

it("asks only for replacement when an accepted file already exists", async () => {
  vizlist.print.mockResolvedValueOnce({ results: [{ id: "101", status: "conflict" }] });
  button("article.ready .select-order input").click();
  await flush();
  button("footer .success").click();
  await flush();
  expect(button("dialog h2").textContent).toContain("Заменить PDF");
  expect(button("dialog .danger").disabled).toBe(true);
  button("dialog .secondary").click();
  await flush();
  expect(vizlist.print).toHaveBeenCalledTimes(1);
  expect(vizlist.print).toHaveBeenCalledWith({ ids: ["101"], force: [], replace: [] });
});
