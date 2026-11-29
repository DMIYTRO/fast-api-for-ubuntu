from pathlib import Path
from unittest.mock import patch

from core.preview_cache import fold_base_meta_path, fold_base_path
from core.preview_generator import (
    PREVIEW_FULL_MAX_PIXELS,
    PREVIEW_MAX_PIXELS,
    FoldOverlay,
    _markup_arguments,
    generate_preview,
    rebake_fold_preview,
)
from processing.batch_processor import BatchProcessor
from processing.models import FileCheck, ParsedFilename


def _draws(args: list[str]) -> list[str]:
    return [args[index + 1] for index, value in enumerate(args) if value == "-draw"]


def test_confirmed_fold_replaces_both_standard_preview_frames(tmp_path: Path) -> None:
    # 25.4 dpi: one pixel is one millimetre.  Sheet 301x214 with a 297x210 trim.
    with patch("core.preview_generator.shutil.which", return_value="/usr/bin/magick"), patch(
        "core.preview_generator.run_command"
    ) as run_command, patch("core.preview_generator.preview_work_dir", return_value=tmp_path):
        generate_preview(
            "source.png",
            str(tmp_path / "preview.png"),
            dpi=25.4,
            w_px=301,
            h_px=214,
            fold_overlay={
                "type": "c-fold",
                "count": 2,
                "confirmed": True,
                "trim_mm": [297, 210],
                "span_mm": 999,  # obsolete key is ignored
            },
        )

    command = run_command.call_args.args[0]
    assert "#ff00ff" in command
    assert "#00ff00" in command
    assert "#28a745" not in command
    assert "#dc3545" not in command
    assert "line 99.00,0 99.00,214" in command
    assert "line 198.00,0 198.00,214" in command
    # Safe zones lie inside every panel and inside the trim.
    assert "rectangle 4.00,4.00 95.00,210.00" in command
    assert "rectangle 103.00,4.00 194.00,210.00" in command
    assert "rectangle 202.00,4.00 297.00,210.00" in command
    assert ["-resize", f"{PREVIEW_MAX_PIXELS}x{PREVIEW_MAX_PIXELS}>"] == command[-3:-1]


def test_unconfirmed_or_unsupported_fold_keeps_existing_frames(tmp_path: Path) -> None:
    for overlay in (
        {"type": "window-fold", "count": 2, "confirmed": True},
        {"type": "unknown", "count": 2, "confirmed": False, "draw": False},
        {"type": "c-fold", "count": 2, "confirmed": True, "draw": False},
    ):
        with patch("core.preview_generator.shutil.which", return_value="/usr/bin/magick"), patch(
            "core.preview_generator.run_command"
        ) as run_command, patch("core.preview_generator.preview_work_dir", return_value=tmp_path):
            generate_preview(
                "source.png",
                str(tmp_path / "preview.png"),
                dpi=300,
                w_px=900,
                h_px=600,
                fold_overlay=overlay,
            )

        command = run_command.call_args.args[0]
        assert "#28a745" in command
        assert "#dc3545" in command
        assert "#ff00ff" not in command
        assert "rectangle" in " ".join(command)


def test_axis_is_automatic_and_back_is_mirrored() -> None:
    portrait = FoldOverlay("c-fold", 2, True, "face", trim_mm=(297, 210))
    args, layout = _markup_arguments(214, 301, 25.4, 4.0, 1.0, portrait)
    assert layout is not None and layout.axis == "height"
    assert _draws(args)[-2:] == ["line 0,99.00 214,99.00", "line 0,198.00 214,198.00"]

    back = FoldOverlay("c-fold", 2, True, "back", trim_mm=(297, 210))
    args, layout = _markup_arguments(301, 214, 25.4, 4.0, 1.0, back)
    assert layout.axis == "width"
    assert _draws(args)[-2:] == ["line 103.00,0 103.00,214", "line 202.00,0 202.00,214"]

    not_mirrored = FoldOverlay(
        "c-fold", 2, True, "back", trim_mm=(297, 210), back_mirrored=False
    )
    _, layout = _markup_arguments(301, 214, 25.4, 4.0, 1.0, not_mirrored)
    assert layout.lines_mm == (99.0, 198.0)

    horizontal = FoldOverlay("c-fold", 2, True, "face", axis="height", trim_mm=(297, 210))
    args, layout = _markup_arguments(301, 214, 25.4, 4.0, 1.0, horizontal)
    assert _draws(args)[-2:] == ["line 0,70.00 301,70.00", "line 0,140.00 301,140.00"]


