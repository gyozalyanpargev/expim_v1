from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_DB_PATH = BASE_DIR / "data" / "seller_fifo.db"


def get_db_path() -> Path:
    env_path = os.getenv("SELLER_DB_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH
