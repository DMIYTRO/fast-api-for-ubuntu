import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApp, nextTick } from "vue";
import { createPinia, setActivePinia } from "pinia";
import KitCard from "./KitCard.vue";
import { useKitsStore } from "../stores/kits.js";
import { useChecksStore } from "../stores/checks.js";
import { clearReturnDrafts } from "../stores/returnDrafts.js";
import { api } from "../services/api.js";

const MAIN = "26234881";
const dto = (n, extra = {}) => ({
  aggregate_id: `36056:${n}`, customer_id: "36056", order_id: String(n), status: "passed",
  files: [{ id: `f${n}`, side: "face", filename: `(36056-${n})_face.pdf`, thumbnail_url: `/api/files/f${n}/preview?size=thumbnail` }],
  ...extra,
});
const member = (n, position, extra = {}) => ({ aggregate_id: `36056:${n}`, order_id: String(n), position, status: "passed", ...extra });
const summary = (extra = {}) => ({
  main_id: MAIN, size: 5, present: 3, incomplete: true, missing_ids: ["26234884", "26234885"], customer_id: "36056", format: "90x50",
  status: "error", counts: { error: 1, warning: 0, passed: 2 }, active: 3, ...extra,
});
const ORDERS = [
  dto(26234883, { status: "error", errors: ["Разрешение 180 DPI ниже 250"], customer_comment: "Прохання перевірити прізвища" }),
  dto(26234881),
  dto(26234882),
];
const MEMBERS = [member(26234883, 3, { status: "error" }), member(26234881, 1), member(26234882, 2)];
const reasons = [{ category: "Разрешение", text: "Низкое разрешение изображений" }, { category: "Прочее", text: "Нет вылетов" }];

let app;
let host;
let pinia;

async function mount(kitSummary = summary()) {
  pinia = createPinia();
  setActivePinia(pinia);
  const kits = useKitsStore();
  const checks = useChecksStore();
  checks.activeRun = { id: "run-1", status: "completed" };
  kits.runId = "run-1";
  kits.summaries = [kitSummary];
  kits.views = {};
  vi.spyOn(api, "kitOrders").mockImplementation(async (_run, _main, { page = 1, page_size = 20 }) => ({
    items: ORDERS.slice((page - 1) * page_size, page * page_size).map((order) => ({ ...order })),
    page, page_size, total: ORDERS.length, total_pages: Math.ceil(ORDERS.length / page_size),
    members: MEMBERS.map((item) => ({ ...item })),
  }));
  const events = [];
  host = document.createElement("div");
  document.body.append(host);
  app = createApp(KitCard, { summary: kitSummary, runId: "run-1", reasons, onKitAction: (...args) => events.push(args) });
  app.use(pinia).mount(host);
  await nextTick();
  return { kits, checks, events };
}
const button = (text) => [...host.querySelectorAll("button")].find((item) => item.textContent.includes(text));
const settle = async () => { await vi.waitFor(() => {}); await new Promise((resolve) => setTimeout(resolve, 0)); await nextTick(); };

beforeEach(() => {
  clearReturnDrafts();
  vi.restoreAllMocks();
  // Превью в раскрытой строке грузятся через fetch: в тестах — без ответа.
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
});
afterEach(() => {
  app?.unmount();
  host?.remove();
  vi.unstubAllGlobals();
});

