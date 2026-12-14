import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApp, h, nextTick } from "vue";
import OrderCard from "./OrderCard.vue";
import { prepressDisplay } from "./prepress.js";

const mounted = [];
function mount(order) {
  const host = document.createElement("div");
  document.body.append(host);
  const app = createApp(OrderCard, {
    order,
    runId: "run-1",
    selected: false,
    reasons: [],
  });
  app.mount(host);
  mounted.push(() => { app.unmount(); host.remove(); });
  return host;
}

// Содержимое справочных строк проверяется с включённым показом; по умолчанию они скрыты.
beforeEach(() => { prepressDisplay.showInfoNotes = true; });
afterEach(() => { mounted.splice(0).forEach((unmount) => unmount()); prepressDisplay.showInfoNotes = false; });

describe("OrderCard export", () => {
  it("shows only the PDF icon link when the order has export URLs", () => {
    const host = mount({
      order_id: "2", status: "passed", files: [],
      pdf_url: "/api/orders/2/pdf?run_id=run-1",
      html_url: "/runs/run-1/report",
      json_url: "/api/checks/run-1/export.json",
    });

    const links = host.querySelectorAll(".export-links a");
    expect(links).toHaveLength(1);
    const [link] = links;
    expect(link.getAttribute("href")).toBe("/api/orders/2/pdf?run_id=run-1");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("aria-label")).toBe("Открыть PDF заказа");
    expect(link.querySelector("svg")).not.toBeNull();
  });
});

describe("OrderCard source download", () => {
  const file = (id, name, side) => ({ id, filename: name, name, side, source_url: `/api/files/${id}/source` });

  it("puts a single download icon next to the PDF icon for one source file", () => {
    const host = mount({
      order_id: "3", status: "passed", pdf_url: "/api/orders/3/pdf?run_id=run-1",
      files: [file("11", "26300001_face.pdf", "face")],
    });

    const links = host.querySelectorAll(".export-links a");
    expect(links).toHaveLength(2);
    const source = host.querySelector(".order-source-link");
    expect(source.tagName).toBe("A");
    expect(source.getAttribute("href")).toBe("/api/files/11/source?download=1");
    expect(source.getAttribute("download")).toBe("26300001_face.pdf");
    expect(source.getAttribute("aria-label")).toBe("Скачать исходный файл");
    expect(source.querySelector("svg")).not.toBeNull();
    expect(links[0].getAttribute("aria-label")).toBe("Открыть PDF заказа");
  });

  it("downloads one ZIP of the order when there are several files", () => {
    const host = mount({
      order_id: "4", aggregate_id: "36056:4", status: "passed", pdf_url: "/api/orders/4/pdf?run_id=run-1",
      files: [file("21", "order_back.tif", "back"), file("20", "order_face.tif", "face")],
    });

    expect(host.querySelector("button.order-source-link")).toBeNull();
    const link = host.querySelector("a.order-source-link");
    expect(link.getAttribute("href")).toBe("/api/checks/run-1/orders/36056%3A4/sources.zip");
    expect(link.getAttribute("download")).toBe("4.zip");
    expect(link.getAttribute("aria-label")).toBe("Скачать архив исходных файлов");
    expect(link.getAttribute("title")).toContain("(2)");
  });

  it("names the ZIP of a kit order after the main order, even for one file", () => {
    const host = mount({
      order_id: "26234883", status: "passed",
      kit: { main_id: "26234881", member_ids: ["26234881", "26234882", "26234883"], position: 3, size: 3 },
      files: [file("40", "26234883_face.pdf", "face")],
    });

    const link = host.querySelector("a.order-source-link");
    expect(link.getAttribute("href")).toBe("/api/checks/run-1/orders/26234883/sources.zip");
    expect(link.getAttribute("download")).toBe("26234881.zip");
    expect(link.getAttribute("title")).toContain("26234881");
  });

  it("shows the download icon even when the order has no built PDF", () => {
    const host = mount({ order_id: "5", status: "error", files: [file("30", "bad.jpg", "face")] });
    expect(host.querySelector(".order-pdf-link:not(.order-source-link)")).toBeNull();
    expect(host.querySelector("a.order-source-link").getAttribute("href")).toBe("/api/files/30/source?download=1");
  });

  it("has no download icon without source files", () => {
    const host = mount({ order_id: "6", status: "passed", files: [] });
    expect(host.querySelector(".order-source-link")).toBeNull();
  });
});

describe("OrderCard processing failures", () => {
  it("shows PDF processing errors and explains why PitStop has no report", async () => {
    const host = mount({
      order_id: "26128104",
      customer_id: "22557",
      status: "error",
      pitstop_status: "not_checked",
      errors: [],
      processing_errors: ["PDF: Ghostscript не смог создать файл"],
      files: [],
    });
    await nextTick();

    expect(host.querySelector(".issue-list.errors")?.textContent)
      .toContain("PDF: Ghostscript не смог создать файл");
    expect(host.querySelector(".pitstop-skipped")?.textContent)
      .toContain("PitStop не проверял этот заказ");
    expect(host.querySelector(".pitstop-skipped")?.textContent)
      .toContain("успешного создания итогового PDF");
  });

  it("shows the Callas fix block only when there is a PDF or a comparison", async () => {
    const plain = mount({ order_id: "1", status: "passed", files: [] });
    const withPdf = mount({ order_id: "2", status: "passed", files: [], pdf_url: "/api/orders/2/pdf" });
    const withFix = mount({
      order_id: "3", status: "passed", files: [],
      callas_fix: { comparison: { status: "failed", plan: { key: "size", title: "Коррекция размера" }, error: "boom" } },
    });
    await nextTick();
    expect(plain.querySelector(".callas-fix")).toBeNull();
    expect(withPdf.querySelector("button.callas-size-fix")).not.toBeNull();
    expect(withFix.querySelector(".fix-comparison")?.textContent).toContain("Коррекция размера");
  });
});

