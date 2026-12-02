from core.pdf_inspector import union_area_share

PAGE = (0.0, 0.0, 100.0, 100.0)


def test_small_box_is_small_share():
    assert union_area_share([(10, 10, 20, 20)], PAGE) == 0.01


def test_full_page_box_is_full_share():
    assert union_area_share([(-5, -5, 105, 105)], PAGE) == 1.0


def test_overlapping_boxes_are_not_double_counted():
    assert union_area_share([(0, 0, 50, 100), (25, 0, 75, 100)], PAGE) == 0.75


def test_tiled_background_adds_up():
    tiles = [(x, 0, x + 25, 100) for x in range(0, 100, 25)]
    assert union_area_share(tiles, PAGE) == 1.0


def test_no_boxes():
    assert union_area_share([], PAGE) == 0.0
