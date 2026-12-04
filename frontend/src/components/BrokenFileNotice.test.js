import { afterEach, describe, expect, it } from "vitest";
import { createApp } from "vue";
import BrokenFileNotice from "./BrokenFileNotice.vue";

const mounted = [];
function mount(order) {
  const host = document.createElement("div");
  document.body.append(host);
  const app = createApp(BrokenFileNotice, { order });
  app.mount(host);
  mounted.push(() => { app.unmount(); host.remove(); });
  return host;
}
afterEach(() => mounted.splice(0).forEach((unmount) => unmount()));

describe("BrokenFileNotice", () => {
  it("renders nothing without broken_files", () => {
    expect(mount({ id: "1" }).querySelector("[data-testid=broken-file-notice]")).toBeNull();
    expect(mount({ id: "1", broken_files: null }).querySelector("[data-testid=broken-file-notice]")).toBeNull();
  });

  it("shows file names, the Troubles folder and the return hint", () => {
    const host = mount({
      id: "26328948",
      broken_files: { files: [{ name: "a-face.tif", reason: "truncated" }], moved_to: "Troubles/26328948", moved: true, move_error: null },
    });
    const notice = host.querySelector("[data-testid=broken-file-notice]");
    expect(notice.getAttribute("role")).toBe("alert");
    expect(notice.textContent).toContain("Битый файл — заказ не открывается");
    expect(notice.textContent).toContain("a-face.tif");
    expect(host.querySelector("[data-testid=broken-file-moved]").textContent).toContain("Файлы перенесены в Troubles/26328948");
    expect(notice.textContent).toContain("Превью и PDF не построены. Верните заказ клиенту — причина «Битий файл…» уже отмечена.");
    expect(host.querySelector("[data-testid=broken-file-move-error]")).toBeNull();
  });

  it("shows the move error when the files were not moved", () => {
    const host = mount({
      broken_files: { files: [{ name: "b.tif", reason: "x" }], moved_to: "Troubles/1", moved: false, move_error: "Permission denied" },
    });
    expect(host.querySelector("[data-testid=broken-file-move-error]").textContent).toContain("Файлы не удалось перенести: Permission denied");
    expect(host.querySelector("[data-testid=broken-file-moved]")).toBeNull();
  });
});
