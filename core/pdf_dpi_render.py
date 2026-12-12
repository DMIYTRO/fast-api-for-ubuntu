"""Disposable MuPDF process. Never save the PDF or mutate the source file."""
import json
import sys

import pymupdf
from PIL import Image, ImageChops


class UnsupportedPDF(Exception):
    """Keep existing findings when the screen render may differ from print."""


def render(path: str, number: int, refs: list[int], tone: int, size: int) -> Image.Image:
    with pymupdf.open(path) as doc:
        if doc.is_repaired or any(
            not layer["on"] or doc.xref_get_key(xref, "Usage")[0] != "null"
            for xref, layer in doc.get_ocgs().items()
        ):
            raise UnsupportedPDF("Uncertain layer visibility or damaged PDF")
        for ref in refs:
            # Preserve soft masks, clipping paths and the original painting order.
            if (doc.xref_get_key(ref, "Subtype")[1] != "/Image"
                    or doc.xref_get_key(ref, "ImageMask")[1] == "true"
                    or doc.xref_get_key(ref, "Mask")[0] != "null"
                    or doc.xref_get_key(ref, "SMaskInData")[1] not in ("null", "0")):
                raise UnsupportedPDF("Unsupported image mask")
            for key, value in {"Width": "2", "Height": "2", "BitsPerComponent": "8",
                               "ColorSpace": "/DeviceGray", "Decode": "null",
                               "DecodeParms": "null", "Filter": "null"}.items():
                doc.xref_set_key(ref, key, value)
            doc.update_stream(ref, bytes([tone]) * 4)
        page = doc[number - 1]
        scale = size / max(page.rect.width, page.rect.height)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), annots=False)
        if min(pix.width, pix.height) < 64 or doc.is_repaired:
            raise UnsupportedPDF("Unreliable rendering")
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def measure(path: str, number: int, refs: list[int], limit: float) -> list[float]:
    shares = []
    for size in (850, 1800):
        black = render(path, number, refs, 0, size)
        white = render(path, number, refs, 255, size)
        r, g, b = ImageChops.difference(black, white).split()
        histogram = ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()
        share = sum(histogram[1:]) / sum(histogram)
        shares.append(share)
        if not 0 < share <= limit:
            break
    return shares


if __name__ == "__main__":
    try:
        values = measure(sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3]), float(sys.argv[4]))
    except UnsupportedPDF:
        values = []
    print(json.dumps(values))
