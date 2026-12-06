"""Run the durable Sborka review-PDF upload worker."""
from __future__ import annotations

import argparse
import logging
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.review_pdf_worker import DEFAULT_SPOOL, run_worker


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spool", type=Path, default=DEFAULT_SPOOL,
                        help="Durable local snapshot directory")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_worker(args.spool)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
