import io
import zipfile
from pathlib import Path

from services.source_archive import iter_zip, plan_source_archive


def _order(order_id, names, customer="36056", kit=None):
    order = {
        "order_id": order_id,
        "customer_id": customer,
        "files": [{"name": name, "path": f"/in/{name}"} for name in names],
    }
    if kit:
        order["kit"] = kit
    return order


def _plan(orders, current, kits=None, missing=()):
    return plan_source_archive(
        orders, current, kits or {},
        resolve_file=lambda item: None if item["name"] in missing else Path(item["path"]),
        download_name=lambda item, path: item["name"],
    )


KIT = {"main_id": "26234881", "member_ids": ["26234881", "26234882", "26234883"], "size": 3}


def test_single_order_archive_is_named_after_the_order_and_flat():
    order = _order("26300001", ["a-face.pdf", "a-back.pdf"])
    plan = _plan([order], order)
    assert plan.name == "26300001.zip"
    assert [arc for _path, arc in plan.entries] == ["a-face.pdf", "a-back.pdf"]


def test_kit_archive_is_named_after_main_order_and_has_no_subfolders():
    main = _order("26234881", ["m.pdf"], kit={**KIT, "position": 1})
    second = _order("26234882", ["s-face.pdf", "s-back.pdf"], kit={**KIT, "position": 2})
    third = _order("26234883", ["t.pdf"], kit={**KIT, "position": 3})
    other = _order("26999999", ["x.pdf"])
    plan = _plan([third, other, second, main], second)
    assert plan.name == "26234881.zip"
    assert [arc for _path, arc in plan.entries] == [
        "m.pdf", "s-face.pdf", "s-back.pdf", "t.pdf",
    ]


def test_kit_resolved_live_and_other_customer_orders_are_left_out():
    current = _order("26234882", ["s.pdf"])
    same_number_other_customer = _order("26234883", ["foreign.pdf"], customer="1")
    plan = _plan(
        [current, same_number_other_customer], current, kits={"26234882": {**KIT, "position": 2}}
    )
    assert plan.name == "26234881.zip"
    assert [arc for _path, arc in plan.entries] == ["s.pdf"]


def test_same_file_name_in_two_kit_orders_gets_a_suffix():
    second = _order("26234882", ["face.pdf"], kit={**KIT, "position": 2})
    third = _order("26234883", ["face.pdf"], kit={**KIT, "position": 3})
    third["files"][0]["path"] = "/in/other/face.pdf"
    plan = _plan([second, third], second)
    assert [arc for _path, arc in plan.entries] == ["face.pdf", "face (2).pdf"]


def test_missing_files_are_skipped_and_duplicate_names_get_a_suffix():
    order = _order("26300002", ["same.pdf", "gone.pdf", "same.pdf"])
    order["files"][2]["path"] = "/in/other/same.pdf"
    plan = plan_source_archive(
        [order], order, {},
        resolve_file=lambda item: None if item["name"] == "gone.pdf" else Path(item["path"]),
        download_name=lambda item, path: item["name"],
    )
    assert [arc for _path, arc in plan.entries] == ["same.pdf", "same (2).pdf"]


def test_unsafe_characters_in_names_are_replaced():
    order = _order("26/3:00003", ["a.pdf"])
    plan = _plan([order], order)
    assert plan.name == "26_3_00003.zip"


def test_iter_zip_streams_a_valid_archive_and_skips_vanished_files(tmp_path):
    first = tmp_path / "a.bin"
    second = tmp_path / "b.bin"
    first.write_bytes(b"A" * (3 * 1024 * 1024 + 5))
    second.write_bytes("макет".encode())
    entries = [
        (first, "a.bin"),
        (tmp_path / "vanished.bin", "vanished.bin"),
        (second, "макет.bin"),
    ]
    chunks = list(iter_zip(entries))
    assert len(chunks) > 1
    archive = zipfile.ZipFile(io.BytesIO(b"".join(chunks)))
    assert archive.testzip() is None
    assert archive.namelist() == ["a.bin", "макет.bin"]
    assert archive.read("a.bin") == first.read_bytes()
    assert archive.read("макет.bin") == "макет".encode()
    assert all(info.compress_type == zipfile.ZIP_STORED for info in archive.infolist())