describe("OrderCard issue grouping", () => {
  it("renders backend issue_groups with counts and expandable details", async () => {
    const host = mount({
      order_id: "1", customer_id: "2", status: "error", files: [],
      errors: ["x", "x"],
      issue_groups: [
        { code: "low_dpi", severity: "error", source: "local", message: "Низкое разрешение — 2 повтора в 2 файлах", count: 2, objects: null, pages: [], files: ["a_face.tif", "a_back.tif"], samples: ["разрешение 150 DPI", "разрешение 200 DPI"] },
        { code: "mixed_formats", severity: "warning", source: "local", message: "стороны заказа имеют разные форматы: PDF, TIFF", count: 1, objects: null, pages: [], files: [], samples: [] },
        { code: "action:2078", severity: "error", source: "pitstop", message: "RGB color is used — 3 объекта", count: 1, objects: 3, pages: [1], files: [], samples: [] },
      ],
    });
    await nextTick();
    const errors = host.querySelector(".issue-list.errors");
    expect(errors.querySelectorAll("li.issue-group")).toHaveLength(1);
    expect(errors.textContent).toContain("Низкое разрешение — 2 повтора в 2 файлах");
    expect(errors.textContent).toContain("×2");
    expect(errors.textContent).toContain("Файлы: a_face.tif, a_back.tif");
    expect(errors.textContent).toContain("разрешение 150 DPI");
    expect(errors.textContent).not.toContain("RGB color is used");
    expect(host.querySelector(".issue-list.warnings").textContent).toContain("стороны заказа имеют разные форматы");
  });

  it("groups raw messages by type when issue_groups is missing", async () => {
    const host = mount({
      order_id: "1", status: "error", files: [],
      errors: ["размер 90.2x50.1 мм; ожидается 94.0x54.0 мм", "размер 88.0x48.0 мм; ожидается 94.0x54.0 мм"],
    });
    await nextTick();
    const items = host.querySelectorAll(".issue-list.errors li.issue-group");
    expect(items).toHaveLength(1);
    expect(items[0].textContent).toContain("Размер не соответствует ожидаемому — 2 повтора");
  });
});

describe("OrderCard TIFF flatten result", () => {
  it("shows flatten icon only for successful processing metadata", async () => {
    const pending = mount({ order_id: "1", files: [{ name: "layered.tif", has_unflattened_layers: true }] });
    const completed = mount({ order_id: "2", files: [{
      name: "layered.tif", has_unflattened_layers: true, tiff_flattened: true,
      tiff_visible_layer_count: 2, tiff_hidden_layer_count: 1,
    }] });
    await nextTick();
    expect(pending.querySelector(".tiff-flatten-indicator")).toBeNull();
    expect(completed.querySelector(".tiff-flatten-indicator")?.textContent).toContain("TIFF сведён");
    expect(completed.querySelector(".tiff-flatten-indicator")?.title).toContain("видимых слоёв 2, скрытых 1");
  });
});

describe("OrderCard RGB to CMYK badge", () => {
  const base = { order_id: "1", customer_id: "2", status: "passed", errors: [], files: [] };

  it("shows the active RGB badge when the color model was converted", async () => {
    const host = mount({ ...base, color_conversion: { status: "converted", profile: "P", pages: [1, 2] } });
    await nextTick();
    const badge = host.querySelector(".rgb-cmyk-indicator");
    expect(badge?.textContent).toBe("RGB");
    expect(badge?.classList.contains("inactive")).toBe(false);
    expect(badge?.title).toContain("RGB переведён в CMYK");
    expect(badge?.title).toContain("1, 2");
  });

  it("shows an inactive badge without conversion or after a failed conversion", async () => {
    const none = mount(base);
    const failed = mount({ ...base, color_conversion: { status: "failed", error: "x" } });
    await nextTick();
    for (const host of [none, failed]) {
      const badge = host.querySelector(".rgb-cmyk-indicator");
      expect(badge).not.toBeNull();
      expect(badge.classList.contains("inactive")).toBe(true);
      expect(badge.title).toBe("RGB → CMYK не выполнялся");
    }
  });
});

describe("OrderCard expected size", () => {
  const file = (extra) => ({
    name: "06_NP(K)_(SRA3)_(434x314)_4-0_(3773-1)_1-face.pdf",
    parsed: { side: "face", width_mm: 434, height_mm: 314, front_colors: 4, back_colors: 0 },
    ...extra,
  });
  const order = (files) => ({ order_id: "1", customer_id: "3773", status: "passed", errors: [], files });

  it("shows the backend reference size (SRA3 already includes bleed)", async () => {
    const host = mount(order([file({ expected_mm: [314, 434] })]));
    await nextTick();
    expect(host.textContent).toContain("314 × 434");
    expect(host.textContent).not.toContain("438 × 318");
  });

  it("falls back to format + 4 mm for old runs without expected_mm", async () => {
    const host = mount(order([file({})]));
    await nextTick();
    expect(host.textContent).toContain("438 × 318");
  });
});

