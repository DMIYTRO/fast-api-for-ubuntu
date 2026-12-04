import asyncio
import os
from pathlib import Path
import time

import pytest

from services.storage_cleanup import cleanup_root, run_storage_cleanup


DAY = 86400


def _make(path: Path, age_days: float, now: float, content: bytes = b"x" * 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    ts = now - age_days * DAY
    os.utime(path, (ts, ts))
    return path


def _age_dir(path: Path, age_days: float, now: float) -> None:
    ts = now - age_days * DAY
    os.utime(path, (ts, ts))


def _future_now(days: float) -> float:
    # ctime нельзя выставить назад, поэтому «сейчас» сдвигаем вперёд.
    return time.time() + days * DAY


def test_deletes_only_old_files_in_managed_dirs(tmp_path):
    now = time.time()
    root = tmp_path / "input"
    old_processed = _make(root / "Processed" / "a.pdf", 20, now)
    old_pdf = _make(root / "PDF" / "Checked" / "b.pdf", 20, now)
    old_preview = _make(root / "Previews" / "Return" / "c.png", 20, now)
    pending_source = _make(root / "d.pdf", 20, now)  # необработанный исходник
    corel = _make(root / "CorelDRAW" / "e.pdf", 20, now)
    other = _make(root / "test_sh" / "f.tif", 20, now)

    later = _future_now(15)
    stats = cleanup_root(root, retention_days=14, now=later)

    for path in (old_processed, old_pdf, old_preview):
        assert not path.exists()
    for path in (pending_source, corel, other):
        assert path.exists()
    assert stats.files_deleted == 3
    assert stats.bytes_freed == 30
    # корни служебных папок остаются
    assert (root / "Processed").is_dir() and (root / "PDF").is_dir()


def test_recent_file_is_kept(tmp_path):
    root = tmp_path / "input"
    now = time.time()
    fresh = _make(root / "Troubles" / "123" / "a.jpg", 0, now)
    stats = cleanup_root(root, retention_days=14, now=_future_now(5))
    assert fresh.exists()
    assert stats.files_deleted == 0
    assert stats.files_kept == 1


def test_moved_file_with_old_mtime_is_kept(tmp_path):
    """Перенос сохраняет mtime клиента; свежий ctime защищает файл."""
    root = tmp_path / "input"
    now = time.time()
    moved = _make(root / "Processed" / "old_client_file.pdf", 60, now)  # mtime 60 дней
    stats = cleanup_root(root, retention_days=14, now=now)  # ctime — сейчас
    assert moved.exists()
    assert stats.files_deleted == 0


def test_empty_order_dirs_removed_but_fresh_dir_kept(tmp_path):
    root = tmp_path / "input"
    now = time.time()
    _make(root / "Troubles" / "111" / "a.jpg", 0, now)
    _make(root / "Troubles" / "222" / "b.jpg", 0, now)
    _make(root / "Troubles" / "222" / "keep.jpg", 0, now)
    later = _future_now(15)
    # 222 получил свежий файл «позже» — его возраст относительно later мал
    os.utime(root / "Troubles" / "222" / "keep.jpg", (later, later))
    stats = cleanup_root(root, retention_days=14, now=later, empty_dir_grace_seconds=0)
    assert not (root / "Troubles" / "111").exists()
    assert (root / "Troubles" / "222" / "keep.jpg").exists()
    assert not (root / "Troubles" / "222" / "b.jpg").exists()
    assert stats.dirs_deleted == 1


def test_dry_run_deletes_nothing(tmp_path):
    root = tmp_path / "input"
    now = time.time()
    old = _make(root / "Cancelled" / "1" / "a.pdf", 20, now)
    stats = cleanup_root(root, retention_days=14, now=_future_now(15), dry_run=True,
                         empty_dir_grace_seconds=0)
    assert old.exists()
    assert stats.files_deleted == 1
    assert stats.dirs_deleted == 1


def test_symlinks_are_not_followed(tmp_path):
    root = tmp_path / "input"
    now = time.time()
    outside = _make(tmp_path / "outside" / "precious.pdf", 20, now)
    (root / "PDF").mkdir(parents=True)
    (root / "PDF" / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    (root / "Previews").symlink_to(tmp_path / "outside", target_is_directory=True)
    cleanup_root(root, retention_days=14, now=_future_now(15))
    assert outside.exists()
    assert (root / "PDF" / "link").is_symlink()


def test_rejects_non_positive_retention(tmp_path):
    with pytest.raises(ValueError):
        cleanup_root(tmp_path, retention_days=0)


def test_background_task_runs_and_stops(tmp_path):
    root = tmp_path / "input"
    (root / "PDF").mkdir(parents=True)
    results = []

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(
            run_storage_cleanup(lambda: [root], stop, initial_delay=0.01, interval=60,
                                on_result=results.append)
        )
        for _ in range(200):
            if results:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())
    assert len(results) == 1
    assert results[0].root == str(root.resolve())


def test_structural_folders_survive_even_when_empty(tmp_path):
    root = tmp_path / "input"
    now = time.time()
    _make(root / "PDF" / "Print" / "a.pdf", 20, now)
    _make(root / "Previews" / "Final" / "1:26000001" / "r0001" / "f.png", 20, now)
    _make(root / "output_report" / "pitstop" / "abc" / "r.json", 20, now)
    stats = cleanup_root(root, retention_days=14, now=_future_now(15), empty_dir_grace_seconds=0)
    assert stats.files_deleted == 3
    # горячая папка печати и структурные папки остаются
    assert (root / "PDF" / "Print").is_dir()
    assert (root / "Previews" / "Final").is_dir()
    assert (root / "output_report" / "pitstop").is_dir()
    # папки заказов внутри удалены
    assert not (root / "Previews" / "Final" / "1:26000001").exists()
    assert not (root / "output_report" / "pitstop" / "abc").exists()
