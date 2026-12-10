#!/usr/bin/env python3
"""Контроль и очистка /tmp пользователя ubuntu (квота tmpfs).

Запускается systemd-таймером каждые 5 минут. Только стандартная библиотека,
не импортирует control_panel и не трогает БД.

Установка (на VM 10.20.2.104, нужен sudo; скрипт ничего не устанавливает сам):

    sudo cp deploy/systemd/tmp-guard.service deploy/systemd/tmp-guard.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now tmp-guard.timer
    systemctl list-timers tmp-guard.timer
    journalctl -u tmp-guard -n 50

Первую неделю юнит запускает скрипт с --dry-run (только лог ``would_*``).
Боевой режим: в /etc/systemd/system/tmp-guard.service убрать ``--dry-run``
из ExecStart, затем ``sudo systemctl daemon-reload``.

Каждый запуск:
1. измеряет квоту uid на /tmp (quotactl, иначе statvfs) и пишет ``tmp_guard.usage``;
2. собирает открытые файлы и cwd всех процессов: занятые записи не трогаются;
3. удаляет без бэкапа осиротевшие ``callas-an-*``/``callas-cmyk-*`` и старые
   ``pytest-of-<user>``/``image-magic-tests-*``;
4. при заполнении >= --soft-percent копирует в бэкап и удаляет старые сессии
   Claude и ``tmp.*``;
5. >= 80 % предупреждение, >= 90 % ошибка с пятью крупнейшими записями;
   код выхода 2, если после очистки всё ещё >= 90 %.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import logging
import os
import pwd
import shutil
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
LOGGER_NAME = "tmp_guard"
logger = logging.getLogger(LOGGER_NAME)

CALLAS_PREFIXES = ("callas-an-", "callas-cmyk-")
CALLAS_MAX_AGE_SECONDS = 30 * 60
# Папка от прошлого процесса сервиса удаляется раньше 30 мин, но не моложе этого порога:
# свежий снимок мог сделать параллельный pytest/CLI того же пользователя (во время задания
# callas файл снимка не открыт, и проверка «в работе» его не видит).
CALLAS_BEFORE_START_MIN_AGE_SECONDS = 10 * 60
TEST_DIR_MAX_AGE_SECONDS = 24 * 3600
SESSION_MAX_AGE_SECONDS = 3 * 24 * 3600
WARN_PERCENT = 80.0
CRITICAL_PERCENT = 90.0
DEFAULT_SOFT_PERCENT = 70.0
MIB = 1024 * 1024


@dataclass(frozen=True)
class Usage:
    """Занятое место, лимит в байтах и источник измерения (quota|statvfs)."""

    used: int
    limit: int
    source: str
    fs_used: int = 0
    fs_limit: int = 0

    @property
    def percent(self) -> float:
        return (self.used / self.limit * 100.0) if self.limit > 0 else 0.0


QuotaReader = Callable[[str, int], Usage]


# --------------------------------------------------------------------- измерение

def read_usage(root: str, uid: int) -> Usage:
    """Квота uid на root через quotactl_fd; при неудаче или нулевом лимите statvfs."""
    st = os.statvfs(root)
    fs_limit = st.f_blocks * st.f_frsize
    fs_used = (st.f_blocks - st.f_bfree) * st.f_frsize
    try:
        fd = os.open(root, os.O_RDONLY)
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            buf = ctypes.create_string_buffer(72)
            cmd = ctypes.c_uint((0x800007 << 8) | 0)  # Q_GETQUOTA, USRQUOTA
            rc = libc.syscall(443, fd, cmd, ctypes.c_int(uid), buf)
            if rc != 0:
                raise OSError(ctypes.get_errno(), "quotactl_fd")
        finally:
            os.close(fd)
        bhard, _bsoft, curspace = struct.unpack_from("QQQ", buf.raw)
        limit = bhard * 1024
        if limit > 0:
            return Usage(curspace, limit, "quota", fs_used, fs_limit)
    except (OSError, AttributeError, ValueError):
        pass
    return Usage(fs_used, fs_limit, "statvfs", fs_used, fs_limit)


def tree_stats(path: str, dev: int | None = None) -> tuple[int, int]:
    """(байты, число обычных файлов) без следования symlink и без смены ФС."""
    total = count = 0
    try:
        top = os.lstat(path)
    except OSError:
        return 0, 0
    dev = top.st_dev if dev is None else dev
    if not os.path.isdir(path) or os.path.islink(path):
        return (top.st_size, 1) if os.path.isfile(path) and not os.path.islink(path) else (0, 0)
    for cur, dirs, files in os.walk(path, followlinks=False):
        keep = []
        for d in dirs:
            p = os.path.join(cur, d)
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or s.st_dev != dev:
                continue
            keep.append(d)
        dirs[:] = keep
        for f in files:
            try:
                s = os.lstat(os.path.join(cur, f))
            except OSError:
                continue
            if os.path.isfile(os.path.join(cur, f)) and not os.path.islink(os.path.join(cur, f)):
                total += s.st_size
                count += 1
    return total, count


def newest_mtime(path: str) -> float:
    """Самое свежее mtime в дереве (включая сам каталог), symlink не разворачиваются."""
    newest = 0.0
    try:
        newest = os.lstat(path).st_mtime
    except OSError:
        return newest
    for cur, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(cur, name)).st_mtime)
            except OSError:
                continue
    return newest


def shallow_mtime(path: str) -> float:
    """max(mtime каталога и файлов непосредственно в нём)."""
    newest = 0.0
    try:
        newest = os.lstat(path).st_mtime
        with os.scandir(path) as it:
            for e in it:
                try:
                    newest = max(newest, e.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    continue
    except OSError:
        pass
    return newest


# ------------------------------------------------------------------ /proc и systemd

def _clean_link(target: str) -> str:
    return target[: -len(" (deleted)")] if target.endswith(" (deleted)") else target


def collect_open_paths(proc_root: str = "/proc") -> set[str]:
    """Все пути, открытые процессами (fd) и их cwd; ошибки доступа игнорируются."""
    found: set[str] = set()
    try:
        pids = [n for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return found
    for pid in pids:
        base = os.path.join(proc_root, pid)
        try:
            found.add(_clean_link(os.readlink(os.path.join(base, "cwd"))))
        except OSError:
            pass
        try:
            fds = os.listdir(os.path.join(base, "fd"))
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(base, "fd", fd))
            except OSError:
                continue
            if target.startswith("/"):
                found.add(_clean_link(target))
    return {p for p in found if p}


def collect_proc_text(proc_root: str = "/proc", skip_pid: int | None = None) -> tuple[str, bool]:
    """(склеенные cmdline+environ процессов, запущен ли pytest). Свой pid пропускается."""
    chunks: list[str] = []
    pytest_found = False
    try:
        pids = [n for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return "", False
    for pid in pids:
        if skip_pid is not None and int(pid) == skip_pid:
            continue
        for name in ("cmdline", "environ"):
            try:
                with open(os.path.join(proc_root, pid, name), "rb") as fh:
                    data = fh.read(1 << 20).replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                continue
            chunks.append(data)
            if name == "cmdline" and "pytest" in data:
                pytest_found = True
    return "\n".join(chunks), pytest_found


def fastapi_start_time(proc_root: str = "/proc") -> float | None:
    """Время старта текущего MainPID fastapi-app (epoch) или None, если неизвестно."""
    try:
        out = subprocess.run(
            ["systemctl", "show", "fastapi-app", "-p", "MainPID", "--value"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        pid = int(out)
        if pid <= 0:
            return None
        with open(os.path.join(proc_root, str(pid), "stat")) as fh:
            raw = fh.read()
        start_ticks = int(raw[raw.rindex(")") + 2:].split()[19])
        btime = None
        with open(os.path.join(proc_root, "stat")) as fh:
            for line in fh:
                if line.startswith("btime "):
                    btime = int(line.split()[1])
        if btime is None:
            return None
        return btime + start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        return None


def in_use(path: str, open_paths: Iterable[str]) -> bool:
    """Занята ли запись: любой открытый путь или cwd лежит внутри неё (или равен ей)."""
    prefix = path.rstrip("/") + "/"
    return any(p == path or p.startswith(prefix) for p in open_paths)


# ------------------------------------------------------------------------ план

@dataclass
class Config:
    root: str = "/tmp"
    backup_root: str = "/mnt/shared/soft/tmp-guard-backup"
    dry_run: bool = False
    uid: int = field(default_factory=os.getuid)
    user: str = ""
    now: float = field(default_factory=time.time)
    open_paths: set[str] | None = None
    service_start: float | None = None
    pytest_running: bool = False
    proc_text: str = ""
    quota_reader: QuotaReader = read_usage
    soft_percent: float = DEFAULT_SOFT_PERCENT
    skip_git: bool = False


@dataclass
class Action:
    path: str
    kind: str  # remove | backup
    reason: str


def _eligible_dir(cfg: Config, path: str, root_dev: int) -> bool:
    """Реальный каталог (не symlink, не точка монтирования), свой uid, та же ФС."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    if st.st_uid != cfg.uid or st.st_dev != root_dev:
        return False
    return not os.path.ismount(path)


