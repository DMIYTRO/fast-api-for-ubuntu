import { afterEach, describe, expect, it, vi } from "vitest";
import { createApp, h, nextTick, reactive } from "vue";
import FoldOverlay from "./FoldOverlay.vue";
import { backLinesFromFace, clampLine, clientToSheet, panelsFromLines, safeZones, toTrimLines } from "./foldLayout.js";

// 297×210 с вылетом 2 мм, намотка 2, линии вертикальные (контракт fold_layout).
const face = () => ({
  sheet_mm: [301, 214],
  trim_box_mm: [2, 2, 299, 212],
  safe_zone_mm: 4,
  axis: "width",
  lines_mm: [99, 198],
  panels_mm: [[2, 99], [99, 198], [198, 299]],
});

const mounted = [];
function mount(props) {
  const host = document.createElement("div");
  document.body.append(host);
  const state = reactive({ ...props });
  const app = createApp({ render: () => h(FoldOverlay, state) });
  app.mount(host);
  mounted.push(() => { app.unmount(); host.remove(); });
  return { host, state };
}
afterEach(() => mounted.splice(0).forEach((unmount) => unmount()));

const pointer = (type, clientX, clientY = 50) => new MouseEvent(type, { bubbles: true, cancelable: true, clientX, clientY });
const strokeLines = (host) => [...host.querySelectorAll(".fold-line-stroke")];

describe("FoldOverlay drawing", () => {
  it("draws fold lines, panel safe zones and the trim box in sheet millimetres", () => {
    const { host } = mount({ side: face() });
    const svg = host.querySelector("svg.fold-overlay");
    expect(svg.getAttribute("viewBox")).toBe("0 0 301 214");
    expect(svg.getAttribute("preserveAspectRatio")).toBe("xMidYMid meet");

    const lines = strokeLines(host);
    expect(lines.map((line) => [line.getAttribute("x1"), line.getAttribute("y1"), line.getAttribute("x2"), line.getAttribute("y2")]))
      .toEqual([["99", "2", "99", "212"], ["198", "2", "198", "212"]]);
    expect(lines[0].getAttribute("stroke")).toBe("#ff00ff");
    expect(lines[0].getAttribute("stroke-dasharray")).toBeTruthy();

    const zones = [...host.querySelectorAll(".fold-safe")];
    expect(zones).toHaveLength(3);
    expect(zones[0].getAttribute("stroke")).toBe("#00ff00");
    expect(zones.map((zone) => ["x", "y", "width", "height"].map((key) => Number(zone.getAttribute(key)))))
      .toEqual([[6, 6, 89, 202], [103, 6, 91, 202], [202, 6, 93, 202]]);

    const trim = host.querySelector(".fold-trim");
    expect(["x", "y", "width", "height"].map((key) => Number(trim.getAttribute(key)))).toEqual([2, 2, 297, 210]);
  });

  it("draws horizontal lines across the trim width for the height axis", () => {
    const side = { ...face(), axis: "height", lines_mm: [70, 140], panels_mm: [[2, 70], [70, 140], [140, 212]] };
    const { host } = mount({ side });
    expect(strokeLines(host).map((line) => [line.getAttribute("x1"), line.getAttribute("y1"), line.getAttribute("x2"), line.getAttribute("y2")]))
      .toEqual([["2", "70", "299", "70"], ["2", "140", "299", "140"]]);
    const zones = [...host.querySelectorAll(".fold-safe")];
    expect(["x", "y", "width", "height"].map((key) => Number(zones[0].getAttribute(key)))).toEqual([6, 6, 289, 60]);
  });

  it("uses the lines prop instead of the side lines and rebuilds panels from it", () => {
    const { host } = mount({ side: face(), lines: [120, 198] });
    expect(strokeLines(host).map((line) => line.getAttribute("x1"))).toEqual(["120", "198"]);
    const zones = [...host.querySelectorAll(".fold-safe")];
    expect(Number(zones[0].getAttribute("width"))).toBe(110);
  });

  it("is not focusable or draggable unless editable", () => {
    const { host } = mount({ side: face() });
    expect(host.querySelector(".fold-line").getAttribute("tabindex")).toBeNull();
    expect(host.querySelector(".fold-line-hit")).toBeNull();
  });
});

