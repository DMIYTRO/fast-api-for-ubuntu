import { describe, expect, it } from "vitest";
import { autoFetchLabel } from "./orderFetch.js";

describe("autoFetchLabel blocker reasons", () => {
  it("explains why the timer stands at zero", () => {
    const blocked = (blocker, pending_files = null) => autoFetchLabel({ enabled: true, state: "blocked", blocker, pending_files });
    expect(blocked("run")).toBe("0:00 · ждёт: проверка не закрыта");
    expect(blocked("files", 1)).toBe("0:00 · ждёт: в папке 1 файл");
    expect(blocked("files", 3)).toBe("0:00 · ждёт: в папке 3 файла");
    expect(blocked("manual_fetch")).toBe("0:00 · ждёт: идёт получение");
    expect(autoFetchLabel({ enabled: true, state: "waiting_interval" }, 61)).toBe("1:01");
  });
});
