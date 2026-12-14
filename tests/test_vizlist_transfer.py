from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import time

import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import update

from server.database import Database
from server.models import VizListRecord
from server.settings import Settings
from server.vizlist_routes import create_vizlist_router
from services.vizlist.coordinator import VizList, defaults
from services.vizlist import scanner


@pytest.fixture
def queue(tmp_path, monkeypatch):
    db = Database(f"sqlite:///{tmp_path}/test.db")
    db.create_schema()
    settings = replace(Settings.from_env(), fetch_source_root=tmp_path, log_dir=tmp_path / "logs")
    service = VizList(settings, db.session_factory, lambda: None,
                      lambda ids: [{"id": int(ids[0]), "post_text": "Биг: 1"}])
    service.config = defaults(service.root)
    for source in service.config["sources"]:
        for key in ("path", "destination"):
            Path(source[key]).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(scanner, "stable", lambda paths: True)
    monkeypatch.setattr(service, "start", lambda: None)
    yield service
    db.dispose()


def prepare(queue, width=94):
    path = Path(queue.config["sources"][0]["path"]) / "17_NP_(90x50)_5-0_T100_(123-456)_offset.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=width*72/25.4, height=54*72/25.4)
        doc.save(path)
    queue.cycle()
    return path, next(iter(queue.items.values()))


def test_print_flow(queue):
    path, row = prepare(queue, 90)
    assert row["status"] == "size" and row["postpress"] == "Биг: 1"
    key = row["id"]
    app = FastAPI()
    app.include_router(create_vizlist_router(queue, lambda: SimpleNamespace(id="operator")))
    client = TestClient(app)
    assert client.get("/api/vizlist/state").json()["items"][0]["filename"].endswith("(123-456).pdf")
    assert client.get(f"/api/vizlist/preview/{key}/1").content.startswith(b"\xff\xd8")
    thumb = client.get(f"/api/vizlist/preview/{key}/1?thumb=true")
    assert thumb.content == (queue.work / key / "1-thumb.jpg").read_bytes()
    def send(force=False, replace=False):
        batch = dict(ids=[key], force=[key] if force else [], replace=[key] if replace else [])
        return client.post("/api/vizlist/print", json=batch).json()["results"][0]["status"]
    assert send() == "error"
    target = Path(row["destination"]) / row["filename"]
    target.write_bytes(b"existing")
    assert send(True, True) == "conflict"
    assert target.read_bytes() == b"existing"
    target.write_bytes(b"new version")
    assert send(True, True) == "conflict"
    original = path.read_bytes()
    assert send(True, True) == "sent"
    assert target.read_bytes() == original and not path.exists()
    assert send(True) == "error"
    journal = queue.journal
    backup = Path(journal.records("sent")[0]["files"][0]["backup"])
    assert backup.read_bytes() == original and journal.cleanup() == 0
    other = backup.with_name("unrelated.pdf")
    other.write_bytes(b"untouched")
    with journal.sessions.begin() as db:
        db.execute(update(VizListRecord).values(updated=time.time() - 15*86400))
    assert journal.cleanup() == 1
    assert not backup.exists() and other.exists() and target.exists()
    assert queue.state()["history"][0]["operator"] == "operator"


def test_interrupted_after_publication(queue, monkeypatch):
    source, row = prepare(queue)
    target = Path(row["destination"]) / row["filename"]
    with monkeypatch.context() as patch:
        def interrupt(record):
            raise OSError("failed")
        patch.setattr(queue.journal, "finish", interrupt)
        assert queue.send_many([row["id"]], "op", [], [])[0]["status"] == "error"
    assert target.read_bytes() == source.read_bytes()
    queue.cycle()
    assert not source.exists() and not queue.items
    assert len(queue.journal.records("sent")) == 1


def test_changed_source_and_bad_config(queue):
    source, row = prepare(queue)
    source.write_bytes(b"changed")
    assert queue.send_many([row["id"]], "op", [row["id"]], [row["id"]])[0]["status"] == "error"
    assert source.exists() and not queue.state()["history"]
    with pytest.raises(ValueError):
        queue.configure(dict(queue.config, archive="/tmp"))
    queue.configure(queue.config)
    assert queue.journal.records("settings") == [queue.config]


def test_manual_refresh_retries_missing_postpress(queue):
    fetch = queue.fetch
    queue.fetch = lambda ids: []
    _, item = prepare(queue)
    assert item["api_warning"]
    queue.fetch = fetch
    queue.refresh()
    queue.cycle()
    updated = queue.items[item["id"]]
    assert updated["postpress"] == "Биг: 1" and not updated["api_warning"]


def test_grouped_pair_and_ready_publish_independently(queue, tmp_path):
    source, ready = prepare(queue)
    class LocalCallas:
        def merge(self, parts, name, *, job_id):
            output = self.job_dir(job_id)
            output.mkdir()
            with pymupdf.open() as doc:
                for part in parts:
                    with pymupdf.open(part) as page:
                        doc.insert_pdf(page)
                doc.save(output / name)
            return output / name

        def job_dir(self, job_id):
            return tmp_path / job_id

        def delete(self, job_id):
            pass

    queue.client = LocalCallas
    pair = queue.config["sources"][1]
    pair["group"] = "shared"
    second = queue.root / "second"
    second.mkdir()
    queue.config["sources"].append(dict(pair, name="Second", path=str(second)))
    for folder, side in ((Path(pair["path"]), "face"), (second, "back")):
        path = folder / f"17_NP_(90x50)_5-5_T100_(123-457)_offset-{side}.pdf"
        path.write_bytes(source.read_bytes())
    queue.cycle()
    assert len(queue.items) == 2
    result = queue.send_many(list(queue.items), "op", [], [])
    assert [r["status"] for r in result] == ["sent", "sent"]
    assert not source.exists() and not path.exists()
    records = queue.journal.records("sent")
    assert sorted(len(r["files"]) for r in records) == [1, 2]
    for record in records:
        with pymupdf.open(record["target"]) as doc:
            assert len(doc) == len(record["files"])
    changed = Path(records[0]["files"][0]["backup"])
    changed.write_bytes(b"changed")
    with queue.journal.sessions.begin() as db:
        db.execute(update(VizListRecord).values(updated=time.time() - 15*86400))
    assert queue.journal.cleanup() == len(records[1]["files"])
    assert changed.read_bytes() == b"changed"
