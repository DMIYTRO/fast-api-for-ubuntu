#!/usr/bin/env python3
"""Print file names in a Sborka FTP directory."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from ftplib import FTP, all_errors


PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CREDENTIALS = PROJECT_DIR / "sborka_ftp_credentials.json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="Удалённая директория FTP")
    parser.add_argument(
        "--credentials", type=Path, default=DEFAULT_CREDENTIALS,
        help="Путь к sborka_ftp_credentials.json",
    )
    parser.add_argument("--timeout", type=int, default=20)
    args = parser.parse_args()

    try:
        config = json.loads(args.credentials.read_text(encoding="utf-8"))
        ftp = FTP()
        try:
            ftp.connect(config["host"], timeout=args.timeout)
            ftp.login(config["username"], config["password"])
            directory = args.directory.strip("/")
            candidates = [directory]
            if directory.startswith("inbox/"):
                candidates.append(directory.removeprefix("inbox/"))
            for candidate in dict.fromkeys(candidates):
                try:
                    ftp.cwd(candidate)
                    break
                except all_errors:
                    if candidate == list(dict.fromkeys(candidates))[-1]:
                        raise
            for name in ftp.nlst():
                print(name)
        finally:
            try:
                ftp.quit()
            except OSError:
                ftp.close()
    except (OSError, ValueError, KeyError, TypeError, *all_errors) as exc:
        parser.exit(1, f"Ошибка FTP: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
