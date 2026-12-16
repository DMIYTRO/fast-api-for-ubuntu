"""History previews: a one-file 2-page PDF shows face and back."""

import json
import os
import tempfile
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

os.environ.setdefault("IMAGE_MAGIC_PASSWORD_HASH", PasswordHasher().hash("unused"))

import control_panel  # noqa: E402
from server.models import CheckRun, FileResult, OrderAction, OrderResult  # noqa: E402
from server.settings import Settings  # noqa: E402
from services.history_previews import history_preview_entries  # noqa: E402


@pytest.fixture
def env():
    with tempfile.TemporaryDirectory(dir=control_panel.PROJECT_DIR) as tmp:
        root = Path(tmp)
        settings = Settings(
            database_url=f"sqlite:///{root / 'state.sqlite3'}",
            password_hash=PasswordHasher().hash("pw"),
            login_failure_delay_seconds=0,
            log_dir=root / "logs",
            log_heartbeat_seconds=10,
        )
        app = control_panel.create_app(
            settings=settings,
            allowed_roots=(root,),
            default_input_dir=root,
            initialize_schema=True,
        )
        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"password": "pw"}).status_code == 200
            yield client, root


def _write(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


def _add(client, root, files, *, action="print", order_paths=None, order_id="1001"):
    options = {}
    if order_paths is not None:
        options = {"__run_repository__": {"order_extras": {
            f"42:{order_id}": {"preview_paths": order_paths},
        }}}
    with client.app.state.database.session_factory() as session:
        run = CheckRun(input_path=str(root), direction="digital", status="completed",
                       options_json=json.dumps(options))
        session.add(run)
        session.flush()
        order = OrderResult(run_id=run.id, order_id=order_id, customer_id="42", status="passed")
        session.add(order)
        session.flush()
        for side, preview in files:
            session.add(FileResult(order_result_id=order.id, filename=f"{side}.pdf",
                                   source_path=str(root / f"{side}.pdf"), side=side,
                                   preview_path=preview))
        session.add(OrderAction(order_result_id=order.id, action=action, status="prepared"))
        session.commit()


def _previews(client):
    response = client.get("/api/order-history", params={"status": "all"})
    assert response.status_code == 200
    return response.json()["items"][0]["previews"]


def test_two_page_single_pdf_shows_face_and_back(env):
    client, root = env
    face = _write(root / "Previews" / "Final" / "a_face_preview.png", b"face")
    back = _write(root / "Previews" / "Final" / "a_back_preview.png", b"back")
    _add(client, root, [("face", face)], order_paths=[face, back])
    previews = _previews(client)
    assert [p["side"] for p in previews] == ["face", "back"]
    assert [client.get(p["url"]).content for p in previews] == [b"face", b"back"]


def test_two_file_order_unchanged(env):
    client, root = env
    face = _write(root / "Previews" / "f.png", b"face")
    back = _write(root / "Previews" / "b.png", b"back")
    _add(client, root, [("face", face), ("back", back)], order_paths=[face, back])
    previews = _previews(client)
    assert [p["side"] for p in previews] == ["face", "back"]
    assert [client.get(p["url"]).content for p in previews] == [b"face", b"back"]


def test_reject_with_collage_shows_one_return(env):
    client, root = env
    face = _write(root / "Previews" / "a_face_preview.png", b"face")
    back = _write(root / "Previews" / "a_back_preview.png", b"back")
    _write(root / "Previews" / "Return" / "1001_return-preview.png", b"collage")
    _add(client, root, [("face", face)], action="reject", order_paths=[face, back])
    previews = _previews(client)
    assert [p["side"] for p in previews] == ["return"]
    assert client.get(previews[0]["url"]).content == b"collage"


def test_missing_preview_file_skipped(env):
    client, root = env
    face = _write(root / "Previews" / "a_face_preview.png", b"face")
    back = str(root / "Previews" / "gone_back_preview.png")
    _add(client, root, [("face", face)], order_paths=[face, back])
    previews = _previews(client)
    assert [p["side"] for p in previews] == ["face"]
    assert client.get(previews[0]["url"]).content == b"face"
    assert client.get(previews[0]["url"][:-1] + "1").status_code == 404


def test_old_run_falls_back_to_sibling_back(env):
    client, root = env
    face = _write(root / "Previews" / "a_face_preview.jpg", b"face")
    _write(root / "Previews" / "a_back_preview.jpg", b"back")
    _add(client, root, [("face", face)])
    previews = _previews(client)
    assert [p["side"] for p in previews] == ["face", "back"]
    assert [client.get(p["url"]).content for p in previews] == [b"face", b"back"]


def test_helper_without_sibling_keeps_file_row(tmp_path):
    face = tmp_path / "x_face_preview.png"
    face.write_bytes(b"f")
    assert history_preview_entries([("face", str(face))], []) == [("face", str(face))]
