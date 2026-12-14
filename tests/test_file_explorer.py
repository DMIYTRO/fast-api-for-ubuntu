import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.errors import install_error_handlers
from server.file_explorer_routes import create_file_explorer_router
from services.file_explorer import ExplorerError, delete_files, list_folder


def _make(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_listing_hides_dot_names_and_marks_service_folders(tmp_path):
    _make(tmp_path / "a.pdf", b"123")
    _make(tmp_path / ".imfetch-1.part")
    _make(tmp_path / "Processed" / "b.pdf")
    root = list_folder(tmp_path, "", ("CorelDRAW",))
    assert [item["name"] for item in root["files"]] == ["a.pdf"]
    assert [item["name"] for item in root["folders"]] == ["Processed"]
    assert root["can_delete"] is True
    assert list_folder(tmp_path, "Processed", ("CorelDRAW",))["can_delete"] is False


@pytest.mark.parametrize("path", ["..", "../x", ".preview-cache", "a/../.."])
def test_listing_refuses_paths_outside(tmp_path, path):
    with pytest.raises(ExplorerError):
        list_folder(tmp_path, path)


def test_listing_does_not_follow_links(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path.parent, target_is_directory=True)
    assert list_folder(tmp_path, "")["folders"] == []
    with pytest.raises(ExplorerError):
        list_folder(tmp_path, "link")


def test_delete_moves_to_trash_without_overwriting(tmp_path):
    _make(tmp_path / "a.pdf", b"new")
    _make(tmp_path / "CorelDRAW" / "c.pdf")
    _make(tmp_path / "Deleted" / "a.pdf", b"old")
    result = delete_files(tmp_path, ["a.pdf", "CorelDRAW/c.pdf"], ("CorelDRAW",))
    assert result == {"deleted": ["a.pdf", "CorelDRAW/c.pdf"], "failed": []}
    assert (tmp_path / "Deleted" / "a.pdf").read_bytes() == b"old"
    assert (tmp_path / "Deleted" / "a (2).pdf").read_bytes() == b"new"
    assert (tmp_path / "Deleted" / "c.pdf").is_file()


def test_delete_refuses_service_folders_and_traversal(tmp_path):
    kept = _make(tmp_path / "PDF" / "Print" / "a.pdf")
    result = delete_files(tmp_path, ["PDF/Print/a.pdf", "../a.pdf", "PDF", "нет.pdf"])
    assert result["deleted"] == []
    assert len(result["failed"]) == 4
    assert kept.is_file()


def test_delete_refused_while_check_runs(tmp_path):
    _make(tmp_path / "a.pdf")
    app = FastAPI()
    app.state.default_input_dir = tmp_path
    install_error_handlers(app)
    app.include_router(create_file_explorer_router(
        protected=lambda: None, strict_dirs=(), is_busy=lambda: True,
    ))
    client = TestClient(app)
    response = client.post("/api/files-explorer/delete", json={"paths": ["a.pdf"]})
    assert response.status_code == 409
    assert (tmp_path / "a.pdf").is_file()
    assert client.get("/api/files-explorer").json()["files"][0]["name"] == "a.pdf"