def test_from_value_reads_new_keys_and_keeps_legacy_ones() -> None:
    overlay = FoldOverlay.from_value({
        "type": "gate-fold", "count": 2, "confirmed": True, "side": "back",
        "axis": "height", "trim_mm": [100, 210], "lines_mm": [52, 158],
        "back_mirrored": False, "span_mm": 300,
    })
    assert overlay == FoldOverlay(
        "gate-fold", 2, True, "back", "height", None, (100.0, 210.0), (52.0, 158.0), False, True
    )
    assert overlay.drawable
    legacy = FoldOverlay.from_value({"type": "z-fold", "count": 3, "confirmed": True})
    assert legacy.axis is None and legacy.drawable
    assert not FoldOverlay.from_value({"type": "unknown", "count": None}).drawable
    assert FoldOverlay.from_value(None) is None


def test_source_preview_overlay_uses_parsed_side_and_trim(tmp_path: Path) -> None:
    file_check = FileCheck(
        path=tmp_path / "sample-back.jpg",
        parsed=ParsedFilename("100", "200", 297, 210, 4, 4, "back"),
    )

    overlay = BatchProcessor._overlay_for_file(
        {"type": "c-fold", "count": 2, "confirmed": True, "span_mm": 1}, file_check
    )

    assert overlay == {
        "type": "c-fold",
        "count": 2,
        "confirmed": True,
        "side": "back",
        "trim_mm": [297.0, 210.0],
    }


def test_full_rendition_uses_independent_size_and_share_scratch(tmp_path: Path) -> None:
    share = tmp_path / "share"
    share.mkdir()
    thumbnail = share / "Previews" / "preview.png"
    cache = share / ".cache"
    with patch.dict("os.environ", {
        "IMAGE_MAGIC_INPUT_DIR": str(share),
        "IMAGE_MAGIC_PREVIEW_CACHE_DIR": str(cache),
    }), patch("core.preview_cache._is_external_mount", return_value=True), patch("core.preview_generator.shutil.which", return_value="/usr/bin/magick"), patch(
        "core.preview_generator.run_command"
    ) as run_command:
        from core.preview_cache import full_preview_cache_path
        full_path = full_preview_cache_path(thumbnail)
        generate_preview(
            "source.png", str(thumbnail), dpi=300, w_px=2400, h_px=1600,
            full_preview_path=str(full_path),
        )

    assert run_command.call_count == 2
    compact_cmd = run_command.call_args_list[0].args[0]
    full_cmd = run_command.call_args_list[1].args[0]
    assert compact_cmd[-3:-1] == ["-resize", f"{PREVIEW_MAX_PIXELS}x{PREVIEW_MAX_PIXELS}>"]
    assert full_cmd[-3:-1] == ["-resize", f"{PREVIEW_FULL_MAX_PIXELS}x{PREVIEW_FULL_MAX_PIXELS}>"]
    scratch_path = Path(run_command.call_args_list[0].kwargs["env"]["MAGICK_TEMPORARY_PATH"])
    assert scratch_path.is_relative_to(cache / ".work")
    assert not scratch_path.exists()
    assert full_path.is_relative_to(cache)