describe("OrderCard kit badge", () => {
  it("shows the kit position and its main order", async () => {
    const host = mount({
      order_id: "26234882", customer_id: "36056", status: "warning", errors: [], files: [],
      kit: { main_id: "26234881", member_ids: [], position: 2, size: 19 },
    });
    await nextTick();
    const badge = host.querySelector(".kit-indicator");
    expect(badge?.textContent).toContain("Комплект 2/19 · 26234881");
    expect(badge?.getAttribute("title")).toContain("возвращает в Sborka весь комплект");
  });

  it("has no badge outside a kit", async () => {
    const host = mount({ order_id: "1", customer_id: "2", status: "passed", errors: [], files: [] });
    await nextTick();
    expect(host.querySelector(".kit-indicator")).toBeNull();
  });
});

describe("OrderCard check policy", () => {
  const base = { order_id: "1", customer_id: "2", status: "passed", errors: [], files: [] };

  it("shows the policy label as a badge and hides it for old runs", async () => {
    const basic = mount({ ...base, check_policy: { key: "basic", label: "Облегчённая проверка (Input)", reason: "input_root" } });
    const full = mount({ ...base, check_policy: { key: "full", label: "Полная проверка (CorelDRAW)", reason: "strict_folder" } });
    const old = mount(base);
    await nextTick();
    expect(basic.querySelector(".check-policy-indicator")?.textContent).toBe("Облегчённая проверка (Input)");
    expect(basic.querySelector(".check-policy-indicator")?.classList.contains("policy-basic")).toBe(true);
    expect(full.querySelector(".check-policy-indicator")?.textContent).toBe("Полная проверка (CorelDRAW)");
    expect(old.querySelector(".check-policy-indicator")).toBeNull();
  });

  it("shows the source folder chip next to the file name in the details", async () => {
    const host = mount({ ...base, files: [{ id: "f1", filename: "a.pdf", source_folder: "CorelDRAW" }, { id: "f2", filename: "b.pdf", source_folder: "" }] });
    await nextTick();
    host.querySelector(".details-toggle").click();
    await nextTick();
    const chips = host.querySelectorAll(".source-folder-chip");
    expect(chips).toHaveLength(1);
    expect(chips[0].textContent).toBe("CorelDRAW");
  });

  it("shows a demoted clipping group as an info note, not a warning", async () => {
    const host = mount({
      ...base,
      issue_groups: [{ code: "action:2079", severity: "info", source: "pitstop", message: "Clipping objects found — 3 объекта", count: 1, samples: [], files: [], pages: [], policy_demoted: true, fix_plan: "remove_clipping" }],
    });
    await nextTick();
    const notes = host.querySelector(".prepress-notes");
    expect(notes?.classList.contains("warnings")).toBe(false);
    expect(notes?.querySelector("[data-note=clipping]")?.classList.contains("note-info")).toBe(true);
    expect(notes?.textContent).toContain("Не влияет на статус (облегчённая проверка)");
  });

  it("hides the grey info block by default: it repeats the PitStop report", async () => {
    prepressDisplay.showInfoNotes = false;
    const host = mount({
      ...base,
      color_conversion: { status: "converted", reason: "rgb", icc_removed: true },
      issue_groups: [{ code: "action:2079", severity: "info", source: "pitstop", message: "Clipping objects found — 43 объекта", count: 1, samples: [], files: [], pages: [], policy_demoted: true, fix_plan: "remove_clipping" }],
    });
    await nextTick();
    expect(host.querySelector(".prepress-notes")).toBeNull();
    expect(host.textContent).not.toContain("Допечатная обработка");
  });

  it("still shows prepress warnings when info lines are hidden", async () => {
    prepressDisplay.showInfoNotes = false;
    const host = mount({
      ...base,
      color_conversion: { status: "failed", reason: "icc", error: "callas недоступен" },
      issue_groups: [{ code: "action:2079", severity: "info", source: "pitstop", message: "Clipping objects found — 3 объекта", count: 1, samples: [], files: [], pages: [], policy_demoted: true, fix_plan: "remove_clipping" }],
    });
    await nextTick();
    const notes = host.querySelector(".prepress-notes");
    expect(notes?.classList.contains("warnings")).toBe(true);
    expect(notes?.textContent).toContain("Не удалось снять ICC-профиль: callas недоступен");
    expect(notes?.querySelector("[data-note=clipping]")).toBeNull();
  });
});

