"""Selectively transfer Callas registration black to isolated imposition marks."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pikepdf as pdf

from core.share_tempdir import share_temp_dir
from .color_conversion import CallasRgbToCmykConverter

PROFILE = "Convert colors/Convert registration color to CMYK black only"
logger = logging.getLogger("image_magic.callas")


@dataclass(frozen=True)
class Mark:
    color_index: int
    width_mm: float
    lines: tuple[tuple[float, ...], ...]


def _registration_space(space: Any) -> bool:
    return (isinstance(space, pdf.Array) and len(space) == 4
            and space[0] == pdf.Name.Separation
            and space[1] in (pdf.Name.All, pdf.Name.Registration))


def _mark(page: pdf.Page, commands: list, start: int, black: bool) -> Mark | None:
    # Only accept isolated QITE marks. No text, fills, forms or local transforms.
    block = []
    for index in range(start + 1, len(commands)):
        args, op = commands[index]
        name = str(op)
        if name == "Q":
            break
        if name in ("BMC", "EMC") or (black and name == "gs"):
            continue
        if name == "n" and not block:
            # Quite Imposing opens each mark with a no-op `n` (no current path).
            continue
        if name not in ("w", "CS", "SCN", "K", "m", "l", "S"):
            return None
        block.append((name, args, index))
    else:
        return None
    ops = [item[0] for item in block]
    if not ops or ops[0] != "w":
        return None
    width = float(block[0][1][0]) * 25.4 / 72
    if not 0.1 - 1e-6 <= width <= 0.6 + 1e-6:
        return None
    if ops[1:3] == ["CS", "SCN"]:
        space = page.Resources.ColorSpace[block[1][1][0]]
        if black:
            if space != pdf.Name.DeviceCMYK or list(block[2][1]) != [0, 0, 0, 1]:
                return None
        elif not (_registration_space(space) and list(block[2][1]) == [1]
                  and block[2][2] == block[1][2] + 1):
            return None
        offset = 3
    elif black and ops[1:2] == ["K"] and list(block[1][1]) == [0, 0, 0, 1]:
        offset = 2
    else:
        return None
    count = (len(ops) - offset) // 3
    if not count or ops[offset:] != ["m", "l", "S"] * count:
        return None
    lines = tuple(tuple(round(float(v), 3) for j in (i, i + 1) for v in block[j][1])
                  for i in range(offset, len(block), 3))
    return Mark(block[1][2], round(width, 5), lines)


def _marks(page: pdf.Page, commands: list, black: bool = False) -> dict[int, Mark]:
    if page.obj.get("/UserUnit", 1) != 1:
        return {}
    marks = {}
    depth = ordinal = 0
    for i, (args, op) in enumerate(commands):
        if op == pdf.Operator("q"):
            depth += 1
        elif op == pdf.Operator("Q"):
            depth -= 1
            if depth < 0:
                return {}
        elif not depth and str(op) in ("cm", "gs", "BI", "INLINE IMAGE"):
            return {}
        elif not depth and str(op) == "BMC" and list(args) == [pdf.Name.QITE_regmark]:
            ordinal += 1
            if i + 1 < len(commands) and str(commands[i + 1].operator) == "q":
                mark = _mark(page, commands, i + 1, black)
                if mark:
                    marks[ordinal] = mark
    return marks if not depth else {}


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def correct_registration(path: Path, client: Any, label: str) -> list[dict]:
    """Keep the working PDF unchanged unless the selective rewrite verifies."""
    records = []
    try:
        with TemporaryDirectory(prefix="reg-black-") as tmp, pdf.open(path) as doc:
            plans = {}
            aliases = set()
            for number, page in enumerate(doc.pages, 1):
                colors = page.Resources.get("/ColorSpace", {})
                if not any(_registration_space(s) for s in colors.values()):
                    continue
                commands = list(pdf.parse_content_stream(page))
                marks = _marks(page, commands)
                if marks:
                    plans[number] = (commands, marks)
                    inks = set()
                    for mark in marks.values():
                        resource = commands[mark.color_index].operands[0]
                        ink = str(colors[resource][1])[1:]
                        inks.add(ink)
                        if ink == "Registration":
                            aliases.add((number, str(resource)))
                    ink_label = ", ".join(sorted(inks))
                    records.append(dict(kind="registration_stroke_to_k", page=number,
                                        count=sum(len(m.lines) for m in marks.values()),
                                        widths_mm=sorted({m.width_mm for m in marks.values()}),
                                        profile=PROFILE, source_color="/Separation /" + " /".join(sorted(inks)),
                                        ink_label=ink_label,
                                        target_cmyk=[0, 0, 0, 100], status="failed"))
            if not plans:
                return []
            # SMB can refresh the mtime of a freshly merged PDF mid-job. Keep
            # Callas' input stable without relaxing its source integrity check.
            snapshot = Path(tmp) / "combined.pdf"
            shutil.copyfile(path, snapshot)
            before = _sha(snapshot)
            if aliases:
                # The stock profile understands /All. Normalize names only in its
                # disposable input, never in the shared resources of the output.
                normalized = Path(tmp) / "normalized.pdf"
                with pdf.open(snapshot) as probe:
                    for number, key in aliases:
                        probe.pages[number - 1].Resources.ColorSpace[key][1] = pdf.Name.All
                    probe.save(normalized)
                snapshot = normalized
            reference = Path(tmp) / "reference.pdf"
            result = Path(tmp) / "verified.pdf"
            summary = CallasRgbToCmykConverter(client, PROFILE)(snapshot, reference, label)
            if summary.get("errors") or summary.get("fixups_failed"):
                raise ValueError("Ошибка профиля Callas")
            # The stock profile also enables stroke overprint and changes unrelated
            # /All objects. Transfer only verified K100, never publish its full output.
            with pdf.open(reference) as ref:
                if len(ref.pages) != len(doc.pages):
                    raise ValueError("Изменилось число страниц")
                for number, (commands, marks) in plans.items():
                    page = ref.pages[number - 1]
                    black = _marks(page, list(pdf.parse_content_stream(page)), True)
                    for key, mark in reversed(list(marks.items())):
                        match = black.get(key)
                        if not match or (match.width_mm, match.lines) != (mark.width_mm, mark.lines):
                            raise ValueError("Callas не подтвердил геометрию и 100K")
                        i = mark.color_index
                        commands[i:i+2] = [pdf.ContentStreamInstruction([0, 0, 0, 1], pdf.Operator("K"))]
                    doc.pages[number - 1].Contents = doc.make_stream(pdf.unparse_content_stream(commands))
            doc.save(result)
            with pdf.open(result) as check:
                for number, (commands, _) in plans.items():
                    if pdf.unparse_content_stream(pdf.parse_content_stream(check.pages[number-1])) != pdf.unparse_content_stream(commands):
                        raise ValueError("Проверка потока PDF не пройдена")
            after = _sha(result)
            doc.close()
            with share_temp_dir(prefix=".revision-reg-", dir=path.parent) as staging:
                staged = Path(staging) / "verified.pdf"
                shutil.copyfile(result, staged)
                if _sha(staged) != after or _sha(path) != before:
                    raise ValueError("Содержимое PDF изменилось во время обработки меток")
                os.replace(staged, path)
            for record in records:
                record.update(status="applied", before_sha256=before, after_sha256=after)
    except Exception:
        logger.exception("Не удалось проверить или исправить регистрационные метки, заказ %s", label)
    return records
