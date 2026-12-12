"""Conservative, page-wide exemption for small low-resolution PDF artwork."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import subprocess
import sys
import threading

from config.profiles import DEFAULT_PROFILE
from core.pdf_inspector import PdfImageInfo, PdfPageInfo, union_area_share

# PDF point / pixel arithmetic can undershoot an exact boundary by several
# millionths (e.g. 249.9999957 for a nominal 250 DPI image).
DPI_EPSILON = 0.01
MAX_VISIBLE_SHARE = DEFAULT_PROFILE.low_dpi_min_area_share
_RENDER_SLOTS = threading.BoundedSemaphore(2)
logger = logging.getLogger("image_magic.pdf_dpi")


def low_resolution_images(page: PdfPageInfo, min_dpi: float) -> list[PdfImageInfo]:
    return [
        image for image in page.images
        if getattr(image, "counts_for_resolution", True)
        and any(d is not None and d + DPI_EPSILON < min_dpi
                for d in (image.effective_dpi_x, image.effective_dpi_y))
    ]


def small_visible_area(
    path: str | Path, page: PdfPageInfo, low: list[PdfImageInfo],
    limit: float = MAX_VISIBLE_SHARE,
) -> bool:
    """Only exempt the entire group together, never individual tiles of a large image."""
    if not low or not 0 < limit < 1:
        return False
    try:
        # MuPDF image coordinates are relative to the unrotated crop box.
        left, top, right, bottom = page.cropbox
        bounds = (0.0, 0.0, right - left, bottom - top)
        if union_area_share([im.bbox for im in low], bounds) <= limit:
            return True
        if page.cropbox != page.mediabox:
            return False
        refs = sorted({im.xref for im in low if im.xref})
        if not refs or any(not im.xref for im in low) or len(refs) > 128:
            return False
        if any(im.xref in refs and im not in low for im in page.images):
            return False
        # Isolate native rendering from the processing threads and bound its runtime.
        with _RENDER_SLOTS:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("pdf_dpi_render.py")),
                 str(path), str(page.page_number), json.dumps(refs), str(limit)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=12,
            )
        shares = json.loads(result.stdout)
        if len(shares) == 2 and all(0 < value <= limit for value in shares):
            logger.info("PDF DPI: page=%s visible=%s path=%s", page.page_number, shares, path)
            return True
    except (AttributeError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        logger.warning("Не удалось оценить видимую площадь PDF %s, стр. %s", path, page.page_number)
    return False
