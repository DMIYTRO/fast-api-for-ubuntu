import json
import sqlite3

import pytest

from scripts import purge_sent_orders as purge


PRINTED = "05_NP_Bezlam_300_mel_(90x50)_4-4_L1_T100_(100-26400001)"
WAITING = "05_NP_Bezlam_300_mel_(90x50)_4-0_L1_T100_(100-26400002).pdf"
UNKNOWN = "05_NP_Bezlam_300_mel_(90x50)_4-0_L1_T100_(100-26400003).pdf"
# Комплект 26400010: главного во входной папке нет, подзаказы 2 и 3.
KIT_2 = "05_NP(K)_Bezlam_300_mel_(90x50)_4-0_L1_T10_(100-26400011)_2.pdf"
KIT_3 = "05_NP(K)_Bezlam_300_mel_(90x50)_4-0_L1_T10_(100-26400012)_3.pdf"
COREL = "05_KS_Bezlam_300_mel_(210x297)_4-0_L1_T10_(100-26400020).pdf"

RECORDS = {
    "26400001": {"id": "26400001", "status": "12"},
    "26400002": {"id": "26400002", "status": "1"},
    "26400010": {
        "id": "26400010",
        "status": "3",
        "sets_array": [
            {"id": "26400010", "status": "3"},
            {"id": "26400011", "status": "3"},
            {"id": "26400012", "status": "3"},
        ],
    },
    "26400020": {"id": "26400020", "status": "5"},
}


class FakeSborka:
    def __init__(self, failures=0):
        self.failures = failures
        self.calls = []

    def __call__(self, ids):
        self.calls.append(list(ids))
        if self.failures:
            self.failures -= 1
            raise RuntimeError("timeout")
        return [RECORDS[i] for i in ids if i in RECORDS]


@pytest.fixture
def input_dir(tmp_path):
    root = tmp_path / "input"
    (root / "CorelDRAW").mkdir(parents=True)
    (root / "Processed").mkdir()
    for name in (f"{PRINTED}-face.tif", f"{PRINTED}-back.tif", WAITING, UNKNOWN, KIT_2, KIT_3,
                 "notes.txt", ".DS_Store"):
        (root / name).write_bytes(b"x")
    (root / "CorelDRAW" / COREL).write_bytes(b"x")
    (root / "Processed" / f"{PRINTED}-face.tif").write_bytes(b"old")
    return root


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_MAGIC_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("IMAGE_MAGIC_DATABASE_URL", f"sqlite:///{tmp_path / 'none.db'}")
    monkeypatch.delenv("IMAGE_MAGIC_STRICT_SOURCE_DIRS", raising=False)
    return tmp_path


def test_plan_groups_files_and_reads_kit_status_from_main(input_dir):
    orders, unnamed = purge.scan_input(input_dir, ("CorelDRAW",))
    fetcher = FakeSborka()
    purge.resolve_statuses(orders, fetcher)

    # Один запрос: заказы и угаданный по имени главный комплекта.
    assert len(fetcher.calls) == 1 and "26400010" in fetcher.calls[0]
    removable = {order.order_id: order for order in purge.to_remove(orders, {"1"})}
    assert set(removable) == {"26400001", "26400011", "26400012", "26400020"}
    assert sorted(removable["26400001"].files) == [f"{PRINTED}-back.tif", f"{PRINTED}-face.tif"]
    assert removable["26400011"].kit_main_id == "26400010"
    assert removable["26400011"].status == "3"
    assert removable["26400020"].files == [f"CorelDRAW/{COREL}"]
    assert orders["26400002"].status == "1"
    assert orders["26400003"].status is None  # Sborka не знает — не трогаем
    assert unnamed == ["notes.txt"]


def test_dry_run_moves_nothing(input_dir, env, capsys):
    assert purge.main(["--input", str(input_dir)], fetcher=FakeSborka()) == 0
    assert (input_dir / KIT_2).exists()
    assert not (input_dir / "Deleted").exists()
    assert "К удалению: заказов 4, файлов 5" in capsys.readouterr().out


def test_apply_moves_sent_orders_to_deleted(input_dir, env, capsys):
    code = purge.main(["--input", str(input_dir), "--apply", "--json"], fetcher=FakeSborka())

    assert code == 0
    left = sorted(p.name for p in input_dir.iterdir() if p.is_file())
    assert left == sorted([".DS_Store", "notes.txt", UNKNOWN, WAITING])
    trash = sorted(p.name for p in (input_dir / "Deleted").iterdir())
    assert trash == sorted([f"{PRINTED}-face.tif", f"{PRINTED}-back.tif", KIT_2, KIT_3, COREL])
    assert (input_dir / "Processed" / f"{PRINTED}-face.tif").read_bytes() == b"old"
    result = json.loads(capsys.readouterr().out)
    assert result["applied"] and len(result["deleted"]) == 5 and not result["failed"]
    assert result["kept_unknown"] == ["26400003"]
    assert "purge_sent_orders.order order=26400011 status=3 kit_main=26400010" in (
        env / "logs" / "purge-sent-orders.log"
    ).read_text(encoding="utf-8")


def test_sborka_down_deletes_nothing(input_dir, env, monkeypatch):
    monkeypatch.setattr(purge.time, "sleep", lambda _: None)
    fetcher = FakeSborka(failures=2)
    assert purge.main(["--input", str(input_dir), "--apply"], fetcher=fetcher) == 3
    assert len(fetcher.calls) == 2  # один повтор
    assert (input_dir / f"{PRINTED}-face.tif").exists()


def test_retry_after_one_failure(input_dir, env, monkeypatch):
    monkeypatch.setattr(purge.time, "sleep", lambda _: None)
    assert purge.main(["--input", str(input_dir), "--apply"], fetcher=FakeSborka(failures=1)) == 0
    assert not (input_dir / KIT_3).exists()


def test_running_check_blocks_apply(input_dir, env, monkeypatch):
    database = env / "image_magic.db"
    with sqlite3.connect(database) as connection:
        connection.execute("create table check_runs (id text, status text)")
        connection.execute("insert into check_runs values ('abcdef1234', 'running')")
        connection.execute("insert into check_runs values ('old', 'completed')")
    monkeypatch.setenv("IMAGE_MAGIC_DATABASE_URL", f"sqlite:///{database}")

    assert purge.main(["--input", str(input_dir), "--apply"], fetcher=FakeSborka()) == 4
    assert (input_dir / KIT_2).exists()

    assert purge.main(["--input", str(input_dir), "--apply", "--force"], fetcher=FakeSborka()) == 0
    assert not (input_dir / KIT_2).exists()


def test_allowed_statuses_are_configurable(input_dir, env):
    code = purge.main(["--input", str(input_dir), "--apply", "--allowed", "1,3"], fetcher=FakeSborka())
    assert code == 0
    assert (input_dir / KIT_2).exists() and (input_dir / KIT_3).exists()
    assert not (input_dir / f"{PRINTED}-face.tif").exists()
