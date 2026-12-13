"""Недоступная сетевая папка «Получить заказ»: быстрый явный отказ вместо зависания."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import threading
import time

import pytest

from services import order_fetch
from services.auto_fetch import AutoFetchService, BLOCKER_SOURCE
from services.fetch_source_probe import ProbeTarget, SourceProbe, unavailable_message, unc_for
from services.order_fetch import (
    STATE_SOURCE_UNAVAILABLE,
    FetchConfig,
    FetchProgress,
    FetchRoute,
    OrderFetchService,
    probe_targets,
    run_fetch,
    scan_fetch,
)

MOUNTS = "systemd-1 /mnt/work20 autofs rw 0 0\n//10.20.2.20/a /mnt/work20 cifs rw,soft 0 0\n"
OLD = time.time() - 3600


def _unc(path: Path) -> str:
    return unc_for(path, mounts_text=MOUNTS, fstab_text="")


def test_unc_from_mounts_and_fstab():
    assert _unc(Path("/mnt/work20")) == "\\\\10.20.2.20\\a"
    assert _unc(Path("/mnt/work20/WORK/x")) == "\\\\10.20.2.20\\a\\WORK\\x"
    assert _unc(Path("/srv/other")) == ""
    fstab = "# c\n//10.20.2.20/a /mnt/work20 cifs soft,x-systemd.automount 0 0\n"
    assert unc_for(Path("/mnt/work20"), mounts_text="", fstab_text=fstab) == "\\\\10.20.2.20\\a"


def test_ehostdown_is_unavailable_with_reason():
    def check(path):
        raise OSError(errno.EHOSTDOWN, "Host is down")

    probe = SourceProbe(timeout=1, check=check, unc_resolver=_unc)
    [result] = probe.check([ProbeTarget(Path("/mnt/work20"))])
    assert result.available is False
    assert result.code == "EHOSTDOWN"
    message = unavailable_message(result)
    assert message.startswith("Сетевая папка \\\\10.20.2.20\\a (/mnt/work20) недоступна: сервер выключен")
    assert "заказы не получены" in message


def test_blocking_check_times_out_and_is_not_restacked():
    release = threading.Event()
    calls = []

    def check(path):
        calls.append(path)
        release.wait()  # «мёртвый» CIFS

    probe = SourceProbe(timeout=0.2, check=check, unc_resolver=_unc)
    target = ProbeTarget(Path("/mnt/work20"))
    started = time.monotonic()
    [result] = probe.check([target])
    assert time.monotonic() - started < 1.0
    assert result.available is False and result.reason == "нет ответа от сервера"
    # Повтор, пока прошлая проверка висит: ответ сразу, новый поток не запускается.
    started = time.monotonic()
    [again] = probe.check([target])
    assert time.monotonic() - started < 0.1
    assert again.available is False and again.code == "stuck"
    assert len(calls) == 1
    snap = probe.snapshot([target])[0]
    assert snap.available is False
    release.set()
    time.sleep(0.05)
    probe.cache_seconds = 0
    probe.snapshot([target])  # фоновое обновление
    time.sleep(0.1)
    assert probe.check([target])[0].available is True


def test_snapshot_never_waits():
    release = threading.Event()
    probe = SourceProbe(timeout=5, check=lambda path: release.wait(), unc_resolver=_unc)
    started = time.monotonic()
    [result] = probe.snapshot([ProbeTarget(Path("/mnt/work20"))])
    assert time.monotonic() - started < 0.1
    assert result.available is None and result.code == "checking"
    release.set()


def _config(tmp_path: Path, probe, **extra) -> FetchConfig:
    src = tmp_path / "work20" / "WORK" / "digital" / "ORDER" / "Auto"
    src.mkdir(parents=True)
    f = src / "1_a(1-2)_face.pdf"
    f.write_bytes(b"x" * 100)
    os.utime(f, (OLD, OLD))
    dst = tmp_path / "input"
    dst.mkdir()
    values = dict(
        routes=(FetchRoute((src,), dst, "Auto"),),
        workers=1,
        require_mount_root=tmp_path / "work20",
        log_path=tmp_path / "logs" / "order-fetch.log",
        stable_seconds=0.0,
        probe=probe,
    )
    values.update(extra)
    return FetchConfig(**values)


def test_probe_targets_are_mount_root_and_outer_destination(tmp_path):
    config = _config(tmp_path, None)
    config = order_fetch.replace(
        config, routes=config.routes + (FetchRoute((tmp_path / "work20" / "x",), tmp_path / "input" / "CorelDRAW", "CorelDRAW"),)
    )
    targets = probe_targets(config)
    assert [(str(t.path), t.kind) for t in targets] == [
        (str(tmp_path / "work20"), "source"),
        (str(tmp_path / "input"), "destination"),
    ]


@pytest.mark.parametrize("mode", ["error", "hang"])
def test_job_ends_fast_when_source_unavailable(tmp_path, mode):
    release = threading.Event()
    root = tmp_path / "work20"

    def check(path):
        if Path(path) == root:
            if mode == "hang":
                release.wait()
            raise OSError(errno.EHOSTDOWN, "Host is down")

    probe = SourceProbe(timeout=0.3, check=check, unc_resolver=lambda p: "")
    config = _config(tmp_path, probe)
    progress = FetchProgress("job1")
    started = time.monotonic()
    result = run_fetch(config, progress)
    assert time.monotonic() - started < 2.0
    snap = progress.snapshot()
    assert snap["state"] == STATE_SOURCE_UNAVAILABLE
    assert "недоступна" in snap["message"] and "заказы не получены" in snap["message"]
    assert not result.moved
    assert result.source_errors and result.source_errors[0]["code"] == STATE_SOURCE_UNAVAILABLE
    assert (config.routes[0].sources[0] / "1_a(1-2)_face.pdf").exists()
    log = (tmp_path / "logs" / "order-fetch.log").read_text("utf-8")
    assert "SKIP_SOURCE_UNAVAILABLE" in log
    release.set()


def test_reachable_route_still_processed(tmp_path):
    other = tmp_path / "other" / "Auto"
    other.mkdir(parents=True)
    (other / "2_b(1-1)_face.pdf").write_bytes(b"y" * 10)
    os.utime(other / "2_b(1-1)_face.pdf", (OLD, OLD))
    root = tmp_path / "work20"

    def check(path):
        if Path(path) == root:
            raise OSError(errno.EHOSTUNREACH, "No route to host")

    probe = SourceProbe(timeout=1, check=check, unc_resolver=lambda p: "")
    config = _config(tmp_path, probe)
    config = order_fetch.replace(
        config, routes=config.routes + (FetchRoute((other,), tmp_path / "input", "Other"),)
    )
    progress = FetchProgress("job2")
    result = run_fetch(config, progress)
    assert progress.snapshot()["state"] == "done"
    assert [item.name for item in result.moved] == ["2_b(1-1)_face.pdf"]
    assert any(e["code"] == STATE_SOURCE_UNAVAILABLE for e in result.source_errors)


def test_scan_hanging_mid_job_is_bounded(tmp_path, monkeypatch):
    release = threading.Event()
    real = order_fetch._list_dir

    def stuck(path, retries, cancel):
        release.wait()
        return real(path, retries, cancel)

    monkeypatch.setattr(order_fetch, "_list_dir", stuck)
    config = _config(tmp_path, None, require_mount_root=None)
    started = time.monotonic()
    plan = scan_fetch(config, route_timeout=0.3)
    assert time.monotonic() - started < 2.0
    assert not plan.tasks
    assert plan.source_errors[0]["code"] == "scan_timeout"
    release.set()


def test_service_source_status_is_cached_and_nonblocking(tmp_path):
    release = threading.Event()
    probe = SourceProbe(timeout=5, check=lambda path: release.wait(), unc_resolver=lambda p: "")
    config = _config(tmp_path, probe)
    service = OrderFetchService(lambda: config, probe=probe)
    started = time.monotonic()
    sources = service.source_status()
    assert time.monotonic() - started < 0.2
    assert {item["available"] for item in sources} == {None}
    release.set()


class _Fetch:
    def __init__(self):
        self.starts = 0
        self.snapshot = None

    def start(self):
        self.starts += 1
        self.snapshot = {"job_id": "j", "state": STATE_SOURCE_UNAVAILABLE,
                         "message": "Сетевая папка /mnt/work20 недоступна: нет ответа от сервера.", "result": {}}
        return dict(self.snapshot)

    def status(self):
        return self.snapshot


class _Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_auto_fetch_blocks_on_unavailable_source_and_retries_after_interval():
    sources = [{"path": "/mnt/work20", "kind": "source", "unc": None, "available": False,
                "reason": "нет ответа от сервера"}]
    fetch, clock = _Fetch(), _Clock()
    service = AutoFetchService(
        fetch_service=fetch, submit_check=lambda o: {"id": "r"}, count_files=lambda o: 0,
        run_unsettled=lambda: False, source_status=lambda: sources, interval_seconds=300, clock=clock,
    )
    snap = service.enable({"input_path": "/x"})
    assert fetch.starts == 0
    assert snap["state"] == "blocked" and snap["blocker"] == BLOCKER_SOURCE
    assert "недоступна" in snap["error"]
    assert snap["enabled"] is True
    clock.now += 100
    service.tick()
    assert service.snapshot()["blocker"] == BLOCKER_SOURCE and fetch.starts == 0
    sources[0]["available"] = True
    clock.now += 100
    service.tick()
    assert fetch.starts == 0  # ещё пауза
    clock.now += 101
    service.tick()
    assert fetch.starts == 1
    # Задача сама обнаружила недоступность: исход цикла и блокер с сообщением.
    snap = service.snapshot()
    assert snap["last_cycle"]["outcome"] == STATE_SOURCE_UNAVAILABLE
    assert snap["blocker"] == BLOCKER_SOURCE and snap["state"] == "blocked"