def _list(path: str) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def plan_safe_deletes(cfg: Config) -> list[Action]:
    """Удаления без бэкапа: осиротевшие callas-каталоги и старые тестовые каталоги."""
    actions: list[Action] = []
    root_dev = os.stat(cfg.root).st_dev
    opens = cfg.open_paths or set()
    for name in _list(cfg.root):
        path = os.path.join(cfg.root, name)
        is_callas = name.startswith(CALLAS_PREFIXES)
        is_test = name == f"pytest-of-{cfg.user}" or name.startswith("image-magic-tests-")
        if not (is_callas or is_test) or not _eligible_dir(cfg, path, root_dev):
            continue
        if in_use(path, opens):
            continue
        if is_callas:
            stamp = shallow_mtime(path)
            age = cfg.now - stamp
            if (
                cfg.service_start is not None
                and stamp < cfg.service_start
                and age >= CALLAS_BEFORE_START_MIN_AGE_SECONDS
            ):
                actions.append(Action(path, "remove", "callas_before_service_start"))
            elif age >= CALLAS_MAX_AGE_SECONDS:
                actions.append(Action(path, "remove", f"callas_age_{int(age // 60)}min"))
        else:
            if cfg.pytest_running:
                continue
            age = cfg.now - newest_mtime(path)
            if age >= TEST_DIR_MAX_AGE_SECONDS:
                actions.append(Action(path, "remove", f"test_dir_age_{int(age // 3600)}h"))
    return actions


