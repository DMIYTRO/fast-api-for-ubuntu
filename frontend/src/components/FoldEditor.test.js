import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApp, h, nextTick } from "vue";
import FoldEditor from "./FoldEditor.vue";
import { ApiError, api } from "../services/api.js";

const side = (lines, base = "face") => ({
  sheet_mm: [301, 214],
  trim_box_mm: [2, 2, 299, 212],
  safe_zone_mm: 4,
  axis: "width",
  lines_mm: lines,
  panels_mm: null,
  base_url: `/api/checks/run-1/orders/42%3A200/fold/base?side=${base}`,
});
const layout = (extra = {}) => ({
  type: "c-fold",
  count: 2,
  operation: "Сгиб",
  label: "Сгиб: намотка · 2",
  axis: "width",
  source: "auto",
  back_mirrored: true,
  lines_custom: false,
  needs_confirmation: false,
  drawable: true,
  editable: true,
  edit_blocked_reason: null,
  version: "3",
  sides: { face: side([99, 198]), back: side([103, 202], "back") },
  ...extra,
});

const mounted = [];
function mount(props = {}) {
  const host = document.createElement("div");
  document.body.append(host);
  const onSaved = vi.fn();
  const onClose = vi.fn();
  const app = createApp({ render: () => h(FoldEditor, { runId: "run-1", orderId: "42:200", layout: layout(), onSaved, onClose, ...props }) });
  app.mount(host);
  mounted.push(() => { app.unmount(); host.remove(); });
  return { onSaved, onClose };
}
const dialog = () => document.body.querySelector(".fold-editor");
const sideEl = (key) => dialog().querySelector(`.fold-editor-side[data-side="${key}"]`);
const lineXs = (key) => [...sideEl(key).querySelectorAll(".fold-line-stroke")].map((line) => Number(line.getAttribute("x1")));
const flush = async () => { for (let i = 0; i < 4; i += 1) { await Promise.resolve(); await nextTick(); } };
const press = (element, key) => element.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
const select = async (element, value) => {
  element.value = value;
  element.dispatchEvent(new Event("change", { bubbles: true }));
  await nextTick();
};

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ ok: true, status: 200, blob: async () => new Blob(["png"]) })));
  vi.stubGlobal("URL", { ...URL, createObjectURL: vi.fn(() => "blob:fold"), revokeObjectURL: vi.fn() });
});
afterEach(() => {
  mounted.splice(0).forEach((unmount) => unmount());
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("FoldEditor", () => {
  it("shows face and back side by side over their base images", async () => {
    mount();
    await nextTick();
    expect(sideEl("face").querySelector(".fold-overlay")).not.toBeNull();
    expect(sideEl("back").querySelector(".fold-overlay")).not.toBeNull();
    expect(lineXs("face")).toEqual([99, 198]);
    expect(lineXs("back")).toEqual([103, 202]);
    expect(sideEl("face").querySelector(".fold-line").getAttribute("tabindex")).toBe("0");
    expect(sideEl("back").querySelector(".fold-line").getAttribute("tabindex")).toBeNull();
    await flush();
    expect(fetch).toHaveBeenCalledWith("/api/checks/run-1/orders/42%3A200/fold/base?side=face", expect.any(Object));
  });

  it("asks the server for the layout when the axis changes and shows the answer", async () => {
    const preview = vi.spyOn(api, "foldPreview").mockResolvedValue({
      fold_layout: layout({ axis: "height", sides: { face: { ...side([70, 140]), axis: "height" } } }),
    });
    mount();
    await nextTick();
    dialog().querySelector('.fold-axis-button[data-axis="height"]').click();
    await nextTick();
    expect(preview).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(300);
    expect(preview).toHaveBeenCalledExactlyOnceWith(
      "run-1", "42:200",
      { type: "c-fold", count: 2, axis: "height", lines_mm: null, back_mirrored: true },
      { signal: expect.any(AbortSignal) },
    );
    await flush();
    const ys = [...sideEl("face").querySelectorAll(".fold-line-stroke")].map((line) => Number(line.getAttribute("y1")));
    expect(ys).toEqual([70, 140]);
    expect(sideEl("back")).toBeNull();
  });

  it("ignores an outdated preview answer", async () => {
    let resolveFirst;
    const preview = vi.spyOn(api, "foldPreview")
      .mockReturnValueOnce(new Promise((resolve) => { resolveFirst = resolve; }))
      .mockResolvedValueOnce({ fold_layout: layout({ sides: { face: side([50, 150]), back: side([151, 251], "back") } }) });
    mount();
    await nextTick();
    dialog().querySelector('.fold-axis-button[data-axis="height"]').click();
    await vi.advanceTimersByTimeAsync(300);
    dialog().querySelector('.fold-axis-button[data-axis="width"]').click();
    await vi.advanceTimersByTimeAsync(300);
    expect(preview).toHaveBeenCalledTimes(2);
    expect(preview.mock.calls[0][3].signal.aborted).toBe(true);
    await flush();
    resolveFirst({ fold_layout: layout({ sides: { face: side([10, 20]) } }) });
    await flush();
    expect(lineXs("face")).toEqual([50, 150]);
  });

  it("saves the unchanged lines as automatic (lines_mm null) and passes the order up", async () => {
    const order = { aggregate_id: "42:200", order_id: "200", fold_layout: layout({ version: "4" }) };
    const save = vi.spyOn(api, "saveFold").mockResolvedValue({ order });
    const { onSaved, onClose } = mount();
    await nextTick();
    dialog().querySelector(".fold-save").click();
    await flush();
    expect(save).toHaveBeenCalledExactlyOnceWith("run-1", "42:200", { type: "c-fold", count: 2, axis: null, lines_mm: null, back_mirrored: true });
    expect(onSaved).toHaveBeenCalledWith(order);
    expect(onClose).toHaveBeenCalled();
  });

  it("sends moved face lines in face-trim millimetres and mirrors them on the back", async () => {
    const save = vi.spyOn(api, "saveFold").mockResolvedValue({ order: { order_id: "200" } });
    mount();
    await nextTick();
    const line = sideEl("face").querySelector('.fold-line[data-index="0"]');
    press(line, "ArrowRight");
    await nextTick();
    expect(lineXs("face")).toEqual([99.5, 198]);
    // Обрез оборота 297 мм: 297 − 196 = 101 и 297 − 97,5 = 199,5, плюс вылет 2 мм.
    expect(lineXs("back")).toEqual([103, 201.5]);
    expect(sideEl("back").querySelector("figcaption").textContent).toContain("пересчитан по лицу");
    dialog().querySelector(".fold-save").click();
    await flush();
    expect(save).toHaveBeenCalledWith("run-1", "42:200", { type: "c-fold", count: 2, axis: null, lines_mm: [97.5, 196], back_mirrored: true });
  });

  it("drops manual lines when mirroring is switched off and keeps the back unmirrored afterwards", async () => {
    const preview = vi.spyOn(api, "foldPreview").mockResolvedValue({
      fold_layout: layout({ back_mirrored: false, sides: { face: side([99, 198]), back: side([99, 198], "back") } }),
    });
    mount();
    await nextTick();
    press(sideEl("face").querySelector('.fold-line[data-index="1"]'), "ArrowRight");
    await nextTick();
    expect(lineXs("face")).toEqual([99, 198.5]);
    const mirror = dialog().querySelector(".fold-mirror-input");
    mirror.click();
    await nextTick();
    expect(lineXs("face")).toEqual([99, 198]);
    await vi.advanceTimersByTimeAsync(300);
    expect(preview).toHaveBeenCalledWith("run-1", "42:200", { type: "c-fold", count: 2, axis: null, lines_mm: null, back_mirrored: false }, expect.any(Object));
    await flush();
    press(sideEl("face").querySelector('.fold-line[data-index="0"]'), "ArrowLeft");
    await nextTick();
    expect(lineXs("back")).toEqual([98.5, 198]);
  });

  it("resets to the automatic layout with DELETE", async () => {
    const order = { order_id: "200", fold_layout: layout({ version: "5" }) };
    const reset = vi.spyOn(api, "resetFold").mockResolvedValue({ order });
    const { onSaved, onClose } = mount({ layout: layout({ source: "operator", axis: "height" }) });
    await nextTick();
    expect(dialog().querySelector('.fold-axis-button[data-axis="height"]').getAttribute("aria-pressed")).toBe("true");
    dialog().querySelector(".fold-reset").click();
    await flush();
    expect(reset).toHaveBeenCalledExactlyOnceWith("run-1", "42:200");
    expect(onSaved).toHaveBeenCalledWith(order);
    expect(onClose).toHaveBeenCalled();
  });

  it("shows a 409 refusal in the window and stays open", async () => {
    vi.spyOn(api, "saveFold").mockRejectedValue(new ApiError("Заказ уже передан в печать: сгиб менять нельзя.", 409, { error: { code: "fold_not_editable" } }));
    const { onSaved, onClose } = mount();
    await nextTick();
    dialog().querySelector(".fold-save").click();
    await flush();
    expect(dialog().querySelector(".fold-editor-error").textContent).toBe("Заказ уже передан в печать: сгиб менять нельзя.");
    expect(onSaved).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("explains a 422 validation answer", async () => {
    vi.spyOn(api, "saveFold").mockRejectedValue(new ApiError("[object Object]", 422, { detail: [{ msg: "панель меньше 5 мм" }] }));
    mount();
    await nextTick();
    dialog().querySelector(".fold-save").click();
    await flush();
    expect(dialog().querySelector(".fold-editor-error").textContent).toBe("Неверные параметры сгиба: панель меньше 5 мм");
  });

  it("asks for a type first when Sborka's fold was not recognised", async () => {
    const unknown = layout({
      type: "unknown", count: 2, label: "Сгиб: 2 окошко", needs_confirmation: true, drawable: false,
      sides: { face: side([]), back: side([], "back") },
    });
    const preview = vi.spyOn(api, "foldPreview").mockResolvedValue({
      fold_layout: layout({ type: "gate-fold", count: 2, sides: { face: side([76.25, 224.75]), back: side([76.25, 224.75], "back") } }),
    });
    mount({ layout: unknown });
    await nextTick();
    expect(dialog().querySelector(".fold-editor-prompt").textContent).toContain("Выберите тип");
    expect(dialog().querySelector(".fold-overlay")).toBeNull();
    expect(dialog().querySelector(".fold-save").disabled).toBe(true);
    await vi.advanceTimersByTimeAsync(300);
    expect(preview).not.toHaveBeenCalled();

    await select(dialog().querySelector(".fold-type-select"), "gate-fold");
    expect(dialog().querySelector(".fold-count-select").disabled).toBe(true);
    await vi.advanceTimersByTimeAsync(300);
    expect(preview).toHaveBeenCalledExactlyOnceWith("run-1", "42:200", { type: "gate-fold", count: 2, axis: null, lines_mm: null, back_mirrored: true }, expect.any(Object));
    await flush();
    expect(lineXs("face")).toEqual([76.25, 224.75]);
    expect(dialog().querySelector(".fold-save").disabled).toBe(false);
  });

  it("forces one fold for half-fold", async () => {
    const preview = vi.spyOn(api, "foldPreview").mockResolvedValue({ fold_layout: layout({ type: "half-fold", count: 1 }) });
    mount();
    await nextTick();
    await select(dialog().querySelector(".fold-type-select"), "half-fold");
    await vi.advanceTimersByTimeAsync(300);
    expect(preview).toHaveBeenCalledExactlyOnceWith("run-1", "42:200", expect.objectContaining({ type: "half-fold", count: 1 }), expect.any(Object));
  });

  it("closes on Cancel and Escape without saving", async () => {
    const save = vi.spyOn(api, "saveFold");
    const { onClose } = mount();
    await nextTick();
    dialog().querySelector(".fold-cancel").click();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(onClose).toHaveBeenCalledTimes(2);
    expect(save).not.toHaveBeenCalled();
  });
});
