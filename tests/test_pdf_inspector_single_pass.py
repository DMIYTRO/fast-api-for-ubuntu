"""inspect_pdf: один get_bboxlog() на страницу, режим «только геометрия», кэш в pdf_worker."""

from __future__ import annotations

import os
from pathlib import Path

import pymupdf
import pytest

from core import pdf_inspector, pdf_worker
from core.pdf_inspector import displayed_images, inspect_pdf
from tests.test_pdf_inspector_shading import gradient_pdf


def _png(path: Path) -> Path:
    pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 20), False).save(str(path))
    return path


def _append(document: pymupdf.Document, page: pymupdf.Page, ops: bytes) -> None:
    xref = page.get_contents()[0]
    document.update_stream(xref, document.xref_stream(xref) + b"\n" + ops)


def _corpus(tmp_path: Path) -> list[Path]:
    image = _png(tmp_path / "i.png")
    files = []

    def make(name, draw, **size):
        doc = pymupdf.open()
        page = doc.new_page(**size)
        draw(doc, page)
        out = tmp_path / f"{name}.pdf"
        doc.save(str(out))
        doc.close()
        files.append(out)

    make("image_text", lambda d, p: (p.insert_image(pymupdf.Rect(0, 0, 100, 50), filename=str(image)),
                                     p.insert_text((20, 110), "caption")))
    make("inline", lambda d, p: (p.insert_text((5, 5), " "), _append(
        d, p, b"q 100 0 0 100 200 200 cm BI /W 4 /H 4 /CS /RGB /BPC 8 ID " + bytes(48) + b" EI Q")))
    # Фон, выходящий за край страницы на 3 pt: скрытые вылеты.
    make("hidden", lambda d, p: (p.insert_text((5, 5), " "), _append(
        d, p, b"0 0 1 rg -3 -3 206 106 re f")), width=200, height=100)
    make("rects", lambda d, p: (p.insert_text((5, 5), " "), _append(
        d, p, b"\n".join(b"%d %d 1 1 re f" % (i % 90, i // 90) for i in range(3000)))))
    make("text", lambda d, p: p.insert_text((20, 110), "only text"))
    make("raster", lambda d, p: p.insert_image(pymupdf.Rect(0, 0, 100, 50), filename=str(image)))
    files.append(gradient_pdf(tmp_path / "shade.pdf", "cmyk", pattern=False))
    files.append(gradient_pdf(tmp_path / "pattern.pdf", "rgb", pattern=True))
    return files


def _legacy_page(page: pymupdf.Page, number: int):
    """Прежний обход: отдельные get_text/get_cdrawings и по get_bboxlog() на каждого."""
    images = tuple(
        pdf_inspector._image_info(number, raw, (0.0, 0.0, page.rect.width, page.rect.height))
        for raw in displayed_images(page)
    )
    has_vector = any(b[6] == 0 for b in page.get_text("blocks")) or bool(page.get_cdrawings())
    content = "mixed" if images and has_vector else "raster" if images else "vector"
    return images, content, pdf_inspector._hidden_margins(page)


def test_single_pass_matches_legacy_walk(tmp_path):
    for path in _corpus(tmp_path):
        result = inspect_pdf(path)
        with pymupdf.open(str(path)) as doc:
            for info in result.pages:
                images, content, hidden = _legacy_page(doc[info.page_number - 1], info.page_number)
                assert info.images == images, path.name
                assert info.hidden_margins_mm == hidden, path.name
                assert info.content_type == content, path.name
    assert inspect_pdf(tmp_path / "hidden.pdf").pages[0].hidden_margins_mm
    assert len(inspect_pdf(tmp_path / "inline.pdf").pages[0].images) == 1
    assert inspect_pdf(tmp_path / "shade.pdf").pages[0].images == ()


def test_bboxlog_is_read_once_per_page(tmp_path, monkeypatch):
    path = _corpus(tmp_path)[1]  # inline: без xref, нужен журнал
    calls = []
    real = pymupdf.Page.get_bboxlog
    monkeypatch.setattr(pymupdf.Page, "get_bboxlog", lambda self, *a, **k: calls.append(1) or real(self, *a, **k))
    monkeypatch.setattr(pymupdf.Page, "get_cdrawings", lambda *a, **k: pytest.fail("get_cdrawings"))
    inspect_pdf(path)
    assert calls == [1]


def test_geometry_scope_reads_no_content(tmp_path, monkeypatch):
    path = _corpus(tmp_path)[0]
    full = inspect_pdf(path)
    for name in ("get_bboxlog", "get_image_info", "get_text", "get_cdrawings"):
        monkeypatch.setattr(pymupdf.Page, name, lambda *a, **k: pytest.fail("content walk"))
    geometry = inspect_pdf(path, scope="geometry")
    assert geometry.page_count == full.page_count
    page, ref = geometry.pages[0], full.pages[0]
    assert (page.mediabox, page.cropbox, page.trimbox, page.bleedbox, page.rotation, page.width_mm) == (
        ref.mediabox, ref.cropbox, ref.trimbox, ref.bleedbox, ref.rotation, ref.width_mm)
    assert page.images == () and page.content_type == "unknown"
    with pytest.raises(ValueError):
        inspect_pdf(path, scope="bogus")


def test_worker_cache_hits_and_invalidates_on_change(tmp_path, monkeypatch):
    pdf_worker.clear_cache()
    path = _corpus(tmp_path)[0]
    calls = []
    real = pdf_inspector.inspect_pdf
    monkeypatch.setattr(pdf_inspector, "inspect_pdf", lambda p, *a: calls.append(a) or real(p, *a))
    first = pdf_worker.inspect_pdf(path)
    assert pdf_worker.inspect_pdf(path) is first
    assert len(calls) == 1
    pdf_worker.inspect_pdf(path, scope="geometry")
    assert len(calls) == 2 and calls[1] == ("geometry",)
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    again = pdf_worker.inspect_pdf(path)
    assert again == first and again is not first and len(calls) == 3


def test_worker_does_not_cache_timeouts(tmp_path, monkeypatch):
    pdf_worker.clear_cache()
    path = _corpus(tmp_path)[0]
    attempts = []

    def fake_run(func, p, *args):
        attempts.append(p)
        raise pdf_worker.PdfInspectTimeout(str(p), 1.0)

    monkeypatch.setattr(pdf_worker, "_run", fake_run)
    assert pdf_worker.inspect_pdf(path).errors
    assert pdf_worker.inspect_pdf(path).errors
    assert len(attempts) == 2
