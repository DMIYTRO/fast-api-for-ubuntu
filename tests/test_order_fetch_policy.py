from services.order_fetch_policy import classify_fetch_files


def filename(order_id, position=None):
    suffix = f"_{position}" if position is not None else ""
    return f"artwork_(300x200)_4-4_(123-{order_id}){suffix}_face.tif"


def classify(records, names=None, **flags):
    names = names or [filename("100")]
    calls = []

    def fetcher(ids):
        calls.append(list(ids))
        return records

    result = classify_fetch_files(
        names, fetcher,
        exclude_rework=flags.get("exclude_rework", True),
        exclude_postpress=flags.get("exclude_postpress", True),
    )
    return result, calls


def test_plain_empty_post_text_is_a_known_auto_route():
    name = filename("100")
    result, calls = classify([{"id": "100", "post_text": ""}], [name])
    assert result == {name: ""}
    assert calls == [["100"]]


def test_missing_order_field_and_null_post_text_are_uncertain():
    for record in ({"id": "100"}, {"id": "100", "post_text": None}):
        result, _ = classify([record])
        assert list(result.values()) == [None]
    result, _ = classify([])
    assert list(result.values()) == [None]


def test_fetch_error_and_unparseable_name_stay_auto():
    name = "bad-name.tif"
    assert classify_fetch_files([name], lambda _ids: (_ for _ in ()).throw(RuntimeError()),
                                exclude_rework=True, exclude_postpress=True) == {name: None}


def test_rework_postpress_and_both_routes():
    names = [filename(value) for value in ("100", "101", "102")]
    records = [
        {"id": "100", "post_text": "Доработка макета"},
        {"id": "101", "post_text": "Сгиб: 2 намотка"},
        {"id": "102", "post_text": "Доработка макета; Люверсовка: 8 шт."},
    ]
    result, _ = classify(records, names)
    assert result == dict(zip(names, ["rework", "postpress", "rework_and_postpress"]))


def test_lamination_and_kit_label_do_not_trigger_postpress():
    names = [filename("100"), filename("101")]
    result, _ = classify([
        {"id": "100", "post_text": "Ламінація матова 75 мікрон"},
        {"id": "101", "post_text": "Комплект : 13; Доработка макета"},
    ], names)
    assert result == {names[0]: "", names[1]: "rework"}


def test_design_development_is_not_rework_or_postpress():
    name = filename("100")
    result, _ = classify([{"id": "100", "post_text": "Разработка макета"}], [name])
    assert result == {name: ""}


def test_plastic_box_does_not_trigger_postpress_diversion():
    names = [filename(order_id) for order_id in ("26363465", "101", "102", "103")]
    result, _ = classify([
        {"id": "26363465", "post_text": "Пластиковый бокс: 4 шт."},
        {"id": "101", "post_text": "Рулонна ламінація; пластиковий бокс: 4 шт."},
        {"id": "102", "post_text": "Пластиковый бокс: 4 шт.; Люверсовка: 8 шт."},
        {"id": "103", "post_text": "Пластиковый бокс: 4 шт.; Доработка макета"},
    ], names)
    assert result == dict(zip(names, ["", "", "postpress", "rework"]))


def test_rework_alone_respects_disabled_flag_and_lamination_is_ignored():
    records = [{"id": "100", "post_text": "доработка&nbsp;макета: ; Рулонна ламінація 25 мікрон;"}]
    result, _ = classify(records, exclude_rework=False)
    assert result == {filename("100"): ""}
    result, _ = classify(records)
    assert result == {filename("100"): "rework"}


def test_uses_order_number_for_sidecars_without_artwork_metadata():
    name = "client_(123-100)_scheme.cdr"
    result, _ = classify([{"id": "100", "post_text": "бігування: 2;"}], [name, filename("100")])
    assert result == {name: "postpress", filename("100"): "postpress"}


def test_candidate_main_is_requested_and_confirmed_kit_route_propagates():
    member = filename("101", 2)
    main = filename("100")
    result, calls = classify([
        {"id": "100", "post_text": "Люверсовка: 8 шт.", "sets_array": [{"id": "101"}]}
    ], [member, main])
    assert calls == [["100", "101"]]
    assert result == {member: "postpress", main: "postpress"}


def test_unconfirmed_candidate_does_not_classify_member_from_another_order():
    member = filename("101", 2)
    result, _ = classify([{"id": "100", "post_text": "Люверсовка: 8 шт."}], [member])
    assert result == {member: None}


def test_exclusion_flags_disable_their_signal():
    name = filename("100")
    result, _ = classify([{"id": "100", "post_text": "Доработка макета; Сгиб: 2 пополам"}], [name],
                         exclude_rework=False, exclude_postpress=True)
    assert result == {name: "postpress"}
    result, _ = classify([{"id": "100", "post_text": "Доработка макета; Сгиб: 2 пополам"}], [name],
                         exclude_rework=True, exclude_postpress=False)
    assert result == {name: "rework"}
