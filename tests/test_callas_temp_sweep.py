import asyncio
import os

from services.callas.temp_sweep import (
    ORPHAN_AFTER_SECONDS,
    run_orphan_snapshot_sweep,
    sweep_orphan_callas_snapshots,
)

NOW = 1_000_000.0
OLD = NOW - ORPHAN_AFTER_SECONDS - 100


def _make(root, name, mtime, file_mtime=None):
    d = root / name
    d.mkdir()
    f = d / "combined.pdf"
    f.write_bytes(b"x" * 10)
    os.utime(f, (file_mtime or mtime, file_mtime or mtime))
    os.utime(d, (mtime, mtime))
    return d


def test_removes_old_dir(tmp_path):
    d = _make(tmp_path, "callas-an-abc", OLD)
    c = _make(tmp_path, "callas-cmyk-abc", OLD)
    assert sorted(sweep_orphan_callas_snapshots(tmp_path, now=NOW)) == sorted([d, c])
    assert not d.exists() and not c.exists()


def test_keeps_fresh_dir(tmp_path):
    d = _make(tmp_path, "callas-an-abc", NOW - 10)
    assert sweep_orphan_callas_snapshots(tmp_path, now=NOW) == []
    assert d.exists()


def test_keeps_old_dir_with_recent_file(tmp_path):
    d = _make(tmp_path, "callas-an-abc", OLD, file_mtime=NOW - 5)
    assert sweep_orphan_callas_snapshots(tmp_path, now=NOW) == []
    assert d.exists()


def test_keeps_non_matching_names(tmp_path):
    names = ["callas-render-x", "pytest-of-x", ".callas-an-x"]
    dirs = [_make(tmp_path, n, OLD) for n in names]
    assert sweep_orphan_callas_snapshots(tmp_path, now=NOW) == []
    assert all(d.exists() for d in dirs)


def test_keeps_symlink_and_target(tmp_path):
    target = _make(tmp_path, "target-dir", OLD)
    link = tmp_path / "callas-an-x"
    link.symlink_to(target)
    assert sweep_orphan_callas_snapshots(tmp_path, now=NOW) == []
    assert link.is_symlink() and target.exists()


def test_keeps_other_uid(tmp_path):
    d = _make(tmp_path, "callas-an-abc", OLD)
    assert sweep_orphan_callas_snapshots(tmp_path, now=NOW, uid=os.getuid() + 1) == []
    assert d.exists()


def test_missing_root(tmp_path):
    assert sweep_orphan_callas_snapshots(tmp_path / "nope", now=NOW) == []


def test_async_loop_runs_and_stops(tmp_path):
    d = _make(tmp_path, "callas-an-abc", 1.0)

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(
            run_orphan_snapshot_sweep(stop, interval=0.01, root=tmp_path)
        )
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(go())
    assert not d.exists()
