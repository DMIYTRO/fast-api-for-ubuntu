import { describe, expect, it } from "vitest";
import { sourceType, sourceTypes } from "./sourceTypes.js";

describe("sourceType", () => {
  it("recognises extensions case-insensitively", () => {
    expect(sourceType({ filename: "a-face.PDF" }).key).toBe("pdf");
    expect(sourceType({ filename: "a.tif" }).key).toBe("tiff");
    expect(sourceType({ filename: "a.TIFF" }).key).toBe("tiff");
    expect(sourceType({ name: "a.jpeg" }).key).toBe("jpeg");
    expect(sourceType({ filename: "a.jpg" }).key).toBe("jpeg");
    expect(sourceType({ filename: "a.png" }).key).toBe("png");
    expect(sourceType({ filename: "a.bmp" })).toBeNull();
    expect(sourceType({})).toBeNull();
  });

  it("treats files from the CorelDRAW folder as CorelDRAW", () => {
    expect(sourceType({ filename: "a.pdf", source_folder: "CorelDRAW" }).key).toBe("cdr");
    expect(sourceType({ filename: "a.cdr" }).key).toBe("cdr");
  });
});

describe("sourceTypes", () => {
  it("dedupes types and lists file names in the title", () => {
    const types = sourceTypes([{ filename: "x-face.tif" }, { filename: "x-back.tif" }, { filename: "y.pdf" }]);
    expect(types.map((type) => type.key)).toEqual(["tiff", "pdf"]);
    expect(types[0].title).toBe("Исходник TIFF: x-face.tif, x-back.tif");
  });
});
