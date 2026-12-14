"""Non-recursive Vizlist discovery. Never open a PDF for writing here."""
from __future__ import annotations

import hashlib
import json
import math
import re
import stat
import time
from collections import OrderedDict, defaultdict
from pathlib import Path
from threading import Lock

from processing.filename_parser import parse_filename

_SUFFIX = re.compile(r"(?:_offset)?[-_](?:face|back|twoside)$|_offset$", re.I)
_samples: OrderedDict[str, tuple[tuple[int, int], float]] = OrderedDict()
_sample_lock = Lock()


def _stamp(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Ожидается обычный PDF-файл")
    return info.st_size, info.st_mtime_ns


def stable(paths: list[str]) -> bool:
    """Require two identical, nonempty samples at least a second apart."""
    ready = bool(paths)
    for name in paths:
        try:
            stamp = _stamp(Path(name))
        except (OSError, ValueError):
            with _sample_lock:
                _samples.pop(name, None)
            ready = False
            continue
        with _sample_lock:
            now = time.monotonic()
            previous, since = _samples.pop(name, (stamp, now))
            if previous != stamp:
                since = now
            _samples[name] = stamp, since
            if len(_samples) > 50000:
                _samples.popitem(last=False)
            if not stamp[0] or now - since < 1:
                ready = False
    return ready


def _fingerprint(row: dict, stamps: list) -> str:
    data = [row[k] for k in ("type", "group", "source", "destination", "paths")]
    return hashlib.sha256(json.dumps([data, stamps]).encode()).hexdigest()


def unchanged(item: dict) -> bool:
    """Check that the current source metadata matches the discovered revision."""
    try:
        stamps = [_stamp(Path(name)) for name in item["paths"]]
    except (OSError, ValueError):
        return False
    return bool(stamps) and item["id"] == _fingerprint(item, stamps)


def _row(source: dict, path: Path | None = None, message: str = "") -> dict:
    row = dict(
        type=source["type"], source=source["name"], group=source.get("group") or "",
        destination=str(source.get("destination") or ""), paths=[str(path)] if path else [],
        filename=_SUFFIX.sub("", path.stem) + ".pdf" if path else "",
        order_id="", customer_id="", width_mm=None, height_mm=None, colors="",
        status="error" if message else "pending", message=message,
    )
    if message or path is None:
        return row
    try:
        parsed = parse_filename(path)
        row.update(order_id=parsed.order_id, customer_id=parsed.customer_id,
                   colors=f"{parsed.front_colors}-{parsed.back_colors}", side=parsed.side)
        if not all(math.isfinite(x) and x > 0 for x in (parsed.width_mm, parsed.height_mm)):
            raise ValueError("Проверьте формат изделия в имени файла")
        row.update(width_mm=parsed.width_mm, height_mm=parsed.height_mm)
        if not (1 <= parsed.front_colors <= 6 and 0 <= parsed.back_colors <= 6):
            raise ValueError("Цветность должна быть от 1 до 6 на лице и от 0 до 6 на обороте")
        if row["type"] == "pair":
            if not parsed.side:
                raise ValueError("Добавьте окончание -face или -back к имени файла")
            if not parsed.back_colors:
                raise ValueError("В папке пар ожидается двусторонний заказ")
    except ValueError as exc:
        row.update(status="error", message=str(exc))
    return row


def _pair(parts: list[dict]) -> dict:
    parts.sort(key=lambda part: (part.get("side") != "face", part["paths"][0]))
    row = parts[0].copy()
    row["source"] = ", ".join(dict.fromkeys(p["source"] for p in parts))
    row["paths"] = [part["paths"][0] for part in parts]
    errors = [part["message"] for part in parts if part["message"]]
    if errors:
        row.update(status="error", message=" · ".join(dict.fromkeys(errors)))
    elif len(parts) == 1:
        missing = "Back" if row["side"] == "face" else "Face"
        row.update(status="waiting", message=f"Ожидается {missing}")
    elif [part["side"] for part in parts] != ["face", "back"]:
        row.update(status="error", message="Обнаружены дубли сторон. Оставьте один Face и один Back")
    elif parts[1]["filename"].casefold() != row["filename"].casefold():
        row.update(status="error", message="Не совпадают имена или параметры Face и Back")
    elif parts[1]["destination"] != row["destination"]:
        row.update(status="error", message="Укажите одну папку назначения для обеих сторон")
    return row


def scan(sources: list[dict]) -> list[dict]:
    """Collect ready files and pair sides within each configured search group."""
    rows = []
    groups = defaultdict(list)
    stamps = {}
    for source in sources:
        if not source.get("enabled", True):
            continue
        directory = Path(source["path"]).absolute()
        try:
            files = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            rows.append(_row(source, message="Папка недоступна. Проверьте подключение и права доступа"))
            continue
        for path in files:
            if path.name.startswith((".", "~")) or path.suffix.lower() != ".pdf":
                continue
            try:
                stamps[str(path)] = _stamp(path)
            except (FileNotFoundError, ValueError):
                continue
            except OSError:
                rows.append(_row(source, path, "Не удалось прочитать свойства файла"))
                continue
            row = _row(source, path)
            if row["type"] == "pair" and row["order_id"]:
                scope = ("group", row["group"]) if row["group"] else ("folder", str(directory))
                groups[scope, row["order_id"]].append(row)
            else:
                rows.append(row)
    rows.extend(_pair(parts) for parts in groups.values())

    outputs = defaultdict(list)
    inputs = defaultdict(list)
    for row in rows:
        row["id"] = _fingerprint(row, [stamps.get(name) for name in row["paths"]])
        for name in row["paths"]:
            inputs[name].append(row)
        if row["status"] == "pending":
            outputs[row["destination"].casefold(), row["filename"].casefold()].append(row)
    for duplicates in (*inputs.values(), *outputs.values()):
        if len(duplicates) > 1:
            for row in duplicates:
                row.update(status="error", message="Конфликт файлов. Проверьте дубли и настройки источников")
    return rows
