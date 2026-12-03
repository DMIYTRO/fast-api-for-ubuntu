from services.order_kits import candidate_main_ids


def _ids(name, order_id):
    return candidate_main_ids({"order_id": order_id, "files": [{"name": name}]})


def test_plain_kit_position():
    assert _ids("x_(36056-26234883)_3.pdf", "26234883") == {"26234881"}


def test_postpress_tags_between_order_and_position():
    name = "03_KS(K)_(P)_Glam11_350_mel_(140x98)_4-4_L5_T1_(129-26324885)_curve4_drill2_7-face.tif"
    assert _ids(name, "26324885") == {"26324879"}


def test_no_position_no_candidate():
    assert _ids("x_(129-26324885)_curve4-face.tif", "26324885") == set()
