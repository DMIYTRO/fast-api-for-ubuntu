"""Preview entries of an order in «История заказов».

A one-file 2-page PDF (duplex) has a single ``file_results`` row that carries
only the face preview; the full face/back list lives in the run envelope
(``options_json["__run_repository__"]["order_extras"][key]["preview_paths"]``),
kept current after moves by ``services/file_lifecycle.py``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

_OPTIONS_MARKER = "__run_repository__"
_FACE_PREVIEW = re.compile(r"^(?P<stem>.*)_face_preview(?P<ext>\.[^.]+)$", re.IGNORECASE)


def envelope_order_extras(options_json: str | None) -> dict[str, Any]:
    """Return ``order_extras`` of a run envelope, ``{}`` when absent or broken."""
    if not options_json:
        return {}
    try:
        options = json.loads(options_json)
    except (TypeError, ValueError):
        return {}
    metadata = options.get(_OPTIONS_MARKER) if isinstance(options, dict) else None
    extras = metadata.get("order_extras") if isinstance(metadata, dict) else None
    return extras if isinstance(extras, dict) else {}


def order_preview_paths(
    order_extras: dict[str, Any], order_id: str, customer_id: str | None
) -> list[str]:
    """Order-level preview paths, resolved like ``SqlRunRepository`` keys."""
    composite_key = f"{customer_id}:{order_id}" if customer_id else order_id
    extra = order_extras.get(composite_key) or order_extras.get(order_id) or {}
    paths = extra.get("preview_paths") if isinstance(extra, dict) else None
    if not isinstance(paths, list):
        return []
    return [str(path) for path in paths if path]


def history_preview_entries(
    files: Iterable[tuple[str | None, str | None]],
    order_paths: list[str],
) -> list[tuple[str | None, str | None]]:
    """Ordered ``(side, path)`` entries; index N is the preview URL index."""
    file_rows = list(files)
    if len(file_rows) == 1:
        if len(order_paths) >= 2:
            return [("face", order_paths[0]), ("back", order_paths[1])]
        side, path = file_rows[0]
        match = _FACE_PREVIEW.match(Path(path).name) if path else None
        if match:
            back = Path(path).with_name(f"{match['stem']}_back_preview{match['ext']}")
            if back.is_file():
                return [("face", path), ("back", str(back))]
    return file_rows