def plan_backups(cfg: Config) -> list[Action]:
    """Сессии Claude и tmp.* старше 3 дней: бэкап, затем удаление."""
    candidates: list[str] = []
    root_dev = os.stat(cfg.root).st_dev
    claude = os.path.join(cfg.root, f"claude-{cfg.uid}")
    if _eligible_dir(cfg, claude, root_dev):
        for name in _list(claude):
            p = os.path.join(claude, name)
            if name.startswith("tmp."):
                candidates.append(p)
            elif _eligible_dir(cfg, p, root_dev):
                candidates.extend(os.path.join(p, s) for s in _list(p))
    for name in _list(cfg.root):
        if name.startswith("tmp."):
            candidates.append(os.path.join(cfg.root, name))
    actions: list[Action] = []
    opens = cfg.open_paths or set()
    for path in candidates:
        if not _eligible_dir(cfg, path, root_dev) or in_use(path, opens):
            continue
        base = os.path.basename(path)
        if len(base) >= 6 and base in cfg.proc_text:
            continue  # имя сессии встречается в cmdline/environ живого процесса
        age = cfg.now - newest_mtime(path)
        if age >= SESSION_MAX_AGE_SECONDS:
            actions.append(Action(path, "backup", f"idle_{int(age // 86400)}d"))
    return actions


# ------------------------------------------------------------------ бэкап и удаление