def test_preview_cache_rejects_configured_local_disk_path(tmp_path: Path) -> None:
    from core.preview_cache import preview_cache_root
    share = tmp_path / "share"
    share.mkdir()
    with patch.dict("os.environ", {
        "IMAGE_MAGIC_INPUT_DIR": str(share),
        "IMAGE_MAGIC_PREVIEW_CACHE_DIR": str(tmp_path / "system-cache"),
    }), patch("core.preview_cache._is_external_mount", return_value=True):
        cache = preview_cache_root()
        assert cache == share / ".preview-cache"


def _identify(path: Path, fmt: str) -> list[str]:
    import shutil
    import subprocess

    magick = shutil.which("magick")
    assert magick
    return subprocess.run(
        [magick, "identify", "-format", fmt, str(path)],
        check=True, capture_output=True, text=True,
    ).stdout.split("|")


def _share_env(share: Path):
    return patch.dict("os.environ", {"IMAGE_MAGIC_INPUT_DIR": str(share)}), patch(
        "core.preview_cache._is_external_mount", return_value=True
    )


def test_jpeg_output_arguments_are_explicit_in_command(tmp_path: Path) -> None:
    thumbnail = tmp_path / "Previews" / "preview.jpg"
    with patch("core.preview_generator.shutil.which", return_value="/usr/bin/magick"), patch(
        "core.preview_generator.run_command"
    ) as run_command, patch("core.preview_generator.preview_work_dir", return_value=tmp_path):
        generate_preview(
            "source.png", str(thumbnail), dpi=300, w_px=2400, h_px=1600,
            full_preview_path=str(tmp_path / "full.jpg"), preview_format="jpeg",
        )
    for call, limit in zip(run_command.call_args_list, (PREVIEW_MAX_PIXELS, PREVIEW_FULL_MAX_PIXELS)):
        cmd = call.args[0]
        assert cmd[cmd.index("-resize") + 1] == f"{limit}x{limit}>"
        assert cmd[cmd.index("-background") + 1] == "white"
        assert "remove" in cmd and "off" in cmd
        assert cmd[cmd.index("-sampling-factor") + 1] == "1x1"
        assert cmd[cmd.index("-quality") + 1] == "95"
        assert cmd[-1].endswith(".jpg")


def test_png_output_has_no_jpeg_options_by_default(tmp_path: Path) -> None:
    with patch("core.preview_generator.shutil.which", return_value="/usr/bin/magick"), patch(
        "core.preview_generator.run_command"
    ) as run_command, patch("core.preview_generator.preview_work_dir", return_value=tmp_path):
        generate_preview("source.png", str(tmp_path / "p.png"), dpi=300, w_px=2400, h_px=1600)
    cmd = run_command.call_args.args[0]
    assert "-quality" not in cmd and "-sampling-factor" not in cmd
    assert cmd[-1].endswith("p.png")


