import { afterEach, expect, it, vi } from "vitest";
import { createApp } from "vue";
import { createPinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import DashboardView from "./DashboardView.vue";
import { api } from "../services/api.js";
import { orderFetchApi } from "../services/orderFetch.js";
import { AUTO_FETCH_POLL_MS } from "../stores/autoFetch.js";

let app;
let host;

afterEach(() => {
  app?.unmount();
  host?.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const off = { enabled: false, state: "off", interval_seconds: 300, next_due_in: null, blocker: null, pending_files: null, error: null, last_cycle: null };

async function mountDashboard() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", component: DashboardView },
      { path: "/history", component: { template: "<div />" } },
    ],
  });
  await router.push("/");
  vi.useFakeTimers();
  vi.spyOn(api, "config").mockResolvedValue({ default_input_path: "/work/Input" });
  vi.spyOn(api, "runs").mockResolvedValue([]);
  const run = vi.spyOn(api, "run").mockResolvedValue({ id: "check-1", status: "completed" });
  vi.spyOn(api, "orders").mockResolvedValue({ items: [] });
  vi.spyOn(api, "runKits").mockResolvedValue({ kits: {} });
  vi.spyOn(api, "kitGroups").mockResolvedValue({ kits: [], grouped_order_ids: [] });
  vi.spyOn(orderFetchApi, "status").mockResolvedValue({ state: "idle" });
  host = document.createElement("div");
  document.body.append(host);
  app = createApp(DashboardView);
  app.use(createPinia()).use(router).mount(host);
  await vi.advanceTimersByTimeAsync(0);
  return run;
}

const button = () => host.querySelector(".auto-fetch-button");
const status = () => host.querySelector(".auto-fetch-status");

it("shows the timer button off by default and enables it with the check options", async () => {
  vi.spyOn(orderFetchApi, "autoStatus").mockResolvedValue(off);
  const autoSwitch = vi.spyOn(orderFetchApi, "autoSwitch").mockResolvedValue({
    ...off, enabled: true, state: "fetching",
  });
  await mountDashboard();
  expect(button().textContent).toContain("Таймер: выкл");
  expect(button().getAttribute("aria-pressed")).toBe("false");
  expect(status()).toBeNull();

  button().click();
  await vi.advanceTimersByTimeAsync(0);

  expect(autoSwitch).toHaveBeenCalledExactlyOnceWith(true, expect.objectContaining({
    input_path: "/work/Input",
    check_policy: "auto",
    correction_policy: "auto",
    approve_corrections: true,
  }));
  expect(button().textContent).toContain("Таймер: вкл");
  expect(button().getAttribute("aria-pressed")).toBe("true");
  expect(status().textContent).toContain("получаем заказы");
});

it("turns the timer off without options", async () => {
  vi.spyOn(orderFetchApi, "autoStatus").mockResolvedValue({ ...off, enabled: true, state: "waiting_interval", next_due_in: 200 });
  const autoSwitch = vi.spyOn(orderFetchApi, "autoSwitch").mockResolvedValue(off);
  await mountDashboard();
  expect(status().textContent).toContain("Следующее получение через 3:2");

  button().click();
  await vi.advanceTimersByTimeAsync(0);
  expect(autoSwitch).toHaveBeenCalledExactlyOnceWith(false, undefined);
  expect(button().textContent).toContain("Таймер: выкл");
});

it("explains what the timer waits for", async () => {
  vi.spyOn(orderFetchApi, "autoStatus").mockResolvedValue({
    ...off, enabled: true, state: "blocked", blocker: "files", pending_files: 12,
  });
  await mountDashboard();
  expect(status().textContent).toContain("Ждём решений");
  expect(status().textContent).toContain("12");
});

it("hides the button when the server has no timer", async () => {
  vi.spyOn(orderFetchApi, "autoStatus").mockRejectedValue(Object.assign(new Error("off"), { status: 404 }));
  await mountDashboard();
  expect(button()).toBeNull();
});

it("switches to a check started by the timer, but not to the one already running at page load", async () => {
  const snapshots = [
    { ...off, enabled: true, state: "blocked", blocker: "run", last_cycle: { run_id: "old-run" } },
    { ...off, enabled: true, state: "blocked", blocker: "run", last_cycle: { run_id: "old-run" } },
    { ...off, enabled: true, state: "blocked", blocker: "run", last_cycle: { run_id: "new-run" } },
  ];
  vi.spyOn(orderFetchApi, "autoStatus").mockImplementation(async () => snapshots.length > 1 ? snapshots.shift() : snapshots[0]);
  const run = await mountDashboard();
  expect(run).not.toHaveBeenCalledWith("old-run", expect.anything());

  await vi.advanceTimersByTimeAsync(AUTO_FETCH_POLL_MS);
  expect(run).not.toHaveBeenCalledWith("new-run", expect.anything());
  await vi.advanceTimersByTimeAsync(AUTO_FETCH_POLL_MS);
  expect(run).toHaveBeenCalledWith("new-run", expect.anything());
});
