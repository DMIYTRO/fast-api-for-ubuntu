import { afterEach, describe, expect, it } from "vitest";
import { createApp, nextTick } from "vue";
import ActionBar from "./ActionBar.vue";

const cleanup = [];
afterEach(() => cleanup.splice(0).forEach((fn) => fn()));
function mount(canPrint, needsPrintConfirmation = false, extra = {}) {
  const host = document.createElement("div");
  document.body.append(host);
  const actions = [];
  const app = createApp(ActionBar, {
    count: 1, selectedIds: ["100"], canPrint, needsPrintConfirmation, busy: false, ...extra,
    onAction: (...args) => actions.push(args),
  });
  app.mount(host);
  cleanup.push(() => { app.unmount(); host.remove(); });
  return actions;
}

describe("ActionBar print eligibility", () => {
  it("offers no override when the selected orders failed mandatory checks", async () => {
    mount(false);
    await nextTick();
    const buttons = [...document.querySelectorAll(".action-bar button")];
    expect(buttons.map((button) => button.textContent)).not.toContain("Отправить в работу");
    const print = buttons.find((button) => button.textContent === "Провести в печать");
    expect(print.disabled).toBe(true);
  });

  it("submits the ordinary print action for eligible orders", async () => {
    const actions = mount(true);
    await nextTick();
    [...document.querySelectorAll(".action-bar button")]
      .find((button) => button.textContent === "Провести в печать").click();
    expect(actions).toEqual([["print", ""]]);
  });

  it("asks for explicit confirmation before sending orders with errors", async () => {
    const actions = mount(true, true);
    await nextTick();
    const print = () => [...document.querySelectorAll(".action-bar button")]
      .find((button) => button.textContent === "Провести в печать");
    print().click();
    await nextTick();
    expect(actions).toEqual([]);
    expect(document.body.textContent).toContain("Заказ с ошибками. Отправить в печать под вашу ответственность?");
    [...document.querySelectorAll(".confirm-card button")].find((button) => button.textContent === "Отмена").click();
    await nextTick();
    expect(actions).toEqual([]);
    print().click();
    await nextTick();
    [...document.querySelectorAll(".confirm-card button")]
      .find((button) => button.textContent === "Отправить под мою ответственность").click();
    expect(actions).toEqual([["print", "", true]]);
  });
});

describe("ActionBar forced build", () => {
  it("explains that the final PDF will be built and checked before printing", async () => {
    const message = "Заказ с ошибками (низкое разрешение: от 197 DPI при норме 250). Будет собран итоговый PDF и отправлен в печать под вашу ответственность.";
    const actions = mount(true, true, { printNeedsBuild: true, confirmMessages: [message] });
    await nextTick();
    [...document.querySelectorAll(".action-bar button")].find((button) => button.textContent === "Провести в печать").click();
    await nextTick();
    expect(document.querySelector(".forced-print-reasons").textContent).toContain("от 197 DPI при норме 250");
    expect(document.body.textContent).toContain("проверен PitStop");
    expect(document.body.textContent).not.toContain("Будет отправлен готовый итоговый PDF");
    [...document.querySelectorAll(".confirm-card button")]
      .find((button) => button.textContent === "Собрать и отправить под мою ответственность").click();
    expect(actions).toEqual([["print", "", true]]);
  });

  it("shows the build in progress on the print button", async () => {
    mount(true, true, { printNeedsBuild: true, busy: true });
    await nextTick();
    expect(document.querySelector(".action-bar .button.success").textContent).toBe("Сборка итогового PDF…");
  });
});

describe("ActionBar kit warning", () => {
  it("warns that Sborka returns the whole kit", async () => {
    const host = document.createElement("div");
    document.body.append(host);
    const app = createApp(ActionBar, {
      count: 2, selectedIds: ["a", "b"], canPrint: false, busy: false,
      kits: [{ main_id: "26234881", size: 19, selected: 2 }],
    });
    app.mount(host);
    cleanup.push(() => { app.unmount(); host.remove(); });
    await nextTick();
    [...document.querySelectorAll(".action-bar button")]
      .find((button) => button.textContent === "Вернуть на доработку").click();
    await nextTick();
    const warning = document.querySelector(".kit-return-warning");
    expect(warning?.textContent).toContain("Комплект 26234881 (19 заказов, выбрано 2)");
    expect(warning?.textContent).toContain("Sborka вернёт клиенту весь комплект");
  });
});

