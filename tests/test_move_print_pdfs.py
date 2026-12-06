import logging

from scripts import move_print_pdfs


PDF = b"%PDF-1.4\nexample\n%%EOF\n"


def test_waits_for_stable_complete_nonempty_pdf(tmp_path, caplog):
    source = tmp_path / "Print"
    destination = tmp_path / "PDF_VIZ_LIST"
    source.mkdir()
    destination.mkdir()
    ready = source / "ready.PDF"
    growing = source / "growing.pdf"
    incomplete = source / "incomplete.pdf"
    empty = source / "empty.pdf"
    ready.write_bytes(PDF)
    growing.write_bytes(b"%PDF-1.4\n")
    incomplete.write_bytes(b"%PDF-1.4\nunfinished")
    empty.touch()

    previous = move_print_pdfs.scan(source, destination, {})
    assert not list(destination.iterdir())

    growing.write_bytes(PDF)
    with caplog.at_level(logging.INFO, logger=move_print_pdfs.logger.name):
        previous = move_print_pdfs.scan(source, destination, previous)

    assert list(destination.iterdir()) == [destination / ready.name]
    assert (destination / ready.name).read_bytes() == PDF
    assert not ready.exists()
    assert all(path.exists() for path in (growing, incomplete, empty))
    assert "Перенесён" in caplog.text
    assert ready.name in caplog.text

    move_print_pdfs.scan(source, destination, previous)
    assert (destination / growing.name).read_bytes() == PDF
    assert not growing.exists()
    assert incomplete.exists()
    assert empty.exists()


def test_keeps_source_on_name_conflict(tmp_path):
    source = tmp_path / "Print"
    destination = tmp_path / "PDF_VIZ_LIST"
    source.mkdir()
    destination.mkdir()
    original = source / "order.pdf"
    original.write_bytes(PDF)
    existing = destination / original.name
    existing.write_bytes(b"existing")

    previous = move_print_pdfs.scan(source, destination, {})
    move_print_pdfs.scan(source, destination, previous)

    assert original.read_bytes() == PDF
    assert existing.read_bytes() == b"existing"
    assert list(destination.iterdir()) == [existing]


def test_waits_for_review_snapshot_without_holding_other_pdfs(tmp_path):
    source = tmp_path / "Print"
    destination = tmp_path / "PDF_VIZ_LIST"
    source.mkdir()
    destination.mkdir()
    held = source / "held.pdf"
    ordinary = source / "ordinary.pdf"
    held.write_bytes(PDF)
    ordinary.write_bytes(PDF)
    held_paths = {held}
    previous = move_print_pdfs.scan(source, destination, {})
    previous = move_print_pdfs.scan(source, destination, previous, hold=held_paths.__contains__)

    assert held.exists()
    assert (destination / ordinary.name).is_file()

    held_paths.clear()
    move_print_pdfs.scan(source, destination, previous, hold=held_paths.__contains__)
    assert (destination / held.name).read_bytes() == PDF
    assert not held.exists()
