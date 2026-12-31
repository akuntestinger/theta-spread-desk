"""Sandbox entrypoint for predicted-options-all-week-01 (Python 3.13, stdlib only).

Copies PREDICTED.json from the repository root (/bot) to /output/PREDICTED.json.
Live trading runs outside the sandbox via bot.py; this entrypoint runs offline
with env_secrets: false and writes nothing else.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

BIND_FILENAME = "PREDICTED.json"  # theta-spread-desk bind receipt, copied verbatim


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / BIND_FILENAME
    dst = output_dir / BIND_FILENAME
    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"{BIND_FILENAME} could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