def backup_tree(src: str, dest: str, symlinks_file: str) -> tuple[int, int]:
    """Копирует дерево без symlink (они пишутся в symlinks_file). Возвращает (байты, файлы)."""
    src_dev = os.lstat(src).st_dev
    os.makedirs(dest, exist_ok=True)
    total = count = 0
    links: list[str] = []
    for cur, dirs, files in os.walk(src, followlinks=False):
        rel = os.path.relpath(cur, src)
        out = dest if rel == "." else os.path.join(dest, rel)
        os.makedirs(out, exist_ok=True)
        keep = []
        for d in dirs:
            p = os.path.join(cur, d)
            if os.path.islink(p):
                links.append(f"{p} -> {os.readlink(p)}")
            elif os.lstat(p).st_dev == src_dev:
                keep.append(d)
        dirs[:] = keep
        for f in files:
            p = os.path.join(cur, f)
            if os.path.islink(p):
                links.append(f"{p} -> {os.readlink(p)}")
                continue
            if not os.path.isfile(p):
                continue
            target = os.path.join(out, f)
            shutil.copyfile(p, target)
            try:
                shutil.copystat(p, target)
            except OSError:
                pass
            total += os.path.getsize(p)
            count += 1
    if links:
        with open(symlinks_file, "a", encoding="utf-8") as fh:
            fh.write("\n".join(links) + "\n")
    return total, count


def _write_git_info(src: str, dest: str) -> None:
    """Для каждого .git внутри записи кладёт status/diff рядом с копией (best effort)."""
    n = 0
    for cur, dirs, _files in os.walk(src, followlinks=False):
        if ".git" in dirs:
            dirs.remove(".git")
            n += 1
            rel = os.path.relpath(cur, src)
            for label, args in (("status", ["status", "--short"]), ("diff", ["diff"])):
                try:
                    out = subprocess.run(["git", "-C", cur, *args], capture_output=True,
                                         text=True, timeout=20).stdout
                    with open(os.path.join(dest, f"git-{n}-{label}.txt"), "w", encoding="utf-8") as fh:
                        fh.write(f"# {cur} (rel {rel})\n{out}")
                except (OSError, subprocess.SubprocessError):
                    logger.warning("tmp_guard.git_info_failed path=%s", cur)
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(cur, d))]


def backup_dir_for(cfg: Config) -> str:
    return os.path.join(cfg.backup_root, dt.datetime.fromtimestamp(cfg.now).strftime("%Y-%m-%d"))


def backup_and_remove(cfg: Config, action: Action) -> bool:
    """Копия -> сверка размера и числа файлов -> удаление источника. True если удалено."""
    path = action.path
    day_dir = backup_dir_for(cfg)
    rel = os.path.relpath(path, cfg.root)
    dest = os.path.join(day_dir, rel)
    try:
        if not (os.path.isdir(cfg.backup_root) and os.access(cfg.backup_root, os.W_OK)):
            raise OSError("каталог бэкапа недоступен для записи")
        os.makedirs(day_dir, exist_ok=True)
        if os.path.exists(dest):
            dest = f"{dest}.{int(cfg.now)}"
        size, count = tree_stats(path)
        got_size, got_count = backup_tree(path, dest, os.path.join(day_dir, "symlinks.txt"))
        if (got_size, got_count) != (size, count):
            raise OSError(f"копия не совпала с источником: {got_size}/{got_count} вместо {size}/{count}")
        if not cfg.skip_git:
            _write_git_info(path, dest)
    except (OSError, shutil.Error) as exc:
        logger.warning("tmp_guard.backup_failed path=%s error=%s (источник сохранён)", path, exc)
        return False
    logger.info("tmp_guard.backed_up path=%s to=%s bytes=%d files=%d", path, dest, size, count)
    return remove_tree(cfg, path, size, action.reason)


def remove_tree(cfg: Config, path: str, size: int | None, reason: str) -> bool:
    if size is None:
        size = tree_stats(path)[0]
    try:
        shutil.rmtree(path)
    except OSError as exc:
        logger.warning("tmp_guard.remove_failed path=%s error=%s", path, exc)
        return False
    logger.info("tmp_guard.removed path=%s bytes=%d reason=%s", path, size, reason)
    return True


