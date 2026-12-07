"""CLI helper to pre-download pinned HHEM-2.1-open weights into HHEM_CACHE_DIR."""

from __future__ import annotations

import os
from pathlib import Path

from eval_hhem.loader import (
    HHEM_FOUNDATION_ID,
    HHEM_FOUNDATION_REVISION,
    HHEM_MODEL_ID,
    HHEM_MODEL_REVISION,
    download_weights,
)


def main() -> None:
    cache_dir = Path(os.environ.get("HHEM_CACHE_DIR", "/var/cache/hhem"))
    foundation_path, hhem_path = download_weights(cache_dir)
    print(
        f"Downloaded {HHEM_FOUNDATION_ID}@{HHEM_FOUNDATION_REVISION} -> {foundation_path}\n"
        f"Downloaded {HHEM_MODEL_ID}@{HHEM_MODEL_REVISION} -> {hhem_path}"
    )


if __name__ == "__main__":
    main()
