"""Sborka routing classification performed before fetching order artwork."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Callable, Sequence

from processing.filename_parser import ORDER_RE, UNCLOSED_ORDER_RE
from services.order_kits import candidate_main_ids, kits_from_order_info
from services.postpress import postpress_operations


_REWORK_PART = re.compile(r"^доработка макета\b", re.I)
_EXCLUDED_POSTPRESS_PART = re.compile(
    r"^(?:доработка макета|разработка макета|комплект|face|back|лицо|оборот)\b", re.I
)
_PACKAGING_PART = re.compile(r"^пластиков(?:ый|ий) бокс\b", re.I)
_FOLD_PART = re.compile(r"сгиб|згин|б[иі]г|фальц|\bfold\b", re.I)


def _order_id(name: str) -> str | None:
    # Only the order token is needed here, including for associated non-artwork files.
    stem = Path(name).stem
    match = ORDER_RE.search(stem) or UNCLOSED_ORDER_RE.search(stem)
    return match.group(2) if match else None


def _route(post_text: str, *, exclude_rework: bool, exclude_postpress: bool) -> str:
    parts = [" ".join(part.split()) for part in html.unescape(post_text).split(";")]
    rework = exclude_rework and any(_REWORK_PART.search(part) for part in parts)
    operations = [
        part for part in parts
        if part and not _EXCLUDED_POSTPRESS_PART.search(part) and not _PACKAGING_PART.match(part)
    ]
    postpress = exclude_postpress and (
        any(_FOLD_PART.search(part) for part in operations)
        or any(operation["kind"] != "lamination" for operation in postpress_operations(";".join(operations)))
    )
    if rework and postpress:
        return "rework_and_postpress"
    if rework:
        return "rework"
    if postpress:
        return "postpress"
    return ""


def classify_fetch_files(
    names: Sequence[str],
    fetcher: Callable[[Sequence[str]], list[dict[str, Any]]],
    *,
    exclude_rework: bool,
    exclude_postpress: bool,
) -> dict[str, str | None]:
    """Classify each exact filename; uncertain Sborka results stay in Auto (None).

    Order IDs and plausible kit heads are fetched in a single batch. A candidate
    head is trusted only when its ``sets_array`` confirms the member.
    """
    ids_by_name = {name: _order_id(name) for name in names}
    requested = {order_id for order_id in ids_by_name.values() if order_id is not None}
    for name, order_id in ids_by_name.items():
        if order_id is None:
            continue
        requested.update(candidate_main_ids({"order_id": order_id, "files": [{"name": name}]}))

    if not requested:
        return {name: None for name in names}
    try:
        records = fetcher(sorted(requested))
    except Exception:
        return {name: None for name in names}

    records_by_id = {
        str(record["id"]): record
        for record in records
        if isinstance(record, dict) and record.get("id") is not None
    }
    kits = kits_from_order_info(records)
    # Resolve every file through its confirmed kit main where available.
    result: dict[str, str | None] = {}
    route_by_id: dict[str, str | None] = {}
    for name, order_id in ids_by_name.items():
        if order_id is None:
            result[name] = None
            continue
        kit = kits.get(order_id)
        lookup_id = str(kit["main_id"]) if kit else order_id
        if lookup_id not in route_by_id:
            record = records_by_id.get(lookup_id)
            # A missing record or field is not equivalent to the valid empty string.
            post_text = record.get("post_text") if record is not None else None
            route_by_id[lookup_id] = (
                _route(
                    post_text,
                    exclude_rework=exclude_rework,
                    exclude_postpress=exclude_postpress,
                )
                if isinstance(post_text, str)
                else None
            )
        result[name] = route_by_id[lookup_id]
    return result