describe("ActionBar return dialog", () => {
  function mountReturn(extra = {}) {
    const host = document.createElement("div");
    document.body.append(host);
    const actions = [];
    const app = createApp(ActionBar, {
      count: 2, selectedIds: ["aggregate:1", "aggregate:2"], canPrint: false, busy: false,
      orders: [{ aggregate_id: 1, order_id: "101", status: "error" }, { aggregate_id: 2, order_id: "102", status: "warning" }],
      comments: { "aggregate:1": "Низьке розширення.\nНемає вильотів." },
      reasons: [{ category: "Размер", text: "Розмір не збігається" }, { category: "Цвет", text: "RGB" }],
      onAction: (...args) => actions.push(args),
      ...extra,
    });
    app.mount(host);
    cleanup.push(() => { app.unmount(); host.remove(); });
    return actions;
  }
  const openReturn = async () => {
    await nextTick();
    [...document.querySelectorAll(".action-bar button")].find((button) => button.textContent === "Вернуть на доработку").click();
    await nextTick();
  };

  it("shows each order's reasons and the common ones that will be added", async () => {
    const actions = mountReturn();
    await openReturn();
    const orders = () => [...document.querySelectorAll(".bulk-return-order")].map((item) => item.textContent);
    expect(orders()[0]).toContain("№ 101");
    expect(orders()[0]).toContain("Низьке розширення.");
    expect(orders()[1]).toContain("Комментарий не выбран");
    expect(document.querySelector(".bulk-return-empty-warning").textContent).toContain("Без комментария: 1");

    document.querySelector(".return-option input").click();
    await nextTick();
    expect(orders()[0]).toContain("Немає вильотів.Розмір не збігається.общая");
    expect(orders()[1]).toContain("Розмір не збігається.");
    expect(document.querySelector(".bulk-return-empty-warning")).toBeNull();

    document.querySelector(".bulk-return-dialog .button.danger").click();
    await nextTick();
    expect(actions).toEqual([["reject", { selected: ["Розмір не збігається"], custom: "" }]]);
  });

  it("marks kit members that go back through the kit's head order", async () => {
    mountReturn({
      orders: [{ order_id: "201", kit: { main_id: "200", position: 2 } }, { order_id: "200", kit: { main_id: "200", position: 1 } }],
      selectedIds: ["legacy:201", "legacy:200"], comments: {},
    });
    await openReturn();
    const orders = [...document.querySelectorAll(".bulk-return-order")].map((item) => item.textContent);
    expect(orders[0]).toContain("№ 200");
    expect(orders[1]).toContain("через заказ № 200");
  });
});

describe("ActionBar removes reasons assigned in the card", () => {
  it("emits removal of one reason and of all reasons of an order", async () => {
    const host = document.createElement("div");
    document.body.append(host);
    const removed = [];
    const cleared = [];
    const order = { aggregate_id: 1, order_id: "101", status: "error" };
    const lines = [{ source: "A", custom: false, text: "A." }, { source: "B", custom: false, text: "B." }];
    const app = createApp(ActionBar, {
      count: 1, selectedIds: ["aggregate:1"], canPrint: false, busy: false, orders: [order],
      comments: { "aggregate:1": "A.\nB." }, returnLines: { "aggregate:1": lines },
      "onRemove-return-line": (...args) => removed.push(args),
      "onClear-return": (...args) => cleared.push(args),
    });
    app.mount(host);
    cleanup.push(() => { app.unmount(); host.remove(); });
    await nextTick();
    [...document.querySelectorAll(".action-bar button")].find((button) => button.textContent === "Вернуть на доработку").click();
    await nextTick();
    expect(document.querySelector(".bulk-return-order").textContent).toContain("из карточки: 2");
    document.querySelector(".bulk-return-line .return-line-remove").click();
    expect(removed).toEqual([[order, lines[0]]]);
    document.querySelector(".bulk-return-clear").click();
    expect(cleared).toEqual([[order]]);
  });
});
