import { afterEach, describe, expect, it, vi } from "vitest";
import { createApp, nextTick } from "vue";
import PreviewViewer from "./PreviewViewer.vue";

const mounted = [];
let calls = [];
let id = 0;
function mount(files, extra = {}) {
  const host = document.createElement("div");
  document.body.append(host);
  const app = createApp(PreviewViewer, { files, ...extra });
  app.mount(host);
  mounted.push(() => { app.unmount(); host.remove(); });
  return host;
}
const ok = () => Promise.resolve({ ok: true, status: 200, blob: async () => new Blob(["preview"]) });
afterEach(() => {
  mounted.splice(0).forEach((unmount) => unmount());
  calls = [];
  id = 0;
  vi.unstubAllGlobals();
});

describe("PreviewViewer", () => {
  it("keeps thumbnail and full PDF rendition URLs page-specific", async () => {
    vi.stubGlobal("URL", { ...URL, createObjectURL: vi.fn(() => `blob:viewer-${++id}`), revokeObjectURL: vi.fn() });
    vi.stubGlobal("fetch", vi.fn((src) => { calls.push(src); return ok(); }));
    const host = mount([{
      id: "file-1", filename: "two-page.pdf", page_count: 2,
      preview_paths: ["face.png", "back.png"],
      thumbnail_url: "/api/files/file-1/preview?size=thumbnail",
      full_preview_url: "/api/files/file-1/preview?size=full",
    }]);
    await nextTick();
    await Promise.resolve();
    expect(calls).toEqual([
      "/api/files/file-1/preview?size=thumbnail&page=1",
      "/api/files/file-1/preview?size=thumbnail&page=2",
    ]);
    host.querySelector(".preview-image").click();
    await nextTick();
    await Promise.resolve();
    expect(calls).toContain("/api/files/file-1/preview?size=full&page=1");
  });
});

describe("PreviewViewer missing side", () => {
  const backOnly = { id: "b", filename: "x_back.pdf", side: "back", parsed: { side: "back", back_colors: 4 }, width_mm: 301, height_mm: 214, thumbnail_url: "/b.png" };
  const faceOnly = { id: "f", filename: "x_face.pdf", side: "face", parsed: { side: "face", back_colors: 4 }, thumbnail_url: "/f.png" };

  it("shows a blank face sheet instead of putting the back file into the face slot", async () => {
    vi.stubGlobal("fetch", vi.fn(ok));
    const host = mount([backOnly]);
    await nextTick();
    const cells = [...host.querySelectorAll(".preview-cell")];
    expect(cells.map((cell) => cell.querySelector(".preview-label b").textContent)).toEqual(["Face", "Back"]);
    expect(cells[0].querySelector(".preview-missing-sheet")?.textContent).toBe("Нет файла face");
    expect(cells[0].querySelector(".preview-missing-sheet").style.aspectRatio).toBe("301 / 214");
    expect(cells[1].querySelector(".preview-filename").textContent).toBe("x_back.pdf");
  });

  it("shows a blank back sheet for a duplex order without its back file", async () => {
    vi.stubGlobal("fetch", vi.fn(ok));
    const host = mount([faceOnly]);
    await nextTick();
    const cells = [...host.querySelectorAll(".preview-cell")];
    expect(cells).toHaveLength(2);
    expect(cells[1].querySelector(".preview-missing-sheet")?.textContent).toBe("Нет файла back");
  });

  it("keeps a single slot for a one-sided order", async () => {
    vi.stubGlobal("fetch", vi.fn(ok));
    const host = mount([{ ...faceOnly, parsed: { side: "face", back_colors: 0 } }]);
    await nextTick();
    expect(host.querySelectorAll(".preview-cell")).toHaveLength(1);
    expect(host.querySelector(".preview-missing-sheet")).toBeNull();
  });
});

