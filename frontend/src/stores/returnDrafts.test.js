import { describe, expect, it } from "vitest";
import { buildReturnComment, combineReturnComment } from "./returnDrafts.js";

describe("buildReturnComment", () => {
  it("puts each reason on its own line without numbering", () => {
    expect(buildReturnComment(["A", "B;"], "свой")).toBe("A.\nB.\nсвой.");
    expect(buildReturnComment(["A"])).toBe("A.");
  });
});

describe("combineReturnComment", () => {
  it("uses only the common reasons when the order has none of its own", () => {
    expect(combineReturnComment("", ["A", "B"], "")).toBe("A.\nB.");
    expect(combineReturnComment("", [], "")).toBe("");
  });

  it("keeps the order's own reasons first and strips old numbering", () => {
    expect(combineReturnComment("1) A;\n2) B.", [], "")).toBe("A.\nB.");
    expect(combineReturnComment("A.\nB.", ["C"], "свой")).toBe("A.\nB.\nC.\nсвой.");
  });

  it("does not repeat a common reason the order already has", () => {
    expect(combineReturnComment("A.\nB.", ["b", "C"], "")).toBe("A.\nB.\nC.");
  });
});