describe("KitCard", () => {
  it("renders the collapsed summary without loading the orders", async () => {
    await mount();
    expect(host.textContent).toContain("№ 26234881");
    expect(button("В печать").textContent).toContain("В печать · 2");
    expect(host.querySelector(".kit-row")).toBeNull();
    expect(api.kitOrders).not.toHaveBeenCalled();
  });

  it("shows an incomplete badge with the missing order numbers", async () => {
    await mount();
    const badge = host.querySelector(".kit-incomplete");
    expect(badge.textContent).toBe("Неполный: 3/5");
    expect(badge.title).toContain("26234884, 26234885");
    badge.click();
    await nextTick();
    expect(host.querySelector(".kit-missing").textContent).toContain("26234884, 26234885");
    // Значок не ограничивает действия.
    expect(button("Вернуть комплект").disabled).toBe(false);
  });

  it("opens the table with thumbnails and opens the full order card under a clicked row", async () => {
    await mount();
    button("Показать заказы").click();
    await settle();
    const rows = host.querySelectorAll(".kit-row:not(.kit-row-head)");
    expect(rows).toHaveLength(3);
    expect(rows[0].querySelector(".kit-thumb img").getAttribute("src")).toBe("/api/files/f26234883/preview?size=thumbnail");
    expect(rows[0].textContent).toContain("3/5");
    expect(rows[0].querySelector(".kit-issue").className).toContain("issue-error");
    expect(rows[1].textContent).toContain("главный");
    // Крупные превью не загружаются, пока заказ не раскрыт.
    expect(host.querySelector(".kit-full")).toBeNull();
    expect(host.querySelector(".preview-pair")).toBeNull();

    rows[0].click();
    await nextTick();
    const full = host.querySelectorAll(".kit-full");
    expect(full).toHaveLength(1);
    expect(full[0].previousElementSibling.dataset.order).toBe("36056:26234883");
    const card = full[0].querySelector(".order-card.order-card-wide");
    expect(card.querySelector("h3").textContent).toContain("26234883");
    expect(card.querySelector("[data-testid=customer-comment]").textContent).toContain("Прохання перевірити прізвища");
    expect(card.querySelector(".preview-pair")).not.toBeNull();
    expect(host.querySelectorAll(".preview-pair")).toHaveLength(1);
    expect(host.querySelector(".kit-detail")).toBeNull();
    expect(button("Полная карточка")).toBeUndefined();

    // Другая строка: открыта только её карточка.
    rows[1].click();
    await nextTick();
    expect(host.querySelectorAll(".kit-full .order-card")).toHaveLength(1);
    expect(host.querySelector(".kit-full").previousElementSibling.dataset.order).toBe("36056:26234881");

    // Повторный щелчок по строке сворачивает.
    rows[1].click();
    await nextTick();
    expect(host.querySelector(".kit-full")).toBeNull();
  });

  it("scrolls the opened order into view and moves focus to its card", async () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    try {
      await mount();
      button("Показать заказы").click();
      await settle();
      const row = host.querySelector(".kit-row[data-order='36056:26234882']");
      row.click();
      await settle();
      expect(scroll).toHaveBeenCalledTimes(1);
      expect(scroll.mock.contexts[0]).toBe(row);
      expect(scroll.mock.calls[0][0]).toMatchObject({ block: "start" });
      expect(document.activeElement).toBe(host.querySelector(".kit-full"));

      // Сворачивание не прокручивает экран.
      host.querySelector(".kit-full-close").click();
      await settle();
      expect(scroll).toHaveBeenCalledTimes(1);
    } finally {
      delete Element.prototype.scrollIntoView;
    }
  });

  it("collapses the opened order with its close control", async () => {
    const { kits } = await mount();
    button("Показать заказы").click();
    await settle();
    host.querySelector(".kit-row[data-order='36056:26234882']").click();
    await nextTick();
    host.querySelector(".kit-full-close").click();
    await nextTick();
    expect(host.querySelector(".kit-full")).toBeNull();
    expect(kits.viewOf(MAIN).expandedId).toBeNull();
  });

  it("wires the opened OrderCard to the checks store like a single order card", async () => {
    const { checks, kits } = await mount();
    button("Показать заказы").click();
    await settle();
    host.querySelector(".kit-row[data-order='36056:26234881']").click();
    await nextTick();
    const card = host.querySelector(".kit-full .order-card");
    card.querySelector(".select-order input").click();
    await nextTick();
    expect(checks.selected).toEqual(["aggregate:36056:26234881"]);
    // Выбор в карточке и в строке таблицы — одно и то же.
    expect(host.querySelector(".kit-row[data-order='36056:26234881'] input").checked).toBe(true);
    expect(card.classList.contains("selected")).toBe(true);

    // Решение по коррекции перечитывает и страницу комплекта, где показан заказ.
    vi.spyOn(api, "correction").mockResolvedValue({});
    vi.spyOn(checks, "resync").mockResolvedValue();
    const refresh = vi.spyOn(kits, "scheduleRefresh").mockImplementation(() => {});
    await checks.decide({ aggregate_id: "36056:26234881" }, "accept");
    expect(api.correction).toHaveBeenCalledWith("run-1", "36056:26234881", { decision: "accept" });
    expect(refresh).toHaveBeenCalled();
  });

  it("shows the failed action result of a kit order inside its opened card", async () => {
    const { checks } = await mount();
    checks.actionResults["aggregate:36056:26234883"] = { order_id: "26234883", status: "error", message: "Не найдено сформированное превью" };
    button("Показать заказы").click();
    await settle();
    expect(host.querySelector(".kit-row-result").textContent).toBe("Не найдено сформированное превью");
    host.querySelector(".kit-row[data-order='36056:26234883']").click();
    await nextTick();
    expect(host.querySelector(".kit-full .action-result").textContent).toBe("Не найдено сформированное превью");
  });

  it("has no review marks: no progress, no «Не просмотрены» chip, no review buttons", async () => {
    await mount();
    button("Показать заказы").click();
    await settle();
    host.querySelector(".kit-row:not(.kit-row-head)").click();
    await nextTick();
    expect(host.textContent).not.toMatch(/[Пп]росмотрен|Просмотр|Отметить выбранные/);
    expect(host.querySelector(".kit-progress, .kit-review, [data-action=review-next], [data-action=review-page]")).toBeNull();
    expect([...host.querySelectorAll(".kit-chip")].map((chip) => chip.textContent)).toEqual(["Все3", "Ошибки1"]);
  });

  it("shows face and back thumbnails side by side in large square boxes without cropping", async () => {
    ORDERS[1].files.push({ id: "b26234881", side: "back", filename: "(36056-26234881)_back.pdf", thumbnail_url: "/api/files/b26234881/preview?size=thumbnail" });
    try {
      await mount();
      button("Показать заказы").click();
      await settle();
      const thumbs = host.querySelectorAll(".kit-row[data-order='36056:26234881'] .kit-thumbs > .kit-thumb");
      expect(thumbs).toHaveLength(2);
      expect([...thumbs].map((thumb) => thumb.querySelector("img").alt)).toEqual(["face: 26234881", "back: 26234881"]);
    } finally {
      ORDERS[1].files.pop();
    }
    const css = readFileSync("src/components/KitCard.vue", "utf8");
    const px = Number(css.match(/\.kit-table\{--kit-thumb:(\d+)px/)[1]);
    expect(px).toBeGreaterThanOrEqual(72);
    expect(css).toMatch(/\.kit-thumb\{[^}]*width:var\(--kit-thumb\);height:var\(--kit-thumb\)/);
    expect(css).toMatch(/\.kit-thumb img\{[^}]*width:var\(--kit-thumb\);height:var\(--kit-thumb\);[^}]*object-fit:contain/);
  });

  it("assigns the kit comment to all members and clears it", async () => {
    const { checks } = await mount();
    button("Комментарий для комплекта").click();
    await settle();
    expect(host.textContent).toContain("Sborka получит один комментарий");
    expect(host.querySelector(".kit-comment-count").textContent).toBe("назначено 0 из 3");
    host.querySelector(".kit-comment-reasons input").click();
    await nextTick();
    expect(host.querySelector(".kit-comment-preview").textContent).toBe("Низкое разрешение изображений.");
    button("Назначить всем").click();
    await settle();
    for (const item of MEMBERS) expect(checks.returnCommentFor(item)).toBe("Низкое разрешение изображений.");
    expect(host.querySelector(".kit-comment-count").textContent).toBe("назначено 3 из 3");

    button("Снять со всех").click();
    await settle();
    for (const item of MEMBERS) expect(checks.returnCommentFor(item)).toBe("");
    expect(host.querySelector(".kit-comment-count").textContent).toBe("назначено 0 из 3");
  });

  it("delegates print and return of the kit to the dashboard", async () => {
    const { events } = await mount();
    button("В печать").click();
    button("Вернуть комплект").click();
    expect(events).toEqual([["print", MAIN], ["reject", MAIN]]);
  });

  it("disables kit print when no order is ready", async () => {
    await mount(summary({ counts: { error: 3 }, incomplete: false }));
    expect(button("В печать").disabled).toBe(true);
    expect(host.querySelector(".kit-incomplete")).toBeNull();
  });
});
