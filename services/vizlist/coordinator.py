"""Independent Vizlist queue. Network operations stay off the FastAPI event loop."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
from pathlib import Path
import shutil
import threading
import time

from services.batch_adapter import BatchProcessorAdapter
from services.vizlist import scanner
from services.vizlist.pdf_processing import process
from services.vizlist.publisher import Journal, digest

logger = logging.getLogger("image_magic.vizlist")


def defaults(root: Path) -> dict:
    base = root / "offset/PDF_NEW"
    folder = base / "Input Folder"
    return dict(archive=str(base / "Archive"), interval=15, sources=[
        dict(name=name, path=str(path), type=kind, group="", enabled=True,
             destination=str(root / "PDF_VIZ_LIST"))
        for name, path, kind in [
            ("Офсет — готовые PDF", folder, "ready"),
            ("Офсет — Face + Back", folder / "twoside", "pair"),
        ]
    ])


class VizList:
    def __init__(self, settings, sessions, client, fetch):
        self.root = settings.fetch_source_root / "WORK"
        self.work = Path(settings.log_dir).parent / ".vizlist-work"
        self.options = dict(side_rotate_degrees=settings.side_rotate_degrees,
                            callas_pdf_resize_profile=settings.callas_pdf_resize_profile)
        self.journal = Journal(sessions)
        self.client = client
        self.fetch = fetch
        self.config = None
        self.items = {}
        self.errors = []
        self.conflicts = {}
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.worker = None
        self.retry = False
        self.revision = 0

    def start(self):
        with self.lock:
            if self.worker is None:
                self.config = next(iter(self.journal.records("settings")), defaults(self.root))
                self.worker = threading.Thread(target=self.run, name="vizlist", daemon=True)
                self.worker.start()

    def shutdown(self):
        self.stop.set()
        self.wake.set()
        if self.worker:
            self.worker.join()

    def refresh(self):
        self.start()
        self.retry = True
        self.wake.set()

    def configure(self, config: dict):
        root = self.root.resolve()
        def folder(value: str) -> Path:
            path = Path(value).resolve()
            if not path.is_relative_to(root) or path == root:
                raise ValueError(f"Выберите подпапку {root}.")
            return path

        archive = folder(config["archive"])
        inputs, outputs = set(), set()
        for source in config["sources"]:
            path, dest = folder(source["path"]), folder(source["destination"])
            if path in inputs:
                raise ValueError("Папка источника повторяется.")
            if source["enabled"] and not (path.is_dir() and dest.is_dir()):
                raise ValueError("Проверьте доступность входной и выходной папок.")
            inputs.add(path)
            outputs.add(dest)
            source.update(path=str(path), destination=str(dest))
        if inputs & outputs or any(path.is_relative_to(archive) for path in inputs | outputs):
            raise ValueError("Разделите папки источников, архива и назначения.")
        config["archive"] = str(archive)
        with self.lock:
            self.journal.save("settings", "settings", config)
            self.config = config
            self.items = {}
            self.conflicts.clear()
        self.refresh()

    def state(self) -> dict:
        self.start()
        with self.lock:
            rows = [{k:v for k,v in row.items() if k not in
                     ("paths", "hashes", "output", "output_hash")} for row in self.items.values()]
            config = self.config
        history = [{k:r[k] for k in ("filename", "order_id", "sent_at", "operator")}
                   for r in self.journal.records("sent", "cleaned", limit=200)]
        history.sort(key=lambda row: row["sent_at"], reverse=True)
        return dict(**config, admin=True, items=rows, errors=self.errors, history=history)

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                pending = self.cycle()
            except Exception as exc:
                logger.error("vizlist.scan_failed type=%s", type(exc).__name__)
                self.errors = ["Не удалось обновить Визлист. Проверьте папки и журнал сервера."]
                pending = False
            if not self.stop.is_set():
                self.wake.wait(1.1 if pending else self.config["interval"])

    def cycle(self) -> bool:
        with self.lock:
            self.errors = self.journal.recover()
            config, retry, revision = self.config, self.retry, self.revision
            self.retry = False
        rows = scanner.scan(config["sources"])
        todo, current, reuse = [], {}, {}
        pending = False
        with self.lock:
            if self.config is not config or revision != self.revision:
                return True
            for row in rows:
                key = row["id"]
                old = self.items.get(key)
                if row["status"] == "pending":
                    if old and old["status"] in ("ready", "size"):
                        if retry and old.get("api_warning") and self.fetch:
                            reuse[key] = old
                            todo.append(row)
                        else:
                            row = old
                    elif old and old["status"] == "error" and "api_warning" in old and not retry:
                        row = old
                    elif scanner.stable(row["paths"]):
                        todo.append(row)
                    else:
                        pending = True
                current[key] = row
            self.items = current
        if self.work.is_dir():
            for folder in self.work.iterdir():
                if len(folder.name) == 64 and folder.name not in current and folder.is_dir():
                    shutil.rmtree(folder, ignore_errors=True)
        metadata = {}
        ids = list(dict.fromkeys(row["order_id"] for row in todo))
        if self.fetch:
            for offset in range(0, len(ids), 100):
                try:
                    records = self.fetch(ids[offset:offset+100])
                    metadata.update({str(r.get("id")): str(r.get("post_text") or "")
                                     for r in BatchProcessorAdapter._order_info_records(records)})
                except Exception as exc:
                    logger.warning("vizlist.orderinfo_failed type=%s", type(exc).__name__)
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="vizlist-pdf") as pool:
            tasks = [pool.submit(self.prepare, row, metadata.get(row["order_id"]), reuse.get(row["id"])) for row in todo]
            for task in as_completed(tasks):
                item = task.result()
                with self.lock:
                    if self.items is current and item:
                        current[item["id"]] = item
        return pending

    def prepare(self, row: dict, postpress: str | None, cached: dict | None = None) -> dict | None:
        if self.stop.is_set():
            return None
        item = dict(row, postpress=postpress or "", api_warning=postpress is None)
        work = self.work / row["id"]
        try:
            if cached:
                if postpress is None:
                    return cached
                # Re-render the checked output without sending the pair to Callas again.
                result = process(dict(item, paths=[cached["output"]]), work, None)
                if result["status"] == "error":
                    return cached
                return dict(cached, postpress=postpress, api_warning=False, fold_guides=result["fold_guides"])
            copies = []
            for name in row["paths"]:
                source = Path(name)
                path = work / "source" / source.name
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, path)
                copies.append(str(path))
            item["hashes"] = [digest(Path(name)) for name in copies]
            if not scanner.unchanged(row):
                raise ValueError
            item.update(process(dict(item, paths=copies, **self.options), work,
                                self.client() if len(copies) == 2 else None))
            if item.get("output"):
                item["output_hash"] = digest(Path(item["output"]))
        except Exception as exc:
            logger.warning("vizlist.prepare_failed type=%s", type(exc).__name__)
            item.update(status="error", message="Проверьте доступность файлов и обновите список.")
        return item

    def send_many(self, keys: list[str], operator: str, force: list[str], replace: list[str]) -> list[dict]:
        # Keep one immutable selection while scans and other operators wait.
        with self.lock:
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="vizlist-transfer") as pool:
                tasks = [pool.submit(self._send, key, operator, key in force, key in replace)
                         for key in dict.fromkeys(keys)]
                results = [task.result() for task in tasks]
            for result in results:
                if result["status"] == "sent":
                    self.items.pop(result["id"], None)
                    self.revision += 1
            self.wake.set()
            return results

    def _send(self, key: str, operator: str, force: bool, replace: bool) -> dict:
        item = self.items.get(key)
        try:
            if not item or not scanner.unchanged(item):
                raise ValueError("Файлы изменились. Обновите список.")
            if item["status"] != "ready" and not (force and item["status"] == "size"):
                raise ValueError("Проверьте заказ и подтвердите отклонение размера.")
            token = (operator, key)
            self.journal.send(item, Path(self.config["archive"]), operator,
                              self.conflicts.pop(token, None) if replace else None)
            return dict(id=key, status="sent", message="Передан в Визлист")
        except FileExistsError:
            target = Path(item["destination"]) / item["filename"]
            try:
                if target.is_file() and not target.is_symlink():
                    self.conflicts[token] = digest(target)
                    return dict(id=key, status="conflict", message=f"Заменить {target.name}?")
            except OSError:
                pass
            message = "Проверьте папку назначения."
        except ValueError as exc:
            message = str(exc)
        except OSError:
            message = "Ошибка передачи. Проверьте папки и доступ к файлам."
        return dict(id=key, status="error", message=message)