describe("FoldOverlay editing", () => {
  function editable(extra = {}) {
    const onUpdate = vi.fn();
    const { host, state } = mount({ side: face(), editable: true, "onUpdate:lines": onUpdate, ...extra });
    const svg = host.querySelector("svg");
    svg.getBoundingClientRect = () => ({ left: 0, top: 0, width: 301, height: 214, right: 301, bottom: 214 });
    return { host, state, onUpdate };
  }

  it("drags a line with the pointer in 0.5 mm steps from the trim edge and shows its position", async () => {
    const { host, onUpdate } = editable();
    const line = host.querySelector('.fold-line[data-index="0"]');
    line.dispatchEvent(pointer("pointerdown", 99));
    line.dispatchEvent(pointer("pointermove", 120.3));
    expect(onUpdate).toHaveBeenLastCalledWith([120.5, 198]);
    await nextTick();
    expect(host.querySelector(".fold-line-label").textContent).toBe("97 мм");
    line.dispatchEvent(pointer("pointerup", 120.3));
    line.dispatchEvent(pointer("pointermove", 150));
    expect(onUpdate).toHaveBeenCalledTimes(1);
  });

  it("keeps every panel at least 5 mm, limited by neighbours and trim edges", () => {
    const { host, onUpdate } = editable();
    const first = host.querySelector('.fold-line[data-index="0"]');
    first.dispatchEvent(pointer("pointerdown", 99));
    first.dispatchEvent(pointer("pointermove", 0));
    expect(onUpdate).toHaveBeenLastCalledWith([7, 198]);
    first.dispatchEvent(pointer("pointermove", 300));
    expect(onUpdate).toHaveBeenLastCalledWith([193, 198]);
    first.dispatchEvent(pointer("pointerup", 300));

    const last = host.querySelector('.fold-line[data-index="1"]');
    last.dispatchEvent(pointer("pointerdown", 198));
    last.dispatchEvent(pointer("pointermove", 301));
    expect(onUpdate).toHaveBeenLastCalledWith([99, 294]);
  });

  it("maps pointer coordinates through the letterboxed SVG box", () => {
    const { host, onUpdate } = editable();
    // Картинка вписана в 602×600: масштаб 2, поля сверху и снизу по 86 px.
    host.querySelector("svg").getBoundingClientRect = () => ({ left: 10, top: 20, width: 602, height: 600 });
    const line = host.querySelector('.fold-line[data-index="0"]');
    line.dispatchEvent(pointer("pointerdown", 0));
    line.dispatchEvent(pointer("pointermove", 10 + 2 * 50.2, 300));
    expect(onUpdate).toHaveBeenLastCalledWith([50, 198]);
  });

  it("moves the focused line by ±0.5 mm with the arrow keys", async () => {
    const { host, onUpdate } = editable();
    const line = host.querySelector('.fold-line[data-index="1"]');
    expect(line.getAttribute("tabindex")).toBe("0");
    line.dispatchEvent(new FocusEvent("focus"));
    line.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(onUpdate).toHaveBeenLastCalledWith([99, 198.5]);
    line.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }));
    expect(onUpdate).toHaveBeenLastCalledWith([99, 197.5]);
    await nextTick();
    expect(host.querySelector(".fold-line-label").textContent).toBe("196 мм");
  });
});

describe("fold geometry helpers", () => {
  it("snaps to the step relative to the trim edge and refuses a move without room", () => {
    expect(clampLine([10.3, 50], 0, 20.2, [2.3, 100])).toBe(20.3);
    expect(clampLine([6, 9], 0, 8, [0, 15])).toBe(6);
  });

  it("converts sheet lines to trim millimetres, sorted", () => {
    expect(toTrimLines([198, 99.5], face())).toEqual([97.5, 196]);
  });

  it("mirrors the back lines along the trim and scales a different trim length", () => {
    const back = { ...face(), trim_box_mm: [3, 2, 300, 212] };
    expect(backLinesFromFace([99, 198], face(), back, true)).toEqual([104, 203]);
    expect(backLinesFromFace([99, 198], face(), back, false)).toEqual([100, 199]);
    const halfBack = { ...face(), trim_box_mm: [0, 0, 148.5, 105] };
    expect(backLinesFromFace([99, 198], face(), halfBack, false)).toEqual([48.5, 98]);
  });

  it("builds panels and skips safe zones that do not fit", () => {
    expect(panelsFromLines([198, 99], [2, 299])).toEqual([[2, 99], [99, 198], [198, 299]]);
    expect(safeZones({ ...face(), safe_zone_mm: 4 }, [[2, 8], [8, 299]], "width")).toHaveLength(1);
  });

  it("returns null for an empty box", () => {
    expect(clientToSheet({ left: 0, top: 0, width: 0, height: 0 }, [10, 10], 1, 1)).toBeNull();
  });
});
