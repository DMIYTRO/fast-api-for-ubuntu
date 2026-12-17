import shutil

import pikepdf as pdf
import pytest

from services.callas import registration_black as reg
from services.order_journal import _file_auto_entries


def artwork(path, width=0.4, ink="All", paint="S", tag="QITE_regmark", transform="", quite=False):
    with pdf.new() as doc:
        page = doc.add_blank_page()
        page.Resources.ColorSpace = pdf.Dictionary(
            Ink=pdf.Array([pdf.Name.Separation, pdf.Name("/" + ink), pdf.Name.DeviceCMYK,
                           pdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0]*4, C1=[1]*4, N=1)])
        )
        color = "/QITE_regink BMC /Ink CS 1 SCN EMC" if quite else "/Ink CS 1 SCN"
        page.Contents = doc.make_stream((
            f"/{tag} BMC q {'n ' if quite else ''}{transform} {width*72/25.4:.8f} w {color} "
            f"0 1 m 10 1 l {paint} Q EMC\n"
            "q /Ink cs 1 scn 0 0 40 40 re f Q"
        ).encode())
        doc.save(path)


def reference(self, source, target, label):
    with pdf.open(source) as doc:
        page = doc.pages[0]
        page.Contents = doc.make_stream(page.Contents.read_bytes().replace(
            b"/Ink CS 1 SCN", b"/GS2 gs 0 0 0 1 K").replace(b"/Ink cs 1 scn", b"0 0 0 1 k"))
        doc.save(target)
    return {}


@pytest.mark.parametrize("width", [0.1, 0.4, 0.6])
def test_transfer_only_stroke(tmp_path, monkeypatch, width):
    path = tmp_path / "combined.pdf"
    artwork(path, width)
    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", reference)
    actions = reg.correct_registration(path, object(), "test")
    assert actions[0]["status"] == "applied"
    assert actions[0]["widths_mm"] == [width]
    with pdf.open(path) as doc:
        content = doc.pages[0].Contents.read_bytes()
        assert b"0 0 0 1 K" in content and b"/Ink cs" in content and b"gs" not in content
    assert reg.correct_registration(path, object(), "test") == []
    entry, = _file_auto_entries({"files": [{"processing_actions": actions}]}, None)
    assert entry["outcome"] == "applied" and entry["count"] == 1


def test_quite_imposing_marks(tmp_path, monkeypatch):
    # Order 26384707: Quite Imposing writes `q n w /QITE_regink BMC /All CS 1 SCN EMC`.
    path = tmp_path / "combined.pdf"
    artwork(path, 0.1058, quite=True)
    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", reference)
    action, = reg.correct_registration(path, object(), "test")
    assert action["status"] == "applied"
    with pdf.open(path) as doc:
        content = doc.pages[0].Contents.read_bytes()
        assert b"/QITE_regink BMC\n0 0 0 1 K\nEMC" in content and b"/Ink CS" not in content


@pytest.mark.parametrize("options", [
    {"width": 0.099}, {"width": 0.601}, {"ink": "Pantone"}, {"ink": "Registered"},
    {"paint": "B"}, {"paint": "f"}, {"tag": "Artwork"}, {"transform": "2 0 0 2 0 0 cm"},
])
def test_skip_unconfirmed_marks(tmp_path, monkeypatch, options):
    path = tmp_path / "combined.pdf"
    artwork(path, **options)
    before = path.read_bytes()
    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", lambda *a: pytest.fail())
    assert reg.correct_registration(path, object(), "test") == []
    assert path.read_bytes() == before


def test_reject_unconverted_output(tmp_path, monkeypatch):
    path = tmp_path / "combined.pdf"
    artwork(path)
    before = path.read_bytes()

    def unchanged(self, source, target, label):
        shutil.copyfile(source, target)
        return {}

    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", unchanged)
    actions = reg.correct_registration(path, object(), "test")
    assert actions[0]["status"] == "failed"
    assert path.read_bytes() == before
    entry, = _file_auto_entries({"files": [{"processing_actions": actions}]}, None)
    assert entry["kind"] == "issue"


@pytest.mark.parametrize("status", ["applied", "failed"])
def test_history_counts(status):
    from services.order_journal import build_order_journal

    action = {"kind": "registration_stroke_to_k", "status": status, "count": 12,
              "page": 1, "widths_mm": [0.40001]}
    order = {"files": [{"processing_actions": [action]}]}
    journal = build_order_journal(order)
    assert journal["summary"]["auto_changes"] == int(status == "applied")
    assert journal["summary"]["resolved_issues"] == int(status == "applied")
    assert journal["summary"]["issues"] == int(status == "failed")
    assert "0,4 мм" in journal["entries"][0]["detail"]


