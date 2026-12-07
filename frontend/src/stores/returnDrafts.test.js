import { describe, expect, it } from "vitest";
import { combineReturnComment } from "./returnDrafts.js";

describe("combineReturnComment", () => {
  it("uses only the common reasons when the order has none of its own", () => {
    expect(combineReturnComment("", ["A", "B"], "")).toBe("1) A;\n2) B.");
    expect(combineReturnComment("", [], "")).toBe("");
  });

  it("keeps the order's own comment when there are no common reasons", () => {
    expect(combineReturnComment("1) A;\n2) B.", [], "")).toBe("1) A;\n2) B.");
  });

  it("continues the numbering of the order's own reasons", () => {
    expect(combineReturnComment("1) A;\n2) B.", ["C"], "свой")).toBe("1) A;\n2) B;\n3) C;\n4) свой.");
    expect(combineReturnComment("A.", ["C"], "")).toBe("1) A;\n2) C.");
  });

  it("does not renumber free multi-line text", () => {
    expect(combineReturnComment("Строка один\nстрока два", ["C"], "")).toBe("Строка один\nстрока два\nC.");
  });
});
