from services.print_change_codes import printed_change_codes


def test_distinct_operations_have_stable_deduplicated_numbers():
    order = {
        "color_conversion": {"status": "converted", "reason": "rgb", "icc_removed": True},
        "fold_override": {"type": "half"},
        "files": [
            {
                "callas_source_fix": {
                    "status": "accepted", "plan": "reduce_tac", "rgb_converted": {"pages": [1]},
                },
                "tiff_flattened": True,
                "transparency_flattened": True,
                "processing_actions": [{"kind": "repair_tiff"}, {"kind": "strip_icc"}],
            },
            {
                "actual_width_mm": 40,
                "actual_height_mm": 80,
                "processing_actions": [
                    {"kind": "size_correction", "method": "callas_quickfix", "pages": [
                        {"method": "reveal"},
                        {"method": "stretch"},
                        {"method": "fill", "scale": [1.02, 1.02], "crop_mm": [0, 1]},
                        {"method": "canvas", "enlarge_mm": [1, 0]},
                    ]},
                    {"kind": "side_rotation"},
                    {"kind": "size_correction", "method": "canvas", "target_mm": [50, 80]},
                ],
            },
        ],
    }

    assert printed_change_codes(order) == [
        101, 102, 103, 105, 203, 204, 205, 206, 207, 208, 302, 601, 602, 603, 701
    ]


def test_planned_change_and_failed_conversion_do_not_count():
    order = {
        "color_conversion": {"status": "failed", "reason": "rgb"},
        "files": [{"size_fix": {"method": "canvas", "auto": True}, "rotation_degrees": 90}],
    }

    assert printed_change_codes(order) == []


def test_new_pdf_revision_replaces_build_facts_and_fold_reset_is_separate():
    order = {
        "current_pdf_change_codes": [402],
        "color_conversion": {"status": "converted", "reason": "rgb"},
        "fold_layout_version": 2,
    }

    assert printed_change_codes(order) == [402, 702]
