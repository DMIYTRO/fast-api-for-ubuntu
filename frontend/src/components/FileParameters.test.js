import { afterEach, expect, it } from "vitest";
import { createApp } from "vue";
import FileParameters from "./FileParameters.vue";
let app;
let host;
afterEach(() => { app?.unmount(); host?.remove(); });
const mount = (file) => {
  host = document.createElement("div"); document.body.append(host);
  app = createApp(FileParameters, { file }); app.mount(host);
};
it("shows the original DPI of a downsampled raster", () => {
  mount({ filename: "a.tif", dpi_x: 1200, dpi_y: 1200, downsampled_from_dpi: 1200 });
  expect(host.textContent).toContain("Уменьшено с");
  expect(host.textContent).toContain("1200.0 DPI");
});
it("hides the downsample row for ordinary files", () => {
  mount({ filename: "a.tif", dpi_x: 300, dpi_y: 300, downsampled_from_dpi: null });
  expect(host.textContent).not.toContain("Уменьшено с");
});
it("shows the size at the assumed DPI for a file without resolution", () => {
  mount({
    filename: "a.jpeg", resolution_specified: false, width_px: 1254, height_px: 1254,
    actual_width_mm: null, actual_height_mm: null, dpi_x: null, dpi_y: null,
    assumed_dpi: 200, assumed_size_mm: [159.3, 159.3],
  });
  expect(host.textContent).toContain("≈159.3 × 159.3 мм (1254 × 1254 px при 200 DPI)");
  expect(host.textContent).toContain("не указано в файле");
  expect(host.textContent).not.toContain("442");
  expect(host.textContent).not.toContain("NaN");
});
it("falls back to pixels for a stored file without an assumed size", () => {
  mount({ filename: "a.jpeg", resolution_specified: false, width_px: 1254, height_px: 1254 });
  expect(host.textContent).toContain("1254 × 1254 px");
  expect(host.textContent).not.toContain("NaN");
});
it("keeps the millimetres of an ordinary raster", () => {
  mount({ filename: "a.jpg", actual_width_mm: 154, actual_height_mm: 154, dpi_x: 300, dpi_y: 300 });
  expect(host.textContent).toContain("154.0 × 154.0 мм");
});
it("shows «битый файл» instead of size and DPI for a broken file", () => {
  mount({ filename: "a.tif", broken: true, broken_reason: "truncated", actual_width_mm: null, actual_height_mm: null });
  expect(host.textContent.match(/битый файл/g)).toHaveLength(2);
});
