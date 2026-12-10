"""Тесты scripts/tmp_guard.py: только tmp_path, всё внешнее подставляется параметрами."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("tmp_guard", Path(__file__).resolve().parents[1] / "scripts" / "tmp_guard.py")
tg = importlib.util.module_from_spec(_spec)
sys.modules["tmp_guard"] = tg
_spec.loader.exec_module(tg)

NOW = 1_800_000_000.0
UID = os.getuid()
MIB = 1024 * 1024


def usage(percent: float, source: str = "quota") -> tg.Usage:
    return tg.Usage(int(percent * MIB), 100 * MIB, source)


def make_dir(path: Path, age: float, size: int = 100) -> Path:
    path.mkdir(parents=True)
    f = path / "data.bin"
    f.write_bytes(b"x" * size)
    for p in (f, path):
        os.utime(p, (NOW - age, NOW - age))
    return path


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "tmp"
    root.mkdir()
    backup = tmp_path / "backup"
    backup.mkdir()

    def cfg(percent=10.0, **kw):
        base = dict(root=str(root), backup_root=str(backup), uid=UID, user="ubuntu", now=NOW,
                    open_paths=set(), service_start=None, pytest_running=False, proc_text="",
                    quota_reader=lambda r, u: usage(percent), skip_git=True)
        base.update(kw)
        return tg.Config(**base)

    return root, backup, cfg


def test_callas_removed_by_age(env):
    root, _, cfg = env
    d = make_dir(root / "callas-an-old", 3600)
    assert tg.run(cfg()) == 0
    assert not d.exists()


def test_callas_removed_before_service_start(env):
    root, _, cfg = env
    d = make_dir(root / "callas-cmyk-x", 900)
    assert tg.run(cfg(service_start=NOW - 10)) == 0
    assert not d.exists()


def test_callas_before_service_start_but_fresh_kept(env):
    # Свежий снимок параллельного pytest/CLI: создан до старта сервиса, но моложе 10 мин.
    root, _, cfg = env
    d = make_dir(root / "callas-an-cli", 60)
    tg.run(cfg(service_start=NOW - 10))
    assert d.exists()


def test_fresh_callas_kept(env):
    root, _, cfg = env
    d = make_dir(root / "callas-an-new", 60)
    tg.run(cfg(service_start=NOW - 600))
    assert d.exists()


def test_in_use_kept(env):
    root, _, cfg = env
    d = make_dir(root / "callas-an-busy", 7200)
    tg.run(cfg(open_paths={str(d / "data.bin")}))
    assert d.exists()


def test_symlink_other_owner_nonmatching_mount_kept(env, tmp_path):
    root, _, cfg = env
    target = make_dir(tmp_path / "elsewhere", 7200)
    (root / "callas-an-link").symlink_to(target)
    other = make_dir(root / "callas-an-other", 7200)
    plain = make_dir(root / "something-else", 7200)
    mnt = make_dir(root / ".mount_abc", 7200)
    orca = make_dir(root / "orca-1", 7200)
    tg.run(cfg(uid=UID + 12345))  # никто не принадлежит этому uid
    assert target.exists() and other.exists()
    tg.run(cfg())
    assert target.exists() and plain.exists() and mnt.exists() and orca.exists()
    assert (root / "callas-an-link").is_symlink()


def test_pytest_dir_rules(env):
    root, _, cfg = env
    d = make_dir(root / "pytest-of-ubuntu" / "pytest-1", 2 * 86400)
    os.utime(root / "pytest-of-ubuntu", (NOW - 2 * 86400,) * 2)
    young = make_dir(root / "image-magic-tests-new", 3600)
    tg.run(cfg(pytest_running=True))
    assert d.exists()
    tg.run(cfg())
    assert not (root / "pytest-of-ubuntu").exists()
    assert young.exists()


def test_session_backed_up_then_deleted_at_high_usage(env):
    root, backup, cfg = env
    s = make_dir(root / f"claude-{UID}" / "proj" / "sess-aaaa-1111", 5 * 86400, 500)
    t = make_dir(root / "tmp.AbCdEf", 5 * 86400, 50)
    tg.run(cfg(75.0))
    assert not s.exists() and not t.exists()
    days = list(backup.iterdir())
    assert len(days) == 1
    assert (days[0] / f"claude-{UID}" / "proj" / "sess-aaaa-1111" / "data.bin").stat().st_size == 500
    assert (days[0] / "tmp.AbCdEf" / "data.bin").exists()


def test_session_kept_below_soft_and_when_active(env):
    root, _, cfg = env
    s = make_dir(root / f"claude-{UID}" / "proj" / "sess-bbbb-2222", 5 * 86400)
    tg.run(cfg(50.0))
    assert s.exists()
    tg.run(cfg(75.0, proc_text="claude --session-id sess-bbbb-2222"))
    assert s.exists()
    tg.run(cfg(75.0, open_paths={str(s)}))
    assert s.exists()
    fresh = make_dir(root / "tmp.fresh", 3600)
    tg.run(cfg(75.0))
    assert fresh.exists()


def test_backup_failure_keeps_source(env, tmp_path):
    root, _, cfg = env
    blocker = tmp_path / "file"
    blocker.write_text("x")
    s = make_dir(root / "tmp.old", 5 * 86400)
    tg.run(cfg(75.0, backup_root=str(blocker / "sub")))
    assert s.exists()


def test_symlink_recorded_when_cifs_rejects_symlinks(env, monkeypatch):
    root, backup, cfg = env
    s = make_dir(root / "tmp.links", 5 * 86400)
    (s / "ln").symlink_to("data.bin")
    (s / "dirln").symlink_to(".")

    def boom(*a, **k):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(os, "symlink", boom)
    tg.run(cfg(75.0))
    assert not s.exists()
    day = next(backup.iterdir())
    lines = (day / "symlinks.txt").read_text().splitlines()
    assert any(l.endswith("/ln -> data.bin") for l in lines)
    assert any(l.endswith("/dirln -> .") for l in lines)
    assert not (day / "tmp.links" / "ln").exists()


def test_dry_run_changes_nothing(env, caplog):
    root, backup, cfg = env
    a = make_dir(root / "callas-an-old", 7200)
    b = make_dir(root / "tmp.old", 5 * 86400)
    tg.logger.propagate = True
    with caplog.at_level("INFO", logger="tmp_guard"):
        tg.run(cfg(75.0, dry_run=True))
    assert a.exists() and b.exists() and not any(backup.iterdir())
    text = caplog.text
    assert "tmp_guard.would_remove" in text and "tmp_guard.would_backup" in text


def test_exit_code_2_when_still_critical(env):
    root, _, cfg = env
    make_dir(root / "big", 10, 1000)
    assert tg.run(cfg(95.0)) == 2
    assert tg.run(cfg(85.0)) == 0


def test_quota_falls_back_to_statvfs(tmp_path, monkeypatch):
    monkeypatch.setattr(tg.ctypes, "CDLL", lambda *a, **k: (_ for _ in ()).throw(OSError("no libc")))
    u = tg.read_usage(str(tmp_path), UID)
    assert u.source == "statvfs" and u.limit > 0


def test_collect_open_paths_sees_own_cwd_and_fd(tmp_path):
    f = open(tmp_path / "held", "w")
    try:
        assert str(tmp_path / "held") in tg.collect_open_paths()
    finally:
        f.close()
