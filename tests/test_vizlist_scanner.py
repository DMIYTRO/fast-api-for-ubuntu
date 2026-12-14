from pathlib import Path

import pytest

from services.vizlist import scanner

BASE = "17_NP_Glam10_300_mel_(90x50)_4-4_T1000_(19644-26376792)"


def source(path: Path, kind="pair", **kwargs) -> dict:
    path.mkdir(exist_ok=True)
    return dict(name=path.name, path=str(path), type=kind, destination="/out", **kwargs)


def pdf(path: Path, suffix: str, base=BASE) -> str:
    file = path / f"{base}{suffix}.pdf"
    file.write_bytes(b"test")
    return str(file)


def test_discover_real_pair_and_ready_once(tmp_path):
    sub = tmp_path / "twoside"
    sources = [source(tmp_path, "ready"), source(sub)]
    ready = pdf(tmp_path, "_offset", BASE.replace("4-4", "6-0"))
    back = pdf(sub, "_offset-back")
    face = pdf(sub, "_offset-face")
    (tmp_path / "README.txt").touch()
    (tmp_path / ".cache.pdf").touch()
    (tmp_path / "linked.pdf").symlink_to(ready)
    (tmp_path / "folder.pdf").mkdir()
    a, b = scanner.scan(sources)
    assert a["paths"] == [ready]
    assert a["colors"] == "6-0"
    assert b["paths"] == [face, back]
    assert b["filename"] == BASE + ".pdf"
    assert b["customer_id"] == "19644"
    assert b["order_id"] == "26376792"
    assert (b["width_mm"], b["height_mm"]) == (90, 50)
    assert a["status"] == b["status"] == "pending"
    assert scanner.unchanged(b)
    assert [a, b] == scanner.scan(sources)
    Path(back).write_bytes(b"new revision")
    assert not scanner.unchanged(b)
    assert scanner.scan(sources)[1]["id"] != b["id"]
    Path(face).unlink()
    assert scanner.scan(sources)[1]["status"] == "waiting"


@pytest.mark.parametrize("suffix", ["_offset", "_offset-twoside", "_offset-FACE", "_OFFSET-BACK", ""])
def test_ready_clean_output(tmp_path, suffix):
    pdf(tmp_path, suffix)
    row, = scanner.scan([source(tmp_path, "ready")])
    assert row["filename"] == BASE + ".pdf"
    assert row["status"] == "pending"


@pytest.mark.parametrize("colors", ["1-1", "1-4", "4-1", "5-5", "6-6"])
def test_pair_across_directories_only_in_shared_group(tmp_path, colors):
    a, b = tmp_path / "a", tmp_path / "b"
    sources = [source(a), source(b)]
    base = BASE.replace("4-4", colors)
    face = pdf(a, "_face", base)
    back = pdf(b, "-back", base)
    assert [r["status"] for r in scanner.scan(sources)] == ["waiting", "waiting"]
    for s in sources:
        s["group"] = "common"
    row, = scanner.scan(sources[::-1])
    assert row["paths"] == [face, back]
    assert row["status"] == "pending"
    sources[0]["destination"] = "/other"
    assert scanner.scan(sources)[0]["status"] == "error"


@pytest.mark.parametrize("old,new", [
    ("19644", "19777"), ("90x50", "50x90"), ("4-4", "5-5"), ("T1000", "T10"),
    ("Glam10", "Bezlam"), ("back", "face"), ("4-4", "4-0"),
])
def test_pair_conflicts(tmp_path, old, new):
    pdf(tmp_path, "_offset-face")
    pdf(tmp_path, "", (BASE + "_offset-back").replace(old, new).replace("_offset-face", "_face"))
    row, = scanner.scan([source(tmp_path)])
    assert row["status"] == "error"
    assert row["message"]


def test_bad_inputs_do_not_interrupt_other_directories(tmp_path):
    ready = source(tmp_path, "ready")
    missing = source(tmp_path / "missing")
    (tmp_path / "missing").rmdir()
    pdf(tmp_path, "_offset", BASE.replace("4-4", "7-0"))
    pdf(tmp_path, "", "broken")
    pdf(tmp_path, "_offset-twoside")
    rows = scanner.scan([missing, ready, dict(missing, enabled=False)])
    assert sorted(row["status"] for row in rows) == ["error", "error", "error", "pending"]


def test_competing_ready_and_pair_cannot_publish_same_name(tmp_path):
    a = source(tmp_path, "ready")
    b = source(tmp_path / "pairs")
    pdf(tmp_path, "_offset-twoside")
    pdf(tmp_path / "pairs", "_offset-face")
    pdf(tmp_path / "pairs", "_offset-back")
    assert [row["status"] for row in scanner.scan([a, b])] == ["error", "error"]


def test_stability_for_both_sides_and_missing_source(tmp_path, monkeypatch):
    paths = [pdf(tmp_path, "-face"), pdf(tmp_path, "-back")]
    t = 0
    monkeypatch.setattr(scanner.time, "monotonic", lambda: t)
    assert not scanner.stable(paths)
    t += 2
    assert scanner.stable(paths)
    Path(paths[1]).write_bytes(b"")
    assert not scanner.stable(paths)
    t += 2
    assert not scanner.stable(paths)
    Path(paths[1]).write_bytes(b"complete")
    assert not scanner.stable(paths)
    t += 2
    assert scanner.stable(paths)
    Path(paths[0]).unlink()
    assert not scanner.stable(paths)
