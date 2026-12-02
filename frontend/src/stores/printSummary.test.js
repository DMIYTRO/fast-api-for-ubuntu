import { describe, expect, it } from "vitest";
import { printSummaryView } from "./printSummary.js";

describe("printSummaryView", () => {
  it("reports every sent order found in Print", () => {
    expect(printSummaryView({ requested: 10, sent: 10, in_print: 10, missing: [], already_sent: [], not_sent: [] }))
      .toEqual({ tone: "ok", text: "В печать отправлено 10 из 10, в папке Print — 10." });
  });

  it("raises an alarm when a sent order has no PDF in Print", () => {
    const view = printSummaryView({ requested: 10, sent: 10, in_print: 9, missing: ["26296468"], already_sent: [], not_sent: [] });
    expect(view.tone).toBe("error");
    expect(view.text).toContain("в папке Print только 9");
    expect(view.text).toContain("26296468");
  });

  it("names orders that were not sent", () => {
    const view = printSummaryView({
      requested: 3, sent: 2, in_print: 2, missing: [], already_sent: [],
      not_sent: [{ order_id: "100", code: "pdf_missing", message: "Файл PDF не найден" }],
    });
    expect(view.tone).toBe("error");
    expect(view.text).toBe("В печать отправлено 2 из 3, в папке Print — 2; не отправлено 1: 100 — Файл PDF не найден.");
  });

  it("is empty without a summary from the server", () => {
    expect(printSummaryView(null)).toBeNull();
  });
});