describe("OrderCard color correction lines", () => {
  const base = { order_id: "1", customer_id: "2", status: "passed", errors: [], files: [] };
  const noteText = (host) => host.querySelector(".prepress-notes")?.textContent || "";

  it("rgb conversion and old records without reason", async () => {
    const withReason = mount({ ...base, color_conversion: { status: "converted", reason: "rgb", pages: [1] } });
    const old = mount({ ...base, color_conversion: { status: "converted", pages: [1, 2] } });
    await nextTick();
    expect(noteText(withReason)).toContain("Цветовая модель: RGB → CMYK скорректирована");
    expect(noteText(old)).toContain("Цветовая модель: RGB → CMYK скорректирована");
    expect(withReason.querySelector(".prepress-notes")?.classList.contains("warnings")).toBe(false);
    expect(old.querySelector(".rgb-cmyk-indicator")?.classList.contains("inactive")).toBe(false);
  });

  it("rgb conversion with icc removed adds an ICC line", async () => {
    const host = mount({ ...base, color_conversion: { status: "converted", reason: "rgb", icc_removed: true } });
    await nextTick();
    expect(noteText(host)).toContain("Цветовая модель: RGB → CMYK скорректирована");
    expect(noteText(host)).toContain("Цветовой профиль: ICC снят");
  });

  it("icc-only conversion does not light the RGB badge", async () => {
    const host = mount({ ...base, color_conversion: { status: "converted", reason: "icc", icc_removed: true, from: "ICC", to: "DeviceCMYK", pages: [1] } });
    await nextTick();
    expect(noteText(host)).toContain("Цветовой профиль: ICC снят (CMYK без пересчёта)");
    expect(noteText(host)).not.toContain("RGB → CMYK");
    expect(host.querySelector(".rgb-cmyk-indicator")?.classList.contains("inactive")).toBe(true);
    expect(host.querySelector(".icc-off-indicator")?.classList.contains("inactive")).toBe(false);
  });

  it("skipped icc strip is a neutral note, not a warning", async () => {
    const host = mount({ ...base, color_conversion: { status: "skipped", reason: "icc", skip_reason: "lab", skip_message: "В PDF есть Lab" } });
    await nextTick();
    expect(noteText(host)).toContain("Цветовой профиль: В PDF есть Lab");
    expect(host.querySelector(".prepress-notes")?.classList.contains("warnings")).toBe(false);
  });

  it("failed conversion is an actionable warning with the error", async () => {
    const icc = mount({ ...base, color_conversion: { status: "failed", reason: "icc", error: "профиль callas недоступен" } });
    const rgb = mount({ ...base, color_conversion: { status: "failed", error: "таймаут" } });
    await nextTick();
    expect(noteText(icc)).toContain("Не удалось снять ICC-профиль: профиль callas недоступен");
    expect(icc.querySelector(".prepress-notes")?.classList.contains("warnings")).toBe(true);
    expect(noteText(rgb)).toContain("Не удалось перевести RGB в CMYK: таймаут");
  });
});