def test_production_build_records_only_published_marks(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from processing.batch_processor import BatchProcessor

    original = tmp_path / "original.pdf"
    artwork(original)
    before = original.read_bytes()
    item = SimpleNamespace(pdf_pages=(1,), processing_actions=[])
    order = SimpleNamespace(order_id="26378201")
    processor = BatchProcessor(tmp_path, tmp_path / "PDF", callas_client=object(),
                               pdf_merger=lambda pages, target, label: shutil.copyfile(original, target))
    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", reference)
    monkeypatch.setattr(processor, "_build_page_refs", lambda files: [SimpleNamespace(source=item)])
    monkeypatch.setattr(processor, "_prepare_page_pdfs", lambda refs, folder: [original])
    observed = []

    def check(path, order):
        with pdf.open(path) as doc:
            observed.append(b"0 0 0 1 K" in doc.pages[0].Contents.read_bytes())

    monkeypatch.setattr(processor, "_check_prepress", check)
    output = tmp_path / "finished.pdf"

    def reject(*args):
        raise ValueError("validation failed")

    monkeypatch.setattr(processor, "_validate_created_pdf", reject)
    with pytest.raises(ValueError, match="validation failed"):
        processor._build_production_pdf(order, [item], output)
    assert not output.exists() and not item.processing_actions
    monkeypatch.setattr(processor, "_validate_created_pdf", lambda *args: None)
    processor._build_production_pdf(order, [item], output)
    assert observed == [True, True]
    assert item.processing_actions[0]["status"] == "applied"
    assert output.exists() and original.read_bytes() == before


@pytest.mark.parametrize("changed", [False, True])
def test_smb_timestamp_refresh_vs_content_change(tmp_path, monkeypatch, changed):
    import os

    path = tmp_path / "combined.pdf"
    artwork(path)
    original = path.read_bytes()

    def during_job(self, source, target, label):
        assert source != path and source.read_bytes() == original
        if changed:
            path.write_bytes(original + b"\n% newer revision")
        else:
            os.utime(path, (1000, 1000))
        return reference(self, source, target, label)

    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", during_job)
    action, = reg.correct_registration(path, object(), "test")
    assert action["status"] == ("failed" if changed else "applied")
    if changed:
        assert path.read_bytes() == original + b"\n% newer revision"


def test_registration_alias_only_on_probe(tmp_path, monkeypatch):
    from services.order_journal import build_order_journal

    path = tmp_path / "combined.pdf"
    artwork(path, ink="Registration")

    def profile(self, source, target, label):
        with pdf.open(source) as probe:
            assert probe.pages[0].Resources.ColorSpace.Ink[1] == pdf.Name.All
        return reference(self, source, target, label)

    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", profile)
    actions = reg.correct_registration(path, object(), "test")
    assert actions[0]["status"] == "applied"
    assert actions[0]["source_color"] == "/Separation /Registration"
    with pdf.open(path) as doc:
        assert doc.pages[0].Resources.ColorSpace.Ink[1] == pdf.Name.Registration
        content = doc.pages[0].Contents.read_bytes()
        assert b"0 0 0 1 K" in content and b"/Ink cs" in content
    journal = build_order_journal({"files": [{"processing_actions": actions}]})
    assert len(journal["entries"]) == 2
    assert all("Registration" in entry["title"] for entry in journal["entries"])


def test_diagnostic_pdf_transfers_marks(tmp_path, monkeypatch):
    # Заказ 26406098: ошибка размера → PDF «как есть», метки All всё равно переводятся в K.
    from processing.batch_processor import BatchProcessor
    from processing.models import FileCheck, OrderCheck, ParsedFilename
    from tests.fake_callas import FakeCallasMerger

    source = tmp_path / "face.pdf"
    artwork(source)
    original = source.read_bytes()
    item = FileCheck(path=source, parsed=ParsedFilename("1", "5", 4, 3, 4, 0, "face"),
                     pdf_pages=[object()], page_count=1, errors=["ошибка размера"])
    monkeypatch.setattr(reg.CallasRgbToCmykConverter, "__call__", reference)
    processor = BatchProcessor(tmp_path, tmp_path / "PDF", pdf_merger=FakeCallasMerger())
    processor.callas_client = object()
    monkeypatch.setattr(processor, "_render_pdf_pages", lambda *args: None)

    path, _ = processor.create_diagnostic_pdf(OrderCheck("5", "1", [item]), tmp_path / "PDF" / "Failed")

    with pdf.open(path) as doc:
        assert b"0 0 0 1 K" in doc.pages[0].Contents.read_bytes()
    assert item.processing_actions[0]["status"] == "applied"
    assert source.read_bytes() == original