describe("PreviewViewer fold editing", () => {
  const files = [
    { id: "f", filename: "x_face.pdf", side: "face", parsed: { side: "face", back_colors: 4 }, thumbnail_url: "/api/files/f/preview?size=thumbnail" },
    { id: "b", filename: "x_back.pdf", side: "back", parsed: { side: "back", back_colors: 4 }, thumbnail_url: "/api/files/b/preview?size=thumbnail" },
  ];
  const side = (base) => ({ sheet_mm: [301, 214], trim_box_mm: [2, 2, 299, 212], safe_zone_mm: 4, axis: "width", lines_mm: [99, 198], base_url: base });
  const foldLayout = (extra = {}) => ({
    type: "c-fold", count: 2, axis: "width", source: "auto", back_mirrored: true, needs_confirmation: false,
    drawable: true, editable: true, edit_blocked_reason: null, version: "7",
    sides: { face: side("/base?side=face"), back: side("/base?side=back") },
    ...extra,
  });
  const order = (extra) => ({ aggregate_id: "42:200", order_id: "200", fold_layout: foldLayout(extra) });

  it("has no fold button without fold_layout and keeps preview URLs unchanged", async () => {
    vi.stubGlobal("fetch", vi.fn((src) => { calls.push(src); return ok(); }));
    vi.stubGlobal("URL", { ...URL, createObjectURL: vi.fn(() => `blob:viewer-${++id}`), revokeObjectURL: vi.fn() });
    const host = mount(files, { order: { order_id: "200" }, runId: "run-1" });
    await nextTick();
    await Promise.resolve();
    expect(host.querySelector(".preview-fold-button")).toBeNull();
    expect(calls).toEqual(["/api/files/f/preview?size=thumbnail", "/api/files/b/preview?size=thumbnail"]);
  });

  it("adds the layout version to preview URLs so saved previews reload", async () => {
    vi.stubGlobal("fetch", vi.fn((src) => { calls.push(src); return ok(); }));
    vi.stubGlobal("URL", { ...URL, createObjectURL: vi.fn(() => `blob:viewer-${++id}`), revokeObjectURL: vi.fn() });
    const host = mount(files, { order: order(), runId: "run-1" });
    await nextTick();
    await Promise.resolve();
    expect(calls).toEqual(["/api/files/f/preview?size=thumbnail&v=7", "/api/files/b/preview?size=thumbnail&v=7"]);
    host.querySelector(".preview-image").click();
    await nextTick();
    await Promise.resolve();
    expect(calls).toContain("/api/files/f/preview?size=full&v=7");
  });

  it("opens the fold editor from the «Сгиб…» button", async () => {
    vi.stubGlobal("fetch", vi.fn(ok));
    vi.stubGlobal("URL", { ...URL, createObjectURL: vi.fn(() => `blob:viewer-${++id}`), revokeObjectURL: vi.fn() });
    const host = mount(files, { order: order(), runId: "run-1" });
    await nextTick();
    const buttons = host.querySelectorAll(".preview-fold-button");
    expect(buttons).toHaveLength(1);
    expect(buttons[0].disabled).toBe(false);
    buttons[0].click();
    await nextTick();
    const editor = document.body.querySelector(".fold-editor");
    expect(editor).not.toBeNull();
    expect(editor.querySelectorAll(".fold-editor-side")).toHaveLength(2);
    editor.querySelector(".fold-cancel").click();
    await nextTick();
    expect(document.body.querySelector(".fold-editor")).toBeNull();
  });

  it("shows a disabled button with the reason when editing is blocked", async () => {
    vi.stubGlobal("fetch", vi.fn(ok));
    const host = mount(files, { order: order({ editable: false, edit_blocked_reason: "Заказ передан в печать" }), runId: "run-1" });
    await nextTick();
    const button = host.querySelector(".preview-fold-button");
    expect(button.disabled).toBe(true);
    expect(button.title).toBe("Заказ передан в печать");
    button.click();
    await nextTick();
    expect(document.body.querySelector(".fold-editor")).toBeNull();
  });

  it("does not request previews of a broken file and shows a placeholder", async () => {
    const fetchSpy = vi.fn(ok);
    vi.stubGlobal("fetch", fetchSpy);
    const host = mount([
      { id: "bf", filename: "x_face.tif", side: "face", parsed: { side: "face", back_colors: 4 }, broken: true, broken_reason: "truncated" },
      { id: "bb", filename: "x_back.tif", side: "back", parsed: { side: "back", back_colors: 4 }, broken: true },
    ]);
    await nextTick();
    await Promise.resolve();
    expect(fetchSpy).not.toHaveBeenCalled();
    const sheets = [...host.querySelectorAll(".preview-broken .preview-missing-sheet")].map((el) => el.textContent);
    expect(sheets).toEqual(["Битый файл — превью нет", "Битый файл — превью нет"]);
    expect(host.textContent).not.toContain("Превью создается");
    expect(host.querySelectorAll(".preview-filename")).toHaveLength(2);
  });
});
