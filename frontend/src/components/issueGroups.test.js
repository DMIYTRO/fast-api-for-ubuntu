import { describe, expect, it } from "vitest";
import {
  buildIssueGroups,
  formatGroupMessage,
  groupIssueMessages,
  groupPitStopIssues,
  issueObjectLabel,
  normalizeIssueMessage,
  orderIssueGroups,
} from "./issueGroups.js";

const pitstopIssue = (message, page, bbox = [0, 0, 10, 10], extra = {}) => ({
  severity: "error",
  action_id: 2078,
  message,
  locations: [{ page, bbox: { min_x: bbox[0], min_y: bbox[1], max_x: bbox[2], max_y: bbox[3] }, units: "pt" }],
  ...extra,
});

describe("groupIssueMessages", () => {
  it("groups exact duplicate messages and keeps distinct errors separate", () => {
    expect(groupIssueMessages(["Низкий DPI", "Низкий DPI", "Нет шрифтов"])).toEqual([
      { message: "Низкий DPI", count: 2 },
      { message: "Нет шрифтов", count: 1 },
    ]);
  });

  it("collapses messages that differ only by numbers", () => {
    expect(groupIssueMessages([
      "размер 90.2x50.1 мм; ожидается 94.0x54.0 мм",
      "размер 88.0x48.0 мм; ожидается 94.0x54.0 мм",
      "Неизвестное 17 сообщение",
      "Неизвестное 18 сообщение",
    ])).toEqual([
      { message: "Размер не соответствует ожидаемому", count: 2 },
      { message: "Неизвестное 17 сообщение", count: 2 },
    ]);
  });

  it("uses correct Russian plural forms for the object count", () => {
    expect([1, 2, 5, 11, 21, 24, 25].map(issueObjectLabel)).toEqual([
      "объект", "объекта", "объектов", "объектов", "объект", "объекта", "объектов",
    ]);
  });
});

describe("normalizeIssueMessage", () => {
  it("maps known templates to codes and collapses digits otherwise", () => {
    expect(normalizeIssueMessage("PDF страница 2: effective DPI 120.0; требуется не менее 300").code).toBe("pdf_low_dpi");
    expect(normalizeIssueMessage("TIFF содержит альфа-канал; перед отправкой удалите прозрачность").code).toBe("tiff_alpha");
    // Уменьшение высокого DPI (старые проверки) — не «Низкое разрешение» (заказ 26297631).
    expect(normalizeIssueMessage("разрешение 1160 DPI уменьшено до 300 DPI (выше 500 DPI)").code).toBe("dpi_downsampled");
    expect(normalizeIssueMessage("разрешение 150 DPI; по обеим осям требуется не меньше 250 DPI").code).toBe("low_dpi");
    expect(normalizeIssueMessage("Что-то 12 раз по 3.5 мм")).toEqual({ code: "Что-то # раз по # мм", label: "Что-то 12 раз по 3.5 мм" });
  });
});

describe("groupPitStopIssues", () => {
  it("turns 100 identical entries into one group", () => {
    const groups = groupPitStopIssues(Array.from({ length: 100 }, () => pitstopIssue("Low resolution image", 1)));
    expect(groups).toHaveLength(1);
    expect(groups[0]).toMatchObject({ count: 100, objects: 1, pages: [1], code: "action:2078", severity: "error", source: "pitstop" });
  });

  it("counts unique objects and pages from locations", () => {
    const issues = Array.from({ length: 20 }, (_, i) => pitstopIssue("Image resolution too low", 1 + (i % 2), [i, i, i + 5, i + 5]));
    const [group] = groupPitStopIssues(issues);
    expect(group.objects).toBe(20);
    expect(group.pages).toEqual([1, 2]);
    expect(group.message).toBe("Image resolution too low — 20 объектов на страницах 1, 2");
  });

  it("keeps different codes and severities apart", () => {
    const groups = groupPitStopIssues([
      pitstopIssue("RGB color is used", 1),
      pitstopIssue("Font not embedded", 1, undefined, { action_id: 1001 }),
      pitstopIssue("RGB color is used", 1, undefined, { severity: "warning" }),
      { severity: "information", message: "Page 1 has 3 images" },
    ]);
    expect(groups.map((g) => [g.severity, g.code])).toEqual([
      ["error", "action:2078"], ["error", "action:1001"], ["warning", "action:2078"], ["info", "Page # has # images"],
    ]);
    expect(groups[3].objects).toBeNull();
  });
});

describe("buildIssueGroups / orderIssueGroups", () => {
  it("prefers backend issue_groups when present", () => {
    const backend = [{ code: "x", severity: "error", source: "local", message: "X", count: 1, objects: null, pages: [], files: [], samples: ["X"] }];
    expect(orderIssueGroups({ issue_groups: backend, errors: ["a", "b"] })).toBe(backend);
  });

  it("builds groups from raw order payloads including files and pitstop", () => {
    const groups = buildIssueGroups({
      errors: [],
      processing_errors: ["PDF: Ghostscript не смог создать файл"],
      warnings: ["стороны заказа имеют разные форматы: PDF, TIFF"],
      files: [
        { filename: "a_face.tif", errors: ["разрешение 150 DPI; по обеим осям требуется не меньше 300 DPI"] },
        { filename: "a_back.tif", errors: ["разрешение 200 DPI; по обеим осям требуется не меньше 300 DPI"] },
      ],
      pitstop: { issues: [pitstopIssue("RGB color is used", 1)] },
    });
    expect(groups.map((g) => [g.source, g.severity, g.code])).toEqual([
      ["local", "error", "pdf_error"],
      ["local", "error", "low_dpi"],
      ["pitstop", "error", "action:2078"],
      ["local", "warning", "mixed_formats"],
    ]);
    expect(groups[1]).toMatchObject({ count: 2, files: ["a_face.tif", "a_back.tif"], message: "Низкое разрешение — 2 повтора в 2 файлах" });
  });

  it("formats summaries with Russian plurals", () => {
    expect(formatGroupMessage("X", { count: 1 })).toBe("X");
    expect(formatGroupMessage("X", { count: 1, objects: 1, pages: [3] })).toBe("X — 1 объект на странице 3");
    expect(formatGroupMessage("X", { count: 3, files: ["a.tif"] })).toBe("X — 3 повтора в файле a.tif");
  });
});


