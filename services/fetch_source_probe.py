"""Доступность сетевых папок «Получить заказ» без зависания.

Вызов файловой системы на «мёртвом» монтировании CIFS (сервер выключен: EHOSTDOWN,
«No route to host») может висеть сколько угодно, поэтому проверка (``os.stat`` корня и
первая запись ``os.scandir``) идёт в отдельном daemon-потоке, а вызывающий ждёт её не
дольше ``timeout`` секунд. Поток, который так и не вернулся, не копится: на путь — одна
проверка в работе; если прошлая всё ещё висит дольше таймаута, путь сразу считается
недоступным («нет ответа от сервера»), новая не запускается.

``check`` ждёт результат (для задачи получения и CLI), ``snapshot`` никогда не ждёт:
отдаёт кэш (``cache_seconds``) и при устаревании запускает обновление в фоне — им
пользуются опрос UI и таймер, чтобы не блокировать ни event loop, ни поток запроса.
UNC-путь (``\\\\10.20.2.20\\a``) берётся из ``/proc/mounts`` (или ``/etc/fstab``) — это
чтение procfs, на сетевую папку оно не ходит.
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
import threading
import time
from typing import Callable, Iterable

logger = logging.getLogger("image_magic.order_fetch.probe")

DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_CACHE_SECONDS = 5.0

UNAVAILABLE_ERRNOS = {
    errno.EHOSTDOWN: "сервер выключен или не в сети",
    errno.EHOSTUNREACH: "нет маршрута до сервера",
    errno.ENETUNREACH: "сеть недоступна",
    errno.ETIMEDOUT: "сервер не ответил вовремя",
    errno.EIO: "ошибка ввода-вывода сетевой папки",
    errno.ENOTCONN: "соединение с сервером потеряно",
    errno.ESTALE: "монтирование устарело",
    errno.ENOENT: "папка не найдена",
    errno.ENOTDIR: "это не папка",
    errno.EACCES: "нет доступа",
    errno.EPERM: "нет доступа",
}
NO_RESPONSE_REASON = "нет ответа от сервера"
CHECKING_REASON = "проверяется"


@dataclass(frozen=True)
class ProbeTarget:
    path: Path
    kind: str = "source"  # "source" | "destination"
    label: str = ""


@dataclass(frozen=True)
class ProbeResult:
    path: str
    kind: str
    available: bool | None  # None — ещё не проверено
    reason: str = ""
    code: str = ""  # "" | "timeout" | "stuck" | errno-имя | "checking"
    unc: str = ""
    checked_at: float | None = None
    label: str = ""

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "kind": self.kind,
            "label": self.label,
            "unc": self.unc or None,
            "available": self.available,
            "reason": self.reason,
            "code": self.code,
            "checked_at": self.checked_at,
        }


def default_check(path: Path) -> None:
    """stat корня + первая запись листинга; исключение — недоступно."""
    os.stat(path)
    with os.scandir(path) as entries:
        next(entries, None)


def _unescape_mount(value: str) -> str:
    return value.replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def unc_for(path: Path, mounts_text: str | None = None, fstab_text: str | None = None) -> str:
    """``\\\\host\\share\\rest`` для пути на CIFS-монтировании, иначе ``""``."""
    texts = [mounts_text if mounts_text is not None else _read_text("/proc/mounts"),
             fstab_text if fstab_text is not None else _read_text("/etc/fstab")]
    target = os.path.abspath(str(path))
    for text in texts:
        best: tuple[str, str] | None = None
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 3 or line.lstrip().startswith("#"):
                continue
            device, mountpoint, fstype = _unescape_mount(parts[0]), _unescape_mount(parts[1]), parts[2]
            if fstype not in {"cifs", "smb3", "smbfs"} or not device.startswith("//"):
                continue
            mountpoint = os.path.abspath(mountpoint)
            if target != mountpoint and not target.startswith(mountpoint.rstrip("/") + "/"):
                continue
            if best is None or len(mountpoint) > len(best[1]):
                best = (device, mountpoint)
        if best is not None:
            device, mountpoint = best
            rest = os.path.relpath(target, mountpoint)
            unc = "\\\\" + device.lstrip("/").replace("/", "\\")
            if rest != ".":
                unc += "\\" + rest.replace("/", "\\")
            return unc
    return ""


def unavailable_message(result: ProbeResult | dict) -> str:
    """Текст для оператора: «Сетевая папка \\\\10.20.2.20\\a (/mnt/work20) недоступна: …»."""
    data = result.as_dict() if isinstance(result, ProbeResult) else result
    path = data.get("path") or ""
    unc = data.get("unc") or ""
    where = f"{unc} ({path})" if unc else path
    reason = data.get("reason") or NO_RESPONSE_REASON
    if data.get("kind") == "destination":
        return (
            f"Папка назначения {where} недоступна: {reason}. "
            "Проверьте рабочую папку и её монтирование; заказы не получены."
        )
    return (
        f"Сетевая папка {where} недоступна: {reason}. "
        "Проверьте, что сервер включён и в сети; заказы не получены."
    )


class _Probe:
    def __init__(self, started: float) -> None:
        self.started = started
        self.done = threading.Event()
        self.error: BaseException | None = None


class SourceProbe:
    """Проверка доступности путей с жёстким таймаутом; потокобезопасна."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        cache_seconds: float = DEFAULT_CACHE_SECONDS,
        check: Callable[[Path], None] = default_check,
        unc_resolver: Callable[[Path], str] = unc_for,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.timeout = max(0.01, float(timeout))
        self.cache_seconds = max(0.0, float(cache_seconds))
        self._check = check
        self._unc = unc_resolver
        self._clock = clock
        self._wall = wall_clock
        self._lock = threading.Lock()
        self._inflight: dict[str, _Probe] = {}
        self._cache: dict[str, tuple[float, ProbeResult]] = {}
        self._unc_cache: dict[str, str] = {}

    # ---------------------------------------------------------------- internals

    def _unc_of(self, path: Path) -> str:
        key = str(path)
        if key not in self._unc_cache:
            try:
                self._unc_cache[key] = self._unc(path) or ""
            except Exception:  # noqa: BLE001 — UNC только для текста
                self._unc_cache[key] = ""
        return self._unc_cache[key]

    def _launch_locked(self, path: Path) -> tuple[_Probe, bool]:
        """(проверка, новая ли). Висящая дольше таймаута не перезапускается."""
        key = str(path)
        probe = self._inflight.get(key)
        if probe is not None:
            return probe, False
        probe = _Probe(self._clock())
        self._inflight[key] = probe

        def work() -> None:
            try:
                self._check(path)
            except BaseException as exc:  # noqa: BLE001
                probe.error = exc
            finally:
                with self._lock:
                    if self._inflight.get(key) is probe:
                        del self._inflight[key]
                    self._cache[key] = (self._clock(), self._result_from(path, probe, finished=True))
                probe.done.set()

        threading.Thread(target=work, name=f"fetch-probe-{path.name or 'root'}", daemon=True).start()
        return probe, True

    def _result_from(self, path: Path, probe: _Probe, *, finished: bool, target: ProbeTarget | None = None) -> ProbeResult:
        kind = target.kind if target else "source"
        label = target.label if target else ""
        base = dict(path=str(path), kind=kind, label=label, unc=self._unc_of(path), checked_at=self._wall())
        if not finished:
            stuck = self._clock() - probe.started >= self.timeout
            return ProbeResult(available=False, reason=NO_RESPONSE_REASON, code="stuck" if stuck else "timeout", **base)
        exc = probe.error
        if exc is None:
            return ProbeResult(available=True, **base)
        if isinstance(exc, OSError):
            reason = UNAVAILABLE_ERRNOS.get(exc.errno) or (exc.strerror or str(exc))
            code = errno.errorcode.get(exc.errno or 0, "oserror")
            return ProbeResult(available=False, reason=reason, code=code, **base)
        return ProbeResult(available=False, reason=str(exc) or type(exc).__name__, code="error", **base)

    @staticmethod
    def _retarget(result: ProbeResult, target: ProbeTarget) -> ProbeResult:
        return ProbeResult(
            path=result.path, kind=target.kind, label=target.label, available=result.available,
            reason=result.reason, code=result.code, unc=result.unc, checked_at=result.checked_at,
        )

    # ------------------------------------------------------------------- public

    def check(self, targets: Iterable[ProbeTarget]) -> list[ProbeResult]:
        """Проверить все пути параллельно; ждёт не дольше ``timeout`` в сумме."""
        targets = list(targets)
        with self._lock:
            launched = []
            for target in targets:
                probe, new = self._launch_locked(Path(target.path))
                launched.append((target, probe, new))
        deadline = self._clock() + self.timeout
        results = []
        for target, probe, new in launched:
            path = Path(target.path)
            if not probe.done.is_set():
                # Висящая с прошлого раза проверка дольше таймаута — ответ сразу, без ожидания.
                hung = (self._clock() - probe.started) >= self.timeout
                if not hung:
                    probe.done.wait(max(0.0, min(deadline, probe.started + self.timeout) - self._clock()))
            finished = probe.done.is_set()
            result = self._result_from(path, probe, finished=finished, target=target)
            if not finished:
                with self._lock:
                    self._cache[str(path)] = (self._clock(), result)
                logger.warning(
                    "order_fetch.probe_timeout path=%s code=%s timeout=%.1fs", path, result.code, self.timeout
                )
            results.append(result)
        return results

    def snapshot(self, targets: Iterable[ProbeTarget]) -> list[ProbeResult]:
        """Без ожидания: кэш, а устаревший — обновляется в фоне."""
        results = []
        for target in targets:
            path = Path(target.path)
            key = str(path)
            with self._lock:
                cached = self._cache.get(key)
                fresh = cached is not None and self._clock() - cached[0] < self.cache_seconds
                probe = self._inflight.get(key)
                if not fresh and probe is None:
                    probe, _ = self._launch_locked(path)
            if probe is not None and not probe.done.is_set() and self._clock() - probe.started >= self.timeout:
                result = self._result_from(path, probe, finished=False, target=target)
            elif cached is not None:
                result = self._retarget(cached[1], target)
            else:
                result = ProbeResult(
                    path=key, kind=target.kind, label=target.label, available=None,
                    reason=CHECKING_REASON, code="checking", unc=self._unc_of(path),
                )
            results.append(result)
        return results
