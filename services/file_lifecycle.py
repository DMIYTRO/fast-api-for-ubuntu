"""File-system lifecycle for checked orders.

The checker owns file creation.  This module owns only the later, explicit
operator transitions: accepting an order for print or returning it for
rework.  Keeping it here prevents API handlers and UI screens from acquiring
their own, subtly different file-moving rules.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import errno
import filecmp
import logging
import time
from pathlib import Path
import shutil
from typing import Any
from services.pdf_routing import PRINT_FOLDER

logger = logging.getLogger("image_magic.file_lifecycle")

#: Ошибки CIFS, когда файл держит открытым другой клиент сетевого диска (Callas, PitStop,
#: открытый у кого-то PDF): на SMB это приходит как EIO/EBUSY/EACCES (заказ 26237531, 19.11).
_LOCKED_ERRNOS = frozenset({errno.EIO, errno.EBUSY, errno.EACCES, errno.ETXTBSY})
#: Паузы между повторами операции с занятым файлом, с.
_LOCK_RETRY_PAUSES = (0.5, 1.0, 2.0, 4.0)


def _retry_locked(operation, path: Path):
    """Повторить операцию с файлом, который на SMB временно занят другим клиентом."""
    for pause in (*_LOCK_RETRY_PAUSES, None):
        try:
            return operation()
        except OSError as exc:
            if exc.errno not in _LOCKED_ERRNOS or pause is None:
                raise
            logger.warning(
                "file_lifecycle.locked_retry path=%s errno=%s pause=%.1f", path, exc.errno, pause
            )
            time.sleep(pause)


def _locked_message(exc: Exception) -> str:
    if isinstance(exc, OSError) and exc.errno in _LOCKED_ERRNOS and exc.filename:
        return (
            f"файл «{Path(str(exc.filename)).name}» занят другой программой на сетевом диске "
            f"([Errno {exc.errno}]): закройте его (Acrobat, Callas, PitStop) или подождите "
            "минуту и повторите"
        )
    return str(exc)


class FileLifecycleError(RuntimeError):
    """Raised when an order cannot safely be moved to its next state."""


class FileConflictError(FileLifecycleError):
    def __init__(self, source: Path, destination: Path) -> None:
        super().__init__(f"Файл уже существует в целевой папке: {destination.name}")
        self.source = Path(source)
        self.destination = Path(destination)


@dataclass(frozen=True)
class FileTransition:
    source_paths: dict[str, str]
    pdf_path: str | None
    preview_paths: list[str]
    moves: tuple[tuple[str, str, bool], ...] = ()


class FileLifecycle:
    """Own the fixed folders and all-or-nothing moves for one input folder."""

    def __init__(self, input_dir: Path | str) -> None:
        self.input_dir = Path(input_dir).resolve()
        self.pdf_dir = self.input_dir / "PDF"
        self.preview_dir = self.input_dir / "Previews"
        self.troubles_dir = self.input_dir / "Troubles"
        self.processed_dir = self.input_dir / "Processed"
        self.print_pdf_dir = self.pdf_dir / PRINT_FOLDER
        self.processed_preview_dir = self.preview_dir / "Processed"

    def initialize(self) -> None:
        """Create managed folders before a check begins.

        The input folder itself remains the source location.  ``Processed``
        and the two nested output folders are deliberately not scanned by the
        existing batch processor, which scans top-level files only.
        """
        # ``BatchProcessor`` historically creates PDF/ and Previews/ itself.
        # Do not create those parents here: custom adapters may use mkdir()
        # without exist_ok=True.  Their transition subfolders are created only
        # when a real move is performed.
        for directory in (self.troubles_dir, self.processed_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def accept_for_print(
        self,
        order: dict[str, Any],
        *,
        conflict_strategy: str = "fail",
        allow_failed: bool = False,
        before_pdf_move: Callable[[Path], None] | None = None,
    ) -> FileTransition:
        """Move a checked order into the internal print staging.

        Green and yellow orders are accepted. A red (error) order only with
        ``allow_failed``, which the workflow sets after explicit operator confirmation.
        """
        allowed = {None, "passed", "warning", "accepted_for_print"}
        if allow_failed:
            allowed.add("error")
        if order.get("status") not in allowed:
            raise FileLifecycleError(
                "В печать допускаются зелёные и жёлтые заказы; заказ с ошибками — только после "
                "подтверждения оператора и при наличии готового PDF. "
                "Исправьте замечания и повторите проверку."
            )
        self.initialize()
        sources = self._source_paths(order)
        pdf = self._required_path(order.get("pdf_path"), "PDF")
        previews = self._required_paths(order.get("preview_paths") or [], "превью")
        moves = [
            *( (source, self.processed_dir / source.name) for source in sources ),
            (pdf, self.print_pdf_dir / pdf.name),
            *( (preview, self.processed_preview_dir / preview.name) for preview in previews ),
        ]
        pdf_size = pdf.stat().st_size
        completed = self._move_all(
            moves, conflict_strategy=conflict_strategy,
            before_moves={pdf: before_pdf_move} if before_pdf_move else None,
        )
        transition = self._transition_from_moves(order, completed)
        self._verify_in_print(transition, pdf_size)
        return transition

    def _verify_in_print(self, transition: FileTransition, expected_size: int) -> None:
        """PDF заказа, принятого в печать, обязан лежать в ``PDF/Print`` целиком.

        Иначе перенос откатывается: заказ не должен числиться отправленным в печать
        (и уходить в Sborka), если его PDF в Print нет.
        """
        problem = None
        if not transition.pdf_path:
            problem = "перенос не вернул путь PDF"
        else:
            target = Path(transition.pdf_path)
            if target.resolve().parent != self.print_pdf_dir.resolve():
                problem = f"PDF перенесён не в PDF/{PRINT_FOLDER}: {target}"
            else:
                try:
                    size = target.stat().st_size
                except OSError as exc:
                    problem = f"PDF не найден после переноса ({exc})"
                else:
                    if size != expected_size:
                        problem = f"размер PDF после переноса {size} байт вместо {expected_size}"
        if problem is None:
            return
        logger.error(
            "file_lifecycle.print_pdf_missing pdf=%s problem=%s", transition.pdf_path, problem
        )
        try:
            self.rollback(transition)
        except FileLifecycleError:
            logger.exception("file_lifecycle.print_pdf_rollback_failed pdf=%s", transition.pdf_path)
        raise FileLifecycleError(
            f"PDF заказа не появился в папке PDF/{PRINT_FOLDER}: {problem}. "
            "Заказ не отправлен в печать — повторите «В печать»."
        )

    def return_for_rework(
        self, order: dict[str, Any], *, conflict_strategy: str = "fail"
    ) -> FileTransition:
        """Move every available artifact of an operator-returned order to Troubles.

        Раскладка ``Troubles/<заказ>/``: исходники клиента — прямо в папку заказа (там же
        копии и ``.error.txt`` от проверки), собранный PDF — в ``PDF/``, превью — в
        ``Previews/``. Собранный PDF называется как исходник (одиночный PDF или face),
        поэтому в одной папке они бы столкнулись по имени.
        """
        self.initialize()
        target_dir = self.troubles_dir / str(order.get("order_id") or "UNPARSED")
        moves = [(path, target_dir / path.name) for path in self._existing_source_paths(order)]
        pdf = self._optional_path(order.get("pdf_path"))
        if pdf:
            moves.append((pdf, target_dir / "PDF" / pdf.name))
        moves.extend(
            (path, target_dir / "Previews" / path.name)
            for path in (self._optional_path(value) for value in order.get("preview_paths") or [])
            if path
        )
        if not moves:
            raise FileLifecycleError("Для возврата не найдено ни одного файла заказа.")
        completed = self._move_all(
            moves,
            reuse_identical=True,
            conflict_strategy=conflict_strategy,
        )
        return self._transition_from_moves(order, completed)

    def route_to_errors(self, order: dict[str, Any]) -> FileTransition:
        """Best-effort containment for an incomplete or broken order."""
        try:
            return self.return_for_rework(order)
        except FileLifecycleError:
            return FileTransition({}, None, [])

    @staticmethod
    def rollback(transition: FileTransition) -> None:
        """Compensate a completed transition after a later persistence failure."""
        errors: list[str] = []
        for source_value, destination_value, reused in reversed(transition.moves):
            source = Path(source_value)
            destination = Path(destination_value)
            try:
                if source.exists():
                    continue
                source.parent.mkdir(parents=True, exist_ok=True)
                if reused:
                    shutil.copy2(destination, source)
                elif destination.exists():
                    shutil.move(str(destination), str(source))
            except OSError as exc:
                errors.append(f"{destination.name}: {exc}")
        if errors:
            raise FileLifecycleError(
                "Не удалось полностью отменить перемещение: " + "; ".join(errors)
            )

    def _source_paths(self, order: dict[str, Any]) -> list[Path]:
        paths = self._existing_source_paths(order)
        expected = len(order.get("files") or [])
        if not paths or len(paths) != expected:
            raise FileLifecycleError("Не найден один или несколько исходных файлов заказа.")
        return paths

    @staticmethod
    def _required_path(value: Any, label: str) -> Path:
        path = FileLifecycle._optional_path(value)
        if path is None:
            raise FileLifecycleError(f"Не найден или повреждён {label} заказа.")
        return path

    @staticmethod
    def _required_paths(values: list[Any], label: str) -> list[Path]:
        paths = [FileLifecycle._optional_path(value) for value in values]
        if not paths or any(path is None for path in paths):
            raise FileLifecycleError(f"Не найдено или повреждено {label} заказа.")
        return [path for path in paths if path is not None]

    @staticmethod
    def _optional_path(value: Any) -> Path | None:
        if not value:
            return None
        path = Path(str(value))
        return path if path.is_file() else None

    def _existing_source_paths(self, order: dict[str, Any]) -> list[Path]:
        paths = [self._optional_path(item.get("path")) for item in order.get("files") or []]
        return [path for path in paths if path is not None]

    @staticmethod
    def _move_all(
        moves: Any,
        *,
        reuse_identical: bool = False,
        conflict_strategy: str = "fail",
        before_moves: dict[Path, Callable[[Path], None]] | None = None,
    ) -> list[tuple[Path, Path, bool]]:
        planned = list(moves)
        destinations = [destination for _, destination in planned]
        if len(set(destinations)) != len(destinations):
            raise FileLifecycleError("В заказе есть файлы с одинаковым именем.")
        resolved: list[tuple[Path, Path, bool]] = []
        replaced: list[Path] = []
        for source, destination in planned:
            target = destination
            reused = False
            # An already processed order can legitimately point at the final
            # destination. Treat that move as a no-op.
            if source.resolve() == destination.resolve():
                reused = True
            elif destination.exists():
                if reuse_identical and filecmp.cmp(source, destination, shallow=False):
                    reused = True
                elif conflict_strategy == "replace":
                    replaced.append(destination)
                elif conflict_strategy == "rename":
                    target = FileLifecycle._next_available_destination(destination)
                else:
                    raise FileConflictError(source, destination)
            resolved.append((source, target, reused))

        if before_moves:
            for source, destination, _ in resolved:
                callback = before_moves.get(source)
                if callback is not None:
                    callback(destination)
        for destination in replaced:
            destination.unlink(missing_ok=True)

        completed: list[tuple[Path, Path, bool]] = []
        try:
            for source, destination, reused in resolved:
                if source.resolve() == destination.resolve():
                    completed.append((source, destination, True))
                    continue
                if destination.exists():
                    if reused:
                        # An earlier check may already have copied this same
                        # failed file to Troubles.  Remove the duplicate source
                        # so the final state still contains one canonical copy.
                        _retry_locked(source.unlink, source)
                        completed.append((source, destination, True))
                    else:
                        _retry_locked(source.unlink, source)
                        completed.append((source, destination, True))
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                _retry_locked(lambda: shutil.move(str(source), str(destination)), source)
                completed.append((source, destination, reused))
        except Exception as exc:
            for source, destination, reused in reversed(completed):
                if destination.exists() and not source.exists():
                    try:
                        if reused:
                            shutil.copy2(destination, source)
                        else:
                            shutil.move(str(destination), str(source))
                    except OSError:
                        pass
            raise FileLifecycleError(f"Не удалось переместить файлы заказа: {_locked_message(exc)}") from exc
        return completed

    @staticmethod
    def _next_available_destination(destination: Path) -> Path:
        stem = destination.stem
        suffix = destination.suffix
        index = 1
        candidate = destination
        while candidate.exists():
            candidate = destination.with_name(f"{stem} ({index}){suffix}")
            index += 1
        return candidate

    @staticmethod
    def _transition_from_moves(
        order: dict[str, Any], moves: list[tuple[Path, Path, bool]]
    ) -> FileTransition:
        destinations = {
            str(source): str(destination) for source, destination, _ in moves
        }
        source_paths = {
            str(item.get("path")): destinations[str(item.get("path"))]
            for item in order.get("files") or []
            if str(item.get("path")) in destinations
        }
        pdf = order.get("pdf_path")
        preview_paths = order.get("preview_paths") or []
        return FileTransition(
            source_paths=source_paths,
            pdf_path=destinations.get(str(pdf)) if pdf else None,
            preview_paths=[destinations[str(path)] for path in preview_paths if str(path) in destinations],
            moves=tuple(
                (str(source), str(destination), reused)
                for source, destination, reused in moves
            ),
        )