it("does not infer objects from page-only or partial locations", () => {
  const [pageOnly] = groupPitStopIssues([{ severity: "error", message: "DPI", locations: [{ page: 2 }, { page: 2 }] }]);
  expect(pageOnly.objects).toBeNull();
  expect(pageOnly.pages).toEqual([2]);
  const [partial] = groupPitStopIssues([pitstopIssue("DPI", 1), { severity: "error", action_id: 2078, message: "DPI" }]);
  expect(partial.objects).toBeNull();
});


it("shows current revision findings without stale source errors", () => {
  const order = { errors: ["old"], files: [{ errors: ["old DPI"] }], processing_errors: ["new"], revision_check: { errors: ["new"], warnings: [] } };
  const groups = buildIssueGroups(order);
  expect(groups).toHaveLength(1);
  expect(groups[0]).toMatchObject({ count: 1, samples: ["new"] });
  expect(buildIssueGroups({ ...order, processing_errors: [], revision_check: { errors: [], warnings: [] } })).toEqual([]);
});

describe("PitStop object counts", () => {
  const locations = Array.from({ length: 100 }, (_, index) => ({
    page: (index % 2) + 1,
    bbox: { min_x: index, min_y: 0, max_x: index + 1, max_y: 1 },
    units: "pt",
  }));
  const clipping = (extra = {}) => ({
    severity: "warning",
    action_id: "2079",
    message: "Clipping objects found (1670x on pages 1-2)",
    occurrences: 1670,
    locations,
    ...extra,
  });

  it("uses the exact count from occurrences, not the 100 listed locations", () => {
    const [group] = groupPitStopIssues([clipping()]);
    expect(group.objects).toBe(1670);
    expect(group.pages).toEqual([1, 2]);
  });

  it("shows only the client's count for an issue the Callas fix enlarged", () => {
    const [group] = groupPitStopIssues([clipping({ baseline_occurrences: 168, introduced_by_fix: 1502 })]);
    expect(group.objects).toBe(168);
  });

  it("falls back to distinct locations when occurrences is missing", () => {
    const [group] = groupPitStopIssues([clipping({ occurrences: undefined })]);
    expect(group.objects).toBe(100);
  });
});

describe("page count rules", () => {
  it("names an order with more pages than printed sides and keeps the PDF page group", () => {
    expect(normalizeIssueMessage("в заказе 3 страницы, а для двусторонней печати допускается 2 (лицо и оборот): «a.pdf» — 2 страницы, «b.tif» — 1 страница. Грубое нарушение техтребований — верните заказ на доработку").code)
      .toBe("order_too_many_pages");
    expect(normalizeIssueMessage("PDF содержит 3 страницы; допускается не более 2 (лицо и оборот)").code).toBe("pdf_too_many_pages");
    expect(normalizeIssueMessage("PDF содержит 15 страниц; допускается не более 2 (лицо и оборот)").code).toBe("pdf_too_many_pages");
  });
});

describe("policy fields in pitstop groups", () => {
  it("carries demoted, unclassified and category label", () => {
    const groups = groupPitStopIssues([
      { severity: "information", action_id: 2080, message: "Transparency", policy_demoted: true, policy_category_label: "Прозрачность", locations: [] },
      { severity: "warning", action_id: 9999, message: "New", policy_unclassified: true, locations: [] },
      { severity: "error", action_id: 1, message: "Plain", locations: [] },
    ]);
    const by = Object.fromEntries(groups.map((group) => [group.code, group]));
    expect(by["action:2080"]).toMatchObject({ severity: "info", policy_demoted: true, policy_unclassified: false, category_label: "Прозрачность" });
    expect(by["action:9999"]).toMatchObject({ policy_demoted: false, policy_unclassified: true, category_label: "" });
    expect(by["action:1"]).toMatchObject({ policy_demoted: false, policy_unclassified: false, category_label: "" });
  });
});

describe("side rotation message", () => {
  it("has its own group code, distinct from the planned-rotation warning", () => {
    expect(normalizeIssueMessage("Сторона back автоматически повёрнута на −90°: проверьте ориентацию и совмещение лица и оборота").code).toBe("side_rotated");
    expect(normalizeIssueMessage("back будет автоматически повёрнут на 90°; проверьте").code).toBe("auto_rotate");
  });
});

describe("broken file message", () => {
  it("maps the broken-file error to file_broken, not file_unreadable", () => {
    expect(normalizeIssueMessage("битый файл: не открывается — пришлите файл заново")).toEqual({ code: "file_broken", label: "Битый файл" });
    expect(normalizeIssueMessage("не удалось прочитать файл: x").code).toBe("file_unreadable");
  });
});