describe("OrderCard customer comment", () => {
  const long = "друк з лицьової сторони\n\nколір не міняти\n  ВЕЛИКЕ_СЛОВО_" + "Ж".repeat(120);

  it("shows the full comment under the previews title and before the images, as text", async () => {
    const host = mount({
      order_id: "26252239", status: "passed", files: [],
      customer_comment: "друк з лицьової сторони",
    });
    await nextTick();

    const block = host.querySelector("[data-testid='customer-comment']");
    expect(block).not.toBeNull();
    expect(block.textContent).toContain("Комментарий заказчика");
    expect(block.querySelector(".customer-comment-text").textContent).toBe("друк з лицьової сторони");
    const column = host.querySelector(".preview-column");
    const order = [...column.children];
    expect(order[0].textContent).toContain("Превью макетов");
    expect(order[1]).toBe(block);
    expect(order[1].compareDocumentPosition(column.querySelector(".custom-preview")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("keeps every line and the whole long text with no truncation or toggle", async () => {
    const host = mount({ order_id: "1", status: "passed", files: [], customer_comment: long });
    await nextTick();

    const text = host.querySelector(".customer-comment-text");
    expect(text.textContent).toBe(long); // all lines, blank line included, byte for byte
    expect(host.querySelector(".customer-comment button, .customer-comment a")).toBeNull();
    expect(host.querySelector(".customer-comment").textContent).not.toContain("…");
  });

  it("renders HTML-looking comment as plain text", async () => {
    const host = mount({
      order_id: "1", status: "passed", files: [],
      customer_comment: "<img src=x onerror=alert(1)><b>жирний</b>",
    });
    await nextTick();

    const text = host.querySelector(".customer-comment-text");
    expect(text.querySelector("img, b")).toBeNull();
    expect(text.textContent).toBe("<img src=x onerror=alert(1)><b>жирний</b>");
  });

  it.each([undefined, null, "", "  \n\t "])("hides the row for an empty comment (%j)", async (value) => {
    const host = mount({ order_id: "1", status: "passed", files: [], customer_comment: value });
    await nextTick();
    expect(host.querySelector("[data-testid='customer-comment']")).toBeNull();
    expect(host.textContent).not.toContain("Комментарий заказчика");
  });

  it("is available on a PitStop error and with no images", async () => {
    const host = mount({
      order_id: "26252239", status: "error", pitstop_status: "failed", files: [], preview_paths: [],
      pitstop: { execution_status: "failed", verdict: "error", technical_error: "PitStop недоступен" },
      customer_comment: "друк з лицьової сторони",
    });
    await nextTick();
    expect(host.querySelector(".customer-comment-text")?.textContent).toBe("друк з лицьової сторони");
  });

  it("appears on an already shown card when the order is updated", async () => {
    const order = { order_id: "1", status: "waiting_confirmation", files: [] };
    const host = document.createElement("div");
    document.body.append(host);
    const { reactive } = await import("vue");
    const state = reactive({ order });
    const app = createApp({ render: () => h(OrderCard, { order: state.order, runId: "run-1", selected: false, reasons: [] }) });
    app.mount(host);
    mounted.push(() => { app.unmount(); host.remove(); });
    await nextTick();
    expect(host.querySelector(".customer-comment")).toBeNull();

    state.order = { ...order, customer_comment: "пізня відповідь" };
    await nextTick();
    expect(host.querySelector(".customer-comment-text")?.textContent).toBe("пізня відповідь");
  });
});

describe("OrderCard customer preview (scheme)", () => {
  const scheme = {
    url: "/api/checks/run-1/orders/26255491/customer-preview",
    last_modified: "Sat, 21 Nov 2026 09:55:27 GMT",
    source_url: "https://sborka.ua/preview/abc.jpg",
  };
  const postpress = { operations: [{ kind: "drilling", label: "Сверление", count: 1, diameter_mm: 5 }] };

  it.each([undefined, null, {}, { url: "" }])("is absent without a scheme (%j)", async (value) => {
    const host = mount({ order_id: "1", status: "passed", files: [], customer_preview: value, postpress });
    await nextTick();
    expect(host.querySelector("[data-testid='customer-preview']")).toBeNull();
    expect(host.querySelector("[data-testid='customer-preview-mark']")).toBeNull();
    expect(host.textContent).not.toContain("Схема заказчика");
  });

  it("shows the thumbnail and caption right after the comment, before the previews", async () => {
    const host = mount({ order_id: "26255491", status: "passed", files: [], customer_comment: "отвір по центру", customer_preview: scheme, postpress });
    await nextTick();

    const block = host.querySelector("[data-testid='customer-preview']");
    expect(block).not.toBeNull();
    expect(block.previousElementSibling).toBe(host.querySelector("[data-testid='customer-comment']"));
    expect(block.compareDocumentPosition(host.querySelector(".custom-preview")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(block.querySelector(".customer-preview-thumb img")).not.toBeNull();
    expect(block.textContent).toContain("Схема заказчика");
    expect(block.querySelector(".customer-preview-ops").textContent).toBe("Сверление, 1 отв., Ø 5 мм");
    const expected = new Date(scheme.last_modified).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
    expect(block.querySelector(".customer-preview-date").textContent).toBe(`загружена ${expected}`);
    expect(block.textContent).toContain("клик — открыть крупно");
    const link = block.querySelector(".customer-preview-source");
    expect(link.getAttribute("href")).toBe(scheme.source_url);
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
  });

  it.each([null, "not a date"])("omits the date when last_modified is %j", async (value) => {
    const host = mount({ order_id: "1", status: "passed", files: [], customer_preview: { ...scheme, last_modified: value } });
    await nextTick();
    expect(host.querySelector(".customer-preview-date")).toBeNull();
    expect(host.querySelector("[data-testid='customer-preview']").textContent).not.toContain("загружена");
  });

  it("opens a lightbox on click and Enter, closes on ✕, outside click and Esc", async () => {
    const host = mount({ order_id: "1", status: "passed", files: [], customer_preview: scheme });
    await nextTick();
    const lightbox = () => document.body.querySelector("[data-testid='customer-preview-lightbox']");
    expect(lightbox()).toBeNull();

    host.querySelector(".customer-preview-thumb").click();
    await nextTick();
    expect(lightbox()).not.toBeNull();
    expect(lightbox().classList.contains("lightbox")).toBe(true);
    expect(lightbox().querySelector("img")).not.toBeNull();
    lightbox().querySelector(".icon-button").click();
    await nextTick();
    expect(lightbox()).toBeNull();

    host.querySelector(".customer-preview-thumb").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await nextTick();
    expect(lightbox()).not.toBeNull();
    lightbox().click();
    await nextTick();
    expect(lightbox()).toBeNull();

    host.querySelector(".customer-preview-thumb").click();
    await nextTick();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await nextTick();
    expect(lightbox()).toBeNull();
  });

  it("marks the header and opens the scheme from the mark", async () => {
    const host = mount({ order_id: "1", status: "passed", files: [], customer_preview: scheme, postpress });
    await nextTick();
    const mark = host.querySelector(".customer-line [data-testid='customer-preview-mark']");
    expect(mark).not.toBeNull();
    expect(mark.textContent.trim()).toBe("схема");
    expect(mark.getAttribute("title")).toBe("Заказчик приложил схему постпечати — сверьте с макетом");
    expect(mark.previousElementSibling.classList.contains("postpress-indicator")).toBe(true);
    mark.click();
    await nextTick();
    expect(document.body.querySelector("[data-testid='customer-preview-lightbox']")).not.toBeNull();
  });

  it("appears on an already shown card when a late scheme arrives", async () => {
    const order = { order_id: "1", status: "waiting_confirmation", files: [] };
    const host = document.createElement("div");
    document.body.append(host);
    const { reactive } = await import("vue");
    const state = reactive({ order });
    const app = createApp({ render: () => h(OrderCard, { order: state.order, runId: "run-1", selected: false, reasons: [] }) });
    app.mount(host);
    mounted.push(() => { app.unmount(); host.remove(); });
    await nextTick();
    expect(host.querySelector("[data-testid='customer-preview']")).toBeNull();

    state.order = { ...order, customer_preview: scheme };
    await nextTick();
    expect(host.querySelector("[data-testid='customer-preview']")).not.toBeNull();
    expect(host.querySelector("[data-testid='customer-preview-mark']")).not.toBeNull();
  });

  it("never renders HTML from the date and drops a non-http source link", async () => {
    const host = mount({
      order_id: "1", status: "passed", files: [],
      customer_preview: { url: scheme.url, last_modified: "<img src=x onerror=alert(1)>", source_url: "javascript:alert(1)" },
    });
    await nextTick();
    const block = host.querySelector("[data-testid='customer-preview']");
    expect(block.querySelectorAll("img")).toHaveLength(1); // only the thumbnail
    expect(block.querySelector("a")).toBeNull();
    expect(block.innerHTML).not.toContain("onerror");
  });

  it("keeps an HTML-looking source URL as an attribute only", async () => {
    const source = "https://sborka.ua/p/\"><script>alert(1)</script>";
    const host = mount({ order_id: "1", status: "passed", files: [], customer_preview: { ...scheme, source_url: source } });
    await nextTick();
    const block = host.querySelector("[data-testid='customer-preview']");
    expect(block.querySelector("script")).toBeNull();
    expect(block.querySelector(".customer-preview-source").getAttribute("href")).toBe(source);
  });
});

describe("OrderCard return comment summary", () => {
  it("shows the pre-selected return reason next to the comment button", async () => {
    const host = mount({
      order_id: "26242148", customer_id: "3773", status: "error", files: [],
      return_suggestions: [{ text: "Низкое разрешение изображений", category: "Разрешение", confidence: "high", preselect: true, evidence: "" }],
    });
    await nextTick();
    const actions = host.querySelector(".order-head-actions");
    expect(actions.querySelector(".return-badge")?.textContent).toBe("1");
    expect(actions.querySelector(".return-summary-text")?.textContent).toBe("Низкое разрешение изображений");
  });
});

describe("OrderCard action result", () => {
  const base = { order_id: "26257189", customer_id: "1", status: "warning", errors: [], files: [] };

  it.each([
    [{ status: "prepared", action: "print" }, "status-ok", "Подготовлено"],
    [{ status: "review_required", action: "print", message: "Созданы PDF для недостающих сторон." }, "status-attention", "Созданы PDF из слоёв TIFF"],
    [{ status: "conflict", action: "print", message: "Файл с таким именем уже есть." }, "status-attention", "Файл с таким именем уже есть."],
    [{ status: "error", action: "print", message: "Не найден один или несколько исходных файлов заказа." }, "status-error", "Не найден один"],
    [{ status: "rejected", action: "print", message: "Заказ не прошёл проверку." }, "status-error", "Заказ не прошёл проверку."],
    [{ status: "failed", action: "print" }, "status-error", "причина не сохранена"],
  ])("renders %o with the right tone and no raw status", async (actionResult, tone, text) => {
    const host = mount({ ...base, action_result: actionResult });
    await nextTick();
    const line = host.querySelector(".action-result");
    expect(line.classList.contains(tone)).toBe(true);
    expect(line.textContent).toContain(text);
    expect(line.textContent).not.toMatch(/failed|rejected|review_required|Действие:/);
  });
});

describe("OrderCard layered TIFF review after reload", () => {
  it("loads the generated export from the stored action result", async () => {
    const { api } = await import("../services/api.js");
    const calls = [];
    const original = api.layeredTiffPreview;
    api.layeredTiffPreview = async (url) => { calls.push(url); return { status: "completed", pdf_url: "/export.pdf" }; };
    try {
      mount({
        order_id: "26257189", status: "warning", errors: [],
        files: [{ id: "f-1", name: "face.tif", side: "face", has_unflattened_layers: true, layered_tiff_export_url: "/api/layered/f-1" }],
        // Так карточку отдаёт сервер после перечитывания заказов (stored_action_result).
        action_result: { status: "review_required", action: "print", generated_layered_file_ids: ["f-1"] },
      });
      await nextTick();
      expect(calls).toEqual(["/api/layered/f-1"]);
    } finally {
      api.layeredTiffPreview = original;
    }
  });
});

describe("OrderCard postpress operations", () => {
  it("shows postpress operations next to the fold with rounding and drilling details", async () => {
    const host = mount({
      order_id: "1", status: "passed", files: [],
      postpress: {
        raw: "биговка : 1; Сгиб : 1; Рулонна ламінація …; скругление углов : 4; Сверление : 2, &empty; - 5 мм; кашировка : 2",
        fold: { type: "half-fold", count: 1, operation: "Биг", label: "Биг: 1", needs_confirmation: false },
        operations: [
          { kind: "lamination", label: "Ламинация", detail: "мат, 2 стороны, 25 мкм", text: "Рулонна ламінація …" },
          { kind: "rounding", label: "Скругление углов", count: 4, text: "скругление углов : 4" },
          { kind: "drilling", label: "Сверление", count: 2, diameter_mm: 5, text: "Сверление : 2, ∅ - 5 мм" },
          { kind: "mounting", label: "Кашировка", count: 2, text: "кашировка : 2" },
        ],
      },
    });
    await nextTick();
    const line = host.querySelector(".customer-line");
    expect(line.querySelector(".fold-indicator")?.textContent).toContain("Биг: 1");
    const ops = [...line.querySelectorAll(".postpress-indicator")];
    expect(ops.map((el) => el.querySelector("b").textContent)).toEqual([
      "Ламинация: мат, 2 стороны, 25 мкм", "Скругление углов", "Сверление", "Кашировка",
    ]);
    expect(ops[1].querySelector(".postpress-count").textContent).toBe("4 угла");
    expect(ops[2].querySelector(".postpress-count").textContent).toBe("2 отв.");
    expect(ops[2].querySelector(".postpress-diameter").textContent).toBe("Ø 5 мм");
    expect(ops[2].title).toContain("Sborka: Сверление");
    expect(ops[3].querySelector(".postpress-count").textContent).toBe("× 2");
  });

  it("shows nothing extra when Sborka sent no operations", async () => {
    const host = mount({ order_id: "2", status: "passed", files: [], postpress: { raw: "Комплект : 2" } });
    await nextTick();
    expect(host.querySelector(".postpress-indicator")).toBeNull();
  });
});

describe("OrderCard cancelled in Sborka", () => {
  it("shows a grey cancelled note instead of the order body and hides return controls", async () => {
    const host = mount({
      order_id: "26255491", status: "cancelled", files: [], errors: ["заказ отменён клиентом в Сборке: проверка не выполнялась"],
      sborka_cancelled: { sborka_status: "14", moved_to: "/in/Cancelled/26255491", moved_files: ["a.pdf"] },
    });
    await nextTick();
    expect(host.querySelector(".order-status").textContent).toBe("Отменён клиентом");
    expect(host.querySelector(".sborka-cancelled").textContent).toContain("/in/Cancelled/26255491");
    expect(host.querySelector(".order-body")).toBeNull();
    expect(host.querySelector(".paid-design")).toBeNull();
  });

  it("shows the move error when the files stayed in place", async () => {
    const host = mount({ order_id: "1", status: "cancelled", files: [], sborka_cancelled: { moved_to: "/x", move_error: "a.pdf: Permission denied" } });
    await nextTick();
    expect(host.querySelector(".sborka-cancelled-error").textContent).toContain("Permission denied");
  });
});

describe("OrderCard side rotation", () => {
  it("marks an order whose side was rotated to match the other side", () => {
    const host = mount({
      order_id: "26288404", status: "error", files: [],
      side_alignment: { side: "back", degrees: -90, file: "x-back.jpg", page: null },
    });
    const badge = host.querySelector("[data-testid='side-rotation-indicator']");
    expect(badge?.textContent).toContain("Повёрнут на −90°");
    expect(badge?.title).toContain("против часовой стрелки");
    expect(badge?.title).toContain("Сторона back (x-back.jpg)");
  });

  it("shows no rotation badge without side_alignment", () => {
    const host = mount({ order_id: "1", status: "passed", files: [] });
    expect(host.querySelector("[data-testid='side-rotation-indicator']")).toBeNull();
  });
});

describe("OrderCard fold badge", () => {
  const layout = (extra = {}) => ({
    type: "c-fold", count: 2, operation: "Сгиб", label: "Сгиб: намотка · 2", axis: "width", source: "auto",
    back_mirrored: true, needs_confirmation: false, drawable: true, editable: true, version: "1", sides: {}, ...extra,
  });
  const fold = { type: "c-fold", count: 2, operation: "Сгиб", label: "Сгиб: намотка · 2" };

  it("shows type, count, axis and source of the fold layout", () => {
    const host = mount({ order_id: "1", status: "passed", files: [], postpress: { fold }, fold_layout: layout() });
    const badge = host.querySelector(".fold-indicator");
    expect(badge.querySelector("b").textContent).toBe("Сгиб: намотка · 2 · вертикально · авто");
    expect(badge.classList.contains("unsupported")).toBe(false);
  });

  it("marks an operator layout and the horizontal axis", () => {
    const host = mount({ order_id: "1", status: "passed", files: [], postpress: { fold }, fold_layout: layout({ axis: "height", source: "operator", changed_by: "admin" }) });
    const badge = host.querySelector(".fold-indicator");
    expect(badge.querySelector("b").textContent).toBe("Сгиб: намотка · 2 · горизонтально · оператор");
    expect(badge.title).toContain("Изменил: admin");
  });

  it("names the new gate-fold and crease types", () => {
    const gate = mount({ order_id: "1", status: "passed", files: [], fold_layout: layout({ type: "gate-fold", count: 2, label: "Сгиб: окно · 2" }) });
    expect(gate.querySelector(".fold-indicator b").textContent).toBe("Сгиб: окно · 2 · вертикально · авто");
    const crease = mount({ order_id: "2", status: "passed", files: [], postpress: { fold: { type: "crease", count: 3, operation: "Биговка" } } });
    expect(crease.querySelector(".fold-indicator b").textContent).toBe("Биговка: биговка · 3");
    expect(crease.querySelector(".fold-indicator").classList.contains("unsupported")).toBe(false);
    const layoutCrease = mount({ order_id: "3", status: "passed", files: [], fold_layout: layout({ type: "crease", count: 3, operation: "Биг", label: "Биговка · 3" }) });
    expect(layoutCrease.querySelector(".fold-indicator b").textContent).toBe("Биговка · 3 · вертикально · авто");
  });

  it("flags an unrecognised fold that needs the operator", () => {
    const host = mount({ order_id: "1", status: "passed", files: [], fold_layout: layout({ type: "unknown", label: "Сгиб: 2 окошко", needs_confirmation: true, drawable: false }) });
    const badge = host.querySelector(".fold-indicator");
    expect(badge.classList.contains("unsupported")).toBe(true);
    expect(badge.querySelector("b").textContent).toBe("Сгиб: 2 окошко · авто");
    expect(badge.title).toContain("выберите тип");
  });

  it("keeps the old badge from postpress.fold for runs without fold_layout", () => {
    const host = mount({ order_id: "1", status: "passed", files: [], postpress: { fold: { type: "z-fold", count: 3, operation: "Сгиб" } } });
    expect(host.querySelector(".fold-indicator b").textContent).toBe("Сгиб: гармошка · 3");
  });

  it("passes the order to the preview so the «Сгиб…» button appears", () => {
    const host = mount({ order_id: "1", aggregate_id: "9:1", status: "passed", files: [{ id: "f", filename: "a_face.pdf", side: "face", thumbnail_url: "/f.png" }], fold_layout: layout() });
    expect(host.querySelector(".preview-fold-button")).not.toBeNull();
  });
});

describe("OrderCard broken file", () => {
  it("shows the broken-file notice above the previews and no preview request", () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ ok: true, status: 200, json: async () => ({}), blob: async () => new Blob([]) })));
    const host = mount({
      order_id: "26328948", status: "error", errors: ["битый файл: не открывается — пришлите файл заново"],
      files: [{ id: "f1", filename: "x_face.tif", side: "face", broken: true, broken_reason: "truncated" }],
      broken_files: { files: [{ name: "x_face.tif", reason: "truncated" }], moved_to: "Troubles/26328948", moved: true, move_error: null },
    });
    const notice = host.querySelector("[data-testid=broken-file-notice]");
    expect(notice).not.toBeNull();
    expect(notice.textContent).toContain("Troubles/26328948");
    expect(host.querySelector(".preview-broken")).not.toBeNull();
    expect(fetch.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/api/files/f1/preview"))).toEqual([]);
    vi.unstubAllGlobals();
  });
});

describe("OrderCard source type icons", () => {
  it("shows one icon per source type next to the order number", () => {
    const host = mount({
      order_id: "5", status: "passed",
      files: [
        { id: "1", filename: "5-face.tif", side: "face" },
        { id: "2", filename: "5-back.tif", side: "back" },
        { id: "3", filename: "5-extra.pdf", source_folder: "CorelDRAW" },
      ],
    });

    const icons = host.querySelectorAll(".order-title-line .source-type-icon");
    expect([...icons].map((icon) => icon.querySelector("text").textContent)).toEqual(["TIF", "CDR"]);
    expect(icons[0].getAttribute("title")).toBe("Исходник TIFF: 5-face.tif, 5-back.tif");
  });
});

describe("Параметры проверки по сторонам", () => {
  const face = {
    side: "face", expected_mm: [424, 301], actual_width_mm: 310.1, actual_height_mm: 440,
    dpi: 300, colorspace: "CMYK", actual_format: "TIFF",
  };
  const table = files => mount({ order_id: "1", status: "error", files }).querySelector(".specs-table");
  const cells = row => Array.from(row.cells, el => el.textContent.trim());

  it("сопоставляет размер, разрешение и цвет каждой стороны с нормой", async () => {
    const result = table([face, { ...face, side: "back", actual_width_mm: 301.9,
      actual_height_mm: 424, dpi_x: 300, dpi_y: 200, colorspace: "RGB" }]);
    expect(cells(result.rows[0])).toEqual(["Параметр", "Ожидается", "Face", "Расхождение", "Back", "Расхождение"]);
    expect(cells(result.rows[1]).slice(1)).toEqual(["301 × 424", "310.1 × 440", "+9.1 × +16 мм", "301.9 × 424", "✓"]);
    expect(cells(result.rows[2]).slice(2)).toEqual(["300 × 300", "✓", "300 × 200", "−50 DPI"]);
    expect(cells(result.rows[3]).slice(-2)).toEqual(["RGB", "→ CMYK"]);
    const toggle = result.closest(".inspection-column").querySelector("label input");
    toggle.click();
    await nextTick();
    expect(result.tBodies[0].rows).toHaveLength(3);
    toggle.click();
    await nextTick();
    expect(result.tBodies[0].rows).toHaveLength(5);
  });

  it("скрывает Back и не сравнивает условные размеры без DPI", () => {
    const result = table([{ ...face, resolution_specified: false, assumed_size_mm: [100, 150], assumed_dpi: 200 }]);
    expect(result.rows[0].cells).toHaveLength(4);
    expect(cells(result.rows[1]).slice(-2)).toEqual(["≈100 × 150 мм (при 200 DPI)", "—"]);
    expect(cells(result.rows[2]).at(-1)).toBe("Нет DPI");
  });

  it("не выдаёт отсутствующие данные или вектор за соответствие норме", () => {
    const result = table([{ side: "face", pdf_content_type: "vector" }]);
    expect(result.querySelectorAll(".match, .mismatch")).toHaveLength(0);
  });
});

it("сравнивает обе стороны независимо при разных ориентациях и двух отклонениях", () => {
  const file = { expected_mm: [100, 200], actual_width_mm: 98, actual_height_mm: 200, actual_format: "PNG" };
  const host = mount({ order_id: "1", status: "error", files: [
    { ...file, side: "face" },
    { ...file, side: "back", actual_width_mm: 205, actual_height_mm: 100 },
  ] });
  const rows = host.querySelector(".specs-table").rows;
  expect(rows[1].cells[1].textContent).toContain("Back 200 × 100");
  expect(rows[1].cells[3].textContent).toContain("-2 × 0 мм");
  expect(rows[1].cells[5].textContent).toContain("+5 × 0 мм");
  expect(rows[4].querySelectorAll(".match")).toHaveLength(2);
});

it("показывает общую причину возврата только на головной карточке комплекта", async () => {
  const kit = { main_id: "26383176", size: 10 };
  const reason = { text: "Розмір SRA3", preselect: true };
  const main = mount({ order_id: kit.main_id, status: "error", files: [], kit: { ...kit, position: 1 }, kit_return_suggestions: [reason] });
  const member = mount({ order_id: "26383177", status: "error", files: [], kit: { ...kit, position: 2 }, return_suggestions: [reason] });
  await nextTick();
  expect(main.querySelector(".return-summary").textContent).toContain(reason.text);
  expect(member.querySelector(".return-trigger")).toBeNull();
});

it("не считает расхождением обрезку по рамке клиента без ошибки проверки", () => {
  const file = {
    name: "a.pdf", side: "", expected_mm: [314, 434], actual_width_mm: 320, actual_height_mm: 450,
    size_fix: { auto: true, to_mm: [314, 434] }, processing_actions: [{ pages: [{ client_box: "BleedBox" }] }],
  };
  const sizeRow = errors => mount({ order_id: "1", status: "warning", files: [file], errors })
    .querySelector(".specs-table").rows[1];
  const normal = sizeRow([]);
  expect(normal.cells[2].textContent).toContain("обрезка → 314 × 434");
  expect(normal.cells[3].textContent.trim()).toBe("✓");
  const flagged = sizeRow(["a.pdf: размер исходного PDF не совпадает с ожидаемым. Проверьте обрезку."]);
  expect(flagged.cells[3].textContent).toContain("+6 × +16 мм");
});