def top_entries(root: str, limit: int = 5) -> list[tuple[int, str]]:
    sizes = []
    for name in _list(root):
        p = os.path.join(root, name)
        if os.path.ismount(p):
            continue
        sizes.append((tree_stats(p)[0], p))
    return sorted(sizes, reverse=True)[:limit]


def log_usage(usage: Usage) -> None:
    fs_pct = usage.fs_used / usage.fs_limit * 100 if usage.fs_limit else 0.0
    logger.info("tmp_guard.usage used_mib=%d limit_mib=%d percent=%.1f source=%s fs_percent=%.1f",
                usage.used // MIB, usage.limit // MIB, usage.percent, usage.source, fs_pct)


# ----------------------------------------------------------------------- запуск

def run(cfg: Config) -> int:
    """Один проход. Код выхода: 0, либо 2 если после очистки занято >= 90 %."""
    usage = cfg.quota_reader(cfg.root, cfg.uid)
    log_usage(usage)
    if cfg.open_paths is None:
        cfg.open_paths = collect_open_paths()

    for act in plan_safe_deletes(cfg):
        if cfg.dry_run:
            logger.info("tmp_guard.would_remove path=%s bytes=%d reason=%s",
                        act.path, tree_stats(act.path)[0], act.reason)
        else:
            remove_tree(cfg, act.path, None, act.reason)

    if not cfg.dry_run:
        usage = cfg.quota_reader(cfg.root, cfg.uid)
    if usage.percent >= cfg.soft_percent:
        for act in plan_backups(cfg):
            if cfg.dry_run:
                logger.info("tmp_guard.would_backup path=%s to=%s reason=%s",
                            act.path, os.path.join(backup_dir_for(cfg), os.path.relpath(act.path, cfg.root)),
                            act.reason)
            else:
                backup_and_remove(cfg, act)
        if not cfg.dry_run:
            usage = cfg.quota_reader(cfg.root, cfg.uid)
        log_usage(usage) if not cfg.dry_run else None

    pct = usage.percent
    if pct >= CRITICAL_PERCENT:
        top = "; ".join(f"{p} {s // MIB} MiB" for s, p in top_entries(cfg.root))
        logger.error("tmp_guard.quota_critical percent=%.1f source=%s top=[%s]", pct, usage.source, top)
        return 2
    if pct >= WARN_PERCENT:
        logger.warning("tmp_guard.quota_high percent=%.1f source=%s", pct, usage.source)
    return 0


def setup_logging(log_path: str | None) -> None:
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S%z")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_path:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
            handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
        except OSError as exc:
            print(f"tmp_guard: лог-файл {log_path} недоступен: {exc}", file=sys.stderr)
    for h in handlers:
        h.setFormatter(fmt)
        logger.addHandler(h)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Мониторинг и очистка /tmp пользователя (квота tmpfs)")
    p.add_argument("--dry-run", action="store_true", help="только лог would_*, ничего не менять")
    p.add_argument("--root", default="/tmp")
    p.add_argument("--backup-root", default="/mnt/shared/soft/tmp-guard-backup")
    p.add_argument("--log", default=str(REPO_ROOT / "logs" / "tmp-guard.log"))
    p.add_argument("--soft-percent", type=float, default=DEFAULT_SOFT_PERCENT)
    args = p.parse_args(argv)
    setup_logging(args.log)
    uid = os.getuid()
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = str(uid)
    proc_text, pytest_running = collect_proc_text(skip_pid=os.getpid())
    cfg = Config(
        root=args.root, backup_root=args.backup_root, dry_run=args.dry_run, uid=uid, user=user,
        open_paths=collect_open_paths(), service_start=fastapi_start_time(),
        pytest_running=pytest_running, proc_text=proc_text, soft_percent=args.soft_percent,
    )
    logger.info("tmp_guard.start root=%s dry_run=%s service_start=%s", cfg.root, cfg.dry_run, cfg.service_start)
    return run(cfg)


if __name__ == "__main__":
    sys.exit(main())
