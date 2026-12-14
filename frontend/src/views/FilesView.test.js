import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApp, nextTick } from "vue";
import { createPinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import FilesView from "./FilesView.vue";
import { api } from "../services/api.js";

const listing = (patch = {}) => ({
  root: "/in", path: "", can_delete: true, total_files: 2,
  folders: [{ name: "Processed", modified: 1 }],
  files: [{ name: "a.pdf", size: 10, modified: 1 }, { name: "b.tif", size: 2048, modified: 1 }],
  ...patch,
});
const flush = async () => { for (let i = 0; i < 10; i += 1) await Promise.resolve(); await nextTick(); };
const mounted = [];

async function open() {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: "/:any(.*)*", component: { render: () => null } }] });
  const host = document.createElement("div");
  document.body.append(host);
  const app = createApp(FilesView);
  app.use(createPinia()).use(router).mount(host);
  mounted.push(() => { app.unmount(); host.remove(); });
  await flush();
  return host;
}

beforeEach(() => vi.restoreAllMocks());
afterEach(() => mounted.splice(0).forEach((unmount) => unmount()));

describe("FilesView", () => {
  it("удаляет отмеченный файл после подтверждения", async () => {
    vi.spyOn(api, "explore").mockResolvedValue(listing());
    const remove = vi.spyOn(api, "deleteFiles").mockResolvedValue({ deleted: ["a.pdf"], failed: [] });
    window.confirm = vi.fn(() => true);
    const host = await open();
    host.querySelector('input[aria-label="Выбрать a.pdf"]').dispatchEvent(new Event("change"));
    await flush();
    host.querySelector(".files-delete").click();
    await flush();
    expect(remove).toHaveBeenCalledWith(["a.pdf"]);
    expect(host.textContent).toContain("Удалено: 1");
  });

  it("без подтверждения ничего не удаляет", async () => {
    vi.spyOn(api, "explore").mockResolvedValue(listing());
    const remove = vi.spyOn(api, "deleteFiles");
    window.confirm = vi.fn(() => false);
    const host = await open();
    host.querySelector(".files-remove").click();
    expect(remove).not.toHaveBeenCalled();
  });

  it("в служебной папке только просмотр", async () => {
    vi.spyOn(api, "explore").mockResolvedValue(listing({ path: "Processed", can_delete: false }));
    const host = await open();
    expect(host.querySelector(".files-remove")).toBeNull();
    expect(host.querySelector(".files-delete")).toBeNull();
  });
});
