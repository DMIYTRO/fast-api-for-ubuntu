from pathlib import Path

import pymupdf
import pytest
from PIL import Image

from services.postpress import normalize_postpress
from services.vizlist import pdf_processing as pdf


def _document(path, *sizes):
    with pymupdf.open() as doc:
        for width, height, *rotation in sizes:
            page = doc.new_page(width=width * 72 / 25.4, height=height * 72 / 25.4)
            if rotation:
                page.set_rotation(rotation[0])
            page.insert_text((10, 20), path.stem)
        doc.save(path)
    return path


def _item(*paths, colors="4-4", **params):
    return dict(
        paths=list(map(str, paths)), width_mm=90, height_mm=50, colors=colors,
        filename="job.pdf", order_id="123", **params,
    )


def test_ready_pdf_is_unchanged_with_trim_and_fold_only_on_preview(tmp_path):
    source = _document(tmp_path / "ready.pdf", (94, 54))
    original = source.read_bytes()
    item = _item(source, colors="6-0", postpress=normalize_postpress("Биг: 1"))
    result = pdf.process(item, tmp_path, None)
    assert result["status"] == "ready"
    assert Path(result["output"]).read_bytes() == original
    assert not result["rotated"]
    with Image.open(tmp_path / "1.jpg") as frame, Image.open(tmp_path / "1-plain.jpg") as plain:
        middle = (frame.width // 2, frame.height // 2)
        left = (round(frame.width * 4 / 94), frame.height // 2)
        assert plain.getpixel(middle) == plain.getpixel(left) == (255, 255, 255)
        red, green, blue = frame.getpixel(middle)
        assert red > 180 and blue > 180 and green < 100
        red, green, blue = frame.getpixel(left)
        assert result["fold_guides"]
        assert green > 180 and red < 100 and blue < 100


def test_main_preview_frames_and_plain_version(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_MAGIC_INPUT_DIR", str(tmp_path / "other-share"))
    source = _document(tmp_path / "ready.pdf", (94, 54))
    result = pdf.process(_item(source, colors="4-0"), tmp_path, None)
    assert result["status"] == "ready" and not result["fold_guides"]
    for name, width in (("1.jpg", 1800), ("1-thumb.jpg", 480)):
        with Image.open(tmp_path / name) as frame:
            assert frame.width == width
            y = frame.height // 2
            for mm, color in [(0.5, "green"), (2, "white"), (4, "red"), (5, "white")]:
                red, green, blue = frame.getpixel((round(width * mm / 94), y))
                if color == "green":
                    assert green > red + 60 and green > blue + 40
                elif color == "red":
                    assert red > green + 70 and red > blue + 60
                else:
                    assert min(red, green, blue) > 225
    with Image.open(tmp_path / "1-plain.jpg") as plain:
        assert plain.getpixel((9, plain.height // 2)) == (255, 255, 255)


@pytest.mark.parametrize(("width", "status"), [(93.1, "ready"), (94.89, "ready"), (94.9, "ready"), (94.91, "size"), (90, "size")])
def test_offset_size_tolerance_and_forceable_size_errors(tmp_path, width, status):
    path = _document(tmp_path / "ready.pdf", (width, 54))
    result = pdf.process(_item(path, colors="5-0"), tmp_path, None)
    assert result["status"] == status
    assert result["output"] == str(path)


def test_ready_mixed_orientation_is_blocked_without_changing_pdf(tmp_path):
    path = _document(tmp_path / "ready.pdf", (94, 54), (94, 54, 90))
    original = path.read_bytes()
    result = pdf.process(_item(path, colors="4-1"), tmp_path, None)
    assert result["status"] == "error" and not result["rotated"]
    assert path.read_bytes() == original
    assert result["pages"][1] == {"width_mm": 54.0, "height_mm": 94.0}
    with Image.open(tmp_path / "2.jpg") as back:
        assert back.height > back.width


def test_reject_bad_page_count_and_missing_callas(tmp_path):
    one = _document(tmp_path / "one.pdf", (94, 54))
    two = _document(tmp_path / "two.pdf", (94, 54), (94, 54))
    for item in (_item(one), _item(two, colors="4-0"), _item(one, two), _item(one, colors="7-0")):
        assert pdf.process(item, tmp_path, None)["status"] == "error"
    assert "Callas" in pdf.process(_item(one, one), tmp_path, None)["message"]


@pytest.mark.parametrize(("face", "back", "turn"), [
    ((94, 54), (54, 94), ("back", -90)),
    ((94, 54, 90), (94, 54), ("face", 90)),
    ((54, 94), (54, 94), None),
    ((94, 54), (54, 94, 90), None),
])
def test_matching_and_mixed_orientations(monkeypatch, tmp_path, face, back, turn):
    client = object()
    turns = []

    def rotate(source, target, angles, label):
        turns.append((source.stem, angles[1]))
        with pymupdf.open(source) as doc:
            page = doc[0]
            page.set_rotation((page.rotation + angles[1]) % 360)
            doc.save(target)

    def merge(paths, output, label):
        with pymupdf.open() as doc:
            for path in paths:
                with pymupdf.open(path) as part:
                    doc.insert_pdf(part)
            doc.save(output)

    monkeypatch.setattr(pdf, "CallasPdfRotator", lambda c, profile: rotate)
    monkeypatch.setattr(pdf, "make_callas_pdf_merger", lambda c: merge)
    paths = [_document(tmp_path / "face.pdf", face), _document(tmp_path / "back.pdf", back)]
    result = pdf.process(_item(*paths, colors="5-5"), tmp_path, client)
    assert result["status"] == "ready", result
    assert result["rotated"] == bool(turn)
    assert turns == ([turn] if turn else [])
    assert result["pages"][0] == result["pages"][1]
    with pymupdf.open(result["output"]) as doc:
        assert [page.get_text().strip() for page in doc] == ["face", "back"]


def test_check_real_merger_adapter_rejects_changed_page_dimensions(tmp_path):
    class FakeClient:
        def merge(self, parts, name, *, job_id):
            assert [path.stem for path in parts] == ["face", "back"]
            output = self.job_dir(job_id)
            output.mkdir()
            return _document(output / name, (94, 54), (95, 54))

        def job_dir(self, job_id):
            return tmp_path / job_id

        def delete(self, job_id):
            pass

    paths = [_document(tmp_path / name, (94, 54)) for name in ("face.pdf", "back.pdf")]
    result = pdf.process(_item(*paths), tmp_path, FakeClient())
    assert result["status"] == "error" and not result["output"]
    assert "изменились размеры" in result["message"]