def test_format_must_match_suffix_and_thumbnail_full_must_match(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(ValueError):
        generate_preview("s.png", str(tmp_path / "p.png"), 300, 100, 100, preview_format="jpeg")
    with pytest.raises(ValueError):
        generate_preview(
            "s.png", str(tmp_path / "p.jpg"), 300, 100, 100,
            full_preview_path=str(tmp_path / "full.png"),
        )


def test_real_jpeg_render_sizes_quality_sampling_and_white_background(tmp_path: Path) -> None:
    import shutil
    import subprocess

    import pytest

    magick = shutil.which("magick")
    if not magick:
        pytest.skip("ImageMagick is required")
    share = tmp_path / "share"
    (share / "Previews").mkdir(parents=True)
    source = share / "source.png"
    # Fully transparent source: JPEG must show an explicit white backdrop.
    subprocess.run([magick, "-size", "4000x2000", "xc:none", str(source)], check=True)
    thumbnail = share / "Previews" / "source_preview.jpg"
    full = share / "Previews" / "source_full.jpg"
    env, mount = _share_env(share)
    with env, mount:
        result = generate_preview(
            str(source), str(thumbnail), dpi=300, w_px=4000, h_px=2000,
            full_preview_path=str(full), preview_format="jpeg",
        )
    assert result == str(thumbnail)
    for path, limit in ((thumbnail, 480), (full, 1800)):
        fmt, width, height, sampling = _identify(path, "%m|%w|%h|%[jpeg:sampling-factor]")
        assert fmt == "JPEG"
        assert max(int(width), int(height)) == limit
        assert sampling == "1x1,1x1,1x1"
    centre = subprocess.run(
        [magick, str(thumbnail), "-format", "%[pixel:p{240,120}]", "info:"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert centre.lower() in {"srgb(255,255,255)", "white", "#ffffff"}
    quality = _identify(thumbnail, "%Q")[0]
    assert int(quality) >= 94


def test_real_png_render_still_supported_for_historical_format(tmp_path: Path) -> None:
    import shutil
    import subprocess

    import pytest

    magick = shutil.which("magick")
    if not magick:
        pytest.skip("ImageMagick is required")
    share = tmp_path / "share"
    (share / "Previews").mkdir(parents=True)
    source = share / "source.png"
    subprocess.run([magick, "-size", "1000x500", "xc:#336699", str(source)], check=True)
    thumbnail = share / "Previews" / "source_preview.png"
    env, mount = _share_env(share)
    with env, mount:
        generate_preview(str(source), str(thumbnail), dpi=300, w_px=1000, h_px=500)
    assert _identify(thumbnail, "%m")[0] == "PNG"


def test_real_jpeg_render_of_cmyk_source_is_rgb(tmp_path: Path) -> None:
    import shutil
    import subprocess

    import pytest

    magick = shutil.which("magick")
    if not magick:
        pytest.skip("ImageMagick is required")
    share = tmp_path / "share"
    (share / "Previews").mkdir(parents=True)
    source = share / "cmyk.tif"
    subprocess.run([magick, "-size", "800x600", "xc:#336699", "-colorspace", "CMYK", str(source)], check=True)
    thumbnail = share / "Previews" / "cmyk_preview.jpg"
    env, mount = _share_env(share)
    with env, mount:
        generate_preview(str(source), str(thumbnail), dpi=300, w_px=800, h_px=600)
    assert _identify(thumbnail, "%[colorspace]")[0] == "sRGB"


def _pixel(path: Path, x: int, y: int) -> tuple[int, ...]:
    import re
    import shutil
    import subprocess

    out = subprocess.run(
        [shutil.which("magick"), str(path), "-format", f"%[fx:int(255*p{{{x},{y}}}.r)],"
         f"%[fx:int(255*p{{{x},{y}}}.g)],%[fx:int(255*p{{{x},{y}}}.b)]", "info:"],
        check=True, capture_output=True, text=True,
    ).stdout
    return tuple(int(value) for value in re.findall(r"\d+", out))


def _is_magenta(rgb: tuple[int, ...]) -> bool:
    return rgb[0] > 200 and rgb[1] < 80 and rgb[2] > 200


def test_real_fold_preview_saves_base_and_rebakes(tmp_path: Path) -> None:
    import json
    import shutil
    import subprocess

    import pytest

    magick = shutil.which("magick")
    if not magick:
        pytest.skip("ImageMagick is required")
    share = tmp_path / "share"
    (share / "Previews").mkdir(parents=True)
    source = share / "source.png"
    # 101.6 dpi = 4 px/mm: a 301x214 mm sheet (297x210 trim + 2 mm bleed).
    subprocess.run([magick, "-size", "1204x856", "xc:#336699", str(source)], check=True)
    thumbnail = share / "Previews" / "source_preview.png"
    full = share / "Previews" / "full" / "source_full.png"
    overlay = {"type": "c-fold", "count": 2, "confirmed": True, "side": "face",
               "trim_mm": [297, 210]}
    env, mount = _share_env(share)
    with env, mount:
        generate_preview(
            str(source), str(thumbnail), dpi=101.6, w_px=1204, h_px=856,
            fold_overlay=overlay, full_preview_path=str(full),
        )
        base = fold_base_path(thumbnail)
        assert base == share / "Previews" / ".fold-base" / "source_preview.png"
        assert base.is_file()
        meta = json.loads(fold_base_meta_path(thumbnail).read_text(encoding="utf-8"))
        assert meta["sheet_mm"] == [301.0, 214.0]
        assert (meta["width_px"], meta["height_px"]) == (1204, 856)
        assert meta["dpi"] == pytest.approx(101.6)
        assert meta["side"] == "face" and meta["trim_mm"] == [297, 210]
        assert meta["safe_zone_mm"] == 4.0 and meta["line_mm"] == 1.0
        assert meta["preview_format"] == "png"
        assert meta["full_preview_path"] == str(full)
        assert meta["layout"]["lines_mm"] == [99.0, 198.0]
        assert meta["layout"]["trim_box_mm"] == [2.0, 2.0, 299.0, 212.0]
        # The base has no markup; the detailed preview has the vertical line.
        assert not _is_magenta(_pixel(base, 396, 400))
        assert _is_magenta(_pixel(full, 396, 400))
        assert not _is_magenta(_pixel(full, 400, 280))

        horizontal = {**overlay, "axis": "height"}
        assert rebake_fold_preview(thumbnail, horizontal) is True
        assert not _is_magenta(_pixel(full, 396, 400))
        assert _is_magenta(_pixel(full, 600, 280))  # 70 mm on the sheet
        assert _is_magenta(_pixel(full, 600, 560))  # 140 mm on the sheet
        assert max(int(v) for v in _identify(thumbnail, "%w|%h")) == PREVIEW_MAX_PIXELS
        meta = json.loads(fold_base_meta_path(thumbnail).read_text(encoding="utf-8"))
        assert meta["layout"]["axis"] == "height"
        assert meta["fold"]["axis"] == "height"

        # No overlay: the ordinary cut frame (green) along the edge, no guides.
        assert rebake_fold_preview(thumbnail, None) is True
        assert not _is_magenta(_pixel(full, 600, 280))
        assert _pixel(full, 600, 1)[1] > 120
        assert json.loads(fold_base_meta_path(thumbnail).read_text())["layout"] is None
        assert not list((share / "Previews").glob(".*.tmp-*"))
        assert not list((share / "Previews" / ".fold-base").glob(".*.tmp-*"))


def test_rebake_without_base_returns_false(tmp_path: Path) -> None:
    assert rebake_fold_preview(tmp_path / "missing_preview.png", {"type": "half-fold"}) is False


def test_base_failure_does_not_break_the_preview(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        if ".fold-base" in command[-1]:
            raise RuntimeError("disk full")

    with patch("core.preview_generator.shutil.which", return_value="/usr/bin/magick"), patch(
        "core.preview_generator.run_command", side_effect=fake_run
    ), patch("core.preview_generator.preview_work_dir", return_value=tmp_path):
        generate_preview(
            "source.png", str(tmp_path / "preview.png"), dpi=25.4, w_px=301, h_px=214,
            fold_overlay={"type": "half-fold", "count": 1, "confirmed": True},
        )
    assert calls[-1][1] == "source.png"
    assert "line 150.50,0 150.50,214" in calls[-1]
    assert not fold_base_meta_path(tmp_path / "preview.png").exists()


def test_no_fold_overlay_saves_no_base(tmp_path: Path) -> None:
    with patch("core.preview_generator.shutil.which", return_value="/usr/bin/magick"), patch(
        "core.preview_generator.run_command"
    ) as run_command, patch("core.preview_generator.preview_work_dir", return_value=tmp_path):
        generate_preview("source.png", str(tmp_path / "p.png"), dpi=300, w_px=900, h_px=600)
    assert run_command.call_count == 1
    assert not (tmp_path / ".fold-base").exists()
