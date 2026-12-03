import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.preview_generator import generate_preview


@unittest.skipUnless(shutil.which("magick"), "ImageMagick is required")
class LayeredTiffPreviewTests(unittest.TestCase):
    def test_multi_frame_tiff_gives_one_preview(self):
        """Заказ 26321058 (03.12): слоёный TIFF давал «_preview-0 … -19»."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "art-face.tif"
            subprocess.run(
                ["magick", "-size", "200x100", "xc:red", "-size", "200x100", "xc:blue", str(source)],
                check=True,
            )
            target = root / "Previews" / "art-face_preview.png"

            generate_preview(str(source), str(target), dpi=300.0, w_px=200, h_px=100)

            self.assertTrue(target.is_file())
            self.assertEqual(sorted(p.name for p in target.parent.glob("art-face_preview*")), [target.name])


if __name__ == "__main__":
    unittest.main()
