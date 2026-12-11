import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApp, nextTick } from "vue";
import KitPreviewGallery from "./KitPreviewGallery.vue";

const order = (n, position) => ({
  aggregate_id: `1:${n}`, customer_id: "1", order_id: String(n), kit: { position },
  files: [{ id: `f${n}`, side: "face", filename: `${n}_face.pdf`, thumbnail_url: `/api/files/f${n}/preview?size=thumbnail` }],
});
const KITS = {
  A: [order(101, 1), order(102, 2)],
  B: [],
  C: [order(301, 1), order(302, 2)],
};
const kitList = [{ main_id: "A", size: 2 }, { main_id: "B", size: 1 }, { main_id: "C", size: 2 }];

let app;
let host;
let now;
let loadOrders;

async function mount(mainId = "A") {
  host = document.createElement("div");
  document.body.append(host);
  app = createApp(KitPreviewGallery, { initial: null, loadOrders, mainId, kitList, size: 2 });
  app.mount(host);
  await vi.waitFor(() => expect(document.body.textContent).toContain("Макет"));
  return document.body.querySelector(".kit-preview-lightbox");
}
// Каждое событие — через `gap` мс после предыдущего.
async function wheel(gallery, deltaY, gap = 500) {
  now += gap;
  gallery.dispatchEvent(new WheelEvent("wheel", { deltaY, bubbles: true, cancelable: true }));
  await vi.waitFor(() => {});
  await new Promise((resolve) => setTimeout(resolve, 0));
  await nextTick();
}

beforeEach(() => {
  now = 10_000;
  vi.spyOn(performance, "now").mockImplementation(() => now);
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, blob: async () => new Blob() })));
  vi.stubGlobal("URL", { ...URL, createObjectURL: () => "blob:x", revokeObjectURL: vi.fn() });
  loadOrders = vi.fn(async (id) => KITS[id].map((item) => ({ ...item })));
});
afterEach(() => {
  app?.unmount();
  host?.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("KitPreviewGallery wheel", () => {
  it("steps through the kit with the wheel and does not leave it on the edge without a pause", async () => {
    const gallery = await mount("A");
    expect(gallery.textContent).toContain("101 · Лицо");
    await wheel(gallery, 100);
    expect(gallery.textContent).toContain("102 · Лицо");
    await wheel(gallery, -100);
    expect(gallery.textContent).toContain("101 · Лицо");
    // На первом макете сразу за прошлым событием (200 мс) — остаёмся.
    await wheel(gallery, -100, 200);
    expect(gallery.textContent).toContain("101 · Лицо");
    expect(loadOrders).toHaveBeenCalledTimes(1);
  });

  it("goes to the next kit after a pause, skipping a kit without previews", async () => {
    const gallery = await mount("A");
    await wheel(gallery, 100);
    expect(gallery.textContent).toContain("102 · Лицо");
    await wheel(gallery, 100, 100); // край, но пауза мала
    expect(gallery.textContent).toContain("102 · Лицо");
    await wheel(gallery, 100, 500);
    await vi.waitFor(() => expect(gallery.textContent).toContain("301 · Лицо"));
    expect(gallery.textContent).toContain("Комплект C (3/3)");
    expect(gallery.textContent).toContain("Макет 1 из 2");
    expect(loadOrders).toHaveBeenCalledWith("B");
  });

  it("goes back to the last preview of the previous kit and stops on the last kit", async () => {
    const gallery = await mount("C");
    await wheel(gallery, -100);
    await vi.waitFor(() => expect(gallery.textContent).toContain("102 · Лицо"));
    expect(gallery.textContent).toContain("Макет 2 из 2");
    // Вперёд: край комплекта A после паузы ведёт в C (B без превью пропущен), дальше — до конца без зацикливания.
    await wheel(gallery, 100);
    await vi.waitFor(() => expect(gallery.textContent).toContain("301 · Лицо"));
    await wheel(gallery, 100, 1000);
    expect(gallery.textContent).toContain("302 · Лицо");
    await wheel(gallery, 100, 1000);
    await wheel(gallery, 100, 1000);
    expect(gallery.textContent).toContain("302 · Лицо");
    expect(gallery.textContent).toContain("Комплект C (3/3)");
  });

  it("ignores ctrl+wheel and keeps the current preview when the neighbour fails to load", async () => {
    const gallery = await mount("A");
    now += 500;
    const zoom = new WheelEvent("wheel", { deltaY: 100, ctrlKey: true, bubbles: true, cancelable: true });
    gallery.dispatchEvent(zoom);
    expect(zoom.defaultPrevented).toBe(false);
    expect(gallery.textContent).toContain("101 · Лицо");

    await wheel(gallery, 100);
    loadOrders.mockRejectedValueOnce(new Error("offline"));
    await wheel(gallery, 100, 500);
    await vi.waitFor(() => expect(gallery.textContent).toContain("Не удалось загрузить соседний комплект"));
    expect(gallery.textContent).toContain("102 · Лицо");
  });
});
